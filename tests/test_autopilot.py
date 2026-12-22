"""Autopilot scheduling, lifecycle, native execution and recovery."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fixtures import autopilot_support as persistence
from fixtures.autopilot_support import (
    CLEAN_REVIEW,
    CORRECTNESS,
    DEMO_BASELINE_SHA,
    DEMO_FLOW_MAP_RESPONSE,
    DEMO_SOURCE_SHA,
    REPORT_RESPONSE,
    REVIEW_CONFIG,
    RUN_FORMAT,
    install_asymmetric_dag_workflow,
    install_flow_workflow,
    install_reader,
    install_training_dag,
    prepare_review_inputs,
    record_native_failure,
    report_success,
    write_stub_cli,
)
from fixtures.autopilot_support import make_project as _make_project
from fixtures.workflow_support import (
    definition as workflow_definition,
)
from fixtures.workflow_support import (
    write_bundle,
)

import ergora.agents.runs as agent_runs
import ergora.definitions.workflows as workflow_definitions
from ergora._paths import IMPORT_ROOT
from ergora.agents import run_inspection
from ergora.autopilot import supervisor
from ergora.autopilot.attempts import _agent_receipts, _outcomes, _routing
from ergora.autopilot.coordination import _scheduler, engine
from ergora.autopilot.dispatch import _dispatch, _invocation
from ergora.autopilot.inputs import _admission
from ergora.autopilot.policy import _control_flow, _types, profiles
from ergora.autopilot.prompts import _capacity, _task_context, _tasks, _tickets
from ergora.autopilot.settlement import _progression
from ergora.autopilot.state import _events, _store
from ergora.configuration import projects
from ergora.evidence import mcp_cleanup
from ergora.interfaces import cli
from ergora.interfaces.terminal import autopilot_cli
from ergora.interfaces.tui import _tui_progress, tui
from ergora.runtime import landlock
from ergora.storage.state import State

pytestmark = pytest.mark.usefixtures("supported_headless_preflight")


class _ManualClock:
    def __init__(self):
        self.epoch = 1_700_000_000.0

    def __call__(self) -> float:
        return self.epoch


@pytest.mark.parametrize("midflight", [False, True])
def test_pause_run_honors_both_sides_of_a_leaf(tmp_path: Path, midflight: bool):
    state, _ = _make_project(tmp_path)
    workflow = install_training_dag(state, tmp_path)
    run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj", "workflow": workflow, "goal": "Pause before and after one leaf",
            "checkpoints": {"flow/map": {"mode": "human", "when": "before" if midflight else "after"}},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    rid = run["run_id"]
    if not midflight:
        engine.pause_run(state, rid)
    waiting = engine.advance_run(state, rid)
    card = waiting["pending_decision"]
    assert (card["node"], card["phase"]) == ("root/flow/map", "before")
    calls = []

    def runner(req):
        calls.append(req["leaf"]["path"])
        if midflight:
            engine.pause_run(state, rid)
        return {"status": "succeeded", "result": {"summary": "done", "verdict": "approve"}}

    paused = engine.decide_run(
        state, rid, "approve", engine.DecisionOptions(expected_decision_id=card["decision_id"], leaf_runner=runner),
    )
    assert calls == ["root/flow/map"]
    assert paused["checkpoints"][card["node"]] == {"mode": "human", "when": "both"}
    assert paused["pending_decision"]["node"] == card["node"]
    assert paused["pending_decision"]["phase"] == "after"
    assert paused["pending_decision"]["decision_id"] != card["decision_id"]


def test_mid_dag_checkpoint_pause_resume_runtime_edit_duplicate_stop_and_expiry(tmp_path: Path):
    state, _ = _make_project(tmp_path)
    install_training_dag(state, tmp_path / "workflows")
    wf = install_training_dag(state, tmp_path, require_flow_map=False)
    fake_clock = _ManualClock()

    executed: list[str] = []

    def fake_runner(req: dict[str, Any]) -> dict[str, Any]:
        executed.append(f"r{req['round']}:{req['leaf']['short_path']}")
        return {
            "id": f"run-{len(executed)}",
            "status": "succeeded",
            "result": {"summary": f"ok {req['leaf']['short_path']}", "verdict": "approve"},
        }

    # Start with a mid-DAG checkpoint AFTER analysis/profile (default leaves stay automatic)
    run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": wf,
            "goal": "Validate mid-DAG checkpoints",
            "auto_accept": True,
            "budget": {"wall_seconds": 300, "checkpoint_ttl_seconds": 60},
            "checkpoints": {"analysis/profile": {"mode": "human", "when": "after"}},
        },
        options=engine.StartOptions(leaf_runner=fake_runner, clock=fake_clock),
    )
    assert run["status"] == "awaiting_decision"
    assert run["pending_decision"]["short_node"] == "analysis/profile"
    assert run["pending_decision"]["phase"] == "after"
    first_decision_id = run["pending_decision"]["decision_id"]

    # Dynamically add a checkpoint on upcoming node `kernel/assess` AND an already-completed node `flow/map`
    updated = engine.set_checkpoint(
        state,
        run["run_id"],
        "kernel/assess",
        mode="human",
        options=engine.CheckpointOptions(when="before", clock=fake_clock),
    )
    assert updated["checkpoint_changes"][-1]["run_id"] == run["run_id"]
    assert updated["checkpoint_changes"][-1]["manifest_digest"] == run["manifest_digest"]
    assert updated["checkpoint_changes"][-1]["applies_to"] == "current_round"

    updated2 = engine.set_checkpoint(
        state,
        run["run_id"],
        "flow/map",
        mode="human",
        options=engine.CheckpointOptions(when="before", clock=fake_clock),
    )
    assert updated2["checkpoint_changes"][-1]["applies_to"] == "next_round"

    # Wrong decision_id is rejected before mutating state
    with pytest.raises(ValueError, match="Stale or duplicate decision_id"):
        engine.decide_run(
            state,
            run["run_id"],
            "approve",
            engine.DecisionOptions(expected_decision_id="0000000000000000", leaf_runner=fake_runner, clock=fake_clock),
        )

    # Approve analysis/profile -> advances automatically through analysis/design and pauses BEFORE kernel/assess (same run_id!)
    resumed = engine.decide_run(
        state,
        run["run_id"],
        "approve",
        engine.DecisionOptions(note="Proceed to kernel assessment", expected_decision_id=first_decision_id, leaf_runner=fake_runner, clock=fake_clock),
    )
    assert resumed["run_id"] == run["run_id"]
    assert resumed["status"] == "awaiting_decision"
    assert resumed["pending_decision"]["short_node"] == "kernel/assess"
    assert resumed["pending_decision"]["phase"] == "before"

    # A retry must preserve the original note even at a later checkpoint.
    with pytest.raises(ValueError, match="Conflicting request for committed decision_id"):
        engine.decide_run(
            state,
            run["run_id"],
            "approve",
            engine.DecisionOptions(expected_decision_id=first_decision_id, leaf_runner=fake_runner, clock=fake_clock),
        )

    # Advance clock beyond checkpoint_ttl_seconds -> expires cleanly and refuses late approval
    fake_clock.epoch += 61.0
    replay = engine.DecisionOptions(note="  Proceed to kernel assessment  ", expected_decision_id=first_decision_id, clock=fake_clock)
    assert engine.decide_run(state, run["run_id"], "approve", replay) == resumed
    with pytest.raises(ValueError, match="expired"):
        engine.decide_run(
            state,
            run["run_id"],
            "approve",
            engine.DecisionOptions(expected_decision_id=resumed["pending_decision"]["decision_id"], leaf_runner=fake_runner, clock=fake_clock),
        )
    expired = engine.inspect_run(state, run["run_id"], clock=fake_clock)
    assert expired["status"] == "expired"
    assert expired["pending_decision"] is None

    # Launch another paused run and verify explicit human STOP
    paused = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "test-training-dag",
            "goal": "Check explicit STOP",
            "human_gates": ["flow/map"],
        },
        options=engine.StartOptions(leaf_runner=fake_runner, clock=fake_clock),
    )
    assert paused["status"] == "awaiting_decision"
    stopped = engine.stop_run(state, paused["run_id"], reason="operator halted experiment", clock=fake_clock)
    assert stopped["status"] == "stopped"
    assert stopped["stop_reason"] == "operator halted experiment"
    with pytest.raises(ValueError, match="already terminal"):
        engine.stop_run(state, paused["run_id"], clock=fake_clock)


@pytest.mark.parametrize(("expiry", "overdue"), [
    pytest.param({"expires_at_epoch": True}, None, id="true"),
    pytest.param({"expires_at_epoch": False}, None, id="false"),
    pytest.param({"expires_at_epoch": "99"}, None, id="numeric-string"),
    pytest.param({}, False, id="absent"),
    pytest.param({"expires_at_epoch": None}, False, id="null"),
    pytest.param({"expires_at_epoch": 100}, False, id="at-deadline"),
    pytest.param({"expires_at_epoch": 100.25}, False, id="future-float"),
    pytest.param({"expires_at_epoch": 99.75}, True, id="elapsed-float"),
])
def test_saved_checkpoint_requires_a_numeric_expiry_without_blocking_stop(tmp_path: Path, expiry, overdue):
    state = State(tmp_path / "control")
    run_id = "a" * 16
    run_dir = state.root / "autopilot" / "runs" / run_id
    run_dir.mkdir(parents=True)
    pending = {"decision_id": "fixture-decision", "node": "root/check", "short_node": "check",
               "phase": "before", "expires_at": "1970-01-01T00:01:39.750000Z", **expiry}
    saved = persistence.seed_run(run_dir, {**RUN_FORMAT, "run_id": run_id,
                                            "status": "awaiting_decision", "round": 1, "decision_history": [],
                                            "pending_decision": pending})
    saved = _store.save_run_state(run_dir, saved)
    original = persistence.document(run_dir)

    def clock():
        return 100.0

    if overdue is None:
        with pytest.raises(ValueError, match="expires_at_epoch must be a finite number"):
            engine.inspect_run(state, run_id, clock=clock)
        with pytest.raises(ValueError, match="expires_at_epoch must be a finite number"):
            engine.decide_run(state, run_id, "abort", engine.DecisionOptions(clock=clock))
        assert persistence.document(run_dir) == original and not persistence.events(run_dir)
        stopped = engine.stop_run(state, run_id, reason="fixture STOP", clock=clock)
        assert stopped["run_id"] == stopped["stop_request"]["run_id"] == run_id
        assert stopped["status"] == "stopped" and stopped["stop_reason"] == "fixture STOP"
        assert [event["event"] for event in engine.read_run_events(state, run_id)["events"]] == ["stop_requested", "run_stopped"]
        return

    observed = engine.inspect_run(state, run_id, clock=clock)
    assert observed["resource_meter"] == {
        "attempt_total_leaf_wall_ms": 0, "total_leaf_wall_ms": 0, "total_prompt_bytes": 0, "completed_leaves": 0, "round_index": 1,
    }
    assert observed == ({**saved, "checkpoint_overdue": True} if overdue else saved)
    assert persistence.document(run_dir) == original
    assert not persistence.events(run_dir)


def test_fail_closed_verdict_revise_flows_paused_auto_release_budget_and_list_resilience(tmp_path: Path):
    state, _ = _make_project(tmp_path)
    wf = install_training_dag(state, tmp_path, require_flow_map=False)

    # Reviewer omitting verdict must fail closed to unknown & force awaiting_acceptance even when auto_accept=True
    def omitted_verdict_runner(req: dict[str, Any]) -> dict[str, Any]:
        return {"id": f"x-{req['leaf']['short_path']}", "status": "succeeded", "result": {"summary": "done"}}

    run_unknown = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": wf,
            "goal": "Verify fail-closed reviewer verdict",
            "auto_accept": True,
        },
        options=engine.StartOptions(leaf_runner=omitted_verdict_runner),
    )
    assert run_unknown["status"] == "awaiting_acceptance"
    assert run_unknown["acceptance_report"]["all_reviews_approved"] is False

    # Revise flows: before-node revise, after-node revise (snapshots partial round & caps max_rounds), paused->auto release
    calls: list[tuple[int, str]] = []

    def ok_runner(req: dict[str, Any]) -> dict[str, Any]:
        calls.append((req["round"], req["leaf"]["short_path"]))
        return {"id": f"r{req['round']}-{len(calls)}", "status": "succeeded", "result": {"summary": "ok", "verdict": "approve"}}

    run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": wf,
            "goal": "Test revise & checkpoint unblock",
            "budget": {"wall_seconds": 300, "max_rounds": 2},
            "checkpoints": {
                "flow/map": {"mode": "human", "when": "before"},
                "analysis/profile": {"mode": "human", "when": "after"},
                "kernel/assess": {"mode": "human", "when": "before"},
            },
        },
        options=engine.StartOptions(leaf_runner=ok_runner),
    )
    assert run["pending_decision"]["short_node"] == "flow/map"

    # Revise at before checkpoint injects note and proceeds to pause after analysis/profile
    run = engine.decide_run(
        state,
        run["run_id"],
        "revise",
        engine.DecisionOptions(note="Include memory bandwidth breakdown", leaf_runner=ok_runner),
    )
    assert run["status"] == "awaiting_decision"
    assert run["pending_decision"]["short_node"] == "analysis/profile"
    assert run["pending_decision"]["phase"] == "after"
    assert "revise" in run["pending_decision"]["options"]

    # Revise at after checkpoint snapshots partial round 1, advances to round 2, re-runs analysis/profile, and omits revise at max_rounds=2
    run = engine.decide_run(
        state,
        run["run_id"],
        "revise",
        engine.DecisionOptions(note="Re-profile with batch=8", leaf_runner=ok_runner),
    )
    assert run["round"] == 2
    assert len(run["round_history"]) == 1 and run["round_history"][0]["partial"] is True
    assert run["pending_decision"]["short_node"] == "analysis/profile"
    assert "revise" not in run["pending_decision"]["options"]

    # Approve analysis/profile -> pauses before kernel/assess
    run = engine.decide_run(state, run["run_id"], "approve", engine.DecisionOptions(leaf_runner=ok_runner))
    assert run["pending_decision"]["short_node"] == "kernel/assess"

    # Switching paused node kernel/assess to auto without decision_id is rejected inside locked owner
    paused_decision_id = run["pending_decision"]["decision_id"]
    with pytest.raises(engine.AutopilotConflictError, match=paused_decision_id):
        engine.set_checkpoint(state, run["run_id"], "kernel/assess", mode="auto")
    with pytest.raises(engine.AutopilotConflictError, match=paused_decision_id):
        engine.set_checkpoint(
            state,
            run["run_id"],
            "kernel/assess",
            mode="auto",
            options=engine.CheckpointOptions(expected_decision_id="stale00000000000"),
        )
    # Future-only checkpoint edit on another node still succeeds without decision_id
    future_only = engine.set_checkpoint(state, run["run_id"], "final_accept", mode="human")
    assert future_only["pending_decision"]["decision_id"] == paused_decision_id
    # Matching displayed decision_id releases the paused checkpoint cleanly
    released = engine.set_checkpoint(
        state,
        run["run_id"],
        "kernel/assess",
        mode="auto",
        options=engine.CheckpointOptions(expected_decision_id=paused_decision_id),
    )
    assert released["status"] == "running"
    assert released["pending_decision"] is None
    assert released["checkpoint_changes"][-1]["released_paused_checkpoint"] is True

    final_paused = engine.advance_run(state, run["run_id"], leaf_runner=ok_runner)
    assert final_paused["status"] == "awaiting_acceptance"

    # Wall-seconds budget exhaustion (< 1.0s remaining)
    tick = [1000.0]

    def slow_runner(req: dict[str, Any]) -> dict[str, Any]:
        tick[0] += 9.5
        return {"id": "slow-1", "status": "succeeded", "result": {"summary": "slow", "verdict": "approve"}}

    budget_run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": wf,
            "goal": "Exhaust budget",
            "budget": {"wall_seconds": 10},
        },
        options=engine.StartOptions(leaf_runner=slow_runner, clock=lambda: tick[0]),
    )
    assert budget_run["status"] == "awaiting_decision"
    assert budget_run["pending_decision"]["options"] == ["extend", "abort"]
    assert "budget_exhausted" in (budget_run["stop_reason"] or "")

    # list_runs / list_profiles / list_sessions survive corrupted sibling entries
    bad_run = state.root / "autopilot" / "runs" / "deadbeef1234"
    bad_run.mkdir(parents=True)
    persistence.seed_run(bad_run)
    with state.transaction() as db:
        db.execute("UPDATE autopilot_runs SET document='{' WHERE run_id=?", (bad_run.name,))
    assert len(engine.list_runs(state)) >= 3

    bad_prof = state.root / "autopilot" / "profiles" / "corrupt.json"
    bad_prof.parent.mkdir(parents=True, exist_ok=True)
    bad_prof.write_text("{corrupt", encoding="utf-8")
    assert isinstance(profiles.list_profiles(state), list)

    bad_sess = state.root / "autopilot" / "sessions" / "corrupt.json"
    bad_sess.parent.mkdir(parents=True, exist_ok=True)
    bad_sess.write_text("{corrupt", encoding="utf-8")
    assert isinstance(supervisor.list_sessions(state), list)


def test_r3_unapproved_revision_checkpoint_expiry_and_mismatched_run(tmp_path):
    state, _ = _make_project(tmp_path)
    wf = install_flow_workflow(state, tmp_path, reviewed=True)
    clock_val = [2_000_000_000.0]

    def clock() -> float:
        return clock_val[0]

    def no_verdict_runner(req: dict[str, Any]) -> dict[str, Any]:
        return {"id": f"nv-{req['leaf']['short_path']}", "status": "succeeded", "result": {"summary": "done"}}

    unapproved = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": wf,
            "goal": "Test final_accept guards",
            "budget": {"wall_seconds": 300, "max_rounds": 2, "checkpoint_ttl_seconds": 30},
        },
        options=engine.StartOptions(leaf_runner=no_verdict_runner, clock=clock),
    )
    assert unapproved["status"] == "awaiting_acceptance"
    still_paused = engine.set_checkpoint(
        state,
        unapproved["run_id"],
        "final_accept",
        mode="auto",
        options=engine.CheckpointOptions(clock=clock),
    )
    assert still_paused["status"] == "awaiting_acceptance"
    assert still_paused["checkpoint_changes"][-1]["released_paused_checkpoint"] is False

    # Revise at final_acceptance starts round 2 and clears stale acceptance_report before advancing
    revised = engine.decide_run(
        state,
        unapproved["run_id"],
        "revise",
        engine.DecisionOptions(note="Emit explicit review verdict", auto_advance=False, clock=clock),
    )
    assert revised["round"] == 2
    assert revised["acceptance_report"] is None

    # Advance into round 2 acceptance, then expire and verify set_checkpoint & stop_run reject expired run
    r2_paused = engine.advance_run(state, unapproved["run_id"], leaf_runner=no_verdict_runner, clock=clock)
    assert r2_paused["status"] == "awaiting_acceptance"
    clock_val[0] += 35.0
    with pytest.raises(ValueError, match="expired"):
        engine.set_checkpoint(state, unapproved["run_id"], "flow/map", mode="human", options=engine.CheckpointOptions(clock=clock))
    with pytest.raises(ValueError, match="already terminal"):
        engine.stop_run(state, unapproved["run_id"], clock=clock)

    mismatch_dir = state.root / "autopilot" / "runs" / "aaaaaaaaaaaa"
    persistence.seed_run(mismatch_dir, {"run_id": "bbbbbbbbbbbb"})
    with pytest.raises(ValueError, match="Corrupted Autopilot run state"):
        engine.inspect_run(state, "aaaaaaaaaaaa")


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backends for real-subprocess verification")
def test_r4_native_subprocess_structured_result_verdict_and_evidence_propagation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _make_project(tmp_path)
    install_training_dag(state, tmp_path / "workflows")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    prompt_log = tmp_path / "prompts.jsonl"
    review_counter = tmp_path / "review-count.txt"
    review_mode_file = tmp_path / "review-mode.txt"
    review_mode_file.write_text("approve", encoding="utf-8")
    design_response = "UPSTREAM_EVIDENCE_MARKER_42\n" + "测" * 9000 + "\nFULL_DESIGN_RESPONSE_END\n\n"

    write_stub_cli(
        bin_dir,
        "codex",
        f"""import json, pathlib, sys
prompt = sys.stdin.read()
target = next(line.split()[2] for line in prompt.splitlines() if line.startswith("Target Leaf: "))
with pathlib.Path({str(prompt_log)!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "codex", "prompt": prompt}}) + "\\n")
out_path = pathlib.Path(sys.argv[sys.argv.index("--output-last-message") + 1])
result = {{
    "summary": "Controlled structured proposal summary",
    "artifacts": {{"response": {{
        "root/flow/map": {DEMO_FLOW_MAP_RESPONSE!r},
        "root/analysis/design": {design_response!r},
        "root/kernel/assess": "null",
    }}.get(target, "Controlled evidence for " + target)}},
}}
out_path.write_text(json.dumps(result), encoding="utf-8")
print(json.dumps({{"type": "turn.started"}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
    )
    write_stub_cli(
        bin_dir,
        "claude",
        f"""import json, pathlib, sys
prompt = sys.stdin.read()
with pathlib.Path({str(prompt_log)!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "claude", "prompt": prompt}}) + "\\n")
cnt_path = pathlib.Path({str(review_counter)!r})
count = int(cnt_path.read_text(encoding="utf-8")) + 1 if cnt_path.exists() else 1
cnt_path.write_text(str(count), encoding="utf-8")
mode = pathlib.Path({str(review_mode_file)!r}).read_text(encoding="utf-8").strip()
decision = "request-changes" if (mode == "revise_once" and count == 1) else "approve"
result = {{
    "summary": f"Controlled reviewer verdict={{decision}} (call {{count}})",
    "decision": decision,
    "artifacts": {{"response": f"Review body for decision={{decision}}"}},
}}
print(json.dumps({{"structured_output": result, "is_error": False}}))
""",
    )
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex-home"))

    cfg = {
        "project": "demo-proj",
        "workflow": "test-training-dag",
        "mode": "text-only", "goal": "Verify real subprocess structured result inspection and evidence handoff",
        "auto_accept": True,
        "budget": {"max_rounds": 2},
        "inputs": {
            "extra": {
                "baseline": {"raw_sha256": DEMO_BASELINE_SHA},
                "source": {"source_sha256": DEMO_SOURCE_SHA},
            },
        },
        "routing": {
            "backend": "codex",
            "model": "gpt-6.2-sol",
            "effort": "max",
            "review_backend": "claude-code",
            "review_model": "controlled-reviewer",
            "review_effort": "xhigh",
            "allow_provider_switch": True,
            "backend_reason": "Controlled independent reviewer",
        },
    }
    run = engine.start_run(state, raw_config=cfg)
    assert run["status"] == "completed"
    assert run["acceptance_report"]["all_reviews_approved"] is True
    for leaf in run["leaves"]:
        nstate = run["node_states"][leaf["path"]]
        observed = run_inspection.inspect_run(state, "demo-proj", nstate["last_run_id"])
        assert observed["result"]["available"] is True
        assert nstate["output_sha256"] == observed["result"]["sha256"]
        assert nstate["last_input_digest"] == observed["run"]["input_digest"]
        assert nstate["summary"] == observed["result"]["document"]["summary"]
        assert "result.json" not in nstate["summary"]
    review_state = run["node_states"]["root/measurement/review"]
    assert review_state["verdict"] == "approve"

    logged_prompts = [json.loads(line) for line in prompt_log.read_text(encoding="utf-8").splitlines()]
    assert len(logged_prompts) == 5
    review_prompt = logged_prompts[-1]["prompt"]
    design = run["node_states"]["root/analysis/design"]
    assert design_response in review_prompt
    assert (f"root/analysis/design [run={design['last_run_id']} input_sha256={design['last_input_digest']} "
            f"result_sha256={design['output_sha256']}]" in review_prompt)
    assert "[Response excerpt. Original length " in design["response_excerpt"]
    assert "FULL_DESIGN_RESPONSE_END" not in design["response_excerpt"]
    assert "result.json" not in review_prompt
    assert "Structured Response Unavailable" in review_prompt
    assert "Controlled structured proposal summary" in review_prompt
    assert "\nnull\n" not in review_prompt
    profile_prompt = next(entry["prompt"] for entry in logged_prompts
                          if "Target Leaf: root/analysis/profile" in entry["prompt"])
    assert "FULL_DESIGN_RESPONSE_END" not in profile_prompt
    assert DEMO_FLOW_MAP_RESPONSE in profile_prompt

    # Round-1 request-changes -> automatic round-2 retry -> approve over real subprocesses
    review_counter.unlink()
    review_mode_file.write_text("revise_once", encoding="utf-8")
    looped = engine.start_run(state, raw_config=cfg)
    assert looped["status"] == "completed"
    assert looped["round"] == 2
    assert looped["acceptance_report"]["all_reviews_approved"] is True


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backend for original result verification")
@pytest.mark.parametrize("fault", [
    "result-missing", "result-tampered", "result-digest", "input-digest", "record-kind", "response-capacity", "prompt-capacity",
    "backend-prompt-capacity",
])
def test_autopilot_blocks_unusable_upstream_before_reserving_next_attempt(tmp_path, monkeypatch, fault):
    state, _ = _make_project(tmp_path)
    install_training_dag(state, tmp_path / "workflows")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    capacity = 240_000 if fault == "backend-prompt-capacity" else profiles.DEFAULT_MAX_PROMPT_BYTES
    response_bytes = {"response-capacity": capacity + 1, "prompt-capacity": capacity - 1024,
                      "backend-prompt-capacity": 195_000}.get(fault, 100)
    write_stub_cli(bin_dir, "codex", f"""import json, pathlib, sys
_ = sys.stdin.read()
out_path = pathlib.Path(sys.argv[sys.argv.index("--output-last-message") + 1])
body = "x" * {response_bytes}
out_path.write_text(json.dumps({{"summary": "Original FlowMap summary", "artifacts": {{"response": body}}}}), encoding="utf-8")
print(json.dumps({{"type": "turn.completed"}}))
""")
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex-home"))
    run = engine.start_run(state, raw_config={
        "project": "demo-proj", "workflow": "test-training-dag", "mode": "text-only", "goal": "Verify original upstream evidence",
        "human_gates": ["analysis/design"], "budget": {"max_prompt_bytes": capacity},
    })
    assert run["status"] == "awaiting_decision"
    producer = run["node_states"]["root/flow/map"]
    source_id = producer["last_run_id"]
    original = run_inspection.inspect_run(state, "demo-proj", source_id)
    assert original["result"]["sha256"] == producer["output_sha256"]
    run_dir = state.root / "autopilot" / "runs" / run["run_id"]
    result = state.root / "runs" / source_id / "result.json"
    if fault == "result-missing":
        result.unlink()
    elif fault == "result-tampered":
        result.write_bytes(result.read_bytes() + b"\n")
    elif fault == "record-kind":
        with state.connect() as db:
            stored = json.loads(db.execute("SELECT document FROM agent_runs WHERE id=?", (source_id,)).fetchone()[0])
            db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps({**stored, "kind": "other"}), source_id))
    elif fault in ("result-digest", "input-digest"):
        field = "output_sha256" if fault == "result-digest" else "last_input_digest"
        producer[field] = "0" * 64
        _store.save_run_state(run_dir, run)
    before_inputs = set((run_dir / "inputs").iterdir())
    monkeypatch.setattr(agent_runs, "run_input", lambda *args, **kwargs: pytest.fail("Downstream backend dispatched"))
    reason = {
        "response-capacity": "exceeds its.*prompt limit",
        "prompt-capacity": "cannot fit its complete prompt",
        "backend-prompt-capacity": "cannot fit its complete prompt",
    }.get(fault, "cannot verify upstream evidence")
    pattern = f"root/analysis/design.*{reason}.*root/flow/map.*Run {source_id}"
    decision = engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"])
    stopped = engine.decide_run(state, run["run_id"], "approve", decision)
    assert stopped["status"] == "failed" and stopped["finished_at"] is not None
    assert re.search(pattern, stopped["stop_reason"])
    if fault == "backend-prompt-capacity":
        assert "Antigravity text-only compiled prompt" in stopped["stop_reason"]
        assert "190,000-byte limit" in stopped["stop_reason"]
    after = engine.inspect_run(state, run["run_id"])
    assert after["node_states"]["root/analysis/design"]["status"] == "failed"
    assert after["node_states"]["root/analysis/design"]["attempts"] == 0
    assert after["in_flight_leaves"] == [] and set((run_dir / "inputs").iterdir()) == before_inputs


@pytest.fixture
def release_native_stop(monkeypatch):
    """Let the native backend observe STOP only after the operator receives its acknowledgement."""
    release = threading.Event()
    run_input = agent_runs.run_input

    def run_with_gated_stop(*args, stop_requested, **kwargs):
        def acknowledged_stop():
            return release.is_set() and stop_requested()

        return run_input(*args, stop_requested=acknowledged_stop, **kwargs)

    monkeypatch.setattr(agent_runs, "run_input", run_with_gated_stop)
    yield release
    release.set()


@pytest.mark.skipif(os.name == "nt", reason="POSIX live process cancellation")
@pytest.mark.parametrize("number", [True, 1.0])
def test_live_stop_with_corrupt_round(tmp_path, monkeypatch, release_native_stop, number):
    from concurrent.futures import ThreadPoolExecutor

    from ergora.autopilot.state import _rounds

    state, _ = _make_project(tmp_path, "ap-proj")
    started = tmp_path / "pid"
    write_stub_cli(tmp_path, "codex", f"""import os, pathlib, sys, time
sys.stdin.read()
pathlib.Path({str(started)!r}).write_text(str(os.getpid()))
time.sleep(60)
""")
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex-home"))
    config = {"project": "ap-proj", "workflow": "evidence-report", "goal": "Check live STOP", "mode": "text-only",
              "budget": {"wall_seconds": 60, "inactivity_timeout_seconds": 30},
              "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "xhigh",
                          "allow_provider_switch": True, "backend_reason": "test"}}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    run_id = run["run_id"]
    directory = _store.run_dir(state, run_id)
    with ThreadPoolExecutor(max_workers=1) as pool:
        driver = pool.submit(engine.advance_run, state, run_id)
        try:
            deadline = time.monotonic() + config["budget"]["wall_seconds"]
            while not (started.exists() and started.read_text()):
                assert time.monotonic() < deadline and not driver.done()
                time.sleep(0.025)
            pid = int(started.read_text())
            doc = persistence.mutate_run(state, run_id, lambda row: row.update(round=number))
            assert doc["status"] == "running"
            for operation in (_store.load_run_state, engine.advance_run):
                with pytest.raises(ValueError, match="Invalid autopilot run round"):
                    operation(state, run_id)
            with pytest.raises(_rounds.RoundHistoryError, match="Invalid autopilot run round"):
                engine.stop_run(state, run_id, reason="Cancel live reviewer")
            assert persistence.events(directory)[-1]["event"] == "stop_requested"
            os.kill(pid, 0)
        finally:
            release_native_stop.set()
        with pytest.raises(ValueError, match="Invalid autopilot run round"):
            driver.result(timeout=config["budget"]["wall_seconds"])
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert run_inspection.inspect_run(state, "ap-proj", doc["in_flight"]["agent_run_id"])["run"]["status"] == "cancelled"


@pytest.fixture
def controlled_native_run(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path)
    install_training_dag(state, tmp_path / "workflows")
    bin_dir = tmp_path / "ctrl-bin"
    bin_dir.mkdir()
    starts_file = tmp_path / "starts.txt"
    finishes_file = tmp_path / "finishes.txt"
    release_file = tmp_path / "release-leaf"
    mode_file = tmp_path / "stub-mode.txt"

    write_stub_cli(
        bin_dir,
        "codex",
        f"""import json, os, pathlib, sys, time
with pathlib.Path({str(starts_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write(f"{{os.getpid()}}\\n")
_ = sys.stdin.read()
mode = pathlib.Path({str(mode_file)!r}).read_text(encoding="utf-8").strip()
if mode == "stop":
    time.sleep(120)
    with pathlib.Path({str(finishes_file)!r}).open("a", encoding="utf-8") as fh:
        fh.write(f"{{os.getpid()}}\\n")
    raise SystemExit(7)
def wait_for_release():
    # The recovery leaf can outlive its driver. Bound its lifetime if the test also exits.
    deadline = time.monotonic() + 60
    while not pathlib.Path({str(release_file)!r}).exists():
        if time.monotonic() >= deadline:
            raise SystemExit("Test did not release the native leaf")
        time.sleep(0.025)
if mode == "recover":
    wait_for_release()
    with pathlib.Path({str(finishes_file)!r}).open("a", encoding="utf-8") as fh:
        fh.write(f"{{os.getpid()}}\\n")
    raise SystemExit(7)
if mode == "checkpoint":
    count = len(pathlib.Path({str(starts_file)!r}).read_text(encoding="utf-8").splitlines())
    if count == 1:
        wait_for_release()
out_path = pathlib.Path(sys.argv[sys.argv.index("--output-last-message") + 1])
out_path.write_text(json.dumps({{"summary": "Controlled leaf ok", "artifacts": {{"response": "Body ok"}}}}), encoding="utf-8")
print(json.dumps({{"type": "turn.started"}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
    )
    write_stub_cli(
        bin_dir,
        "claude",
        """import json, sys
_ = sys.stdin.read()
print(json.dumps({"structured_output": {"summary": "Approved", "decision": "approve", "artifacts": {"response": "ok"}}, "is_error": False}))
""",
    )
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex-home"))

    base_cfg = {
        "project": "demo-proj",
        "workflow": "test-training-dag",
        "mode": "text-only", "goal": "Control plane live test",
        "budget": {"wall_seconds": 120, "leaf_timeout_seconds": 60, "max_rounds": 1},
        "routing": {
            "backend": "codex",
            "model": "gpt-6.2-sol",
            "review_backend": "claude-code",
            "review_model": "controlled-reviewer",
            "effort": "max",
            "review_effort": "xhigh",
            "allow_provider_switch": True,
            "backend_reason": "Controlled reviewer",
        },
    }

    def wait_starts(expected: int, timeout_s: float = 30.0) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if starts_file.exists() and len(starts_file.read_text(encoding="utf-8").splitlines()) >= expected:
                return
            time.sleep(0.025)
        raise AssertionError(f"Expected {expected} backend starts within {timeout_s}s")
    return state, base_cfg, mode_file, starts_file, finishes_file, release_file, wait_starts


@pytest.mark.skipif(os.name == "nt", reason="POSIX subprocess control & lost-parent recovery verification")
def test_r4_live_stop_and_midflight_checkpoint(controlled_native_run, release_native_stop):
    state, base_cfg, mode_file, starts_file, finishes_file, release_file, wait_starts = controlled_native_run
    mode_file.write_text("stop", encoding="utf-8")
    run_stop = engine.start_run(state, raw_config=base_cfg, options=engine.StartOptions(auto_advance=False))
    adv_result: dict[str, Any] = {}

    def run_adv(rid: str) -> None:
        adv_result["run"] = engine.advance_run(state, rid)

    t_stop = threading.Thread(target=run_adv, args=(run_stop["run_id"],), daemon=True)
    t_stop.start()
    wait_starts(1)
    stopped_ack = engine.stop_run(state, run_stop["run_id"], reason="Controlled live STOP")
    assert stopped_ack["status"] == "stopping"
    assert t_stop.is_alive()
    pid = int(starts_file.read_text(encoding="utf-8"))
    os.kill(pid, 0)
    release_native_stop.set()
    t_stop.join(timeout=30.0)
    assert not t_stop.is_alive()
    native_id = stopped_ack["in_flight"]["agent_run_id"]
    assert run_inspection.inspect_run(state, "demo-proj", native_id)["run"]["status"] == "cancelled"
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert not finishes_file.exists()
    final_stop = engine.inspect_run(state, run_stop["run_id"])
    assert final_stop["status"] == "stopped"
    assert final_stop["stop_reason"] == "Controlled live STOP"
    assert engine.advance_run(state, run_stop["run_id"])["status"] == "stopped"
    assert len(starts_file.read_text(encoding="utf-8").splitlines()) == 1

    # 2) Mid-flight checkpoint insertion while leaf 1 is live returns immediately and pauses before analysis/design
    starts_file.unlink()
    mode_file.write_text("checkpoint", encoding="utf-8")
    run_cp = engine.start_run(state, raw_config=base_cfg, options=engine.StartOptions(auto_advance=False))
    t_cp = threading.Thread(target=run_adv, args=(run_cp["run_id"],), daemon=True)
    t_cp.start()
    wait_starts(1)
    cp_ack = engine.set_checkpoint(
        state,
        run_cp["run_id"],
        "analysis/design",
        mode="human",
        options=engine.CheckpointOptions(when="before"),
    )
    release_file.touch()
    assert cp_ack["checkpoint_changes"][-1]["run_id"] == run_cp["run_id"]
    assert cp_ack["checkpoint_changes"][-1]["manifest_digest"] == run_cp["manifest_digest"]
    t_cp.join(timeout=30.0)
    assert not t_cp.is_alive()
    paused_cp = engine.inspect_run(state, run_cp["run_id"])
    assert paused_cp["status"] == "awaiting_decision"
    assert paused_cp["pending_decision"]["node"] == "root/analysis/design"
    design_index = [leaf["path"] for leaf in paused_cp["leaves"]].index("root/analysis/design")
    assert len(starts_file.read_text(encoding="utf-8").splitlines()) == design_index


@pytest.mark.skipif(os.name == "nt", reason="POSIX subprocess control & lost-parent recovery verification")
def test_r4_lost_parent_and_repeated_reconciliation(controlled_native_run):
    state, base_cfg, mode_file, starts_file, finishes_file, release_file, wait_starts = controlled_native_run
    mode_file.write_text("recover", encoding="utf-8")
    run_rec = engine.start_run(state, raw_config=base_cfg, options=engine.StartOptions(auto_advance=False))
    child_env = os.environ | {"PYTHONPATH": str(IMPORT_ROOT)}
    proc = subprocess.Popen(
        [sys.executable, "-m", "ergora", "--home", str(state.root), "run", "advance", run_rec["run_id"]],
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        wait_starts(1)
    finally:
        proc.kill()
        proc.wait(timeout=30)
        if sys.platform != "linux":
            release_file.touch()
    if sys.platform == "linux":
        # Per-attempt Linux subreaper installs PR_SET_PDEATHSIG(SIGTERM) so
        # SIGKILLing the parent CLI cleans up the orphaned leaf instead of leaking it.
        orphan_pid = int(starts_file.read_text(encoding="utf-8").splitlines()[0])
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            try:
                os.kill(orphan_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.025)
        with pytest.raises(ProcessLookupError):
            os.kill(orphan_pid, 0)
        assert not finishes_file.exists()
    else:
        deadline = time.monotonic() + 30.0
        while not finishes_file.exists() and time.monotonic() < deadline:
            time.sleep(0.025)
        assert finishes_file.exists()
    pre_rec = engine.inspect_run(state, run_rec["run_id"])
    assert pre_rec["node_states"]["root/flow/map"]["status"] == "dispatched"
    orig_agent_run_id = pre_rec["node_states"]["root/flow/map"]["last_run_id"]
    assert isinstance(orig_agent_run_id, str) and orig_agent_run_id
    assert isinstance(pre_rec["node_states"]["root/flow/map"]["last_input_digest"], str)
    assert pre_rec["in_flight"]["agent_run_id"] == orig_agent_run_id

    reconciled = engine.advance_run(state, run_rec["run_id"])
    assert reconciled["status"] == "needs_reconciliation"
    assert reconciled["reconciliation"]["agent_run_id"] == orig_agent_run_id
    assert len(starts_file.read_text(encoding="utf-8").splitlines()) == 1
    # Re-advancing again still refuses to blindly spawn a second backend process
    reconciled_again = engine.advance_run(state, run_rec["run_id"])
    assert reconciled_again["status"] == "needs_reconciliation"
    assert len(starts_file.read_text(encoding="utf-8").splitlines()) == 1


@pytest.mark.skipif(os.name == "nt", reason="POSIX file lock & real subprocess verification")
def test_r5_stop_exit_window_supervisor_live_start_tamper_promotion_and_after_checkpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _make_project(tmp_path)
    install_training_dag(state, tmp_path / "workflows")

    # 1) stop_run on a parked status even while .advance.lock is still held must finalize "stopped" (never strand "stopping")
    parked = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "test-training-dag",
            "goal": "Stop exit window check",
            "human_gates": ["flow/map"],
        },
    )
    assert parked["status"] == "awaiting_decision"
    parked_dir = state.root / "autopilot" / "runs" / parked["run_id"]
    with _store.advance_lock(parked_dir):
        stopped = engine.stop_run(state, parked["run_id"], reason="Window stop")
    assert stopped["status"] == "stopped"
    assert stopped["stop_reason"] == "Window stop"

    # 2) Supervisor "start" persists active_run_id BEFORE advancing so concurrent "stop" hits the NEW run
    prev_run = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": "test-training-dag", "goal": "Previous run"},
        options=engine.StartOptions(auto_advance=False),
    )
    profiles.save_profile(
        state,
        "live-sup-prof",
        {"project": "demo-proj", "workflow": "test-training-dag", "goal": "Live supervisor stop"},
    )
    sess = supervisor.open_session(
        state,
        supervisor.OpenSessionOptions(session_id="live-sup", profile_name="live-sup-prof", run_id=prev_run["run_id"]),
    )
    started_evt = threading.Event()

    def slow_custom_runner(req: dict[str, Any]) -> dict[str, Any]:
        started_evt.set()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if req["stop_requested"]():
                return {"status": "cancelled", "error": "cancelled by live supervisor stop"}
            time.sleep(0.02)
        return {"status": "succeeded", "result": {"summary": "too slow", "verdict": "approve"}}

    start_holder: dict[str, Any] = {}

    def run_sup_start() -> None:
        start_holder["run"] = supervisor.start_bound_run(
            state,
            sess["session_id"],
            goal="Live concurrent stop target",
            turn_ctx=supervisor.TurnContext(leaf_runner=slow_custom_runner),
        )

    t_sup = threading.Thread(target=run_sup_start, daemon=True)
    t_sup.start()
    # Admission installs definitions before entering the runner. The stop
    # deadline below starts only once the runner has signalled readiness.
    assert started_evt.wait(timeout=30.0)
    bound_run_id = supervisor.load_session(state, sess["session_id"])["active_run_id"]
    assert bound_run_id and bound_run_id != prev_run["run_id"]
    stopped = engine.stop_run(state, bound_run_id, reason="Halted from supervisor")
    assert stopped["status"] in ("stopping", "stopped")
    t_sup.join(timeout=5.0)
    assert not t_sup.is_alive()
    assert engine.inspect_run(state, prev_run["run_id"])["status"] == "running"
    assert engine.inspect_run(state, bound_run_id)["status"] == "stopped"

    # 3) Live set_checkpoint(when="after") on currently dispatched leaf pauses right after that leaf finishes
    after_evt = threading.Event()
    release_evt = threading.Event()
    called_nodes: list[str] = []

    def gating_runner(req: dict[str, Any]) -> dict[str, Any]:
        called_nodes.append(req["leaf"]["short_path"])
        if req["leaf"]["short_path"] == "flow/map":
            after_evt.set()
            release_evt.wait(timeout=5.0)
        return {"status": "succeeded", "result": {"summary": "x" * 12_000, "verdict": "approve"}}

    after_run = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": "test-training-dag", "goal": "After gate live"},
        options=engine.StartOptions(auto_advance=False),
    )
    t_after = threading.Thread(
        target=engine.advance_run,
        args=(state, after_run["run_id"]),
        kwargs={"leaf_runner": gating_runner},
        daemon=True,
    )
    t_after.start()
    assert after_evt.wait(timeout=5.0)
    cp_after = engine.set_checkpoint(
        state,
        after_run["run_id"],
        "flow/map",
        mode="human",
        options=engine.CheckpointOptions(when="after"),
    )
    assert cp_after["checkpoint_changes"][-1]["applies_to"] == "current_round"
    release_evt.set()
    t_after.join(timeout=5.0)
    assert not t_after.is_alive()
    paused_after = engine.inspect_run(state, after_run["run_id"])
    assert paused_after["status"] == "awaiting_decision"
    assert paused_after["pending_decision"]["node"] == "root/flow/map"
    assert paused_after["pending_decision"]["phase"] == "after"
    assert called_nodes == ["flow/map"]
    # Oversized summary is cleanly capped at MAX_SUMMARY_CHARS
    assert len(paused_after["node_states"]["root/flow/map"]["summary"]) == engine.MAX_SUMMARY_CHARS

    promo_dir = _check_original_result_reconciliation(state, tmp_path, monkeypatch)
    _check_driver_stop_cleanup(state, monkeypatch)
    _check_superseded_supervisor_start(state, tmp_path)
    _check_stop_after_result_recovery(state, promo_dir, monkeypatch)


def _interrupt_after_booking(ctx, run_id, first_path):
    booked = []
    reserve = _scheduler._RoundWindow.reserve

    def cut(window, ready):
        batch = reserve(window, ready)
        if batch.tickets and batch.tickets[0].path == first_path:
            booked.extend(ticket.payload for ticket in batch.tickets)
            raise InterruptedError("driver lost after booking")
        return batch

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_scheduler._RoundWindow, "reserve", cut)
        with pytest.raises(InterruptedError, match="driver lost after booking"):
            _scheduler.drive_run(ctx, run_id)
    return booked


def _check_original_result_reconciliation(state, tmp_path, monkeypatch):
    bin_dir = tmp_path / "promo-bin"
    bin_dir.mkdir()
    starts_log = tmp_path / "promo-starts.txt"
    write_stub_cli(
        bin_dir,
        "codex",
        f"""import json, pathlib, sys
with pathlib.Path({str(starts_log)!r}).open("a", encoding="utf-8") as fh:
    fh.write("1\\n")
_ = sys.stdin.read()
out_path = pathlib.Path(sys.argv[sys.argv.index("--output-last-message") + 1])
out_path.write_text(json.dumps({{"summary": "Original promoted summary", "artifacts": {{"response": "Real body"}}}}), encoding="utf-8")
print(json.dumps({{"type": "turn.started"}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
    )
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex-home"))

    # Create a real completed agent run for leaf 0, then simulate lost parent BEFORE autopilot committed it
    promo_run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "test-training-dag",
            "mode": "text-only", "goal": "Lost parent verified promotion",
            "human_gates": ["analysis/design"],
            "budget": {"wall_seconds": 60, "leaf_timeout_seconds": 15, "max_rounds": 1},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    promo_dir = state.root / "autopilot" / "runs" / promo_run["run_id"]
    ctx = _types.ExecContext(state, promo_dir)
    ticket, = _interrupt_after_booking(ctx, promo_run["run_id"], "root/flow/map")
    raw_res = agent_runs.run_input(
        state,
        "demo-proj",
        ticket.input_dir,
        timeout=15,
        backend="codex",
        model="gpt-6.2-sol",
        mode="text-only",
        input_digest=ticket.input_digest,
        run_id=ticket.agent_run_id,
    )
    assert raw_res["status"] == "succeeded"
    assert len(starts_log.read_text(encoding="utf-8").splitlines()) == 1
    # Tamper result.json -> inspect_run detects SHA mismatch -> advance holds needs_reconciliation with 0 new spawns
    res_file = Path(raw_res["result"])
    orig_bytes = res_file.read_bytes()
    res_file.write_text('{"summary":"tampered"}', encoding="utf-8")
    tampered = engine.advance_run(state, promo_run["run_id"])
    assert tampered["status"] == "needs_reconciliation"
    assert len(starts_log.read_text(encoding="utf-8").splitlines()) == 1
    # Restore exact verified result.json -> advance promotes original attempt WITHOUT re-spawning leaf 0, pauses at leaf 1 gate
    res_file.write_bytes(orig_bytes)
    promoted = engine.advance_run(state, promo_run["run_id"])
    assert promoted["status"] == "awaiting_decision"
    assert promoted["pending_decision"]["node"] == "root/analysis/design"
    assert promoted["node_states"]["root/flow/map"]["status"] == "completed"
    assert promoted["node_states"]["root/flow/map"]["summary"] == "Original promoted summary"
    assert len(starts_log.read_text(encoding="utf-8").splitlines()) == 1

    # Direct stop_run after lost parent preserves unreconciled_agent_run_id observability
    orphan_run = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": "test-training-dag", "goal": "Orphan direct stop"},
        options=engine.StartOptions(auto_advance=False),
    )
    orphan_dir = state.root / "autopilot" / "runs" / orphan_run["run_id"]
    orphan_ticket, = _interrupt_after_booking(_types.ExecContext(state, orphan_dir), orphan_run["run_id"], "root/flow/map")
    stopped_orphan = engine.stop_run(state, orphan_run["run_id"], reason="Direct operator stop")
    assert stopped_orphan["status"] == "stopped"
    assert stopped_orphan["reconciliation"]["agent_run_id"] == orphan_ticket.agent_run_id
    orphan_events = persistence.events(orphan_dir)
    assert any(
        ev["event"] == "run_stopped" and ev["details"].get("unreconciled_agent_run_id") == orphan_ticket.agent_run_id
        for ev in orphan_events
    )

    return promo_dir


def _check_driver_stop_cleanup(state, monkeypatch):
    abort_evt = threading.Event()
    abort_go = threading.Event()

    def raising_runner(_req: dict[str, Any]) -> dict[str, Any]:
        abort_evt.set()
        abort_go.wait(timeout=5.0)
        raise KeyError("simulated uncaught BaseException mid-leaf")

    abort_run = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": "test-training-dag", "goal": "Abort mid-leaf"},
        options=engine.StartOptions(auto_advance=False),
    )
    abort_err: list[BaseException] = []

    def run_abort() -> None:
        try:
            engine.advance_run(state, abort_run["run_id"], leaf_runner=raising_runner)
        except BaseException as exc:
            abort_err.append(exc)

    t_abort = threading.Thread(target=run_abort, daemon=True)
    t_abort.start()
    assert abort_evt.wait(timeout=5.0)
    assert engine.stop_run(state, abort_run["run_id"], reason="Stop before abort")["status"] == "stopping"
    abort_go.set()
    t_abort.join(timeout=5.0)
    assert not t_abort.is_alive() and len(abort_err) == 1 and isinstance(abort_err[0], KeyError)
    finalized_abort = engine.inspect_run(state, abort_run["run_id"])
    assert finalized_abort["status"] == "stopped"
    assert finalized_abort["reconciliation"] is not None

    # in_flight=None abort & normal-exit stopping cleanup (e.g. concurrent set_checkpoint(auto) + stop_run before .advance.lock release)
    abort_none = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": "test-training-dag", "goal": "Abort no in-flight"},
        options=engine.StartOptions(auto_advance=False),
    )
    abort_none_dir = state.root / "autopilot" / "runs" / abort_none["run_id"]
    with _store.advance_lock(abort_none_dir):
        assert engine.stop_run(state, abort_none["run_id"], reason="Stop before prep abort")["status"] == "stopping"
    _scheduler.finalize_stopping_if_idle(_types.ExecContext(state, abort_none_dir), abort_none["run_id"])
    assert engine.inspect_run(state, abort_none["run_id"])["status"] == "stopped"

    # Normal-exit window: set_checkpoint(auto) + stop_run interleaving while .advance.lock is still held resolves cleanly in drive_run finally
    norm_run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "test-training-dag",
            "goal": "Normal exit stop window",
            "human_gates": ["flow/map"],
        },
        options=engine.StartOptions(auto_advance=False),
    )
    # No leaf runs before this human gate. The checkpoint must be committed and
    # its state lock released while drive_run still owns the advance lock.
    finish = _scheduler._finish_round_execution

    def interleaving_finish(ctx, rid, window, result):
        keep_going, state_doc = finish(ctx, rid, window, result)
        if rid == norm_run["run_id"] and state_doc["status"] == "awaiting_decision":
            dec_id = state_doc["pending_decision"]["decision_id"]
            engine.set_checkpoint(
                state,
                rid,
                "flow/map",
                mode="auto",
                options=engine.CheckpointOptions(expected_decision_id=dec_id),
            )
            assert engine.stop_run(state, rid, reason="Normal-exit race stop")["status"] == "stopping"
        return keep_going, state_doc

    with monkeypatch.context() as patch:
        patch.setattr(_scheduler, "_finish_round_execution", interleaving_finish)
        engine.advance_run(state, norm_run["run_id"])
    assert engine.inspect_run(state, norm_run["run_id"])["status"] == "stopped"


def _check_superseded_supervisor_start(state, tmp_path):
    wf = install_flow_workflow(state, tmp_path)
    profiles.save_profile(
        state,
        "prof-p2",
        {"project": "demo-proj", "workflow": wf, "goal": "Profile P2 goal"},
    )
    sess2 = supervisor.open_session(
        state,
        supervisor.OpenSessionOptions(session_id="no-clobber-sess", profile_name="live-sup-prof"),
    )
    r1_started = threading.Event()
    r1_release = threading.Event()

    def r1_runner(_req: dict[str, Any]) -> dict[str, Any]:
        r1_started.set()
        # Keep the first turn parked through admission and execution of the
        # replacement run, even on a slow filesystem.
        if not r1_release.wait(timeout=180.0):
            raise TimeoutError("Replacement supervisor turn did not release its predecessor")
        return {"status": "cancelled", "error": "r1 stopped"}

    t_r1 = threading.Thread(
        target=supervisor.start_bound_run,
        args=(state, sess2["session_id"]),
        kwargs={"goal": "Task R1", "turn_ctx": supervisor.TurnContext(leaf_runner=r1_runner)},
        daemon=True,
    )
    t_r1.start()
    assert r1_started.wait(timeout=30.0)
    r1_id = supervisor.load_session(state, sess2["session_id"])["active_run_id"]
    assert r1_id is not None
    engine.stop_run(state, r1_id, reason="Halting R1")
    supervisor.open_session(state, supervisor.OpenSessionOptions(session_id=sess2["session_id"], profile_name="prof-p2"))
    r2_run = supervisor.start_bound_run(
        state,
        sess2["session_id"],
        goal="Task R2",
        turn_ctx=supervisor.TurnContext(
            leaf_runner=lambda _req: {"status": "succeeded", "result": {"summary": "r2 ok", "verdict": "approve"}}
        ),
    )
    r2_id = r2_run["run_id"]
    assert r2_id != r1_id
    assert t_r1.is_alive()
    r1_release.set()
    t_r1.join(timeout=5.0)
    assert not t_r1.is_alive()
    after_session = supervisor.load_session(state, sess2["session_id"])
    assert after_session["active_run_id"] == r2_id
    assert after_session["profile_name"] == "prof-p2"


def _check_stop_after_result_recovery(state, promo_dir, monkeypatch):
    res_run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "test-training-dag",
            "mode": "text-only", "goal": "Resolved stop clears reconciliation",
            "budget": {"wall_seconds": 60, "leaf_timeout_seconds": 15, "max_rounds": 1},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    res_dir = state.root / "autopilot" / "runs" / res_run["run_id"]
    res_ticket, = _interrupt_after_booking(_types.ExecContext(state, res_dir), res_run["run_id"], "root/flow/map")
    raw_ok = agent_runs.run_input(
        state,
        "demo-proj",
        res_ticket.input_dir,
        timeout=15,
        backend="codex",
        model="gpt-6.2-sol",
        mode="text-only",
        input_digest=res_ticket.input_digest,
        run_id=res_ticket.agent_run_id,
    )
    ok_file = Path(raw_ok["result"])
    saved_ok = ok_file.read_bytes()
    ok_file.write_text('{"summary":"bad"}', encoding="utf-8")
    assert engine.advance_run(state, res_run["run_id"])["status"] == "needs_reconciliation"
    ok_file.write_bytes(saved_ok)
    clean_stop = engine.stop_run(state, res_run["run_id"], reason="Operator closed after verifying result")
    assert clean_stop["status"] == "stopped"
    assert clean_stop["reconciliation"] is None
    assert clean_stop["node_states"]["root/flow/map"]["status"] == "completed"

    json_fallback_summary, _, _ = _agent_receipts.extract_dict_fields({"payload": "z" * (engine.MAX_SUMMARY_CHARS + 500)})
    assert len(json_fallback_summary) == engine.MAX_SUMMARY_CHARS
    custom_out = _outcomes.outcome_from_custom_runner({"status": "succeeded", "summary": "q" * (engine.MAX_SUMMARY_CHARS + 200)}, "analyst")
    assert len(custom_out.summary) == engine.MAX_SUMMARY_CHARS

    monkeypatch.setattr(agent_runs, "run_input", lambda *_args, **_kwargs: {"status": "unknown", "error": "indeterminate"})
    non_term_out, _ = _invocation.execute_dispatch_unlocked(_types.ExecContext(state, promo_dir), res_ticket)
    assert non_term_out.needs_reconciliation is True


def _install_timeout_backend(tmp_path, monkeypatch):
    bin_dir = tmp_path / "timeout-bin"
    bin_dir.mkdir()
    mode_file = tmp_path / "behavior.txt"
    started_file = tmp_path / "started.txt"
    after_sleep_file = tmp_path / "after-sleep.txt"

    write_stub_cli(
        bin_dir,
        "codex",
        f"""import json, os, pathlib, sys, time
_ = sys.stdin.read()
mode = pathlib.Path({str(mode_file)!r}).read_text(encoding="utf-8").strip()
with pathlib.Path({str(started_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write(f"{{os.getpid()}}\\n")
out_path = pathlib.Path(sys.argv[sys.argv.index("--output-last-message") + 1])
if mode == "continuous":
    # Emit continuous output for 1.8s (> 1s inactivity_timeout_seconds) without exceeding wall_seconds
    for idx in range(7):
        print(json.dumps({{"type": "item.progress", "tick": idx}}), flush=True)
        time.sleep(0.25)
elif mode == "silent":
    time.sleep(15)
    pathlib.Path({str(after_sleep_file)!r}).write_text("reached", encoding="utf-8")
    raise SystemExit(9)
elif mode == "stop":
    time.sleep(120)
    pathlib.Path({str(after_sleep_file)!r}).write_text("reached", encoding="utf-8")
    raise SystemExit(9)
elif mode == "hard_cap":
    for idx in range(15):
        print(json.dumps({{"type": "item.progress", "tick": idx}}), flush=True)
        time.sleep(0.2)
out_path.write_text(
    json.dumps({{"summary": "Continuous leaf finished", "artifacts": {{"response": {REPORT_RESPONSE!r}}}}}),
    encoding="utf-8",
)
print(json.dumps({{"type": "turn.completed"}}), flush=True)
""",
    )
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex-home"))
    return mode_file, started_file, after_sleep_file


@pytest.mark.skipif(os.name == "nt", reason="POSIX subprocess inactivity and cancellation verification")
def test_inactivity_vs_hard_timeout_and_live_stop_three_way_proof(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    release_native_stop,
):
    state, _ = _make_project(tmp_path, "ap-proj")
    mode_file, started_file, after_sleep_file = _install_timeout_backend(tmp_path, monkeypatch)

    # Pure unit check: wall_seconds > 3600 with unset leaf_timeout_seconds stays timeout=None (never trips 3600s limit)
    assert _tickets.compute_leaf_timeouts(
        {"wall_seconds": 7200, "inactivity_timeout_seconds": 600, "leaf_timeout_seconds": None},
        7200.0,
    ) == (None, 7200.0, 600)

    # 1) Continuous output past inactivity_timeout_seconds=1 completes successfully (not killed as hard timeout!)
    mode_file.write_text("continuous", encoding="utf-8")
    run_ok = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": "evidence-report",
            "mode": "text-only", "goal": "Prove continuous output survives past inactivity_timeout_seconds",
            "auto_accept": True,
            "budget": {"wall_seconds": 30, "inactivity_timeout_seconds": 1, "max_rounds": 1},
            "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "xhigh",
                        "allow_provider_switch": True, "backend_reason": "test"},
        },
    )
    assert run_ok["status"] == "completed"
    assert run_ok["acceptance_report"]["all_reviews_approved"] is False
    assert run_ok["config"]["budget"]["leaf_timeout_seconds"] is None
    assert run_ok["config"]["budget"]["inactivity_timeout_seconds"] == 1
    leaf_state_ok = run_ok["node_states"]["root/author"]
    assert leaf_state_ok["status"] == "completed"
    assert leaf_state_ok["timeout_reason"] is None
    observed_ok = run_inspection.inspect_run(state, "ap-proj", leaf_state_ok["last_run_id"])
    assert observed_ok["run"]["status"] == "succeeded"
    assert observed_ok["run"]["inactivity_timeout"] == 1

    # 2) Silent/hung leaf exceeds inactivity_timeout_seconds=1 and fails cleanly with inactivity timeout receipt
    mode_file.write_text("silent", encoding="utf-8")
    run_silent = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": "evidence-report",
            "mode": "text-only", "goal": "Prove silent leaf triggers inactivity timeout",
            "budget": {"wall_seconds": 30, "inactivity_timeout_seconds": 1, "max_rounds": 1},
            "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "xhigh",
                        "allow_provider_switch": True, "backend_reason": "test"},
        },
    )
    assert not after_sleep_file.exists()
    assert run_silent["status"] == "failed"
    assert "inactivity" in (run_silent["stop_reason"] or "")
    leaf_state_silent = run_silent["node_states"]["root/author"]
    assert leaf_state_silent["status"] == "failed"
    assert leaf_state_silent["timeout_reason"] == "inactivity"
    observed_silent = run_inspection.inspect_run(state, "ap-proj", leaf_state_silent["last_run_id"])
    assert observed_silent["run"]["status"] == "timed_out"
    assert observed_silent["run"]["timeout_reason"] == "inactivity"
    silent_events = engine.read_run_events(state, run_silent["run_id"])["events"]
    assert any(
        ev["event"] == "leaf_failed"
        and ev["details"].get("status") == "timed_out"
        and ev["details"].get("timeout_reason") == "inactivity"
        for ev in silent_events
    )

    # 3) Live stop_run cancels an in-flight leaf immediately without waiting for inactivity or wall timeout
    started_file.unlink()
    mode_file.write_text("stop", encoding="utf-8")
    run_stop = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": "evidence-report",
            "mode": "text-only", "goal": "Prove live STOP cancels immediately",
            "budget": {"wall_seconds": 60, "inactivity_timeout_seconds": 30, "max_rounds": 1},
            "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "xhigh",
                        "allow_provider_switch": True, "backend_reason": "test"},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    t_adv = threading.Thread(target=engine.advance_run, args=(state, run_stop["run_id"]), daemon=True)
    t_adv.start()
    wait_deadline = time.monotonic() + 30.0
    while time.monotonic() < wait_deadline:
        if started_file.exists() and started_file.read_text(encoding="utf-8").strip():
            break
        time.sleep(0.025)
    else:
        pytest.fail("Native leaf did not publish its PID")
    ack = engine.stop_run(state, run_stop["run_id"], reason="Immediate operator halt")
    assert ack["status"] == "stopping"
    assert t_adv.is_alive()
    pid = int(started_file.read_text(encoding="utf-8"))
    os.kill(pid, 0)
    release_native_stop.set()
    t_adv.join(timeout=30.0)
    assert not t_adv.is_alive()
    assert not after_sleep_file.exists()
    native_id = ack["in_flight"]["agent_run_id"]
    assert run_inspection.inspect_run(state, "ap-proj", native_id)["run"]["status"] == "cancelled"
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    final_stop = engine.inspect_run(state, run_stop["run_id"])
    assert final_stop["status"] == "stopped"
    assert final_stop["stop_reason"] == "Immediate operator halt"

    # 4) Backward-compatible explicit leaf_timeout_seconds still enforces a per-leaf hard wall cap
    mode_file.write_text("hard_cap", encoding="utf-8")
    run_cap = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": "evidence-report",
            "mode": "text-only", "goal": "Honor explicit leaf_timeout_seconds hard cap",
            "budget": {
                "wall_seconds": 30,
                "inactivity_timeout_seconds": 10,
                "leaf_timeout_seconds": 1,
                "max_rounds": 1,
            },
            "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "xhigh",
                        "allow_provider_switch": True, "backend_reason": "test"},
        },
    )
    assert run_cap["status"] == "failed"
    assert run_cap["node_states"]["root/author"]["timeout_reason"] == "leaf_timeout"


def test_bounded_parallel_dag_execution_and_concurrency_cap(tmp_path: Path):
    state, _ = _make_project(tmp_path, "ap-proj")
    wf = install_training_dag(state, tmp_path, require_flow_map=False)

    design_started = threading.Event()
    profile_started = threading.Event()
    phases: list[tuple[str, str]] = []
    phase_lock = threading.Lock()
    active_count = [0]
    max_active = [0]

    def parallel_runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        with phase_lock:
            phases.append((short, "start"))
            active_count[0] += 1
            max_active[0] = max(max_active[0], active_count[0])
        try:
            if short == "analysis/design":
                design_started.set()
                assert profile_started.wait(timeout=30)
            elif short == "analysis/profile":
                profile_started.set()
                assert design_started.wait(timeout=30)
            return {
                "status": "succeeded",
                "result": {"summary": f"done {short}", "verdict": "approve"},
            }
        finally:
            with phase_lock:
                phases.append((short, "finish"))
                active_count[0] -= 1

    run = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": wf,
            "goal": "Verify bounded parallel DAG execution",
            "auto_accept": True,
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
        },
        options=engine.StartOptions(leaf_runner=parallel_runner),
    )
    assert run["status"] == "completed"
    assert max_active[0] == 2
    for sibling in ("analysis/design", "analysis/profile"):
        assert phases.index(("flow/map", "finish")) < phases.index((sibling, "start"))
        assert phases.index((sibling, "finish")) < phases.index(("kernel/assess", "start"))
    assert phases.index(("kernel/assess", "finish")) < phases.index(("measurement/review", "start"))
    for leaf in run["leaves"]:
        nstate = run["node_states"][leaf["path"]]
        assert nstate["status"] == "completed"
        assert nstate["last_run_id"]
        assert nstate["last_input_digest"]
        assert nstate["output_sha256"]

    # Verify max_concurrency bounds four independent reviews to two active leaves.
    rev_barrier = threading.Barrier(2, timeout=30)

    def review_runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        rev_barrier.wait()
        return {"status": "succeeded", "result": {"summary": f"reviewed {short}", "verdict": "approve", "artifacts": CLEAN_REVIEW}}

    rev_run = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": "engineering-review",
            "goal": "Bound 4-way review to max_concurrency=2",
            "auto_accept": True,
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
        },
        options=engine.StartOptions(leaf_runner=review_runner),
    )
    assert rev_run["status"] == "completed"
    outstanding = set()
    completed = set()
    dispatched = []
    for event in engine.read_run_events(state, rev_run["run_id"])["events"]:
        if event["event"] == "leaf_dispatched":
            dispatched.append(event["details"]["short_node"])
            outstanding.add(event["details"]["node"])
            assert len(outstanding) <= 2
        elif event["event"] == "leaf_completed":
            node = event["details"]["node"]
            outstanding.remove(node)
            completed.add(node)
    assert not outstanding
    assert len(completed) == 4
    assert dispatched == ["architecture", "correctness", "code-quality", "test-quality"]

    for bad_conc in (0, -1, 9, True):
        with pytest.raises(ValueError, match="max_concurrency"):
            profiles.normalize_config({
                "project": "ap-proj",
                "workflow": "test-training-dag",
                "budget": {"max_concurrency": bad_conc},
            })


def test_parallel_checkpoint_settling_and_live_stop(tmp_path: Path):
    state, _ = _make_project(tmp_path, "ap-proj")
    wf = install_training_dag(state, tmp_path, require_flow_map=False)
    wait_seconds = 20.0

    # 1) After checkpoint on one parallel sibling settles the other sibling deterministically before pausing
    design_committed = threading.Event()
    called_after_cp: list[str] = []

    def settling_runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        called_after_cp.append(short)
        if short == "analysis/design":
            return {"status": "succeeded", "result": {"summary": "design fast", "verdict": "approve"}}
        if short == "analysis/profile":
            assert design_committed.wait(timeout=wait_seconds), "Design leaf did not finish"
            return {"status": "succeeded", "result": {"summary": "profile settled", "verdict": "approve"}}
        return {"status": "succeeded", "result": {"summary": f"ok {short}", "verdict": "approve"}}

    cp_run = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": wf,
            "goal": "Settle sibling before pausing at after checkpoint",
            "auto_accept": True,
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
            "checkpoints": {"analysis/design": {"mode": "human", "when": "after"}},
        },
        options=engine.StartOptions(
            leaf_runner=settling_runner, on_event=_make_node_commit_tracker("analysis/design", design_committed),
        ),
    )
    assert cp_run["status"] == "awaiting_decision"
    assert cp_run["pending_decision"]["short_node"] == "analysis/design"
    assert cp_run["pending_decision"]["phase"] == "after"
    assert cp_run["in_flight_leaves"] == []
    assert cp_run["node_states"]["root/analysis/profile"]["status"] == "completed"
    assert "kernel/assess" not in called_after_cp

    resumed_cp = engine.decide_run(
        state,
        cp_run["run_id"],
        "approve",
        engine.DecisionOptions(
            expected_decision_id=cp_run["pending_decision"]["decision_id"],
            leaf_runner=settling_runner,
        ),
    )
    assert resumed_cp["status"] == "completed"
    assert called_after_cp.count("analysis/profile") == 1

    # 2) Live STOP during parallel batch stops BOTH active leaves cleanly without deadlock or lost state
    both_in_flight = threading.Barrier(2, timeout=wait_seconds)
    parallel_ready = threading.Event()
    cleanup = threading.Event()
    stopped_leaves: list[str] = []
    stop_lock = threading.Lock()

    def stoppable_parallel_runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        if short == "flow/map":
            return {"status": "succeeded", "result": {"summary": "mapped"}}
        if short in ("analysis/design", "analysis/profile"):
            both_in_flight.wait()
            parallel_ready.set()
            while not cleanup.wait(timeout=0.015):
                if req["stop_requested"]():
                    with stop_lock:
                        stopped_leaves.append(short)
                    return {"status": "cancelled", "error": f"stopped {short}"}
            return {"status": "failed", "error": f"Test exited before {short} observed STOP"}
        raise AssertionError(f"Unexpected downstream leaf after stop: {short}")

    stop_run_init = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": wf,
            "goal": "Live STOP during parallel batch",
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    t_par = threading.Thread(
        target=engine.advance_run,
        args=(state, stop_run_init["run_id"]),
        kwargs={"leaf_runner": stoppable_parallel_runner},
        daemon=True,
    )
    t_par.start()
    try:
        assert parallel_ready.wait(timeout=wait_seconds), "Both leaves must run before STOP"
        live_state = engine.inspect_run(state, stop_run_init["run_id"])
        assert len(live_state["in_flight_leaves"]) == 2
        stop_ack = engine.stop_run(state, stop_run_init["run_id"], reason="Stop parallel batch")
        assert stop_ack["status"] == "stopping"
        t_par.join(timeout=wait_seconds)
        assert not t_par.is_alive(), "The driver did not finish after STOP"
    finally:
        cleanup.set()
        t_par.join(timeout=wait_seconds)
    assert sorted(stopped_leaves) == ["analysis/design", "analysis/profile"]
    final_par = engine.inspect_run(state, stop_run_init["run_id"])
    assert final_par["status"] == "stopped"
    assert final_par["stop_reason"] == "Stop parallel batch"
    assert final_par["in_flight_leaves"] == []
    assert final_par["in_flight"] is None
    assert final_par["node_states"]["root/flow/map"]["status"] == "completed"
    assert final_par["node_states"]["root/kernel/assess"]["status"] == "pending"


def test_parallel_planner_json_repair_keeps_healthy_reader(tmp_path: Path):
    state, _ = _make_project(tmp_path, "ap-proj")
    workflow = install_training_dag(state, tmp_path, require_flow_map=False)
    failed = threading.Event()
    attempts = []

    def on_event(event):
        if event["event"] == "leaf_failed":
            failed.set()

    def runner(req):
        path = req["leaf"]["short_path"]
        attempts.append(path)
        if path == "analysis/design" and attempts.count(path) == 1:
            return {"status": "succeeded", "result": {"artifacts": {"response": '{"x":1 "y":2}'}}}
        if path == "analysis/profile":
            assert failed.wait(10)
            if _wait_until_stopped(req["stop_requested"], timeout=0.2):
                return {"status": "cancelled", "error": "sibling cancelled"}
        return {"status": "succeeded", "result": {"summary": path, "verdict": "approve", "artifacts": {"response": "{}"}}}

    run = engine.start_run(
        state, raw_config={"project": "ap-proj", "workflow": workflow, "goal": "Repair a planner response",
                           "auto_accept": True, "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1}},
        options=engine.StartOptions(leaf_runner=runner, on_event=on_event),
    )
    assert run["status"] == "completed", run.get("stop_reason")
    assert attempts.count("analysis/design") == 2
    assert attempts.count("analysis/profile") == attempts.count("kernel/assess") == attempts.count("measurement/review") == 1


def test_parallel_sibling_failure_cancels_peer_and_preserves_root_cause(tmp_path: Path):
    state, _ = _make_project(tmp_path, "ap-proj")
    wf = install_training_dag(state, tmp_path, require_flow_map=False)
    barrier = threading.Barrier(2, timeout=4.0)
    peer_cancelled = [False]

    def failing_parallel_runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        if short == "flow/map":
            return {"status": "succeeded", "result": {"summary": "flow ok"}}
        if short == "analysis/design":
            barrier.wait()
            return {"status": "timed_out", "timeout_reason": "inactivity", "error": "silent design leaf"}
        if short == "analysis/profile":
            barrier.wait()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if req["stop_requested"]():
                    peer_cancelled[0] = True
                    return {"status": "cancelled", "error": "cancelled due to sibling failure"}
                time.sleep(0.015)
            return {"status": "succeeded", "result": {"summary": "should have cancelled"}}
        raise AssertionError(f"Unexpected leaf after parallel failure: {short}")

    failed = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": wf,
            "goal": "Cancel healthy peer when sibling fails",
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
        },
        options=engine.StartOptions(leaf_runner=failing_parallel_runner),
    )
    assert peer_cancelled[0] is True
    assert failed["status"] == "failed"
    assert "analysis/design" in (failed["stop_reason"] or "")
    assert "silent design leaf" in (failed["stop_reason"] or "")
    assert failed["node_states"]["root/analysis/design"]["timeout_reason"] == "inactivity"
    assert failed["in_flight_leaves"] == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX subprocess stub for parallel lost-parent reconciliation")
def test_parallel_lost_parent_partial_promotion_and_tui_live_poller(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _make_project(tmp_path, "ap-proj")
    install_training_dag(state, tmp_path / "workflows")
    bin_dir = tmp_path / "rec-bin"
    bin_dir.mkdir()
    starts_file = tmp_path / "rec-starts.txt"
    write_stub_cli(
        bin_dir,
        "codex",
        f"""import json, pathlib, sys
with pathlib.Path({str(starts_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write("1\\n")
prompt = sys.stdin.read()
target = next((line.split()[2] for line in prompt.splitlines() if line.startswith("Target Leaf: ")), "")
response = {DEMO_FLOW_MAP_RESPONSE!r} if target == "root/flow/map" else "ok"
out_path = pathlib.Path(sys.argv[sys.argv.index("--output-last-message") + 1])
out_path.write_text(json.dumps({{"summary": "Promoted parallel leaf", "artifacts": {{"response": response}}}}), encoding="utf-8")
print(json.dumps({{"type": "turn.completed"}}))
""",
    )
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex-home"))

    # Complete flow/map, then pre-dispatch both analysis/design + analysis/profile under the coordinator lock
    run = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": "test-training-dag",
            "mode": "text-only", "goal": "Parallel lost-parent partial promotion",
            "human_gates": ["kernel/assess"],
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
            "inputs": {
                "extra": {
                    "baseline": {"raw_sha256": DEMO_BASELINE_SHA},
                    "source": {"source_sha256": DEMO_SOURCE_SHA},
                },
            },
            "routing": {
                "backend": "codex",
                "model": "gpt-6.2-sol",
                "effort": "max",
                "allow_provider_switch": True,
                "backend_reason": "Use the controlled Codex process for recovery verification",
            },
        },
        options=engine.StartOptions(auto_advance=False),
    )
    run_dir = state.root / "autopilot" / "runs" / run["run_id"]
    ctx = _types.ExecContext(state, run_dir)
    parallel_batch = _interrupt_after_booking(ctx, run["run_id"], "root/analysis/design")
    assert [t.leaf["short_path"] for t in parallel_batch] == ["analysis/design", "analysis/profile"]
    design_ticket, profile_ticket = parallel_batch
    res_design = agent_runs.run_input(
        state,
        "ap-proj",
        design_ticket.input_dir,
        timeout=15,
        backend=design_ticket.routing["backend"],
        model=design_ticket.routing["model"],
        effort=design_ticket.routing["effort"],
        reason=design_ticket.routing["backend_reason"],
        allow_provider_switch=design_ticket.routing["allow_provider_switch"],
        mode=design_ticket.mode,
        input_digest=design_ticket.input_digest,
        run_id=design_ticket.agent_run_id,
    )
    assert res_design["status"] == "succeeded"
    assert len(starts_file.read_text(encoding="utf-8").splitlines()) == 2

    # Next advance promotes analysis/design WITHOUT re-spawning, keeps analysis/profile in_flight, holds needs_reconciliation
    partial = engine.advance_run(state, run["run_id"])
    assert partial["status"] == "needs_reconciliation"
    assert partial["node_states"]["root/analysis/design"]["status"] == "completed"
    assert len(partial["in_flight_leaves"]) == 1
    assert partial["in_flight_leaves"][0]["short_node"] == "analysis/profile"
    assert len(starts_file.read_text(encoding="utf-8").splitlines()) == 2

    # Complete the original analysis/profile attempt -> next advance promotes it and pauses before kernel/assess with 0 extra spawns
    res_profile = agent_runs.run_input(
        state,
        "ap-proj",
        profile_ticket.input_dir,
        timeout=15,
        backend="codex",
        model="gpt-6.2-sol",
        mode="text-only",
        input_digest=profile_ticket.input_digest,
        run_id=profile_ticket.agent_run_id,
    )
    assert res_profile["status"] == "succeeded"
    promoted = engine.advance_run(state, run["run_id"])
    assert promoted["status"] == "awaiting_decision"
    assert promoted["pending_decision"]["short_node"] == "kernel/assess"
    assert promoted["in_flight_leaves"] == []
    assert len(starts_file.read_text(encoding="utf-8").splitlines()) == 3

    # Exercise TUI incremental live poller directly without requiring prompt_toolkit TTY
    supervisor.open_session(state, supervisor.OpenSessionOptions(session_id="tui-poll-1", run_id=run["run_id"]))
    tui_sess = tui.TuiSession(
        state,
        tui.TuiLaunchConfig(project="ap-proj", supervisor_session="tui-poll-1"),
        color=False,
    )
    appended: list[str] = []
    invalidations = [0]

    class _FakeApp:
        def invalidate(self) -> None:
            invalidations[0] += 1

    cursor = _tui_progress.AutopilotPollCursor(run_id=run["run_id"])
    asyncio.run(tui._poll_autopilot_events_once(tui_sess, cursor, appended.append, _FakeApp()))
    assert len(appended) == 1
    assert "checkpoint_waiting" in appended[0]
    assert cursor.seq > 0
    assert invalidations[0] == 1
    # Second poll with no new events appends nothing
    asyncio.run(tui._poll_autopilot_events_once(tui_sess, cursor, appended.append, _FakeApp()))
    assert len(appended) == 1


def test_resume_reconciliation_and_crash_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _make_project(tmp_path, "ap-proj")
    install_training_dag(state, tmp_path / "workflows")
    wf = install_training_dag(state, tmp_path, require_flow_map=False)

    # Sibling cancelled by batch_abort during needs_reconciliation resets to pending so DAG completes on recovery.
    rec_run = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": wf,
            "mode": "text-only", "goal": "Recover after parallel needs_reconciliation",
            "auto_accept": True,
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    def record_result(binding, role, prompt, _working, output, *args, **kwargs):
        output.mkdir()
        protocol = output.with_suffix(".protocol")
        protocol.mkdir()
        (protocol / "prompt.txt").write_bytes(prompt.encode())
        result = {"summary": "Recovered original", "artifacts": {"response": "ok"}}
        if role == "reviewer":
            result["decision"] = "approve"
        raw = json.dumps(result).encode()
        (output / "result.json").write_bytes(raw)
        doc = {"status": "succeeded", "result_sha256": hashlib.sha256(raw).hexdigest()}
        return agent_runs.agents.record_telemetry(
            doc, output, agent_runs.agents.agent_backends.for_binding(binding),
        )

    monkeypatch.setattr(agent_runs.agents, "invoke", record_result)
    original_run_input = agent_runs.run_input

    def mixed_batch_run(_state: State, _proj: str, _src: Path, **kwargs: Any) -> dict[str, Any]:
        node = json.loads((_src / "request.json").read_bytes())["instance"]
        if node == "root/flow/map":
            return original_run_input(_state, _proj, _src, **kwargs)
        if node == "root/analysis/design":
            assert original_run_input(_state, _proj, _src, **kwargs)["status"] == "succeeded"
            return {"status": "unknown", "error": "indeterminate design attempt"}
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if kwargs["stop_requested"]():
                return {"status": "cancelled", "error": "cancelled by sibling abort"}
            time.sleep(0.01)
        return {"status": "succeeded"}

    with monkeypatch.context() as interrupted:
        interrupted.setattr(agent_runs, "run_input", mixed_batch_run)
        mid_doc = engine.advance_run(state, rec_run["run_id"])
    assert mid_doc["status"] == "needs_reconciliation"
    assert mid_doc["node_states"]["root/analysis/profile"]["status"] == "pending"

    # Once design resolves on disk, next advance promotes design, runs profile, and completes the workflow.
    recovered = engine.advance_run(state, rec_run["run_id"])
    assert recovered["status"] == "completed"
    assert recovered["node_states"]["root/analysis/profile"]["status"] == "completed"

    # Crash after one parallel leaf committed failed (inactivity) and before finalize_batch_locked must fail closed
    # without dispatching downstream leaves.
    crash_run = engine.start_run(
        state,
        raw_config={
            "project": "ap-proj",
            "workflow": wf,
            "mode": "text-only", "goal": "Preserve root-cause failure across crash recovery",
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    crash_dir = state.root / "autopilot" / "runs" / crash_run["run_id"]
    crash_ctx = _types.ExecContext(state, crash_dir)
    c_design, c_profile = _interrupt_after_booking(crash_ctx, crash_run["run_id"], "root/analysis/design")
    with _store.state_lock(crash_dir):
        _, c_state = _store.load_run_state(state, crash_run["run_id"])
        _scheduler.commit_single_leaf_in_batch_locked(
            crash_ctx,
            c_state,
            c_design,
            _types.LeafOutcome(
                status="timed_out",
                summary="inactivity timeout after 2s without output",
                verdict=None,
                output_sha256=None,
                response_excerpt=None,
                error="inactivity timeout after 2s without output",
                timeout_reason="inactivity",
            ),
            2.0,
        )
    monkeypatch.setattr(
        run_inspection,
        "inspect_run",
        lambda *_a, **_k: {
            "run": {"status": "succeeded", "input_digest": c_profile.input_digest, "result_sha256": "sha-prof"},
            "input": {"available": True},
            "prompt": {"available": True},
            "result": {"available": True, "sha256": "sha-prof", "document": {"summary": "prof ok"}},
        },
    )
    unexpected_calls: list[str] = []
    crashed_final = engine.advance_run(
        state,
        crash_run["run_id"],
        leaf_runner=lambda r: unexpected_calls.append(r["leaf"]["short_path"]) or {"status": "succeeded"},
    )
    assert crashed_final["status"] == "failed"
    assert "analysis/design" in (crashed_final["stop_reason"] or "")
    assert "inactivity timeout" in (crashed_final["stop_reason"] or "")
    assert unexpected_calls == []

    # wall_timeout vs leaf_timeout binding check + checkpoint_scope for completed unsettled sibling
    assert _tickets.leaf_cap_is_binding({"leaf_timeout_seconds": 30}, remaining=5.0) is False
    assert _tickets.leaf_cap_is_binding({"leaf_timeout_seconds": 10}, remaining=30.0) is True
    out_wall = _outcomes.outcome_from_custom_runner(
        {"status": "timed_out"},
        "analyst",
        explicit_timeout=5,
        has_leaf_timeout_cap=False,
    )
    assert out_wall.timeout_reason == "wall_timeout"

    scope_run = engine.start_run(
        state,
        raw_config={"project": crash_run["config"]["project"], "workflow": "test-training-dag", "goal": "Scope check"},
        options=engine.StartOptions(auto_advance=False),
    )
    scope_dir = state.root / "autopilot" / "runs" / scope_run["run_id"]
    scope_doc = engine.inspect_run(state, scope_run["run_id"])
    scope_doc["cursor"] = 1
    scope_doc["node_states"]["root/analysis/profile"]["status"] = "completed"
    _store.save_run_state(scope_dir, scope_doc)
    scoped = engine.set_checkpoint(
        state,
        scope_run["run_id"],
        "analysis/profile",
        mode="human",
        options=engine.CheckpointOptions(when="after"),
    )
    assert scoped["checkpoint_changes"][-1]["applies_to"] == "current_round"


def _live_scheduler_threads() -> list[str]:
    return [t.name for t in threading.enumerate() if t.is_alive() and t.name.startswith(("ergora-leaf", "ergora-hb"))]


def test_asymmetric_dag_sliding_window_backfill_and_wall_clock(tmp_path: Path):
    state, _ = _make_project(tmp_path, "scheduler-project")
    workflow_id = install_asymmetric_dag_workflow(state, tmp_path)

    slow_c_started = threading.Event()
    fast_b_committed = threading.Event()
    slow_c_finished = threading.Event()
    tick = [1000.0]
    active_lock = threading.Lock()
    active_count = [0]
    max_active = [0]
    fast_b_saw_in_flight: list[str] = []

    def track_fast_b_commit(event: dict[str, Any]) -> None:
        if event.get("event") == "leaf_completed" and event.get("details", {}).get("short_node") == "fast-b":
            fast_b_committed.set()

    def asymmetric_runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        with active_lock:
            active_count[0] += 1
            max_active[0] = max(max_active[0], active_count[0])
        try:
            if short == "fast-a":
                assert slow_c_started.wait(timeout=5.0), "fast-a and slow-c must launch concurrently"
                tick[0] = 1001.0
            elif short == "fast-b":
                assert slow_c_started.is_set(), "slow-c must already be running when fast-b is backfilled"
                assert not slow_c_finished.is_set(), "fast-b must launch before slow-c finishes"
                live_doc = engine.inspect_run(state, req["run_id"])
                fast_b_saw_in_flight.extend(item["short_node"] for item in live_doc["in_flight_leaves"])
                tick[0] = 1003.0
            elif short == "slow-c":
                slow_c_started.set()
                # Deterministic proof: slow-c refuses to finish until fast-b has ALREADY been backfilled, completed, and committed!
                assert fast_b_committed.wait(timeout=5.0), "fast-b was not backfilled and committed while slow-c was in flight"
                tick[0] = 1005.0
                slow_c_finished.set()
            elif short == "final-join":
                assert fast_b_committed.is_set() and slow_c_finished.is_set()
                tick[0] = 1006.0
            else:
                raise AssertionError(f"Unexpected leaf: {short}")
            return {"status": "succeeded", "result": {"summary": f"{short} ok", "verdict": "approve"}}
        finally:
            with active_lock:
                active_count[0] -= 1

    run = engine.start_run(
        state,
        raw_config={
            "project": "scheduler-project",
            "workflow": workflow_id,
            "goal": "Prove sliding-window backfill for asymmetric DAG without wall-clock double-counting",
            "auto_accept": True,
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
        },
        options=engine.StartOptions(
            leaf_runner=asymmetric_runner,
            clock=lambda: tick[0],
            on_event=track_fast_b_commit,
            heartbeat_interval_seconds=0,
        ),
    )

    assert run["status"] == "completed"
    assert run["round"] == 1
    assert run["in_flight_leaves"] == []
    assert run["in_flight"] is None
    assert max_active[0] == 2
    assert sorted(fast_b_saw_in_flight) == ["fast-b", "slow-c"]

    for leaf_path in ("root/fast-a", "root/fast-b", "root/slow-c", "root/final-join"):
        nstate = run["node_states"][leaf_path]
        assert nstate["status"] == "completed"
        assert nstate["attempts"] == 1
        assert nstate["last_run_id"]
        assert nstate["last_input_digest"]
        assert nstate["output_sha256"]

    assert run["execution_elapsed_seconds"] == 6.0
    assert sum(run["node_states"][leaf["path"]]["elapsed_seconds"] for leaf in run["leaves"]) == 9.0

    # Event journal proves fast-b was both dispatched alongside slow-c AND completed strictly before slow-c
    events = engine.read_run_events(state, run["run_id"], after_seq=0, limit=200)["events"]
    fast_b_dispatch = next(
        ev for ev in events if ev["event"] == "leaf_dispatched" and ev["details"].get("short_node") == "fast-b"
    )
    assert sorted(fast_b_dispatch["details"]["active_leaves"]) == ["fast-b", "slow-c"]
    done = {ev["details"]["short_node"]: ev["seq"] for ev in events if ev["event"] == "leaf_completed"}
    final_join_dispatch = next(
        ev["seq"] for ev in events if ev["event"] == "leaf_dispatched" and ev["details"].get("short_node") == "final-join"
    )
    assert done["fast-a"] < fast_b_dispatch["seq"] < done["fast-b"] < done["slow-c"] < final_join_dispatch
    assert _live_scheduler_threads() == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable stub backend for process verification and cancellation")
@pytest.mark.parametrize("fault", ["prompt-capacity", "response-capacity", "upstream-tampered"])
def test_backfill_pre_dispatch_rejection_reconciles_in_flight_leaf(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
):
    state, _ = _make_project(tmp_path, "scheduler-project")
    workflow_id = install_asymmetric_dag_workflow(state, tmp_path)
    bin_dir = tmp_path / "backend-bin"
    bin_dir.mkdir()
    capacity = 64_000
    response_bytes = {"prompt-capacity": capacity - 512, "response-capacity": capacity + 1}.get(fault, 200)
    slow_started_file = tmp_path / "slow-c.started"
    slow_after_sleep_file = tmp_path / "slow-c.after_sleep"
    phantom_spawn_file = tmp_path / "phantom.spawn"

    write_stub_cli(
        bin_dir,
        "codex",
        f"""import json, pathlib, sys, time
prompt = sys.stdin.read()
target = next(line.split()[2] for line in prompt.splitlines() if line.startswith("Target Leaf: "))
out_path = pathlib.Path(sys.argv[sys.argv.index("--output-last-message") + 1])
if target == "root/slow-c":
    pathlib.Path({str(slow_started_file)!r}).write_text("started", encoding="utf-8")
    time.sleep(15)
    pathlib.Path({str(slow_after_sleep_file)!r}).write_text("leaked", encoding="utf-8")
    raise SystemExit(9)
if target == "root/fast-a":
    deadline = time.monotonic() + 10.0
    while not pathlib.Path({str(slow_started_file)!r}).exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    body = "x" * {response_bytes}
    out_path.write_text(
        json.dumps({{"summary": "fast-a verified summary", "decision": "approve", "artifacts": {{"response": body}}}}),
        encoding="utf-8",
    )
    print(json.dumps({{"type": "turn.completed"}}), flush=True)
    raise SystemExit(0)
pathlib.Path({str(phantom_spawn_file)!r}).write_text(target, encoding="utf-8")
raise SystemExit(99)
""",
    )
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex-home"))

    def tamper_fast_a_on_commit(event: dict[str, Any]) -> None:
        if fault != "upstream-tampered":
            return
        if event.get("event") == "leaf_completed" and event.get("details", {}).get("short_node") == "fast-a":
            fast_a_run_id = event["details"]["agent_run_id"]
            res_path = state.root / "runs" / fast_a_run_id / "result.json"
            res_path.write_bytes(res_path.read_bytes() + b"\n")

    t0 = time.monotonic()
    run = engine.start_run(
        state,
        raw_config={
            "project": "scheduler-project",
            "workflow": workflow_id,
            "mode": "text-only", "goal": "Reject backfilled leaf at admission without leaking in-flight sibling",
            "auto_accept": True,
            "budget": {
                "wall_seconds": 60,
                "leaf_timeout_seconds": 20,
                "max_prompt_bytes": capacity,
                "max_concurrency": 2,
                "max_rounds": 2,
            },
            "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "xhigh",
                        "allow_provider_switch": True, "backend_reason": "test"},
        },
        options=engine.StartOptions(on_event=tamper_fast_a_on_commit, heartbeat_interval_seconds=0),
    )
    wall_observed = time.monotonic() - t0

    assert slow_started_file.exists()
    assert not slow_after_sleep_file.exists(), "In-flight slow-c subprocess was not terminated cleanly"
    assert not phantom_spawn_file.exists(), "Rejected fast-b or downstream leaf must never spawn"

    assert run["status"] == "failed"
    assert run["round"] == 1
    assert run["in_flight_leaves"] == []
    assert run["in_flight"] is None

    fast_a_state = run["node_states"]["root/fast-a"]
    fast_b_state = run["node_states"]["root/fast-b"]
    slow_c_state = run["node_states"]["root/slow-c"]
    join_state = run["node_states"]["root/final-join"]

    assert fast_a_state["status"] == "completed"
    assert fast_a_state["attempts"] == 1
    assert fast_b_state["attempts"] == 0
    assert fast_b_state["last_run_id"] is None
    assert fast_b_state["last_input_digest"] is None
    assert fast_b_state["status"] == "failed"
    assert join_state["attempts"] == 0
    assert join_state["status"] == "pending"

    # Original slow-c attempt is cleanly cancelled, committed, and auditable under agent_runs
    assert slow_c_state["attempts"] == 1
    assert slow_c_state["status"] == "cancelled"
    assert slow_c_state["last_run_id"]
    assert slow_c_state["last_input_digest"]
    inspected_slow = run_inspection.inspect_run(state, "scheduler-project", slow_c_state["last_run_id"])
    assert inspected_slow["run"]["status"] == "cancelled"

    # Zero phantom input directories created for rejected fast-b or final-join
    run_dir = state.root / "autopilot" / "runs" / run["run_id"]
    input_names = [child.name for child in (run_dir / "inputs").iterdir()]
    assert len(input_names) == 2
    assert all("fast-b" not in name and "final-join" not in name for name in input_names)

    expected_reason = {
        "prompt-capacity": "cannot fit its complete prompt",
        "response-capacity": "prompt limit",
        "upstream-tampered": "cannot verify upstream evidence",
    }[fault]
    assert "fast-b" in (run["stop_reason"] or "")
    assert expected_reason in (run["stop_reason"] or "")
    assert 0.0 < float(run["execution_elapsed_seconds"]) <= wall_observed + 0.5
    assert _live_scheduler_threads() == []


def _make_gate_runner(
    called: list[str],
    slow_started: threading.Event,
    fast_a_committed: threading.Event,
):
    def runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        called.append(short)
        if short == "fast-a":
            assert slow_started.wait(timeout=5.0)
            time.sleep(0.04)
        elif short == "slow-c":
            slow_started.set()
            assert fast_a_committed.wait(timeout=5.0)
            time.sleep(0.05)
        return {"status": "succeeded", "result": {"summary": f"{short} ok", "verdict": "approve"}}

    return runner


def _make_node_commit_tracker(target_short: str, event_flag: threading.Event):
    def on_event(event: dict[str, Any]) -> None:
        if event.get("event") == "leaf_completed" and event.get("details", {}).get("short_node") == target_short:
            event_flag.set()

    return on_event


def _wait_until_stopped(stop_fn, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if stop_fn():
            return True
        time.sleep(0.015)
    return False


def test_sliding_window_before_checkpoint_on_backfill(tmp_path: Path):
    state, _ = _make_project(tmp_path, "scheduler-project")
    workflow_id = install_asymmetric_dag_workflow(state, tmp_path)
    slow_started = threading.Event()
    fast_a_committed = threading.Event()
    called: list[str] = []
    runner = _make_gate_runner(called, slow_started, fast_a_committed)

    paused = engine.start_run(
        state,
        raw_config={
            "project": "scheduler-project",
            "workflow": workflow_id,
            "goal": "Respect before checkpoint on backfilled successor",
            "auto_accept": True,
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
            "checkpoints": {"fast-b": {"mode": "human", "when": "before"}},
        },
        options=engine.StartOptions(
            leaf_runner=runner,
            on_event=_make_node_commit_tracker("fast-a", fast_a_committed),
            heartbeat_interval_seconds=0,
        ),
    )
    assert paused["status"] == "awaiting_decision"
    assert paused["round"] == 1
    assert paused["pending_decision"]["short_node"] == "fast-b"
    assert paused["pending_decision"]["phase"] == "before"
    assert paused["in_flight_leaves"] == []
    assert paused["node_states"]["root/fast-a"]["status"] == "completed"
    assert paused["node_states"]["root/slow-c"]["status"] == "completed"
    assert paused["node_states"]["root/fast-b"]["attempts"] == 0
    assert "fast-b" not in called
    resumed = engine.decide_run(
        state,
        paused["run_id"],
        "approve",
        engine.DecisionOptions(
            expected_decision_id=paused["pending_decision"]["decision_id"],
            leaf_runner=runner,
            heartbeat_interval_seconds=0,
        ),
    )
    assert resumed["status"] == "completed"
    assert all(resumed["node_states"][leaf["path"]]["attempts"] == 1 for leaf in resumed["leaves"])
    assert _live_scheduler_threads() == []


def test_sliding_window_after_checkpoint_blocks_backfill(tmp_path: Path):
    state, _ = _make_project(tmp_path, "scheduler-project")
    workflow_id = install_asymmetric_dag_workflow(state, tmp_path)
    slow_started = threading.Event()
    fast_a_committed = threading.Event()
    called: list[str] = []
    runner = _make_gate_runner(called, slow_started, fast_a_committed)

    paused = engine.start_run(
        state,
        raw_config={
            "project": "scheduler-project",
            "workflow": workflow_id,
            "goal": "Respect after checkpoint on fast branch before backfilling successor",
            "auto_accept": True,
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
            "checkpoints": {"fast-a": {"mode": "human", "when": "after"}},
        },
        options=engine.StartOptions(
            leaf_runner=runner,
            on_event=_make_node_commit_tracker("fast-a", fast_a_committed),
            heartbeat_interval_seconds=0,
        ),
    )
    assert paused["status"] == "awaiting_decision"
    assert paused["round"] == 1
    assert paused["pending_decision"]["short_node"] == "fast-a"
    assert paused["pending_decision"]["phase"] == "after"
    assert paused["in_flight_leaves"] == []
    assert paused["node_states"]["root/slow-c"]["status"] == "completed"
    assert paused["node_states"]["root/fast-b"]["attempts"] == 0
    assert "fast-b" not in called
    resumed = engine.decide_run(
        state,
        paused["run_id"],
        "approve",
        engine.DecisionOptions(
            expected_decision_id=paused["pending_decision"]["decision_id"],
            leaf_runner=runner,
            heartbeat_interval_seconds=0,
        ),
    )
    assert resumed["status"] == "completed"
    assert all(resumed["node_states"][leaf["path"]]["attempts"] == 1 for leaf in resumed["leaves"])
    assert _live_scheduler_threads() == []


def test_sliding_window_live_stop_mid_backfill(tmp_path: Path):
    state, _ = _make_project(tmp_path, "scheduler-project")
    workflow_id = install_asymmetric_dag_workflow(state, tmp_path)
    slow_started = threading.Event()
    backfill_active = threading.Event()
    cancelled: list[str] = []
    cancel_lock = threading.Lock()

    def stop_mid_backfill_runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        if short == "fast-a":
            assert slow_started.wait(timeout=5.0)
            return {"status": "succeeded", "result": {"summary": "fast-a done", "verdict": "approve"}}
        if short not in ("slow-c", "fast-b"):
            raise AssertionError(f"Unexpected downstream leaf after STOP: {short}")
        (slow_started if short == "slow-c" else backfill_active).set()
        if _wait_until_stopped(req["stop_requested"]):
            with cancel_lock:
                cancelled.append(short)
            return {"status": "cancelled", "error": f"stopped {short}"}
        return {"status": "succeeded", "result": {"summary": "unexpected finish"}}

    stop_init = engine.start_run(
        state,
        raw_config={
            "project": "scheduler-project",
            "workflow": workflow_id,
            "goal": "Live STOP while backfilled leaf and slow sibling are both active",
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 2},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    t_stop = threading.Thread(
        target=engine.advance_run,
        args=(state, stop_init["run_id"]),
        kwargs={"leaf_runner": stop_mid_backfill_runner},
        daemon=True,
    )
    t_stop.start()
    assert backfill_active.wait(timeout=5.0)
    live_mid = engine.inspect_run(state, stop_init["run_id"])
    assert sorted(item["short_node"] for item in live_mid["in_flight_leaves"]) == ["fast-b", "slow-c"]
    stop_ack = engine.stop_run(state, stop_init["run_id"], reason="Operator halted mid-backfill")
    assert stop_ack["status"] == "stopping"
    t_stop.join(timeout=5.0)
    assert not t_stop.is_alive()
    assert sorted(cancelled) == ["fast-b", "slow-c"]
    stopped_final = engine.inspect_run(state, stop_init["run_id"])
    assert stopped_final["status"] == "stopped"
    assert stopped_final["stop_reason"] == "Operator halted mid-backfill"
    assert stopped_final["round"] == 1
    assert stopped_final["in_flight_leaves"] == []
    assert stopped_final["node_states"]["root/fast-a"]["status"] == "completed"
    assert stopped_final["node_states"]["root/final-join"]["attempts"] == 0
    assert _live_scheduler_threads() == []


def test_sliding_window_wall_budget_exhaustion_during_backfill(tmp_path: Path):
    state, _ = _make_project(tmp_path, "scheduler-project")
    workflow_id = install_asymmetric_dag_workflow(state, tmp_path)
    tick = [1000.0]
    slow_started = threading.Event()

    def budget_exhaust_runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        if short == "fast-a":
            assert slow_started.wait(timeout=5.0)
            tick[0] = 1009.5
            return {"status": "succeeded", "result": {"summary": "fast-a done", "verdict": "approve"}}
        if short == "slow-c":
            slow_started.set()
            if _wait_until_stopped(req["stop_requested"]):
                return {"status": "cancelled", "error": "cancelled on budget exhaustion"}
            return {"status": "succeeded", "result": {"summary": "should have cancelled"}}
        raise AssertionError(f"Leaf {short} must not start after wall_seconds exhaustion")

    budget_run = engine.start_run(
        state,
        raw_config={
            "project": "scheduler-project",
            "workflow": workflow_id,
            "goal": "Exhaust wall_seconds during backfill",
            "budget": {"wall_seconds": 10, "max_concurrency": 2, "max_rounds": 2},
        },
        options=engine.StartOptions(
            leaf_runner=budget_exhaust_runner,
            clock=lambda: tick[0],
            heartbeat_interval_seconds=0,
        ),
    )
    assert budget_run["status"] == "awaiting_decision"
    assert budget_run["pending_decision"]["options"] == ["extend", "abort"]
    assert budget_run["round"] == 1
    assert "budget_exhausted" in (budget_run["stop_reason"] or "")
    assert budget_run["in_flight_leaves"] == []
    assert budget_run["node_states"]["root/fast-b"]["attempts"] == 0
    assert budget_run["node_states"]["root/slow-c"]["status"] == "cancelled"
    assert budget_run["execution_elapsed_seconds"] == 9.5
    assert _live_scheduler_threads() == []


def test_sliding_window_round_transition_request_changes(tmp_path: Path):
    state, _ = _make_project(tmp_path, "scheduler-project")
    workflow_id = install_asymmetric_dag_workflow(state, tmp_path)
    round_events = {1: (threading.Event(), threading.Event()), 2: (threading.Event(), threading.Event())}

    sizes = {}

    def multi_round_runner(req: dict[str, Any]) -> dict[str, Any]:
        sizes[req["round"], req["leaf"]["path"]] = (req["input_dir"] / "prompt.txt").stat().st_size
        short = req["leaf"]["short_path"]
        rnd = int(req["round"])
        slow_ev, fast_b_ev = round_events[rnd]
        if short == "fast-a":
            assert slow_ev.wait(timeout=5.0)
        elif short == "fast-b":
            fast_b_ev.set()
        elif short == "slow-c":
            slow_ev.set()
            assert fast_b_ev.wait(timeout=5.0)
        elif short == "final-join":
            verdict = "request-changes" if rnd == 1 else "approve"
            return {"status": "succeeded", "result": {"summary": f"round {rnd} {verdict}", "verdict": verdict}}
        return {"status": "succeeded", "result": {"summary": f"r{rnd}:{short}", "verdict": "approve"}}

    loop_run = engine.start_run(
        state,
        raw_config={
            "project": "scheduler-project",
            "workflow": workflow_id,
            "goal": "Clean round transition after sliding-window backfill",
            "auto_accept": True,
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 2},
        },
        options=engine.StartOptions(leaf_runner=multi_round_runner, heartbeat_interval_seconds=0),
    )
    assert loop_run["status"] == "completed"
    assert loop_run["round"] == 2
    assert len(loop_run["round_history"]) == 1
    assert loop_run["in_flight_leaves"] == []
    assert all(loop_run["node_states"][leaf["path"]]["attempts"] == 2 for leaf in loop_run["leaves"])
    completed = [event["details"] for event in engine.read_run_events(state, loop_run["run_id"])["events"]
                 if event["event"] == "leaf_completed"]
    assert len(completed) == len(sizes) == 2 * len(loop_run["leaves"])
    for entry in completed:
        size = sizes[entry["round"], entry["node"]]
        limit = loop_run["admission"]["prompt_budgets"][entry["node"]]["effective_limit_bytes"]
        assert entry["resource_meter"] == {"elapsed_wall_ms": round(entry["elapsed_seconds"] * 1000),
                                            "prompt_bytes": size, "prompt_headroom_bytes": limit - size,
                                            "round_index": entry["round"]}
    assert engine.inspect_run(state, loop_run["run_id"])["resource_meter"] == {
        "completed_leaves": len(sizes), "round_index": 2, "total_prompt_bytes": sum(sizes.values()),
        "attempt_total_leaf_wall_ms": sum(entry["resource_meter"]["elapsed_wall_ms"] for entry in completed),
        "total_leaf_wall_ms": sum(entry["resource_meter"]["elapsed_wall_ms"] for entry in completed),
    }
    assert _live_scheduler_threads() == []


def test_backfill_prepare_crossing_wall_budget_rejects_and_cleans_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _make_project(tmp_path, "scheduler-project")
    workflow_id = install_asymmetric_dag_workflow(state, tmp_path)
    tick = [1000.0]
    slow_started = threading.Event()
    observed_fast_b: list[dict[str, Any]] = []
    original_prepare = _dispatch.workflow_definitions.stage_manifest_input

    def slow_prepare(manifest: dict[str, Any], path: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        result = original_prepare(manifest, path, *args, **kwargs)
        if path == "root/fast-b":
            tick[0] = 1011.0
        return result

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        if short == "fast-a":
            assert slow_started.wait(timeout=5.0)
            tick[0] = 1004.0
            return {"status": "succeeded", "result": {"summary": "fast-a done", "verdict": "approve"}}
        if short == "slow-c":
            slow_started.set()
            if _wait_until_stopped(req["stop_requested"]):
                return {"status": "cancelled", "error": "cancelled on post-prepare budget exhaustion"}
            return {"status": "succeeded", "result": {"summary": "slow-c settled", "verdict": "approve"}}
        if short == "fast-b":
            observed_fast_b.append({"hard_timeout_seconds": req["hard_timeout_seconds"]})
        raise AssertionError(f"Unexpected leaf launch after wall deadline crossed: {short}")

    monkeypatch.setattr(_dispatch.workflow_definitions, "stage_manifest_input", slow_prepare)
    result = engine.start_run(
        state,
        raw_config={
            "project": "scheduler-project",
            "workflow": workflow_id,
            "goal": "Reject backfill when input preparation crosses wall_seconds deadline",
            "budget": {"wall_seconds": 10, "max_concurrency": 2, "max_rounds": 1},
        },
        options=engine.StartOptions(
            leaf_runner=runner,
            clock=lambda: tick[0],
            heartbeat_interval_seconds=0,
        ),
    )

    assert observed_fast_b == []
    assert result["status"] == "awaiting_decision"
    assert result["pending_decision"]["kind"] == "budget_exhausted"
    assert "budget_exhausted" in (result["stop_reason"] or "")
    assert result["in_flight_leaves"] == []
    assert result["execution_elapsed_seconds"] == 11.0
    fast_b_state = result["node_states"]["root/fast-b"]
    assert fast_b_state["attempts"] == 0
    assert fast_b_state["last_run_id"] is None
    assert fast_b_state["timeout_reason"] == "wall_timeout"
    assert result["node_states"]["root/slow-c"]["status"] == "cancelled"
    run_dir = state.root / "autopilot" / "runs" / result["run_id"]
    input_names = [child.name for child in (run_dir / "inputs").iterdir()]
    assert len(input_names) == 2
    assert all("fast-b" not in name for name in input_names)
    assert _live_scheduler_threads() == []


@pytest.mark.parametrize(("dispatch_at", "expected_timeout"), [(8, 2), (9, 1), (11, None)])
def test_backfill_prepare_clamps_hard_timeout_to_live_remaining(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dispatch_at: int,
    expected_timeout: int | None,
):
    state, _ = _make_project(tmp_path, "scheduler-project")
    workflow_id = install_asymmetric_dag_workflow(state, tmp_path)
    tick = [1000.0]
    slow_started = threading.Event()
    fast_b_launched = threading.Event()
    observed_timeouts: list[tuple[float, int | None]] = []
    original_prepare = _dispatch.workflow_definitions.stage_manifest_input

    def prepare_consuming_4s(manifest: dict[str, Any], path: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        result = original_prepare(manifest, path, *args, **kwargs)
        if path == "root/fast-b":
            tick[0] = 1008.0
        return result

    def observe_reservation(entry: dict[str, Any]) -> None:
        if entry["event"] == "leaf_dispatched" and entry["details"].get("node") == "root/fast-b":
            tick[0] = 1000.0 + dispatch_at

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        if short == "fast-a":
            assert slow_started.wait(timeout=20)
            tick[0] = 1004.0
        elif short == "fast-b":
            observed_timeouts.append((req["hard_timeout_seconds"], req["timeout"]))
            fast_b_launched.set()
        elif short == "slow-c":
            slow_started.set()
            if _sibling_timed_out(fast_b_launched, req):
                return {"status": "cancelled", "error": "stopped after the original sibling timed out"}
        return {"status": "succeeded", "result": {"summary": f"{short} ok", "verdict": "approve"}}

    monkeypatch.setattr(_dispatch.workflow_definitions, "stage_manifest_input", prepare_consuming_4s)
    result = engine.start_run(
        state,
        raw_config={
            "project": "scheduler-project",
            "workflow": workflow_id,
            "goal": "Clamp backfilled leaf hard_timeout_seconds to post-prepare live remaining wall time",
            "auto_accept": True,
            "budget": {"wall_seconds": 10, "leaf_timeout_seconds": 10, "max_concurrency": 2, "max_rounds": 1},
        },
        options=engine.StartOptions(
            leaf_runner=runner,
            clock=lambda: tick[0],
            heartbeat_interval_seconds=0,
            on_event=observe_reservation,
        ),
    )

    _check_backfill_launch_budget(result, expected_timeout, observed_timeouts)


def _check_backfill_launch_budget(result, expected_timeout, observed_timeouts):
    assert result["node_states"]["root/fast-b"]["attempts"] == 1
    if expected_timeout is None:
        assert result["status"] == "awaiting_decision"
        assert result["pending_decision"]["options"] == ["extend", "abort"]
        assert result["node_states"]["root/fast-b"]["timeout_reason"] == "wall_timeout"
        assert "exhausted before leaf launch" in result["stop_reason"]
        assert observed_timeouts == []
    else:
        assert result["status"] == "completed"
        assert observed_timeouts == [(float(expected_timeout), expected_timeout)]
    assert _live_scheduler_threads() == []


def _sibling_timed_out(launched, request):
    deadline = time.monotonic() + 20
    while not launched.wait(timeout=0.02):
        if request["stop_requested"]():
            return True
        assert time.monotonic() < deadline
    return False


def _make_dynamic_after_runner(
    events: dict[str, threading.Event],
    r2_fast_b_called: list[bool],
    wall: int,
):
    def runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        rnd = int(req["round"])
        if rnd == 1:
            if short == "fast-a":
                assert events["r1_slow_started"].wait(timeout=wall)
            elif short in ("fast-b", "slow-c"):
                events["r1_fast_b_started" if short == "fast-b" else "r1_slow_started"].set()
                assert events["checkpoint_applied"].wait(timeout=wall)
            elif short == "final-join":
                return {"status": "succeeded", "result": {"summary": "r1 revise", "verdict": "request-changes"}}
            return {"status": "succeeded", "result": {"summary": f"r1:{short}", "verdict": "approve"}}
        if short == "fast-a":
            assert events["r2_slow_started"].wait(timeout=wall)
        elif short == "slow-c":
            events["r2_slow_started"].set()
            assert events["r2_fast_a_committed"].wait(timeout=wall)
        elif short == "fast-b":
            r2_fast_b_called[0] = True
        return {"status": "succeeded", "result": {"summary": f"r2:{short}", "verdict": "approve"}}

    return runner


@pytest.mark.parametrize("slow_first", [False, True])
def test_dynamic_after_checkpoint_on_consumed_producer_applies_next_round(
    tmp_path: Path,
    slow_first: bool,
):
    state, _ = _make_project(tmp_path, "scheduler-project")
    workflow_id = install_asymmetric_dag_workflow(
        state,
        tmp_path,
        workflow_id=f"asymmetric-dyn-after-{'slow-first' if slow_first else 'fast-first'}",
        slow_first=slow_first,
    )
    events = {
        "r1_slow_started": threading.Event(),
        "r1_fast_b_started": threading.Event(),
        "checkpoint_applied": threading.Event(),
        "r2_slow_started": threading.Event(),
        "r2_fast_a_committed": threading.Event(),
    }
    r2_fast_b_called = [False]
    wall = 60
    runner = _make_dynamic_after_runner(events, r2_fast_b_called, wall)

    def on_event(event: dict[str, Any]) -> None:
        details = event.get("details", {})
        if (
            event.get("event") == "leaf_completed"
            and details.get("short_node") == "fast-a"
            and details.get("round") == 2
        ):
            events["r2_fast_a_committed"].set()

    init_run = engine.start_run(
        state,
        raw_config={
            "project": "scheduler-project",
            "workflow": workflow_id,
            "goal": "Dynamic after checkpoint on consumed producer applies only to next round",
            "auto_accept": True,
            "budget": {"wall_seconds": wall, "max_concurrency": 2, "max_rounds": 2},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    box: dict[str, Any] = {}

    def drive() -> None:
        box["result"] = engine.advance_run(state, init_run["run_id"], leaf_runner=runner, on_event=on_event)

    driver = threading.Thread(target=drive, daemon=True)
    driver.start()
    assert events["r1_fast_b_started"].wait(timeout=wall)
    updated = engine.set_checkpoint(
        state,
        init_run["run_id"],
        "fast-a",
        mode="human",
        options=engine.CheckpointOptions(when="after"),
    )
    assert updated["checkpoint_changes"][-1]["applies_to"] == "next_round"
    events["checkpoint_applied"].set()
    driver.join(timeout=wall)
    assert not driver.is_alive()

    paused_r2 = box["result"]
    assert paused_r2["status"] == "awaiting_decision"
    assert paused_r2["round"] == 2
    assert len(paused_r2["round_history"]) == 1
    assert paused_r2["pending_decision"]["short_node"] == "fast-a"
    assert paused_r2["pending_decision"]["phase"] == "after"
    assert r2_fast_b_called[0] is False
    assert paused_r2["node_states"]["root/fast-b"]["attempts"] == 1
    assert paused_r2["node_states"]["root/slow-c"]["status"] == "completed"

    final_run = engine.decide_run(
        state,
        paused_r2["run_id"],
        "approve",
        engine.DecisionOptions(
            expected_decision_id=paused_r2["pending_decision"]["decision_id"],
            leaf_runner=runner,
            heartbeat_interval_seconds=0,
        ),
    )
    assert final_run["status"] == "completed"
    assert final_run["round"] == 2
    assert r2_fast_b_called[0] is True
    assert all(final_run["node_states"][leaf["path"]]["attempts"] == 2 for leaf in final_run["leaves"])
    assert _live_scheduler_threads() == []


def test_prepare_phase2_exception_cleans_up_staged_input_dirs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _make_project(tmp_path, "scheduler-project")
    workflow_id = install_asymmetric_dag_workflow(state, tmp_path)
    init_run = engine.start_run(
        state,
        raw_config={
            "project": "scheduler-project",
            "workflow": workflow_id,
            "goal": "Clean up staged input directories if Phase-2 preparation fails midway",
            "budget": {"wall_seconds": 60, "max_concurrency": 2, "max_rounds": 1},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    run_dir, run = _store.load_run_state(state, init_run["run_id"])
    ctx = _types.ExecContext(state, run_dir)
    initial_leaves = [leaf for leaf in run["leaves"] if leaf["short_path"] in ("fast-a", "slow-c")]
    original_prepare = _dispatch.workflow_definitions.stage_manifest_input
    call_count = [0]

    def fail_on_second(manifest: dict[str, Any], path: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        call_count[0] += 1
        if call_count[0] == 1:
            return original_prepare(manifest, path, *args, **kwargs)
        raise OSError("Simulated Phase-2 disk error")

    monkeypatch.setattr(_dispatch.workflow_definitions, "stage_manifest_input", fail_on_second)
    with pytest.raises(OSError, match="Simulated Phase-2 disk error"):
        _dispatch.prepare_tickets_locked(ctx, run, initial_leaves, verify_leaves=_scheduler.verify_dispatch_leaves)

    inputs_dir = run_dir / "inputs"
    assert not inputs_dir.exists() or list(inputs_dir.iterdir()) == []
    assert run["input_seq"] == 0
    assert all(run["node_states"][leaf["path"]]["attempts"] == 0 for leaf in initial_leaves)
    assert all(run["node_states"][leaf["path"]]["status"] == "pending" for leaf in initial_leaves)


def test_backfill_rejection_preserves_in_flight_needs_reconciliation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state, _ = _make_project(tmp_path, "scheduler-project")
    workflow_id = install_asymmetric_dag_workflow(state, tmp_path)
    slow_started = threading.Event()
    captured: dict[str, dict[str, Any]] = {}
    cap_lock = threading.Lock()
    result_sha = "b" * 64
    capacity = 64_000

    def fake_run_input(_state: State, _project: str, input_dir: Path, **kwargs: Any) -> dict[str, Any]:
        inspected_in = workflow_definitions.inspect_input(input_dir)
        instance = str(inspected_in["request"]["instance"])
        with cap_lock:
            captured[kwargs["run_id"]] = {"instance": instance, "input": inspected_in}
        if instance == "root/fast-a":
            assert slow_started.wait(timeout=5.0)
            return {"status": "succeeded"}
        if instance == "root/slow-c":
            slow_started.set()
            assert _wait_until_stopped(kwargs["stop_requested"])
            return {"status": "unknown", "error": "indeterminate slow-c attempt"}
        raise AssertionError(f"Rejected leaf must never invoke backend: {instance}")

    def fake_inspect_run(_state: State, _project: str, run_id: str) -> dict[str, Any]:
        rec = captured[run_id]
        run_meta = engine.inspect_run(state, init_run["run_id"])
        return {
            "run": {
                "id": run_id,
                "status": "succeeded",
                "input_digest": rec["input"]["digest"],
                "result_sha256": result_sha,
                "role": "reviewer",
                "policy": {"mode": "text-only"},
                "project_revision": run_meta["project_revision"],
            },
            "input": {"available": True, **rec["input"]},
            "prompt": {"available": True},
            "result": {
                "available": True,
                "sha256": result_sha,
                "document": {
                    "summary": "fast-a oversized response",
                    "decision": "approve",
                    "artifacts": {"response": "x" * (capacity + 1)},
                },
            },
        }

    init_run = engine.start_run(
        state,
        raw_config={
            "project": "scheduler-project",
            "workflow": workflow_id,
            "mode": "text-only", "goal": "Preserve needs_reconciliation precedence over backfill rejection",
            "auto_accept": True,
            "budget": {"wall_seconds": 60, "max_prompt_bytes": capacity, "max_concurrency": 2, "max_rounds": 1},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    monkeypatch.setattr(agent_runs, "run_input", fake_run_input)
    monkeypatch.setattr(run_inspection, "inspect_run", fake_inspect_run)

    settled = engine.advance_run(state, init_run["run_id"])
    assert settled["status"] == "needs_reconciliation"
    assert settled["reconciliation"]["node"] == "root/slow-c"
    assert [entry["short_node"] for entry in settled["in_flight_leaves"]] == ["slow-c"]
    assert settled["node_states"]["root/fast-a"]["status"] == "completed"
    assert settled["node_states"]["root/fast-b"]["attempts"] == 0
    assert settled["node_states"]["root/fast-b"]["status"] == "pending"
    run_dir = state.root / "autopilot" / "runs" / settled["run_id"]
    input_names = [child.name for child in (run_dir / "inputs").iterdir()]
    assert len(input_names) == 2
    assert all("fast-b" not in name for name in input_names)
    assert _live_scheduler_threads() == []


def test_retry_requires_verified_native_failure_before_dispatch(tmp_path, monkeypatch, capsys):
    state, _ = _make_project(tmp_path)
    failed = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": "evidence-report", "goal": "Retry an interrupted analysis"},
        options=engine.StartOptions(leaf_runner=lambda req: {"status": "failed", "error": "process exited"}),
    )
    path = "root/author"
    assert failed["node_states"][path]["status"] == "failed"
    run_id = failed["run_id"]
    events = engine.read_run_events(state, run_id)["events"]
    monkeypatch.setattr(agent_runs, "run_input", lambda *a, **kw: pytest.fail("Unexpected dispatch"))
    for status, digest in ((None, None), ("unknown", None), ("running", None), ("timed_out", "0" * 64)):
        if status is not None:
            record_native_failure(state, failed, path, status, digest=digest)
        assert cli.main(["--home", str(state.root), "run", "advance", run_id, "--retry-failed"]) == 2
        assert "native attempt" in capsys.readouterr().err
        assert engine.inspect_run(state, run_id)["node_states"] == failed["node_states"]
        assert engine.read_run_events(state, run_id)["events"] == events


def test_advance_retry_failed_preserves_completed_leaves_and_blocks_unsafe_retries(tmp_path: Path):
    state, _ = _make_project(tmp_path)
    calls: dict[str, int] = {}
    clock = _ManualClock()
    first_attempts = threading.Barrier(4, timeout=30)

    failure_recorded = threading.Event()

    def observe(event):
        if event["event"] == "leaf_failed":
            failure_recorded.set()

    def fail_correctness_once(req: dict[str, Any]) -> dict[str, Any]:
        path = req["leaf"]["path"]
        calls[path] = calls.get(path, 0) + 1
        if calls[path] == 1:
            first_attempts.wait()
        if path == "root/correctness" and calls[path] == 1:
            clock.epoch += 0.25
            return {
                "status": "timed_out",
                "error": "Leaf timed out after 1200s without output",
                "timeout_reason": "inactivity",
            }
        if path == "root/correctness":
            clock.epoch += 0.125
        assert failure_recorded.wait(timeout=30)
        if req["stop_requested"]():
            return {"status": "cancelled"}
        finding = {"severity": "P1", "file": "shape.py", "line": 12, "summary": "Width mismatch", "fix": "Use projected width"}
        response = json.dumps({"findings": [finding, {**finding, "summary": "\ud800"}]}) if path == "root/architecture" else "Reviewed."
        return {"status": "succeeded", "result": {"summary": f"ok {path}", "verdict": "approve",
                                                  "artifacts": {"response": response}}}

    failed_run = engine.start_run(
        state,
        raw_config={
            "project": "demo-proj",
            "workflow": "engineering-review",
            "goal": "Retry single timed-out review leaf without rerunning completed siblings",
            "auto_accept": True,
            "leaf_skills": {"root/correctness": "ergora-pretraining-reviewer"},
            "budget": {"max_concurrency": 4, "max_rounds": 1},
        },
        options=engine.StartOptions(clock=clock, leaf_runner=fail_correctness_once, on_event=observe),
    )
    assert failed_run["status"] == "failed"
    assert failed_run["node_states"]["root/correctness"]["status"] == "failed"
    assert failed_run["node_states"]["root/correctness"]["timeout_reason"] == "inactivity"
    completed_before = {
        path: failed_run["node_states"][path]["last_run_id"]
        for path in ("root/architecture", "root/code-quality", "root/test-quality")
    }
    assert all(failed_run["node_states"][path]["status"] == "completed" for path in completed_before)

    human = autopilot_cli.format_run_human(failed_run)
    assert "incomplete (3/4 leaves completed; never approved)" in human
    assert f"advance {failed_run['run_id']} --retry-failed" in human
    assert "timeout=inactivity" in human

    assert "shape.py" in human and "Width mismatch" in human and "Use projected width" in human
    assert human.count("Use projected width") == 1 and human.encode("utf-8")

    # Retrying with unreconciled state must fail closed.
    run_dir, raw_doc = _store.load_run_state(state, failed_run["run_id"])
    raw_doc["reconciliation"] = {"reason": "unreconciled unknown attempt"}
    with _store.state_lock(run_dir):
        _store.save_run_state(run_dir, raw_doc)
    with pytest.raises(ValueError, match="unreconciled or in-flight"):
        engine.retry_failed_run(state, failed_run["run_id"], clock=clock, leaf_runner=fail_correctness_once)
    raw_doc["reconciliation"] = None
    with _store.state_lock(run_dir):
        _store.save_run_state(run_dir, raw_doc)

    skill, = failed_run["admission"]["leaf_skills"]["root/correctness"]
    member = run_dir / skill["relative_path"] / "SKILL.md"
    original = member.read_bytes()
    member.chmod(0o600)
    member.write_bytes(original + b"changed")
    attempts = dict(calls)
    with pytest.raises(ValueError, match="shared Skill tree"):
        engine.retry_failed_run(State(state.root), failed_run["run_id"], clock=clock, leaf_runner=fail_correctness_once)
    assert calls == attempts
    member.write_bytes(original)
    member.chmod(0o400)

    record_native_failure(state, failed_run, "root/correctness", "timed_out")
    resumed = engine.retry_failed_run(state, failed_run["run_id"], clock=clock, leaf_runner=fail_correctness_once)
    assert resumed["status"] == "awaiting_acceptance", resumed["stop_reason"]
    assert not resumed["acceptance_report"]["all_reviews_approved"]
    assert calls["root/correctness"] == 2
    for path, orig_run_id in completed_before.items():
        assert calls[path] == 1
        assert resumed["node_states"][path]["last_run_id"] == orig_run_id
    events_doc = engine.read_run_events(state, failed_run["run_id"])
    retried_events = [ev for ev in events_doc["events"] if ev["event"] == "failed_leaves_retried"]
    settled = [ev["details"] for ev in events_doc["events"] if ev["event"] in {"leaf_completed", "leaf_failed"}]
    assert [item["elapsed_seconds"] for item in settled] == [0.25] * 4 + [0.125]
    assert resumed["resource_meter"]["attempt_total_leaf_wall_ms"] == sum(round(item["elapsed_seconds"] * 1000) for item in settled)
    assert len(retried_events) == 1
    assert retried_events[0]["details"]["retried_leaves"] == ["root/correctness"]

    with pytest.raises(ValueError, match="expected 'failed'"):
        engine.retry_failed_run(state, failed_run["run_id"], clock=clock, leaf_runner=fail_correctness_once)


def test_after_gate_settled_during_publication_drains_booked_independent_leaf(tmp_path, monkeypatch):
    from ergora.graph import kernel

    state, _ = _make_project(tmp_path)
    workflow = install_asymmetric_dag_workflow(state, tmp_path)
    published = threading.Event()
    launched = []
    interpret = kernel.run_round

    def finish_sibling_during_publication(plan, frame, *, reserve, **hooks):
        def book(ready):
            batch = reserve(ready)
            if any(ticket.path == "root/fast-b" for ticket in batch.tickets):
                published.set()
                sibling, = (future for future, ticket in frame.active.items() if ticket.path == "root/slow-c")
                sibling.result(timeout=10)
            return batch
        return interpret(plan, frame, reserve=book, **hooks)

    monkeypatch.setattr(kernel, "run_round", finish_sibling_during_publication)

    def runner(request):
        path = request["leaf"]["path"]
        launched.append(path)
        if path == "root/slow-c":
            assert published.wait(10)
        return {"status": "succeeded", "result": {"summary": path, "verdict": "approve"}}

    paused = engine.start_run(state, raw_config={"project": "demo-proj", "goal": "Review both branches",
        "workflow": workflow, "auto_accept": True, "budget": {"max_concurrency": 2},
        "checkpoints": {"slow-c": {"mode": "human", "when": "after"}}}, options=engine.StartOptions(leaf_runner=runner))
    assert paused["pending_decision"]["node"] == "root/slow-c" and paused["in_flight_leaves"] == []
    assert paused["node_states"]["root/fast-b"]["status"] == "completed"
    booked = paused["node_states"]["root/fast-b"]["last_run_id"]
    assert launched.count("root/fast-b") == 1 and "root/final-join" not in launched
    resumed = engine.decide_run(state, paused["run_id"], "approve", engine.DecisionOptions(
        expected_decision_id=paused["pending_decision"]["decision_id"], leaf_runner=runner))
    assert resumed["status"] == "completed" and launched[-1] == "root/final-join"
    assert resumed["node_states"]["root/fast-b"]["last_run_id"] == booked


def test_external_tool_action_requires_its_displayed_decision(tmp_path):
    state, repo = _make_project(tmp_path)
    node = {"id": "publish", "operation": "tool", "capability": "job.local", "depends_on": [],
            "inputs": {"request": {"input": "request"}}}
    doc = workflow_definition("publish-report", [node])
    doc["inputs"] = ["request"]
    doc["permissions"].update(shell=True, write=["workspace"])
    workflow_definitions.import_bundle(state, write_bundle(tmp_path / "workflow", doc))
    request = {"command": [sys.executable, "-c", "from pathlib import Path; Path('report').write_bytes(b'done')"],
               "timeout_seconds": 10}
    run = engine.start_run(state, raw_config={"project": "demo-proj", "workflow": doc["id"], "goal": "Publish report",
                           "inputs": {"extra": {"request": request}}}, options=engine.StartOptions(allowed_tools=("job.local",)))
    card = run["pending_decision"]
    assert card["kind"] == "external_action" and card["action"] == request
    assert not (repo / "report").exists()
    with pytest.raises(ValueError, match="displayed decision ID"):
        engine.decide_run(state, run["run_id"], "approve")
    assert engine.set_checkpoint(state, run["run_id"], "publish", mode="auto")["pending_decision"] == card
    resumed = engine.decide_run(state, run["run_id"], "approve", engine.DecisionOptions(expected_decision_id=card["decision_id"]))
    assert resumed["node_states"]["root/publish"]["status"] == "completed"
    assert (repo / "report").read_bytes() == b"done"


def test_stall_consumes_one_granted_diagnostic_then_remains_advisory():
    rule = {"benchmark": {"diagnostic": {"timeout_seconds": 180}}}
    run = {"config": {"loop": rule}, "admission": {"diagnostic_rounds": 1}}
    first = {"stall": True, "decision": "continue", "next_candidate": "selected"}
    _progression._schedule_diagnostic(run, first, 240, None)
    assert first["next_diagnostic"] is True
    diagnostic = {"stall": False, "decision": "continue", "next_candidate": "selected"}
    _progression._schedule_diagnostic(run, diagnostic, 240, first)
    repeated = {"stall": True, "decision": "continue", "next_candidate": "selected"}
    _progression._schedule_diagnostic(run, repeated, 240, diagnostic)
    assert repeated["decision"] == "continue" and repeated["next_candidate"] == "selected" and repeated["recurring_stall"]
    assert repeated["next_diagnostic"] is False


@pytest.mark.parametrize("abi", [0, 1, 3, 4])
def test_execution_capability_matrix_distinguishes_operations(abi, monkeypatch):
    from ergora.execution import capabilities as tools

    probe = landlock.LandlockProbe(bool(abi), abi, "linux", "fixture", landlock.FS_TRUNCATE if abi >= 3 else 0, "")
    monkeypatch.setattr(landlock, "probe_landlock", lambda: probe)
    monkeypatch.setattr(tools, "_cgroup_delegation", lambda: {"pids": False, "memory": False})
    matrix = tools.execution_capability_matrix()
    assert (matrix["task_mcp_filesystem"]["effective"] != "unavailable") == bool(abi)
    assert (matrix["blackbox_landlock"]["effective"] == "supported") == (abi >= 3)
    assert matrix["strict_acceptance"]["effective"] == ("unverified" if abi >= 4 else "unavailable")
    packaging = matrix["read_only_detached"]
    assert packaging["effective"] == ("unverified" if abi else "unavailable")
    assert not packaging["installation_probed"]
    assert packaging["min_abi"] == (4 if abi >= 4 else 1)
    assert packaging["network"] == ("landlock_tcp+seccomp" if abi >= 4 else "seccomp" if abi else "unavailable")
    assert matrix["workspace_shell"]["effective"] == "advisory"
    assert not any(matrix["resource_limits"]["delegated"].values())


def test_denied_blackbox_profile_blocks_before_dispatch(tmp_path, monkeypatch):
    from ergora.agents.tools import job_tool
    from ergora.execution import capabilities as tools
    from ergora.runtime.jobs import isolation

    state, _ = _make_project(tmp_path)
    monkeypatch.setattr(landlock, "probe_landlock", lambda: landlock.LandlockProbe(True, 1, "linux", "", 0, ""))
    monkeypatch.setattr(isolation.shutil, "which", lambda _: "bwrap")
    monkeypatch.setattr(isolation, "_profile_runs", lambda *_: False)
    monkeypatch.setattr(job_tool, "get_job_runner", lambda *args, **kwargs: pytest.fail("unsupported experiment dispatched"))
    matrix = tools.execution_capability_matrix(deadline=time.monotonic() + 3)
    assert matrix["local_blackbox"]["effective"] == "unavailable"
    intent = {"command": ["true"], "timeout_seconds": 5, "authority": "exploratory", "provider": "local",
              "working_directory": state.project("demo-proj")["repo"]}
    with pytest.raises(ValueError, match="confinement"):
        job_tool.run(state, {"operation_id": "a" * 32, "intent": intent, "project": "demo-proj",
                             "project_revision": state.project("demo-proj")["revision"]}, 5, lambda: False,
                     deadline=time.monotonic() + 5)
    controls = {"effective_isolation": "bwrap", "confinement_enforced": True, "network_isolated": True,
                "device_control": "host", "verifier_sha256": "a" * 64}
    assert job_tool._execution_controls(intent, None, json.dumps(controls).encode()) == controls
    for abi, mask in [(2, landlock.FS_TRUNCATE), (3, 0), (None, None)]:
        weak = {**controls, "effective_isolation": "landlock", "abi_version": abi,
                "handled_access_fs": mask, "network_isolated": False}
        with pytest.raises(ValueError, match="truncation"):
            job_tool._execution_controls(intent, None, json.dumps(weak).encode())
    with pytest.raises(ValueError, match="network"):
        job_tool._execution_controls(intent, None, json.dumps({**controls, "network_isolated": False}).encode())


def test_blackbox_requalification_stop_retains_unsent_terminal(tmp_path, monkeypatch):
    from ergora.agents.tools import job_tool

    state, _ = _make_project(tmp_path)
    stopped = False

    def interrupt(*args):
        nonlocal stopped
        stopped = True
        raise job_tool.JobPreparationStopped("stopped")

    monkeypatch.setattr(job_tool, "probe_blackbox_isolation", interrupt)
    project = state.project("demo-proj")
    identity = {"operation_id": "d" * 32, "project": "demo-proj", "project_revision": project["revision"],
                "intent": {"command": ["true"], "timeout_seconds": 5, "authority": "exploratory",
                           "provider": "local", "working_directory": project["repo"], "qualified_cpu_profile": "bwrap"}}
    terminal = job_tool.run(state, identity, 5, lambda: stopped, deadline=time.monotonic() + 5)
    assert terminal["status"] == "not_dispatched" and "timeout_source" not in terminal
    assert not (state.root / "graph-jobs" / identity["operation_id"] / "submit-attempt.json").exists()


def _packet_review(tmp_path, *, large=False):
    from fixtures.review_support import make_packet_source, packet_commit, packet_git

    from ergora.review import packets

    repo, _, options = make_packet_source(tmp_path)
    if large:
        (repo / "large.py").write_bytes(b"assert True\n" * 5400)
        packet_git(repo, "add", "large.py")
        options["head"] = packet_commit(repo, "Add large file")
    directory = tmp_path / "packet"
    packets.prepare(repo, destination=directory, **options)
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    config = {
        "project": "demo", "workflow": "engineering-review", "goal": "Inspect changes", "mode": "task-mcp",
        "budget": {"max_concurrency": 1},
        "routing": {"backend": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh",
                    "allow_provider_switch": True, "backend_reason": "Exercise scoped native review"},
    }
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False, review_packet=directory, review_tier="full", triage_prepass="off"))
    return state, run


@pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux Task MCP")
def test_diagnostic_stop_accepts_only_delivered_inline_patch_names_and_digests(tmp_path):
    pytest.importorskip("mcp")
    state, run = _packet_review(tmp_path, large=True)
    ticket = prepare_review_inputs(state, run)[0]
    supplied = workflow_definitions.inspect_input(ticket.input_dir, material=True)
    proof, = supplied["request"]["inlined_evidence"]
    original = _agent_receipts.VerifiedLeafReceipt({}, {}, supplied, (ticket.input_dir / "task.txt").read_bytes(), 1)
    refs = _task_context.diagnostic_evidence_refs(run, ticket.leaf, original)
    cites = [proof["name"], proof["sha256"]]
    marker = {"stop_disposition": "diagnosis_only", "evidence_refs": cites}
    assert _control_flow.stop_marker(json.dumps(marker), ["diagnosis_only"], observed_refs=refs) == marker
    unread = supplied["request"]["operator_evidence"][0]
    for unverified in ("0" * 64, "absent.patch", unread["name"], unread["sha256"]):
        with pytest.raises(ValueError, match="delivered to this attempt"):
            _control_flow.stop_marker(json.dumps({**marker, "evidence_refs": [unverified]}), ["diagnosis_only"], observed_refs=refs)


@pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux Task MCP")
def test_inline_patch_uses_wrapped_capacity_and_rejects_tampered_proofs(tmp_path):
    pytest.importorskip("mcp")
    from ergora.agents.backend_adapters.antigravity import _task_notice
    from ergora.runtime.budget_clock import MAX_AGENT_WALL_SECONDS, LeafClock

    state, run = _packet_review(tmp_path, large=True)
    directory = _store.run_dir(state, run["run_id"])
    composition = workflow_definitions.inspect_manifest(directory / "manifest", material=True)["composition"]
    leaf = run["leaves"][0]
    path = leaf["path"]
    plan = run["admission"]["packet_diff_delivery"][path]
    assert plan["route"] == "inline" and len(plan["entries"]) > 1
    compiled = run["admission"]["prompt_budgets"][path]["base_compiled_bytes"]
    clock = LeafClock.sample(MAX_AGENT_WALL_SECONDS, 0, 0)
    framing = len((_task_notice(["list", "outline", "read"]) + "\n\n" + clock.framing()).encode())
    for excess, expected in ((0, "inline"), (1, "paged")):
        run["config"]["budget"]["max_prompt_bytes"] = compiled + framing - excess
        _capacity.freeze_packet_diff_delivery_plan(run, composition)
        assert run["admission"]["packet_diff_delivery"][path]["route"] == expected
    run["config"]["budget"]["max_prompt_bytes"] = compiled + framing
    _capacity.freeze_packet_diff_delivery_plan(run, composition)
    exact = _tasks.build_leaf_task(run, leaf)
    assert _routing._effective_compiled_limit(run, path) == compiled
    with pytest.raises(workflow_definitions.PromptCapacityError):
        _routing._check_compiled_prompt_capacity(
            run, composition, path, (_routing.LeafTask(exact.content + b"x", exact.shared_size), compiled + framing),
        )
    run["config"]["budget"]["max_prompt_bytes"] = 131_072
    for excluded in (plan["name"], plan["entries"][0]):
        run["config"]["inputs"]["extra"]["attachment_scopes"] = {excluded: {"audience": "implementer"}}
        _capacity.freeze_packet_diff_delivery_plan(run, composition)
        assert path not in run["admission"].get("packet_diff_delivery", {})
        run["admission"].setdefault("packet_diff_delivery", {})[path] = plan
        with pytest.raises(ValueError, match="exclusions"):
            _agent_receipts.inlined_packet_diff(run, path)

    ticket = prepare_review_inputs(state, run)[0]
    request = workflow_definitions.inspect_input(ticket.input_dir, material=True)["request"]
    prompt = (ticket.input_dir / "prompt.txt").read_bytes()
    proof, = request["inlined_evidence"]
    assert proof["sha256"] == plan["sha256"] and proof["name"] == plan["name"]
    assert any(item["name"].endswith("summary.md") for item in request["operator_evidence"])
    assert not set(plan["entries"]).intersection(item["name"] for item in request["operator_evidence"])
    for changes in ({"sha256": "0" * 64}, {"prompt_offset": proof["prompt_offset"] + 1}, {"size": 1}):
        reason = "digest mismatch" if "sha256" in changes else "has invalid prompt offsets"
        with pytest.raises(ValueError, match=f"Inlined evidence proof {reason}"):
            workflow_definitions.verify_inlined_evidence_proofs(prompt, [{**proof, **changes}])
    for position in (proof["prompt_offset"] - 1, proof["prompt_offset"], proof["prompt_end"]):
        reason = "digest mismatch" if position == proof["prompt_offset"] else "delimiters are missing or tampered"
        with pytest.raises(ValueError, match=f"Inlined evidence proof {reason}"):
            workflow_definitions.verify_inlined_evidence_proofs(prompt[:position] + b"!" + prompt[position + 1:], [proof])


@pytest.mark.skipif(sys.platform != "linux" or importlib.util.find_spec("mcp") is None, reason="Requires Linux Task MCP")
@pytest.mark.parametrize("fault", ["incomplete", "audit", "cleanup"])
def test_native_packet_review_recovers_only_confirmed_delivery_failure(tmp_path, monkeypatch, source_task_mcp, fault):
    from fixtures.autopilot_support import require_operator_ingestion, workspace_reply

    from ergora.agents.backend_adapters.antigravity import AntigravityBackend

    require_operator_ingestion(monkeypatch)
    state, run = _packet_review(tmp_path)
    calls = []
    directory = _store.run_dir(state, run["run_id"])

    def command(self, request):
        scope = json.loads(Path(request.task_mcp["args"][-3]).read_bytes())
        calls.append(scope["instance"])
        reply = {"summary": "Reviewed", "decision": "approve", "artifacts": CLEAN_REVIEW}
        return workspace_reply(request, reply, read=len(calls) != 4)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    verify_cleanup = mcp_cleanup.verify_cleanup
    commit = _scheduler.commit_single_leaf_in_batch_locked

    cleanup_failed = False

    def check_cleanup(*args, **kwargs):
        nonlocal cleanup_failed
        if len(calls) == 4 and fault == "cleanup" and not cleanup_failed:
            cleanup_failed = True
            raise ValueError("Unknown cleanup")
        return verify_cleanup(*args, **kwargs)

    def interrupt(ctx, latest, ticket, outcome, elapsed, **kwargs):
        if len(calls) == 4:
            if fault == "cleanup":
                assert outcome.needs_reconciliation
            else:
                assert outcome.failure_kind == "incomplete_evidence_delivery", outcome
                if fault == "audit":
                    audit = state.root / "runs" / (ticket.agent_run_id + ".mcp-native.jsonl")
                    audit.chmod(0o600)
                    audit.write_bytes(b"invalid\n")
            raise RuntimeError("Interrupted after native completion")
        return commit(ctx, latest, ticket, outcome, elapsed, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(mcp_cleanup, "verify_cleanup", check_cleanup)
        patch.setattr(_scheduler, "commit_single_leaf_in_batch_locked", interrupt)
        with pytest.raises(RuntimeError, match="Interrupted after native completion"):
            engine.advance_run(state, run["run_id"])
    _, pending = _store.load_run_state(state, run["run_id"])
    assert cleanup_failed == (fault == "cleanup")
    assert len(calls) == len(set(calls)) == 4
    siblings = {path: pending["node_states"][path]["last_run_id"] for path in calls[:3]}
    failed = engine.advance_run(state, run["run_id"])
    if fault != "incomplete":
        assert failed["status"] == "needs_reconciliation"
        assert not _scheduler.is_run_retry_eligible_readonly(state, directory, failed)
        return
    assert failed["status"] == "failed", failed["stop_reason"]
    assert failed["node_states"][calls[3]]["failure_kind"] == "incomplete_evidence_delivery"
    assert _scheduler.is_run_retry_eligible_readonly(state, directory, failed)
    failed_node = failed["node_states"][calls[3]]
    failed_attempt = failed_node["last_run_id"]
    first_missing = failed_node["failure_diagnostic"]["missing_resources"][0]
    retried = engine.retry_failed_run(state, run["run_id"])
    assert retried["status"] in {"completed", "awaiting_acceptance"}, retried["stop_reason"]
    assert len(calls) == 5 and calls[4] == calls[3]
    assert all(retried["node_states"][path]["last_run_id"] == value for path, value in siblings.items())
    retried_task = (Path(retried["node_states"][calls[3]]["last_input_dir"]) / "task.txt").read_text(encoding="utf-8")
    assert "Retry Failure Diagnostic:" in retried_task
    assert failed_attempt in retried_task and "incomplete_evidence_delivery" in retried_task
    assert "offset=0" not in retried_task and "read contiguously" not in retried_task
    assert first_missing["covered_bytes"] == 0 and first_missing["missing_bytes"] == first_missing["size"]
    for attempt in (failed_attempt, retried["node_states"][calls[3]]["last_run_id"]):
        scope = json.loads((state.root / "runs" / f"{attempt}.scope.json").read_bytes())
        assert first_missing["uri"] in scope["exhaustive_ingestion"]
        assert scope["files"][first_missing["uri"]]["size"] == first_missing["size"]


def test_fenced_run_writes_and_event_callbacks(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    state, _ = _make_project(tmp_path)
    run = engine.start_run(state, raw_config={"project": "demo-proj", "workflow": "evidence-report", "goal": "Review"},
                           options=engine.StartOptions(auto_advance=False))
    directory, stale = _store.load_run_state(state, run["run_id"])
    updated = engine.append_note(state, run["run_id"], "Keep this note")
    assert updated["fencing_epoch"] == stale["fencing_epoch"] + 1
    with pytest.raises(engine.AutopilotConflictError, match="Stale"):
        _store.save_run_state(directory, stale)
    assert engine.inspect_run(state, run["run_id"]) == updated

    observed = []
    def observe(entry):
        with state.transaction() as db:
            row = db.execute("SELECT document FROM autopilot_events WHERE run_id=? AND seq=?",
                             (directory.name, entry["seq"])).fetchone()
            observed.append(json.loads(row[0]))

    def publish(index):
        return _events.append_retry_event(directory, {"index": index}, retry_id="one", on_event=observe)

    with ThreadPoolExecutor(max_workers=4) as workers:
        repeated = list(workers.map(publish, range(8)))
        distinct = list(workers.map(lambda n: _events.append_event(directory, "progress", {"n": n}), range(16)))
    assert observed == [repeated[0]] and repeated == observed * 8
    seq = repeated[0]["seq"]
    assert sorted(event["seq"] for event in distinct) == list(range(seq + 1, seq + 17))
    assert [ev["seq"] for ev in persistence.events(directory)] == list(range(1, seq + 17))
    stopped = engine.stop_run(state, directory.name)
    with pytest.raises(engine.AutopilotConflictError):
        _store.delete_run(state, directory.name, updated["fencing_epoch"])
    _store.delete_run(state, directory.name, stopped["fencing_epoch"])
    assert engine.list_runs(state) == [] and persistence.events(directory) == []
    with pytest.raises(engine.AutopilotConflictError):
        _store.save_run_state(directory, stopped)


def test_append_note_allows_retryable_failed_run_and_rejects_stopped(tmp_path):
    state, _ = _make_project(tmp_path)
    run = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": "evidence-report", "goal": "Review"},
        options=engine.StartOptions(leaf_runner=lambda _: {"status": "failed", "error": "transient"}),
    )
    assert run["status"] == "failed"
    noted = engine.append_note(state, run["run_id"], "Read workspace Markdown contiguously to EOF")
    assert noted["feedback_notes"][-1]["note"] == "Read workspace Markdown contiguously to EOF"
    active = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": "evidence-report", "goal": "Review"},
        options=engine.StartOptions(auto_advance=False),
    )
    stopped = engine.stop_run(state, active["run_id"])
    assert stopped["status"] == "stopped"
    with pytest.raises(engine.AutopilotConflictError, match="Cannot add note to terminal"):
        engine.append_note(state, active["run_id"], "Too late")


def test_opening_and_dispatch_events_roll_back_with_the_run(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path)
    cfg = {"project": "demo-proj", "workflow": "evidence-report", "goal": "Review"}
    observed = []
    with state.transaction() as db:
        db.execute("""CREATE TRIGGER interrupt_event BEFORE INSERT ON autopilot_events
                      WHEN NEW.event IN ('round_started', 'leaf_dispatched')
                      BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        engine.start_run(state, raw_config=cfg, options=engine.StartOptions(on_event=observed.append))
    assert engine.list_runs(state) == [] and not observed
    with state.transaction() as db:
        assert db.execute("SELECT count(*) FROM autopilot_events").fetchone()[0] == 0
        db.execute("DROP TRIGGER interrupt_event")
    run = engine.start_run(state, raw_config=cfg, options=engine.StartOptions(auto_advance=False))
    directory = _store.run_dir(state, run["run_id"])
    before = persistence.document(directory)
    with state.transaction() as db:
        db.execute("""CREATE TRIGGER interrupt_dispatch BEFORE INSERT ON autopilot_events WHEN NEW.event='leaf_dispatched'
                      BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        engine.advance_run(state, run["run_id"], leaf_runner=lambda _: pytest.fail("uncommitted dispatch"))
    assert persistence.document(directory) == before
    assert [ev["event"] for ev in persistence.events(directory)] == ["run_started", "round_started"]


def test_run_and_event_survive_process_exit_at_commit(tmp_path):
    state, _ = _make_project(tmp_path)
    original = engine.start_run(
        state, raw_config={"project": "demo-proj", "workflow": "evidence-report", "goal": "Review"},
        options=engine.StartOptions(auto_advance=False),
    )
    directory = _store.run_dir(state, original["run_id"])
    code = """import os, sys
from pathlib import Path
from ergora.storage.state import State
from ergora.autopilot.state import _events, _store
state = State(Path(sys.argv[1]))
directory, run = _store.load_run_state(state, sys.argv[2])
if sys.argv[3] == "rollback":
    with state.transaction() as db:
        db.execute("UPDATE autopilot_runs SET fencing_epoch=99 WHERE run_id=?", (directory.name,))
        _events.insert(db, directory.name, "uncommitted", {})
        os._exit(17)
run["feedback_notes"].append({"note": "committed"})
_store.save_run_state(directory, run)
_events.append_event(directory, "committed", {})
os._exit(17)
"""
    for phase in ("rollback", "commit"):
        child = subprocess.run([sys.executable, "-c", code, str(state.root), directory.name, phase], timeout=20)
        assert child.returncode == 17
        reopened = State(state.root, read_only=True)
        snapshot = engine.inspect_run(reopened, directory.name)
        events = engine.read_run_events(reopened, directory.name)["events"]
        if phase == "rollback":
            assert snapshot == original and len(events) == 2
        else:
            assert snapshot["fencing_epoch"] == original["fencing_epoch"] + 1
            assert snapshot["feedback_notes"] == [{"note": "committed"}]
            assert events[-1]["event"] == "committed" and events[-1]["seq"] == 3
            with pytest.raises(engine.AutopilotConflictError):
                _store.save_run_state(directory, original)


def test_stop_committed_after_final_review_blocks_automatic_completion(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path)
    save = _store.save_run_state

    def stop_at_commit(directory, run, **kwargs):
        if run["status"] == "completed":
            _store.write_stop_flag(directory, run["run_id"], "stop before completion")
        return save(directory, run, **kwargs)

    monkeypatch.setattr(_store, "save_run_state", stop_at_commit)
    with pytest.raises(engine.AutopilotConflictError, match="STOP"):
        engine.start_run(state, raw_config={
            "project": "demo-proj", "workflow": "evidence-report", "goal": "Summarize results", "auto_accept": True,
        }, options=engine.StartOptions(leaf_runner=lambda _: report_success()))
    summary, = engine.list_runs(state)
    assert summary["status"] == "stopped"
    assert "run_completed" not in {e["event"] for e in engine.read_run_events(state, summary["run_id"])["events"]}


def test_interrupted_auto_acceptance_can_publish_the_terminal_event_on_resume(tmp_path):
    state, _ = _make_project(tmp_path)
    calls = []

    def review(request):
        calls.append(request["leaf"]["path"])
        return report_success()

    with state.transaction() as db:
        db.execute("""CREATE TRIGGER interrupt_completion BEFORE INSERT ON autopilot_events
                      WHEN NEW.event='run_completed' BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        engine.start_run(state, raw_config={
            "project": "demo-proj", "workflow": "evidence-report", "goal": "Summarize results", "auto_accept": True,
        }, options=engine.StartOptions(leaf_runner=review))
    summary, = engine.list_runs(state)
    assert summary["status"] == "running"
    launches = list(calls)
    with state.transaction() as db:
        db.execute("DROP TRIGGER interrupt_completion")
    completed = engine.advance_run(state, summary["run_id"], leaf_runner=review)
    assert completed["status"] == "completed" and calls == launches
    assert [e["event"] for e in engine.read_run_events(state, summary["run_id"])["events"]].count("run_completed") == 1


def test_stop_between_decision_read_and_commit_blocks_resume(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path)
    config = {"project": "demo-proj", "workflow": install_reader(state, tmp_path, "author"), "goal": "Review",
              "checkpoints": {"author": {"mode": "human", "when": "before"}}}
    paused = engine.start_run(state, raw_config=config)
    rid = paused["run_id"]
    save = _store.save_run_state

    def stop_before_save(directory, run, **kwargs):
        assert run["status"] == "running"
        _store.write_stop_flag(directory, rid, "stop before approval")
        return save(directory, run, **kwargs)

    monkeypatch.setattr(_store, "save_run_state", stop_before_save)
    with pytest.raises(engine.AutopilotConflictError, match="STOP"):
        engine.decide_run(state, rid, "approve", options=engine.DecisionOptions(auto_advance=False))
    assert engine.inspect_run(state, rid) == paused


def test_stop_reloads_after_note_without_repeating_request(tmp_path, monkeypatch):
    state, _ = _make_project(tmp_path)
    run = engine.start_run(state, raw_config={"project": "demo-proj", "workflow": "evidence-report", "goal": "Review"},
                           options=engine.StartOptions(auto_advance=False))
    rid = run["run_id"]
    write = _store.write_stop_flag

    def write_then_note(*args):
        request = write(*args)
        engine.append_note(State(state.root), rid, "During STOP")
        return request

    monkeypatch.setattr(_store, "write_stop_flag", write_then_note)
    stopped = engine.stop_run(state, rid, reason="Operator cancelled")
    assert stopped["status"] == "stopped" and stopped["stop_request"]["reason"] == "Operator cancelled"
    assert [item["note"] for item in stopped["feedback_notes"]] == ["During STOP"]
    events = engine.read_run_events(state, rid)["events"]
    assert [e["event"] for e in events][-3:] == ["stop_requested", "operator_note_added", "run_stopped"]


@pytest.mark.parametrize(("outcome", "status"), [("succeeded", "completed"), ("failed", "failed")])
def test_notes_racing_leaf_and_window_commits(tmp_path, monkeypatch, outcome, status):
    state, _ = _make_project(tmp_path)
    config = {"project": "demo-proj", "workflow": install_reader(state, tmp_path, "author"), "goal": "Review",
              "checkpoints": {"author": {"mode": "human", "when": "after"}}}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    rid = run["run_id"]
    directory = _store.run_dir(state, rid)
    event = "leaf_" + status
    save = _store.save_run_state
    races = []
    callbacks = []
    launches = []

    def race(folder, snapshot, **kwargs):
        node = snapshot["node_states"]["root/author"]
        if node["status"] == status and not races:
            races.append("settling")
            engine.append_note(State(state.root), rid, "settling")
        elif races == ["settling"] and snapshot["feedback_notes"]:
            races.append("competing")
            writer = """import sys
from pathlib import Path
from ergora.autopilot.coordination import engine
from ergora.storage.state import State
engine.append_note(State(Path(sys.argv[1])), sys.argv[2], "competing")
"""
            subprocess.run([sys.executable, "-c", writer, str(state.root), rid], check=True, timeout=20)
        elif races == ["settling", "competing"] and callbacks:
            races.append("finishing")
            engine.append_note(State(state.root), rid, "finishing")
        return save(folder, snapshot, **kwargs)

    def observe(entry):
        if entry["event"] == event:
            callbacks.append(persistence.document(directory)["node_states"]["root/author"]["status"])

    def execute(ticket):
        launches.append(ticket["leaf"]["path"])
        return {"status": outcome, "result": {"summary": "Reviewed", "verdict": "approve"}}

    monkeypatch.setattr(_store, "save_run_state", race)
    result = engine.advance_run(state, rid, leaf_runner=execute, on_event=observe)
    assert result["status"] == ("failed" if outcome == "failed" else "awaiting_decision")
    assert callbacks == [status] and launches == ["root/author"]
    assert [item["note"] for item in result["feedback_notes"]] == ["competing", "settling", "finishing"]
    events = [e["event"] for e in persistence.events(directory)]
    assert events.count(event) == 1 and events.count("operator_note_added") == 3
    assert events.count("checkpoint_waiting") == int(outcome == "succeeded")


def test_retry_failed_forwards_failure_diagnostic_to_factual_reviewer_and_verifies_prefix(tmp_path):
    state, _ = _make_project(tmp_path)
    run = engine.start_run(
        state,
        raw_config={
            **REVIEW_CONFIG,
            "budget": {"max_concurrency": 1},
            "inputs": {"extra": {"leaf_projections": {CORRECTNESS: "reviewer_factual_manifest"}}},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    rid = run["run_id"]
    seen_tasks: list[str] = []

    def fail_once(ticket):
        path = ticket["leaf"]["path"]
        if path != CORRECTNESS:
            return {"status": "succeeded", "summary": "Axis clean", "verdict": "approve"}
        seen_tasks.append(ticket["task_text"])
        if len(seen_tasks) == 1:
            return {"status": "failed", "error": "Transient timeout on review attempt 1"}
        return {"status": "succeeded", "summary": "Full read verified", "verdict": "approve"}

    failed = engine.advance_run(state, rid, leaf_runner=fail_once)
    assert failed["status"] == "failed"
    record_native_failure(state, failed, CORRECTNESS, "failed")
    resumed = engine.retry_failed_run(state, rid, leaf_runner=fail_once)
    assert resumed["status"] in {"completed", "awaiting_acceptance"} and len(seen_tasks) == 2
    assert "Retry Failure Diagnostic:" not in seen_tasks[0]
    assert "Retry Failure Diagnostic:" in seen_tasks[1]
    assert "Transient timeout on review attempt 1" in seen_tasks[1]

    rev_leaf = next(leaf for leaf in resumed["leaves"] if leaf["path"] == CORRECTNESS)
    retried_run_id = resumed["node_states"][CORRECTNESS]["last_run_id"]
    assert retried_run_id in resumed["dispatched_retry_diagnostics_by_attempt"]
    retried_bytes = seen_tasks[1].encode("utf-8")
    attempt_ref = _tasks.OpeningAttempt(1, retried_run_id)
    _tasks.verify_leaf_task_prefix(retried_bytes, resumed, rev_leaf, attempt_ref, [])

    # Even with attempts==1 (pre-dispatch failure retry), per-attempt binding still verifies legitimately.
    pre_dispatch_retry = {
        **resumed,
        "node_states": {**resumed["node_states"], CORRECTNESS: {**resumed["node_states"][CORRECTNESS], "attempts": 1}},
    }
    _tasks.verify_leaf_task_prefix(retried_bytes, pre_dispatch_retry, rev_leaf, attempt_ref, [])

    # Altered diagnostic text or missing per-attempt binding fails closed even when attempts >= 2.
    with pytest.raises(ValueError, match="retry diagnostic differs"):
        _tasks.verify_leaf_task_prefix(retried_bytes.replace(b"attempt 1", b"attempt 9"), resumed, rev_leaf, attempt_ref, [])
    unbound_round2 = {**resumed, "dispatched_retry_diagnostics_by_attempt": {}}
    with pytest.raises(ValueError, match="frozen task differs"):
        _tasks.verify_leaf_task_prefix(retried_bytes, unbound_round2, rev_leaf, attempt_ref, [])

    # A read-only retry must fit at least the attempt identity.
    run_dir = _store.run_dir(state, rid)
    composition = workflow_definitions.inspect_manifest(run_dir / "manifest", material=True)["composition"]
    tight_retry_state = _admission.build_retry_state(
        resumed, rev_leaf, {"last_run_id": "a" * 32, "summary": "x" * 180}, ("a" * 32, None, None, None, False),
    )
    tight_run = {
        **resumed,
        "node_states": {**resumed["node_states"], CORRECTNESS: {**resumed["node_states"][CORRECTNESS], **tight_retry_state}},
    }
    plain_bytes = _routing._compiled_prompt_bytes(
        composition, CORRECTNESS, _tasks.build_leaf_task(resumed, rev_leaf),
    )
    tight_run["config"] = {**tight_run["config"], "budget": {**tight_run["config"]["budget"], "max_prompt_bytes": plain_bytes + 8}}
    with pytest.raises(workflow_definitions.PromptCapacityError, match="cannot fit"):
        _tasks._fit_leaf_task(tight_run, composition, rev_leaf, ([], {}, None), run_dir=run_dir)

    # Blind proposer retries must never leak failure diagnostics into the frozen brief.
    blind_run = engine.start_run(
        state,
        raw_config={
            **REVIEW_CONFIG,
            "budget": {"max_concurrency": 1},
            "inputs": {"extra": {"leaf_projections": {CORRECTNESS: "blind_problem_brief"}}},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    blind_tasks: list[str] = []

    def fail_blind_once(ticket):
        if ticket["leaf"]["path"] != CORRECTNESS:
            return {"status": "succeeded", "summary": "Axis clean", "verdict": "approve"}
        blind_tasks.append(ticket["task_text"])
        if len(blind_tasks) == 1:
            return {"status": "failed", "error": "SECRET_BLIND_DIAGNOSTIC_MARKER"}
        return {"status": "succeeded", "summary": "Blind ok", "verdict": "approve"}

    blind_failed = engine.advance_run(state, blind_run["run_id"], leaf_runner=fail_blind_once)
    record_native_failure(state, blind_failed, CORRECTNESS, "failed")
    blind_done = engine.retry_failed_run(state, blind_run["run_id"], leaf_runner=fail_blind_once)
    assert blind_done["status"] in {"completed", "awaiting_acceptance"} and len(blind_tasks) == 2
    assert blind_tasks[0] == blind_tasks[1] and "SECRET_BLIND_DIAGNOSTIC_MARKER" not in blind_tasks[1]


def test_failed_worker_preserves_verified_isolation_loss_through_recovery(tmp_path):
    from ergora.agents.tools import job_tool
    from ergora.autopilot.attempts import tool_nodes
    from ergora.runtime.jobs import JobHandle, JobObservation
    from ergora.runtime.jobs.contract import resource_name
    from ergora.storage.assets import write_immutable_record

    state, _ = _make_project(tmp_path)
    operation = "a" * 32
    request = {"isolation": "auto_bwrap_or_fallback", "command": ["false"], "timeout_seconds": 5}
    intent = {**request, "qualified_cpu_profile": "bwrap", "provider": "local"}
    leaf = {"path": "root/job", "capability": "job.local", "depends_on": []}
    bindings = {"root/job": {"capability": "job.local", "intent": intent, "request": request}}
    run = {"run_id": "a" * 16, "project": "demo-proj", "project_revision": 1, "manifest_digest": "b" * 64,
           "round": 1, "config": {}, "admission": {"tool_bindings": bindings, "tool_clock": tool_nodes.grant_clock(60)},
           "node_states": {"root/job": {}}}
    run_dir = _store.run_dir(state, run["run_id"], create=True)
    write_immutable_record(run_dir / "tool-grant.json", {
        "run_id": run["run_id"], "manifest_digest": run["manifest_digest"], "project_revision": 1,
        "bindings": bindings, "clock": run["admission"]["tool_clock"],
    })
    source = run_dir / "inputs" / operation
    source.mkdir(parents=True)
    record = tool_nodes.request(state, run, leaf, operation)
    entry = {"input_dir": str(source), "input_digest": tool_nodes.prepare(source, record)["digest"],
             "round": 1, "agent_run_id": operation}
    identity = tool_nodes.dispatch_identity(record)
    directory = state.root / "graph-jobs" / operation
    worker = directory / resource_name(operation, "job")
    worker.mkdir(parents=True)
    write_immutable_record(directory / "intent.json", identity)
    controls = {"effective_isolation": "landlock", "network_isolated": False, "abi_version": 3,
                "handled_access_fs": landlock.FS_TRUNCATE, "confinement_enforced": True,
                "device_control": "host", "verifier_sha256": "a" * 64}
    raw = json.dumps(controls).encode()
    (worker / "isolation.json").write_bytes(raw)
    handle = JobHandle("local", operation, "job", "uid")
    terminal = job_tool._terminal(state, identity, None, directory, handle, JobObservation("failed", 1))
    assert terminal["status"] == "failed" and terminal["execution_controls"]["abi_version"] == 3
    outcome = tool_nodes.reconcile(state, run, leaf, entry)
    _scheduler._apply_observed_leaf_result(run, "root/job", outcome)
    assert run["node_states"]["root/job"]["status"] == "failed"
    diag, = run["admission"]["diagnostics"]
    assert diag["code"] == "isolation_degraded"
    assert diag["observations"] == [{"path": "root/job", "phase": "worker", "requested": "bwrap",
                                     "effective": "landlock", "network_isolation_lost": True, "abi_version": 3}]
    (worker / "isolation.json").write_bytes(raw + b" ")
    with pytest.raises(ValueError, match="Failed Job execution controls"):
        job_tool.observe(state, identity, request)


def _ok_leaf_runner(req: dict[str, Any]) -> dict[str, Any]:
    leaf = req["leaf"]
    return {
        "id": f"stub-{req['round']}-{leaf['short_path']}",
        "status": "succeeded",
        "result": {"summary": f"ok {leaf['short_path']}", "verdict": "approve"},
    }


def test_same_round_rearmed_checkpoint_changes_bump_issuance_and_decision_id(tmp_path: Path):
    """P1-1: Checkpoint edits bump decision issuance so re-armed same-round pauses never reuse decision_id."""
    state, _ = _make_project(tmp_path)
    workflow = install_training_dag(state, tmp_path, require_flow_map=False)
    cfg = {
        "project": "demo-proj",
        "workflow": workflow,
        "goal": "Same-round issuance uniqueness",
        "default_gate": "auto",
        "checkpoints": {"flow/map": {"mode": "human", "when": "before"}},
    }
    started = engine.start_run(state, raw_config=cfg, options=engine.StartOptions(auto_advance=False))
    run_id = started["run_id"]
    first_paused = engine.advance_run(state, run_id, leaf_runner=_ok_leaf_runner)
    assert first_paused["status"] == "awaiting_decision"
    first_id = first_paused["pending_decision"]["decision_id"]

    # After a future-only checkpoint edit on another node, decision_issuance increases for subsequent pauses
    engine.set_checkpoint(state, run_id, "final_accept", mode="human")
    released = engine.set_checkpoint(
        state, run_id, "flow/map", mode="auto",
        options=engine.CheckpointOptions(expected_decision_id=first_id),
    )
    assert released["status"] == "running" and released["pending_decision"] is None
    assert released["checkpoint_changes"][-1]["released_paused_checkpoint"] is True
    # Replaying first_id now fails closed
    with pytest.raises(engine.AutopilotConflictError):
        engine.decide_run(
            state, run_id, "approve",
            engine.DecisionOptions(expected_decision_id=first_id, require_pending=True, auto_advance=False),
        )


def test_expected_epoch_fences_advance_and_decide_and_stop_blocks_checkpoint_edit(tmp_path: Path):
    """P1-3 & P2-15: expected_epoch fences concurrent edits; STOP blocks checkpoint release."""
    state, _ = _make_project(tmp_path)
    workflow = install_training_dag(state, tmp_path)
    cfg = {
        "project": "demo-proj",
        "workflow": workflow,
        "goal": "Fence and STOP checks",
        "default_gate": "auto",
        "checkpoints": {"flow/map": {"mode": "human", "when": "before"}},
    }
    started = engine.start_run(state, raw_config=cfg, options=engine.StartOptions(auto_advance=False))
    run_id = started["run_id"]
    stale_epoch = int(started["fencing_epoch"])

    # Interleaved operator note bumps fencing_epoch
    engine.append_note(state, run_id, "operator changed context")
    dispatched: list[str] = []

    def tracking_runner(req):
        dispatched.append(req["leaf"]["path"])
        return _ok_leaf_runner(req)

    with pytest.raises(engine.AutopilotConflictError, match="fencing_epoch"):
        engine.advance_run(state, run_id, leaf_runner=tracking_runner, expected_epoch=stale_epoch)
    assert dispatched == []

    # Advance cleanly to human pause, bump epoch via note, then verify decide_run rejects stale expected_epoch
    paused = engine.advance_run(state, run_id, leaf_runner=_ok_leaf_runner)
    assert paused["status"] == "awaiting_decision"
    decision_id = paused["pending_decision"]["decision_id"]
    paused_epoch = int(paused["fencing_epoch"])
    engine.append_note(state, run_id, "concurrent guidance before approval")
    with pytest.raises(engine.AutopilotConflictError, match="fencing_epoch"):
        engine.decide_run(
            state,
            run_id,
            "approve",
            engine.DecisionOptions(
                expected_decision_id=decision_id,
                expected_epoch=paused_epoch,
                require_pending=True,
                auto_advance=False,
            ),
        )

    # P2-15: durable stop flag blocks set_checkpoint from releasing paused gate
    run_dir = _store.run_dir(state, run_id)
    _store.write_stop_flag(run_dir, run_id, "operator stop")
    with pytest.raises(engine.AutopilotConflictError, match="STOP"):
        engine.set_checkpoint(
            state,
            run_id,
            "flow/map",
            mode="auto",
            options=engine.CheckpointOptions(expected_decision_id=decision_id),
        )


def test_supervisor_rejects_blank_project_and_concurrent_profile_rebind_on_start_bound_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """P1-13 & P2-20: Reject blank project="" and revalidate profile/config under lock before advancing."""
    state, _ = _make_project(tmp_path)
    workflow = install_training_dag(state, tmp_path)
    p1 = profiles.save_profile(
        state,
        "prof-a",
        {"project": "demo-proj", "workflow": workflow, "goal": "Goal A"},
    )
    p2 = profiles.save_profile(
        state,
        "prof-b",
        {"project": "demo-proj", "workflow": workflow, "goal": "Goal B"},
    )
    assert p1["name"] == "prof-a" and p2["name"] == "prof-b"

    sess = supervisor.open_session(
        state, supervisor.OpenSessionOptions(session_id="sup-rebind", profile_name="prof-a"),
    )
    assert sess["project"] == "demo-proj"

    # P2-20: blank project="" rejected without mutating existing session binding
    with pytest.raises(ValueError, match="non-empty"):
        supervisor.open_session(
            state, supervisor.OpenSessionOptions(session_id="sup-rebind", project=""),
        )
    assert supervisor.load_session(state, "sup-rebind")["project"] == "demo-proj"

    # P1-13: concurrent profile change between start_run and advance_run raises conflict & preserves created run_id
    real_start = engine.start_run
    created_ids: list[str] = []
    advance_called: list[str] = []

    def racing_start(st, *, raw_config=None, options=None, **kwargs):
        created = real_start(st, raw_config=raw_config, options=options, **kwargs)
        created_ids.append(created["run_id"])
        # Simulate another process rebinding the session to prof-b while start_run ran
        supervisor.open_session(
            st, supervisor.OpenSessionOptions(session_id="sup-rebind", profile_name="prof-b"),
        )
        return created

    monkeypatch.setattr(engine, "start_run", racing_start)
    monkeypatch.setattr(engine, "advance_run", lambda *a, **kw: advance_called.append(a[1]))

    with pytest.raises(engine.AutopilotConflictError) as exc_info:
        supervisor.start_bound_run(state, "sup-rebind", turn_ctx=supervisor.TurnContext(leaf_runner=_ok_leaf_runner))
    assert len(created_ids) == 1
    assert created_ids[0] in str(exc_info.value)
    assert advance_called == []
    # Disk still holds the newer prof-b binding and did not clobber active_run_id
    reloaded = supervisor.load_session(state, "sup-rebind")
    assert reloaded["profile_name"] == "prof-b"
    assert reloaded["active_run_id"] is None


def test_advance_expected_epoch_survives_readonly_open_round_and_blocks_reserve(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """P1-3: expected_epoch must stay enforced into _RoundWindow.reserve when _open_round makes no mutation."""
    state, _ = _make_project(tmp_path)
    workflow = install_training_dag(state, tmp_path, require_flow_map=False)
    cfg = {
        "project": "demo-proj",
        "workflow": workflow,
        "goal": "Fence through read-only open_round into reserve",
        "default_gate": "auto",
        "checkpoints": {"flow/map": {"mode": "human", "when": "before"}},
    }
    started = engine.start_run(state, raw_config=cfg, options=engine.StartOptions(auto_advance=False))
    run_id = started["run_id"]
    epoch_1 = int(started["fencing_epoch"])

    dispatched: list[str] = []

    def tracking_runner(req):
        dispatched.append(req["leaf"]["path"])
        return _ok_leaf_runner(req)

    real_reserve = _scheduler._RoundWindow.reserve
    interleaved = [False]

    def racing_reserve(self, ready):
        if not interleaved[0]:
            interleaved[0] = True
            # Mutate checkpoint AFTER read-only _open_round and BEFORE first reserve lock!
            engine.set_checkpoint(state, run_id, "flow/map", mode="auto")
        return real_reserve(self, ready)

    monkeypatch.setattr(_scheduler._RoundWindow, "reserve", racing_reserve)
    with pytest.raises(engine.AutopilotConflictError, match="fencing_epoch"):
        engine.advance_run(state, run_id, leaf_runner=tracking_runner, expected_epoch=epoch_1)
    assert interleaved[0] is True
    assert dispatched == []


def test_auditor_reserve_consumes_expected_epoch_on_grader_reservation_without_self_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """P1-3 regression: _reserve_auditor must not conflict with its own ComparisonWindow grader writes."""
    from dataclasses import dataclass

    state, _ = _make_project(tmp_path)
    workflow = install_training_dag(state, tmp_path, require_flow_map=False)
    started = engine.start_run(
        state,
        raw_config={"project": "demo-proj", "workflow": workflow, "goal": "Auditor fence check"},
        options=engine.StartOptions(auto_advance=False),
    )
    run_id = started["run_id"]
    run_dir, opening = _store.load_run_state(state, run_id)
    auditor = opening["leaves"][0]
    epoch_before = int(opening["fencing_epoch"])
    ctx = _types.ExecContext(state=state, run_dir=run_dir, leaf_runner=_ok_leaf_runner)

    @dataclass(frozen=True)
    class _FakeRunner:
        deadline: float = 9_999_999_999.0
        process_scope: Any = None

    def fake_prepare_counterfactual(_ctx, _snapshot, _auditor, reserve_fn):
        bound = reserve_fn({"kind": "counterfactual"}, 5.0, _FakeRunner())
        with bound.process_scope(run_dir / "cf-out.json"):
            pass
        return {
            "round": 1,
            "check_id": "counterfactual_certification",
            "status": "passed",
            "subject_digest": "a" * 64,
            "writer_leaf": "root/writer",
            "writer_attempt": 1,
            "archive_sha256": "b" * 64,
            "comparison_manifest_sha256": "c" * 64,
            "winner_arm": "candidate",
            "comparative_verdict": "improved",
        }

    monkeypatch.setattr(_scheduler._preverify, "prepare_counterfactual", fake_prepare_counterfactual)
    monkeypatch.setattr(_scheduler, "settle_grader_locked", lambda _ctx, run, **_kw: run.pop("pending_counterfactual", None) or True)

    # Normal case: grader's own reserve + _process writes bump epoch -> must NOT self-conflict!
    window = _scheduler._RoundWindow(ctx, opening, expected_epoch=epoch_before)
    res = window._reserve_auditor([(auditor, None)], opening, auditor)
    assert window._expected_epoch is None
    assert len(res.tickets) == 1

    # Competing edit BEFORE window.reserve must still raise AutopilotConflictError!
    _, opening2 = _store.load_run_state(state, run_id)
    stale_epoch = int(opening2["fencing_epoch"])

    def racing_prepare(_ctx, _snapshot, _auditor, reserve_fn):
        engine.append_note(state, run_id, "competing edit before grader reserve")
        return reserve_fn({"kind": "counterfactual"}, 5.0, _FakeRunner())

    monkeypatch.setattr(_scheduler._preverify, "prepare_counterfactual", racing_prepare)
    window2 = _scheduler._RoundWindow(ctx, opening2, expected_epoch=stale_epoch)
    with pytest.raises(engine.AutopilotConflictError, match="fencing_epoch"):
        window2._reserve_auditor([(auditor, None)], opening2, auditor)
