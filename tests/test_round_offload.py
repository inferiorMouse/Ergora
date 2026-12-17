"""Round storage, checkpoint recovery, and accepted handoff replay."""

import copy
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path

import pytest
from fixtures import autopilot_support as persistence
from fixtures.workflow_support import canonical as canonical_json_bytes
from fixtures.workflow_support import definition, imported, leaf
from fixtures.workflow_support import sha as canonical_sha256

from ergora.autopilot import handoff
from ergora.autopilot.coordination import engine
from ergora.autopilot.inputs import _admission, _grants, _snapshots
from ergora.autopilot.policy._types import MAX_RUN_STATE_BYTES, ExecContext
from ergora.autopilot.prompts import _tickets
from ergora.autopilot.settlement import _decisions, _progression
from ergora.autopilot.state import _checkpoints, _owner_receipts, _projections, _rounds, _store
from ergora.configuration import projects
from ergora.definitions import workflows
from ergora.storage.state import State


def _run(state):
    directory = _store.run_dir(state, "abcdef012345", create=True)
    leaves = [{"path": f"root/analysis-{i}"} for i in range(8)]
    run = {
        "schema_version": 1, "kind": "autopilot-run", "run_id": directory.name, "round": 1,
        "render_policy": workflows.RENDER_POLICY, "projection_policy": _projections.PROJECTION_POLICY_V1,
        "dependency_graph_version": 2,
        "config": {"budget": {"max_rounds": 51}}, "round_history": [], "feedback_notes": [],
        "leaves": leaves, "node_states": _admission.initial_node_states(leaves),
    }
    return directory, persistence.seed_run(directory, run)


def _revise(ctx, run, partial):
    if partial:
        run["pending_decision"] = {"phase": "after", "node": "root/analysis-0", "short_node": "analysis-0"}
        _decisions.apply_node_decision(ctx, run, _checkpoints.DecisionRequest("revise", "Review evidence", ()))
    else:
        _progression.begin_next_round(run, source="operator-acceptance", note="Review evidence")


def test_twenty_review_rounds_share_archived_headers_across_both_histories(tmp_path):
    state = State(tmp_path / "data")
    directory, run = _run(state)
    changes = {f"src/module{i}.py": {"before": "a" * 40, "after": "b" * 40} for i in range(500)}
    rounds = [{"candidate_head": f"{i:040x}", "changes": changes,
               "reviews": [{"reviewer_instance": "root/a", "run_id": str(i)}]} for i in range(20)]
    run.update(initial_context={"prior_review": rounds[:-1]}, acceptance_report={"review_ledger": {"rounds": rounds}})
    assert len(canonical_json_bytes(run)) > MAX_RUN_STATE_BYTES
    _store.save_run_state(directory, run)
    doc = persistence.document(directory)
    refs = doc["acceptance_report"]["review_ledger"]["rounds"]
    assert doc["initial_context"]["prior_review"] == refs[:-1]
    assert len(refs) == 20 and all(len(ref) == 4 and ref["storage"] == "review_round_blob" for ref in refs)
    assert len(canonical_json_bytes(doc)) < 16_384
    assert len(list((directory / "review-rounds").glob("round-*.json"))) == 20
    assert len(list((directory / "review-rounds").glob("review-*.json"))) == 20
    _, loaded = _store.load_run_state(state, directory.name)
    assert loaded["acceptance_report"]["review_ledger"]["rounds"] == rounds
    assert loaded["initial_context"]["prior_review"] == rounds[:-1]


def test_fifty_archived_rounds_keep_the_state_bounded(tmp_path):
    state = State(tmp_path / "data")
    directory, run = _run(state)
    context = ExecContext(state, directory, None, None, None)
    originals = []
    for number in range(1, 51):
        for path, node in run["node_states"].items():
            node.update(status="completed", completed_round=number, response_excerpt=f"{number} {path} " + "x" * 6500)
        run["benchmark_sha256"] = canonical_sha256(number)
        run["artifact_handles"] = [canonical_sha256(["trace", number])]
        nodes = copy.deepcopy(run["node_states"])
        _revise(context, run, number % 2 == 1)
        entry = run["round_history"][-1]
        assert entry["node_states"] == nodes
        originals.append(entry)
        run = _store.save_run_state(directory, run)

    assert len(canonical_json_bytes(originals)) > MAX_RUN_STATE_BYTES
    raw_state = canonical_json_bytes(persistence.document(directory))
    assert len(raw_state) < 65_536
    refs = json.loads(raw_state)["round_history"]
    assert len(list((directory / "rounds").iterdir())) == len(refs) == 50
    for number, (ref, original) in enumerate(zip(refs, originals, strict=True), 1):
        digest = canonical_sha256(original)
        assert ref == {
            "schema_version": 1, "storage": "round_blob", "round": number, "partial": number % 2 == 1,
            "completed_at": original["completed_at"], "blob_sha256": digest,
            "blob_relpath": f"rounds/round-{number:04d}-{digest[:12]}.json",
            "benchmark_sha256": canonical_sha256(number), "artifact_handles": [canonical_sha256(["trace", number])],
        }
        path = directory / ref["blob_relpath"]
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
        assert _rounds.load_round_history_entry(directory, ref) == original
        if os.name != "nt":
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert _store.load_run_state(state, run["run_id"])[1]["round_history"] == originals
    shutil.rmtree(directory / "rounds")


def _write_state(directory, doc):
    persistence.replace_document(directory, doc)


def _replace_with_link(selected, destination):
    moved = selected.rename(destination)
    try:
        selected.symlink_to(moved, target_is_directory=moved.is_dir())
    except OSError:
        if os.name != "nt":
            raise
        pytest.skip("Creating symlinks requires Windows developer mode or suitable privileges")


@pytest.mark.parametrize("damage", [
    "tamper", "missing", "symlink", "linked_directory", "escape", "relocated", "noncanonical",
    "round", "partial", "timestamp", "order", "missing_tag", "unknown_tag", "inline",
])
def test_round_references_fail_closed(tmp_path, damage):
    state = State(tmp_path / "data")
    directory, run = _run(state)
    _progression.begin_next_round(run, source="operator-acceptance", note="Review")
    _store.save_run_state(directory, run)
    doc = json.loads(canonical_json_bytes(persistence.document(directory)))
    ref, = doc["round_history"]
    path = directory / ref["blob_relpath"]
    if damage == "tamper":
        path.write_bytes(path.read_bytes().replace(b"pending", b"waiting", 1))
    elif damage == "missing":
        path.unlink()
    elif damage in ("symlink", "linked_directory"):
        _replace_with_link(path if damage == "symlink" else path.parent, tmp_path / "elsewhere")
    elif damage == "escape":
        ref["blob_relpath"] = "../outside"
    elif damage == "relocated":
        path.rename(directory / "rounds" / "elsewhere.json")
        ref["blob_relpath"] = "rounds/elsewhere.json"
    elif damage in ("missing_tag", "unknown_tag"):
        ref.pop("storage")
        if damage == "unknown_tag":
            ref["storage"] = "unknown"
    elif damage == "inline":
        doc["round_history"] = [json.loads(path.read_bytes())]
    elif damage == "order":
        doc["round_history"].append(dict(ref))
    elif damage in ("partial", "timestamp"):
        ref["partial" if damage == "partial" else "completed_at"] = True
    else:
        raw = path.read_bytes() + b"\n" if damage == "noncanonical" else canonical_json_bytes({**json.loads(path.read_bytes()), "round": 2})
        ref["blob_sha256"] = hashlib.sha256(raw).hexdigest()
        ref["blob_relpath"] = f"rounds/round-0001-{ref['blob_sha256'][:12]}.json"
        (directory / ref["blob_relpath"]).write_bytes(raw)
    _write_state(directory, doc)
    with pytest.raises(_rounds.RoundHistoryError):
        _store.load_run_state(state, directory.name)
    with pytest.raises(ValueError, match="round blob|symlink|reparse"):
        handoff.export_execution_handoff(state, directory.name, kind="development-work")


def test_failed_archive_sync_leaves_previous_state_and_retries_exclusively(tmp_path, monkeypatch):
    state = State(tmp_path / "data")
    directory, run = _run(state)
    _store.save_run_state(directory, run)
    initial = canonical_json_bytes(persistence.document(directory))
    _progression.begin_next_round(run, source="operator-acceptance", note="Review")
    sync = _rounds.fsync_directory

    def fail_sync(path, **kwargs):
        if path == directory / "rounds":
            raise OSError("archive sync interrupted")
        sync(path, **kwargs)

    with monkeypatch.context() as cut:
        cut.setattr(_rounds, "fsync_directory", fail_sync)
        with pytest.raises(OSError, match="sync interrupted"):
            _store.save_run_state(directory, run)
    assert canonical_json_bytes(persistence.document(directory)) == initial
    path, = (directory / "rounds").iterdir()
    original = path.read_bytes()
    path.write_bytes(b"{}")
    with pytest.raises(ValueError, match="immutable"):
        _store.save_run_state(directory, run)
    assert path.read_bytes() == b"{}"
    assert canonical_json_bytes(persistence.document(directory)) == initial
    path.write_bytes(original)
    _store.save_run_state(directory, run)
    assert _store.load_run_state(state, directory.name)[1]["round_history"] == run["round_history"]


@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize("damage", ["missing", "prior_review", "rounds", "prior_adjudications", "adjudications", True, 1.0])
def test_stop_fences_the_current_attempt_with_damaged_history(tmp_path, monkeypatch, active, damage):
    state = State(tmp_path / "data")
    directory, run = _run(state)
    _progression.begin_next_round(run, source="operator-acceptance", note="Review")
    run.update(status="running", pending_decision=None, admission={"tool_bindings": {"root/measure": {}}},
               in_flight_leaves=[{"node": "root/measure", "agent_run_id": "original-attempt"}])
    _store.save_run_state(directory, run)
    doc = persistence.document(directory)
    if damage == "missing":
        blob, = (directory / "rounds").iterdir()
        blob.unlink()
    elif not isinstance(damage, str):
        doc["round"] = damage
    elif damage.startswith("prior_"):
        doc["initial_context"] = {damage: None}
    else:
        doc["acceptance_report"] = {"review_ledger": {damage: None}}
    _write_state(directory, doc)
    cancellations = []

    def cancel_attempt(_state, snapshot, *, cancel, measurement_provider=None):
        assert cancel and _store.stop_flag_present(directory) and measurement_provider is None
        cancellations.extend(snapshot["in_flight_leaves"])
        return {}

    monkeypatch.setattr(engine._scheduler, "refresh_tool_attempts", cancel_attempt)
    monkeypatch.setattr(engine._scheduler, "refresh_workspace_attempts", cancel_attempt)
    with _store.advance_lock(directory) if active else nullcontext(), pytest.raises(_rounds.RoundHistoryError):
        engine.stop_run(state, directory.name, reason="Cancel the original attempt")
    assert _store.read_stop_reason(directory, {}) == "Cancel the original attempt"
    assert persistence.events(directory)[-1]["event"] == "stop_requested"
    assert cancellations == run["in_flight_leaves"] * 2
    assert persistence.document(directory) == doc


@pytest.mark.skipif(os.name == "nt", reason="Windows pins the directory against rename")
def test_directory_replacement_cannot_redirect_publication(tmp_path, monkeypatch):
    state = State(tmp_path / "data")
    directory, run = _run(state)
    _store.save_run_state(directory, run)
    original = canonical_json_bytes(persistence.document(directory))
    _progression.begin_next_round(run, source="operator-acceptance", note="Review")
    publish = _rounds.write_exclusive_bytes_at

    def replace_directory(descriptor, name, raw):
        (directory / "rounds").rename(directory / "moved")
        (directory / "rounds").mkdir()
        publish(descriptor, name, raw)

    monkeypatch.setattr(_rounds, "write_exclusive_bytes_at", replace_directory)
    with pytest.raises(ValueError, match="Directory changed"):
        _store.save_run_state(directory, run)
    assert list((directory / "rounds").iterdir()) == []
    assert canonical_json_bytes(persistence.document(directory)) == original


def _start_review(base, monkeypatch, owner):
    state, reviewer, workspace = base
    repo = workspace / "project"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    projects.create(state, "demo", repo)
    doc = definition("review-proposal", [leaf("review", reviewer)])
    imported(base, doc)
    program = workspace / "codex"
    program.write_text(
        f"#!{sys.executable}\nimport json, pathlib, sys\n"
        "sys.stdin.read()\n"
        "output = pathlib.Path(sys.argv[sys.argv.index('--output-last-message') + 1])\n"
        "output.write_text(json.dumps({'summary':'Checked', 'decision':'approve', 'artifacts':{'response':'Evidence'}}))\n"
        "print(json.dumps({'type':'turn.completed'}))\n"
    )
    program.chmod(0o700)
    monkeypatch.setenv("PATH", str(workspace) + os.pathsep + os.environ["PATH"])
    config = {
        "project": "demo", "workflow": doc["id"], "goal": "Review the proposal", "mode": "text-only", "budget": {"max_rounds": 2},
        "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "high"},
    }
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(owner_receipts=owner))
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    return state, run


@pytest.mark.skipif(sys.platform != "linux", reason="Owner receipts use the Linux boot clock")
@pytest.mark.parametrize("damage", [
    "missing", "tamper", "symlink", "linked_directory", "path", "extra", "inline", "order",
    "review_missing", "review_tamper", "inline_review", "review_schema", "review_kind",
    "schema", "digest", "prior_type", "ledger_type", "noncanonical", "storage", "reviews", "invalid_json",
    "prior_review", "prior_adjudications", "rounds", "adjudications", "inline_adj", "adj_tamper", "wrong_kind",
])
def test_review_blob_damage_blocks_replay_but_preserves_stop(base, monkeypatch, tmp_path, damage):
    state, run = _start_review(base, monkeypatch, owner=True)
    run_id = run["run_id"]
    directory = _store.run_dir(state, run_id)
    prior = {"reviews": [{"reviewer_instance": "root/a", "verdict": "approve"}]}
    current = {"reviews": [{"reviewer_instance": "root/b", "verdict": "approve"}]}
    decisions = [{"finding_id": "a" * 64, "disposition": "dismissed"}]
    run["initial_context"].update(prior_review=[prior], prior_adjudications=decisions)
    run["acceptance_report"]["review_ledger"] = {"rounds": [prior, current], "adjudications": decisions}
    original = copy.deepcopy(run)
    _store.save_run_state(directory, run)
    assert run["initial_context"] == original["initial_context"]
    assert run["acceptance_report"] == original["acceptance_report"]
    clean = persistence.document(directory)
    doc = copy.deepcopy(clean)
    ledger = doc["acceptance_report"]["review_ledger"]
    ref = ledger["adjudications"][0] if damage == "adj_tamper" else ledger["rounds"][1]
    path = directory / ref["blob_relpath"]
    raw = path.read_bytes()
    header = json.loads(raw)
    if damage in ("review_missing", "review_tamper"):
        path = directory / header["reviews"][0]["blob_relpath"]
        raw = path.read_bytes()
    if damage in ("prior_review", "prior_adjudications", "rounds", "adjudications"):
        (doc["initial_context"] if damage.startswith("prior_") else ledger)[damage] = None
        doc["pending_decision"].update(expires_at_epoch=1, expires_at="1970-01-01T00:00:01Z")
        assert _checkpoints.checkpoint_is_due(doc, None)
    elif damage == "inline_adj":
        ledger["adjudications"] = decisions
    elif damage == "wrong_kind":
        ledger["adjudications"] = [ref]
    elif damage in ("missing", "review_missing"):
        path.unlink()
    elif damage in ("tamper", "adj_tamper", "review_tamper"):
        path.write_bytes(raw + b" ")
    elif damage in ("symlink", "linked_directory"):
        _replace_with_link(path if damage == "symlink" else path.parent, tmp_path / "elsewhere")
    elif damage == "path":
        ref["blob_relpath"] = ledger["rounds"][0]["blob_relpath"]
    elif damage == "extra":
        ref["extra"] = True
    elif damage == "inline":
        ledger["rounds"][1] = current
    elif damage == "order":
        ledger["rounds"].reverse()
    elif damage == "schema":
        ref["schema_version"] = True
    elif damage == "digest":
        ref["blob_sha256"] = "A" * 64
    elif damage == "prior_type":
        doc["initial_context"]["prior_review"] = {}
    elif damage == "ledger_type":
        ledger["rounds"] = ""
    else:
        nested = header["reviews"][0]
        payload = {"noncanonical": raw + b" ", "storage": b'{"reviews":[],"storage":null}',
                   "reviews": b'{"reviews":{}}', "invalid_json": b"{", "inline_review": canonical_json_bytes(current),
                   "review_schema": canonical_json_bytes({"reviews": [{**nested, "schema_version": True}]}),
                   "review_kind": canonical_json_bytes({"reviews": ledger["adjudications"]})}[damage]
        digest = hashlib.sha256(payload).hexdigest()
        ref.update(blob_sha256=digest, blob_relpath=f"review-rounds/round-{digest}.json")
        (directory / ref["blob_relpath"]).write_bytes(payload)
    _write_state(directory, doc)
    for operation in (
        lambda: _store.load_run_state(state, run_id), lambda: engine.inspect_run(state, run_id),
        lambda: engine.advance_run(state, run_id), lambda: engine.decide_run(state, run_id, "approve"),
        lambda: _owner_receipts.confirm_acceptance(directory, run),
        lambda: _owner_receipts.require_reserved(directory, {}, manifest_digest=run["manifest_digest"]),
        lambda: handoff.export_execution_handoff(state, run_id, kind="development-work"),
        lambda: engine.stop_run(state, run_id, reason="Damaged review"),
    ):
        with pytest.raises(_rounds.RoundHistoryError):
            operation()
    assert _store.read_stop_reason(directory, {}) == "Damaged review"
    assert persistence.document(directory) == doc
    if damage in ("symlink", "linked_directory"):
        link = path if damage == "symlink" else path.parent
        link.unlink()
        (tmp_path / "elsewhere").rename(link)
    elif damage in ("missing", "tamper", "adj_tamper", "review_missing", "review_tamper"):
        path.write_bytes(raw)
    _write_state(directory, clean)
    assert engine.stop_run(state, run_id, reason="Damaged review")["status"] == "stopped"


@pytest.mark.parametrize("field", ["prior_review", "rounds", "prior_adjudications", "adjudications"])
def test_invalid_review_blob_never_commits(tmp_path, field):
    directory, run = _run(State(tmp_path / "data"))
    original = persistence.document(directory)
    container = {}
    if field.startswith("prior_"):
        run["initial_context"] = container
    else:
        run["acceptance_report"] = {"review_ledger": container}
    for value in (None, {}, [1], [{}], [{"reviews": 1}], [{"reviews": [], "storage": "review_round_blob"}]):
        container[field] = value
        with pytest.raises(ValueError, match="Invalid Autopilot review"):
            _store.save_run_state(directory, run)
    payload = "x" * MAX_RUN_STATE_BYTES
    container[field] = ([{"finding_id": "a" * 64, "reason": payload}] if field.endswith("adjudications")
                        else [{"reviews": [{"reviewer_instance": "root/a", "summary": payload}]}])
    with pytest.raises(ValueError, match="blob exceeds the single-round state limit"):
        _store.save_run_state(directory, run)
    assert persistence.document(directory) == original


def _revise_review(state, run, *, advance=True):
    revise = engine.DecisionOptions(note="Check the evidence again", expected_decision_id=run["pending_decision"]["decision_id"],
                                    auto_advance=advance)
    return engine.decide_run(state, run["run_id"], "revise", revise)


def _accepted_revision(base, monkeypatch, owner):
    state, run = _start_review(base, monkeypatch, owner)
    revised = _revise_review(state, run)
    assert revised["round"] == 2 and revised["status"] == "awaiting_acceptance"
    approve = engine.DecisionOptions(expected_decision_id=revised["pending_decision"]["decision_id"])
    accepted = engine.decide_run(state, run["run_id"], "approve", approve)
    assert accepted["status"] == "completed"
    return state, accepted


@pytest.mark.skipif(sys.platform != "linux", reason="Owner receipts use the Linux boot clock")
def test_owner_projection_and_handoff_replay_verify_the_archived_round(base, monkeypatch):
    state, run = _accepted_revision(base, monkeypatch, owner=True)
    directory, loaded = _store.load_run_state(State(state.root, read_only=True), run["run_id"])
    assert loaded == run
    ref, = persistence.document(directory)["round_history"]
    assert ref["storage"] == "round_blob" and "node_states" not in ref
    blob = directory / ref["blob_relpath"]
    assert json.loads(blob.read_bytes()) == run["round_history"][0]
    packet = handoff.export_execution_handoff(state, directory.name, kind="development-work")
    packet_path = Path(packet["path"])
    original = packet_path.read_bytes()
    assert packet["owner_head_sha256"] == _owner_receipts.confirm_acceptance(directory, run)
    assert handoff.inspect_handoff(state, directory.name, packet["handoff_id"]) == packet
    blob.write_bytes(blob.read_bytes() + b" ")
    with pytest.raises(ValueError, match="round blob"):
        _store.load_run_state(state, directory.name)
    with pytest.raises(ValueError, match="round blob"):
        _owner_receipts.confirm_acceptance(directory, run)
    with pytest.raises(ValueError, match="round blob"):
        handoff.inspect_handoff(state, directory.name, packet["handoff_id"])
    assert packet_path.read_bytes() == original


@pytest.mark.skipif(sys.platform != "linux", reason="Owner reservations use the Linux boot clock")
def test_second_round_recovers_only_the_original_reservation_with_verified_history(base, monkeypatch):
    state, run = _start_review(base, monkeypatch, owner=True)
    _revise_review(state, run, advance=False)
    directory = _store.run_dir(state, run["run_id"])
    with monkeypatch.context() as cut:
        cut.setattr(_tickets, "_authorize_dispatch", lambda *_: (_ for _ in ()).throw(OSError("reservation pending")))
        with pytest.raises(OSError, match="reservation pending"):
            engine.advance_run(state, run["run_id"])
    before = persistence.document(directory)
    attempt, = before["prepared_reservation"]["attempts"]
    ref, = before["round_history"]
    blob = directory / ref["blob_relpath"]
    original = blob.read_bytes()
    blob.unlink()
    with pytest.raises(ValueError, match="round blob"):
        engine.advance_run(state, run["run_id"])
    assert persistence.document(directory) == before
    assert not (state.root / "runs" / attempt["agent_run_id"]).exists()
    blob.write_bytes(original)
    recovered = engine.advance_run(state, run["run_id"])
    assert recovered["status"] == "awaiting_acceptance"
    assert recovered["node_states"][attempt["node"]]["last_run_id"] == attempt["agent_run_id"]


@pytest.mark.parametrize("artifacts", [
    [], {"root/review": None},
    {"root/review": {"sealed_readonly": True, "locator": "abc.json", "sha256": "abc", "provenance": []}},
])
def test_malformed_review_history_artifacts_are_rejected(tmp_path, artifacts):
    with pytest.raises(ValueError, match="reviewer history"):
        _grants.external_context(tmp_path, {"review_history_artifacts": artifacts})


def test_inline_context_budget_spills_whole_files_in_order(tmp_path):
    from ergora.autopilot.policy import profiles

    repo = tmp_path / "repo"
    repo.mkdir()
    directory = tmp_path / "run"
    files = ["one", "two", "three", "four", "five"]
    for name in files:
        (repo / name).write_bytes(b"x" * 65536)
    config = profiles.normalize_config({"project": "demo", "workflow": "analysis", "inputs": {"context_files": files}})
    frozen = _snapshots.freeze_inputs(config, {"repo": repo}, artifact_staging=directory / "artifacts")
    assert not (directory / "artifacts/context").exists()
    (repo / "five").unlink()
    context = frozen.resolve()
    assert [item["source"] for item in context["context_files"]] == files
    assert [len(item.get("text", "")) for item in context["context_files"]] == [65536] * 4 + [0]
    assert context["context_files"][-1]["handle"]["sha256"] == hashlib.sha256(b"x" * 65536).hexdigest()
    assert tuple(_grants.external_context(directory, context, verify=True)) == ("context/0004",)


def test_required_text_and_evidence_precede_optional_inline_context(tmp_path):
    from ergora.autopilot.policy import profiles

    (tmp_path / "small").write_bytes(b"\xef\xbb\xbfnotes\r\n")
    (tmp_path / "large").write_bytes(b"x" * 65536)
    (tmp_path / "oversized").write_bytes(b"x" * 65537)
    config = profiles.normalize_config({"project": "demo", "workflow": "analysis",
        "inputs": {"task_text": "a" * 65536, "context_files": ["large", "oversized", "large", "small"]}})
    context = _snapshots.freeze_inputs(config, {"repo": tmp_path}, options=engine.StartOptions(evidence_files=(tmp_path / "large",)),
                                      artifact_staging=tmp_path / "run/artifacts").resolve()
    entries = context["context_files"]
    assert ["handle" in item for item in entries] == [False, True, False, True]
    assert entries[1]["handle"]["size_bytes"] == 65537
    assert entries[-1]["handle"]["sha256"] == hashlib.sha256((tmp_path / "small").read_bytes()).hexdigest()

def test_paged_evidence_accounts_for_json_escaping_in_run_state(tmp_path):
    from ergora.autopilot.policy import profiles
    from ergora.autopilot.state import _evidence

    directory, run = _run(State(tmp_path / "data"))
    report = tmp_path / "report.txt"
    report.write_bytes(b"\x01" * (250 * 1024))
    (tmp_path / "context.txt").write_bytes(b"\x01" * (50 * 1024))
    config = profiles.normalize_config({"project": "demo", "workflow": "review", "mode": "task-mcp",
                                        "inputs": {"context_files": ["context.txt", "context.txt"]}})
    context = _snapshots.freeze_inputs(config, {"repo": tmp_path}, options=engine.StartOptions(evidence_files=(report,))).resolve()
    run["initial_context"] = context
    assert len(canonical_json_bytes(run)) > MAX_RUN_STATE_BYTES
    _evidence.publish(directory, context)
    _store.save_run_state(directory, run)
    assert _store.load_run_state(State(tmp_path / "data"), run["run_id"])[1]["initial_context"] == context
