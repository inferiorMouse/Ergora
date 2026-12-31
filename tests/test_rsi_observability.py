"""Read-only trace windows, native receipts and archived writer context."""

import json
import os
from dataclasses import asdict
from datetime import UTC, datetime, timedelta

import pytest
import yaml
from fixtures import autopilot_support as support
from fixtures import workflow_support as wf
from fixtures.git_support import commit_files, init_git_repo

from ergora.agents.backend_adapters.antigravity import AntigravityBackend
from ergora.agents.backend_adapters.claude import ClaudeCodeBackend
from ergora.autopilot.coordination import engine
from ergora.autopilot.prompts import _task_context
from ergora.autopilot.prompts._patch_history import patch_history_notice
from ergora.autopilot.state import _projections
from ergora.configuration import projects
from ergora.definitions import workflows
from ergora.identity import canonical_json_bytes, sha256_bytes
from ergora.interfaces import cli
from ergora.operations import experience, rsi_observability
from ergora.operations.rsi_observability import (
    bucketed_telemetry,
    passive_affordance_audit,
    run_trajectory,
    trajectory_view,
)
from ergora.storage.assets import digest_tree
from ergora.storage.state import State, now

_WRITER = "root/author"
_REVIEW = "root/audit"


def _files(root):
    return {p.relative_to(root): (p.stat().st_mtime_ns, p.read_bytes()) for p in root.rglob("*") if p.is_file()}


def _seed(state, number, status="completed", *, files=None, seconds=10, project="demo", workflow="test-loop",
          events=(), **fields):
    rid = f"{number:016x}"
    start = datetime(2025, 1, 1, tzinfo=UTC) + timedelta(days=number)
    end = (start + timedelta(seconds=seconds)).isoformat()
    context = {} if files is None else {"review_packet": {"changed_paths": [f"{i}.py" for i in range(files)]}}
    doc = {"project": project, "run_id": rid, "status": status, "workflow": {"id": workflow}, "round": 1,
           "created_at": start.isoformat(), "finished_at": end, "initial_context": context, **fields}
    with state.transaction() as db:
        db.execute("INSERT INTO autopilot_runs(run_id,project,status,document,updated_at) VALUES(?,?,?,?,?)",
                   (rid, project, status, json.dumps(doc), end))
        for seq, (name, details) in enumerate(events, 1):
            item = {"event": name, "details": details, "timestamp": end, "seq": seq, "run_id": rid}
            db.execute("INSERT INTO autopilot_events VALUES(?,?,?,?,?)", (rid, seq, name, end, json.dumps(item)))
    return rid


@pytest.mark.parametrize(("operation", "section", "expected"), [
    ("telemetry", "buckets", {"workflow_id": "test-loop", "scale_bucket": "small", "total": 1, "completed": 1}),
    ("audit", "unobserved_in_window", {"leaf": _WRITER, "grant": "shell", "declared_runs": 1}),
    ("trajectories", "trajectories", {"run_id": "0000000000000002", "status": "completed"}),
])
def test_exp_observation_cli(tmp_path, capsys, operation, section, expected):
    state = State(tmp_path / "state")
    leaves = [{"path": _WRITER, "permissions": {"shell": True}}]
    _seed(state, 1, "failed", files=2, leaves=leaves)
    _seed(state, 2, files=2, leaves=leaves)
    _seed(state, 3, workflow="other")
    _seed(state, 4, project="other")
    before = _files(state.root)
    command = ["--home", str(state.root), "exp", operation, "--project", "demo", "--workflow", "test-loop"]
    assert cli.main([*command, "--window", "1"]) == 0
    human = capsys.readouterr()
    assert not human.err and f"{section}:\n" in human.out
    assert cli.main([*command, "--limit", "1", "--json"]) == 0
    machine = capsys.readouterr()
    assert not machine.err
    result = json.loads(machine.out)
    assert result == yaml.safe_load(human.out)
    assert result["execution_authorized"] is False
    row, = result[section]
    assert expected.items() <= row.items()
    for flag, value in (("--window", "0"), ("--limit", "1001")):
        assert cli.main([*command, flag, value]) == 2
        rejected = capsys.readouterr()
        assert not rejected.out and "1 to 1000" in rejected.err
    assert _files(state.root) == before


@pytest.mark.parametrize("operation", ["telemetry", "audit", "trajectories"])
def test_exp_observation_cli_does_not_initialize_state(tmp_path, capsys, operation):
    home = tmp_path / "absent"
    assert cli.main(["--home", str(home), "exp", operation]) == 2
    assert "No existing Ergora state" in capsys.readouterr().err
    assert not home.exists()


def test_windows_and_bucket_boundaries(tmp_path):
    state = State(tmp_path / "state")
    _seed(state, 1, files=41)
    _seed(state, 2, files=40)
    _seed(state, 3, files=11)
    _seed(state, 4, files=10, seconds=6)
    stopped = _seed(state, 5, "stopped", files=1, seconds=27)
    failed = _seed(state, 6, "failed", files=1, seconds=4)
    success = _seed(state, 7, files=2, seconds=2, round=3)
    _seed(state, 8, workflow="other", leaves=[{"path": _WRITER}])
    _seed(state, 9, project="other", files=2)
    before = _files(state.root)
    rows = bucketed_telemetry(state, project="demo")["buckets"]
    assert [(row["workflow_id"], row["scale_bucket"], row["total"]) for row in rows] == [
        ("other", "unclassified", 1), ("test-loop", "small", 4), ("test-loop", "medium", 2), ("test-loop", "large", 1)]
    small = rows[1]
    assert (small["completed"], small["failed"], small["cancelled"], small["completion_rate"]) == (2, 1, 1, 0.5)
    assert small["wall_s"] == {"samples": 4, "median": 5, "p95": 27}
    assert small["tokens"] == {
        "input_tokens": None,
        "total_input_tokens": None,
        "uncached_input_tokens": None,
        "cached_input_tokens": None,
        "cache_write_tokens": None,
        "output_tokens": None,
        "visible_output_tokens": None,
        "reasoning_tokens": None,
        "total_tokens": None,
        "normalized_total": None,
    }
    assert small["review_blockers"] is None
    options = {"window_runs": 3, "project": "demo", "workflow": "test-loop"}
    traces = trajectory_view(state, **options)["trajectories"]
    assert [row["run_id"] for row in traces] == [success, failed, stopped]
    assert traces[0]["rounds"] == 3 and traces[0]["scale_bucket"] == "small"
    assert trajectory_view(state, include_success=False, **options)["trajectories"] == traces[1:]
    assert bucketed_telemetry(state, **options)["buckets"][0]["total"] == 3
    assert trajectory_view(state, project="absent")["trajectories"] == []
    assert before == _files(state.root)


def test_wall_time_excludes_unfinished_execution_budget(tmp_path):
    state = State(tmp_path / "state")
    _seed(state, 1, seconds=60)
    _seed(state, 2, "running", finished_at=None, execution_elapsed_seconds=0)
    bucket, = bucketed_telemetry(state)["buckets"]
    assert (bucket["total"], bucket["completed"], bucket["completion_rate"]) == (2, 1, 0.5)
    assert bucket["wall_s"] == {"samples": 1, "median": 60, "p95": 60}
    assert trajectory_view(state)["trajectories"][0]["wall_s"] is None


@pytest.mark.parametrize("fields", [
    {"acceptance_report": "invalid"},
    {"node_states": {_WRITER: {"workspace_receipt": "invalid"}}},
    {"node_states": {_WRITER: {"workspace_receipt": {"round_diff_stat": True}}}},
])
def test_invalid_inline_receipt_does_not_credit_writes_or_abort_window(tmp_path, fields):
    state = State(tmp_path / "state")
    leaves = [{"path": _WRITER, "permissions": {"write": ["workspace"]}}]
    peer = _seed(state, 1, leaves=leaves)
    rid = _seed(state, 2, leaves=leaves, **fields)
    rows = trajectory_view(state)["trajectories"]
    assert [(row["run_id"], row["incomplete_attempts"]) for row in rows] == [(rid, 1), (peer, 0)]
    bucket, = bucketed_telemetry(state)["buckets"]
    assert (bucket["total"], bucket["incomplete_attempts"]) == (2, 1)
    audit = passive_affordance_audit(state)
    assert [item["run_id"] for item in audit["incomplete_receipts"]] == [rid]
    grant, = audit["unobserved_in_window"]
    assert (grant["grant"], grant["observed_runs"]) == ("write:workspace", 0)


@pytest.mark.parametrize("view", [trajectory_view, passive_affordance_audit, bucketed_telemetry])
@pytest.mark.parametrize("bad", [0, -1, 1001, True])
def test_window_bound(tmp_path, view, bad):
    state = State(tmp_path / "state")
    with pytest.raises(ValueError, match="1 to 1000"):
        view(state, window_runs=bad)


def test_retries_cumulative_heartbeats_and_privileges_across_runs(tmp_path):
    state = State(tmp_path / "state")
    leaves = [{"path": _WRITER, "permissions": {"shell": True, "write": ["workspace"], "network": ["web_search"]}},
              {"path": "root/check", "capability": "job.local"}]

    def attempt(aid, number=1, path=_WRITER):
        return {"node": path, "agent_run_id": aid, "round": number, "used_custom_runner": True}

    first = attempt("a")
    second = attempt("b")
    third = attempt("c", 2)
    check = attempt("d", path="root/check")
    events = [
        ("leaf_dispatched", first),
        *(("leaf_heartbeat", {**first, "failed_reads": count}) for count in (1, 2, 2)),
        ("leaf_failed", {**first, "error": "Permission denied while opening a path"}),
        ("leaf_dispatched", second), ("leaf_completed", second),
        ("leaf_dispatched", third), ("leaf_heartbeat", {**third, "failed_reads": 1}),
        ("leaf_completed", third), ("leaf_dispatched", check), ("leaf_completed", check),
    ]
    rid = _seed(state, 1, leaves=leaves, round=2, events=events)
    _seed(state, 2, "failed", leaves=leaves, events=[
        ("leaf_dispatched", first), ("leaf_heartbeat", {**first, "failed_reads": 2}),
        ("leaf_failed", {**first, "failure_kind": "isolation_denied"})],
        node_states={_WRITER: {"workspace_receipt": {"round_diff_stat": "x.py | 1 +"}}})
    before = _files(state.root)
    row = trajectory_view(state)["trajectories"][1]
    assert row["retries"] == 1 and row["mcp_errors"] == 3
    bucket, = bucketed_telemetry(state)["buckets"]
    assert bucket["mcp_errors"] == 5 and bucket["retries"] == 1
    report = passive_affordance_audit(state)
    assert not report["execution_authorized"]
    assert [(s["status"], s["errors"]) for s in report["tool_error_bursts"]] == [("failed", 2), ("completed", 3)]
    failed, denial = report["permission_denials"]
    assert (failed["status"], failed["leaf"], failed["count"]) == ("failed", _WRITER, 1)
    assert (denial["run_id"], denial["leaf"], denial["count"]) == (rid, _WRITER, 1)
    slack = report["unobserved_in_window"]
    assert {s["grant"] for s in slack} == {"network:web_search", "shell"}
    assert all(s["declared_runs"] == s["dispatched_runs"] == 2 for s in slack)
    latest = passive_affordance_audit(state, window_runs=1)
    assert "capability:job.local" in {s["grant"] for s in latest["unobserved_in_window"]}
    assert before == _files(state.root)


def test_suspended_retry_and_reviewer_attribution(tmp_path):
    state = State(tmp_path / "state")
    leaves = [{"path": _WRITER, "role": "implementer"}, {"path": _REVIEW, "role": "reviewer", "review_requirement": "advisory"}]
    first, retry, resumed, advisory = [
        {"node": path, "agent_run_id": aid, "round": 1, "used_custom_runner": True}
        for aid, path in (("a", _WRITER), ("b", _WRITER), ("c", _WRITER), ("d", _REVIEW))
    ]
    events = [("leaf_dispatched", first), ("leaf_failed", first),
              ("leaf_dispatched", retry), ("external_wait_recorded", retry)]
    _seed(state, 1, "waiting_external", leaves=leaves, events=events)
    for dispatch in (resumed, advisory):
        events.extend([("leaf_dispatched", dispatch), ("leaf_completed", {**dispatch, "verdict": "request-changes"})])
    _seed(state, 2, leaves=leaves, events=events)
    rows = trajectory_view(state)["trajectories"]
    assert [(r["retries"], r["review_requests"]) for r in rows] == [(1, 0), (1, 0)]


@pytest.fixture
def review(base):
    state, reviewer, folder = base
    repo = folder / "repo"
    init_git_repo(repo)
    projects.create(state, "demo", repo)
    wf.imported(base, wf.definition("review", [wf.leaf("audit", reviewer)]))
    return {"project": "demo", "workflow": "review", "workflow_version": "1.0.0", "goal": "Review",
            "mode": "text-only", "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "high"}}


def _finish(state, run):
    if run["status"] == "awaiting_acceptance":
        options = engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"])
        run = engine.decide_run(state, run["run_id"], "approve", options)
    assert run["status"] == "completed", run.get("stop_reason")
    return run["run_id"]


def test_missing_operator_evidence_does_not_count_partial_inputs(base, review):
    state, _, folder = base
    evidence = folder / "evidence.txt"
    evidence.write_bytes(b"x" * (engine.MAX_TOTAL_CONTEXT_BYTES + 1))
    options = engine.StartOptions(auto_advance=False, evidence_files=(evidence,), context_files=("model.py",))
    run = engine.start_run(state, raw_config={**review, "mode": "task-mcp"}, options=options)
    intact, = trajectory_view(state)["trajectories"]
    assert (intact["scale_bucket"], intact["incomplete_attempts"]) == ("small", 0)
    (state.root / "autopilot" / "runs" / run["run_id"] / "operator-evidence.json").unlink()
    partial, = trajectory_view(state)["trajectories"]
    assert (partial["scale_bucket"], partial["incomplete_attempts"]) == ("unclassified", 1)
    assert partial["wall_s"] is None and partial["mcp_read_bytes"] is None


@pytest.mark.skipif(os.name == "nt", reason="Executable POSIX provider fixture")
def test_original_tokens_feedback_and_separate_evaluation_populations(base, review, monkeypatch):
    state, reviewer, folder = base
    support.write_stub_cli(folder, "codex", """
import json, pathlib, sys
failed = "Invalid reply" in sys.stdin.read()
print(json.dumps({"type":"turn.completed","usage":{"input_tokens":300,"output_tokens":40}}))
result = {} if failed else {"summary":"Checked", "decision":"approve", "artifacts":{"response":"Evidence"}}
pathlib.Path(sys.argv[sys.argv.index("--output-last-message")+1]).write_text(json.dumps(result))
""")
    monkeypatch.setenv("PATH", str(folder) + os.pathsep + os.environ["PATH"])
    rid = _finish(state, engine.start_run(state, raw_config=review))
    plan = {"subject_kind": "agent", "subject_digest": reviewer["digest"], "leaf": _REVIEW,
            "production": {"window": {"start": "2000-01-01T00:00:00+00:00", "end": now()},
                           "sampling_policy": {"sample_size": 1}, "seed": "audit"}}
    cohort = experience.schedule_evaluation(state, project="demo", plan=plan)
    scope = {"project": "demo", "cohort_digest": cohort["cohort_digest"]}
    experience.adjudicate_evaluation(state, **scope, slot_id="audit-" + rid, human=True,
        adjudication={"ground_truth": "faulty", "defect_caught": False, "fabricated_allegations": False,
                      "reason": "Independent reproduction"}, evidence=b"Independent regression")
    witness = folder / "regression.txt"
    witness.write_text("Assertion failed")
    feedback = experience.record_feedback(state, project="demo", run_id=rid, leaf=_REVIEW, kind="false_approval",
                                          defect_class="regression", summary="Observed regression", evidence_file=witness)
    failed = engine.start_run(state, raw_config={**review, "goal": "Invalid reply"})
    assert failed["status"] == "failed"
    before = _files(state.root)
    bucket, = bucketed_telemetry(state)["buckets"]
    assert bucket["tokens"] == {
        "input_tokens": 600,
        "total_input_tokens": 600,
        "uncached_input_tokens": None,
        "cached_input_tokens": None,
        "cache_write_tokens": None,
        "output_tokens": 80,
        "visible_output_tokens": None,
        "reasoning_tokens": None,
        "total_tokens": 680,
        "normalized_total": 680,
    }
    assert bucket["quality_escapes"] == bucket["feedback"]["false_approval"] == 1
    assert bucket["full_evaluation_cohorts"] == [{**scope, "d1": {"k": 0, "n": 0}, "d2": {"k": 1, "n": 1},
                                                  "d3": {"k": 0, "n": 0}, "d4": {"k": 1, "n": 1}}]
    rows = {row["run_id"]: row for row in trajectory_view(state)["trajectories"]}
    assert rows[rid]["quality_escapes"] == 1 and rows[rid]["review_blockers"] == 0
    assert rows[failed["run_id"]]["quality_escapes"] == 0
    assert rows[rid]["summary"]["manifest_digest"] and rows[rid]["summary"]["latest_seq"] > 0
    assert before == _files(state.root)

    with state.transaction() as db:
        db.execute("UPDATE artifact_blobs SET inline_blob=zeroblob(size) WHERE sha256 IN (?,?)",
                   (feedback["evidence"]["blob"], cohort["cohort_digest"]))
    damaged = {row["run_id"]: row for row in trajectory_view(state)["trajectories"]}
    assert damaged[failed["run_id"]] == rows[failed["run_id"]]
    assert damaged[rid]["incomplete_attempts"] == rows[rid]["incomplete_attempts"] + 1
    assert damaged[rid]["quality_escapes"] is None and damaged[rid]["feedback"] is None
    partial, = bucketed_telemetry(state)["buckets"]
    assert partial["tokens"] == bucket["tokens"]
    link, = partial["full_evaluation_cohorts"]
    assert link["cohort_digest"] == cohort["cohort_digest"] and link["incomplete"]
    assert all(link[d] == {"k": None, "n": None} for d in ("d1", "d2", "d3", "d4"))


@pytest.mark.skipif(os.name == "nt", reason="Executable POSIX provider fixture")
def test_pretty_claude_result_keeps_attempt_complete(base, review, monkeypatch):
    state, _, folder = base
    support.write_stub_cli(folder, "claude", """
import json, sys
sys.stdin.read()
reply = {"summary": "Checked", "decision": "approve", "artifacts": {"response": "Evidence"}}
print(json.dumps({"type": "result", "structured_output": reply, "usage": {"input_tokens": 21, "output_tokens": 0}}, indent=2))
""")
    monkeypatch.setenv("PATH", str(folder) + os.pathsep + os.environ["PATH"])
    routing = {"backend": "claude-code", "model": "claude-opus-4-6", "effort": "max",
               "allow_provider_switch": True, "backend_reason": "Exercise Claude Code result telemetry"}
    _finish(state, engine.start_run(state, raw_config={**review, "routing": routing}))
    row, = trajectory_view(state)["trajectories"]
    assert row["tokens"] == {
        "input_tokens": 21,
        "total_input_tokens": 21,
        "uncached_input_tokens": 21,
        "cached_input_tokens": None,
        "cache_write_tokens": None,
        "output_tokens": 0,
        "visible_output_tokens": None,
        "reasoning_tokens": None,
        # claude.py uses complete_sum over input/cache_read/cache_write/output; missing cache fields keep totals None.
        "total_tokens": None,
        "normalized_total": None,
    }
    assert row["incomplete_attempts"] == 0
    assert passive_affordance_audit(state)["incomplete_receipts"] == []


def test_claude_tool_results_survive_non_tool_messages(tmp_path):
    state = State(tmp_path / "state")
    folder = state.root / "runs" / ("c" * 32)
    folder.mkdir(parents=True)
    events = [
        {"type": "assistant", "message": {"model": "served"}},
        {"type": "assistant", "message": {"content": [None, {}, {"type": "tool_use", "id": "a", "name": "Read"}]}},
        {"type": "user", "message": {"content": "Permission denied"}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "a", "is_error": True, "content": "EACCES"}]}},
        {"type": "result", "usage": {"output_tokens": 2}},
    ]
    (folder / "stdout.txt").write_bytes(b"".join(json.dumps(event).encode() + b"\n" for event in events))
    telemetry = ClaudeCodeBackend.telemetry(folder, "completed", 1, source="claude-code")
    assert telemetry.evidence_state == "observed"
    signals = rsi_observability._Leaf()
    assert rsi_observability._native_tools(state, asdict(telemetry), signals) == {"read": 1}
    assert signals.denials == 1


def test_native_mcp_server_and_audit_digest(base, review, monkeypatch, source_task_mcp):
    state, _, folder = base
    evidence = folder / "evidence.txt"
    evidence.write_bytes(b"review material")

    def command(self, request):
        reply = {"summary": "Checked", "decision": "approve", "artifacts": {"response": "Evidence"}}
        cmd, stdin = support.workspace_reply(request, reply, usage={"input_tokens": 75, "output_tokens": 8, "total_tokens": 83})
        reads = json.loads(cmd[4])
        cmd[4] = json.dumps([{"path": "missing"}] * 2 + reads * 2)
        return cmd, stdin

    monkeypatch.setattr(AntigravityBackend, "command", command)
    routing = {"backend": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh",
               "allow_provider_switch": True, "backend_reason": "Exercise scoped native review"}
    run = engine.start_run(state, raw_config={**review, "mode": "task-mcp", "routing": routing},
                           options=engine.StartOptions(evidence_files=(evidence,)))
    rid = _finish(state, run)
    row, = trajectory_view(state)["trajectories"]
    assert row["mcp_read_bytes"] == len(evidence.read_bytes()) * 2
    assert row["mcp_errors"] == 2 and row["tokens"]["input_tokens"] == 75
    report = passive_affordance_audit(state)
    burst, = report["tool_error_bursts"]
    slack = {s["grant"] for s in report["unobserved_in_window"]}
    assert "mcp:list" in slack and "mcp:read" not in slack
    assert burst["run_id"] == rid and burst["errors"] == 2

    def missing_transcript(*args):
        raise ValueError("Transcript missing during observation")

    with monkeypatch.context() as patch:
        patch.setattr(rsi_observability, "_native_tools", missing_transcript)
        partial, = trajectory_view(state)["trajectories"]
        assert partial["incomplete_attempts"] == 1 and partial["mcp_read_bytes"] == row["mcp_read_bytes"]
        assert partial["mcp_errors"] == 2
    attempt = run["node_states"][_REVIEW]["last_run_id"]
    (state.root / "runs" / f"{attempt}.mcp-native.jsonl").write_bytes(b"{}\n")
    damaged, = trajectory_view(state)["trajectories"]
    assert damaged["incomplete_attempts"] == 1 and damaged["mcp_read_bytes"] is None
    assert damaged["reconstruction_warnings"] == 0


def test_provider_denials_exclude_prose_and_successful_output(tmp_path):
    state = State(tmp_path / "state")
    folder = state.root / "runs" / ("a" * 32)
    folder.mkdir(parents=True)
    events = [
        {"type": "item.completed", "item": {"type": "agent_message", "text": "Permission denied"}},
        {"type": "item.completed", "item": {"type": "command_execution", "status": "completed",
                                            "aggregated_output": "EACCES"}},
        {"type": "item.completed", "item": {"type": "command_execution", "exit_code": 1,
                                            "aggregated_output": "Permission denied"}},
        {"type": "item.completed", "item": {"type": "file_change", "status": "completed"}},
        {"type": "item.completed", "item": {"type": "mcp_tool_call", "tool": "grep",
                                            "result": {"isError": True, "content": "Sandbox denied"}}},
        {"type": "item.completed", "item": {"type": "web_search", "status": "completed"}},
    ]
    raw = b"".join(json.dumps(event).encode() + b"\n" for event in events)
    (folder / "stdout.txt").write_bytes(raw)
    telemetry = {"source": "codex", "attempt_id": folder.name, "source_artifact": "stdout.txt", "source_sha256": sha256_bytes(raw)}
    signals = rsi_observability._Leaf()
    errors = rsi_observability._native_tools(state, telemetry, signals)
    assert errors == {"grep": 1}
    assert signals.denials == 2 and signals.other_errors == 1
    assert signals.used == {"shell", "write:workspace", "network:web_search"}


def test_denied_hook_does_not_prove_shell_usage(tmp_path):
    state = State(tmp_path / "state")
    folder = state.root / "runs" / ("b" * 32)
    folder.mkdir(parents=True)
    step = {"step_index": 1, "step_type": "tool", "tool_name": "run_command", "state": "ERROR",
            "tool_info": {"error": {"type": "TOOL_ERROR", "message": "tool call denied by pre-tool hook"}}}
    raw = (json.dumps({"event": "step_update", "step_update": step}) + "\n").encode() * 2
    (folder / "stdout.txt").write_bytes(raw)
    telemetry = {"source": "antigravity-cli", "attempt_id": folder.name,
                 "source_artifact": "stdout.txt", "source_sha256": sha256_bytes(raw)}
    signals = rsi_observability._Leaf()
    rsi_observability._native_tools(state, telemetry, signals)
    assert signals.denials == signals.other_errors == 1 and not signals.used
    denial, = signals.diagnostics.failures()
    assert (denial["signature"], denial["count"], denial["stdout_refs"][0]["line"]) == ("permission_denied", 1, 1)


def _round(number, stat="src/core.py | 4 +++-", note="BLOCKER src/core.py:31"):
    return {"round": number, "node_states": {
        _WRITER: {"completed_round": number, "workspace_receipt": {"round": number, "round_diff_stat": stat}},
        _REVIEW: {"completed_round": number, "verdict": "request-changes", "response_excerpt": note},
    }}


@pytest.mark.parametrize("stat,note", [
    ("src/core.py | 4 ++--", "src/core.py"), ("src/core.py | 5 +----", "src/core.py"),
    ("src/core.py | 500 +++-", "src/core.py"), (".../core.py | 2 ++", ".../core.py"),
    ("lib/core.py | 4 +++-", "lib/core.py"), ("src/core.py | 2 ++", "sub/src/core.py:2"),
    ("src/core.py | 2 ++", "src/core.py.bak"), ("src/core.py | 2 ++", "other/core.py"),
])
def test_notice_needs_exact_feedback_and_net_growth_in_both_rounds(stat, note):
    assert patch_history_notice([_round(1), _round(2, stat, note)], _WRITER, 3) is None


def test_scaled_multifile_stat_requires_unambiguous_growth():
    stat = "src/core.py | 150 +++++++\n tests.py | 20 +\n 2 files changed, 170 insertions(+)"
    recent = _round(2, stat, "./src/core.py:7")
    history = [_round(1), recent]
    assert '"src/core.py" (rounds 1-2, +153/-1)' in str(patch_history_notice(history, _WRITER, 3))
    receipt = recent["node_states"][_WRITER]["workspace_receipt"]
    receipt["diff_paths"] = ["other.py"]
    assert patch_history_notice(history, _WRITER, 3) is None
    receipt["diff_paths"] = ["src/core.py", "tests.py"]
    receipt["round_diff_stat"] = stat.replace("170 insertions(+)", "160 insertions(+), 10 deletions(-)")
    assert patch_history_notice(history, _WRITER, 3) is None


def test_notice_excludes_writer_prose_and_stale_reviewer_feedback():
    recent = _round(2)
    recent["node_states"][_WRITER].update(verdict="request-changes", summary="src/core.py")
    recent["node_states"][_REVIEW]["completed_round"] = 1
    assert patch_history_notice([_round(1), recent], _WRITER, 3) is None
    recent["loop_feedback"] = {"round": 2, "falsified_constraints": [{"stop_reason": "src/core.py failed"}]}
    assert patch_history_notice([_round(1), recent], _WRITER, 3)


def test_notice_excludes_writer_advisory_handoffs():
    recent = _round(2, note="other.py")
    handoff = {"round": 2, "source": "current_round", "producer_leaf": _WRITER, "blocker": "src/core.py:31"}
    recent["advisory_blocker_handoffs"] = [handoff]
    assert patch_history_notice([_round(1), recent], _WRITER, 3) is None
    handoff["producer_leaf"] = _REVIEW
    assert patch_history_notice([_round(1), recent], _WRITER, 3)


def test_notice_streaks_archived_blockers_and_partial_revisions():
    recent = _round(3, "src/core.py | 4 +++-\n a.py | 2 ++", "a.py:5")
    recent["advisory_blocker_handoffs"] = [{"round": 3, "source": "current_round", "blocker": "src/core.py:31"}]
    prior = _round(2, "src/core.py | 4 +++-\n a.py | 2 ++", "src/core.py and a.py")
    history = [_round(1, "src/core.py | 100 +++--\n 1 file changed, 59 insertions(+), 41 deletions(-)"), prior, recent]
    notice = patch_history_notice(history, _WRITER, 4)
    assert notice and len(notice.splitlines()) == 1
    assert '"a.py" (rounds 2-3, +4/-0)' in notice and '"src/core.py" (rounds 1-3, +65/-43)' in notice
    assert patch_history_notice(history, _WRITER, 5) is None
    assert patch_history_notice(history[::2], _WRITER, 4) is None
    recent["advisory_blocker_handoffs"][0]["source"] = "carryover"
    assert "core.py" not in str(patch_history_notice(history, _WRITER, 4))
    recent["node_states"][_WRITER]["completed_round"] = 2
    assert patch_history_notice(history, _WRITER, 4) is None


@pytest.fixture
def archived_writer_run(tmp_path):
    state, repo = support.make_project(tmp_path)
    init_git_repo(repo)
    tasks = {}

    def runner(request):
        number, leaf = request["round"], request["leaf"]
        tasks[number, leaf["path"]] = request["task_text"]
        if leaf["role"] == "implementer":
            commit_files(repo, f"round {number}", {"src/core.py": "pass\n" * number})
            return {"status": "succeeded", "result": {"summary": "Candidate"}}
        if number < 4 and leaf["path"].endswith("correctness-and-tests"):
            response = json.dumps({
                "findings": [{
                    "axis": "correctness", "severity": "P1", "file": "src/core.py", "line": 1,
                    "summary": "BLOCKER src/core.py:1", "trigger": "Call core", "fix": "Fix core",
                }],
                "evidence": ["checked src/core.py"], "limitations": [],
            })
            return {"status": "succeeded", "result": {"summary": "Checked", "decision": "request-changes",
                    "artifacts": {"response": response}}}
        return {"status": "succeeded", "result": {"summary": "Checked", "decision": "approve",
                "artifacts": {"response": json.dumps({"findings": [], "evidence": ["verified"], "limitations": []})}}}

    config = {"project": "demo-proj", "workflow": "dev-loop", "workspace_dir": str(repo),
              "goal": "Exercise archived review feedback", "auto_accept": True}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert run["status"] == "completed" and run["round"] == 4, run.get("stop_reason")
    return state, repo, run, tasks


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_damaged_round_only_marks_its_own_run_incomplete(archived_writer_run, damage):
    state, _, run, _ = archived_writer_run
    rid = run["run_id"]
    peer = _seed(state, 1, project=run["project"])
    original = {row["run_id"]: row for row in trajectory_view(state)["trajectories"]}
    assert original[rid]["incomplete_attempts"] == original[peer]["incomplete_attempts"] == 0
    directory = state.root / "autopilot" / "runs" / rid
    blob = directory / support.document(directory)["round_history"][0]["blob_relpath"]
    if damage == "missing":
        blob.unlink()
    else:
        blob.write_bytes(b"{}")
    with pytest.raises(ValueError, match="round blob"):
        engine.inspect_run(state, rid)
    before = _files(state.root)
    rows = {row["run_id"]: row for row in trajectory_view(state)["trajectories"]}
    assert rows[peer] == original[peer]
    row = rows[rid]
    assert (row["rounds"], row["review_requests"], row["incomplete_attempts"]) == (4, 3, 1)
    assert row["review_blockers"] is None and row["summary"]["review_outcome"] is None
    assert row["tokens"] == {
        "input_tokens": None,
        "total_input_tokens": None,
        "uncached_input_tokens": None,
        "cached_input_tokens": None,
        "cache_write_tokens": None,
        "output_tokens": None,
        "visible_output_tokens": None,
        "reasoning_tokens": None,
        "total_tokens": None,
        "normalized_total": None,
    } and row["mcp_read_bytes"] is None
    buckets = {b["workflow_id"]: b for b in bucketed_telemetry(state)["buckets"]}
    assert buckets["test-loop"]["incomplete_attempts"] == 0
    bucket = buckets[run["workflow"]["id"]]
    assert bucket["incomplete_attempts"] == 1 and bucket["review_blockers"] is None
    incomplete, = passive_affordance_audit(state)["incomplete_receipts"]
    assert (incomplete["run_id"], incomplete["attempts"]) == (rid, 1)
    assert before == _files(state.root)


def test_archived_writer_notice_cold_replay(tmp_path, archived_writer_run):
    state, repo, run, tasks = archived_writer_run
    writer = "root/develop"
    for (number, path), task in tasks.items():
        assert task.count("Patch history") == int(number >= 3 and path == writer)
    assert '"src/core.py" (rounds 1-2, +2/-0)' in tasks[3, writer]
    assert '"src/core.py" (rounds 1-3, +3/-0)' in tasks[4, writer]
    trace, = trajectory_view(state)["trajectories"]
    assert trace["review_requests"] == 3 and trace["review_blockers"] == 0 and trace["retries"] == 0
    cold = engine.inspect_run(State(state.root, read_only=True), run["run_id"])
    repo.rename(tmp_path / "offline")
    for number in range(1, 5):
        prefix = _task_context.shared_task_prefix(cold, writer, dispatch_round=number)
        assert tasks[number, writer].encode().startswith(prefix)
    assert b"Patch history" not in _task_context.shared_task_prefix({**cold, "_omit_optional_advice": True}, writer)


def test_blind_brief_never_consults_archived_feedback(base, review, monkeypatch):
    state, _, folder = base
    role = "performance-analyst"
    node = {**wf.leaf("audit", wf.analysis_agent(state, folder, role)), "role": role}
    wf.imported(base, wf.definition("blind-review", [node]))
    inputs = {"extra": {"leaf_projections": {_REVIEW: "blind_problem_brief"},
                        "problem_brief": {"measured_target": "Check correctness"}}}
    run = engine.start_run(state, raw_config={**review, "workflow": "blind-review", "inputs": inputs}, options=engine.StartOptions(auto_advance=False))
    assert _projections.effective_run_projection(run, run["leaves"][0]).mode == "blind_problem_brief"
    before = _task_context.shared_task_prefix(run, _REVIEW)
    monkeypatch.setattr(_task_context, "patch_history_notice", lambda *_: pytest.fail("opened history for blind leaf"))
    run.update(round=3, round_history=[_round(1), _round(2)])
    assert _task_context.shared_task_prefix(run, _REVIEW) == before


def test_extra_homes_share_one_read_only_window_without_counting_copies(tmp_path, capsys):
    primary, extra = State(tmp_path / "primary"), State(tmp_path / "extra")
    leaf = [{"path": _WRITER, "permissions": {"shell": True}}]
    _seed(primary, 1, leaves=leaf)
    copied = _seed(primary, 2, leaves=leaf)
    _seed(extra, 2, leaves=leaf)
    latest = _seed(extra, 3, "failed", leaves=leaf)
    _seed(extra, 4, project="other")
    before = _files(tmp_path)

    def read(view, window):
        args = ["--home", str(primary.root), "exp", view, "--project", "demo", "--json", "--limit", str(window)]
        for home in (primary.root, extra.root, extra.root):
            args += ["--extra-home", str(home)]
        assert cli.main(args) == 0
        return json.loads(capsys.readouterr().out)

    assert [r["run_id"] for r in read("trajectories", 2)["trajectories"]] == [latest, copied]
    bucket, = read("telemetry", 10)["buckets"]
    assert (bucket["total"], bucket["failed"]) == (3, 1)
    grant, = read("audit", 10)["unobserved_in_window"]
    assert grant["declared_runs"] == 3
    absent = tmp_path / "absent"
    assert cli.main(["--home", str(primary.root), "exp", "audit", "--extra-home", str(absent)]) == 2
    assert "No existing Ergora state" in capsys.readouterr().err and not absent.exists()
    assert _files(tmp_path) == before


@pytest.mark.skipif(os.name == "nt", reason="Executable POSIX provider fixture")
def test_obsolete_input_retains_only_authenticated_observations(base, review, monkeypatch):
    state, _, folder = base
    support.write_stub_cli(folder, "codex", """
import json, pathlib, sys
sys.stdin.read()
print(json.dumps({"type":"turn.completed","usage":{"input_tokens":43,"output_tokens":7}}))
reply = {"summary":"Checked","decision":"approve","artifacts":{"response":"Good"}}
pathlib.Path(sys.argv[sys.argv.index("--output-last-message")+1]).write_text(json.dumps(reply))
""")
    monkeypatch.setenv("PATH", str(folder) + os.pathsep + os.environ["PATH"])
    rid = _finish(state, engine.start_run(state, raw_config=review))
    with state.transaction() as db:
        seq, raw = db.execute("SELECT seq,document FROM autopilot_events WHERE run_id=? AND event='leaf_dispatched'",
                              (rid,)).fetchone()
        dispatch = json.loads(raw)
        aid = dispatch["details"]["agent_run_id"]
        original = json.loads(db.execute("SELECT document FROM agent_runs WHERE id=?", (aid,)).fetchone()[0])
        source = state.root / "runs" / (aid + ".input")
        original["input_request"]["host_port_scope"] = {}
        (source / "request.json").write_bytes(canonical_json_bytes(original["input_request"]))
        digest, _ = digest_tree(source)
        original["input_digest"] = dispatch["details"]["input_digest"] = digest
        dispatch["details"].pop("task_sha256")
        db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(original), aid))
        db.execute("UPDATE autopilot_events SET document=? WHERE run_id=? AND seq=?", (json.dumps(dispatch), rid, seq))

    with pytest.raises(ValueError, match="host_port_scope"):
        workflows.inspect_input(source)
    before = _files(state.root)
    for row in (trajectory_view(state)["trajectories"][0], bucketed_telemetry(state)["buckets"][0]):
        assert row["tokens"] == {
            "input_tokens": 43,
            "total_input_tokens": 43,
            "uncached_input_tokens": None,
            "cached_input_tokens": None,
            "cache_write_tokens": None,
            "output_tokens": 7,
            "visible_output_tokens": None,
            "reasoning_tokens": None,
            "total_tokens": 50,
            "normalized_total": 50,
        }
        assert row["reconstruction_warnings"] == row["incomplete_attempts"] == 1
    warning, = passive_affordance_audit(state)["incomplete_receipts"]
    assert warning["reconstruction_warnings"] == 1
    assert experience.cluster_failures(state)["reconstruction_warnings"] == 1
    assert _files(state.root) == before
    with state.transaction() as db:
        db.execute("UPDATE agent_runs SET document=? WHERE id=?",
                   (json.dumps({**original, "prompt_sha256": "0" * 64}), aid))
    assert trajectory_view(state)["trajectories"][0]["tokens"]["input_tokens"] is None
    with state.transaction() as db:
        db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(original), aid))
    (source / "task.txt").write_bytes(b"foreign")
    assert trajectory_view(state)["trajectories"][0]["tokens"]["input_tokens"] is None


@pytest.mark.skipif(os.name == "nt", reason="Executable POSIX provider fixture")
def test_audit_and_failures_share_redacted_terminal_signatures(base, review, monkeypatch):
    state, _, folder = base
    support.write_stub_cli(folder, "codex", """
import json, sys
sys.stdin.read()
print(json.dumps({"type":"thread.started","thread_id":"demo"}))
print()
def command(code, text, command="python PRIVATE_SENTINEL"):
    print(json.dumps({"type":"item.completed","item":{"type":"command_execution","exit_code":code,
                                                      "command":command,"aggregated_output":text}}))
command(1, "No module named 'PRIVATE_SENTINEL'")
command(1, "No module named 'PRIVATE_SENTINEL'")
command(1, "Unsafe output entry 'PRIVATE_SENTINEL': expected a regular file")
command(1, "Output directory contains unrelated or unsafe entries")
command(1, "WARN: libnccl-net.so: cannot open shared object file: No such file or directory\\nRuntimeError: CUDA out of memory on PRIVATE_SENTINEL")
command(1, "WARN: optional plugin: No such file or directory\\nWatchdog caught collective operation timeout on PRIVATE_SENTINEL")
print(json.dumps({"type":"thread.compacted"}))
print(json.dumps({"type":"item.completed","item":{"type":"compaction"}}))
command(1, "", "/bin/bash -lc 'rg missing file'")
command(1, "", "grep absent file")
command(1, "0\\n", "grep -c absent file")
command(0, "bwrap: Failed to make / slave: Permission denied")
print(json.dumps({"type":"turn.failed","error":{"message":"This content was flagged for possible risk."}}))
sys.exit(1)
""")
    monkeypatch.setenv("PATH", str(folder) + os.pathsep + os.environ["PATH"])
    run = engine.start_run(state, raw_config=review)
    assert run["status"] == "failed"
    before = _files(state.root)
    audit = passive_affordance_audit(state)
    failures = experience.cluster_failures(state)
    assert _files(state.root) == before
    assert audit["active_runs"] == []
    assert audit["permission_denials"][0]["status"] == "failed"
    assert audit["tool_error_bursts"][0]["errors"] == 7
    assert audit["compaction_events"][0]["count"] == 2
    for result in (audit, failures):
        assert "PRIVATE_SENTINEL" not in json.dumps(result)
        provider, = result["provider_rejections"]
        assert (provider["category"], provider["line"]) == ("content_policy", 15)
        by_sig = {row["signature"]: row for row in result["command_failures"]}
        missing, unsafe, sandbox = by_sig["missing_module"], by_sig["unsafe_output_directory"], by_sig["sandbox_denied"]
        assert (missing["count"], missing["exit_code"]) == (2, 1)
        assert [r["line"] for r in missing["stdout_refs"]] == [3, 4]
        assert (unsafe["count"], unsafe["exit_code"]) == (2, 1)
        assert [r["line"] for r in unsafe["stdout_refs"]] == [5, 6]
        assert (by_sig["cuda_oom"]["count"], by_sig["cuda_oom"]["exit_code"]) == (1, 1)
        assert (by_sig["nccl_error"]["count"], by_sig["nccl_error"]["exit_code"]) == (1, 1)
        assert "missing_shared_library" not in by_sig and "file_not_found" not in by_sig
        assert sandbox["exit_code"] == 0
    assert any(g.get("provider_categories") == ["content_policy"] for g in failures["clusters"])
    (state.root / "runs" / provider["attempt_id"] / "stdout.txt").write_bytes(b"{}\n")
    tampered_audit = passive_affordance_audit(state)
    tampered_failures = experience.cluster_failures(state)
    assert not tampered_audit["compaction_events"]
    for result in (tampered_audit, tampered_failures):
        assert not result["provider_rejections"] and not result["command_failures"]


@pytest.mark.parametrize("source,failure,success,expected", [
    ("codex", {"type": "turn.failed", "error": {"status": 401}}, {"type": "turn.completed"}, "auth"),
    ("codex", {"type": "turn.failed", "error": {"code": "rate_limit_exceeded"}}, {"type": "turn.completed"}, "rate_limit"),
    ("codex", {"type": "turn.failed", "error": {"message": "content_policy_violation"}}, {"type": "turn.completed"}, "content_policy"),
    ("claude-code", {"type": "result", "is_error": True, "errors": [{"status": 403}]}, {"type": "result"}, "auth"),
    ("pi", {"type": "message_end", "message": {"role": "assistant", "stopReason": "error",
                                               "errorMessage": "429 Too Many Requests"}},
     {"type": "auto_retry_end", "success": True}, "rate_limit"),
])
def test_only_terminal_provider_rejections_are_attributed(tmp_path, source, failure, success, expected):
    state = State(tmp_path / "home")
    folder = state.root / "runs" / ("f" * 32)
    folder.mkdir(parents=True)
    events = [{"type": "auto_retry_start", "errorMessage": "429 Too Many Requests"}, failure]
    for recovered in (False, True):
        if recovered:
            events.append(success)
        raw = b"".join(json.dumps(event).encode() + b"\n" for event in events)
        (folder / "stdout.txt").write_bytes(raw)
        signal = rsi_observability._Leaf()
        rsi_observability._native_tools(state, {"source": source, "attempt_id": folder.name,
            "source_artifact": "stdout.txt", "source_sha256": sha256_bytes(raw)}, signal)
        assert [(r["category"], r["line"]) for r in signal.diagnostics.rejections] == ([] if recovered else [(expected, 2)])


@pytest.mark.parametrize("source,events,expected_count", [
    ("codex", [{"type": "thread.compacted"}, {"type": "context.compacted"},
               {"type": "item.completed", "item": {"type": "compaction"}}], 3),
    ("pi", [{"type": "compaction_end", "reason": "threshold", "aborted": False, "result": {}},
            {"type": "compaction_end", "reason": "overflow", "aborted": True, "result": {}},
            {"type": "compaction_end", "reason": "overflow", "result": {}},
            {"type": "compaction_end", "reason": "overflow", "aborted": False},
            {"type": "compaction_end", "reason": "overflow", "aborted": False, "result": "bad"},
            {"type": "compaction_end", "reason": "overflow", "aborted": False, "result": None, "errorMessage": "overflow"},
            {"type": "compaction_end", "reason": "overflow", "aborted": False, "result": {}, "errorMessage": "failed"}], 1),
    ("claude-code", [{"type": "system", "subtype": "compact_boundary"},
                     {"type": "system", "subtype": "init"}], 1),
])
def test_compaction_events_are_counted_across_providers(tmp_path, source, events, expected_count):
    state = State(tmp_path / "home")
    folder = state.root / "runs" / ("e" * 32)
    folder.mkdir(parents=True)
    raw = b"".join(json.dumps(event).encode() + b"\n" for event in events)
    (folder / "stdout.txt").write_bytes(raw)
    signal = rsi_observability._Leaf()
    rsi_observability._native_tools(state, {"source": source, "attempt_id": folder.name,
        "source_artifact": "stdout.txt", "source_sha256": sha256_bytes(raw)}, signal)
    assert signal.diagnostics.compactions == expected_count


@pytest.mark.skipif(os.name == "nt", reason="Executable POSIX provider fixture")
def test_audit_reports_non_terminal_active_runs_snapshot(base, review, monkeypatch):
    state, _, folder = base
    support.write_stub_cli(folder, "codex", """
import json, pathlib, sys
sys.stdin.read()
print(json.dumps({"type":"thread.compacted"}))
print(json.dumps({"type":"turn.completed","usage":{"input_tokens":100,"output_tokens":20}}))
pathlib.Path(sys.argv[sys.argv.index("--output-last-message")+1]).write_text(
    json.dumps({"summary":"Checked", "decision":"approve", "artifacts":{"response":"Evidence"}}))
""")
    monkeypatch.setenv("PATH", str(folder) + os.pathsep + os.environ["PATH"])
    run = engine.start_run(state, raw_config=review)
    assert run["status"] == "awaiting_acceptance"
    active, = passive_affordance_audit(state)["active_runs"]
    assert (active["run_id"], active["status"], active["round"]) == (run["run_id"], "awaiting_acceptance", run["round"])
    assert active["updated_at"] and active["attempts"] == 1 and active["compactions"] == 1 and active["errors"] == 0
    _finish(state, run)
    assert passive_affordance_audit(state)["active_runs"] == []


def test_wall_time_includes_awaiting_acceptance_execution_span(tmp_path):
    state = State(tmp_path / "state")
    # Seeded awaiting_acceptance without events falls back cleanly to updated_at - created_at.
    rid_fallback = _seed(
        state, 1, "awaiting_acceptance",
        finished_at=None,
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:45+00:00",
    )
    # awaiting_acceptance with leaf_completed events uses the latest leaf_completed timestamp,
    # not a later updated_at from human wait or inspection.
    rid_events = _seed(
        state, 2, "awaiting_acceptance",
        finished_at=None,
        created_at="2026-01-01T01:00:00+00:00",
        updated_at="2026-01-01T02:00:00+00:00",
    )
    with state.transaction() as db:
        ev_early = {
            "seq": 1, "run_id": rid_events, "event": "leaf_completed",
            # +02:00 offset: 03:00:20+02:00 == 01:00:20+00:00 (lexicographically greater than 01:00:25+00:00, chronologically earlier!)
            "timestamp": "2026-01-01T03:00:20+02:00",
            "details": {"node": _WRITER, "round": 1, "agent_run_id": "b" * 32},
        }
        ev = {
            "seq": 2, "run_id": rid_events, "event": "leaf_completed",
            "timestamp": "2026-01-01T01:00:25+00:00",
            "details": {"node": _WRITER, "round": 1, "agent_run_id": "a" * 32},
        }
        db.execute(
            "INSERT INTO autopilot_events VALUES (?, ?, ?, ?, ?)",
            (rid_events, 1, "leaf_completed", ev_early["timestamp"], json.dumps(ev_early)),
        )
        db.execute(
            "INSERT INTO autopilot_events VALUES (?, ?, ?, ?, ?)",
            (rid_events, 2, "leaf_completed", ev["timestamp"], json.dumps(ev)),
        )
    # Running runs with finished_at=None still remain excluded from wall_s.
    rid_running = _seed(
        state, 3, "running",
        finished_at=None,
        created_at="2026-01-01T03:00:00+00:00",
        updated_at="2026-01-01T03:05:00+00:00",
    )
    # Mixed naive/aware timestamps and out-of-range offset overflow (0001-01-01+01:00) never crash.
    rid_mixed = _seed(
        state, 4, "awaiting_acceptance",
        finished_at=None,
        created_at="2026-01-01T04:00:00+00:00",
        updated_at="2026-01-01T04:01:00+00:00",
    )
    with state.transaction() as db:
        db.execute(
            "INSERT INTO autopilot_events VALUES (?, ?, ?, ?, ?)",
            (rid_mixed, 1, "leaf_completed", "0001-01-01T00:00:00+01:00",
             json.dumps({
                 "seq": 1, "run_id": rid_mixed, "event": "leaf_completed",
                 "timestamp": "0001-01-01T00:00:00+01:00",
                 "details": {"node": _WRITER, "round": 1, "agent_run_id": "c" * 32},
             })),
        )
        db.execute(
            "INSERT INTO autopilot_events VALUES (?, ?, ?, ?, ?)",
            (rid_mixed, 2, "leaf_completed", "2026-01-01T04:00:30",
             json.dumps({
                 "seq": 2, "run_id": rid_mixed, "event": "leaf_completed",
                 "timestamp": "2026-01-01T04:00:30",
                 "details": {"node": _WRITER, "round": 1, "agent_run_id": "d" * 32},
             })),
        )
    rows = {row["run_id"]: row for row in trajectory_view(state)["trajectories"]}
    assert rows[rid_fallback]["wall_s"] == 45.0
    assert rows[rid_events]["wall_s"] == 25.0
    assert rows[rid_mixed]["wall_s"] == 30.0
    assert rows[rid_running]["wall_s"] is None
    bucket, = bucketed_telemetry(state)["buckets"]
    assert bucket["wall_s"] == {"samples": 3, "median": 30.0, "p95": 45.0}


@pytest.mark.skipif(os.name == "nt", reason="Executable POSIX provider fixture")
def test_mixed_provider_cache_included_in_input_tokens_are_normalized(base, review, monkeypatch):
    state, _, folder = base
    # Codex reports inclusive input_tokens (cache_included_in_input=True): 1000 total = 200 uncached + 800 cached.
    support.write_stub_cli(folder, "codex", """
import json, pathlib, sys
sys.stdin.read()
print(json.dumps({"type":"turn.completed","usage":{"input_tokens":1000,"cached_input_tokens":800,"output_tokens":50}}))
pathlib.Path(sys.argv[sys.argv.index("--output-last-message")+1]).write_text(
    json.dumps({"summary":"Checked", "decision":"approve", "artifacts":{"response":"Evidence"}}))
""")
    # Claude Code reports uncached input, cache reads, and cache creation writes separately
    # (cache_included_in_input=False): 3 uncached + 21 cache reads + 6 cache writes = 30 total input.
    support.write_stub_cli(folder, "claude", """
import json, sys
sys.stdin.read()
reply = {"summary": "Checked", "decision": "approve", "artifacts": {"response": "Evidence"}}
print(json.dumps({"type": "result", "structured_output": reply,
                  "usage": {"input_tokens": 3, "cache_read_input_tokens": 21,
                            "cache_creation_input_tokens": 6, "output_tokens": 2}}, indent=2))
""")
    monkeypatch.setenv("PATH", str(folder) + os.pathsep + os.environ["PATH"])
    codex_run = engine.start_run(state, raw_config=review)
    assert codex_run["status"] == "awaiting_acceptance"
    claude_routing = {
        "backend": "claude-code", "model": "claude-opus-4-6", "effort": "max",
        "allow_provider_switch": True, "backend_reason": "Compare mixed provider cache accounting",
    }
    claude_run = engine.start_run(state, raw_config={**review, "routing": claude_routing})
    assert claude_run["status"] == "awaiting_acceptance"
    rows = {row["run_id"]: row for row in trajectory_view(state)["trajectories"]}
    assert rows[codex_run["run_id"]]["tokens"] == {
        "input_tokens": 1000,
        "total_input_tokens": 1000,
        "uncached_input_tokens": 200,
        "cached_input_tokens": 800,
        "cache_write_tokens": None,
        "output_tokens": 50,
        "visible_output_tokens": None,
        "reasoning_tokens": None,
        "total_tokens": 1050,
        "normalized_total": 1050,
    }
    assert rows[claude_run["run_id"]]["tokens"] == {
        "input_tokens": 30,
        "total_input_tokens": 30,
        "uncached_input_tokens": 3,
        "cached_input_tokens": 21,
        "cache_write_tokens": 6,
        "output_tokens": 2,
        "visible_output_tokens": None,
        "reasoning_tokens": None,
        "total_tokens": 32,
        "normalized_total": 32,
    }
    assert rows[codex_run["run_id"]]["wall_s"] is not None
    assert rows[claude_run["run_id"]]["wall_s"] is not None
    bucket, = bucketed_telemetry(state)["buckets"]
    assert bucket["wall_s"]["samples"] == 2 and bucket["wall_s"]["median"] is not None
    assert bucket["tokens"] == {
        "input_tokens": 1030,
        "total_input_tokens": 1030,
        "uncached_input_tokens": 203,
        "cached_input_tokens": 821,
        "cache_write_tokens": 6,
        "output_tokens": 52,
        "visible_output_tokens": None,
        "reasoning_tokens": None,
        "total_tokens": 1082,
        "normalized_total": 1082,
    }
    assert bucket["cache_metrics"] == {
        "cache_hit_rate": {
            "rate": round(821 / 1030, 6),
            "numerator_tokens": 821,
            "denominator_tokens": 1030,
            "observed_attempts": 2,
            "eligible_attempts": 2,
            "applicable_attempts": 2,
            "complete": True,
            "zero_read_observations": 0,
        },
        "cache_write_rate": {
            "rate": 0.2,
            "numerator_tokens": 6,
            "denominator_tokens": 30,
            "observed_attempts": 1,
            "eligible_attempts": 1,
            "applicable_attempts": 2,
            "complete": False,
        },
    }
    by_pair = {entry["backend"]: entry for entry in bucket["by_backend_model"]}
    assert set(by_pair) == {"claude-code", "codex"}
    assert by_pair["codex"]["cache_metrics"]["cache_hit_rate"]["rate"] == 0.8
    assert by_pair["codex"]["cache_metrics"]["cache_write_rate"]["rate"] is None
    assert by_pair["claude-code"]["cache_metrics"]["cache_hit_rate"]["rate"] == 0.7
    assert by_pair["claude-code"]["cache_metrics"]["cache_write_rate"]["rate"] == 0.2
    assert "by_backend_model" not in rows[codex_run["run_id"]]
    single = run_trajectory(state, codex_run["run_id"])["trajectory"]
    assert single["by_backend_model"][0]["backend"] == "codex"
    assert single["by_backend_model"][0]["cache_metrics"]["cache_hit_rate"]["rate"] == 0.8
    assert "cost_weighted_tokens" not in bucket["tokens"]
    assert "cache_cold_suspect" not in bucket["cache_metrics"]


def _seed_timed_run(state, number, *, status="completed", workflow="timed-wf", wall_seconds=100, timed_events=(), **fields):
    rid = f"{number:016x}"
    start = datetime(2026, 2, 1, tzinfo=UTC) + timedelta(days=number)
    end = (start + timedelta(seconds=wall_seconds)).isoformat() if wall_seconds is not None else None
    updated = end or (start + timedelta(seconds=10)).isoformat()
    doc = {
        "project": "demo",
        "run_id": rid,
        "status": status,
        "workflow": {"id": workflow},
        "round": 1,
        "created_at": start.isoformat(),
        "started_at": start.isoformat(),
        "finished_at": end,
        "initial_context": {},
        **fields,
    }
    with state.transaction() as db:
        db.execute(
            "INSERT INTO autopilot_runs(run_id,project,status,document,updated_at) VALUES(?,?,?,?,?)",
            (rid, "demo", status, json.dumps(doc), updated),
        )
        for seq, (offset_s, name, details) in enumerate(timed_events, 1):
            ts = (start + timedelta(seconds=offset_s)).isoformat()
            item = {"event": name, "details": details, "timestamp": ts, "seq": seq, "run_id": rid}
            db.execute("INSERT INTO autopilot_events VALUES(?,?,?,?,?)", (rid, seq, name, ts, json.dumps(item)))
    return rid


def test_wall_time_decomposition_and_outcome_normalized_ratios(tmp_path, monkeypatch):
    state = State(tmp_path / "state")
    leaves = [
        {"path": _WRITER, "role": "implementer"},
        {"path": _REVIEW, "role": "reviewer"},
        {"path": "root/job", "capability": "job.local"},
    ]

    # Run 1 (P1-3): Nested measurement wait [2, 6] inside agent dispatch [0, 8] in a 10s wall run ->
    # external_wait_s=4.0, active_agent_s=4.0 (subtracting nested wait!), active_tool_s=0.0, harness_overhead_s=2.0 (exact sum=10s!).
    n1 = {"node": _WRITER, "agent_run_id": "n1", "round": 1, "used_custom_runner": True}
    rid_nested = _seed_timed_run(
        state, 1, workflow="decomp-wf", wall_seconds=10, leaves=leaves,
        timed_events=[
            (0, "leaf_dispatched", n1),
            (2, "measurement_reserved", {"op_id": "meas-nested"}),
            (6, "measurement_settled", {"op_id": "meas-nested"}),
            (8, "leaf_completed", {**n1, "elapsed_seconds": 8.0}),
        ],
    )

    # Run 2: Overlapping parallel agent leaves [0, 12] and [4, 16] -> union active_agent_s = 16.0 (not 24.0!),
    # zero external waits -> external_wait_s = 0.0, active_tool_s = 0.0, wall=20s -> harness_overhead_s = 4.0.
    p1 = {"node": _WRITER, "agent_run_id": "p1", "round": 1, "used_custom_runner": True}
    p2 = {"node": _REVIEW, "agent_run_id": "p2", "round": 1, "used_custom_runner": True}
    rid_parallel = _seed_timed_run(
        state, 2, workflow="decomp-wf", wall_seconds=20, leaves=leaves,
        timed_events=[
            (0, "leaf_dispatched", p1),
            (4, "leaf_dispatched", p2),
            (12, "leaf_completed", {**p1, "elapsed_seconds": 12.0}),
            (16, "leaf_completed", {**p2, "elapsed_seconds": 12.0}),
        ],
    )

    # Run 3 (P2-2): Capability tool leaf `job.local` [0, 8] with no agent leaves ->
    # active_agent_s=0.0, active_tool_s=8.0, active_overlap_s=0.0, external_wait_s=0.0, harness_overhead_s=2.0!
    j1 = {"node": "root/job", "agent_run_id": "j1", "round": 1, "used_custom_runner": True}
    rid_tool = _seed_timed_run(
        state, 3, workflow="tool-wf", wall_seconds=10, leaves=leaves,
        timed_events=[
            (0, "leaf_dispatched", j1),
            (8, "leaf_completed", {**j1, "elapsed_seconds": 8.0}),
        ],
    )

    # Run 3b (P1-3): Concurrent agent [1, 7] + tool [2, 5] nested inside agent in 10s wall ->
    # strict wait > agent > tool precedence: active_agent_s=6.0, active_tool_s=0.0, active_overlap_s=3.0,
    # external_wait_s=0.0, harness_overhead_s=4.0 -> exact conservation: 6 + 0 + 0 + 4 == 10.0!
    co_a = {"node": _WRITER, "agent_run_id": "coa", "round": 1, "used_custom_runner": True}
    co_t = {"node": "root/job", "agent_run_id": "cot", "round": 1, "used_custom_runner": True}
    rid_agent_tool_overlap = _seed_timed_run(
        state, 10, workflow="overlap-wf", wall_seconds=10, leaves=leaves,
        timed_events=[
            (1, "leaf_dispatched", co_a),
            (2, "leaf_dispatched", co_t),
            (5, "leaf_completed", {**co_t, "elapsed_seconds": 3.0}),
            (7, "leaf_completed", {**co_a, "elapsed_seconds": 6.0}),
        ],
    )

    # Run 4 (P2-1): Two parallel 6s attempts + one skewed 1s attempt -> MUST withhold active_agent_s & harness_overhead_s (never sum to 13s!).
    s1 = {"node": _WRITER, "agent_run_id": "s1", "round": 1, "used_custom_runner": True}
    s2 = {"node": _REVIEW, "agent_run_id": "s2", "round": 1, "used_custom_runner": True}
    s3 = {"node": _WRITER, "agent_run_id": "s3", "round": 2, "used_custom_runner": True}
    rid_skewed = _seed_timed_run(
        state, 4, workflow="skew-wf", wall_seconds=10, leaves=leaves,
        timed_events=[
            (0, "leaf_dispatched", s1),
            (0, "leaf_dispatched", s2),
            (6, "leaf_completed", {**s1, "elapsed_seconds": 6.0}),
            (6, "leaf_completed", {**s2, "elapsed_seconds": 6.0}),
            (8, "leaf_dispatched", s3),
            (7, "leaf_completed", {**s3, "elapsed_seconds": 1.0}),  # reversed timestamp!
        ],
    )

    # Run 4b/4c/4d (P2-1): Intervals outside [run_start_us, run_end_us] MUST withhold ALL exact totals (zero negative tolerance)!
    rid_after_end = _seed_timed_run(
        state, 11, workflow="oob-after-wf", wall_seconds=10, leaves=leaves,
        timed_events=[
            (12, "leaf_dispatched", {"node": _WRITER, "agent_run_id": "oob1", "round": 1, "used_custom_runner": True}),
            (15, "leaf_completed", {"node": _WRITER, "agent_run_id": "oob1", "round": 1, "elapsed_seconds": 3.0}),
        ],
    )
    rid_subms_over = _seed_timed_run(
        state, 12, workflow="oob-subms-wf", wall_seconds=10, leaves=leaves,
        timed_events=[
            (0, "leaf_dispatched", {"node": _WRITER, "agent_run_id": "oob2", "round": 1, "used_custom_runner": True}),
            (10.0005, "leaf_completed", {"node": _WRITER, "agent_run_id": "oob2", "round": 1, "elapsed_seconds": 10.0005}),
        ],
    )
    rid_exceeds_wall = _seed_timed_run(
        state, 13, workflow="oob-12s-wf", wall_seconds=10, leaves=leaves,
        timed_events=[
            (0, "leaf_dispatched", {"node": _WRITER, "agent_run_id": "oob3", "round": 1, "used_custom_runner": True}),
            (12, "leaf_completed", {"node": _WRITER, "agent_run_id": "oob3", "round": 1, "elapsed_seconds": 12.0}),
        ],
    )

    # Run 5 (P2-1): Missing elapsed_seconds on sibling attempt -> MUST withhold exact active_agent_s & harness_overhead_s!
    m1 = {"node": _WRITER, "agent_run_id": "m1", "round": 1, "used_custom_runner": True}
    m2 = {"node": _REVIEW, "agent_run_id": "m2", "round": 1, "used_custom_runner": True}
    rid_missing_sibling = _seed_timed_run(
        state, 5, workflow="missing-sib-wf", wall_seconds=10, leaves=leaves,
        timed_events=[
            (0, "leaf_dispatched", m1),
            (2, "leaf_completed", {**m1, "elapsed_seconds": 2.0}),
            (2, "leaf_dispatched", m2),
            (9, "leaf_completed", m2),  # missing elapsed_seconds!
        ],
    )

    # Run 6 (P2-3): Mismatched measurement IDs & conflicting shared fields MUST stay unresolved -> None!
    rid_mismatch = _seed_timed_run(
        state, 6, workflow="mismatch-wf", wall_seconds=10, leaves=leaves,
        timed_events=[
            (0, "leaf_dispatched", {"node": _WRITER, "agent_run_id": "mm1", "round": 1, "used_custom_runner": True}),
            (3, "measurement_reserved", {"op_id": "meas-A"}),
            (8, "measurement_settled", {"op_id": "meas-B"}),
            (9, "leaf_completed", {"node": _WRITER, "agent_run_id": "mm1", "round": 1, "used_custom_runner": True, "elapsed_seconds": 9.0}),
        ],
    )
    # Conflict case A: different op_id sharing identical request_sha256
    rid_conflict_op = _seed_timed_run(
        state, 14, workflow="conflict-op-wf", wall_seconds=10, leaves=leaves,
        timed_events=[
            (0, "leaf_dispatched", {"node": _WRITER, "agent_run_id": "cf1", "round": 1, "used_custom_runner": True}),
            (2, "measurement_reserved", {"op_id": "meas-A", "request_sha256": "a" * 64}),
            (8, "measurement_settled", {"op_id": "meas-B", "request_sha256": "a" * 64}),
            (9, "leaf_completed", {"node": _WRITER, "agent_run_id": "cf1", "round": 1, "used_custom_runner": True, "elapsed_seconds": 9.0}),
        ],
    )
    # Conflict case B: matching op_id with conflicting request_sha256
    rid_conflict_sha = _seed_timed_run(
        state, 15, workflow="conflict-sha-wf", wall_seconds=10, leaves=leaves,
        timed_events=[
            (0, "leaf_dispatched", {"node": _WRITER, "agent_run_id": "cf2", "round": 1, "used_custom_runner": True}),
            (2, "measurement_reserved", {"op_id": "meas-A", "request_sha256": "a" * 64}),
            (8, "measurement_settled", {"op_id": "meas-A", "request_sha256": "b" * 64}),
            (9, "leaf_completed", {"node": _WRITER, "agent_run_id": "cf2", "round": 1, "used_custom_runner": True, "elapsed_seconds": 9.0}),
        ],
    )

    # Run 7 (P2-2): Budget counter `execution_elapsed_seconds` without attempt events MUST NOT be labeled active_agent_s!
    rid_budget_only = _seed_timed_run(
        state, 7, workflow="budget-only-wf", wall_seconds=10, leaves=leaves, execution_elapsed_seconds=5.0,
    )

    # Run 8 (Zero completed runs): ratios must be None without ZeroDivisionError.
    rid_zero_comp = _seed_timed_run(
        state, 8, status="failed", workflow="zero-completed-wf", wall_seconds=30, leaves=leaves,
        timed_events=[
            (0, "leaf_dispatched", {"node": _WRITER, "agent_run_id": "z1", "round": 1, "used_custom_runner": True}),
            (5, "leaf_failed", {"node": _WRITER, "agent_run_id": "z1", "round": 1, "used_custom_runner": True, "elapsed_seconds": 5.0}),
        ],
    )

    from ergora.storage.artifact_query import MAX_OUTPUT_BYTES

    tv = trajectory_view(state)
    assert len(canonical_json_bytes(tv)) < MAX_OUTPUT_BYTES
    assert tv["window_coverage"]["matched_runs"] == 14
    assert tv["window_coverage"]["returned_runs"] == len(tv["trajectories"])
    assert tv["window_coverage"]["truncated"] == (len(tv["trajectories"]) < 14)

    all_rids = (
        rid_nested, rid_parallel, rid_tool, rid_agent_tool_overlap,
        rid_skewed, rid_after_end, rid_subms_over, rid_exceeds_wall,
        rid_missing_sibling, rid_mismatch, rid_conflict_op, rid_conflict_sha,
        rid_budget_only, rid_zero_comp,
    )
    rows = {rid: run_trajectory(state, rid)["trajectory"] for rid in all_rids}
    assert rows[rid_nested]["wall_s"] == 10.0
    assert rows[rid_nested]["active_agent_s"] == 4.0
    assert rows[rid_nested]["active_tool_s"] == 0.0
    assert rows[rid_nested]["external_wait_s"] == 4.0
    assert rows[rid_nested]["harness_overhead_s"] == 2.0

    assert rows[rid_parallel]["wall_s"] == 20.0
    assert rows[rid_parallel]["active_agent_s"] == 16.0
    assert rows[rid_parallel]["active_tool_s"] == 0.0
    assert rows[rid_parallel]["external_wait_s"] == 0.0
    assert rows[rid_parallel]["harness_overhead_s"] == 4.0

    assert rows[rid_tool]["active_agent_s"] == 0.0
    assert rows[rid_tool]["active_tool_s"] == 8.0
    assert rows[rid_tool]["active_overlap_s"] == 0.0
    assert rows[rid_tool]["external_wait_s"] == 0.0
    assert rows[rid_tool]["harness_overhead_s"] == 2.0

    # P1-3 conservation: concurrent agent + tool strictly conserves wall_s without double-counting!
    ov = rows[rid_agent_tool_overlap]
    assert ov["wall_s"] == 10.0
    assert ov["active_agent_s"] == 6.0
    assert ov["active_tool_s"] == 0.0
    assert ov["active_overlap_s"] == 3.0
    assert ov["external_wait_s"] == 0.0
    assert ov["harness_overhead_s"] == 4.0
    assert ov["active_agent_s"] + ov["active_tool_s"] + ov["external_wait_s"] + ov["harness_overhead_s"] == ov["wall_s"]

    assert rows[rid_skewed]["active_agent_s"] is None
    assert rows[rid_skewed]["harness_overhead_s"] is None

    for oob_rid in (rid_after_end, rid_subms_over, rid_exceeds_wall):
        for field_name in ("active_agent_s", "active_tool_s", "external_wait_s", "harness_overhead_s"):
            assert rows[oob_rid][field_name] is None, (oob_rid, field_name)

    assert rows[rid_missing_sibling]["active_agent_s"] is None
    assert rows[rid_missing_sibling]["harness_overhead_s"] is None

    for bad_wait_rid in (rid_mismatch, rid_conflict_op, rid_conflict_sha):
        assert rows[bad_wait_rid]["external_wait_s"] is None
        assert rows[bad_wait_rid]["active_agent_s"] is None
        assert rows[bad_wait_rid]["harness_overhead_s"] is None

    assert rows[rid_budget_only]["active_agent_s"] is None
    assert rows[rid_budget_only]["active_tool_s"] is None
    assert rows[rid_budget_only]["external_wait_s"] is None
    assert rows[rid_budget_only]["harness_overhead_s"] is None

    assert rows[rid_zero_comp]["active_agent_s"] == 5.0

    buckets = {b["workflow_id"]: b for b in bucketed_telemetry(state)["buckets"]}
    for oob_wf in ("oob-after-wf", "oob-subms-wf", "oob-12s-wf"):
        assert buckets[oob_wf]["outcome_normalized"]["active_agent_s_per_completed_run"] is None
    decomp = buckets["decomp-wf"]
    assert decomp["wall_s"] == {"samples": 2, "median": 15.0, "p95": 20.0}
    assert decomp["active_agent_s"] == {"samples": 2, "total": 20.0, "median": 10.0, "p95": 16.0}
    assert decomp["active_tool_s"] == {"samples": 2, "total": 0.0, "median": 0.0, "p95": 0.0}
    assert decomp["external_wait_s"] == {"samples": 2, "total": 4.0, "median": 2.0, "p95": 4.0}
    assert decomp["harness_overhead_s"] == {"samples": 2, "total": 6.0, "median": 3.0, "p95": 4.0}
    assert decomp["outcome_normalized"] == {
        "denominator": "completed_runs",
        "completed_runs": 2,
        "active_agent_s_per_completed_run": 10.0,
        "uncached_tokens_per_completed_run": None,
        "failure_retries_per_completed_run": 0.0,
    }

    zero_b = buckets["zero-completed-wf"]
    assert zero_b["completed"] == 0
    assert zero_b["outcome_normalized"] == {
        "denominator": "completed_runs",
        "completed_runs": 0,
        "active_agent_s_per_completed_run": None,
        "uncached_tokens_per_completed_run": None,
        "failure_retries_per_completed_run": None,
    }

    # P2-4: Partial uncached token count across 2 agent attempts (1 metered=20, 1 missing receipt) ->
    # partial run total is preserved, but `uncached_tokens_per_completed_run` MUST be None!
    rid_partial_tok = _seed_timed_run(
        state, 9, workflow="partial-tok-wf", wall_seconds=10, leaves=leaves,
        timed_events=[
            (0, "leaf_dispatched", {"node": _WRITER, "agent_run_id": "pt1", "round": 1}),
            (4, "leaf_completed", {"node": _WRITER, "agent_run_id": "pt1", "round": 1, "elapsed_seconds": 4.0}),
            (4, "leaf_dispatched", {"node": _REVIEW, "agent_run_id": "pt2", "round": 1}),
            (8, "leaf_completed", {"node": _REVIEW, "agent_run_id": "pt2", "round": 1, "elapsed_seconds": 4.0}),
        ],
    )

    def fake_attempt(st, snap, dispatch, leaf, meters, errors):
        if dispatch["agent_run_id"] == "pt1":
            meters["uncached_input_tokens"] = 20
            meters["total_input_tokens"] = 20
            meters["input_tokens"] = 20
            return {"input": {"available": True}, "telemetry": {"available": True}, "stage_timing": {"available": True}}
        raise ValueError("missing receipt for pt2")

    monkeypatch.setattr(rsi_observability, "_attempt", fake_attempt)
    pt_row = next(r for r in trajectory_view(state, workflow="partial-tok-wf")["trajectories"] if r["run_id"] == rid_partial_tok)
    assert pt_row["tokens"]["uncached_input_tokens"] == 20
    assert pt_row["token_coverage"]["uncached_input_tokens"] == {
        "observed_attempts": 1,
        "applicable_attempts": 2,
        "complete": False,
    }
    pt_bucket, = bucketed_telemetry(state, workflow="partial-tok-wf")["buckets"]
    assert pt_bucket["tokens"]["uncached_input_tokens"] == 20
    assert pt_bucket["outcome_normalized"]["uncached_tokens_per_completed_run"] is None


def test_zero_duration_attempts_respect_run_window_placement(tmp_path):
    state = State(tmp_path / "state-zero")
    leaves = [
        {"path": _WRITER, "role": "implementer"},
        {"path": "root/job", "capability": "job.local"},
    ]
    rid_zero_after = _seed_timed_run(
        state, 1, workflow="oob-zero-after-wf", wall_seconds=10, leaves=leaves,
        timed_events=[
            (1, "leaf_dispatched", {"node": _WRITER, "agent_run_id": "za1", "round": 1, "used_custom_runner": True}),
            (7, "leaf_completed", {"node": _WRITER, "agent_run_id": "za1", "round": 1, "elapsed_seconds": 6.0}),
            (10.000001, "leaf_dispatched", {"node": "root/job", "agent_run_id": "za2", "round": 1, "used_custom_runner": True}),
            (10.000001, "leaf_completed", {"node": "root/job", "agent_run_id": "za2", "round": 1, "elapsed_seconds": 0.0}),
        ],
    )
    rid_zero_before = _seed_timed_run(
        state, 2, workflow="oob-zero-before-wf", wall_seconds=10, leaves=leaves,
        timed_events=[
            (-0.000001, "leaf_dispatched", {"node": "root/job", "agent_run_id": "zb1", "round": 1, "used_custom_runner": True}),
            (-0.000001, "leaf_completed", {"node": "root/job", "agent_run_id": "zb1", "round": 1, "elapsed_seconds": 0.0}),
            (1, "leaf_dispatched", {"node": _WRITER, "agent_run_id": "zb2", "round": 1, "used_custom_runner": True}),
            (7, "leaf_completed", {"node": _WRITER, "agent_run_id": "zb2", "round": 1, "elapsed_seconds": 6.0}),
        ],
    )
    rid_zero_inside = _seed_timed_run(
        state, 3, workflow="ok-zero-inside-wf", wall_seconds=10, leaves=leaves,
        timed_events=[
            (1, "leaf_dispatched", {"node": _WRITER, "agent_run_id": "zi1", "round": 1, "used_custom_runner": True}),
            (5, "leaf_dispatched", {"node": "root/job", "agent_run_id": "zi2", "round": 1, "used_custom_runner": True}),
            (5, "leaf_completed", {"node": "root/job", "agent_run_id": "zi2", "round": 1, "elapsed_seconds": 0.0}),
            (7, "leaf_completed", {"node": _WRITER, "agent_run_id": "zi1", "round": 1, "elapsed_seconds": 6.0}),
        ],
    )
    rows = {r["run_id"]: r for r in trajectory_view(state)["trajectories"]}
    for oob_rid in (rid_zero_after, rid_zero_before):
        for field_name in ("active_agent_s", "active_tool_s", "external_wait_s", "harness_overhead_s"):
            assert rows[oob_rid][field_name] is None, (oob_rid, field_name)
    assert rows[rid_zero_inside]["active_agent_s"] == 6.0
    assert rows[rid_zero_inside]["active_tool_s"] == 0.0
    assert rows[rid_zero_inside]["external_wait_s"] == 0.0
    assert rows[rid_zero_inside]["harness_overhead_s"] == 4.0

    buckets = {b["workflow_id"]: b for b in bucketed_telemetry(state)["buckets"]}
    for oob_wf in ("oob-zero-after-wf", "oob-zero-before-wf"):
        assert buckets[oob_wf]["outcome_normalized"]["active_agent_s_per_completed_run"] is None
    assert buckets["ok-zero-inside-wf"]["outcome_normalized"]["active_agent_s_per_completed_run"] == 6.0


def test_wave1_restored_token_fields_and_cache_rate_missingness(tmp_path):
    """Restored output/reasoning/normalized totals stay exact; missing cache counters stay None."""
    from ergora.agents.backend_adapters.base import ProviderMetrics, TokenUsage
    from ergora.operations import surface_telemetry

    codex_norm = ProviderMetrics(
        "gpt-5.4",
        TokenUsage(input_tokens=1000, cached_input_tokens=800, output_tokens=120, cache_included_in_input=True),
        total_tokens=1120,
        reasoning_tokens=90,
    ).normalized_tokens()
    agy_norm = ProviderMetrics(
        "gemini-4-neon",
        TokenUsage(input_tokens=100, cached_input_tokens=600, output_tokens=50, cache_included_in_input=False),
        total_tokens=150,
        cache_write_tokens=0,
        total_excludes_cache=True,
    ).normalized_tokens()
    pi_incomplete_norm = ProviderMetrics(
        "pi-model",
        TokenUsage(input_tokens=200, cached_input_tokens=50, output_tokens=20, cache_included_in_input=False),
        total_tokens=270,
        cache_tokens_incomplete=True,
    ).normalized_tokens()
    zero_read_norm = ProviderMetrics(
        "gpt-5.4",
        TokenUsage(input_tokens=500, cached_input_tokens=0, output_tokens=40, cache_included_in_input=True),
        total_tokens=540,
    ).normalized_tokens()

    codex_u = rsi_observability._normalized_usage({"normalized_tokens": codex_norm})
    agy_u = rsi_observability._normalized_usage({"normalized_tokens": agy_norm})
    pi_u = rsi_observability._normalized_usage({"normalized_tokens": pi_incomplete_norm})
    zero_u = rsi_observability._normalized_usage({"normalized_tokens": zero_read_norm})

    assert codex_u["reasoning_tokens"] == 90
    assert codex_u["visible_output_tokens"] == 30
    assert codex_u["total_tokens"] == 1120
    assert codex_u["normalized_total"] == 1120
    assert agy_u["total_input_tokens"] == 700
    assert agy_u["total_tokens"] == 150
    assert agy_u["normalized_total"] == 750
    assert "total_input_tokens" not in pi_u
    assert pi_u["cached_input_tokens"] == 50

    # Mixed observations: Pi incomplete row and incompatible row are excluded without coercing to 0.0.
    summary = surface_telemetry.cache_token_summary([
        {"total_input_tokens": 500, "cached_input_tokens": 400, "cache_write_tokens": None},
        {"total_input_tokens": 500, "cached_input_tokens": 84, "cache_write_tokens": None},
        pi_u,
        {"total_input_tokens": 100, "cached_input_tokens": 150, "cache_write_tokens": None},
        zero_u,
    ])
    assert summary["cache_hit_rate"] == {
        "rate": round(484 / 1500, 6),
        "numerator_tokens": 484,
        "denominator_tokens": 1500,
        "observed_attempts": 3,
        "eligible_attempts": 3,
        "applicable_attempts": 5,
        "complete": False,
        "zero_read_observations": 1,
    }
    assert summary["cache_write_rate"] == {
        "rate": None,
        "numerator_tokens": None,
        "denominator_tokens": None,
        "observed_attempts": 0,
        "eligible_attempts": 0,
        "applicable_attempts": 5,
        "complete": False,
    }

    # Weighted hit rate uses unequal denominators (unweighted mean = 0.34 != weighted 484/1000 = 0.484).
    weighted = surface_telemetry.cache_token_summary([
        {"total_input_tokens": 200, "cached_input_tokens": 20},
        {"total_input_tokens": 800, "cached_input_tokens": 464},
    ])
    assert weighted["cache_hit_rate"]["rate"] == 0.484
    high = surface_telemetry.cache_token_summary([agy_u])
    assert high["cache_hit_rate"]["rate"] == round(600 / 700, 6)
    assert high["cache_hit_rate"]["complete"] is True
    assert high["cache_write_rate"]["rate"] == 0.0
    assert high["cache_write_rate"]["complete"] is True

    # Zero denominator, read+write > total_input (individually valid), bool and negative counters are excluded safely.
    edge_summary = surface_telemetry.cache_token_summary([
        {"total_input_tokens": 0, "cached_input_tokens": 0, "cache_write_tokens": 0},
        {"total_input_tokens": 100, "cached_input_tokens": 60, "cache_write_tokens": 50},
        {"total_input_tokens": True, "cached_input_tokens": 1, "cache_write_tokens": 0},
        {"total_input_tokens": -10, "cached_input_tokens": 0, "cache_write_tokens": 0},
    ])
    assert edge_summary["cache_hit_rate"] == {
        "rate": None,
        "numerator_tokens": None,
        "denominator_tokens": None,
        "observed_attempts": 1,
        "eligible_attempts": 0,
        "applicable_attempts": 4,
        "complete": False,
        "zero_read_observations": 0,
    }
    assert edge_summary["cache_write_rate"] == {
        "rate": None,
        "numerator_tokens": None,
        "denominator_tokens": None,
        "observed_attempts": 1,
        "eligible_attempts": 0,
        "applicable_attempts": 4,
        "complete": False,
    }

    # SurfaceFold node summary exposes all 10 explicit token fields and cache_metrics parity.
    expected_token_keys = {
        "input_tokens",
        "total_input_tokens",
        "uncached_input_tokens",
        "cached_input_tokens",
        "cache_write_tokens",
        "output_tokens",
        "visible_output_tokens",
        "reasoning_tokens",
        "total_tokens",
        "normalized_total",
    }
    fold = surface_telemetry.SurfaceFold()
    node = fold._node("wf", "1", _WRITER, "implementer", "autopilot")
    for obs in (codex_u, agy_u, zero_u):
        for key in surface_telemetry.TOKEN_FIELDS:
            node.tokens[key].append(obs.get(key))
    node_summary, = fold.summarize()["nodes"]
    assert set(node_summary["tokens"]) == expected_token_keys
    assert node_summary["tokens"]["reasoning_tokens"] == 90
    assert node_summary["tokens"]["visible_output_tokens"] == 30
    assert node_summary["tokens"]["total_tokens"] == 1810
    assert node_summary["tokens"]["normalized_total"] == 2410
    assert node_summary["cache_metrics"]["cache_hit_rate"] == {
        "rate": round(1400 / 2200, 6),
        "numerator_tokens": 1400,
        "denominator_tokens": 2200,
        "observed_attempts": 3,
        "eligible_attempts": 3,
        "applicable_attempts": 3,
        "complete": True,
        "zero_read_observations": 1,
    }
    assert node_summary["cache_metrics"]["cache_write_rate"] == {
        "rate": 0.0,
        "numerator_tokens": 0,
        "denominator_tokens": 700,
        "observed_attempts": 1,
        "eligible_attempts": 1,
        "applicable_attempts": 3,
        "complete": False,
    }
    # Legacy fallbacks: inclusive retains total_tokens fallback; exclusive without cache_write does NOT fabricate denominator; bools rejected.
    legacy = rsi_observability._normalized_usage({
        "usage": {"input_tokens": 100, "cached_input_tokens": 25, "output_tokens": 10, "cache_included_in_input": True},
        "total_tokens": 110,
    })
    assert legacy == {
        "input_tokens": 100,
        "total_input_tokens": 100,
        "uncached_input_tokens": 75,
        "cached_input_tokens": 25,
        "output_tokens": 10,
        "total_tokens": 110,
    }
    legacy_excl_missing_write = rsi_observability._normalized_usage({
        "usage": {"input_tokens": 3, "cached_input_tokens": 21, "output_tokens": 2, "cache_included_in_input": False},
    })
    assert "total_input_tokens" not in legacy_excl_missing_write
    assert legacy_excl_missing_write == {
        "uncached_input_tokens": 3,
        "cached_input_tokens": 21,
        "output_tokens": 2,
    }
    legacy_excl_complete = rsi_observability._normalized_usage({
        "usage": {"input_tokens": 3, "cached_input_tokens": 21, "output_tokens": 2, "cache_included_in_input": False},
        "normalized_tokens": {"cache_write_tokens": 6},
    })
    assert legacy_excl_complete["total_input_tokens"] == 30
    legacy_bool = rsi_observability._normalized_usage({
        "usage": {"input_tokens": True, "cached_input_tokens": 2, "output_tokens": False, "cache_included_in_input": False},
    })
    assert legacy_bool == {"cached_input_tokens": 2}


def test_wave1_standalone_coverage_capability_exclusion_and_complete_parity(tmp_path, monkeypatch):
    """Verify standalone missing-telemetry coverage, capability-leaf exclusion, and uniform complete semantics."""
    from ergora.agents import run_inspection
    from ergora.operations import surface_telemetry

    state = State(tmp_path / "state")
    # 1. Standalone ingestion path: 2 standalone attempts on same node (1 metered, 1 missing telemetry) -> 1/2 complete=False.
    base_doc = {
        "kind": "composition-agent-run",
        "project": "demo",
        "role": "implementer",
        "status": "succeeded",
        "input_request": {"root": {"id": "standalone-wf", "version": "1.0.0"}, "instance": "root/worker"},
        "started": "2026-03-01T00:00:00+00:00",
        "finished": "2026-03-01T00:00:10+00:00",
    }
    with state.transaction() as db:
        db.execute(
            "INSERT INTO agent_runs (id, project, document) VALUES (?, ?, ?)",
            ("sa-1", "demo", json.dumps({**base_doc, "id": "sa-1"})),
        )
        db.execute(
            "INSERT INTO agent_runs (id, project, document) VALUES (?, ?, ?)",
            ("sa-2", "demo", json.dumps({**base_doc, "id": "sa-2", "status": "failed"})),
        )

    def fake_inspect(_reader, _owner, aid):
        if aid == "sa-1":
            return {
                "input": {"available": True},
                "telemetry": {
                    "available": True,
                    "source": "codex",
                    "normalized_tokens": {
                        "total_input_tokens": 1000,
                        "uncached_input_tokens": 200,
                        "cache_read_tokens": 800,
                        "cache_write_tokens": None,
                        "output_tokens": 40,
                        "visible_output_tokens": 10,
                        "reasoning_tokens": 30,
                        "total_tokens": 1040,
                        "normalized_total": 1040,
                    },
                },
            }
        return {"input": {"available": True}, "telemetry": {"available": False}}

    monkeypatch.setattr(run_inspection, "inspect_run", fake_inspect)
    fold = surface_telemetry.SurfaceFold()
    fold.observe_standalone_runs(state, project="demo")
    standalone_node, = fold.summarize()["nodes"]
    assert standalone_node["dispatched_attempts"] == 2
    assert standalone_node["tokens"]["reasoning_tokens"] == 30
    assert standalone_node["tokens"]["visible_output_tokens"] == 10
    assert standalone_node["cache_metrics"]["cache_hit_rate"] == {
        "rate": 0.8,
        "numerator_tokens": 800,
        "denominator_tokens": 1000,
        "observed_attempts": 1,
        "eligible_attempts": 1,
        "applicable_attempts": 2,
        "complete": False,
        "zero_read_observations": 0,
    }

    # 2. Autopilot capability exclusion + non-token incomplete attempt parity + known-backend unavailable sibling.
    leaves = [
        {"path": _WRITER, "role": "implementer"},
        {"path": _REVIEW, "role": "reviewer"},
        {"path": "root/job", "capability": "job.local"},
    ]
    rid_non_token_inc = _seed_timed_run(
        state, 20, workflow="parity-wf", wall_seconds=10, leaves=leaves,
        timed_events=[
            (0, "leaf_dispatched", {"node": _WRITER, "agent_run_id": "nt-1", "round": 1}),
            (4, "leaf_completed", {"node": _WRITER, "agent_run_id": "nt-1", "round": 1, "elapsed_seconds": 4.0}),
            (4, "leaf_dispatched", {"node": "root/job", "agent_run_id": "cap-1", "round": 1}),
            (6, "leaf_completed", {"node": "root/job", "agent_run_id": "cap-1", "round": 1, "elapsed_seconds": 2.0}),
        ],
    )
    rid_known_unavail = _seed_timed_run(
        state, 21, workflow="unavail-wf", wall_seconds=10, leaves=leaves,
        timed_events=[
            (0, "leaf_dispatched", {"node": _WRITER, "agent_run_id": "ku-1", "round": 1}),
            (4, "leaf_completed", {"node": _WRITER, "agent_run_id": "ku-1", "round": 1, "elapsed_seconds": 4.0}),
            (4, "leaf_dispatched", {"node": _REVIEW, "agent_run_id": "ku-2", "round": 1}),
            (8, "leaf_completed", {"node": _REVIEW, "agent_run_id": "ku-2", "round": 1, "elapsed_seconds": 4.0}),
        ],
    )

    def fake_attempt(st, snap, dispatch, leaf, meters, errors):
        aid = dispatch["agent_run_id"]
        if aid in ("nt-1", "ku-1"):
            meters.update({
                "input_tokens": 1000,
                "total_input_tokens": 1000,
                "uncached_input_tokens": 200,
                "cached_input_tokens": 800,
                "output_tokens": 50,
                "total_tokens": 1050,
                "normalized_total": 1050,
            })
            if aid == "nt-1":
                meters["incomplete"] = 1  # Non-token incompleteness (e.g. missing stage_timing).
            return {
                "input": {"available": True},
                "stage_timing": {"available": aid != "nt-1"},
                "telemetry": {"available": True, "source": "codex", "observed_model_id": "gpt-5.4"},
            }
        # ku-2: known backend with unavailable telemetry (e.g. normalization_error).
        meters["incomplete"] = 1
        return {
            "input": {"available": True},
            "stage_timing": {"available": True},
            "telemetry": {"available": False, "source": "codex"},
        }

    monkeypatch.setattr(rsi_observability, "_attempt", fake_attempt)
    parity_report = bucketed_telemetry(state, workflow="parity-wf")
    parity_bucket, = parity_report["buckets"]
    parity_single = run_trajectory(state, rid_non_token_inc)["trajectory"]
    # Consistent complete=True across run, bucket, by_backend_model, and autopilot node when token telemetry is complete.
    assert parity_single["cache_metrics"]["cache_hit_rate"]["complete"] is True
    assert parity_bucket["cache_metrics"]["cache_hit_rate"]["complete"] is True
    assert parity_single["by_backend_model"][0]["cache_metrics"]["cache_hit_rate"]["complete"] is True
    assert parity_bucket["by_backend_model"][0]["cache_metrics"]["cache_hit_rate"]["complete"] is True
    nodes_by_path = {n["node"]: n for n in parity_report["surfaces"]["nodes"]}
    assert nodes_by_path[_WRITER]["cache_metrics"]["cache_hit_rate"]["complete"] is True
    assert nodes_by_path["root/job"]["cache_metrics"]["cache_hit_rate"]["applicable_attempts"] == 0

    # Known-backend unavailable attempt stays attributed and marks same-backend model slices incomplete.
    unavail_bucket, = bucketed_telemetry(state, workflow="unavail-wf")["buckets"]
    assert unavail_bucket["cache_metrics"]["cache_hit_rate"]["complete"] is False
    assert unavail_bucket["cache_metrics"]["cache_hit_rate"]["applicable_attempts"] == 2
    assert len(unavail_bucket["by_backend_model"]) == 2
    assert sum(item["attempts"] for item in unavail_bucket["by_backend_model"]) == 2
    assert all(item["cache_metrics"]["cache_hit_rate"]["complete"] is False for item in unavail_bucket["by_backend_model"])
    assert unavail_bucket["by_backend_model"][1]["cache_metrics"]["cache_hit_rate"]["eligible_attempts"] == 0
    assert run_trajectory(state, rid_known_unavail)["trajectory"]["cache_metrics"]["cache_hit_rate"]["complete"] is False


def test_by_backend_model_falls_back_to_binding_model_when_observed_model_id_is_absent(tmp_path, monkeypatch):
    state = State(tmp_path / "state")
    rid = _seed_timed_run(
        state,
        92,
        workflow="codex-model-wf",
        timed_events=[
            (0, "leaf_dispatched", {"node": _WRITER, "agent_run_id": "cm-1", "round": 1}),
            (5, "leaf_completed", {"node": _WRITER, "agent_run_id": "cm-1", "round": 1, "elapsed_seconds": 5.0}),
        ],
    )

    def fake_attempt(st, snap, dispatch, leaf, meters, errors):
        meters.update({
            "input_tokens": 1000,
            "total_input_tokens": 1000,
            "uncached_input_tokens": 100,
            "cached_input_tokens": 900,
            "output_tokens": 50,
            "total_tokens": 1050,
            "normalized_total": 1050,
        })
        return {
            "input": {"available": True},
            "stage_timing": {"available": True},
            "run": {"binding": {"tool": "codex", "model": "gpt-6.3-astra"}},
            "telemetry": {"available": True, "source": "codex", "observed_model_id": None},
        }

    monkeypatch.setattr(rsi_observability, "_attempt", fake_attempt)
    bucket, = bucketed_telemetry(state, workflow="codex-model-wf")["buckets"]
    entry, = bucket["by_backend_model"]
    assert entry["backend"] == "codex"
    assert entry["model"] == "gpt-6.3-astra"
    assert entry["cache_metrics"]["cache_hit_rate"]["complete"] is True
    single = run_trajectory(state, rid)["trajectory"]
    assert single["by_backend_model"][0]["model"] == "gpt-6.3-astra"
