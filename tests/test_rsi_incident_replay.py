"""Local incident replays using frozen inputs, synthetic audit streams and SQLite."""

import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from fixtures import autopilot_support as support
from fixtures import workflow_support as workflow

import ergora.agents.mcp.audit as mcp_audit
import ergora.agents.mcp.paging as mcp_paging
from ergora.autopilot.attempts import _agent_receipts, _completion, _receipts, _routing
from ergora.autopilot.coordination import _scheduler, engine, observer_input
from ergora.autopilot.inputs import _admission, _sources, _views
from ergora.autopilot.prompts import _tasks, _tickets
from ergora.autopilot.state import _events, _projections, _rounds, _store
from ergora.autopilot.workspace.execution import sandbox
from ergora.autopilot.workspace.git import identity
from ergora.autopilot.workspace.receipts import acceptance, seal
from ergora.configuration.catalog import DEFAULT_BINDINGS
from ergora.definitions import skills, workflows
from ergora.improvement import retrospectives
from ergora.operations import evidence
from ergora.storage import assets
from ergora.storage.state import State, now


def test_mcp_byte_interval_coverage_six_streams():
    skill = "definitions/agent/reader/1.0.0/skills/guide"
    uri = skill + "/notes.md"
    payload = {"size": 10, "sha256": hashlib.sha256(b"0123456789").hexdigest()}
    member = {**payload, "sources": [{"uri": skill}]}

    def replay(spans, *, corrupt=False, missing=False):
        files = {uri: member}
        if missing:
            files[skill + "/extra.md"] = member
        reads = [{**payload, "uri": uri, "offset": lo, "bytes": hi - lo} for lo, hi in spans]
        if corrupt:
            reads[0]["sha256"] = "0" * 64
        audit = b"".join(workflow.canonical({"method": "tools/call", "tool": "read", "success": True,
                                             "read": read}) + b"\n" for read in reads)
        return mcp_audit.verify_reads({"files": files, "exhaustive_ingestion": list(files)}, audit)

    for spans in ([(0, 4), (4, 10)], [(3, 10), (0, 6)]):
        assert replay(spans)["attachments"][uri] == {**payload, "covered_bytes": 10}
    for spans, merged in (([(6, 10), (0, 4)], [(0, 4), (6, 10)]), ([(0, 4)], [(0, 4)])):
        with pytest.raises(mcp_audit.IncompleteResourceCoverageError) as gap:
            replay(spans)
        assert gap.value.missing[0]["covered_bytes"] == 4
        assert mcp_paging.merge_byte_spans(spans) == merged
    with pytest.raises(mcp_audit.IncompleteResourceCoverageError) as absent:
        replay([(0, 10)], missing=True)
    assert absent.value.missing == [{"uri": skill + "/extra.md", "size": 10, "covered_bytes": 0, "missing_bytes": 10}]
    with pytest.raises(ValueError, match="fixed scope") as invalid:
        replay([(0, 10)], corrupt=True)
    assert not isinstance(invalid.value, mcp_audit.IncompleteResourceCoverageError)


def test_cbug1_observer_candidate_preserves_project_leaf_skills(base):
    state, reviewer, root = base
    nodes = [workflow.leaf(name, reviewer) for name in ("blind", "review")]
    doc = workflow.definition("replay-review", nodes)
    workflow.imported(base, doc, "Review the result.\n")
    source = root / "local-guide"
    source.mkdir()
    (source / "SKILL.md").write_text("---\nname: local-guide\ndescription: Local checks\n---\nVerify totals.\n")
    selector = f"project:local-guide@{skills.digest_tree(source)[0]}"
    frozen = root / "frozen"
    workflows.stage_leaf_skills(frozen, {"root/review": [selector]}, indexed_leaves=set(), project_sources={selector: source})
    manifest = root / "manifest"
    workflows.prepare_manifest(state.root, doc["id"], doc["version"], workflow.grant(), manifest, leaf_skill_root=frozen)
    patch = {"path": "instructions.md", "before": "the result", "after": "all totals"}
    spec = {"workflow": doc["id"], "editable_text": ["instructions.md"]}
    candidate = retrospectives.observer_candidate(state, manifest, root / "trial/assets", patch, spec)
    checked = workflows.inspect_manifest(root / "trial/candidate-manifest", material=True)
    assert candidate["digest"] == checked["digest"]
    assert checked["manifest"]["root"]["version"] == "1.0.1"
    composition = checked["composition"]
    assert set(composition["leaf_skills"]) == {"root/review"}
    binding, = composition["leaf_skills"]["root/review"]
    assert binding["selector"] == selector and binding["tree_digest"] == skills.digest_tree(source)[0]
    for path in ("root/review", "root/blind"):
        _, prompt = workflows.compile_input(composition, path, b"Check.", 262144)
        assert b"Review all totals." in prompt
        assert (b"Verify totals." in prompt) == (path == "root/review")
    original = manifest / "assets/leaf-skills/local-guide/SKILL.md"
    original.chmod(0o600)
    original.write_text("Changed")
    with pytest.raises(ValueError, match="Skill|differs"):
        retrospectives.observer_candidate(state, manifest, root / "bad/assets", patch, spec)


def _journal(directory, workspace, attempt, path, head):
    result = sandbox._AcceptanceExecResult(0, False, False, 0.25, b"ok", False, b"", False, None, True, True, True)
    return acceptance._persist_acceptance_outcome(directory, result, head, capture_context={
        "round": 1, "instance": path, "agent_run_id": attempt, "workspace_dir": str(workspace),
        "workspace_identity": identity.workspace_identity(workspace), "baseline_head": head, "round_start_head": head,
        "acceptance_spec": {"argv": ["true"], "isolation": "detached-worktree", "timeout_seconds": 30, "expose_output": False},
    })


def _interrupted_run(state, directory, workspace):
    head, digest = "c" * 40, "d" * 64
    run = support.seed_run(directory, {
        "status": "failed", "finished_at": now(), "round": 1, "config": {"workspace_dir": str(workspace)},
        "initial_context": {}, "round_history": [], "decision_history": [], "manifest_digest": digest,
        "node_states": {
            path: {"last_run_id": attempt, "last_input_digest": digest, "last_round_start_head": head,
                   "status": status, "workspace_receipt": {"round_start_head": head}, "workspace_artifact": {"sha256": digest},
                   "attempts": 1, "used_custom_runner": False, "elapsed_seconds": 1, "output_sha256": digest}
            for path, attempt, status in (("root/producer", "f" * 32, "completed"), ("root/develop", "a" * 32, "failed"))
        },
        "dependency_graph_version": 2, "render_policy": workflows.RENDER_POLICY,
        "projection_policy": _projections.PROJECTION_POLICY_V1,
    })
    _events.append_event(directory, "run_started", {"project": run["project"], "manifest_digest": digest})
    _events.append_event(directory, "round_started", {"round": 1})
    for path, node in run["node_states"].items():
        _journal(directory, workspace, node["last_run_id"], path, head)
        for event in ("leaf_dispatched", "leaf_" + node["status"]):
            _events.append_event(directory, event, {"node": path, "round": 1, "agent_run_id": node["last_run_id"],
                                                   "input_digest": digest, "output_sha256": digest, "elapsed_seconds": 1})
    support.record_native_failure(state, run, "root/develop", "failed")
    return run


def test_cbug2_readonly_capture_verification_zero_mutation(tmp_path, monkeypatch):
    state = State(tmp_path / "home")
    directory = _store.run_dir(state, "b" * 16, create=True)
    run = _interrupted_run(state, directory, tmp_path)
    path = "root/develop"
    attempt = run["node_states"][path]["last_run_id"]
    journal = acceptance._acceptance_outcome_path(directory, attempt)
    # Isolate admission and provider identity. Both consumers must reach the real capture reader.
    manifest = {"digest": run["manifest_digest"], "manifest": {"root": {"digest": "e" * 64}}}
    monkeypatch.setattr(workflows, "inspect_manifest", lambda *args, **kwargs: manifest)
    monkeypatch.setattr(observer_input, "_lesson_scope", lambda *args: {})
    leaves = [{"path": name} for name in run["node_states"]]
    monkeypatch.setattr(_admission, "bind_frozen_review_requirements", lambda *args, **kwargs: leaves)
    monkeypatch.setattr(_receipts, "verify_leaf", lambda *args: SimpleNamespace(dispatch_round=1))

    def snapshot():
        files = {p.relative_to(directory): p.read_bytes() if p.is_file() else None for p in directory.rglob("*")}
        with state.connect() as db:
            return files, db.serialize(), (state.root / "ergora.sqlite3").read_bytes()

    before = snapshot()
    with pytest.raises(FileNotFoundError):
        seal.load_verified_round_capture(directory, instance=path, agent_run_id=attempt)
    inspected = seal.inspect_round_capture_readonly(directory, instance=path, agent_run_id=attempt)
    assert inspected["status"] == "missing_receipt" and inspected["has_outcome_journal"]
    assert inspected["receipt"] is inspected["artifact"] is None
    with patch.object(seal, "load_verified_round_capture", wraps=seal.load_verified_round_capture) as reader:
        lesson = observer_input.lesson_evidence(state, run["project"], directory.name, "e" * 64)
        assert not lesson["verified"] and lesson["terminal_status"] == "failed"
        assert not _scheduler.is_retry_target_eligible_readonly(state, directory, run, path)
        assert [call.kwargs["instance"] for call in reader.call_args_list] == ["root/producer", path]
    assert snapshot() == before
    pair = seal.recover_and_load_round_capture(directory, instance=path, agent_run_id=attempt, expected_round=1)
    assert not journal.exists()
    verified = seal.inspect_round_capture_readonly(directory, instance=path, agent_run_id=attempt)
    assert verified["status"] == "verified" and not verified["has_outcome_journal"]
    assert (verified["receipt"], verified["artifact"]) == pair
    sidecar = journal.with_name(f"ws-{attempt}.receipt.json")
    sidecar.chmod(0o600)
    sidecar.write_bytes(b"{")
    sidecar.chmod(0o400)
    corrupt = snapshot()
    unavailable = seal.inspect_round_capture_readonly(directory, instance=path, agent_run_id=attempt)
    assert unavailable["status"] == "unavailable" and unavailable["reason"]
    assert snapshot() == corrupt


def test_opening_witness_reads_one_row_and_event_stream_pins_first_page(tmp_path, monkeypatch):
    state = State(tmp_path)
    rid = "d" * 16
    directory = _store.run_dir(state, rid, create=True)
    witness = {"acceptance_command_record_sha256": "a" * 64}
    run = support.seed_run(directory, bindings={"run_id": rid, **witness})
    assert _events.first_event(directory) is None
    assert list(_events._iter_events(directory)) == []
    with state.transaction() as db:
        _events.insert(db, rid, "run_started", witness)
        for i in range(512):
            _events.insert(db, rid, "sample", {"i": i})

    page_sizes = []
    read = State.read_query

    def counted(self, reader, **kwargs):
        def query(db):
            factory = db.row_factory
            page_rows = []

            def count(cursor, row):
                if any(column[0] == "document" for column in cursor.description):
                    page_rows.append(row)
                return factory(cursor, row)

            db.row_factory = count
            result = reader(db)
            page_sizes.append(len(page_rows))
            return result

        return read(self, query, **kwargs)

    monkeypatch.setattr(State, "read_query", counted)
    assert _completion._opening_acceptance_record_digest(directory, run) == witness["acceptance_command_record_sha256"]
    assert sum(page_sizes) == 1
    page_sizes.clear()
    stream = _events._iter_events(directory)
    assert next(stream)["seq"] == 1 and page_sizes == [256]
    _events.append_event(directory, "late", {})
    assert [event["seq"] for event in stream] == list(range(2, 514))
    assert sum(page_sizes) == 513 and max(page_sizes) <= 256

    stream = _events._iter_events(directory)
    assert next(stream)["seq"] == 1
    with state.transaction() as db:
        db.execute("DELETE FROM autopilot_events WHERE run_id=? AND seq>256", (rid,))
    with pytest.raises(ValueError, match="Event stream truncated before snapshot_seq"):
        list(stream)


def test_cbug4_forward_event_pagination_retains_early_events(tmp_path):
    state = State(tmp_path / "home")
    rid = "d" * 16
    directory = _store.run_dir(state, rid, create=True)
    support.seed_run(directory)

    def append(start, stop):
        for i in range(start, stop):
            _events.append_event(directory, "sample", {"i": i})

    empty = engine.read_run_events_range(state, rid)
    assert empty["snapshot_seq"] == 0 and not empty["has_more"] and not empty["events"]
    append(1, 26)
    assert not engine.read_run_events_range(state, rid, snapshot_seq=0)["events"]
    assert [e["seq"] for e in engine.read_run_events(state, rid, limit=3)["events"]] == [23, 24, 25]
    page = engine.read_run_events_range(state, rid, limit=7)
    assert page["snapshot_seq"] == 25
    seen = []
    with ThreadPoolExecutor(max_workers=1) as pool:
        writer = pool.submit(append, 26, 31)
        for number in range(1, 5):
            if number > 1:
                page = engine.read_run_events_range(state, rid, after_seq=page["last_seq"],
                                                    snapshot_seq=page["snapshot_seq"], limit=7)
            assert page["has_more"] == (number < 4) and page["snapshot_seq"] == 25
            seen.extend(e["details"]["i"] for e in page["events"])
            if number == 2:
                writer.result()
    assert seen == list(range(1, 26)) and page["latest_seq"] == 30
    sliced = engine.read_run_events_range(state, rid, after_seq=20, before_seq=26, limit=5)
    assert [e["seq"] for e in sliced["events"]] == list(range(21, 26)) and not sliced["has_more"]
    invalid: list[dict[str, Any]] = [
        {"after_seq": -1}, {"after_seq": True}, {"before_seq": False}, {"after_seq": 5, "before_seq": 5},
        {"snapshot_seq": 31}, {"snapshot_seq": -1}, {"snapshot_seq": True}, {"after_seq": 5, "snapshot_seq": 4},
        {"limit": 0}, {"limit": True}, {"limit": 10**9},
    ]
    for bounds in invalid:
        with pytest.raises(ValueError):
            engine.read_run_events_range(state, rid, **bounds)


def _discard(number, head):
    candidate = str(number) * 40
    return {"round": number, "working_incumbent_head": head, "settlement": {
        "round": number, "candidate_disposition": "discard_to_incumbent", "working_incumbent_head": head,
        "comparator_commit": head, "measured_candidate": candidate, "measured_delta_summary": "slower by 5 ms",
        "artifact_sha256": "d" * 64, "review_sha256": "e" * 64,
    }, "node_states": {
        "execute": {"workspace_receipt": {"round_start_head": head, "round_end_head": candidate},
                    "workspace_artifact": {"sha256": "d" * 64}},
        "review": {"output_sha256": "e" * 64},
    }}


def test_field_defect_controls_evidence_stagnation_and_trial_boundaries(tmp_path):
    archive, output = tmp_path / "raw", tmp_path / "summary"
    archive.mkdir()
    (archive / "device.csv").write_text("2026-01-01, 0, 127800, 100\n2026-01-01, 0, 127000, 98\n")
    (archive / "rank0.log").write_text("+ echo '[INFO] NCCL dump_on_timeout=1'\n[INFO] NCCL healthy\n")
    (archive / "rank2.log").write_text("RuntimeError: CUDA out of memory\n")
    evidence.aggregate_evidence(archive, output)
    metrics = json.loads((output / "telemetry_summary.json").read_bytes())
    assert metrics["metrics"]["col_2"]["max"] == 127800 and metrics["first_failing_rank"] == 2
    head = "b" * 40
    run = {**_discard(2, head), "round_history": [_discard(1, head)], "leaves": [
        {"path": "plan", "role": "planner", "depends_on": [], "readonly_safe": True, "permissions": {"read": ["workspace"]}},
        {"path": "execute", "ref": "writer", "depends_on": ["plan"], "permissions": {"write": ["workspace"], "shell": True}},
        {"path": "review", "ref": "reader", "depends_on": ["execute"], "role": "reviewer",
         "readonly_safe": True, "review_requirement": "required"},
    ]}
    advisory = _rounds.stagnation_advisory(run)
    assert advisory and advisory["consecutive_non_advancing"] == 2
    run["settlement"]["measured_delta_summary"] = "diagnostic only, insufficient evidence, unverified"
    assert _rounds.stagnation_advisory(run) == advisory
    run["settlement"]["evidence_incomplete"] = True
    assert _rounds.stagnation_advisory(run) is None
    diagnostic = {"decision": "approve", **support.trial_review(head, head, "diagnostic_only")}
    assert _agent_receipts.validate_trial_review_document(diagnostic)["candidate_disposition"] == "diagnostic_only"
    with pytest.raises(_agent_receipts.InvalidTrialFeedbackError, match="requires measured_candidate"):
        _agent_receipts.validate_trial_review_document({**diagnostic, **support.trial_review("a" * 40, head, "diagnostic_only")})


def test_guard_worked_blind_proposer_isolation_control(tmp_path):
    path = "root/propose"
    leaf = {"path": path, "short_path": "propose", "role": "planner", "depends_on": []}
    extra = {"leaf_projections": {path: "blind_problem_brief"}}
    run = {
        "run_id": "a" * 16, "round": 1, "project": "demo", "leaves": [leaf],
        "projection_policy": _projections.PROJECTION_POLICY_V1,
        "config": {"inputs": {"extra": extra}, "budget": {"max_rounds": 2}},
        "initial_context": {"goal": "Lower latency", "extra": extra, "task_text": "private-task",
                            "recalled_lessons": [{"text": "private-lesson"}], "evidence_files": [{"text": "private-log"}]},
        "feedback_notes": [{"round": 1, "note": "private-feedback"}],
        "node_states": {path: {"retry_context": {"round": 1, "previous_run_id": "b" * 32, "reason": "private-retry"}}},
    }
    task = _tasks.build_leaf_task(run, leaf, upstream=["private-upstream"], diagnostic={"detail": "private-diagnostic"})
    assert b"Lower latency" in task.content and b"private-" not in task.content
    assert b"Retry Failure Diagnostic:" not in task.content and task.retry_diagnostic_sha256 is None
    assert _views.leaf_read_grants(tmp_path, run, leaf, extra_grants=([{"uri": "private-member"}], None)) == (None, None)


@pytest.mark.parametrize("allowance", [140, 8])
def test_cbug5_readonly_reviewer_tight_budget_retry_witness(tmp_path, monkeypatch, allowance):
    state = State(tmp_path / "home")
    project = {"id": "demo", "revision": 1, "schema_version": 1, "repo": str(tmp_path), "created": now(),
               "bindings": DEFAULT_BINDINGS}
    with state.transaction() as db:
        db.execute("INSERT INTO projects VALUES (?, ?)", ("demo", json.dumps(project)))
    monkeypatch.setattr(_sources, "admission_repo_scope", lambda *args: {})
    config = {"project": "demo", "workflow": support.install_reader(state, tmp_path, "review"),
              "goal": "Review the measurements.", "mode": "text-only"}
    opts = engine.StartOptions(auto_advance=False)
    preview = engine.start_run(state, raw_config=config, options=opts)
    manifest = _store.run_dir(state, preview["run_id"]) / "manifest"
    composition = workflows.inspect_manifest(manifest, material=True)["composition"]
    leaf, = preview["leaves"]
    path = leaf["path"]
    plain_bytes = _routing._compiled_prompt_bytes(composition, path, _tasks.build_leaf_task(preview, leaf))
    run = engine.start_run(state, raw_config={**config, "budget": {"max_prompt_bytes": plain_bytes + allowance}}, options=opts)
    seen_tasks = []

    def review(ticket):
        seen_tasks.append(ticket["task_text"])
        if len(seen_tasks) == 1:
            return {"status": "failed", "error": "Transient review interruption " + "复" * 80}
        return {"status": "succeeded", "summary": "Checked", "verdict": "approve"}

    rid = run["run_id"]
    failed = engine.advance_run(state, rid, leaf_runner=review)
    support.record_native_failure(state, failed, path, "failed")
    if allowance == 8:
        with patch.object(_tickets, "_book_prepared_tickets", wraps=_tickets._book_prepared_tickets) as book:
            rejected = engine.retry_failed_run(state, rid, leaf_runner=review)
        assert rejected["status"] == "failed" and "cannot fit" in rejected["stop_reason"]
        assert not book.called and len(seen_tasks) == 1
        assert rejected["node_states"][path]["attempts"] == 1
        assert sum(e["event"] == "leaf_dispatched" for e in support.events(_store.run_dir(state, rid))) == 1
        return
    resumed = engine.retry_failed_run(state, rid, leaf_runner=review)
    events = support.events(_store.run_dir(state, rid))
    first, second = [e["details"] for e in events if e["event"] == "leaf_dispatched"]
    assert len(seen_tasks) == 2 and first["agent_run_id"] != second["agent_run_id"]
    assert second["input_digest"] != first["input_digest"]
    assert f"attempt={first['agent_run_id']} failure_kind=" in seen_tasks[1]
    assert 0 < len(seen_tasks[1].encode()) - len(seen_tasks[0].encode()) <= 140
    attempt = _tasks.OpeningAttempt(1, second["agent_run_id"])
    frozen = seen_tasks[1].encode()
    _tasks.verify_leaf_task_prefix(frozen, resumed, leaf, attempt, [])
    with pytest.raises(ValueError, match="retry diagnostic differs"):
        _tasks.verify_leaf_task_prefix(frozen.replace(b"attempt=", b"attempt?"), resumed, leaf, attempt, [])


@pytest.mark.skipif(os.name != "posix", reason="POSIX hardlink fallback")
def test_existing_capture_pending_link_needs_active_recovery(tmp_path, monkeypatch):
    state = State(tmp_path / "home")
    directory = _store.run_dir(state, "b" * 16, create=True)
    run = _interrupted_run(state, directory, tmp_path)
    path = "root/develop"
    attempt = run["node_states"][path]["last_run_id"]
    expected = seal.recover_and_load_round_capture(directory, instance=path, agent_run_id=attempt)
    sidecar = seal._capture_sidecar(directory, attempt)
    temporary = sidecar.with_name(assets.make_publish_temp_name(sidecar.name))
    sidecar.rename(temporary)
    monkeypatch.setattr(assets, "_linux_renameat2_noreplace", lambda *args, **kwargs: False)
    monkeypatch.setattr(assets, "_darwin_renameatx_noreplace", lambda *args, **kwargs: False)

    def interrupt():
        raise InterruptedError("lost after link")

    with assets.fixed_directory(sidecar.parent, "receipt") as fd, pytest.raises(InterruptedError):
        assets.publish_exclusive_at(fd, temporary.name, sidecar.name, on_linked=interrupt)
    before = {item: item.read_bytes() for item in sidecar.parent.iterdir() if item.is_file()}
    assert sidecar.stat().st_nlink == 2
    with pytest.raises(ValueError):
        seal.load_verified_round_capture(directory, instance=path, agent_run_id=attempt)
    assert seal.inspect_round_capture_readonly(directory, instance=path, agent_run_id=attempt)["status"] == "unavailable"
    assert before == {item: item.read_bytes() for item in sidecar.parent.iterdir() if item.is_file()}
    assert seal.recover_and_load_round_capture(directory, instance=path, agent_run_id=attempt) == expected
    assert not temporary.exists() and sidecar.stat().st_nlink == 1
    assert seal.load_verified_round_capture(directory, instance=path, agent_run_id=attempt) == expected
