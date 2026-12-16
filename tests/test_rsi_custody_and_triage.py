"""Offline ERG2 custody with synthetic attempt receipts and real child processes."""

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from ergora.autopilot import observer_input
from ergora.identity import canonical_json_bytes, canonical_sha256, sha256_bytes
from ergora.improvement import rsi_custody as rsi
from ergora.interfaces import cli
from ergora.operations import experience
from ergora.storage.blobs import get_blob, put_blob
from ergora.storage.state import SCHEMA_VERSION, State, now

_ROOT = Path(__file__).resolve().parents[1]
_NODE = "root/audit"
_FIRST = "a" * 16
_TARGET = "Transient review interruption"


def _cli(state, capsys, *args):
    assert cli.main(["--home", str(state.root), "exp", *map(str, args), "--json"]) == 0
    result = capsys.readouterr()
    assert not result.err
    return json.loads(result.out)


def _seed(state, rid, *, digest=None, failure=None, workflow="review"):
    status = "failed" if failure else "completed"
    stamp = now()
    run = {"run_id": rid, "project": "demo", "workflow": {"id": workflow}, "selected_digest": digest,
           "created_at": stamp, "status": status}
    with state.transaction() as db:
        db.execute("INSERT INTO autopilot_runs(run_id,project,status,document,updated_at) VALUES(?,?,?,?,?)",
                   (rid, "demo", status, json.dumps(run), stamp))
        for seq in range(1, 5 if failure else 3):
            kind = "leaf_dispatched" if seq % 2 else ("leaf_failed" if failure else "leaf_completed")
            details = {"agent_run_id": rid + str((seq + 1) // 2), "node": _NODE, "round": 1}
            if kind == "leaf_dispatched":
                details["input_digest"] = canonical_sha256("same input")
            elif failure:
                details["error"] = failure
            event = {"event": kind, "details": details, "timestamp": stamp, "seq": seq, "run_id": rid}
            db.execute("INSERT INTO autopilot_events VALUES(?,?,?,?,?)", (rid, seq, kind, stamp, json.dumps(event)))


@pytest.fixture
def state(tmp_path, monkeypatch):
    state = State(tmp_path / "state")
    with state.transaction() as db:
        db.execute("INSERT INTO projects VALUES(?,?)", ("demo", '{"id":"demo"}'))
    _seed(state, _FIRST, failure=_TARGET)

    def synthetic_receipts(state, rid, *, project):
        with state.connect() as db:
            rows = db.execute("SELECT document FROM autopilot_events WHERE run_id=? AND event='leaf_failed'", (rid,))
            attempts = [{"attempt": json.loads(row[0])["details"]["agent_run_id"], "round": 1, "node": _NODE,
                         "verified": True, "status": "failed"} for row in rows]
        return {"attempts": attempts, "captures": [], "settlements": [], "completeness": "verified"}

    monkeypatch.setattr(observer_input, "read_incident_projection", synthetic_receipts)
    return state


@pytest.fixture
def packet(state):
    return experience.inspect_incidents(state, project="demo", run_ids=[_FIRST], milestone="one")


@pytest.fixture
def replay(tmp_path):
    before, after, verifier = (tmp_path / name for name in ("old", "new", "probe"))
    before.write_bytes(b"old")
    after.write_bytes(b"new")
    verifier.write_text("""import sys
from pathlib import Path
if not sys.flags.isolated:
    sys.exit(2)
sys.exit(int(Path(sys.argv[1]).read_bytes() == b'old'))
""")
    return rsi.CandidateReplay(verifier, before, after, True, 0)


def _proposal(packet, replay):
    group = next(g for g in packet["incidents"] if g["taxonomy"] == "infra_host_defect")
    return {"layer": "L4", "cluster_key": group["cluster_key"], "causal_signature": "identical reviewer retry",
            "target_identity": "autopilot retry diagnostic", "intervention_class": "repair",
            "canonical_intervention": {"action": "retain previous attempt under capacity pressure"},
            "applicability_scope": {"workflow": "review", "node": _NODE},
            "incumbent_digest": sha256_bytes(replay.before.read_bytes()),
            "sibling_sweep": "grep _without_retry_diagnostic in autopilot. One caller. Checked workspace, blind and wait."}


def _stage(state, packet, replay, **updates):
    proposal = {**_proposal(packet, replay), **updates}
    doc = rsi.reserve_triage(state, project="demo", packet=packet)
    return rsi.record_triage_decision(state, optimization_id=doc["id"], expected_revision=doc["revision"],
                                      decision_kind="RsiProposal", proposal=proposal)


def _verify(state, doc, replay):
    return rsi.verify_candidate_in_subprocess(state, optimization_id=doc["id"], expected_revision=doc["revision"],
                                              replay=replay)


def _submit(state, receipt, approve=True):
    return rsi.record_verification_and_adopt(state, optimization_id=receipt["optimization_id"],
        expected_revision=receipt["revision"], verification_receipt=receipt,
        selected_digest=receipt["selected_digest"], operator_approved=approve)


def _retry_replay(replay):
    # Reconstruct the old omission. The candidate is the actual module, loaded only by the child.
    replay.before.write_text("""from ergora.autopilot import _tasks
def _fit_leaf_task(run, composition, leaf, context):
    return _tasks.build_leaf_task({**run, "node_states": {}}, leaf)
""")
    replay.verifier.write_text(f"""import runpy, sys
sys.path.insert(0, {str(_ROOT / 'src')!r})
from ergora.autopilot import _projections, _routing, _task_context
from ergora.definitions.workflows import PromptCapacityError

def capacity(run, composition, path, sizing, **kwargs):
    if len(sizing[0].content) > sizing[1]:
        raise PromptCapacityError("tight")

_routing._check_compiled_prompt_capacity = capacity
_task_context._opening_task = lambda *args, **kwargs: _routing.LeafTask(b"review", None)
leaf = dict(path="audit", role="reviewer", depends_on=[])
ctx = dict(round=1, previous_run_id="a"*32, reason="x"*180)
nodes = dict(audit=dict(retry_context=ctx)) if sys.argv[2] == "replay" else {{}}
run = dict(config=dict(budget=dict(max_prompt_bytes=150)), round=1, projection_policy=_projections.PROJECTION_POLICY_V1,
           node_states=nodes, initial_context={{}}, leaves=[leaf])
fit = runpy.run_path(sys.argv[1])["_fit_leaf_task"]
task = fit(run, {{}}, leaf, ([], {{}}, None))
if nodes:
    sys.exit(int(task.content == b"review" or not task.retry_diagnostic_sha256))
sys.exit(int(task.content != b"review"))
""")
    return replace(replay, after=_ROOT / "src/ergora/autopilot/_tasks.py")


def test_cbug5_zero_gpu_pilot(state, tmp_path, capsys, replay):
    replay = _retry_replay(replay)
    clusters = _cli(state, capsys, "failures", "--project", "demo")["clusters"]
    assert any(c["taxonomy"] == "infra_host_defect" and c["actionable"] for c in clusters)
    packet = _cli(state, capsys, "inspect", "--run", _FIRST, "--milestone", "one", "--out", tmp_path, "--project", "demo")
    policy = tmp_path / "policy.json"
    policy.write_bytes(canonical_json_bytes({"campaign_budget": {"tokens": 200, "wall_seconds": 100},
        "decision": {"decision_kind": "RsiProposal", "proposal": _proposal(packet, replay)}}))
    args = ("triage", "--packet", tmp_path / "incident-packet.json", "--policy", policy, "--budget-ratio", "0.05")
    staged = _cli(state, capsys, *args)
    assert staged == _cli(state, capsys, *args, "--project", "demo")
    assert staged["budget"]["tokens"] == 10 and staged["budget"]["wall_seconds"] == 5
    assert staged["triage"] == {"mode": "task-mcp", "skill": "ergora-rsi-triage", "shell": False, "write": [], "network": []}
    assert staged["builder"] == {"preset": "dev-loop", "args": ["--no-advance", "--acceptance-isolation", "detached-worktree"],
                                 "auto_accept": False, "final_accept": "human", "acceptance_isolation": "detached-worktree"}
    assert staged["status"] == "proposed" and staged["layer"] == "L4" and not staged["execution_authorized"]
    assert json.loads(get_blob(state, staged["packet_blob"])) == packet
    receipt = _verify(state, staged, replay)
    assert receipt["exit_codes"] == {"before": 1, "after": 0, "control": 0}
    path = tmp_path / "receipt.json"
    path.write_bytes(canonical_json_bytes(receipt))
    oid, selected = staged["id"], receipt["selected_digest"]
    assert selected == sha256_bytes(replay.after.read_bytes())
    adopted = _cli(state, capsys, "adopt", "--id", oid, "--expected-revision", receipt["revision"],
                   "--verification", path, "--selected-digest", selected, "--approve")
    assert adopted["status"] == "adopted" and json.loads(get_blob(state, adopted["verification_blob"])) == receipt
    assert _cli(state, capsys, "decisions", "--project", "demo")["decisions"] == [adopted]
    _seed(state, "b"*16, digest=selected, workflow="other", failure=_TARGET)
    _seed(state, "c"*16, digest="a"*64, failure=_TARGET)
    assess = ("assess", "--id", oid)
    empty = _cli(state, capsys, *assess)
    assert empty["status"] == "adopted" and empty["assessment"] == "insufficient_exposure"
    assert empty["eligible_exposures"] == 0 and empty["target_failure_rate"] is None
    _seed(state, "d"*16, digest=selected)
    clean = _cli(state, capsys, *assess)
    assert clean["status"] == "observed" and clean["verified_completion_rate"] == 1
    _seed(state, "e"*16, digest=selected, failure=_TARGET)
    recurrence = _cli(state, capsys, *assess)
    assert recurrence["eligible_exposures"] == 2 and recurrence["target_failure_rate"] == 0.5
    assert recurrence["status"] == "demotion_recommended" and recurrence["selected_digest"] == selected
    reverted = _cli(state, capsys, "revert", "--id", oid, "--expected-revision", recurrence["revision"], "--reason", "recurrence")
    assert reverted["status"] == "reverted" and reverted["selected_digest"] == staged["incumbent_digest"]
    with pytest.raises(ValueError, match="discriminator"):
        rsi.check_hypothesis_allowed(state, project="demo", hypothesis_key=staged["hypothesis_key"])


@pytest.mark.parametrize(("options", "expected"), [
    ({"reported_cost_complete": False}, "inconclusive"), ({"delta_cost": -1}, "adopted"),
    ({"delta_cost": 2}, "rejected"), ({"delta_cost": 2, "path_b_authorized": True}, "rejected"),
    ({"delta_cost": 2, "ledger": {"incremental_cost": 2, "avoided_failure": _TARGET}}, "rejected"),
    ({"delta_cost": 2, "path_b_authorized": True, "ledger": {"incremental_cost": 2, "avoided_failure": _TARGET}}, "adopted"),
])
def test_promotion_ratchet(state, packet, replay, options, expected):
    proposal = _stage(state, packet, replay)
    receipt = _verify(state, proposal, replace(replay, **options))
    assert _submit(state, receipt)["status"] == expected


def test_no_implicit_adoption_or_modified_receipts(state, packet, replay):
    proposal = _stage(state, packet, replay)
    receipt = _verify(state, proposal, replay)
    for field in ("verifier_immutable", "child_process_isolated", "reported_cost_complete"):
        with pytest.raises(ValueError, match="verification"):
            _submit(state, {**receipt, field: False})
    with pytest.raises(ValueError, match="verification"):
        _submit(state, {**receipt, "selected_digest": "9"*64})
    eligible = _submit(state, receipt, False)
    assert eligible["status"] == "eligible" and "adopted_at" not in eligible
    args = {"optimization_id": proposal["id"], "expected_revision": eligible["revision"],
            "selected_digest": receipt["selected_digest"]}
    with pytest.raises(ValueError, match="approval"):
        rsi.adopt_optimization(state, **args, operator_approved=False)
    assert rsi.adopt_optimization(state, **args, operator_approved=True)["status"] == "adopted"
    with pytest.raises(ValueError, match="revision"):
        rsi.adopt_optimization(state, **args, operator_approved=True)


def test_modified_verifier_and_negative_history(state, packet, replay):
    replay.verifier.write_text("from pathlib import Path\nPath(__file__).write_text('changed')\n" + replay.verifier.read_text())
    staged = _stage(state, packet, replay)
    receipt = _verify(state, staged, replay)
    assert not receipt["verifier_immutable"] and _submit(state, receipt)["status"] == "rejected"
    other = experience.inspect_incidents(state, project="demo", run_ids=[_FIRST], milestone="two")
    for invalid in (None, {}, {"kind": "mechanism_verified"}, {"kind": "later_run", "evidence_digest": "1"*64}):
        with pytest.raises(ValueError):
            _stage(state, other, replay, causal_discriminator=invalid)
    discriminator = {"kind": "prior_eval_defect", "evidence_digest": put_blob(state, b"verifier changed")}
    reopened = _stage(state, other, replay, causal_discriminator=discriminator)
    assert reopened["hypothesis_key"] == staged["hypothesis_key"] and reopened["id"] != staged["id"]


def test_reservation_seal_revision_and_crash_recovery(state, packet, replay):
    assert SCHEMA_VERSION == 2
    for bad in ({"execution_authorized": True}, {"incident_id": "0"*64}, {"packet_sha256": "0"*64}, {"project": "other"}):
        with pytest.raises(ValueError):
            rsi.reserve_triage(state, project="demo", packet={**packet, **bad})
    for ratio in (0, -1, 0.051, True, float("nan")):
        with pytest.raises(ValueError, match="budget"):
            rsi.reserve_triage(state, project="demo", packet=packet, policy={"budget_ratio": ratio})
    assert not rsi.list_optimizations(state)["decisions"]
    doc = rsi.reserve_triage(state, project="demo", packet=packet)
    assert doc == rsi.reserve_triage(state, project="demo", packet=packet)
    assert doc["id"] == rsi.optimization_id("demo", "one", packet["incident_id"], canonical_sha256({}))
    proposal = _stage(state, packet, replay)
    replay.verifier.write_text("import time\ntime.sleep(30)")
    with pytest.raises(TimeoutError):
        rsi.verify_candidate_in_subprocess(state, optimization_id=doc["id"], expected_revision=proposal["revision"],
                                           replay=replay, timeout=0.2)
    recovered = rsi.reserve_triage(state, project="demo", packet=packet)
    assert recovered["status"] == "reconciliation_required" and recovered["interrupted"] == "verifying"
    assert recovered == rsi.reserve_triage(state, project="demo", packet=packet)


@pytest.mark.parametrize("case", [
    ("L1", "constraint", "template-forge"), ("L2", "skill", "template-forge"),
    ("L2", "tool", "dev-loop"), ("L3", "topology", "template-forge"),
])
def test_builder_selection(state, packet, replay, case):
    layer, kind, builder = case
    assert _stage(state, packet, replay, layer=layer, intervention_class=kind)["builder"]["preset"] == builder


def test_no_change_single_layer_and_key_stability(state, packet, replay):
    for layer in ("L5", ["L1", "L4"]):
        with pytest.raises(ValueError, match="layer"):
            _stage(state, packet, replay, layer=layer)
    doc = rsi.reserve_triage(state, project="demo", packet=packet)
    args = {"optimization_id": doc["id"], "expected_revision": doc["revision"], "decision_kind": "NoChange"}
    with pytest.raises(ValueError):
        rsi.record_triage_decision(state, **args, reason="skip")
    result = rsi.record_triage_decision(state, **args, reason="not_reproduced")
    assert result["status"] == "no_change" and "builder" not in result
    with pytest.raises(ValueError, match="revision"):
        rsi.record_triage_decision(state, **args, reason="already_fixed")
    change = {"action": "compact"}
    noisy = {**change, "run_id": "abc", "timestamp": now(), "description": "other words", "commit": "irrelevant"}
    assert rsi.hypothesis_key("same  cause", "retry", "tool", change, "review") == rsi.hypothesis_key(
        "same cause", "retry", "tool", noisy, "review")


@pytest.mark.parametrize(("error", "expected"), [
    ("without a verified task-mcp read receipt", "infra_agent_caused"),
    ("incomplete mandatory resource coverage", "infra_agent_caused"),
    ("missing task-mcp read receipt", "infra_agent_caused"),
    ("native process cleanup unconfirmed", "infra_host_defect"),
])
def test_production_failure_classes(state, error, expected):
    _seed(state, "f"*16, failure=error)
    clusters = experience.cluster_failures(state)["clusters"]
    assert next(g for g in clusters if g["signature"] == error)["taxonomy"] == expected


def test_triage_skill_sync():
    presets = _ROOT / "src/ergora/data/presets"
    body = (presets / "skills/ergora-rsi-triage/SKILL.md").read_bytes()
    assert len(body) <= 2500 and b"\r" not in body and body.endswith(b"\n")
    subprocess.run([sys.executable, str(_ROOT / "scripts/dev/sync_presets.py"), "--check", "--baseline", str(presets)],
                   check=True, timeout=60)


def test_recovered_verification_and_superseded_rollback(state, packet, replay):
    first = _stage(state, packet, replay)
    receipt = _verify(state, first, replay)
    recovered = rsi.reserve_triage(state, project="demo", packet=packet)
    assert recovered["status"] == "verifying" and json.loads(get_blob(state, recovered["verification_blob"])) == receipt
    eligible = _submit(state, receipt, False)
    adopted = rsi.record_verification_and_adopt(state, optimization_id=first["id"], expected_revision=eligible["revision"],
        verification_receipt=receipt, selected_digest=receipt["selected_digest"], operator_approved=True)
    second = experience.inspect_incidents(state, project="demo", run_ids=[_FIRST], milestone="next")
    replay.before.write_bytes(replay.after.read_bytes())
    replay.after.write_bytes(b"newer")
    replay.verifier.write_text(replay.verifier.read_text().replace("b'old'", "b'new'"))
    replacement = _stage(state, second, replay, canonical_intervention="remove source")
    updated = _submit(state, _verify(state, replacement, replay))
    assert updated["status"] == "adopted"
    with pytest.raises(ValueError, match="active"):
        rsi.revert_adoption(state, optimization_id=first["id"], expected_revision=adopted["revision"], reason="late")
    restored = rsi.revert_adoption(state, optimization_id=updated["id"], expected_revision=updated["revision"], reason="failed")
    assert restored["selected_digest"] == adopted["selected_digest"]


def test_sealed_packet_cannot_upgrade_unverified_incident(state, packet, replay, monkeypatch):
    reserved = experience.triage_packet(state, packet=packet)
    assert reserved["status"] == "reserved" and reserved["triage"]["shell"] is False
    monkeypatch.setattr(observer_input, "read_incident_projection", lambda *a, **kw: {
        "attempts": [], "captures": [], "settlements": [], "completeness": "incomplete"})
    with pytest.raises(ValueError, match="verified source"):
        experience.triage_packet(state, packet=packet)
    incomplete = experience.inspect_incidents(state, project="demo", run_ids=[_FIRST], milestone="unverified")
    with pytest.raises(ValueError, match="admitted"):
        _stage(state, incomplete, replay)
    assert experience.triage_packet(state, packet=incomplete)["reason"] == "insufficient_evidence"
