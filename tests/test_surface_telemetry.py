"""Full-surface passive telemetry, dispatch-cause disambiguation, and L0/L1 shared-case cards."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fixtures import autopilot_support as support
from fixtures import workflow_support as wf
from fixtures.git_support import init_git_repo

from ergora.agents.backend_adapters.antigravity import AntigravityBackend
from ergora.autopilot.attempts import _routing
from ergora.autopilot.coordination import engine
from ergora.autopilot.inputs import _grants
from ergora.configuration import projects
from ergora.definitions import skill_material, workflows
from ergora.evidence import surface_facts
from ergora.identity import canonical_json_bytes
from ergora.improvement import shared_cases
from ergora.interfaces import cli
from ergora.operations import surface_telemetry
from ergora.operations.rsi_observability import bucketed_telemetry, trajectory_view
from ergora.storage.artifact_query import MAX_OUTPUT_BYTES
from ergora.storage.state import State

_WRITER = "root/develop"
_REVIEW = "root/review"
_NOW = datetime(2026, 12, 22, 12, tzinfo=UTC)


def _seed(state: State, number: int, status: str = "completed", *, project: str = "demo",
          workflow: str = "opt-loop", events=(), **fields) -> str:
    rid = f"{number:016x}"
    start = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=number)
    end = (start + timedelta(seconds=12)).isoformat()
    doc = {
        "project": project,
        "run_id": rid,
        "status": status,
        "workflow": {"id": workflow, "version": "1.0.0"},
        "round": 1,
        "created_at": start.isoformat(),
        "finished_at": end,
        "initial_context": {},
        **fields,
    }
    with state.transaction() as db:
        db.execute(
            "INSERT INTO autopilot_runs(run_id,project,status,document,updated_at) VALUES(?,?,?,?,?)",
            (rid, project, status, json.dumps(doc), end),
        )
        for seq, (name, details) in enumerate(events, 1):
            item = {"event": name, "details": details, "timestamp": end, "seq": seq, "run_id": rid}
            db.execute("INSERT INTO autopilot_events VALUES(?,?,?,?,?)", (rid, seq, name, end, json.dumps(item)))
    return rid


def _attempt(aid: str, *, node: str = _WRITER, round_num: int = 1) -> dict:
    return {"node": node, "agent_run_id": aid, "round": round_num, "used_custom_runner": True}


def test_dispatch_causes_separate_productive_trial_continuation_from_retries_and_waits(tmp_path):
    state = State(tmp_path / "state")
    leaves = [
        {"path": _WRITER, "role": "implementer"},
        {"path": _REVIEW, "role": "reviewer", "review_requirement": "required"},
    ]
    admission = {"trial_roles": {"writer": _WRITER, "reviewer": _REVIEW}}

    # 1. Productive Mode-B trial continuation: 0 retries, 1 trial_continuation, 1 raw_excess_dispatches
    w1, w2 = _attempt("w1"), _attempt("w2")
    _seed(
        state, 1, leaves=leaves, admission=admission,
        events=[
            ("leaf_dispatched", w1),
            ("leaf_completed", {**w1, "elapsed_seconds": 4.5}),
            ("trial_writer_reopened", {"round": 1, "node": _WRITER, "measurement_ref": "a" * 64}),
            ("leaf_dispatched", w2),
            ("leaf_completed", {**w2, "elapsed_seconds": 3.5}),
        ],
    )

    # 2. Real failure retry via failed_leaves_retried: 1 failure_retry, 1 retries
    f1, f2 = _attempt("f1"), _attempt("f2")
    _seed(
        state, 2, leaves=leaves, admission=admission,
        events=[
            ("leaf_dispatched", f1),
            ("leaf_failed", f1),
            ("failed_leaves_retried", {"round": 1, "retried_leaves": [_WRITER]}),
            ("leaf_dispatched", f2),
            ("leaf_completed", f2),
        ],
    )

    # 3. External wait resume: 1 wait_resume, 0 retries
    e1, e2 = _attempt("e1"), _attempt("e2")
    _seed(
        state, 3, leaves=leaves, admission=admission,
        events=[
            ("leaf_dispatched", e1),
            ("external_wait_recorded", e1),
            ("leaf_dispatched", e2),
            ("leaf_completed", e2),
        ],
    )

    # 4. Review replacement + amendment remeasurement (needs_remeasurement=True)
    r1, r2, a1, a2, a3 = _attempt("r1", node=_REVIEW), _attempt("r2", node=_REVIEW), _attempt("a1"), _attempt("a2"), _attempt("a3", node=_REVIEW)
    rev_sha, ch_sha = "b" * 64, "c" * 64
    _seed(
        state, 4, leaves=leaves, admission=admission,
        contract_revisions=[{
            "decision_id": "dec-1",
            "revision_sha256": rev_sha,
            "challenge_sha256": ch_sha,
            "round": 1,
            "grade": {"needs_remeasurement": True},
        }],
        events=[
            ("leaf_dispatched", a1),
            ("leaf_completed", a1),
            ("leaf_dispatched", r1),
            ("leaf_completed", r1),
            ("review_contract_retried", {"round": 1, "reopened_leaves": [_REVIEW], "previous_attempts": {_REVIEW: "r1"}}),
            ("leaf_dispatched", r2),
            ("leaf_completed", r2),
            ("challenge_resolved", {
                "decision_id": "dec-1", "action": "amend_contract",
                "revision_sha256": rev_sha, "challenge_sha256": ch_sha,
            }),
            ("leaf_dispatched", a2),
            ("leaf_completed", a2),
            ("leaf_dispatched", a3),
            ("leaf_completed", a3),
        ],
    )

    traces = {row["run_id"]: row for row in trajectory_view(state)["trajectories"]}
    t1 = traces[f"{1:016x}"]
    assert t1["retries"] == 0
    assert t1["raw_excess_dispatches"] == 1
    assert t1["dispatch_causes"]["initial"] == 1
    assert t1["dispatch_causes"]["trial_continuation"] == 1
    assert t1["dispatch_causes"]["failure_retry"] == 0

    t2 = traces[f"{2:016x}"]
    assert t2["retries"] == 1
    assert t2["dispatch_causes"]["failure_retry"] == 1
    assert t2["dispatch_causes"]["trial_continuation"] == 0

    t3 = traces[f"{3:016x}"]
    assert t3["retries"] == 0
    assert t3["raw_excess_dispatches"] == 1
    assert t3["dispatch_causes"]["wait_resume"] == 1

    t4 = traces[f"{4:016x}"]
    assert t4["retries"] == 1  # only review_replacement, NOT the 2 amendment_remeasurement dispatches
    assert t4["dispatch_causes"]["review_replacement"] == 1
    assert t4["dispatch_causes"]["amendment_remeasurement"] == 2
    assert t4["dispatch_causes"]["failure_retry"] == 0

    report = bucketed_telemetry(state)
    assert report["execution_authorized"] is False
    assert report["anti_goodhart"] == {
        "advisory_only": True,
        "auto_prune_forbidden": True,
        "rare_guard_immunity": True,
        "missingness_explicit": True,
    }
    bucket, = report["buckets"]
    assert bucket["retries"] == 2
    assert bucket["dispatch_causes"]["trial_continuation"] == 1
    assert bucket["dispatch_causes"]["failure_retry"] == 1
    assert bucket["dispatch_causes"]["wait_resume"] == 1
    assert bucket["dispatch_causes"]["review_replacement"] == 1
    assert bucket["dispatch_causes"]["amendment_remeasurement"] == 2

    # Node surface preserves compaction unknown (never 0) on custom runners
    nodes_by_path = {row["node"]: row for row in report["surfaces"]["nodes"]}
    writer_node = nodes_by_path[_WRITER]
    assert writer_node["dispatches_by_cause"]["trial_continuation"] == 1
    assert writer_node["dispatches_by_cause"]["failure_retry"] == 1
    assert writer_node["dispatches_by_cause"]["wait_resume"] == 1
    assert writer_node["waits"] == 1
    assert writer_node["compaction"]["status"] == "unknown"
    assert writer_node["compaction"]["observed_events"] is None


def test_prompt_section_utf8_spans_sum_exactly_and_exclude_sizing_and_previews(base):
    state, reviewer, folder = base
    repo = folder / "repo"
    init_git_repo(repo)
    projects.create(state, "demo", repo)
    wf.imported(base, wf.definition("unicode-wf", [wf.leaf("audit", reviewer)]), text="Workflow instructions.")
    grant = {"schema_version": 1, "permissions": wf.READ, "limits": wf.LIMITS}
    composition = workflows.preview(state.root, "unicode-wf", "1.0.0", grant)

    # Test all 4 render paths including Unicode & UTF-8 BOM
    unicode_shared = "\ufeffProject: demo\n\nObjective:\n优化推理吞吐 🚀\n\n"
    unicode_tail = "Completed Upstream Evidence:\n结果对比 ✅\n"
    full_task = (unicode_shared + unicode_tail).encode("utf-8")
    shared_bytes = len(unicode_shared.encode("utf-8"))
    spans = (
        ("shared_task", len("\ufeffProject: demo".encode())),
        ("framing", 2),
        ("shared_task", len("Objective:\n优化推理吞吐 🚀".encode())),
        ("framing", 2),
        ("evidence", len(unicode_tail.encode("utf-8"))),
    )

    for label, kwargs in (
        ("ordinary", {"shared_task_bytes": None, "compact_sources": False, "input_origin": "operator-supplied"}),
        ("shared_prefix", {"shared_task_bytes": shared_bytes, "compact_sources": False, "input_origin": "operator-supplied"}),
        ("shared_prefix_compact", {"shared_task_bytes": shared_bytes, "compact_sources": True, "input_origin": "operator-supplied"}),
        ("workflow_port", {"shared_task_bytes": len(full_task), "compact_sources": False, "input_origin": "workflow-port"}),
    ):
        doc, prompt = workflows.compile_input(
            composition, "root/audit", full_task, 131_072,
            shared_task_bytes=kwargs["shared_task_bytes"],
            compact_sources=kwargs["compact_sources"],
            input_origin=kwargs["input_origin"],
        )
        accounting, _ = workflows.measure_prompt_sections(
            composition, "root/audit", full_task,
            shared_task_bytes=kwargs["shared_task_bytes"],
            compact_sources=kwargs["compact_sources"],
            input_origin=kwargs["input_origin"],
            task_spans=spans,
            spilled_bytes=512,
        )
        assert accounting["render_path"] == label
        assert accounting["total_utf8_bytes"] == len(prompt) == doc["prompt_bytes"]
        section_sum = sum(row["utf8_bytes"] for row in accounting["sections"])
        assert section_sum + accounting["unattributed_bytes"] == len(prompt)
        assert accounting["unattributed_bytes"] == 0
        assert accounting["spilled_bytes"] == 512

    # Speculative sizing calls and previews MUST NEVER write to observations/surfaces/
    _routing._compiled_prompt_bytes(composition, "root/audit", _routing.LeafTask(full_task, shared_bytes))
    assert not (state.root / "observations" / "surfaces").exists()


def test_surface_facts_deletion_and_corruption_leave_core_replay_identical(base, monkeypatch, capsys):
    state, reviewer, folder = base
    repo = folder / "repo"
    init_git_repo(repo)
    projects.create(state, "demo", repo)
    wf.imported(base, wf.definition("review-obs", [wf.leaf("audit", reviewer)]))

    support.write_stub_cli(folder, "claude", """
import json, sys
sys.stdin.read()
reply = {"summary": "Checked", "decision": "approve", "artifacts": {"response": "Verified OK"}}
print(json.dumps({"type": "result", "structured_output": reply, "usage": {"input_tokens": 50, "output_tokens": 10}}))
""")
    monkeypatch.setenv("PATH", str(folder) + os.pathsep + os.environ["PATH"])
    cfg = {
        "project": "demo", "workflow": "review-obs", "workflow_version": "1.0.0",
        "goal": "Check surface isolation", "mode": "text-only", "auto_accept": True,
        "routing": {
            "backend": "claude-code", "model": "claude-opus-4-6", "effort": "max",
            "allow_provider_switch": True, "backend_reason": "Verify isolation and no duplicate standalone identity",
        },
    }
    run = engine.start_run(state, raw_config=cfg)
    assert run["status"] == "completed"
    rid = run["run_id"]
    surface_facts.flush_pending()

    # Confirm sidecar was emitted cleanly with zero raw task text or paths, and NO duplicate standalone identity
    surfaces_dir = state.root / "observations" / "surfaces"
    fact_files = list(surfaces_dir.rglob("*.json"))
    assert len(fact_files) == 1
    raw_sidecar = fact_files[0].read_text(encoding="utf-8")
    assert "Check surface isolation" not in raw_sidecar
    assert str(repo) not in raw_sidecar

    assert cli.main(["--home", str(state.root), "exp", "telemetry", "--window", "50", "--json"]) == 0
    intact = json.loads(capsys.readouterr().out)
    assert intact["execution_authorized"] is False
    assert intact["surfaces"]["coverage"]["standalone_agents"] == 0
    assert intact["surfaces"]["prompt_sections_summary"]["observed_attempts"] == 1
    assert intact["surfaces"]["prompt_sections_summary"]["missing_sidecar_attempts"] == 0
    assert intact["surfaces"]["prompt_sections_summary"]["digest_matched_attempts"] == 1
    # Result-only Claude JSON cannot emit compact_boundary -> compaction status stays unknown (NOT 0!)
    node_row, = intact["surfaces"]["nodes"]
    assert node_row["compaction"] == {
        "status": "unknown", "observed_events": None, "supported_attempts": 0, "unknown_attempts": 1,
    }

    # Corrupt sidecar -> core replay and buckets stay 100% identical, coverage degrades cleanly
    fact_files[0].write_bytes(b"{corrupt json")
    core_after_corrupt = engine.inspect_run(State(state.root, read_only=True), rid)
    assert core_after_corrupt["status"] == "completed"
    corrupted = bucketed_telemetry(state)
    assert corrupted["buckets"] == intact["buckets"]
    assert corrupted["surfaces"]["prompt_sections_summary"]["observed_attempts"] == 0
    assert corrupted["surfaces"]["prompt_sections_summary"]["missing_sidecar_attempts"] == 1

    # Delete observations/surfaces/ completely -> core replay & buckets still 100% identical
    shutil.rmtree(surfaces_dir)
    core_after_delete = engine.inspect_run(State(state.root, read_only=True), rid)
    assert core_after_delete["status"] == "completed"
    deleted = bucketed_telemetry(state)
    assert deleted["buckets"] == intact["buckets"]
    assert deleted["surfaces"]["coverage"]["sidecar_observed_attempts"] == 0
    assert deleted["surfaces"]["coverage"]["sidecar_missing_attempts"] == 1


def test_five_surfaces_end_to_end_with_mcp_reads_knowledge_and_mirrored_homes(base, monkeypatch, source_task_mcp, tmp_path):
    state, reviewer, folder = base
    repo = folder / "repo"
    init_git_repo(repo)
    projects.create(state, "demo", repo)
    wf.imported(base, wf.definition("review-mcp", [wf.leaf("audit", reviewer)]), text="Workflow MCP instructions.")

    # Publish 4 matching shared cases to test pre-truncation count (4 > limit 3)
    library = tmp_path / "shared-lib"
    library.mkdir()
    monkeypatch.setattr(shared_cases, "now", lambda: _NOW.isoformat())
    for idx in range(4):
        cid = f"case-conv-{idx}"
        meta = {
            "id": cid, "revision": 1, "title": f"Fallback {idx}", "aliases": ["conv1d"],
            "error_signatures": ["causal_conv1d_fn is falling back"],
            "applicability": {"project": "demo", "technology": "torch", "environment": "linux", "versions": ["2.7"]},
            "status": "verified",
            "sources": [{"uri": "https://example.invalid/case", "revision": "a" * 40}],
            "expires_at": (_NOW + timedelta(days=30)).isoformat(),
        }
        draft = tmp_path / f"{cid}.md"
        draft.write_text(f"---\n{json.dumps(meta)}\n---\n## Scope\nLinux torch 2.7\n", encoding="utf-8")
        shared_cases.publish(library, draft, 0, sha256=hashlib.sha256(draft.read_bytes()).hexdigest())

    # Verify sibling_pointers records pre-truncation eligible_before_limit == 4 while offering <= 3
    obs: dict = {}
    ptrs = shared_cases.sibling_pointers(
        library, query_text="causal_conv1d_fn is falling back", error_signatures=["causal_conv1d_fn is falling back"],
        observation=obs,
    )
    assert len(ptrs) == 3
    assert obs["sibling_eligible_before_limit"] == 4
    assert obs["sibling_offered"] == 3

    # Run a native Task MCP attempt with overlapping repeated reads
    evidence = folder / "evidence.txt"
    evidence.write_bytes(b"overlap-evidence-material-1234567890")

    def command(self, request):
        reply = {
            "summary": "Checked",
            "decision": "approve",
            "artifacts": {"response": "Verified with shared-case://case-conv-0/99"},
        }
        cmd, stdin = support.workspace_reply(request, reply, usage={"input_tokens": 90, "output_tokens": 12, "total_tokens": 102})
        reads = json.loads(cmd[4])
        # Repeat the exact same read twice to test unique vs repeated byte union
        cmd[4] = json.dumps(reads + reads)
        return cmd, stdin

    monkeypatch.setattr(AntigravityBackend, "command", command)
    routing = {
        "backend": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh",
        "allow_provider_switch": True, "backend_reason": "Exercise MCP read union and surface telemetry",
    }
    run = engine.start_run(
        state,
        raw_config={
            "project": "demo", "workflow": "review-mcp", "workflow_version": "1.0.0",
            "goal": "Check MCP telemetry", "mode": "task-mcp", "auto_accept": True, "routing": routing,
        },
        options=engine.StartOptions(evidence_files=(evidence,)),
    )
    assert run["status"] == "completed"

    # Mirror the state home to test mirrored-home deduplication (logical run counted ONCE)
    surface_facts.flush_pending()
    mirror = tmp_path / "mirror-home"
    shutil.copytree(state.root, mirror)

    report = bucketed_telemetry(state, extra_homes=(mirror,))
    assert report["execution_authorized"] is False
    assert report["surfaces"]["coverage"]["autopilot_runs"] == 1
    assert report["buckets"][0]["total"] == 1

    # Tools surface: unique_read_bytes == evidence len, repeated_read_bytes == evidence len (not double-counted as native!)
    mcp_read = next(row for row in report["surfaces"]["tools"] if row["tool_kind"] == "mcp" and row["tool_name"] == "read")
    ev_len = len(evidence.read_bytes())
    assert mcp_read["unique_read_bytes"] == ev_len
    assert mcp_read["repeated_read_bytes"] == ev_len
    assert not any(row["tool_kind"] == "native" and row["tool_name"] == "read_file" for row in report["surfaces"]["tools"])

    # Prompt sections surface populated with exact section spans
    section_names = {row["section"] for row in report["surfaces"]["prompt_sections"]}
    assert {"workflow_instructions", "agent_instructions", "shared_task", "framing"} <= section_names

    # Standalone graph fact folded alongside Autopilot without double counting
    surface_facts.write_standalone_fact(
        state.root, project="demo", kind="graph", run_id="graphrun0001",
        payload={
            "workflow_id": "standalone-wf", "workflow_version": "1.0.0", "status": "succeeded",
            "nodes": [{"node": "root/step", "role": "analyst", "kind": "agent", "status": "succeeded", "attempt_id": None}],
            "tool_runs": [{"node": "root/tool", "capability": "job.local", "status": "succeeded"}],
            "leaf_run_ids": [],
        },
    )
    with_standalone = bucketed_telemetry(state, extra_homes=(mirror,))
    assert with_standalone["surfaces"]["coverage"]["standalone_graphs"] == 1
    assert any(n["origin"] == "standalone_graph" and n["workflow_id"] == "standalone-wf" for n in with_standalone["surfaces"]["nodes"])
    assert any(t["tool_kind"] == "workflow" and t["tool_name"] == "job.local" for t in with_standalone["surfaces"]["tools"])


def test_knowledge_citation_requires_matching_delivered_revision(tmp_path):
    """Voluntary citation credits ONLY matching delivered revision (never wrong revision or unread pointer)."""
    fold = surface_telemetry.SurfaceFold()
    state = State(tmp_path / "state")
    leaves = {_WRITER: {"path": _WRITER, "role": "implementer"}}
    aid = "a" * 32
    dig_v1 = "1" * 64
    dig_v2 = "2" * 64
    # Simulate an attempt where case-a rev 1 was delivered (via lesson handle) and cited as rev 1 (VALID),
    # while case-b rev 1 was delivered and cited as rev 2 (WRONG REVISION -> 0 credit),
    # and case-c rev 1 was offered as sibling pointer only (UNREAD -> 0 credit).
    run = {
        "run_id": "run001",
        "project": "demo",
        "status": "completed",
        "round": 1,
        "workflow": {"id": "opt-loop", "version": "1.0.0"},
        "initial_context": {
            "recalled_lessons": {
                "handles": [
                    {"uri": "memory://demo/case-a/1", "revision": 1, "sha256": dig_v1, "category": "verified_win", "text_span": [0, 80]},
                    {"uri": "memory://demo/case-b/1", "revision": 1, "sha256": dig_v2, "category": "verified_win", "text_span": [80, 160]},
                ],
            },
        },
        "node_states": {
            _WRITER: {
                "status": "completed",
                "last_run_id": aid,
                "sibling_pointers": [
                    {"case_id": "case-c", "revision": 1, "sha256": "3" * 64, "uri": "shared-case://case-c/1", "keyword": "oom"},
                ],
            },
        },
    }
    snap = {"project": "demo", "run_id": "run001", "workflow_id": "opt-loop", "status": "completed"}
    cls = surface_telemetry.classify_run_events([
        {"event": "leaf_dispatched", "details": {"node": _WRITER, "agent_run_id": aid, "round": 1, "used_custom_runner": True}},
        {"event": "leaf_completed", "details": {"node": _WRITER, "agent_run_id": aid, "round": 1}},
    ], leaves, run=run)
    observed = {
        aid: {
            "result": {
                "available": True,
                "document": {
                    "summary": "Used memory://demo/case-a/1 and cited wrong memory://demo/case-b/2 and unread shared-case://case-c/1",
                },
            },
        },
    }
    # Attempt-specific post-trimming proof (no fallback reconstruction from recalled_lessons)
    assert surface_facts.write_attempt_fact(
        state.root,
        project="demo",
        run_id="run001",
        attempt_id=aid,
        payload={
            "origin": "autopilot",
            "node": _WRITER,
            "round": 1,
            "knowledge": {
                "lessons_offered": 2,
                "lessons_delivered_bytes": 160,
                "delivered_lessons": [
                    {"kind": "lesson", "id": "case-a", "revision": 1, "sha256": dig_v1, "uri": "memory://demo/case-a/1", "bytes": 80},
                    {"kind": "lesson", "id": "case-b", "revision": 1, "sha256": dig_v2, "uri": "memory://demo/case-b/1", "bytes": 80},
                ],
            },
        },
    )
    fold.observe_autopilot_run(
        state, snap, run, complete=True, leaves=leaves, classification=cls,
        observed_attempts=observed, attempt_tokens={aid: {}}, attempt_incomplete={aid: False},
    )
    by_id = {row["id"]: row for row in fold.summarize()["knowledge"]}
    assert by_id["case-a"]["delivered_l1_or_body"] == 1
    assert by_id["case-a"]["voluntary_resolved_citations"] == 1
    assert by_id["case-b"]["delivered_l1_or_body"] == 1
    assert by_id["case-b"]["voluntary_resolved_citations"] == 0
    assert by_id["case-c"]["offered_l0"] == 1
    assert by_id["case-c"]["delivered_l1_or_body"] == 0
    assert by_id["case-c"]["voluntary_resolved_citations"] == 0
    assert by_id["case-a"]["outcome_correlation"]["denominator"] == "distinct_exposed_runs"
    assert by_id["case-a"]["outcome_correlation"]["exposed_runs"] == 1
    assert by_id["case-a"]["outcome_correlation"]["completion_rate"] == 1.0


def test_shared_case_l0_l1_decision_cards_and_full_markdown_freeze(tmp_path, monkeypatch, capsys):
    library = tmp_path / "lib"
    library.mkdir()
    monkeypatch.setattr(shared_cases, "now", lambda: _NOW.isoformat())

    meta = {
        "id": "nccl-allreduce-hang",
        "revision": 1,
        "title": "NCCL AllReduce timeout under mismatched subnet",
        "aliases": ["nccl hang"],
        "error_signatures": ["Watchdog caught collective operation timeout"],
        "applicability": {"project": "trainer", "technology": "nccl", "environment": "linux-h200", "versions": ["2.23"]},
        "status": "verified",
        "sources": [{"uri": "https://example.invalid/nccl-case", "revision": "b" * 40}],
        "expires_at": (_NOW + timedelta(days=60)).isoformat(),
    }

    # 1. Complete Decision Card with all 5 fields
    complete_body = (
        "## Scope\nMulti-node H200 training with NCCL 2.23 on dual-NIC hosts.\n\n"
        "## Refusal Conditions\nDo not apply on single-node NVLink-only runs.\n\n"
        "## Falsifier\nRun NCCL_DEBUG=INFO single-step allreduce; if IB QP setup succeeds, this case is falsified.\n\n"
        "## Evidence Pointer\nhttps://example.invalid/nccl-case@" + "b" * 40 + "\n\n"
        "## Revisit Trigger\nRevisit after upgrading NCCL >= 2.25 or changing NIC topology.\n"
    )
    complete_draft = tmp_path / "complete.md"
    complete_md = f"---\n{json.dumps(meta)}\n---\n{complete_body}"
    complete_draft.write_text(complete_md, encoding="utf-8")
    complete_sha = hashlib.sha256(complete_draft.read_bytes()).hexdigest()
    shared_cases.publish(library, complete_draft, 0, sha256=complete_sha)

    # Default show remains backwards compatible (no decision_card key)
    plain = shared_cases.show(library, "nccl-allreduce-hang")
    assert "decision_card" not in plain
    assert plain["markdown"] == complete_md

    # --card CLI exposes L0 pointer and L1 complete Decision Card <= 4 KiB
    assert cli.main([
        "project", "memory", "shared", "show", "nccl-allreduce-hang",
        "--library", str(library), "--card",
    ]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["l0_pointer"] == {
        "case_id": "nccl-allreduce-hang",
        "revision": 1,
        "digest": complete_sha,
        "applicability": meta["applicability"],
        "match_reason": "direct",
    }
    card = shown["decision_card"]
    assert card["level"] == "L1"
    assert card["status"] == "complete"
    assert card["missing_fields"] == []
    assert card["source_digest"] == complete_sha
    assert card["truncated"] is False
    assert card["byte_length"] <= 4096
    assert "Multi-node H200" in card["scope"]
    assert "single-node NVLink" in card["refusal_conditions"]
    assert "NCCL_DEBUG=INFO" in card["falsifier"]
    assert "Revisit after upgrading" in card["revisit_trigger"]

    # 2. Partial Decision Card visibly flags missing fields
    partial_meta = {**meta, "id": "partial-case"}
    partial_md = f"---\n{json.dumps(partial_meta)}\n---\n# Summary\nOnly symptom notes, no refusal or falsifier.\n"
    partial_card = shared_cases.decision_card(partial_md)
    assert partial_card["status"] == "partial"
    assert partial_card["missing_fields"] == ["falsifier", "refusal_conditions", "revisit_trigger"]
    assert partial_card["scope"] is not None
    assert partial_card["evidence_pointer"] is not None
    assert partial_card["byte_length"] <= 4096

    # 3. Oversized body truncates L1 card cleanly to <= 4 KiB while freeze_sibling keeps FULL authorized Markdown!
    huge_meta = {**meta, "id": "oversized-case"}
    huge_body = (
        "## Scope\n" + ("S" * 3000) + "\n\n"
        "## Refusal Conditions\n" + ("R" * 3000) + "\n\n"
        "## Falsifier\n" + ("F" * 3000) + "\n\n"
        "## Revisit Trigger\n" + ("T" * 3000) + "\n"
    )
    huge_draft = tmp_path / "huge.md"
    huge_md = f"---\n{json.dumps(huge_meta)}\n---\n{huge_body}"
    huge_draft.write_text(huge_md, encoding="utf-8")
    huge_sha = hashlib.sha256(huge_draft.read_bytes()).hexdigest()
    shared_cases.publish(library, huge_draft, 0, sha256=huge_sha)

    huge_shown = shared_cases.show(library, "oversized-case", include_card=True)
    assert huge_shown["decision_card"]["truncated"] is True
    assert huge_shown["decision_card"]["byte_length"] <= 4096
    assert huge_shown["decision_card"]["source_digest"] == huge_sha

    # freeze_sibling MUST freeze full authorized Markdown bytes (NOT the 4 KiB card!)
    run_dir = tmp_path / "run_dir"
    run_dir.mkdir()
    frozen = _grants.freeze_sibling(
        run_dir, library, {"case_id": "oversized-case", "revision": 1, "sha256": huge_sha, "keyword": "timeout"},
    )
    assert frozen["handle"]["size_bytes"] == len(huge_md.encode("utf-8"))
    assert frozen["handle"]["size_bytes"] > 12_000
    assert frozen["handle"]["sha256"] == huge_sha


def test_p1_symlink_escape_corrupt_facts_and_overflow_bounds(tmp_path):
    """P1-2, P1-3, P2-10: O_NOFOLLOW blocks symlink escapes; corrupt/overflow facts skip cleanly."""
    state = State(tmp_path / "state")
    outside = tmp_path / "outside"
    outside.mkdir()
    (state.root / "observations").symlink_to(outside)

    assert surface_facts.write_attempt_fact(
        state.root, project="demo", run_id="run1", attempt_id="att1",
        payload={"origin": "autopilot", "node": _WRITER, "round": 1},
    ) is False
    assert surface_facts.write_standalone_fact(
        state.root, project="demo", kind="graph", run_id="g1",
        payload={"workflow_id": "wf", "status": "succeeded", "nodes": [], "tool_runs": [], "leaf_run_ids": []},
    ) is False
    assert list(outside.rglob("*")) == []

    # Fresh clean state for corrupt graph & overflow attempt fact checks
    clean = State(tmp_path / "clean")
    pdig = surface_facts.project_digest("demo")
    bad_graph_dir = clean.root / "observations" / "surfaces" / "_standalone" / pdig
    bad_graph_dir.mkdir(parents=True)
    # Missing project_digest (previously raised KeyError)
    (bad_graph_dir / "graph-bad1.json").write_text(
        json.dumps({"schema_version": 1, "kind": "graph", "origin": "standalone_graph"}),
        encoding="utf-8",
    )
    # Arbitrary unvalidated role/node text (must be rejected, never leaked)
    (bad_graph_dir / "graph-bad2.json").write_text(
        json.dumps({
            "schema_version": 1, "kind": "graph", "origin": "standalone_graph",
            "project_digest": pdig, "run_id": "bad2", "status": "succeeded",
            "nodes": [{"node": "root/secret-leak", "role": "PRIVATE_TEXT", "kind": "agent", "status": "succeeded", "attempt_id": None}],
            "tool_runs": [], "leaf_run_ids": [], "recorded_at": _NOW.isoformat(),
        }),
        encoding="utf-8",
    )
    assert surface_facts.iter_standalone_facts(clean.root, project="demo") == []
    report = bucketed_telemetry(clean, project="demo")
    assert "PRIVATE_TEXT" not in json.dumps(report)

    # 401-digit integer share & mismatched section totals must never raise OverflowError or pass validation
    att_dir = clean.root / "observations" / "surfaces" / pdig / "run1"
    att_dir.mkdir(parents=True)
    (att_dir / "att1.json").write_text(
        json.dumps({
            "schema_version": 1, "origin": "autopilot", "project_digest": pdig,
            "run_id": "run1", "attempt_id": "att1", "prompt_bytes": 100,
            "prompt_sections": {
                "render_path": "ordinary", "total_utf8_bytes": 100, "unattributed_bytes": 0, "spilled_bytes": 0,
                "sections": [{"section": "shared_task", "order": 0, "utf8_bytes": 50, "share": 10**400, "repeats": 1, "source_bytes": None}],
            },
        }),
        encoding="utf-8",
    )
    assert surface_facts.read_attempt_fact(clean.root, project="demo", run_id="run1", attempt_id="att1") is None


def test_p1_closed_permission_scopes_and_exact_lesson_delivery(tmp_path):
    """P1-4, P1-6, P2-6: No private paths in tool scopes; blind reviewers & foreign URIs get zero lesson credit."""
    state = State(tmp_path / "state")
    fold = surface_telemetry.SurfaceFold()
    leaves = {
        _WRITER: {"path": _WRITER, "role": "implementer", "permissions": {"write": ["workspace/private/secret.md"]}},
        _REVIEW: {"path": _REVIEW, "role": "reviewer", "input_projection": "blind_problem_brief", "review_requirement": "required"},
    }
    w_aid, r_aid = "w" * 32, "r" * 32
    dig = "4" * 64
    run = {
        "run_id": "run_iso",
        "project": "demo",
        "status": "completed",
        "round": 1,
        "workflow": {"id": "opt-loop", "version": "1.0.0"},
        "initial_context": {
            "recalled_lessons": {
                "text": "historical-advisory\n\n[verified_win] memory://demo/case-x/1 sha256=" + dig + "\nBody",
                "handles": [
                    {"uri": "memory://demo/case-x/1", "revision": 1, "sha256": dig, "category": "verified_win", "text_span": [0, 70]},
                ],
            },
        },
        "node_states": {
            _WRITER: {"status": "completed", "last_run_id": w_aid},
            _REVIEW: {"status": "completed", "last_run_id": r_aid},
        },
    }
    snap = {"project": "demo", "run_id": "run_iso", "workflow_id": "opt-loop", "status": "completed"}
    cls = surface_telemetry.classify_run_events([
        {"event": "leaf_dispatched", "details": {"node": _WRITER, "agent_run_id": w_aid, "round": 1, "used_custom_runner": True}},
        {"event": "leaf_completed", "details": {"node": _WRITER, "agent_run_id": w_aid, "round": 1}},
        {"event": "leaf_dispatched", "details": {"node": _REVIEW, "agent_run_id": r_aid, "round": 1, "used_custom_runner": True}},
        {"event": "leaf_completed", "details": {"node": _REVIEW, "agent_run_id": r_aid, "round": 1}},
    ], leaves, run=run)
    observed = {
        # Writer cites foreign project URI -> 0 citation credit!
        w_aid: {"result": {"available": True, "document": {"summary": "See memory://other/case-x/1 and shared-case://case-x/1234567890"}}},
        # Blind reviewer echoes real URI -> must get ZERO lesson exposure/delivery/citation credit!
        r_aid: {"result": {"available": True, "document": {"summary": "See memory://demo/case-x/1"}}},
    }
    # Writer attempt fact records actual post-trimming delivered lesson; blind reviewer delivers none.
    assert surface_facts.write_attempt_fact(
        state.root,
        project="demo",
        run_id="run_iso",
        attempt_id=w_aid,
        payload={
            "origin": "autopilot",
            "node": _WRITER,
            "round": 1,
            "knowledge": {
                "lessons_offered": 1,
                "lessons_delivered_bytes": 70,
                "delivered_lessons": [
                    {"kind": "lesson", "id": "case-x", "revision": 1, "sha256": dig, "uri": "memory://demo/case-x/1", "bytes": 70},
                ],
            },
        },
    )
    assert surface_facts.write_attempt_fact(
        state.root,
        project="demo",
        run_id="run_iso",
        attempt_id=r_aid,
        payload={"origin": "autopilot", "node": _REVIEW, "round": 1, "knowledge": {"delivered_lessons": []}},
    )
    fold.observe_autopilot_run(
        state, snap, run, complete=True, leaves=leaves, classification=cls,
        observed_attempts=observed, attempt_tokens={w_aid: {}, r_aid: {}}, attempt_incomplete={w_aid: False, r_aid: False},
    )
    summary = fold.summarize()
    # P1-4: closed permission scope, no private file path leaked
    tool_names = {(row["tool_kind"], row["tool_name"]) for row in summary["tools"]}
    assert ("native", "write:workspace") in tool_names
    assert "secret.md" not in json.dumps(summary)

    # P1-6 + P2-6: lesson delivered ONCE (writer only, NOT blind reviewer); 0 citations (foreign project rejected!)
    case_x = next(row for row in summary["knowledge"] if row["id"] == "case-x")
    assert case_x["delivered_l1_or_body"] == 1
    assert case_x["voluntary_resolved_citations"] == 0


def test_p2_cross_round_retry_failed_timing_and_64kib_cap(tmp_path):
    """P2-1, P2-7, P2-12: Cross-round replacement, failed/wait active time, and strict <64 KiB cap."""
    state = State(tmp_path / "state")
    leaves = [{"path": _WRITER, "role": "implementer"}, {"path": _REVIEW, "role": "reviewer", "review_requirement": "required"}]

    t0 = datetime(2026, 2, 1, 10, 0, 0, tzinfo=UTC)
    t1 = t0 + timedelta(seconds=60)
    t2 = t1 + timedelta(seconds=5)
    t3 = t2 + timedelta(seconds=2)
    cls = surface_telemetry.classify_run_events([
        {"event": "leaf_dispatched", "timestamp": t0.isoformat(), "details": _attempt("a1", round_num=1)},
        {"event": "leaf_failed", "timestamp": t1.isoformat(), "details": {**_attempt("a1", round_num=1), "elapsed_seconds": 60.0}},
        {"event": "leaf_dispatched", "timestamp": t2.isoformat(), "details": _attempt("a2", round_num=1)},
        {"event": "leaf_completed", "timestamp": t3.isoformat(), "details": {**_attempt("a2", round_num=1), "elapsed_seconds": 2.0}},
        # Round-1 review retried in round 2 (cross-round replacement: first dispatch in round 2!)
        {"event": "leaf_dispatched", "timestamp": t0.isoformat(), "details": _attempt("r1", node=_REVIEW, round_num=1)},
        {"event": "leaf_completed", "timestamp": t1.isoformat(), "details": _attempt("r1", node=_REVIEW, round_num=1)},
        {"event": "round_started", "timestamp": t2.isoformat(), "details": {"round": 2}},
        {"event": "review_contract_retried", "timestamp": t2.isoformat(), "details": {"round": 2, "reopened_leaves": [_REVIEW], "previous_attempts": {_REVIEW: "r1"}}},
        {"event": "leaf_dispatched", "timestamp": t2.isoformat(), "details": _attempt("r2", node=_REVIEW, round_num=2)},
        {"event": "leaf_completed", "timestamp": t3.isoformat(), "details": _attempt("r2", node=_REVIEW, round_num=2)},
    ], {item["path"]: item for item in leaves})
    assert cls.dispatch_causes["review_replacement"] == 1
    assert cls.attempt_causes["r2"] == "review_replacement"
    assert sum(cls.attempt_active_durations[_WRITER]) == 62.0
    assert cls.attempt_wall_durations[_WRITER] == [60.0, 2.0]

    # P2-12: 90 distinct workflows must stay strictly below MAX_OUTPUT_BYTES (65,536 bytes)
    for idx in range(1, 91):
        _seed(state, idx, workflow=f"wf-stress-name-{idx:03d}", leaves=leaves)
    large_report = bucketed_telemetry(state, window_runs=100)
    assert len(canonical_json_bytes(large_report)) < MAX_OUTPUT_BYTES


def test_p2_card_budget_strict_cap_and_fenced_code_ignored(tmp_path):
    """P2-13, P2-14: Card budgets <= 4096 enforced strictly; headings in fenced code blocks ignored."""
    meta = {
        "id": "fence-budget-case", "revision": 1, "title": "Fenced code and CJK card test",
        "aliases": ["cjk-card"], "error_signatures": ["timeout"],
        "applicability": {"project": "demo", "technology": "torch", "environment": "linux", "versions": ["2.7"]},
        "status": "verified",
        "sources": [{"uri": "https://example.invalid/doc", "revision": "c" * 40}],
        "expires_at": None,
    }
    # Headings ONLY inside fenced markdown block -> MUST NOT satisfy refusal/falsifier/revisit!
    fenced_body = (
        "## Scope\nReal scope.\n\n"
        "```markdown\n"
        "## Refusal Conditions\nExample only\n"
        "## Falsifier\nExample only\n"
        "## Revisit Trigger\nExample only\n"
        "```\n"
    )
    fenced_md = f"---\n{json.dumps(meta)}\n---\n{fenced_body}"
    fenced_card = shared_cases.decision_card(fenced_md)
    assert fenced_card["status"] == "partial"
    assert fenced_card["missing_fields"] == ["falsifier", "refusal_conditions", "revisit_trigger"]

    # Reject max_bytes > 4096
    cjk_md = f"---\n{json.dumps(meta)}\n---\n## Scope\n" + ("中" * 2000) + "\n"
    try:
        shared_cases.decision_card(cjk_md, max_bytes=8192)
        raise AssertionError("Expected ValueError for max_bytes > 4096")
    except ValueError:
        pass
    cjk_card = shared_cases.decision_card(cjk_md, max_bytes=4096)
    assert cjk_card["truncated"] is True
    assert cjk_card["byte_length"] == len(canonical_json_bytes(cjk_card)) <= 4096

    # Tight 512-byte budget must never return > 512 bytes (either trims <= 512 or raises ValueError)
    tight_body = (
        "## Scope\n" + ("a" * 32) + "\n"
        "## Refusal Conditions\n" + ("b" * 32) + "\n"
        "## Falsifier\n" + ("c" * 32) + "\n"
        "## Evidence Pointer\n" + ("d" * 32) + "\n"
        "## Revisit Trigger\n" + ("e" * 32) + "\n"
    )
    tight_md = f"---\n{json.dumps(meta)}\n---\n{tight_body}"
    try:
        tight_card = shared_cases.decision_card(tight_md, max_bytes=512)
        assert tight_card["byte_length"] == len(canonical_json_bytes(tight_card)) <= 512
    except ValueError:
        pass


def test_p2_result_only_vs_stream_json_claude_compaction(tmp_path):
    """P2-2: Single-object Claude --output-format json stays unknown; stream-json reports observed 0."""
    from ergora.identity import sha256_bytes
    from ergora.operations._attempt_diagnostics import Diagnostics

    state = State(tmp_path / "state")
    # 1. Single-object result JSON -> compaction_observable is False (unknown)
    aid_single = "a" * 32
    d1 = state.root / "runs" / aid_single
    d1.mkdir(parents=True)
    raw1 = (json.dumps({"type": "result", "usage": {"input_tokens": 20, "output_tokens": 5}}) + "\n").encode()
    (d1 / "stdout.txt").write_bytes(raw1)
    diag1 = Diagnostics()
    diag1.observe(state, {"source": "claude-code", "attempt_id": aid_single, "source_artifact": "stdout.txt", "source_sha256": sha256_bytes(raw1)})
    assert diag1.compaction_observable is False
    assert diag1.compactions == 0

    # 2. Streaming JSONL (system/init + result) -> compaction_observable is True (known 0)
    aid_stream = "b" * 32
    d2 = state.root / "runs" / aid_stream
    d2.mkdir(parents=True)
    raw2 = (
        json.dumps({"type": "system", "subtype": "init", "model": "claude-opus-4-6"}) + "\n"
        + json.dumps({"type": "result", "usage": {"input_tokens": 20, "output_tokens": 5}}) + "\n"
    ).encode()
    (d2 / "stdout.txt").write_bytes(raw2)
    diag2 = Diagnostics()
    diag2.observe(state, {"source": "claude-code", "attempt_id": aid_stream, "source_artifact": "stdout.txt", "source_sha256": sha256_bytes(raw2)})
    assert diag2.compaction_observable is True
    assert diag2.compactions == 0


def test_p1_standalone_graph_with_tool_node_records_under_project_id(base, tmp_path):
    """P1-5: Standalone graph passes receipt['project'] string and joins executed tool nodes."""
    from fixtures.review_support import make_packet_source

    from ergora.agents.workflows import graphs
    from ergora.review import packets

    state, _, folder = base
    repo, _, options = make_packet_source(tmp_path)
    packet_dir = tmp_path / "packet"
    packet_receipt = packets.prepare(repo, destination=packet_dir, **options)
    projects.create(state, "demo", repo)
    tool_wf = {
        "schema_version": 1,
        "id": "hotspot-tool-wf",
        "version": "1.0.0",
        "description": "Standalone hotspot tool workflow",
        "resources": [],
        "permissions": {"read": ["workspace", "definitions"], "write": [], "shell": False, "network": []},
        "limits": wf.LIMITS,
        "inputs": ["request"],
        "outputs": {"hotspots": {"node": "scan", "output": "result"}},
        "nodes": [{
            "id": "scan",
            "operation": "tool",
            "capability": "review.hotspots",
            "depends_on": [],
            "inputs": {"request": {"input": "request"}},
        }],
    }
    wf_dir = wf.write_bundle(folder / "hotspot-wf", tool_wf)
    workflows.import_bundle(state, wf_dir)
    manifest_dir = tmp_path / "manifest"
    grant = {"schema_version": 1, "permissions": tool_wf["permissions"], "limits": wf.LIMITS}
    manifest = workflows.prepare_manifest(state.root, "hotspot-tool-wf", "1.0.0", grant, manifest_dir)
    run_out = tmp_path / "graph-out"
    receipt = graphs.run_graph(
        state, "demo", manifest_dir, manifest["digest"],
        {"request": {"directory": str(packet_dir), "packet_sha256": packet_receipt["packet_sha256"]}},
        run_out, max_prompt_bytes=32_768, timeout=30,
        allowed_tools=("review.hotspots",),
    )
    assert receipt["status"] == "succeeded", receipt
    facts = surface_facts.iter_standalone_facts(state.root, project="demo")
    assert len(facts) == 1
    assert facts[0]["workflow_id"] == "hotspot-tool-wf"
    assert facts[0]["nodes"][0]["node"] == "root/scan"
    assert facts[0]["nodes"][0]["status"] == "succeeded"

    report = bucketed_telemetry(state, project="demo")
    assert report["surfaces"]["coverage"]["standalone_graphs"] == 1
    scan_node = next(n for n in report["surfaces"]["nodes"] if n["node"] == "root/scan")
    assert scan_node["active_runs"] == 1
    assert scan_node["skipped_runs"] == 0
    assert scan_node["completed_attempts"] == 1


def test_r2_p1_identifier_validation_uri_agreement_and_no_recall_fabrication(tmp_path):
    """R2 P1-2, P1-3: Reject path-shaped IDs & URI mismatches; missing attempt fact never fabricates lesson delivery."""
    state = State(tmp_path / "state")
    pdig = surface_facts.project_digest("demo")
    dig = "5" * 64

    # 1. Reject path-shaped workflow_id and lesson id on write AND on read
    assert surface_facts.write_standalone_fact(
        state.root, project="demo", kind="graph", run_id="gbad",
        payload={
            "workflow_id": "workspace/private/foo.md", "status": "succeeded",
            "nodes": [], "tool_runs": [], "leaf_run_ids": [],
        },
    ) is False
    assert surface_facts.write_attempt_fact(
        state.root, project="demo", run_id="r1", attempt_id="a1",
        payload={
            "origin": "autopilot", "node": _WRITER, "round": 1,
            "knowledge": {
                "delivered_lessons": [{
                    "kind": "lesson", "id": "workspace/private/foo.md", "revision": 1,
                    "sha256": dig, "uri": "memory://demo/real-id/1", "bytes": 40,
                }],
            },
        },
    ) is False
    # Valid slug id that disagrees with URI embedded id or revision -> rejected!
    assert surface_facts.write_attempt_fact(
        state.root, project="demo", run_id="r1", attempt_id="a2",
        payload={
            "origin": "autopilot", "node": _WRITER, "round": 1,
            "knowledge": {
                "delivered_lessons": [{
                    "kind": "lesson", "id": "spoofed-id", "revision": 1,
                    "sha256": dig, "uri": "memory://demo/real-id/1", "bytes": 40,
                }],
            },
        },
    ) is False

    # Plant forged files directly on disk -> readers MUST reject both!
    sdir = state.root / "observations" / "surfaces" / "_standalone" / pdig
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "graph-forged.json").write_text(json.dumps({
        "schema_version": 1, "origin": "standalone_graph", "kind": "graph",
        "project_digest": pdig, "run_id": "forged", "workflow_id": "workspace/private/foo.md",
        "workflow_version": "1.0.0", "manifest_digest": None, "status": "succeeded",
        "nodes": [], "tool_runs": [], "leaf_run_ids": [], "recorded_at": _NOW.isoformat(),
    }), encoding="utf-8")
    assert surface_facts.iter_standalone_facts(state.root, project="demo") == []

    adir = state.root / "observations" / "surfaces" / pdig / "r1"
    adir.mkdir(parents=True, exist_ok=True)
    (adir / "forged.json").write_text(json.dumps({
        "schema_version": 1, "origin": "autopilot", "project_digest": pdig,
        "run_id": "r1", "attempt_id": "forged",
        "knowledge": {
            "delivered_lessons": [{
                "kind": "lesson", "id": "spoofed", "revision": 1,
                "sha256": dig, "uri": "memory://demo/actual/1", "bytes": 50,
            }],
        },
    }), encoding="utf-8")
    assert surface_facts.read_attempt_fact(state.root, project="demo", run_id="r1", attempt_id="forged") is None

    # 2. Missing attempt fact with recalled_lessons on run -> 0 fabricated delivery/exposure/bytes
    fold = surface_telemetry.SurfaceFold()
    leaves = {_WRITER: {"path": _WRITER, "role": "implementer"}}
    aid = "f" * 32
    run = {
        "run_id": "run_trimmed", "project": "demo", "status": "completed", "round": 1,
        "workflow": {"id": "opt-loop", "version": "1.0.0"},
        "initial_context": {
            "recalled_lessons": {
                "text": "historical-advisory\n\nBody",
                "handles": [{"uri": "memory://demo/trimmed-lesson/1", "revision": 1, "sha256": dig, "category": "verified_win", "text_span": [0, 277]}],
            },
        },
        "node_states": {_WRITER: {"status": "completed", "last_run_id": aid}},
    }
    snap = {"project": "demo", "run_id": "run_trimmed", "workflow_id": "opt-loop", "status": "completed"}
    cls = surface_telemetry.classify_run_events([
        {"event": "leaf_dispatched", "details": {"node": _WRITER, "agent_run_id": aid, "round": 1, "used_custom_runner": True}},
        {"event": "leaf_completed", "details": {"node": _WRITER, "agent_run_id": aid, "round": 1}},
    ], leaves, run=run)
    observed = {aid: {"result": {"available": True, "document": {"summary": "See memory://demo/trimmed-lesson/1"}}}}
    fold.observe_autopilot_run(
        state, snap, run, complete=True, leaves=leaves, classification=cls,
        observed_attempts=observed, attempt_tokens={aid: {}}, attempt_incomplete={aid: False},
    )
    summary = fold.summarize()
    assert summary["knowledge"] == []
    assert summary["knowledge_summary"]["missing_lesson_proof_attempts"] == 1


def test_r2_p1_async_graph_handoff_and_zero_thread_leak_flush(base, tmp_path, monkeypatch):
    """R2 P1-1, P2-1: Graph publication hands off asynchronously; flush_pending timeouts spawn zero waiter threads."""
    import threading
    import time

    from fixtures.review_support import make_packet_source

    from ergora.agents.workflows import graphs
    from ergora.review import packets

    # 1. Verify flush_pending spawns ZERO threads even under 15 consecutive timeouts
    release = threading.Event()
    started = threading.Event()

    def _blocker() -> None:
        started.set()
        release.wait(timeout=5.0)

    try:
        assert surface_facts.enqueue_best_effort(_blocker) is True
        assert started.wait(timeout=2.0)
        before = threading.active_count()
        for _ in range(15):
            assert surface_facts.flush_pending(timeout=0.005) is False
        after = threading.active_count()
        assert after <= before
    finally:
        release.set()
        assert surface_facts.flush_pending(timeout=2.0) is True

    # 2. Verify graphs.run_graph returns immediately even when write_standalone_fact sleeps
    state, _, folder = base
    repo, _, options = make_packet_source(tmp_path)
    packet_dir = tmp_path / "packet2"
    packet_receipt = packets.prepare(repo, destination=packet_dir, **options)
    projects.create(state, "demo", repo)
    tool_wf = {
        "schema_version": 1, "id": "async-graph-wf", "version": "1.0.0", "description": "Async graph fact check",
        "resources": [], "permissions": {"read": ["workspace", "definitions"], "write": [], "shell": False, "network": []},
        "limits": wf.LIMITS, "inputs": ["request"], "outputs": {"hotspots": {"node": "scan", "output": "result"}},
        "nodes": [{"id": "scan", "operation": "tool", "capability": "review.hotspots", "depends_on": [], "inputs": {"request": {"input": "request"}}}],
    }
    workflows.import_bundle(state, wf.write_bundle(folder / "async-wf", tool_wf))
    manifest_dir = tmp_path / "manifest2"
    grant = {"schema_version": 1, "permissions": tool_wf["permissions"], "limits": wf.LIMITS}
    manifest = workflows.prepare_manifest(state.root, "async-graph-wf", "1.0.0", grant, manifest_dir)

    real_write = surface_facts.write_standalone_fact
    pub_release = threading.Event()
    pub_entered = threading.Event()

    def _slow_write(*args, **kwargs):
        pub_entered.set()
        pub_release.wait(timeout=5.0)
        return real_write(*args, **kwargs)

    monkeypatch.setattr(surface_facts, "write_standalone_fact", _slow_write)
    t0 = time.monotonic()
    try:
        receipt = graphs.run_graph(
            state, "demo", manifest_dir, manifest["digest"],
            {"request": {"directory": str(packet_dir), "packet_sha256": packet_receipt["packet_sha256"]}},
            tmp_path / "graph-async-out", max_prompt_bytes=32_768, timeout=10,
            allowed_tools=("review.hotspots",),
        )
        elapsed = time.monotonic() - t0
        assert receipt["status"] == "succeeded"
        assert elapsed < 2.0  # Returned without blocking on pub_release!
        assert pub_entered.wait(timeout=2.0)
    finally:
        pub_release.set()
        assert surface_facts.flush_pending(timeout=2.0) is True


def test_r2_p2_inspector_role_windowing_failed_tool_and_per_resource_reads(tmp_path, monkeypatch):
    """R2 P2-5, P2-6, P2-7, P2-8: Inspector role preserved; workflow filter precedes cap; 2-leaf graph window=1; failed tool calls; per-resource reads."""
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    init_git_repo(repo)
    projects.create(state, "demo", repo)

    # P2-5: inspector role preserved (not rewritten to 'agent')
    assert surface_facts.write_standalone_fact(
        state.root, project="demo", kind="graph", run_id="ginsp",
        payload={
            "workflow_id": "target-wf", "workflow_version": "1.0.0", "status": "succeeded",
            "nodes": [
                {"node": "root/inspect", "role": "inspector", "kind": "agent", "status": "succeeded", "attempt_id": "leaf1"},
                {"node": "root/choose", "role": "choose-agent", "kind": "choose-agent", "status": "succeeded", "attempt_id": None},
                {"node": "root/review", "role": "reviewer", "kind": "agent", "status": "succeeded", "attempt_id": "leaf2"},
            ],
            "tool_runs": [], "leaf_run_ids": ["leaf1", "leaf2"],
        },
    )
    # P2-6: 1,010 unrelated graph files MUST NOT hide the sole matching 'target-wf' graph
    pdig = surface_facts.project_digest("demo")
    sdir = state.root / "observations" / "surfaces" / "_standalone" / pdig
    sdir.mkdir(parents=True, exist_ok=True)
    for idx in range(1010):
        (sdir / f"graph-other{idx:04d}.json").write_text(json.dumps({
            "schema_version": 1, "origin": "standalone_graph", "kind": "graph",
            "project_digest": pdig, "run_id": f"other{idx:04d}", "workflow_id": "noise-wf",
            "workflow_version": "1.0.0", "manifest_digest": None, "status": "succeeded",
            "nodes": [], "tool_runs": [], "leaf_run_ids": [], "recorded_at": _NOW.isoformat(),
        }), encoding="utf-8")

    # Seed both child agent runs for 'ginsp' so window=1 loads BOTH children
    for aid, inst, role in (("leaf1", "root/inspect", "inspector"), ("leaf2", "root/review", "reviewer")):
        doc = {
            "schema_version": 1, "kind": "composition-agent-run", "id": aid, "project": "demo",
            "status": "succeeded", "role": role, "input_digest": "a" * 64, "policy": {"mode": "text-only"},
            "input_request": {"root": {"id": "target-wf", "version": "1.0.0"}, "instance": inst, "input_origin": "workflow-port"},
            "started": _NOW.isoformat(), "finished": _NOW.isoformat(),
        }
        with state.transaction() as db:
            db.execute("INSERT INTO agent_runs VALUES(?,?,?)", (aid, "demo", json.dumps(doc)))

    report = bucketed_telemetry(state, project="demo", workflow="target-wf", window_runs=1)
    assert report["surfaces"]["coverage"]["standalone_graphs"] == 1
    nodes_by_path = {n["node"]: n for n in report["surfaces"]["nodes"]}
    assert nodes_by_path["root/inspect"]["role"] == "inspector"
    assert nodes_by_path["root/choose"]["active_runs"] == 1
    assert nodes_by_path["root/choose"]["skipped_runs"] == 0
    # Both child attempts of the selected graph were inspected (2 missing sidecar attempts under window=1, not 1!)
    assert report["surfaces"]["coverage"]["sidecar_missing_attempts"] == 2

    # P2-8: Failed workflow tool leaf counts in calls AND observed_runs
    fold_tool = surface_telemetry.SurfaceFold()
    tool_leaves = {"root/run_job": {"path": "root/run_job", "role": "tool", "capability": "job.local"}}
    t_aid = "t" * 32
    tool_run = {
        "run_id": "run_tool_fail", "project": "demo", "status": "failed", "round": 1,
        "workflow": {"id": "tool-wf", "version": "1.0.0"}, "initial_context": {}, "node_states": {},
    }
    tool_snap = {"project": "demo", "run_id": "run_tool_fail", "workflow_id": "tool-wf", "status": "failed"}
    tool_cls = surface_telemetry.classify_run_events([
        {"event": "leaf_dispatched", "details": {"node": "root/run_job", "agent_run_id": t_aid, "round": 1}},
        {"event": "leaf_failed", "details": {"node": "root/run_job", "agent_run_id": t_aid, "round": 1, "error": "exit 1"}},
    ], tool_leaves, run=tool_run)
    fold_tool.observe_autopilot_run(
        state, tool_snap, tool_run, complete=True, leaves=tool_leaves, classification=tool_cls,
        observed_attempts={}, attempt_tokens={}, attempt_incomplete={},
    )
    wf_tool = next(t for t in fold_tool.summarize()["tools"] if t["tool_kind"] == "workflow" and t["tool_name"] == "job.local")
    assert wf_tool["calls"] == 1
    assert wf_tool["observed_runs"] == 1
    assert wf_tool["failures"] == 1

    # P2-7: Per-resource native read corroboration (server-audit-only != verified; partial sibling doesn't erase matched URI)
    from ergora.agents.attempts import run_delivery
    from ergora.agents.mcp import audit as mcp_audit
    from ergora.evidence import mcp_cleanup

    case_sha = "7" * 64
    sibling_ptr = [{"case_id": "c-one", "revision": 1, "sha256": case_sha}]
    fake_scope = {"tools": ["read"], "files": {}}
    fake_observed = {
        "input": {"available": True},
        "run": {"id": "a" * 32, "task_mcp": {"scope": {"sha256": "8" * 64}, "native": {"ok": True}}},
    }
    monkeypatch.setattr(run_delivery, "verified_input_scope", lambda *_a, **_k: (tmp_path / "x.scope.json", fake_scope, "g"))
    monkeypatch.setattr(mcp_audit, "read_audit", lambda *_a, **_k: b"")
    monkeypatch.setattr(mcp_audit, "native_receipt", lambda *_a, **_k: {"audit_capacity_reached": False})
    monkeypatch.setattr(mcp_audit, "same_receipt", lambda *_a, **_k: True)
    monkeypatch.setattr(mcp_cleanup, "parse_audit_events", lambda *_a, **_k: [])

    # Case A: server-audit-only (native_matched_covered_bytes is None) -> 0 verified bytes, 0 shared-case credit
    monkeypatch.setattr(run_delivery, "observed_read_coverage", lambda *_a, **_k: {
        "delivery_basis": "server_audit_only",
        "server_issued_covered_bytes": 12,
        "native_matched_covered_bytes": None,
        "repeated_read_bytes": 0,
        "resources": {
            "advisory/shared-cases/c-one/1.md": {
                "sha256": case_sha, "read_calls": 1, "server_issued_covered_bytes": 12,
                "native_matched_covered_bytes": None, "repeated_read_bytes": 0,
            },
        },
    })
    f_server = surface_telemetry.SurfaceFold()
    delivered_srv, inc_srv = f_server._observe_mcp_coverage_for_attempt(
        state, ("demo", "r1"), "demo", "r1", {"node": _WRITER, "mode": "task-mcp"}, fake_observed,
        sibling_pointers=sibling_ptr,
    )
    assert delivered_srv == {}
    assert inc_srv is True
    read_srv = next(t for t in f_server.summarize()["tools"] if t["tool_kind"] == "mcp" and t["tool_name"] == "read")
    assert read_srv["unique_read_bytes"] == 0
    assert read_srv["unverified_read_bytes"] == 12

    # Case B: c-one matched natively (12B), sibling URI uncorroborated (0/20B) -> c-one KEEPS its 12B credit!
    monkeypatch.setattr(run_delivery, "observed_read_coverage", lambda *_a, **_k: {
        "delivery_basis": "uncorroborated_server_reads",
        "server_issued_covered_bytes": 32,
        "native_matched_covered_bytes": 12,
        "repeated_read_bytes": 0,
        "resources": {
            "advisory/shared-cases/c-one/1.md": {
                "sha256": case_sha, "read_calls": 1, "server_issued_covered_bytes": 12,
                "native_matched_covered_bytes": 12, "repeated_read_bytes": 0,
            },
            "other/unmatched.txt": {
                "sha256": "9" * 64, "read_calls": 1, "server_issued_covered_bytes": 20,
                "native_matched_covered_bytes": 0, "repeated_read_bytes": 0,
            },
        },
    })
    f_mixed = surface_telemetry.SurfaceFold()
    delivered_mix, _ = f_mixed._observe_mcp_coverage_for_attempt(
        state, ("demo", "r2"), "demo", "r2", {"node": _WRITER, "mode": "task-mcp"}, fake_observed,
        sibling_pointers=sibling_ptr,
    )
    assert delivered_mix == {("c-one", 1): (case_sha, 12)}
    read_mix = next(t for t in f_mixed.summarize()["tools"] if t["tool_kind"] == "mcp" and t["tool_name"] == "read")
    assert read_mix["unique_read_bytes"] == 12
    assert read_mix["unverified_read_bytes"] == 20


def test_r2_p2_merged_prefix_skill_bytes_card_completeness_and_4space_fence():
    """R2 P2-9, P2-10, P2-11: Prefix skill measures emitted inherited block; tight card never claims complete with empty fields; 4-space fence stays inside code block."""
    # P2-9: Merged prefix skill with both root and child sources measures ONLY emitted inherited block
    selected = {
        "path": "root/leaf",
        "kind": "agent",
        "resources": [{
            "kind": "skill",
            "ids": ["root-skill", "leaf-skill"],
            "content_digest": "a" * 64,
            "skill": {"name": "merged-skill", "files": ["SKILL.md"]},
            "text": "Follow exact rule.",
            "sources": [
                {"instance": "root", "resource_id": "root-skill", "uri": "definitions/shared-skills/merged-skill/a.md"},
                {"instance": "root/leaf", "resource_id": "leaf-skill", "uri": "definitions/shared-skills/merged-skill/a.md"},
            ],
        }],
    }
    _, structs = workflows.measure_prompt_sections(
        {"instances": [selected]}, "root/leaf", b"shared\ntail", shared_task_bytes=7, compact_sources=True,
    )
    assert len(structs) == 1
    expected_emitted = 'Resource root-skill (skill) ["definitions/shared-skills/merged-skill/a.md"]\nFollow exact rule.'
    expected_extra = 'Additional sources for root-skill: ["definitions/shared-skills/merged-skill/a.md"]'
    assert structs[0]["rendered_bytes"] == len(expected_emitted.encode("utf-8"))
    assert structs[0]["duplicated_bytes"] == len(expected_extra.encode("utf-8"))

    # P2-10: Tight 512-byte budget with 5 64-byte fields MUST NOT return status=='complete' with empty fields!
    meta = {
        "id": "tight-five", "revision": 1, "title": "Tight five fields",
        "aliases": ["tight"], "error_signatures": ["err"],
        "applicability": {"project": "demo", "technology": "torch", "environment": "linux", "versions": ["2.7"]},
        "status": "verified",
        "sources": [{"uri": "https://example.invalid/doc", "revision": "d" * 40}],
        "expires_at": None,
    }
    five_64 = (
        "## Scope\n" + ("S" * 64) + "\n"
        "## Refusal Conditions\n" + ("R" * 64) + "\n"
        "## Falsifier\n" + ("F" * 64) + "\n"
        "## Evidence Pointer\n" + ("E" * 64) + "\n"
        "## Revisit Trigger\n" + ("T" * 64) + "\n"
    )
    try:
        card = shared_cases.decision_card(f"---\n{json.dumps(meta)}\n---\n{five_64}", max_bytes=512)
        assert card["byte_length"] == len(canonical_json_bytes(card)) <= 512
        for field in shared_cases.DECISION_CARD_FIELDS:
            assert card[field] != ""
        if card["status"] == "complete":
            assert card["missing_fields"] == []
            assert all(isinstance(card[f], str) and len(card[f]) > 0 for f in shared_cases.DECISION_CARD_FIELDS)
        else:
            assert card["status"] == "partial"
            assert card["missing_fields"] == sorted(f for f in shared_cases.DECISION_CARD_FIELDS if not card[f])
    except ValueError:
        pass

    # P2-11: CommonMark closing fence rule: 4+ leading spaces does NOT close a fenced code block!
    four_space_fence_body = (
        "## Scope\nReal scope.\n\n"
        "```markdown\n"
        "    ```\n"
        "## Refusal Conditions\nStill inside code block!\n"
        "## Falsifier\nStill inside code block!\n"
        "## Revisit Trigger\nStill inside code block!\n"
        "```\n"
    )
    c4 = shared_cases.decision_card(f"---\n{json.dumps(meta)}\n---\n{four_space_fence_body}")
    assert c4["status"] == "partial"
    assert c4["missing_fields"] == ["falsifier", "refusal_conditions", "revisit_trigger"]


def test_r2_p2_stable_graph_id_route_node_join_and_staged_evidence_reuse(tmp_path, monkeypatch):
    """R2 P2-2, P2-3, P2-4: Stable graph_run_id across pause/resume; executed choose-agent joined; staged evidence reused without re-hashing."""
    from types import SimpleNamespace

    from ergora.agents.workflows import graphs
    from ergora.autopilot.attempts import _agent_receipts
    from ergora.autopilot.dispatch import _dispatch

    # P2-3 + P2-4: Execute _execute_graph twice for the same graph directory (paused -> resumed with route_decisions + 2nd leaf)
    state = State(tmp_path / "state")
    gdir = tmp_path / "graph-run-dir"
    gdir.mkdir()
    composition = {
        "instances": [
            {"path": "root", "kind": "workflow"},
            {"path": "root/analyze", "kind": "agent", "role": "inspector"},
            {"path": "root/choose", "kind": "choose-agent"},
            {"path": "root/branch", "kind": "agent", "role": "reviewer"},
        ],
    }
    receipt = {
        "project": "demo",
        "root": {"id": "route-wf", "version": "1.0.0"},
        "manifest_digest": "a" * 64,
        "status": "incomplete",
        "pause_before_route": "root/choose",
        "leaves": [{"instance": "root/analyze", "status": "succeeded", "run_id": "run1"}],
        "route_decisions": [],
        "tool_runs": [],
    }

    def _make_run(outputs):
        return SimpleNamespace(
            state=state,
            directory=gdir,
            composition=composition,
            receipt=receipt,
            result_limit=65_536,
            unavailable_outputs=None,
            completed={},
            workflow=lambda: outputs,
            check_active=lambda: None,
            save=lambda: None,
            stop_signalled=lambda: False,
            fence_stop=lambda: None,
            reconcile_unsettled_jobs=lambda: None,
        )

    # Pass 1: pauses at awaiting_route_decision with 1 leaf
    graphs._execute_graph(_make_run(None))
    surface_facts.flush_pending(timeout=2.0)
    facts_paused = surface_facts.iter_standalone_facts(state.root, project="demo")
    assert len(facts_paused) == 1
    first_id = facts_paused[0]["run_id"]
    choose_paused = next(n for n in facts_paused[0]["nodes"] if n["node"] == "root/choose")
    assert choose_paused["status"] == "awaiting_route_decision"

    # Pass 2: resumes in same directory with route_decision committed + 2nd leaf added -> SAME graph_run_id (1 fact, NOT 2!)
    receipt["route_decisions"] = [{"instance": "root/choose", "selected": "root/branch"}]
    receipt["leaves"].append({"instance": "root/branch", "status": "succeeded", "run_id": "run2"})
    graphs._execute_graph(_make_run({"ok": True}))
    surface_facts.flush_pending(timeout=2.0)
    facts_resumed = surface_facts.iter_standalone_facts(state.root, project="demo")
    assert len(facts_resumed) == 1
    assert facts_resumed[0]["run_id"] == first_id
    nodes_resumed = {n["node"]: n for n in facts_resumed[0]["nodes"]}
    assert nodes_resumed["root/analyze"]["role"] == "inspector"
    assert nodes_resumed["root/choose"]["status"] == "succeeded"

    # P2-2: _emit_surface_observations MUST NOT call _agent_receipts.scoped_evidence under lock (reuses staged_evidence)
    monkeypatch.setattr(
        _agent_receipts, "scoped_evidence",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("scoped_evidence must not be recomputed")),
    )
    ctx: Any = SimpleNamespace(state=state)
    fake_run = {"project": "demo", "run_id": "r1", "round": 1, "workflow": {"id": "wf", "version": "1.0.0"}, "manifest_digest": "a" * 64}
    fake_items = [
        ({"path": _WRITER, "role": "implementer"}, tmp_path, _routing.LeafTask(b"task", None),
         {"digest": "b" * 64, "request": {"prompt_sha256": "c" * 64, "prompt_bytes": 4}}, "att1", [], [], None),
    ]
    _dispatch._emit_surface_observations(ctx, fake_run, {"instances": []}, fake_items, {"att1": ()})
    surface_facts.flush_pending(timeout=2.0)


def test_r3_p1_cli_shutdown_drains_graph_facts_and_foreign_lesson_uri_rejected(base, tmp_path):
    """R3 P1: Short-lived CLI workflow run drains queued graph facts before exit; foreign memory:// URI project rejected on write and read."""
    import subprocess
    import sys

    from fixtures.review_support import make_packet_source

    from ergora.review import packets

    # 1. Foreign project in memory:// URI rejected on both write and read for project 'demo'
    state, _, folder = base
    pdig = surface_facts.project_digest("demo")
    dig = "6" * 64
    assert surface_facts.write_attempt_fact(
        state.root, project="demo", run_id="rf1", attempt_id="af1",
        payload={
            "origin": "autopilot", "node": _WRITER, "round": 1,
            "knowledge": {
                "delivered_lessons": [{
                    "kind": "lesson", "id": "case-f", "revision": 1,
                    "sha256": dig, "uri": "memory://foreign/case-f/1", "bytes": 277,
                }],
            },
        },
    ) is False
    adir = state.root / "observations" / "surfaces" / pdig / "rf1"
    adir.mkdir(parents=True, exist_ok=True)
    (adir / "af1.json").write_text(json.dumps({
        "schema_version": 1, "origin": "autopilot", "project_digest": pdig,
        "run_id": "rf1", "attempt_id": "af1",
        "knowledge": {
            "delivered_lessons": [{
                "kind": "lesson", "id": "case-f", "revision": 1,
                "sha256": dig, "uri": "memory://foreign/case-f/1", "bytes": 277,
            }],
        },
    }), encoding="utf-8")
    assert surface_facts.read_attempt_fact(state.root, project="demo", run_id="rf1", attempt_id="af1") is None

    # 2. Short-lived subprocess `python -m ergora workflow plumbing run` persists its graph fact cleanly before exit
    repo, _, options = make_packet_source(tmp_path)
    packet_dir = tmp_path / "packet-cli"
    packet_receipt = packets.prepare(repo, destination=packet_dir, **options)
    projects.create(state, "demo", repo)
    tool_wf = {
        "schema_version": 1, "id": "cli-drain-wf", "version": "1.0.0", "description": "CLI drain graph check",
        "resources": [], "permissions": {"read": ["workspace", "definitions"], "write": [], "shell": False, "network": []},
        "limits": wf.LIMITS, "inputs": ["request"], "outputs": {"hotspots": {"node": "scan", "output": "result"}},
        "nodes": [{"id": "scan", "operation": "tool", "capability": "review.hotspots", "depends_on": [], "inputs": {"request": {"input": "request"}}}],
    }
    workflows.import_bundle(state, wf.write_bundle(folder / "cli-drain-wf", tool_wf))
    manifest_dir = tmp_path / "manifest-cli"
    grant = {"schema_version": 1, "permissions": tool_wf["permissions"], "limits": wf.LIMITS}
    manifest = workflows.prepare_manifest(state.root, "cli-drain-wf", "1.0.0", grant, manifest_dir)
    inputs_file = tmp_path / "inputs.json"
    inputs_file.write_text(json.dumps({
        "request": {"directory": str(packet_dir), "packet_sha256": packet_receipt["packet_sha256"]},
    }), encoding="utf-8")
    out_dir = tmp_path / "cli-graph-out"
    env = {**os.environ, "PYTHONPATH": str(os.path.abspath("src"))}
    proc = subprocess.run(
        [
            sys.executable, "-m", "ergora", "--home", str(state.root),
            "workflow", "plumbing", "run", "demo", str(manifest_dir),
            "--manifest-digest", manifest["digest"],
            "--inputs", str(inputs_file),
            "--directory", str(out_dir),
            "--max-prompt-bytes", "32768",
            "--timeout", "30",
            "--allow-tool", "review.hotspots",
        ],
        capture_output=True, text=True, check=False, env=env,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    facts = surface_facts.iter_standalone_facts(state.root, project="demo", workflow="cli-drain-wf")
    assert len(facts) == 1
    assert facts[0]["status"] == "succeeded"


def _golden_render_fixtures():
    """Build deterministic multi-leaf compositions covering all 4 render paths and resource shapes."""
    def _ref(kind: str, ident: str) -> dict:
        return {"kind": kind, "id": ident, "version": "1.0.0", "digest": "a" * 64}

    def _agent(path: str, resources: list[dict]) -> dict:
        prompt = "\n\n".join(skill_material.render_resource(item) for item in resources)
        return {
            "path": path,
            "kind": "agent",
            "ref": _ref("agent", path.split("/")[-1]),
            "role": "reviewer",
            "resources": resources,
            "prompt": prompt,
            "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
            "material_bytes": len(prompt.encode("utf-8")),
        }

    def _comp(instances: list[dict]) -> dict:
        return {
            "root": _ref("workflow", "golden-wf"),
            "grant": {
                "schema_version": 1,
                "permissions": {"read": ["workspace", "definitions"], "write": [], "shell": False, "network": []},
                "limits": {"depth": 4, "instances": 16, "material_bytes": 262144},
            },
            "preview_sha256": "b" * 64,
            "instances": [{"path": "root", "kind": "workflow", "ref": _ref("workflow", "golden-wf")}, *instances],
        }

    wf_ref, agent_a_ref, agent_b_ref = _ref("workflow", "golden-wf"), _ref("agent", "leaf-a"), _ref("agent", "leaf-b")
    r_root_instr = {
        "kind": "instructions",
        "ids": ["root-guide", "root-guide-extra"],
        "content_digest": "1" * 64,
        "text": "Follow global protocol.\r\n中文说明 🚀",
        "sources": [
            {"instance": "root", "definition": wf_ref, "resource_id": "root-guide", "path": "a.md", "uri": "definitions/workflow/golden-wf/1.0.0/a.md"},
            {"instance": "root", "definition": wf_ref, "resource_id": "root-guide", "path": "a2.md", "uri": "definitions/workflow/golden-wf/1.0.0/a2.md"},
            {"instance": "root", "definition": wf_ref, "resource_id": "root-guide-extra", "path": "b.md", "uri": "definitions/workflow/golden-wf/1.0.0/b.md"},
        ],
    }
    r_mixed_skill = {
        "kind": "skill",
        "ids": ["shared-skill", "leaf-skill-alias"],
        "content_digest": "2" * 64,
        "skill": {"name": "perf-audit", "files": ["SKILL.md", "checklist.md"]},
        "text": "# Title\n## Step 1\n  ### Nested\nNot a heading\n优化建议 ✅",
        "sources": [
            {"instance": "root", "definition": wf_ref, "resource_id": "shared-skill", "path": "skills/perf", "uri": "definitions/shared-skills/perf-audit/" + "2" * 64},
            {"instance": "root/leaf-a", "definition": agent_a_ref, "resource_id": "leaf-skill-alias", "path": "leaf-skills/perf", "uri": "definitions/shared-skills/perf-audit/" + "2" * 64},
        ],
    }
    r_indexed_skill = {
        "kind": "skill",
        "indexed_skill": True,
        "ids": ["idx-skill"],
        "content_digest": "3" * 64,
        "skill": {"name": "idx-skill"},
        "text": skill_material.catalog_line("idx-skill", "3" * 64, "Indexed skill summary"),
        "sources": [
            {"instance": "root/leaf-a", "definition": agent_a_ref, "resource_id": "idx-skill", "path": "leaf-skills/idx-skill", "uri": skill_material.uri("idx-skill", "3" * 64)},
        ],
    }
    r_mixed_indexed_skill = {
        "kind": "skill",
        "indexed_skill": True,
        "ids": ["root-idx", "leaf-idx"],
        "content_digest": "4" * 64,
        "skill": {"name": "mixed-idx"},
        "text": skill_material.catalog_line("mixed-idx", "4" * 64, "Mixed indexed skill"),
        "sources": [
            {"instance": "root", "definition": wf_ref, "resource_id": "root-idx", "path": "skills/mixed-idx", "uri": skill_material.uri("mixed-idx", "4" * 64)},
            {"instance": "root/leaf-a", "definition": agent_a_ref, "resource_id": "leaf-idx", "path": "leaf-skills/mixed-idx", "uri": skill_material.uri("mixed-idx", "4" * 64)},
        ],
    }
    r_local_inline_skill = {
        "kind": "skill",
        "ids": ["local-inline"],
        "content_digest": "5" * 64,
        "skill": {"name": "local-inline"},
        "text": "# Local\nDo leaf-a work.",
        "sources": [
            {"instance": "root/leaf-a", "definition": agent_a_ref, "resource_id": "local-inline", "path": "leaf-skills/local-inline", "uri": skill_material.uri("local-inline", "5" * 64)},
        ],
    }
    r_agent_instr = {
        "kind": "instructions",
        "ids": ["agent-instr"],
        "content_digest": "6" * 64,
        "text": "Agent A specific instructions.",
        "sources": [
            {"instance": "root/leaf-a", "definition": agent_a_ref, "resource_id": "agent-instr", "path": "instructions.md", "uri": "definitions/agent/leaf-a/1.0.0/instructions.md"},
        ],
    }
    r_context = {
        "kind": "context",
        "ids": ["ctx-1"],
        "content_digest": "7" * 64,
        "text": "Root context snippet.",
        "sources": [
            {"instance": "root", "definition": wf_ref, "resource_id": "ctx-1", "path": "ctx.md", "uri": "definitions/workflow/golden-wf/1.0.0/ctx.md"},
        ],
    }
    r_ref = {
        "kind": "reference",
        "ids": ["ref-1"],
        "content_digest": "8" * 64,
        "text": "Local reference doc.",
        "sources": [
            {"instance": "root/leaf-a", "definition": agent_a_ref, "resource_id": "ref-1", "path": "ref.md", "uri": "definitions/agent/leaf-a/1.0.0/ref.md"},
        ],
    }
    r_agent_b_instr = {
        "kind": "instructions",
        "ids": ["agent-b-instr"],
        "content_digest": "9" * 64,
        "text": "Agent B completely different local instructions.",
        "sources": [
            {"instance": "root/leaf-b", "definition": agent_b_ref, "resource_id": "agent-b-instr", "path": "instructions.md", "uri": "definitions/agent/leaf-b/1.0.0/instructions.md"},
        ],
    }

    rich = _comp([
        _agent("root/leaf-a", [
            r_root_instr, r_mixed_skill, r_indexed_skill, r_mixed_indexed_skill,
            r_local_inline_skill, r_agent_instr, r_context, r_ref,
        ]),
        _agent("root/leaf-b", [
            r_root_instr,
            {**r_mixed_skill, "ids": ["shared-skill"], "sources": [r_mixed_skill["sources"][0]]},
            {**r_mixed_indexed_skill, "ids": ["root-idx"], "sources": [r_mixed_indexed_skill["sources"][0]]},
            r_context,
            r_agent_b_instr,
        ]),
    ])
    empty_single = _comp([_agent("root/solo", [])])
    root_only = _comp([_agent("root/solo", [r_root_instr, r_context])])
    local_only = _comp([_agent("root/solo", [r_agent_instr, r_local_inline_skill])])
    return rich, empty_single, root_only, local_only


def test_prompt_render_four_paths_golden_parity_and_boundary_invariants(monkeypatch):
    """Batch B7: Byte-exact golden parity across all 4 render paths, telemetry rows, sibling LCP, errors, and fast path."""
    rich, empty_single, root_only, local_only = _golden_render_fixtures()

    # UTF-8 BOM + CJK + emoji + CRLF + embedded non-leading U+FEFF in tail
    shared_str = "\ufeffProject: demo\r\n\r\nObjective:\r\n优化推理吞吐 🚀\r\n\r\n"
    tail_str = "\ufeffTarget Leaf: root/leaf-a\r\nEvidence:\r\n结果对比 ✅\r\n"
    full_task = (shared_str + tail_str).encode("utf-8")
    shared_bytes = len(shared_str.encode("utf-8"))
    exact_spans = (
        ("shared_task", len("\ufeffProject: demo\r\n\r\n".encode())),
        ("shared_task", len("Objective:\r\n优化推理吞吐 🚀\r\n\r\n".encode())),
        ("framing", 0),
        ("evidence", len(tail_str.encode("utf-8"))),
    )
    split_spans = (
        ("shared_task", shared_bytes - 10),
        ("context", 25),
        ("evidence", len(full_task) - (shared_bytes + 15)),
    )
    partial_spans = (("shared_task", shared_bytes - 6),)

    # Golden hashes & lengths captured directly from unmodified baseline b5cc18cb
    golden_cases = [
        # (case_id, comp, instance, kwargs, spans, spilled, expected_path, expected_len, expected_sha, expected_unattr)
        ("rich_ordinary", rich, "root/leaf-a", {"shared_task_bytes": None, "compact_sources": False, "input_origin": "operator-supplied"},
         exact_spans, 0, "ordinary", 3644, "9667a9ea44932ba0377a01a83dba0ee8bae612d20306333e3ea2a2d2acc6f081", 0),
        ("rich_ordinary_compact_ignored", rich, "root/leaf-a", {"shared_task_bytes": None, "compact_sources": True, "input_origin": "operator-supplied"},
         exact_spans, 0, "ordinary", 3644, "9667a9ea44932ba0377a01a83dba0ee8bae612d20306333e3ea2a2d2acc6f081", 0),
        ("rich_shared_prefix", rich, "root/leaf-a", {"shared_task_bytes": shared_bytes, "compact_sources": False, "input_origin": "operator-supplied"},
         exact_spans, 128, "shared_prefix", 4050, "f8a6dded71750b08c06a0e326c340d554904f8ea79f546a055dd3bb044e3968b", 0),
        ("rich_shared_prefix_compact", rich, "root/leaf-a", {"shared_task_bytes": shared_bytes, "compact_sources": True, "input_origin": "operator-supplied"},
         exact_spans, 256, "shared_prefix_compact", 1638, "c5ddab6de9a9e50d6a55a272436556beef59ab042e61671647665bf1126581d5", 0),
        ("rich_workflow_port", rich, "root/leaf-a", {"shared_task_bytes": None, "compact_sources": False, "input_origin": "workflow-port"},
         exact_spans, 0, "workflow_port", 4237, "42f3830f2e5943a1b43b72f114560ef22a2a10b03cd4bca0b12ce13629ac4c5f", 0),
        ("rich_workflow_port_explicit_len", rich, "root/leaf-a", {"shared_task_bytes": len(full_task), "compact_sources": False, "input_origin": "workflow-port"},
         exact_spans, 0, "workflow_port", 4237, "42f3830f2e5943a1b43b72f114560ef22a2a10b03cd4bca0b12ce13629ac4c5f", 0),
        ("rich_workflow_port_compact", rich, "root/leaf-a", {"shared_task_bytes": None, "compact_sources": True, "input_origin": "workflow-port"},
         exact_spans, 0, "workflow_port", 1825, "ba7245569965b6f6753a64e1f75b62808c55acff6a4d5c3ae08e8e27464a3f69", 0),
        ("rich_split_spans", rich, "root/leaf-a", {"shared_task_bytes": shared_bytes, "compact_sources": True, "input_origin": "operator-supplied"},
         split_spans, 0, "shared_prefix_compact", 1638, "c5ddab6de9a9e50d6a55a272436556beef59ab042e61671647665bf1126581d5", 0),
        ("rich_partial_spans", rich, "root/leaf-a", {"shared_task_bytes": shared_bytes, "compact_sources": False, "input_origin": "operator-supplied"},
         partial_spans, 0, "shared_prefix", 4050, "f8a6dded71750b08c06a0e326c340d554904f8ea79f546a055dd3bb044e3968b", 64),
        ("rich_empty_spans", rich, "root/leaf-a", {"shared_task_bytes": shared_bytes, "compact_sources": False, "input_origin": "operator-supplied"},
         (), 0, "shared_prefix", 4050, "f8a6dded71750b08c06a0e326c340d554904f8ea79f546a055dd3bb044e3968b", 0),
        ("rich_bom_exact_cut", rich, "root/leaf-a", {"shared_task_bytes": 3, "compact_sources": False, "input_origin": "operator-supplied"},
         exact_spans, 0, "shared_prefix", 4050, "dd438b5e31765fd087f66257443c3bdff918612cc403d9426fcf1a8c4518c894", 0),
        ("empty_res_ordinary", empty_single, "root/solo", {"shared_task_bytes": None, "compact_sources": False, "input_origin": "operator-supplied"},
         exact_spans, 0, "ordinary", 140, "149156520e3865d5269501c1d077e84bbe74ba1200833fc30fae24ff04b2e336", 0),
        ("empty_res_shared_prefix", empty_single, "root/solo", {"shared_task_bytes": shared_bytes, "compact_sources": False, "input_origin": "operator-supplied"},
         exact_spans, 0, "shared_prefix", 140, "83cf60d5d3cfa9711efdf4446985a91a66178bbc478c1b32cab6cb163c02581c", 0),
        ("empty_res_workflow_port_single", empty_single, "root/solo", {"shared_task_bytes": None, "compact_sources": False, "input_origin": "workflow-port"},
         exact_spans, 0, "workflow_port", 149, "45e6516d4d01f2f9361d9c2185b1cd7ed56af592d8ee553bed7788f92e49150f", 0),
        ("root_only_shared_prefix", root_only, "root/solo", {"shared_task_bytes": shared_bytes, "compact_sources": False, "input_origin": "operator-supplied"},
         exact_spans, 0, "shared_prefix", 1401, "22fe04d589b423073bcba52d95dfd271a25421b0099b7ca8111135eedd547d1c", 0),
        ("root_only_compact", root_only, "root/solo", {"shared_task_bytes": shared_bytes, "compact_sources": True, "input_origin": "operator-supplied"},
         exact_spans, 0, "shared_prefix_compact", 469, "2cefbb934f0931b9be32d38ff7c952c310c4b03e6139d0af89b7669cf3c5a2d5", 0),
        ("local_only_shared_prefix", local_only, "root/solo", {"shared_task_bytes": shared_bytes, "compact_sources": False, "input_origin": "operator-supplied"},
         exact_spans, 0, "shared_prefix", 932, "1ad0394354d17b9e8d9041d122ac79405dba89d48caa350126ad06cd4d278710", 0),
        ("local_only_compact", local_only, "root/solo", {"shared_task_bytes": shared_bytes, "compact_sources": True, "input_origin": "operator-supplied"},
         exact_spans, 0, "shared_prefix_compact", 422, "2e708c633748d0004cfb20398faf990796d2d1955d245786e245754b6d93d41c", 0),
    ]

    # Exact baseline section rows (order, repeats, utf8_bytes, source_bytes, share) and skill rows from b5cc18cb
    expected_sections: dict[str, list[dict]] = {
        "rich_ordinary": [
            {"section": "workflow_instructions", "order": 0, "utf8_bytes": 929, "repeats": 1, "source_bytes": 42, "share": 0.25494},
            {"section": "framing", "order": 1, "utf8_bytes": 40, "repeats": 8, "source_bytes": None, "share": 0.010977},
            {"section": "inline_skills", "order": 2, "utf8_bytes": 1232, "repeats": 2, "source_bytes": 84, "share": 0.33809},
            {"section": "indexed_skills", "order": 3, "utf8_bytes": 310, "repeats": 2, "source_bytes": None, "share": 0.085071},
            {"section": "agent_instructions", "order": 4, "utf8_bytes": 367, "repeats": 1, "source_bytes": 30, "share": 0.100714},
            {"section": "context", "order": 5, "utf8_bytes": 328, "repeats": 1, "source_bytes": 21, "share": 0.090011},
            {"section": "evidence", "order": 6, "utf8_bytes": 382, "repeats": 2, "source_bytes": 20, "share": 0.10483},
            {"section": "shared_task", "order": 7, "utf8_bytes": 56, "repeats": 2, "source_bytes": None, "share": 0.015368},
        ],
        "rich_shared_prefix": [
            {"section": "workflow_instructions", "order": 0, "utf8_bytes": 929, "repeats": 1, "source_bytes": 42, "share": 0.229383},
            {"section": "framing", "order": 1, "utf8_bytes": 814, "repeats": 14, "source_bytes": None, "share": 0.200988},
            {"section": "inline_skills", "order": 2, "utf8_bytes": 864, "repeats": 2, "source_bytes": 84, "share": 0.213333},
            {"section": "indexed_skills", "order": 3, "utf8_bytes": 310, "repeats": 2, "source_bytes": None, "share": 0.076543},
            {"section": "context", "order": 4, "utf8_bytes": 328, "repeats": 1, "source_bytes": 21, "share": 0.080988},
            {"section": "shared_task", "order": 5, "utf8_bytes": 56, "repeats": 2, "source_bytes": None, "share": 0.013827},
            {"section": "agent_instructions", "order": 6, "utf8_bytes": 367, "repeats": 1, "source_bytes": 30, "share": 0.090617},
            {"section": "evidence", "order": 7, "utf8_bytes": 382, "repeats": 2, "source_bytes": 20, "share": 0.094321},
        ],
        "rich_split_spans": [
            {"section": "workflow_instructions", "order": 0, "utf8_bytes": 231, "repeats": 1, "source_bytes": 42, "share": 0.141026},
            {"section": "framing", "order": 1, "utf8_bytes": 325, "repeats": 14, "source_bytes": None, "share": 0.198413},
            {"section": "inline_skills", "order": 2, "utf8_bytes": 358, "repeats": 2, "source_bytes": 84, "share": 0.218559},
            {"section": "indexed_skills", "order": 3, "utf8_bytes": 310, "repeats": 2, "source_bytes": None, "share": 0.189255},
            {"section": "context", "order": 4, "utf8_bytes": 119, "repeats": 3, "source_bytes": 21, "share": 0.07265},
            {"section": "shared_task", "order": 5, "utf8_bytes": 46, "repeats": 1, "source_bytes": None, "share": 0.028083},
            {"section": "agent_instructions", "order": 6, "utf8_bytes": 117, "repeats": 1, "source_bytes": 30, "share": 0.071429},
            {"section": "evidence", "order": 7, "utf8_bytes": 132, "repeats": 2, "source_bytes": 20, "share": 0.080586},
        ],
        "rich_workflow_port": [
            {"section": "workflow_instructions", "order": 0, "utf8_bytes": 929, "repeats": 1, "source_bytes": 42, "share": 0.219259},
            {"section": "framing", "order": 1, "utf8_bytes": 1001, "repeats": 14, "source_bytes": None, "share": 0.236252},
            {"section": "inline_skills", "order": 2, "utf8_bytes": 864, "repeats": 2, "source_bytes": 84, "share": 0.203918},
            {"section": "indexed_skills", "order": 3, "utf8_bytes": 310, "repeats": 2, "source_bytes": None, "share": 0.073165},
            {"section": "context", "order": 4, "utf8_bytes": 328, "repeats": 1, "source_bytes": 21, "share": 0.077413},
            {"section": "shared_task", "order": 5, "utf8_bytes": 56, "repeats": 2, "source_bytes": None, "share": 0.013217},
            {"section": "evidence", "order": 6, "utf8_bytes": 382, "repeats": 2, "source_bytes": 20, "share": 0.090158},
            {"section": "agent_instructions", "order": 7, "utf8_bytes": 367, "repeats": 1, "source_bytes": 30, "share": 0.086618},
        ],
        "rich_workflow_port_compact": [
            {"section": "workflow_instructions", "order": 0, "utf8_bytes": 231, "repeats": 1, "source_bytes": 42, "share": 0.126575},
            {"section": "framing", "order": 1, "utf8_bytes": 512, "repeats": 14, "source_bytes": None, "share": 0.280548},
            {"section": "inline_skills", "order": 2, "utf8_bytes": 358, "repeats": 2, "source_bytes": 84, "share": 0.196164},
            {"section": "indexed_skills", "order": 3, "utf8_bytes": 310, "repeats": 2, "source_bytes": None, "share": 0.169863},
            {"section": "context", "order": 4, "utf8_bytes": 94, "repeats": 1, "source_bytes": 21, "share": 0.051507},
            {"section": "shared_task", "order": 5, "utf8_bytes": 56, "repeats": 2, "source_bytes": None, "share": 0.030685},
            {"section": "evidence", "order": 6, "utf8_bytes": 147, "repeats": 2, "source_bytes": 20, "share": 0.080548},
            {"section": "agent_instructions", "order": 7, "utf8_bytes": 117, "repeats": 1, "source_bytes": 30, "share": 0.06411},
        ],
    }
    expected_skills: dict[str, list[dict]] = {
        "rich_ordinary": [
            {"name": "perf-audit", "digest": "2" * 64, "delivery": "inline", "files": 2, "headings": 3, "source_bytes": 61, "rendered_bytes": 811, "duplicated_bytes": 0},
            {"name": "idx-skill", "digest": "3" * 64, "delivery": "indexed", "files": None, "headings": None, "source_bytes": None, "rendered_bytes": 156, "duplicated_bytes": 0},
            {"name": "mixed-idx", "digest": "4" * 64, "delivery": "indexed", "files": None, "headings": None, "source_bytes": None, "rendered_bytes": 154, "duplicated_bytes": 0},
            {"name": "local-inline", "digest": "5" * 64, "delivery": "inline", "files": 1, "headings": 1, "source_bytes": 23, "rendered_bytes": 421, "duplicated_bytes": 0},
        ],
        "rich_shared_prefix": [
            {"name": "perf-audit", "digest": "2" * 64, "delivery": "inline", "files": 2, "headings": 3, "source_bytes": 61, "rendered_bytes": 443, "duplicated_bytes": 388},
            {"name": "idx-skill", "digest": "3" * 64, "delivery": "indexed", "files": None, "headings": None, "source_bytes": None, "rendered_bytes": 156, "duplicated_bytes": 0},
            {"name": "mixed-idx", "digest": "4" * 64, "delivery": "indexed", "files": None, "headings": None, "source_bytes": None, "rendered_bytes": 154, "duplicated_bytes": 380},
            {"name": "local-inline", "digest": "5" * 64, "delivery": "inline", "files": 1, "headings": 1, "source_bytes": 23, "rendered_bytes": 421, "duplicated_bytes": 0},
        ],
        "rich_shared_prefix_compact": [
            {"name": "perf-audit", "digest": "2" * 64, "delivery": "inline", "files": 2, "headings": 3, "source_bytes": 61, "rendered_bytes": 197, "duplicated_bytes": 142},
            {"name": "idx-skill", "digest": "3" * 64, "delivery": "indexed", "files": None, "headings": None, "source_bytes": None, "rendered_bytes": 156, "duplicated_bytes": 0},
            {"name": "mixed-idx", "digest": "4" * 64, "delivery": "indexed", "files": None, "headings": None, "source_bytes": None, "rendered_bytes": 154, "duplicated_bytes": 137},
            {"name": "local-inline", "digest": "5" * 64, "delivery": "inline", "files": 1, "headings": 1, "source_bytes": 23, "rendered_bytes": 161, "duplicated_bytes": 0},
        ],
        "rich_workflow_port": [
            {"name": "perf-audit", "digest": "2" * 64, "delivery": "inline", "files": 2, "headings": 3, "source_bytes": 61, "rendered_bytes": 443, "duplicated_bytes": 388},
            {"name": "idx-skill", "digest": "3" * 64, "delivery": "indexed", "files": None, "headings": None, "source_bytes": None, "rendered_bytes": 156, "duplicated_bytes": 0},
            {"name": "mixed-idx", "digest": "4" * 64, "delivery": "indexed", "files": None, "headings": None, "source_bytes": None, "rendered_bytes": 154, "duplicated_bytes": 380},
            {"name": "local-inline", "digest": "5" * 64, "delivery": "inline", "files": 1, "headings": 1, "source_bytes": 23, "rendered_bytes": 421, "duplicated_bytes": 0},
        ],
        "rich_workflow_port_compact": [
            {"name": "perf-audit", "digest": "2" * 64, "delivery": "inline", "files": 2, "headings": 3, "source_bytes": 61, "rendered_bytes": 197, "duplicated_bytes": 142},
            {"name": "idx-skill", "digest": "3" * 64, "delivery": "indexed", "files": None, "headings": None, "source_bytes": None, "rendered_bytes": 156, "duplicated_bytes": 0},
            {"name": "mixed-idx", "digest": "4" * 64, "delivery": "indexed", "files": None, "headings": None, "source_bytes": None, "rendered_bytes": 154, "duplicated_bytes": 137},
            {"name": "local-inline", "digest": "5" * 64, "delivery": "inline", "files": 1, "headings": 1, "source_bytes": 23, "rendered_bytes": 161, "duplicated_bytes": 0},
        ],
    }

    for case_id, comp, instance, kwargs, spans, spilled, exp_path, exp_len, exp_sha, exp_unattr in golden_cases:
        doc, prompt = workflows.compile_input(comp, instance, full_task, 262_144, **kwargs)
        accounting, skills = workflows.measure_prompt_sections(
            comp, instance, full_task, **kwargs, task_spans=spans, spilled_bytes=spilled,
        )
        assert len(prompt) == doc["prompt_bytes"] == accounting["total_utf8_bytes"] == exp_len
        assert hashlib.sha256(prompt).hexdigest() == doc["prompt_sha256"] == exp_sha
        assert accounting["render_path"] == exp_path
        assert accounting["unattributed_bytes"] == exp_unattr
        assert accounting["spilled_bytes"] == spilled
        assert sum(row["utf8_bytes"] for row in accounting["sections"]) + accounting["unattributed_bytes"] == exp_len
        # Leading BOM stripped while embedded U+FEFF in tail preserved verbatim
        assert not prompt.startswith(b"\xef\xbb\xbf")
        assert "\ufeffTarget Leaf:".encode() in prompt
        if case_id in expected_sections:
            assert accounting["sections"] == expected_sections[case_id]
        if case_id in expected_skills:
            assert skills == expected_skills[case_id]

    # Explicit byte-framing boundaries:
    # 1) Empty resources ordinary has leading b"\n\n"; prefix mode does not
    _, p_ord_empty = workflows.compile_input(empty_single, "root/solo", full_task, 262_144)
    _, p_pre_empty = workflows.compile_input(empty_single, "root/solo", full_task, 262_144, shared_task_bytes=shared_bytes)
    assert p_ord_empty.startswith(b"\n\nOperator supplied task:\nProject: demo\r\n")
    assert p_pre_empty.startswith(b"Operator supplied task:\nProject: demo\r\n")
    # 2) workflow_port preserves trailing b"\n\n" for both single-agent and multi-agent (with LEAF_SCOPE_NOTE)
    doc_port_single, p_port_single = workflows.compile_input(empty_single, "root/solo", full_task, 262_144, input_origin="workflow-port")
    doc_port_multi, p_port_multi = workflows.compile_input(rich, "root/leaf-a", full_task, 262_144, input_origin="workflow-port", compact_sources=True)
    assert p_port_single.endswith(b"\r\n\n\n") and "leaf_scope_note" not in doc_port_single
    assert p_port_multi.endswith(b"\n\n") and doc_port_multi.get("leaf_scope_note") is True
    assert doc_port_multi.get("compact_sources") is True
    # 3) Root resource deduplicates duplicate root resource_id in first-occurrence order
    assert b"Resource root-guide,root-guide-extra (instructions) [" in p_port_multi
    assert b'Additional sources for shared-skill: ["definitions/shared-skills/perf-audit/' in p_port_multi

    # Same-source sibling leaves: pinned golden longest common byte prefix through shared objective
    tail_b = "Target Leaf: root/leaf-b\r\nDifferent tail\r\n"
    task_b = (shared_str + tail_b).encode("utf-8")
    expected_lcp = {
        False: (1944, "b1311ba9b0e1c19c0691aa9c1ccdf3eecf271aa8bd7183b1158961fd757fe44f"),
        True: (766, "1c02120695f79b0681e0bcf46324ecc9978526b423d23afc28898b00d1e703ad"),
    }
    for compact, (exp_lcp_len, exp_lcp_sha) in expected_lcp.items():
        _, pa = workflows.compile_input(rich, "root/leaf-a", full_task, 262_144, shared_task_bytes=shared_bytes, compact_sources=compact)
        _, pb = workflows.compile_input(rich, "root/leaf-b", task_b, 262_144, shared_task_bytes=shared_bytes, compact_sources=compact)
        lcp_len = 0
        while lcp_len < min(len(pa), len(pb)) and pa[lcp_len] == pb[lcp_len]:
            lcp_len += 1
        assert lcp_len == exp_lcp_len
        assert hashlib.sha256(pa[:lcp_len]).hexdigest() == exp_lcp_sha
        assert "优化推理吞吐 🚀".encode() in pa[:lcp_len]

    # Parity of error rejection across BOTH compile_input and measure_prompt_sections
    cjk_pos = full_task.index("优".encode())
    emoji_pos = full_task.index("🚀".encode())
    for bad_cut in (1, 2, cjk_pos + 1, emoji_pos + 2):
        with pytest.raises(UnicodeDecodeError):
            workflows.compile_input(rich, "root/leaf-a", full_task, 262_144, shared_task_bytes=bad_cut)
        with pytest.raises(UnicodeDecodeError):
            workflows.measure_prompt_sections(rich, "root/leaf-a", full_task, shared_task_bytes=bad_cut)

    for bad_bound in (0, -1, len(full_task), len(full_task) + 1, True):
        with pytest.raises(ValueError, match="Shared task boundary must lie inside the prepared task"):
            workflows.compile_input(rich, "root/leaf-a", full_task, 262_144, shared_task_bytes=bad_bound)
        with pytest.raises(ValueError, match="Shared task boundary must lie inside the prepared task"):
            workflows.measure_prompt_sections(rich, "root/leaf-a", full_task, shared_task_bytes=bad_bound)

    # Conflicting supplied workflow-port cut MUST fail consistently in BOTH compile_input and measure_prompt_sections
    with pytest.raises(ValueError, match="A workflow-port prefix must bind its complete projected value"):
        workflows.compile_input(rich, "root/leaf-a", full_task, 262_144, input_origin="workflow-port", shared_task_bytes=shared_bytes)
    with pytest.raises(ValueError, match="A workflow-port prefix must bind its complete projected value"):
        workflows.measure_prompt_sections(rich, "root/leaf-a", full_task, input_origin="workflow-port", shared_task_bytes=shared_bytes)

    # Zero-byte full workflow-port cut on empty task MUST fail in measurement too (without invoking full admission)
    for port_cut in (None, 0):
        with pytest.raises(ValueError, match="Shared task boundary must lie inside the prepared task"):
            workflows.measure_prompt_sections(empty_single, "root/solo", b"", input_origin="workflow-port", shared_task_bytes=port_cut)

    # Operator evidence rejected on workflow-port in both; unknown input_origin produces identical diagnostic in both
    ev = (workflows.OperatorEvidence("note.txt", b"evidence\r\n"),)
    with pytest.raises(ValueError, match="Operator evidence requires an operator-supplied task"):
        workflows.compile_input(rich, "root/leaf-a", full_task, 262_144, input_origin="workflow-port", operator_evidence=ev)
    with pytest.raises(ValueError, match="Operator evidence requires an operator-supplied task"):
        workflows.measure_prompt_sections(rich, "root/leaf-a", full_task, input_origin="workflow-port", operator_evidence=ev)
    with pytest.raises(ValueError, match="Unsupported input origin: 'bogus'"):
        workflows.compile_input(rich, "root/leaf-a", full_task, 262_144, input_origin="bogus")
    with pytest.raises(ValueError, match="Unsupported input origin: 'bogus'"):
        workflows.measure_prompt_sections(rich, "root/leaf-a", full_task, input_origin="bogus")

    # Exact limit passes; 1 byte under raises PromptCapacityError with exact byte counts
    exact_limit = 1638
    doc_exact, p_exact = workflows.compile_input(
        rich, "root/leaf-a", full_task, exact_limit, shared_task_bytes=shared_bytes, compact_sources=True,
    )
    assert doc_exact["prompt_bytes"] == len(p_exact) == exact_limit
    with pytest.raises(workflows.PromptCapacityError) as exc_info:
        workflows.compile_input(
            rich, "root/leaf-a", full_task, exact_limit - 1, shared_task_bytes=shared_bytes, compact_sources=True,
        )
    assert exc_info.value.measured_bytes == exact_limit
    assert exc_info.value.limit_bytes == exact_limit - 1

    # Hot-path invariant: compile_input NEVER scans Markdown headings or builds skill structures;
    # ordinary mode uses ONLY precompiled selected["prompt"] without partitioning resources
    def _forbid(*_a, **_k):
        raise AssertionError("compile_input must not run telemetry/Markdown helpers on hot path")

    monkeypatch.setattr(workflows, "_count_markdown_headings", _forbid)
    monkeypatch.setattr(workflows, "_skill_structure_entry", _forbid)
    workflows.compile_input(rich, "root/leaf-a", full_task, 262_144, shared_task_bytes=shared_bytes, compact_sources=True)
    monkeypatch.setattr(workflows, "_partition_resource", _forbid)
    workflows.compile_input(rich, "root/leaf-a", full_task, 262_144)


def test_prompt_render_evidence_proofs_and_bundle_recompilation(base, tmp_path):
    """Operator/inlined evidence proofs and prepare_input/inspect_input recompilation match across render paths."""
    state, reviewer, folder = base
    repo = folder / "repo"
    init_git_repo(repo)
    projects.create(state, "demo", repo)
    wf.imported(base, wf.definition("proof-wf", [wf.leaf("audit", reviewer)]), text="Workflow proof instructions.")
    grant = {"schema_version": 1, "permissions": wf.READ, "limits": wf.LIMITS}
    composition = workflows.preview(state.root, "proof-wf", "1.0.0", grant)

    ev = (workflows.OperatorEvidence("metrics.txt", b"latency=1.2ms\r\n"),)
    patch_body = b"diff --git a/x.py b/x.py\n+print('ok')\n"
    patch_sha = hashlib.sha256(patch_body).hexdigest()
    start_m, end_m = workflows.inlined_patch_markers("fix.patch", patch_sha, len(patch_body))
    shared_part = b"Shared objective: verify proof\r\n\r\n"
    tail_part = (start_m + patch_body.decode("utf-8") + end_m + "\n").encode("utf-8")
    task = shared_part + tail_part
    inlined = (workflows.OperatorEvidence("fix.patch", patch_body),)

    manifest_dir = tmp_path / "proof-manifest"
    workflows.prepare_manifest(state.root, "proof-wf", "1.0.0", grant, manifest_dir)

    for idx, kwargs in enumerate((
        {"shared_task_bytes": None, "compact_sources": False, "operator_evidence": ev, "inlined_evidence": inlined},
        {"shared_task_bytes": len(shared_part), "compact_sources": True, "operator_evidence": ev, "inlined_evidence": inlined},
    )):
        dest = tmp_path / f"prepared-{idx}"
        prepared = workflows.prepare_input(
            state.root, "proof-wf", "1.0.0", "root/audit", grant, task, dest, 131_072, **kwargs,
        )
        verified = workflows.inspect_input(dest, material=True)
        assert verified["digest"] == prepared["digest"]
        assert verified["request"]["prompt_sha256"] == prepared["request"]["prompt_sha256"]
        assert verified["request"]["prompt_bytes"] == prepared["request"]["prompt_bytes"]
        assert verified["request"]["inlined_evidence"][0]["sha256"] == patch_sha
        accounting, _ = workflows.measure_prompt_sections(
            composition, "root/audit", task,
            shared_task_bytes=kwargs["shared_task_bytes"],
            compact_sources=kwargs["compact_sources"],
            input_origin="operator-supplied",
            operator_evidence=ev,
        )
        assert accounting["total_utf8_bytes"] == prepared["request"]["prompt_bytes"]

    for compact in (False, True):
        dest = tmp_path / f"prepared-port-{compact}"
        prepared = workflows.prepare_input_from_manifest(
            manifest_dir, "root/audit", task, dest, 131_072,
            input_origin="workflow-port", compact_sources=compact,
        )
        verified = workflows.inspect_input(dest, material=True)
        assert verified["digest"] == prepared["digest"]
        assert verified["request"]["prompt_sha256"] == prepared["request"]["prompt_sha256"]
        accounting, _ = workflows.measure_prompt_sections(
            composition, "root/audit", task,
            input_origin="workflow-port", compact_sources=compact,
        )
        assert accounting["render_path"] == "workflow_port"
        assert accounting["total_utf8_bytes"] == prepared["request"]["prompt_bytes"]
def test_component_role_classification_and_four_quadrant_triage_advisories(tmp_path, monkeypatch):
    import pytest

    state = State(tmp_path / "state")
    fold = surface_telemetry.SurfaceFold()
    leaves = {_WRITER: {"path": _WRITER, "role": "implementer"}}

    # 1. Pure component role classifier (P2-6): real memory categories (failure_signature, workaround, invariant)
    # MUST NOT promote an opaque 64-char SHA-256 hex lesson ID into ondemand_knowledge!
    opaque_hex = "a" * 64
    opaque_guard_hex = "b" * 64
    assert surface_telemetry.classify_component_role("ergora-security-review", kind="skill", inline_runs=1) == "safety_guard"
    assert surface_telemetry.classify_component_role("review-isolation-guard", kind="skill", indexed_runs=5) == "safety_guard"
    assert surface_telemetry.classify_component_role("trial-custody-cleanup", kind="shared_case") == "safety_guard"
    assert surface_telemetry.classify_component_role(opaque_hex, kind="lesson") == "unclassified"
    for generic_cat in ("failure_signature", "workaround", "invariant", "verified_win"):
        assert (
            surface_telemetry.classify_component_role(opaque_hex, kind="lesson", metadata={"category": generic_cat})
            == "unclassified"
        )
    assert (
        surface_telemetry.classify_component_role(opaque_guard_hex, kind="lesson", metadata={"component_role": "safety_guard"})
        == "safety_guard"
    )
    assert surface_telemetry.classify_component_role(opaque_guard_hex, kind="lesson", metadata={"guard": True}) == "safety_guard"
    assert surface_telemetry.classify_component_role("verbose-style-guide", kind="skill", inline_runs=1) == "inline_observed"
    assert surface_telemetry.classify_component_role("verbose-style-guide", kind="skill", inline_runs=2) == "always_on_guidance"
    assert surface_telemetry.classify_component_role("indexed-reference", kind="skill", indexed_runs=3) == "ondemand_knowledge"
    assert surface_telemetry.classify_component_role("perf-tip", kind="lesson") == "ondemand_knowledge"

    # P2-5: Undispatched pending runs declaring a project skill MUST NOT count as offers or zero-citation advisories!
    for pidx in range(1, 4):
        prid = f"pending-run-{pidx}"
        empty_class = surface_telemetry.classify_run_events([], leaves)
        fold.observe_autopilot_run(
            state,
            {"project": "demo", "run_id": prid, "workflow_id": "opt-loop", "status": "pending"},
            {
                "run_id": prid,
                "project": "demo",
                "status": "pending",
                "round": 1,
                "workflow": {"id": "opt-loop", "version": "1.0.0"},
                "admission": {
                    "project_skill_index": {
                        _WRITER: [{"name": "pending-only-skill", "digest": "d" * 64, "uri_prefix": "definitions/shared-skills/pending-only-skill/" + "d" * 64}],
                    },
                },
                "initial_context": {},
                "node_states": {_WRITER: {"status": "pending"}},
            },
            complete=True,
            leaves=leaves,
            classification=empty_class,
            observed_attempts={},
            attempt_tokens={},
            attempt_incomplete={},
            quality_escapes=None,
        )

    # P2-5: 3 dispatched custom-runner runs WITH NO MCP read audit MUST NOT emit a zero-hit advisory for indexed skills!
    for cidx in range(1, 4):
        crid = f"custom-no-mcp-{cidx}"
        caid = f"custom-att-{cidx}"
        cevents = [
            {"event": "leaf_dispatched", "details": {"node": _WRITER, "agent_run_id": caid, "round": 1, "used_custom_runner": True}, "timestamp": _NOW.isoformat()},
            {"event": "leaf_completed", "details": {"node": _WRITER, "agent_run_id": caid, "round": 1, "elapsed_seconds": 1.0}, "timestamp": _NOW.isoformat()},
        ]
        cclass = surface_telemetry.classify_run_events(cevents, leaves)
        fold.observe_autopilot_run(
            state,
            {"project": "demo", "run_id": crid, "workflow_id": "opt-loop", "status": "completed"},
            {
                "run_id": crid,
                "project": "demo",
                "status": "completed",
                "round": 1,
                "workflow": {"id": "opt-loop", "version": "1.0.0"},
                "admission": {
                    "project_skill_index": {
                        _WRITER: [{"name": "unaudited-indexed-skill", "digest": "e" * 64, "uri_prefix": "definitions/shared-skills/unaudited-indexed-skill/" + "e" * 64}],
                    },
                },
                "initial_context": {},
                "node_states": {_WRITER: {"status": "completed", "last_run_id": caid}},
            },
            complete=True,
            leaves=leaves,
            classification=cclass,
            observed_attempts={},
            attempt_tokens={},
            attempt_incomplete={},
            quality_escapes=0,
        )

    # Stub affirmative MCP read audit coverage for the 3 audited task-mcp triage runs below.
    monkeypatch.setattr(fold, "_observe_mcp_coverage_for_attempt", lambda *a, **kw: ({}, False))

    # Seed 3 dispatched task-mcp Autopilot runs with affirmative read coverage, opaque hex IDs, and distinct digests!
    for idx in range(1, 4):
        rid = f"triage-run-{idx}"
        aid = f"triage-att-{idx}"
        events = [
            {"event": "leaf_dispatched", "details": {"node": _WRITER, "agent_run_id": aid, "round": 1, "mode": "task-mcp"}, "timestamp": _NOW.isoformat()},
            {"event": "leaf_completed", "details": {"node": _WRITER, "agent_run_id": aid, "round": 1, "elapsed_seconds": 2.0}, "timestamp": _NOW.isoformat()},
        ]
        if idx in (1, 2):
            events.insert(
                1,
                {"event": "leaf_failed", "details": {"node": _WRITER, "agent_run_id": aid, "round": 1}, "timestamp": _NOW.isoformat()},
            )
            events.insert(
                2,
                {"event": "leaf_dispatched", "details": {"node": _WRITER, "agent_run_id": f"{aid}-r2", "round": 1, "mode": "task-mcp"}, "timestamp": _NOW.isoformat()},
            )
        classification = surface_telemetry.classify_run_events(events, leaves)
        assert surface_facts.write_attempt_fact(
            state.root,
            project="demo",
            run_id=rid,
            attempt_id=aid,
            payload={
                "origin": "autopilot",
                "node": _WRITER,
                "round": 1,
                "prompt_sections": {
                    "render_path": "ordinary",
                    "total_utf8_bytes": 10_000,
                    "unattributed_bytes": 0,
                    "spilled_bytes": 0,
                    "sections": [
                        {"section": "inline_skills", "order": 1, "utf8_bytes": 6000, "share": 0.6, "repeats": 1, "source_bytes": 6000},
                        {"section": "shared_task", "order": 2, "utf8_bytes": 4000, "share": 0.4, "repeats": 1, "source_bytes": 4000},
                    ],
                },
                "skills": [
                    {"name": "ergora-security-review", "digest": "a" * 64, "delivery": "inline", "files": 1, "headings": 2, "source_bytes": 5500, "rendered_bytes": 5500, "duplicated_bytes": 0},
                    {"name": "verbose-style-guide", "digest": "b" * 64, "delivery": "inline", "files": 1, "headings": 3, "source_bytes": 5000, "rendered_bytes": 5000, "duplicated_bytes": 0},
                    {"name": "unused-indexed-skill", "digest": "c" * 64, "delivery": "indexed", "files": 2, "headings": 4, "source_bytes": None, "rendered_bytes": 0, "duplicated_bytes": 0},
                ],
                "knowledge": {
                    "delivered_lessons": [
                        {"kind": "lesson", "id": "ignored-tip", "revision": 1, "sha256": "1" * 64, "uri": "memory://demo/ignored-tip/1", "bytes": 120},
                        # Same id & revision with a DIFFERENT digest (P2-7)!
                        {"kind": "lesson", "id": "ignored-tip", "revision": 1, "sha256": "9" * 64, "uri": "memory://demo/ignored-tip/1", "bytes": 120},
                        {"kind": "lesson", "id": "cited-tip", "revision": 1, "sha256": "2" * 64, "uri": "memory://demo/cited-tip/1", "bytes": 120},
                        # Real opaque SHA-256 hex lesson IDs: one with explicit safety_guard role, one with real generic category="failure_signature"!
                        {"kind": "lesson", "id": opaque_guard_hex, "revision": 1, "sha256": "3" * 64, "uri": f"memory://demo/{opaque_guard_hex}/1", "bytes": 120, "component_role": "safety_guard"},
                        {"kind": "lesson", "id": opaque_hex, "revision": 1, "sha256": "4" * 64, "uri": f"memory://demo/{opaque_hex}/1", "bytes": 120, "category": "failure_signature"},
                    ],
                },
            },
        ) is True
        run = {
            "run_id": rid,
            "project": "demo",
            "status": "completed",
            "round": 1,
            "workflow": {"id": "opt-loop", "version": "1.0.0"},
            "initial_context": {},
            "node_states": {_WRITER: {"status": "completed", "last_run_id": aid}},
        }
        snap = {"project": "demo", "run_id": rid, "workflow_id": "opt-loop", "status": "completed"}
        observed = {
            aid: {
                "input": {"available": True},
                "result": {"document": {"artifacts": {"response": "Applied memory://demo/cited-tip/1"}}},
            },
        }
        fold.observe_autopilot_run(
            state,
            snap,
            run,
            complete=True,
            leaves=leaves,
            classification=classification,
            observed_attempts=observed,
            attempt_tokens={},
            attempt_incomplete={},
            quality_escapes=1 if idx == 3 else None,
        )

    summary = fold.summarize()
    triage = summary["triage_advisories"]
    assert triage["execution_authorized"] is False
    assert triage["advisory_only"] is True
    assert triage["auto_prune_forbidden"] is True
    assert triage["rare_guard_immunity"] is True

    # P2-5: Pending-only skill declared 3x, offered 0x; unaudited custom-runner skill offered 3x with NO MCP audit -> NEITHER flagged!
    skills_by_id = {row["skill_id"]: row for row in summary["skills"]}
    assert skills_by_id["pending-only-skill"]["declared_runs"] == 3
    assert skills_by_id["pending-only-skill"]["offered_runs"] == 0
    assert skills_by_id["unaudited-indexed-skill"]["offered_runs"] == 3
    assert skills_by_id["ergora-security-review"]["component_role"] == "safety_guard"
    assert skills_by_id["verbose-style-guide"]["component_role"] == "always_on_guidance"
    assert skills_by_id["unused-indexed-skill"]["component_role"] == "ondemand_knowledge"

    # Quadrant 1: rare_guard_exempt protects both safety guard skill AND opaque-hex safety lesson via trusted role metadata.
    exempt_ids = {(row["surface"], row["id"], row.get("digest")) for row in triage["rare_guard_exempt"]}
    assert ("skill", "ergora-security-review", None) in exempt_ids
    assert ("knowledge", opaque_guard_hex, "3" * 64) in exempt_ids
    assert all(row["reason"] == "rare_guard_immunity" and row["advisory_only"] is True for row in triage["rare_guard_exempt"])

    # Quadrant 2: high_byte_always_on_candidates flags verbose-style-guide, NEVER ergora-security-review!
    high_byte_ids = [row["id"] for row in triage["high_byte_always_on_candidates"]]
    assert high_byte_ids == ["verbose-style-guide"]
    assert triage["high_byte_always_on_candidates"][0]["recommendation"] == "paired_ab_ablation"
    assert triage["high_byte_always_on_candidates"][0]["auto_prune_forbidden"] is True

    # Quadrant 3 (P2-5, P2-6, P2-7): flags audited unused-indexed-skill and BOTH distinct digests of ignored-tip;
    # NEVER flags unaudited-indexed-skill, pending-only-skill, cited-tip, safety guard, or opaque hex lesson with category="failure_signature"!
    zero_cit_entries = [(row["surface"], row["id"], row.get("digest")) for row in triage["offered_zero_citation_candidates"]]
    assert ("skill", "unused-indexed-skill", None) in zero_cit_entries
    assert ("skill", "unaudited-indexed-skill", None) not in zero_cit_entries
    assert ("skill", "pending-only-skill", None) not in zero_cit_entries
    assert ("knowledge", "ignored-tip", "1" * 64) in zero_cit_entries
    assert ("knowledge", "ignored-tip", "9" * 64) in zero_cit_entries
    assert zero_cit_entries.index(("knowledge", "ignored-tip", "1" * 64)) < zero_cit_entries.index(("knowledge", "ignored-tip", "9" * 64))
    assert ("knowledge", "cited-tip", "2" * 64) not in zero_cit_entries
    assert ("knowledge", opaque_guard_hex, "3" * 64) not in zero_cit_entries
    assert ("knowledge", opaque_hex, "4" * 64) not in zero_cit_entries

    # Quadrant 4 (P2-5, P2-7): preserves unknown_feedback_runs separately from 0 and includes digest on knowledge rows!
    corr = triage["high_failure_or_escape_correlated"]
    assert corr
    assert all(row["label"] == "correlation_only_requires_paired_eval" and row["advisory_only"] is True for row in corr)
    assert not any(row["id"] == "pending-only-skill" for row in corr)
    vsg = next(row for row in corr if row["id"] == "verbose-style-guide")
    assert vsg["failure_retries_total"] == 2
    assert vsg["quality_escapes_total"] == 1
    assert vsg["unknown_feedback_runs"] == 2
    assert any(row["surface"] == "knowledge" and row["id"] == "ignored-tip" and row["digest"] == "1" * 64 for row in corr)

    # P2-8: Reject unsupported budgets (< MIN_BOUNDED_SURFACE_BYTES) explicitly and enforce bound unconditionally!
    for too_small in (128, 256, surface_telemetry.MIN_BOUNDED_SURFACE_BYTES - 1):
        with pytest.raises(ValueError, match="max_bytes"):
            surface_telemetry.bound_surfaces(summary, too_small)
    for limit in (surface_telemetry.MIN_BOUNDED_SURFACE_BYTES, 512, 900):
        tight = surface_telemetry.bound_surfaces(summary, limit)
        assert tight["truncated"] is True
        assert set(surface_telemetry.TRIAGE_QUADRANT_KEYS) <= set(tight["triage_advisories"])
        assert tight["triage_advisories"]["execution_authorized"] is False
        assert tight["triage_advisories"]["auto_prune_forbidden"] is True
        assert tight["triage_advisories"]["rare_guard_immunity"] is True
        assert len(canonical_json_bytes(tight)) <= limit


def test_git_object_store_missing_dir_reports_git_failure_not_version_error(tmp_path):
    """A removed worktree/git_dir must report a Git read failure, never a false Git < 2.43 error."""
    from ergora.agents.repository.git_object_store import _GitObjectStore

    missing_dir = tmp_path / "deleted-worktree"
    store = _GitObjectStore(missing_dir)
    try:
        with pytest.raises(ValueError, match="Git material read failed") as exc:
            store._ensure_git_version()
        assert "Git 2.43" not in str(exc.value)
    finally:
        store.close()


def test_surface_telemetry_mcp_coverage_degrades_when_historical_repo_deleted(tmp_path, monkeypatch):
    """If summarize_read_coverage raises ValueError (e.g. deleted worktree), telemetry marks incomplete instead of crashing."""
    from ergora.agents.attempts import run_delivery
    from ergora.agents.mcp import audit as mcp_audit
    from ergora.evidence import mcp_cleanup
    from ergora.operations import surface_telemetry

    state = State(tmp_path / "state")
    scope_dir = tmp_path / "scope"
    scope_dir.mkdir()
    scope_path = scope_dir / "task-mcp-scope.json"
    tools = list(mcp_cleanup.TOOLS)
    scope = {"schema_version": 1, "tools": tools, "files": {}}
    scope_bytes = canonical_json_bytes(scope)
    scope_sha = hashlib.sha256(scope_bytes).hexdigest()
    scope_path.write_bytes(scope_bytes)
    audit_path = scope_dir / "att-missing-repo.mcp-native.jsonl"
    audit_lines = [
        json.dumps({"method": "tools/list", "tools": tools, "success": True, "scope_sha256": scope_sha}),
        json.dumps({"method": "tools/call", "tool": "read", "success": True, "scope_sha256": scope_sha}),
    ]
    audit_bytes = ("\n".join(audit_lines) + "\n").encode("utf-8")
    audit_path.write_bytes(audit_bytes)
    receipt = mcp_audit.native_receipt(audit_bytes, audit_path, scope_sha, expected_tools=tools)

    monkeypatch.setattr(run_delivery, "verified_input_scope", lambda *_a, **_kw: (scope_path, scope, scope_sha))
    monkeypatch.setattr(
        run_delivery,
        "observed_read_coverage",
        lambda *_a, **_kw: (_ for _ in ()).throw(FileNotFoundError("deleted worktree")),
    )
    monkeypatch.setattr(
        mcp_audit,
        "summarize_read_coverage",
        lambda *_a, **_kw: (_ for _ in ()).throw(ValueError("Git material read failed: missing dir")),
    )
    fold = surface_telemetry.SurfaceFold()
    delivered, incomplete = fold._observe_mcp_coverage_for_attempt(
        state,
        ("demo", "run-1"),
        "demo",
        "run-1",
        {"mode": "task-mcp", "node": "root/review"},
        {
            "input": {"available": True},
            "run": {"id": "att-missing-repo", "task_mcp": {"scope": {"sha256": scope_sha}, "native": receipt}},
        },
    )
    assert delivered == {}
    assert incomplete is True
    assert fold._tool("mcp", "read").calls == 1
    assert fold._tool("mcp", "read").incomplete_attempts == 1
