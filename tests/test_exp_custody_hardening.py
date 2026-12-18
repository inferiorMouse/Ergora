"""Exercise the signed CLI handoff and recovery using a sealed local incident."""

import hmac
import json
import os
import shlex
import socket
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import yaml

from ergora.autopilot.coordination import observer_input
from ergora.identity import canonical_json_bytes, canonical_sha256, sha256_bytes
from ergora.improvement import rsi_artifacts
from ergora.improvement import rsi_custody as custody
from ergora.interfaces import cli
from ergora.interfaces.terminal import exp_cli
from ergora.operations import experience
from ergora.runtime import landlock
from ergora.runtime.process import process_identity
from ergora.storage import blobs
from ergora.storage.artifact_query import MAX_OUTPUT_BYTES
from ergora.storage.state import State, file_lock, now

requires_landlock = pytest.mark.skipif(sys.platform != "linux" or not landlock.probe_landlock().supported,
                                       reason="Linux Landlock verification")


@pytest.fixture
def incident(tmp_path, monkeypatch):
    state = State(tmp_path / "state")
    rid = "a" * 16
    attempt = {"attempt": "one", "node": "build", "round": 1, "status": "failed", "verified": True}
    event = {"run_id": rid, "seq": 1, "timestamp": now(), "event": "leaf_failed",
             "details": {"agent_run_id": "one", "node": "build", "round": 1, "error": "SQLite error"}}
    with state.transaction() as db:
        db.execute("INSERT INTO projects VALUES (?,?)", ("demo", '{"id":"demo"}'))
        db.execute("INSERT INTO autopilot_runs(run_id,project,status,document,updated_at) VALUES(?,?,?,?,?)",
                   (rid, "demo", "failed", json.dumps({"run_id": rid, "project": "demo"}), now()))
        db.execute("INSERT INTO autopilot_events VALUES(?,?,?,?,?)", (rid, 1, "leaf_failed", now(), json.dumps(event)))
    monkeypatch.setattr(observer_input, "read_incident_projection", lambda *args, **kwargs: {
        "attempts": [attempt], "captures": [], "settlements": [], "completeness": "verified",
    })
    packet = experience.inspect_incidents(state, project="demo", run_ids=[rid], milestone="stage", out_dir=tmp_path)
    proposal = {"cluster_key": packet["incidents"][0]["cluster_key"], "layer": "L4", "causal_signature": "busy",
                "target": {"kind": "file", "id": "reader"}, "intervention_class": "repair", "canonical_intervention": "retry once",
                "applicability_scope": {"project": "demo"}, "incumbent_digest": sha256_bytes(b"old"),
                "sibling_sweep": "Checked the two SQLite read paths"}
    return state, packet, {"decision_kind": "RsiProposal", "proposal": proposal}


def _cli(state, capsys, *args, code=0):
    actual = cli.main(["--home", str(state.root), "exp", *map(str, args)])
    output = capsys.readouterr()
    assert actual == code, output
    if code == 2:
        assert not output.out
        return output.err
    assert not output.err
    return json.loads(output.out)


def _triage(state, capsys, policy, code=0):
    root = state.root.parent
    path = root / "policy.json"
    path.write_bytes(canonical_json_bytes(policy))
    return _cli(state, capsys, "triage", "--packet", root / "incident-packet.json", "--policy", path, "--json", code=code)


def test_show_advisory_preserves_home_and_pairs_incident_paths(incident, tmp_path, capsys, monkeypatch):
    state, packet, _ = incident
    home = state.root.rename(tmp_path / "-operator's state")
    monkeypatch.chdir(tmp_path)
    rid = packet["runs"][0]["run_id"]
    assert cli.main(["--home", f"./{home.name}", "exp", "show", rid]) == 0
    human = capsys.readouterr()
    hint = _cli(State(home), capsys, "show", rid, "--json")["rsi_advisory"]
    commands = {}
    for action in ("inspect", "triage", "dismiss"):
        command = hint[f"{action}_command"]
        assert command in human.err
        argv = shlex.split(command)
        assert argv[:5] == ["ergora", "--home", str(home), "exp", action]
        commands[action] = argv
    inspect = commands["inspect"]
    directory = inspect[inspect.index("--out") + 1]
    triage = commands["triage"]
    assert triage[triage.index("--packet") + 1] == f"{directory}/incident-packet.json"
    assert cli.main(inspect[1:]) == 0
    assert (tmp_path / directory / "incident-packet.json").is_file()
    other = exp_cli.render_advisory({**hint, "cluster_key": "0" * 64})
    assert "--home" not in shlex.split(other["inspect_command"])
    assert shlex.split(other["inspect_command"])[-1] != directory


@pytest.mark.parametrize(("policy", "message"), [
    ({"campaign_budget": {"wall_seconds": 100}}, "tokens"),
    ({"campaign_budget": {"tokens": 200}}, "wall_seconds"),
    ({"campaign_budget": {"tokens": True, "wall_seconds": 100}}, "tokens"),
    ({"campaign_budget": {"tokens": 10**320, "wall_seconds": 100}}, "tokens"),
    ({"campaign_budget": {"tokens": 1000, "wall_seconds": 10**320}}, "wall_seconds"),
    ({"decision": {"decision_kind": "NoChange", "reason": "maybe"}}, "reason"),
    ({"decision": None}, "decision"),
    ({"unexpected": True}, "policy"),
])
def test_invalid_policy_does_not_reserve(incident, capsys, policy, message):
    state, _, _ = incident
    assert message in _triage(state, capsys, {"budget_ratio": 0.03, **policy}, code=2)
    assert custody.list_optimizations(state)["decisions"] == []


def test_cli_budget_ratio_must_match_policy(incident, tmp_path, capsys):
    state, _, decision = incident
    policy = tmp_path / "policy.json"
    policy.write_bytes(canonical_json_bytes({"budget_ratio": 0.03, "decision": decision}))
    args = ["triage", "--packet", tmp_path / "incident-packet.json", "--policy", policy, "--json", "--budget-ratio"]
    assert "Conflicting observer budget ratios" in _cli(state, capsys, *args, "0.05", code=2)
    with state.connect() as db:
        assert not db.execute("SELECT 1 FROM optimizations").fetchone()
        assert not db.execute("SELECT 1 FROM artifact_blobs").fetchone()
    assert _cli(state, capsys, *args, "0.03")["budget"]["budget_ratio"] == 0.03


def test_invalid_proposals_and_conflicting_replays(incident, capsys):
    state, _, decision = incident
    budget = {"campaign_budget": {"tokens": 1000, "wall_seconds": 100}, "budget_ratio": 0.03}

    def policy(**changes):
        return {**budget, "decision": {**decision, "proposal": {**decision["proposal"], **changes}}}

    for changes, message in [({"layer": "L5"}, "layer"), ({"cluster_key": "0"*64}, "admitted"),
                             ({"causal_discriminator": {"kind": "unsupported"}}, "discriminator")]:
        assert message in _triage(state, capsys, policy(**changes), code=2)
        assert custody.list_optimizations(state)["decisions"] == []
    with state.connect() as db:
        assert db.execute("SELECT count(*) FROM artifact_blobs").fetchone()[0] == 0
    staged = _triage(state, capsys, policy())
    assert staged["status"] == "proposed" and staged["budget"]["tokens"] == 30
    assert staged == _triage(state, capsys, policy(canonical_intervention="  retry  once "))
    assert staged == _triage(state, capsys, budget)
    other = {"decision_kind": "NoChange", "reason": "already_fixed"}
    for conflict in (policy(layer="L3"), policy(canonical_intervention="stop"), {**budget, "decision": other}):
        assert "Conflicting" in _triage(state, capsys, conflict, code=2)
    assert staged == _triage(state, capsys, policy())
    dismissed = _triage(state, capsys, {"decision": other})
    assert dismissed == _triage(state, capsys, {"budget_ratio": 0.05, "decision": other})
    assert "Conflicting" in _triage(state, capsys, {"decision": {**other, "reason": "not_reproduced"}}, code=2)


def test_oversized_expanded_proposal_leaves_no_packet(incident):
    state, packet, decision = incident
    policy = {"decision": decision}
    decision["proposal"]["sibling_sweep"] += "x" * (MAX_OUTPUT_BYTES - len(canonical_json_bytes(policy)))
    assert len(canonical_json_bytes(policy)) == MAX_OUTPUT_BYTES
    with pytest.raises(ValueError, match="RSI record exceeds 64 KiB"):
        experience.triage_packet(state, packet=packet, policy=policy)
    with state.connect() as db:
        assert db.execute("SELECT count(*) FROM optimizations").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM artifact_blobs").fetchone()[0] == 0


@pytest.fixture
def staged(incident, tmp_path):
    return _stage(incident, tmp_path)


def _stage(incident, tmp_path):
    state, packet, decision = incident
    doc = experience.triage_packet(state, packet=packet, policy={"decision": decision})
    before, after, verifier = (tmp_path / name for name in ("old", "new", "probe.py"))
    before.write_bytes(b"old")
    after.write_bytes(b"new")
    verifier.write_text("import sys\nfrom pathlib import Path\nsys.exit(int(Path(sys.argv[1]).read_bytes() == b'old'))\n")
    args = ["verify", "--id", doc["id"], "--expected-revision", str(doc["revision"]),
            "--before", str(before), "--after", str(after), "--verifier", str(verifier)]
    return state, doc, args


def _proposal_overhead(incident, tmp_path):
    state, packet, decision = incident
    # Measure the normalized record on a separate copy so rejected admissions start with empty tables.
    sample = State(tmp_path / "sample")
    with state.connect() as source, sample.connect() as target:
        source.backup(target)
    baseline = experience.triage_packet(sample, packet=packet, policy={"decision": decision})
    sweep = decision["proposal"]["sibling_sweep"]
    return len(canonical_json_bytes(baseline)) - len(sweep.encode())


def test_history_pages_intermediate_heads_and_validates_storage_keys(staged, capsys):
    state, doc, _ = staged
    args = ["history", "--id", doc["id"], "--json"]
    files = set(state.root.iterdir())
    first = _cli(state, capsys, *args, "--limit", 2)
    assert [v["status"] for v in first["revisions"]] == ["reserved", "diagnosing"]
    assert first["truncated"] and first["next_after_revision"] == 2
    tail = _cli(state, capsys, *args, "--after-revision", 2, "--full")
    assert tail["revisions"] == [doc] and tail["next_after_revision"] is None
    assert _cli(state, capsys, *args, "--revision", 3, "--full") == tail
    assert set(state.root.iterdir()) == files
    with state.transaction() as db:
        head = db.execute("SELECT document FROM optimizations WHERE id=?", (doc["id"],)).fetchone()[0]
        key = "rsi:rev:v1:" + doc["id"].split(":")[-1] + ":0000000000000000003"
        assert db.execute("SELECT document FROM optimizations WHERE id=?", (key,)).fetchone()[0] == head
        db.execute("UPDATE optimizations SET project='elsewhere' WHERE id=?", (key,))
    assert "history binding" in _cli(state, capsys, *args, code=2)


def test_history_collision_rolls_back_batch_and_v2_heads_start_on_next_mutation(incident):
    state, packet, decision = incident
    reserved = custody.reserve_triage(state, project="demo", packet=packet)
    oid = reserved["id"]
    key = "rsi:rev:v1:" + oid.split(":")[-1] + ":0000000000000000003"
    with state.transaction() as db:
        db.execute("DELETE FROM optimizations WHERE id GLOB 'rsi:rev:v1:*'")
        db.execute("INSERT INTO optimizations VALUES (?,?,?)", (key, "demo", "{}"))
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        experience.triage_packet(state, packet=packet, policy={"decision": decision})
    assert custody.list_optimizations(state)["decisions"] == [reserved]
    with state.transaction() as db:
        assert [r[0] for r in db.execute("SELECT id FROM optimizations WHERE id GLOB 'rsi:rev:v1:*'")] == [key]
        db.execute("DELETE FROM optimizations WHERE id=?", (key,))
    assert not custody.optimization_history(state, optimization_id=oid)["revisions"]
    experience.triage_packet(state, packet=packet, policy={"decision": decision})
    history = custody.optimization_history(state, optimization_id=oid)
    assert [r["revision"] for r in history["revisions"]] == [2, 3]


@requires_landlock
def test_full_proposal_survives_retry_and_wider_revision(incident, tmp_path, capsys):
    state, _, decision = incident
    decision["proposal"]["sibling_sweep"] = "x" * (61_440 - _proposal_overhead(incident, tmp_path))
    _, initial, args = _stage(incident, tmp_path)
    assert len(canonical_json_bytes(initial)) == 61_440
    for revision in (9, 15):
        # Fail replay at proposals 3 and 9, crossing 9 -> 10 on the second build.
        Path(args[-1]).write_text("import sys\nsys.exit('interrupted')\n")
        assert "clean baseline" in _cli(state, capsys, *args, "--delta-cost=0", code=2)
        interrupted, = custody.list_optimizations(state)["decisions"]
        assert interrupted["status"] == "reconciliation_required"
        custody.reconcile_optimization(state, optimization_id=initial["id"],
                                       expected_revision=interrupted["revision"], resolution="retry")
        _, retried, args = _stage(incident, tmp_path)
        assert retried == {**initial, "resolution": "retry", "revision": revision}
    assert _cli(state, capsys, *args, "--delta-cost=0", "--reported-cost-complete")["verdict"] == "eligible"


@pytest.mark.parametrize("complete", [False, True])
@requires_landlock
def test_proposal_reserves_space_for_verification_and_selection(incident, tmp_path, capsys, complete):
    state, packet, decision = incident
    overhead = _proposal_overhead(incident, tmp_path)
    limit = MAX_OUTPUT_BYTES - 4096
    for size in (64_883, limit + 1):
        decision["proposal"]["sibling_sweep"] = "x" * (size - overhead)
        with pytest.raises(ValueError, match="proposal exceeds"):
            experience.triage_packet(state, packet=packet, policy={"decision": decision})
        with state.connect() as db:
            assert not db.execute("SELECT 1 FROM optimizations").fetchone()
            assert not db.execute("SELECT 1 FROM artifact_blobs").fetchone()
    decision["proposal"]["sibling_sweep"] = "x" * (limit - overhead)
    _, doc, args = _stage(incident, tmp_path)
    assert len(canonical_json_bytes(doc)) == limit
    path = tmp_path / "signed"
    if complete:
        args.append("--reported-cost-complete")
    signed = _cli(state, capsys, *args, "--delta-cost=0", "--out", path)
    sealed, = custody.list_optimizations(state)["decisions"]
    assert sealed["status"] == "verifying" and sealed["verification_blob"] == canonical_sha256(signed)
    adopt = ["adopt", "--id", doc["id"], "--verification", path, "--selected-digest", signed["selected_digest"],
             "--strict", "--json", "--expected-revision"]
    verdict = _cli(state, capsys, *adopt, signed["revision"], code=int(not complete))
    assert verdict["status"] == ("eligible" if complete else "inconclusive")
    if complete:
        adopted = _cli(state, capsys, *adopt, verdict["revision"], "--approve")
        assert adopted["status"] == "adopted"
        revert = ["revert", "--id", doc["id"], "--expected-revision", adopted["revision"], "--json", "--reason"]
        reason = '"' * 1024
        assert "2048" in _cli(state, capsys, *revert, reason + "x", code=2)
        assert _cli(state, capsys, "decisions", "--json")["decisions"] == [adopted]
        verdict = _cli(state, capsys, *revert, reason)
        assert verdict["status"] == "reverted" and verdict["reason"] == reason
    assert _cli(state, capsys, "decisions", "--json") == {"decisions": [verdict], "truncated": False}


@requires_landlock
def test_verification_lease_starts_after_artifact_preparation(staged, capsys, monkeypatch):
    state, doc, args = staged
    start = datetime(2030, 1, 1, tzinfo=UTC)
    prepared = start + timedelta(minutes=10)
    clock = start
    read = rsi_artifacts.read_file

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)

    def delayed_read(path, **kwargs):
        nonlocal clock
        if path == Path(args[-1]):
            clock = prepared
        return read(path, **kwargs)

    monkeypatch.setattr(custody, "datetime", Clock)
    monkeypatch.setattr(rsi_artifacts, "read_file", delayed_read)
    for timeout in ("1e11", "1e300"):
        assert "lease" in _cli(state, capsys, *args, "--delta-cost=0", "--timeout", timeout, code=2)
        assert clock == start and custody.list_optimizations(state)["decisions"] == [doc]
    _cli(state, capsys, *args, "--delta-cost=0", "--timeout", "10")
    sealed, = custody.list_optimizations(state)["decisions"]
    assert datetime.fromisoformat(sealed["verification_started_at"]) == prepared
    assert datetime.fromisoformat(sealed["verification_lease_expires_at"]) == prepared + timedelta(seconds=90)


@pytest.mark.parametrize("number", ["nan", "inf", "-inf"])
def test_nonfinite_before_replay_or_budget_writes(staged, capsys, number, monkeypatch):
    state, doc, args = staged
    replay = Mock(wraps=rsi_artifacts.replay_phase)
    monkeypatch.setattr(rsi_artifacts, "replay_phase", replay)
    for flag in ("--delta-cost", "--timeout"):
        options = ["--delta-cost=0"] if flag == "--timeout" else []
        assert "finite" in _cli(state, capsys, *args, *options, f"{flag}={number}", code=2)
    error = _cli(state, capsys, "triage", "--packet", state.root.parent / "incident-packet.json",
                 f"--budget-ratio={number}", code=2)
    assert "budget" in error
    replay.assert_not_called()
    assert custody.list_optimizations(state)["decisions"] == [doc]
    with state.connect() as db:
        assert db.execute("SELECT count(*) FROM artifact_blobs").fetchone()[0] == 1


def test_malformed_ledger_fails_before_publication_or_replay(staged, capsys, tmp_path, monkeypatch):
    state, doc, args = staged
    replay = Mock(wraps=rsi_artifacts.replay_phase)
    monkeypatch.setattr(rsi_artifacts, "replay_phase", replay)
    ledger = tmp_path / "ledger.json"
    verify = [*args, "--delta-cost=1", "--reported-cost-complete", "--path-b-authorized", "--ledger", ledger]
    valid = {"incremental_cost": 1, "avoided_failure": "timeout"}
    for invalid in ({"incremental_cost": "invalid"}, {"incremental_cost": True}, {"incremental_cost": 10**320},
                    {"avoided_failure": "  "}, {"avoided_failure": 2}, {"extra": 1}):
        ledger.write_bytes(canonical_json_bytes({**valid, **invalid}))
        assert "ledger" in _cli(state, capsys, *verify, code=2)
        replay.assert_not_called()
        assert custody.list_optimizations(state)["decisions"] == [doc]
        with state.connect() as db:
            assert db.execute("SELECT count(*) FROM artifact_blobs").fetchone()[0] == 1
    ledger.write_bytes(canonical_json_bytes(valid))
    assert _cli(state, capsys, *verify)["verdict"] == "eligible"
    assert replay.call_count == 3


def test_unavailable_landlock_preserves_custody(staged, capsys, monkeypatch):
    state, doc, args = staged
    monkeypatch.setattr(landlock, "probe_landlock", lambda: landlock.LandlockProbe(False, None, "", "", 0, "unavailable"))
    assert "Linux Landlock" in _cli(state, capsys, *args, "--delta-cost=0", code=2)
    assert custody.list_optimizations(state)["decisions"] == [doc]
    with state.connect() as db:
        assert db.execute("SELECT count(*) FROM artifact_blobs").fetchone()[0] == 1


@requires_landlock
def test_rejected_replay_leaves_no_artifact_blobs(staged, capsys):
    state, doc, args = staged
    with state.connect() as db:
        count = db.execute("SELECT count(*) FROM artifact_blobs").fetchone()[0]
        assert "dependencies" in _cli(state, capsys, *args, "--delta-cost=0", "--dep", args[-1], code=2)
        Path(args[args.index("--before") + 1]).write_bytes(b"wrong incumbent")
        assert "incumbent" in _cli(state, capsys, *args, "--delta-cost=0", code=2)
        assert db.execute("SELECT count(*) FROM artifact_blobs").fetchone()[0] == count
    assert custody.list_optimizations(state)["decisions"] == [doc]


def test_ledger_must_fit_the_signed_handoff(staged, capsys, tmp_path):
    state, doc, args = staged
    ledger = tmp_path / "ledger.json"
    for raw in ('{"data":' + '[' * 62 + '0' + ']' * 62 + '}', '{"data":"' + 'a' * 65500 + '"}'):
        ledger.write_text(raw)
        error = _cli(state, capsys, *args, "--delta-cost=0", "--ledger", ledger, code=2)
        assert "receipt" in error
        assert custody.list_optimizations(state)["decisions"] == [doc]


@pytest.mark.parametrize(("delta", "complete", "verdict", "expected"), [
    ("0", True, "eligible", "adopted"), ("1", True, "rejected", "rejected"), ("0", False, "inconclusive", "inconclusive"),
])
@requires_landlock
def test_canonical_receipt_recovery_signature_and_strict_adoption(staged, tmp_path, capsys, delta, complete, verdict, expected):
    state, doc, args = staged
    path = tmp_path / "receipt.json"
    path.write_bytes(b"keep")
    verify = [*args, "--delta-cost", delta, "--out", path]
    if complete:
        verify.append("--reported-cost-complete")
    assert "exists" in _cli(state, capsys, *verify, code=2)
    assert path.read_bytes() == b"keep" and custody.list_optimizations(state)["decisions"] == [doc]
    path.unlink()
    signed = _cli(state, capsys, *verify)
    assert signed["verdict"] == verdict
    current, = custody.list_optimizations(state)["decisions"]
    assert path.read_bytes() == canonical_json_bytes(signed) == blobs.get_blob(state, current["verification_blob"])
    assert canonical_sha256(signed) == current["verification_blob"]
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
    binding = ["--id", doc["id"], "--expected-revision", signed["revision"]]
    recover = ["receipt", *binding, "--out", path]
    with patch.object(blobs, "get_blob", wraps=blobs.get_blob) as read:
        assert _cli(state, capsys, *recover) == signed
    assert [call.args[1] for call in read.call_args_list].count(current["verification_blob"]) == 1
    adopt = ["adopt", *binding, "--verification", path, "--selected-digest", signed["selected_digest"], "--approve", "--json"]
    path.write_bytes(canonical_json_bytes({**signed, "verdict": "changed"}))
    assert "verification" in _cli(state, capsys, *adopt, code=2)
    assert "different" in _cli(state, capsys, *recover, code=2)
    path.unlink()
    assert _cli(state, capsys, *recover) == signed
    assert _cli(state, capsys, *adopt, "--strict", code=int(expected != "adopted"))["status"] == expected
    assert not list((state.root / "tmp").iterdir())


@pytest.mark.parametrize("defect", ["verdict", "key"])
@requires_landlock
def test_receipt_authentication_rejects_rebound_blobs(staged, capsys, tmp_path, defect):
    state, doc, args = staged
    signed = _cli(state, capsys, *args, "--delta-cost=0", "--reported-cost-complete")
    current, = custody.list_optimizations(state)["decisions"]
    key = blobs.get_blob(state, current["key_blob"])
    unsigned = {k: v for k, v in signed.items() if k != "signature"}
    assert hmac.digest(key, canonical_json_bytes(unsigned), "sha256").hex() == signed["signature"]
    if defect == "verdict":
        changed = {**signed, "verdict": "rejected"}
        current["verification_blob"] = blobs.put_blob(state, canonical_json_bytes(changed))
        assert current["verification_blob"] == canonical_sha256(changed) != canonical_sha256(signed)
    else:
        current["key_blob"] = blobs.put_blob(state, b"wrong key")
    with state.transaction() as db:
        db.execute("UPDATE optimizations SET document=? WHERE id=?", (json.dumps(current), doc["id"]))
    path = tmp_path / "recovered.json"
    error = _cli(state, capsys, "receipt", "--id", doc["id"], "--expected-revision", signed["revision"],
                 "--out", path, code=2)
    assert "Invalid verification signature" in error
    assert not path.exists() and custody.list_optimizations(state)["decisions"] == [current]


@pytest.mark.parametrize("guarded", [False, True])
def test_experiment_stdout_handles_short_writes(staged, monkeypatch, guarded):
    state, doc, _ = staged
    output = bytearray()

    class ShortStream:
        def __init__(self):
            self.buffer = self

        def write(self, data):
            chunk = data[:7]
            output.extend(chunk)
            return len(chunk)

        def flush(self):
            pass

    argv = ["--home", str(state.root), "exp", "decisions", "--json"]
    monkeypatch.setattr(sys, "stdout", ShortStream())
    assert (cli.main(argv) if guarded else exp_cli.handle_exp(cli.parser().parse_args(argv))) == 0
    assert json.loads(output)["decisions"][0]["id"] == doc["id"]
    assert output.endswith(b"\n")


@requires_landlock
def test_strict_adoption_yaml_is_utf8(incident, tmp_path, capsys):
    incident[2]["proposal"]["sibling_sweep"] = "核验"
    state, doc, args = _stage(incident, tmp_path)
    path = tmp_path / "signed"
    signed = _cli(state, capsys, *args, "--delta-cost=0", "--out", path)
    command = [sys.executable, "-u", "-m", "ergora", "--home", str(state.root), "exp", "adopt", "--id", doc["id"],
               "--expected-revision", str(signed["revision"]), "--verification", str(path),
               "--selected-digest", signed["selected_digest"], "--strict"]
    result = subprocess.run(command, env={**os.environ, "PYTHONIOENCODING": "latin-1:strict"},
                            capture_output=True, timeout=20, check=False)
    assert (result.returncode, result.stderr) == (1, b"")
    verdict = yaml.safe_load(result.stdout.decode("utf-8"))
    assert verdict["status"] == "inconclusive" and verdict["sibling_sweep"] == "核验"


@pytest.mark.parametrize("unbuffered", [False, True])
@requires_landlock
def test_strict_adoption_preserves_failure_on_closed_stdout(staged, tmp_path, unbuffered):
    state, doc, args = staged
    env = {**os.environ, "PYTHONIOENCODING": "latin-1"}
    cli_args = [sys.executable, *(["-u"] if unbuffered else []), "-m", "ergora", "--home", str(state.root), "exp"]
    ledger = tmp_path / "ledger.json"
    ledger.write_bytes(canonical_json_bytes({"incremental_cost": 1, "avoided_failure": "café"}))
    verify = [*cli_args, *args, "--delta-cost=1", "--reported-cost-complete", "--ledger", str(ledger)]
    raw = subprocess.check_output(verify, env=env, timeout=20)
    signed = json.loads(raw.decode("utf-8"))
    assert signed["ledger"]["avoided_failure"] == "café" and raw == canonical_json_bytes(signed) + b"\n"
    binding = ["--id", doc["id"], "--expected-revision", str(signed["revision"])]
    assert subprocess.check_output([*cli_args, "receipt", *binding], env=env, timeout=20) == raw
    path = tmp_path / "signed"
    path.write_bytes(raw)
    command = [*cli_args, "adopt", *binding, "--verification", str(path),
               "--selected-digest", signed["selected_digest"], "--strict", "--json"]
    reader, writer = os.pipe()
    os.close(reader)
    with os.fdopen(writer, "wb") as stream:
        result = subprocess.run(command, env=env, stdout=stream, stderr=subprocess.PIPE, timeout=20, check=False)
    assert (result.returncode, result.stderr) == (1, b"")
    current, = custody.list_optimizations(state)["decisions"]
    assert current["status"] == "rejected" and current["revision"] == signed["revision"] + 1


@requires_landlock
def test_reopening_without_evidence_cannot_publish_a_new_packet(staged, incident, capsys, tmp_path):
    state, doc, args = staged
    signed = _cli(state, capsys, *args, "--delta-cost=1", "--reported-cost-complete", "--out", tmp_path / "signed")
    rejected = _cli(state, capsys, "adopt", "--id", doc["id"], "--expected-revision", signed["revision"],
                    "--verification", tmp_path / "signed", "--selected-digest", signed["selected_digest"], "--approve", "--json")
    assert rejected["status"] == "rejected"
    _, packet, decision = incident
    assert experience.triage_packet(state, packet=packet, policy={"decision": decision})["status"] == "rejected"
    other = experience.inspect_incidents(state, project="demo", run_ids=[packet["runs"][0]["run_id"]], milestone="next")
    with pytest.raises(ValueError, match="discriminator"):
        experience.triage_packet(state, packet=other, policy={"decision": decision})
    with state.connect() as db:
        assert not db.execute("SELECT 1 FROM artifact_blobs WHERE sha256=?", (canonical_sha256(other),)).fetchone()
        assert db.execute("SELECT count(*) FROM optimizations WHERE id GLOB 'rsi:v1:*'").fetchone()[0] == 1
    snapshots = custody.optimization_history(state, optimization_id=doc["id"], full=True)["revisions"]
    assert [v["status"] for v in snapshots] == [
        "reserved", "diagnosing", "proposed", "building", "verifying", "verifying", "rejected"]
    assert snapshots[-2]["verification_blob"] == canonical_sha256(signed)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux process generations")
def test_live_local_verifier_outlasts_lease(staged, incident):
    state, doc, _ = staged
    owner = {**process_identity.identity(os.getpid()), "host": socket.gethostname(), "nonce": "local"}
    active = {**doc, "status": "verifying", "verification_owner": owner,
              "verification_lease_expires_at": "2000-01-01T00:00:00+00:00"}
    with state.transaction() as db:
        db.execute("UPDATE optimizations SET document=? WHERE id=?", (json.dumps(active), doc["id"]))
    assert not custody._interrupted(active)
    assert custody.reserve_triage(state, project="demo", packet=incident[1]) == active
    with pytest.raises(ValueError, match="interrupted"):
        custody.reconcile_optimization(state, optimization_id=doc["id"], expected_revision=doc["revision"], resolution="retry")
    assert custody.list_optimizations(state)["decisions"] == [active]
    for key in ("start_ticks", "boot_id"):
        missing = {k: v for k, v in owner.items() if k != key}
        assert custody._interrupted({**active, "verification_owner": missing})
        assert custody._interrupted({**active, "verification_owner": {**owner, key: "different"}})


@pytest.mark.skipif(sys.platform != "linux", reason="Linux observer sharing a non-Linux hostname")
def test_same_hostname_without_process_generation_uses_lease_only(staged):
    state, doc, _ = staged
    owner = {"pid": os.getpid(), "host": socket.gethostname(), "nonce": "other"}
    scratch = state.root / "tmp" / ("rsi-" + canonical_sha256([doc["id"], owner]))
    scratch.mkdir(parents=True)
    args = {"optimization_id": doc["id"], "expected_revision": doc["revision"], "resolution": "abort"}
    for year in (2099, 2000):
        active = {**doc, "status": "verifying", "verification_owner": owner,
                  "verification_lease_expires_at": f"{year}-01-01T00:00:00+00:00"}
        with state.transaction() as db:
            db.execute("UPDATE optimizations SET document=? WHERE id=?", (json.dumps(active), doc["id"]))
        if year == 2099:
            with pytest.raises(ValueError, match="interrupted"):
                custody.reconcile_optimization(state, **args)
        else:
            assert custody.reconcile_optimization(state, **args)["status"] == "rejected"
        assert scratch.is_dir()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux generation and descriptor-relative scratch cleanup")
@pytest.mark.parametrize("change", [None, "verification_blob", "verification_owner", "status"])
def test_reconcile_releases_sqlite_during_cleanup_and_rechecks_under_lock(staged, monkeypatch, change):
    state, doc, _ = staged
    owner = {**process_identity.identity(os.getpid()), "host": socket.gethostname(), "nonce": "unwound"}
    pending = {**doc, "status": "reconciliation_required", "verification_owner": owner}
    scratch = state.root / "tmp" / ("rsi-" + canonical_sha256([doc["id"], owner]))
    scratch.mkdir(parents=True)
    with state.transaction() as db:
        db.execute("UPDATE optimizations SET document=? WHERE id=?", (json.dumps(pending), doc["id"]))
    remove = custody.remove_tree_at
    lock = state.root / ".rsi-cleanup.lock"

    def concurrent_writer(directory, name):
        with pytest.raises(BlockingIOError, match="Errno"), file_lock(lock, blocking=False):
            pytest.fail("Removal must hold the cleanup mutex")
        with State(state.root, existing_only=True).transaction(timeout=0) as db:
            db.execute("INSERT INTO projects VALUES ('independent','{}')")
            if change:
                db.execute("UPDATE optimizations SET document=? WHERE id=?",
                           (json.dumps({**pending, change: "changed"}), doc["id"]))
        return remove(directory, name)

    monkeypatch.setattr(custody, "remove_tree_at", concurrent_writer)
    options = {"optimization_id": doc["id"], "expected_revision": doc["revision"], "resolution": "retry"}
    if change:
        with pytest.raises(ValueError, match="changed during cleanup"):
            custody.reconcile_optimization(state, **options)
        assert custody.list_optimizations(state)["decisions"] == [{**pending, change: "changed"}]
    else:
        assert custody.reconcile_optimization(state, **options)["status"] == "reserved"
    assert state.project("independent") == {} and not scratch.exists()
    with file_lock(lock, blocking=False):
        assert lock.is_file()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux PID generation, flock and SIGKILL")
def test_reconcile_killed_between_removal_and_commit_retains_owner(staged, capsys):
    state, doc, _ = staged
    owner = {**process_identity.identity(os.getpid()), "host": socket.gethostname(), "boot_id": "previous-boot"}
    pending = {**doc, "status": "verifying", "verification_owner": owner}
    scratch = state.root / "tmp" / ("rsi-" + canonical_sha256([doc["id"], owner]))
    scratch.mkdir(parents=True)
    with state.transaction() as db:
        db.execute("UPDATE optimizations SET document=? WHERE id=?", (json.dumps(pending), doc["id"]))
    args = ["reconcile", "--id", doc["id"], "--expected-revision", str(doc["revision"]), "--resolution", "retry", "--json"]
    command = [sys.executable, "-m", "ergora", "--home", str(state.root), "exp", *args]
    # Hold the writer so the child can remove scratch but cannot commit its retry.
    with state.transaction(), subprocess.Popen(command) as child:
        try:
            deadline = time.monotonic() + 12
            while scratch.exists():
                assert child.poll() is None and time.monotonic() < deadline
                time.sleep(0.02)
            with (pytest.raises(BlockingIOError, match="Errno"),
                  file_lock(state.root / ".rsi-cleanup.lock", blocking=False)):
                pytest.fail("The mutex must still be held while waiting for SQLite")
        finally:
            child.kill()
            child.wait(timeout=10)
    assert custody.list_optimizations(state)["decisions"] == [pending]
    retried = _cli(state, capsys, *args)
    assert retried["status"] == "reserved" and retried["revision"] == doc["revision"] + 1


_CACHE = """from pathlib import Path
cache = Path("cache")
cache.mkdir()
(cache / "item").touch(mode=0o444)
"""


def _restrict_cache(cache):
    # Only the host can chmod a populated directory under the offline replay policy.
    for mode in (0o111, 0o000):
        nested = cache / oct(mode)
        nested.mkdir()
        (nested / "item").touch(mode=mode)
        nested.chmod(mode)
    cache.chmod(0o555)


@requires_landlock
def test_verifier_cleans_nonempty_readonly_cache(staged, capsys, monkeypatch):
    from ergora.runtime.process import processes

    run = processes.run

    def restrict_output(argv, output, *args, **kwargs):
        result = run(argv, output, *args, **kwargs)
        _restrict_cache(output / "cache")
        return result

    monkeypatch.setattr(processes, "run", restrict_output)
    state, _, args = staged
    verifier = Path(args[-1])
    verifier.write_text(_CACHE + verifier.read_text())
    assert _cli(state, capsys, *args, "--delta-cost=0", "--reported-cost-complete")["verdict"] == "eligible"
    assert not list((state.root / "tmp").iterdir())


@pytest.mark.skipif(sys.platform != "linux", reason="Linux PID generation and SIGKILL recovery")
@pytest.mark.parametrize("resolution", ["retry", "abort"])
@requires_landlock
def test_direct_reconcile_after_owner_kill(staged, capsys, resolution):
    state, doc, args = staged
    root = state.root / "tmp"
    other = root / "rsi-unrelated"
    other.mkdir(parents=True)
    Path(args[-1]).write_text(_CACHE + "import time\nPath('ready').touch()\ntime.sleep(30)\n")
    command = [sys.executable, "-m", "ergora", "--home", str(state.root), "exp", *args, "--delta-cost=0"]
    with subprocess.Popen(command) as child:
        try:
            deadline = time.monotonic() + 15
            while not list(root.glob("rsi-*/before/output/ready")):
                assert child.poll() is None and time.monotonic() < deadline
                time.sleep(0.02)
            active, = custody.list_optimizations(state)["decisions"]
            assert active["status"] == "verifying" and active["verification_owner"]["pid"] == child.pid
            reconcile = ["reconcile", "--id", doc["id"], "--expected-revision", active["revision"],
                         "--resolution", resolution, "--json"]
            assert "interrupted" in _cli(state, capsys, *reconcile, code=2)
            scratch, = set(root.iterdir()) - {other}
            assert (scratch / "before" / "candidate").read_bytes() == b"old"
            assert (scratch / "before" / "output" / "cache" / "item").is_file()
            _restrict_cache(scratch / "before" / "output" / "cache")
            (scratch / "external").symlink_to(other, target_is_directory=True)
            other.chmod(0o750)
        finally:
            child.kill()
            child.wait(timeout=10)
    result = _cli(state, capsys, *reconcile)
    assert result["status"] == ("reserved" if resolution == "retry" else "rejected")
    assert result["revision"] == active["revision"] + 1
    assert list(root.iterdir()) == [other]
    assert other.stat().st_mode & 0o777 == 0o750
    assert "revision" in _cli(state, capsys, *reconcile, code=2)


@requires_landlock
def test_replay_rejects_socket_creation(staged, capsys):
    state, _, args = staged
    Path(args[-1]).write_text("""import errno, socket, sys
from pathlib import Path
if Path(sys.argv[1]).read_bytes() == b"old":
    sys.exit(1)
try:
    socket.socket()
except PermissionError as error:
    sys.exit(73 if error.errno == errno.EPERM else 74)
""")
    receipt = _cli(state, capsys, *args, "--reported-cost-complete", "--delta-cost=0")
    assert receipt["exit_codes"] == {"before": 1, "after": 73, "control": 73}
    assert receipt["verdict"] == "rejected"


def test_replay_preserves_network_policy_on_newer_landlock(tmp_path, monkeypatch):
    monkeypatch.setattr(landlock, "probe_landlock", lambda: landlock.LandlockProbe(True, 4, "linux", "x86_64", 8191, ""))
    work = tmp_path / "work"
    output = work / "output"
    output.mkdir(parents=True)
    path = tmp_path / "policy.json"
    argv = rsi_artifacts._command(work / "verify.py", work / "candidate", "replay", output, policy_file=path)
    policy = json.loads(path.read_bytes())
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o400
    assert policy["restrict_tcp_network"] is True and policy["min_abi"] == 4
    assert argv[argv.index("--policy-json") + 1] == str(path)
    assert argv[argv.index("--seccomp-profile") + 1] == "acceptance"
