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
from fixtures.workflow_support import definition, imported, leaf

from ergora.autopilot import _checkpoints, _owner_receipts, _rounds, _store, engine, handoff
from ergora.autopilot._types import MAX_RUN_STATE_BYTES, ExecContext
from ergora.configuration import projects
from ergora.identity import canonical_json_bytes, canonical_sha256
from ergora.storage.state import State


def _run(state):
    directory = _store.run_dir(state, "abcdef012345", create=True)
    leaves = [{"path": f"root/analysis-{i}"} for i in range(8)]
    run = {
        "schema_version": 1, "kind": "autopilot-run", "run_id": directory.name, "round": 1,
        "config": {"budget": {"max_rounds": 51}}, "round_history": [], "feedback_notes": [],
        "leaves": leaves, "node_states": _store.initial_node_states(leaves),
    }
    return directory, run


def _revise(ctx, run, partial):
    if partial:
        run["pending_decision"] = {"phase": "after", "node": "root/analysis-0", "short_node": "analysis-0"}
        _checkpoints.apply_node_decision(ctx, run, _checkpoints.DecisionRequest("revise", "Review evidence", ()))
    else:
        _checkpoints.begin_next_round(run, source="operator-acceptance", note="Review evidence")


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
    raw_state = (directory / "state.json").read_bytes()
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
    body = {k: v for k, v in doc.items() if k != "state_sha256"}
    (directory / "state.json").write_bytes(canonical_json_bytes({**body, "state_sha256": canonical_sha256(body)}) + b"\n")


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
    "round", "partial", "timestamp", "order", "missing_tag", "unknown_tag",
])
def test_round_references_fail_closed(tmp_path, damage):
    state = State(tmp_path / "data")
    directory, run = _run(state)
    _checkpoints.begin_next_round(run, source="operator-acceptance", note="Review")
    _store.save_run_state(directory, run)
    doc = json.loads((directory / "state.json").read_bytes())
    ref, = doc["round_history"]
    path = directory / ref["blob_relpath"]
    if damage == "tamper":
        path.write_bytes(path.read_bytes().replace(b"pending", b"waiting", 1))
    elif damage == "missing":
        path.unlink()
    elif damage in ("symlink", "linked_directory"):
        _replace_with_link(path if damage == "symlink" else path.parent, tmp_path / "elsewhere")
    elif damage == "escape":
        ref["blob_relpath"] = "../state.json"
    elif damage == "relocated":
        path.rename(directory / "rounds" / "elsewhere.json")
        ref["blob_relpath"] = "rounds/elsewhere.json"
    elif damage in ("missing_tag", "unknown_tag"):
        ref.pop("storage")
        if damage == "unknown_tag":
            ref["storage"] = "unknown"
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
    with pytest.raises(ValueError):
        _store.load_run_state(state, directory.name)
    with pytest.raises(ValueError, match="round blob|symlink|reparse"):
        handoff.export_execution_handoff(state, directory.name, kind="development-work")


def test_failed_archive_sync_leaves_previous_state_and_retries_exclusively(tmp_path, monkeypatch):
    state = State(tmp_path / "data")
    directory, run = _run(state)
    _store.save_run_state(directory, run)
    initial = (directory / "state.json").read_bytes()
    _checkpoints.begin_next_round(run, source="operator-acceptance", note="Review")
    sync = _rounds.fsync_directory

    def fail_sync(path, **kwargs):
        if path == directory / "rounds":
            raise OSError("archive sync interrupted")
        sync(path, **kwargs)

    with monkeypatch.context() as cut:
        cut.setattr(_rounds, "fsync_directory", fail_sync)
        with pytest.raises(OSError, match="sync interrupted"):
            _store.save_run_state(directory, run)
    assert (directory / "state.json").read_bytes() == initial
    path, = (directory / "rounds").iterdir()
    original = path.read_bytes()
    path.write_bytes(b"{}")
    with pytest.raises(ValueError, match="immutable"):
        _store.save_run_state(directory, run)
    assert path.read_bytes() == b"{}"
    assert (directory / "state.json").read_bytes() == initial
    path.write_bytes(original)
    _store.save_run_state(directory, run)
    assert _store.load_run_state(state, directory.name)[1]["round_history"] == run["round_history"]


@pytest.mark.parametrize("active", [True, False])
def test_stop_fences_the_current_attempt_with_damaged_history(tmp_path, monkeypatch, active):
    state = State(tmp_path / "data")
    directory, run = _run(state)
    _checkpoints.begin_next_round(run, source="operator-acceptance", note="Review")
    run.update(status="running", pending_decision=None, admission={"tool_bindings": {"root/measure": {}}},
               in_flight_leaves=[{"node": "root/measure", "agent_run_id": "original-attempt"}])
    _store.save_run_state(directory, run)
    original = (directory / "state.json").read_bytes()
    blob, = (directory / "rounds").iterdir()
    blob.unlink()
    cancellations = []

    def cancel_attempt(_state, snapshot, *, cancel):
        assert cancel and _store.stop_flag_present(directory)
        cancellations.extend(snapshot["in_flight_leaves"])
        return {}

    monkeypatch.setattr(engine._scheduler, "refresh_tool_attempts", cancel_attempt)
    with _store.advance_lock(directory) if active else nullcontext(), pytest.raises(ValueError, match="round blob"):
        engine.stop_run(state, directory.name, reason="Cancel the original attempt")
    assert json.loads((directory / "stop.json").read_bytes())["reason"] == "Cancel the original attempt"
    assert cancellations == ([] if active else run["in_flight_leaves"])
    assert (directory / "state.json").read_bytes() == original


@pytest.mark.skipif(os.name == "nt", reason="Windows pins the directory against rename")
def test_directory_replacement_cannot_redirect_publication(tmp_path, monkeypatch):
    state = State(tmp_path / "data")
    directory, run = _run(state)
    _store.save_run_state(directory, run)
    original = (directory / "state.json").read_bytes()
    _checkpoints.begin_next_round(run, source="operator-acceptance", note="Review")
    publish = _rounds.write_exclusive_bytes_at

    def replace_directory(descriptor, name, raw):
        (directory / "rounds").rename(directory / "moved")
        (directory / "rounds").mkdir()
        publish(descriptor, name, raw)

    monkeypatch.setattr(_rounds, "write_exclusive_bytes_at", replace_directory)
    with pytest.raises(ValueError, match="Directory changed"):
        _store.save_run_state(directory, run)
    assert list((directory / "rounds").iterdir()) == []
    assert (directory / "state.json").read_bytes() == original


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
        "project": "demo", "workflow": doc["id"], "goal": "Review the proposal", "budget": {"max_rounds": 2},
        "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "high"},
    }
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(owner_receipts=owner))
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    return state, run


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
    control = directory / "owner-receipts"
    projection, = control.glob("projection-*.json")
    ref, = json.loads(projection.read_bytes())["round_history"]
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
        _owner_receipts.history(control)
    with pytest.raises(ValueError, match="round blob"):
        handoff.inspect_handoff(state, directory.name, packet["handoff_id"])
    assert packet_path.read_bytes() == original


@pytest.mark.skipif(sys.platform != "linux", reason="Owner reservations use the Linux boot clock")
def test_second_round_recovers_only_the_original_reservation_with_verified_history(base, monkeypatch):
    state, run = _start_review(base, monkeypatch, owner=True)
    # Resume an inline writer's committed revision and interrupt the first compact reservation.
    with monkeypatch.context() as legacy:
        legacy.setattr(_store, "compact_round_history", lambda directory, snapshot: snapshot)
        revised = _revise_review(state, run, advance=False)
    directory = _store.run_dir(state, run["run_id"])
    control = directory / "owner-receipts"
    previous = (control / "head.json").read_bytes()

    def interrupt_head(*args):
        raise OSError("reservation pending")

    with monkeypatch.context() as cut:
        cut.setattr(_owner_receipts, "_publish_head", interrupt_head)
        with pytest.raises(OSError, match="reservation pending"):
            engine.advance_run(state, run["run_id"])
    with _store.state_lock(directory):
        reservation = _owner_receipts.pending_reservation(directory, revised)
        assert reservation is not None
        attempt, = reservation.attempts
        ref, = reservation.snapshot["round_history"]
        blob = directory / ref["blob_relpath"]
        original = blob.read_bytes()
        blob.unlink()
        with pytest.raises(ValueError, match="round blob"):
            _owner_receipts.recommit_reservation(reservation)
        with pytest.raises(ValueError, match="round blob"):
            _owner_receipts.pending_reservation(directory, revised)
    assert (control / "head.json").read_bytes() == previous
    assert not (state.root / "runs" / attempt["agent_run_id"]).exists()
    blob.write_bytes(original)
    recovered = engine.advance_run(state, run["run_id"])
    assert recovered["status"] == "awaiting_acceptance"
    assert recovered["node_states"][attempt["node"]]["last_run_id"] == attempt["agent_run_id"]


@pytest.mark.skipif(os.name == "nt", reason="Uses an executable POSIX backend fixture")
@pytest.mark.parametrize("owner", [False, pytest.param(True, marks=pytest.mark.skipif(sys.platform != "linux", reason="Linux boot clock"))])
def test_legacy_inline_history_preserves_inspection_and_handoff_bytes(base, monkeypatch, owner):
    with monkeypatch.context() as legacy:
        legacy.setattr(_store, "compact_round_history", lambda directory, snapshot: snapshot)
        state, run = _accepted_revision(base, legacy, owner=owner)
    directory = _store.run_dir(state, run["run_id"])
    projection = next((directory / "owner-receipts").glob("projection-*.json")) if owner else directory / "state.json"
    original = projection.read_bytes()
    assert not (directory / "rounds").exists()
    assert engine.inspect_run(state, directory.name)["round_history"] == run["round_history"]
    packet = handoff.export_execution_handoff(state, directory.name, kind="development-work")
    assert packet["run_state_sha256"] == json.loads(original)["state_sha256"]
    packet_path = Path(packet["path"])
    packet_bytes = packet_path.read_bytes()
    assert handoff.inspect_handoff(state, directory.name, packet["handoff_id"]) == packet
    assert projection.read_bytes() == original
    assert packet_path.read_bytes() == packet_bytes


def test_inline_context_budget_spills_whole_files_in_order(tmp_path):
    from ergora.autopilot import profiles

    repo = tmp_path / "repo"
    repo.mkdir()
    directory = tmp_path / "run"
    files = ["one", "two", "three", "four", "five"]
    for name in files:
        (repo / name).write_bytes(b"x" * 65536)
    config = profiles.normalize_config({"project": "demo", "workflow": "analysis", "inputs": {"context_files": files}})
    context = _store.snapshot_initial_context(config, {"repo": repo}, artifact_staging=directory / "artifacts")
    assert [item["source"] for item in context["context_files"]] == files
    assert [len(item.get("text", "")) for item in context["context_files"]] == [65536] * 4 + [0]
    assert context["context_files"][-1]["handle"]["sha256"] == hashlib.sha256(b"x" * 65536).hexdigest()
    (repo / "five").unlink()
    assert tuple(_store.external_context(directory, context, verify=True)) == ("context/0004",)


def test_required_text_and_evidence_precede_optional_inline_context(tmp_path):
    from ergora.autopilot import profiles

    (tmp_path / "small").write_bytes(b"\xef\xbb\xbfnotes\r\n")
    (tmp_path / "large").write_bytes(b"x" * 65536)
    (tmp_path / "binary").write_bytes(b"\xff" * 65537)
    config = profiles.normalize_config({"project": "demo", "workflow": "analysis",
        "inputs": {"task_text": "a" * 65536, "context_files": ["large", "binary", "large", "small"]}})
    context = _store.snapshot_initial_context(config, {"repo": tmp_path}, options=engine.StartOptions(evidence_files=(tmp_path / "large",)),
                                               artifact_staging=tmp_path / "run/artifacts")
    entries = context["context_files"]
    assert ["handle" in item for item in entries] == [False, True, False, True]
    assert entries[1]["handle"]["size_bytes"] == 65537
    assert entries[-1]["handle"]["sha256"] == hashlib.sha256((tmp_path / "small").read_bytes()).hexdigest()

def test_paged_evidence_accounts_for_json_escaping_in_run_state(tmp_path):
    from ergora.autopilot import _evidence, profiles

    directory, run = _run(State(tmp_path / "data"))
    report = tmp_path / "report.txt"
    report.write_bytes(b"\x01" * (250 * 1024))
    (tmp_path / "context.txt").write_bytes(b"\x01" * (50 * 1024))
    config = profiles.normalize_config({"project": "demo", "workflow": "review", "mode": "task-mcp",
                                        "inputs": {"context_files": ["context.txt", "context.txt"]}})
    context = _store.snapshot_initial_context(config, {"repo": tmp_path}, options=engine.StartOptions(evidence_files=(report,)))
    run["initial_context"] = context
    assert len(canonical_json_bytes(run)) > MAX_RUN_STATE_BYTES
    _evidence.publish(directory, context)
    _store.save_run_state(directory, run)
    assert _store.load_run_state(State(tmp_path / "data"), run["run_id"])[1]["initial_context"] == context
