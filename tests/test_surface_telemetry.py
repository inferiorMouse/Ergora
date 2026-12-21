"""Full-surface passive telemetry, dispatch-cause disambiguation, and L0/L1 shared-case cards."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from datetime import UTC, datetime, timedelta

from fixtures import autopilot_support as support
from fixtures import workflow_support as wf
from fixtures.git_support import init_git_repo

from ergora.agents.backend_adapters.antigravity import AntigravityBackend
from ergora.autopilot.attempts import _routing
from ergora.autopilot.coordination import engine
from ergora.autopilot.inputs import _grants
from ergora.configuration import projects
from ergora.definitions import workflows
from ergora.evidence import surface_facts
from ergora.improvement import shared_cases
from ergora.interfaces import cli
from ergora.operations import surface_telemetry
from ergora.operations.rsi_observability import bucketed_telemetry, trajectory_view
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
            "allow_provider_switch": True, "backend_reason": "Verify compaction observed=0",
        },
    }
    run = engine.start_run(state, raw_config=cfg)
    assert run["status"] == "completed"
    rid = run["run_id"]

    # Confirm sidecar was emitted cleanly with zero raw task text or paths
    surfaces_dir = state.root / "observations" / "surfaces"
    fact_files = list(surfaces_dir.rglob("*.json"))
    assert len(fact_files) >= 1
    raw_sidecar = fact_files[0].read_text(encoding="utf-8")
    assert "Check surface isolation" not in raw_sidecar
    assert str(repo) not in raw_sidecar

    assert cli.main(["--home", str(state.root), "exp", "telemetry", "--window", "50", "--json"]) == 0
    intact = json.loads(capsys.readouterr().out)
    assert intact["execution_authorized"] is False
    assert intact["surfaces"]["prompt_sections_summary"]["observed_attempts"] == 1
    assert intact["surfaces"]["prompt_sections_summary"]["missing_sidecar_attempts"] == 0
    assert intact["surfaces"]["prompt_sections_summary"]["digest_matched_attempts"] == 1
    # Claude Code emitted stdout.txt telemetry with 0 compactions -> observed 0 (NOT unknown!)
    node_row, = intact["surfaces"]["nodes"]
    assert node_row["compaction"] == {
        "status": "observed", "observed_events": 0, "supported_attempts": 1, "unknown_attempts": 0,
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
    mirror = tmp_path / "mirror-home"
    shutil.copytree(state.root, mirror)

    report = bucketed_telemetry(state, extra_homes=(mirror,))
    assert report["execution_authorized"] is False
    assert report["surfaces"]["coverage"]["autopilot_runs"] == 1
    assert report["buckets"][0]["total"] == 1

    # Tools surface: unique_read_bytes == evidence len, repeated_read_bytes == evidence len (not double-counted!)
    mcp_read = next(row for row in report["surfaces"]["tools"] if row["tool_kind"] == "mcp" and row["tool_name"] == "read")
    ev_len = len(evidence.read_bytes())
    assert mcp_read["unique_read_bytes"] == ev_len
    assert mcp_read["repeated_read_bytes"] == ev_len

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
