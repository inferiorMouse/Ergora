"""Tests for run-bound `ergora session next`, Search-Path trajectory HTML export, HTTP/Console UI, and release_deploy.py."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
import yaml
from fixtures.autopilot_support import install_training_dag
from fixtures.console import CONSOLE_DIR, run_console

from ergora.autopilot.coordination import _session_projection, engine
from ergora.autopilot.state import _store
from ergora.configuration import projects
from ergora.definitions import evidence_report
from ergora.interfaces import cli
from ergora.operations import _search_path, rsi_observability
from ergora.storage.state import SCHEMA_VERSION, State

ROOT = Path(__file__).resolve().parents[1]
_RELEASE_DEPLOY_PATH = ROOT / "scripts" / "ci" / "release_deploy.py"


def _load_release_deploy():
    spec = importlib.util.spec_from_file_location("ergora_release_deploy", _RELEASE_DEPLOY_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and not path.name.endswith(("-wal", "-shm"))
    }


def _make_demo_state(
    tmp_path: Path, *, require_flow_map: bool = False, home_name: str = "home"
) -> tuple[State, Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    if not (repo / ".git").exists():
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
        (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    state = State(tmp_path / home_name)
    projects.create(state, "demo", repo)
    wf_id = install_training_dag(state, tmp_path / "workflows", require_flow_map=require_flow_map)
    return state, repo, wf_id


def _seed_trajectory_run(
    state: State,
    run_id: str,
    *,
    status: str = "completed",
    workflow_id: str = "test-loop",
    project: str = "demo",
    doc_extra: dict[str, Any] | None = None,
    events: list[tuple[str, dict[str, Any]]] | None = None,
    external_ops: list[dict[str, Any]] | None = None,
) -> str:
    ts = "2026-12-22T01:00:00+00:00"
    doc: dict[str, Any] = {
        "schema_version": 1,
        "run_id": run_id,
        "project": project,
        "workflow": {"id": workflow_id, "version": "1.0.0", "preset": None},
        "manifest_digest": "a" * 64,
        "config": {
            "project": project,
            "workflow": workflow_id,
            "mode": "task-mcp",
            "budget": {"wall_seconds": 600, "max_rounds": 4},
        },
        "leaves": [
            {
                "path": "root/execute",
                "short_path": "execute",
                "role": "implementer",
                "permissions": {"shell": True, "write": ["workspace"]},
            }
        ],
        "node_states": {"root/execute": {"status": "completed", "attempts": 1, "last_run_id": "att-final"}},
        "initial_context": {"goal": "Optimize step time", "context_files": ["a.py"]},
        "admission": {"mode": "task-mcp"},
        "decision_history": [],
        "round_history": [],
        "round": 2,
        "cursor": 1,
        "status": status,
        "pending_decision": None,
        "acceptance_report": {"status": "completed", "manifest_digest": "a" * 64} if status == "completed" else None,
        "execution_elapsed_seconds": 42.5,
        "created_at": ts,
        "started_at": ts,
        "updated_at": ts,
        "finished_at": "2026-12-22T01:00:42+00:00" if status in engine.TERMINAL_STATUSES else None,
        **(doc_extra or {}),
    }
    with state.transaction() as db:
        db.execute(
            "INSERT INTO autopilot_runs(run_id, project, status, document, updated_at) VALUES(?, ?, ?, ?, ?)",
            (run_id, project, status, json.dumps(doc), ts),
        )
        for seq, (event_name, details) in enumerate(events or (), 1):
            payload = {"event": event_name, "details": details, "timestamp": ts, "seq": seq, "run_id": run_id}
            db.execute(
                "INSERT INTO autopilot_events(run_id, seq, event, timestamp, document) VALUES(?, ?, ?, ?, ?)",
                (run_id, seq, event_name, ts, json.dumps(payload)),
            )
        for op in external_ops or ():
            db.execute(
                "INSERT INTO external_operations(op_id, run_id, leaf_path, attempt_id, operation_key, request_digest, "
                "provider, state, external_handle, result_document, owner_epoch, fencing_epoch, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    op["op_id"],
                    run_id,
                    op.get("leaf_path", "root/execute"),
                    op.get("attempt_id", "att-1"),
                    op.get("operation_key", op["op_id"] + "-key"),
                    op.get("request_digest", "b" * 64),
                    op.get("provider", "local"),
                    op["state"],
                    op.get("external_handle"),
                    json.dumps(op["result_document"]) if op.get("result_document") is not None else None,
                    json.dumps([1, 1, "boot-1"]),
                    op.get("fencing_epoch", 1),
                    ts,
                    ts,
                ),
            )
    return run_id


def _assert_parsable_ergora_cmd(cmd_str: str) -> list[str]:
    tokens = shlex.split(cmd_str)
    assert tokens and tokens[0] == "ergora", cmd_str
    cli.parser().parse_args(tokens[1:])
    return tokens[1:]


# ---------------------------------------------------------------------------
# 1. Run-bound `ergora session next RUN_ID` (P1 #1-#6 + P2 #5)
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("supported_headless_preflight")
def test_session_next_runnable_gated_and_completed_runs_without_schema_change(tmp_path: Path, capsys):
    assert SCHEMA_VERSION == 3
    state, _repo, wf_id = _make_demo_state(tmp_path)

    config = {
        "project": "demo",
        "workflow": wf_id,
        "goal": "Profile step latency",
        "mode": "text-only",
        "human_gates": ["flow/map", "final_accept"],
        "budget": {"wall_seconds": 300, "max_rounds": 3},
    }
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    run_id = run["run_id"]
    before_files = _snapshot_tree(state.root)

    assert cli.main(["--home", str(state.root), "session", "next", run_id, "--json"]) == 0
    out = capsys.readouterr()
    assert not out.err
    payload = json.loads(out.out)
    assert payload["execution_authorized"] is False
    assert payload["run_id"] == run_id
    assert payload["status"] == "running"
    assert payload["phase"] == "runnable"
    assert payload["workflow"]["id"] == wf_id
    assert payload["fence"]["fencing_epoch"] >= 1
    assert payload["round"]["current"] == 1 and payload["round"]["max"] == 3
    assert "advance" in payload["permitted_actions"]
    assert payload["next_action"] == "advance"
    assert payload["pending_gate"] is None
    assert payload["original_operation"]["kind"] == "next_leaf"
    assert payload["remaining_grants"]["wall_seconds_total"] == 300.0
    assert payload["remaining_grants"]["rounds_remaining"] == 2
    _assert_parsable_ergora_cmd(payload["next_command"])
    _assert_parsable_ergora_cmd(payload["telemetry_hint"])
    _assert_parsable_ergora_cmd(payload["trajectory_command"])
    assert _snapshot_tree(state.root) == before_files

    # Human output has zero ANSI escapes
    assert cli.main(["--home", str(state.root), "session", "next", run_id]) == 0
    human = capsys.readouterr()
    assert not human.err and "\x1b" not in human.out
    assert f"Session Next: {run_id}" in human.out

    # Advance to human checkpoint (awaiting_decision)
    def ok_runner(request: dict[str, Any]) -> dict[str, Any]:
        leaf = request["leaf"]
        if leaf.get("role") == "reviewer":
            return {
                "status": "succeeded",
                "result": {
                    "summary": "approved",
                    "decision": "approve",
                    "artifacts": {
                        "response": json.dumps(
                            {
                                "findings": [],
                                "evidence": ["Verified baseline metrics"],
                                "limitations": [],
                            }
                        )
                    },
                },
            }
        return {"status": "succeeded", "result": {"summary": "done", "artifacts": {"response": "ok"}}}

    paused = engine.advance_run(state, run_id, leaf_runner=ok_runner)
    assert paused["status"] == "awaiting_decision", paused.get("stop_reason")
    assert cli.main(["--home", str(state.root), "session", "next", run_id, "--json"]) == 0
    gated = json.loads(capsys.readouterr().out)
    assert gated["status"] == "awaiting_decision"
    assert gated["phase"] == "awaiting_checkpoint_before"
    assert gated["next_action"] == "decide"
    assert gated["pending_gate"]["decision_id"] == paused["pending_decision"]["decision_id"]
    # P1 #4: `revise` requires `--note`, so it MUST live in `input_required_actions`, NOT `action_commands`!
    assert "revise" not in gated["action_commands"]
    assert "revise" in gated["input_required_actions"]
    assert "--note" in gated["input_required_actions"]["revise"]["required_flags"]
    # Directly executable `inspect` runs against the real CLI handler with exit 0!
    assert cli.main(_assert_parsable_ergora_cmd(gated["next_command"])) == 0
    capsys.readouterr()
    # Directly executable `approve` parses cleanly (we execute via engine with leaf_runner to advance)
    _assert_parsable_ergora_cmd(gated["action_commands"]["approve"])
    _assert_parsable_ergora_cmd(gated["action_commands"]["abort"])

    awaiting_accept = engine.decide_run(
        state,
        run_id,
        "approve",
        engine.DecisionOptions(
            expected_decision_id=paused["pending_decision"]["decision_id"],
            auto_advance=True,
            leaf_runner=ok_runner,
        ),
    )
    assert awaiting_accept["status"] == "awaiting_acceptance"
    completed = engine.decide_run(
        state,
        run_id,
        "approve",
        engine.DecisionOptions(
            expected_decision_id=awaiting_accept["pending_decision"]["decision_id"],
            leaf_runner=ok_runner,
        ),
    )
    assert completed["status"] == "completed"

    assert cli.main(["--home", str(state.root), "session", "next", run_id, "--json"]) == 0
    done = json.loads(capsys.readouterr().out)
    assert done["status"] == "completed"
    assert done["phase"] == "terminal_completed"
    assert done["pending_gate"] is None
    assert "handoff_export" in done["input_required_actions"]
    assert "handoff_export" not in done["action_commands"]
    assert "distill" in done["action_commands"]
    # Real `exp show` emitted in `next_command` succeeds with exit 0!
    assert cli.main(_assert_parsable_ergora_cmd(done["next_command"])) == 0
    capsys.readouterr()


def test_session_next_missing_run_and_absent_home_preserves_quoted_home(tmp_path: Path, capsys):
    absent = tmp_path / "absent dir"
    assert cli.main(["--home", str(absent), "session", "next", "0000000000000001", "--json"]) != 0
    err = capsys.readouterr().err
    assert "No existing Ergora state" in err
    assert not absent.exists()

    # P2 #5: spaced explicit `--home` is preserved quoted in the unknown-run recovery hint
    spaced_home = tmp_path / "my ergora home"
    state = State(spaced_home)
    assert cli.main(["--home", str(state.root), "session", "next", "0000000000000099", "--json"]) == 2
    err = capsys.readouterr().err
    expected_hint = shlex.join(["ergora", "--home", str(state.root), "run", "list"])
    assert "Unknown Autopilot run" in err and expected_hint in err


@pytest.mark.usefixtures("supported_headless_preflight")
def test_session_next_stop_expiry_snapshot_race_grants_and_nonsecret_gate(tmp_path: Path, capsys, monkeypatch):
    state, _repo, wf_id = _make_demo_state(tmp_path)
    run = engine.start_run(
        state,
        raw_config={
            "project": "demo",
            "workflow": wf_id,
            "mode": "text-only",
            "goal": "Gate security & STOP precedence",
            "human_gates": ["flow/map"],
            "budget": {"wall_seconds": 120, "max_rounds": 3, "checkpoint_ttl_seconds": 60},
        },
        options=engine.StartOptions(auto_advance=True),
    )
    run_id = run["run_id"]
    assert run["status"] == "awaiting_decision"

    # P1 #6: private canary inside raw pending_decision["summary"] must NEVER leak in JSON or human text!
    canary = "CANARY-PRIVATE-SECRET-EXCERPT-9911"
    directory, loaded = _store.load_run_state(state, run_id)
    loaded["pending_decision"]["summary"] = f"Quota exceeded: {canary}"
    loaded["pending_decision"]["options"] = ["approve", "revise", "extend", "rollback", "abort"]
    loaded["pending_window_seconds"] = 12.5
    loaded["sprint_budget"] = {"active_limit_ms": 60_000, "active_spent_ms": 10_000}
    loaded["sprint_window"] = {"writer": "root/flow/map", "opening_spent_ms": 10_000}
    with _store.state_lock(directory):
        _store.save_run_state(directory, loaded)

    assert cli.main(["--home", str(state.root), "session", "next", run_id, "--json"]) == 0
    json_raw = capsys.readouterr().out
    assert canary not in json_raw
    proj = json.loads(json_raw)
    assert canary not in (proj["pending_gate"].get("summary") or "")
    # P1 #4: extend & rollback live in input_required_actions, NOT action_commands!
    assert "extend" in proj["input_required_actions"] and "extend" not in proj["action_commands"]
    assert "rollback" in proj["input_required_actions"] and "rollback" not in proj["action_commands"]
    assert "--to-round" in proj["input_required_actions"]["rollback"]["required_flags"]
    # P1 #5: pending_window_seconds & active sprint budget accounted separately!
    assert proj["remaining_grants"]["pending_window_seconds"] == 12.5
    assert proj["remaining_grants"]["wall_seconds_remaining"] == pytest.approx(107.5, abs=0.05)
    sprint = proj["remaining_grants"]["sprint_budget"]
    assert sprint is not None and sprint["active_limit_seconds"] == 60.0
    assert sprint["active_spent_seconds"] == pytest.approx(22.5, abs=0.05)
    assert sprint["active_remaining_seconds"] == pytest.approx(37.5, abs=0.05)

    assert cli.main(["--home", str(state.root), "session", "next", run_id]) == 0
    human_out = capsys.readouterr().out
    assert canary not in human_out

    # P1 #5: expired 1s live tool_clock reports 0.0s remaining (NEVER 1.0s!)
    expired_clock_run = {
        "config": {"budget": {"wall_seconds": 1, "max_rounds": 1}},
        "execution_elapsed_seconds": 0.0,
        "admission": {"tool_clock": {"utc": time.time() - 5.0, "monotonic": time.monotonic() - 5.0}},
        "round": 1,
    }
    bal = engine.remaining_grant_balances(expired_clock_run)
    assert bal["wall_seconds_remaining"] == 0.0
    assert bal["tool_clock_remaining_seconds"] == 0.0

    # P1 #1: overdue checkpoint blocks decide options and routes to expiry settlement!
    directory, loaded = _store.load_run_state(state, run_id)
    loaded["pending_decision"]["expires_at_epoch"] = 1
    loaded["pending_decision"]["expires_at"] = "1970-01-01T00:00:01Z"
    with _store.state_lock(directory):
        _store.save_run_state(directory, loaded)
    overdue_proj = engine.project_session_next(state, run_id, home=state.root)
    assert overdue_proj["fence"]["checkpoint_overdue"] is True
    assert overdue_proj["phase"] == "checkpoint_expired"
    assert overdue_proj["next_action"] == "settle_expiry"
    assert "approve" not in overdue_proj["permitted_actions"]
    assert "revise" not in overdue_proj["permitted_actions"]

    # P1 #1: STOP recorded at checkpoint (seq rises while fencing_epoch unchanged) overrides all gate actions!
    with state.transaction() as db:
        seq = (
            int(
                db.execute("SELECT COALESCE(MAX(seq), 0) FROM autopilot_events WHERE run_id=?", (run_id,)).fetchone()[0]
            )
            + 1
        )
        ev = {
            "event": "stop_requested",
            "details": {"reason": "operator halt"},
            "timestamp": "2026-12-22T01:05:00+00:00",
            "seq": seq,
            "run_id": run_id,
        }
        db.execute(
            "INSERT INTO autopilot_events(run_id, seq, event, timestamp, document) VALUES(?, ?, ?, ?, ?)",
            (run_id, seq, "stop_requested", ev["timestamp"], json.dumps(ev)),
        )
    stopped_proj = engine.project_session_next(state, run_id, home=state.root)
    assert stopped_proj["fence"]["stop_requested"] is True
    assert stopped_proj["phase"] == "stopping"
    assert stopped_proj["permitted_actions"] == ["inspect", "events"]
    assert "approve" not in stopped_proj["action_commands"]

    # P1 #1: concurrent event-seq drift during inspection raises AutopilotConflictError!
    orig_read = _session_projection._read_snapshot_fence
    calls = {"n": 0}

    def drifting_fence(st, rid, *, include_ops):
        snap = orig_read(st, rid, include_ops=include_ops)
        calls["n"] += 1
        if not include_ops:
            snap["latest_seq"] += 1
        return snap

    monkeypatch.setattr(_session_projection, "_read_snapshot_fence", drifting_fence)
    with pytest.raises(engine.AutopilotConflictError, match="changed concurrently"):
        engine.project_session_next(state, run_id, home=state.root)

    # P1 #4: expired run settles cleanly (`expired`), while explicitly `stopped` terminal run must NOT offer `distill`!
    monkeypatch.setattr(_session_projection, "_read_snapshot_fence", orig_read)
    with pytest.raises(engine.AutopilotConflictError, match="already expired"):
        engine.stop_run(state, run_id, reason="halt")
    expired_term_proj = engine.project_session_next(state, run_id, home=state.root)
    assert expired_term_proj["status"] == "expired"

    second_run = engine.start_run(
        state,
        raw_config={"project": "demo", "workflow": wf_id, "mode": "text-only", "goal": "Clean stop"},
        options=engine.StartOptions(auto_advance=False),
    )
    engine.stop_run(state, second_run["run_id"], reason="halt")
    stopped_term_proj = engine.project_session_next(state, second_run["run_id"], home=state.root)
    assert stopped_term_proj["status"] == "stopped"
    assert "distill" not in stopped_term_proj["permitted_actions"]
    assert "distill" not in stopped_term_proj["action_commands"]


@pytest.mark.usefixtures("supported_headless_preflight")
def test_session_next_unclipped_ops_real_complete_reconciliation_and_remote_provider(tmp_path: Path, capsys):
    state, _repo, wf_id = _make_demo_state(tmp_path)
    run = engine.start_run(
        state,
        raw_config={"project": "demo", "workflow": wf_id, "mode": "text-only", "goal": "External op recovery"},
        options=engine.StartOptions(auto_advance=False),
    )
    run_id = run["run_id"]
    first_leaf = run["leaves"][0]["path"]
    ts = "2026-12-22T01:00:00+00:00"

    # P1 #2: Insert 70 settled rows BEFORE the active `running_external` agent wait (would be clipped by LIMIT 64!).
    with state.transaction() as db:
        row = db.execute("SELECT document FROM autopilot_runs WHERE run_id=?", (run_id,)).fetchone()
        doc = json.loads(row[0])
        doc["status"] = "waiting_external"
        doc["in_flight_leaves"] = [{"node": first_leaf, "agent_run_id": "att-active-wait", "round": 1}]
        db.execute(
            "UPDATE autopilot_runs SET status=?, document=? WHERE run_id=?",
            ("waiting_external", json.dumps(doc), run_id),
        )
        for i in range(70):
            db.execute(
                "INSERT INTO external_operations(op_id, run_id, leaf_path, attempt_id, operation_key, request_digest, "
                "provider, state, external_handle, result_document, owner_epoch, fencing_epoch, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"op-000-{i:03d}",
                    run_id,
                    first_leaf,
                    f"att-old-{i}",
                    f"key-old-{i}",
                    "a" * 64,
                    "local",
                    "succeeded",
                    None,
                    None,
                    json.dumps([1, 1, "boot-1"]),
                    1,
                    ts,
                    ts,
                ),
            )
        db.execute(
            "INSERT INTO external_operations(op_id, run_id, leaf_path, attempt_id, operation_key, request_digest, "
            "provider, state, external_handle, result_document, owner_epoch, fencing_epoch, created_at, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "op-zzz-active-wait",
                run_id,
                first_leaf,
                "att-active-wait",
                "key-active-wait",
                "c" * 64,
                "slurm",
                "running_external",
                "job-42",
                json.dumps({"kind": "agent_external_wait", "summary": "Queued job"}),
                json.dumps([1, 1, "boot-1"]),
                2,
                ts,
                ts,
            ),
        )

    assert cli.main(["--home", str(state.root), "session", "next", run_id, "--json"]) == 0
    proj = json.loads(capsys.readouterr().out)
    assert proj["original_operation"]["kind"] == "agent_external_wait"
    assert proj["original_operation"]["op_id"] == "op-zzz-active-wait"
    assert proj["external_operations_summary"]["total"] == 71
    assert proj["external_operations_summary"]["active_count"] == 1
    # Execute the emitted `resolve_complete` command directly against the real CLI handler!
    assert cli.main(_assert_parsable_ergora_cmd(proj["action_commands"]["resolve_complete"])) == 0
    capsys.readouterr()

    # P1 #3: Reconciliation (`unknown_resolution_required`) -> attach handle -> post-resolution `session next` offers `advance`!
    with state.transaction() as db:
        row = db.execute("SELECT document FROM autopilot_runs WHERE run_id=?", (run_id,)).fetchone()
        doc = json.loads(row[0])
        doc["status"] = "needs_reconciliation"
        doc["in_flight_leaves"] = [{"node": first_leaf, "agent_run_id": "att-job-1", "round": 1}]
        db.execute(
            "UPDATE autopilot_runs SET status=?, document=? WHERE run_id=?",
            ("needs_reconciliation", json.dumps(doc), run_id),
        )
        db.execute(
            "INSERT INTO external_operations(op_id, run_id, leaf_path, attempt_id, operation_key, request_digest, "
            "provider, state, external_handle, result_document, owner_epoch, fencing_epoch, created_at, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "op-unknown-job-1",
                run_id,
                first_leaf,
                "att-job-1",
                "key-job-1",
                "d" * 64,
                "local",
                "unknown_resolution_required",
                None,
                None,
                json.dumps([1, 1, "boot-1"]),
                1,
                ts,
                ts,
            ),
        )
    rec = engine.project_session_next(state, run_id, home=state.root)
    assert rec["phase"] == "reconciliation_required"
    assert rec["next_action"] == "resolve_external"
    assert "resolve_attach" in rec["input_required_actions"]
    assert "resolve_confirm_absent" in rec["action_commands"]
    # Resolve via real CLI (`--attach`), then verify post-resolution transition recommends `advance`!
    assert cli.main(["--home", str(state.root), "run", "resolve", "op-unknown-job-1", "--attach", "job-uid-77"]) == 0
    capsys.readouterr()
    post_rec = engine.project_session_next(state, run_id, home=state.root)
    assert post_rec["phase"] == "reconciliation_resolved"
    assert post_rec["next_action"] == "advance"
    assert "run advance" in post_rec["next_command"]

    # P1 #3: Pending remote measurement routes to safe `run status --events` + requires `--measurement-provider`!
    with state.transaction() as db:
        db.execute(
            "INSERT INTO external_operations(op_id, run_id, leaf_path, attempt_id, operation_key, request_digest, "
            "provider, state, external_handle, result_document, owner_epoch, fencing_epoch, created_at, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "meas-op-1",
                run_id,
                first_leaf,
                "att-meas-1",
                "key-meas-1",
                "e" * 64,
                "remote_cluster_collector",
                "running_external",
                "remote-job-9",
                None,
                json.dumps([1, 1, "boot-1"]),
                1,
                ts,
                ts,
            ),
        )
    base_inspected = engine.inspect_run(state, run_id)
    remote_inspected = dict(base_inspected)
    remote_inspected["status"] = "running"
    remote_inspected["in_flight_leaves"] = []
    remote_inspected["pending_measurement"] = {
        "op_id": "meas-op-1",
        "leaf_path": first_leaf,
        "attempt_id": "att-meas-1",
        "provider": "remote_cluster_collector",
        "configuration_ref": "cfg-a",
    }
    remote_proj = _session_projection.project_session_next(
        state,
        run_id,
        home=state.root,
        inspect_fn=lambda _st, _rid, clock=None: remote_inspected,
        workflow_label_fn=lambda r: str(r.get("workflow", {}).get("id") or "test-loop"),
        retry_eligible_fn=lambda _st, _run: False,
    )
    assert remote_proj["phase"] == "pending_remote_measurement"
    assert remote_proj["original_operation"]["kind"] == "pending_measurement"
    assert remote_proj["original_operation"]["requires_measurement_provider"] is True
    assert "run status" in remote_proj["next_command"]
    assert "advance" not in remote_proj["action_commands"]
    assert "--measurement-provider" in remote_proj["input_required_actions"]["advance_with_provider"]["required_flags"]
    assert "--measurement-provider" in remote_proj["input_required_actions"]["stop_with_provider"]["required_flags"]

    # Local pinned measurement provider still offers direct `advance`.
    local_inspected = dict(base_inspected)
    local_inspected["status"] = "running"
    local_inspected["in_flight_leaves"] = []
    local_inspected["pending_measurement"] = {
        "op_id": "meas-op-local",
        "leaf_path": first_leaf,
        "attempt_id": "att-meas-local",
        "provider": "pinned_local_verifier",
        "configuration_ref": "cfg-a",
    }
    local_proj = _session_projection.project_session_next(
        state,
        run_id,
        home=state.root,
        inspect_fn=lambda _st, _rid, clock=None: local_inspected,
        workflow_label_fn=lambda r: str(r.get("workflow", {}).get("id") or "test-loop"),
        retry_eligible_fn=lambda _st, _run: False,
    )
    assert local_proj["phase"] == "pending_measurement"
    assert local_proj["next_action"] == "advance"
    assert "run advance" in local_proj["next_command"]


# ---------------------------------------------------------------------------
# 2. Search-Path Identity, Landing, HTML Truncation, Missingness & POSIX dir_fd (P1 #2, #7-#10, P2 #2)
# ---------------------------------------------------------------------------


def test_trajectory_view_search_path_and_html_export_xss_csp_atomic(tmp_path: Path, capsys):
    state = State(tmp_path / "state")
    xss_script = "<script>alert(1)</script>"
    xss_attr = '"><img src=x onerror=alert(2)>'
    run_id = _seed_trajectory_run(
        state,
        "0000000000000010",
        status="completed",
        doc_extra={
            "working_incumbent_head": "deadbeef" * 5,
            "shots_spent": 2,
            "admission": {
                "mode": "task-mcp",
                "trial_roles": {"writer": "root/execute", "reviewer": "root/review"},
                "measurement_contract": {"shot_limit": 5},
            },
            "leaves": [
                {
                    "path": "root/execute",
                    "short_path": "execute",
                    "role": "implementer",
                    "permissions": {"shell": True, "write": ["workspace"]},
                },
                {
                    "path": "root/review",
                    "short_path": "review",
                    "role": "reviewer",
                    "review_requirement": "required",
                    "permissions": {},
                },
            ],
            "initial_context": {
                "goal": f"Tune kernel {xss_script}",
                "workspace_baseline_head": "11112222" * 5,
                "context_files": ["a.py"],
                "extra": {
                    "alternatives": [
                        {"label": f"alt-A {xss_script}", "reason": f"Tried first {xss_attr}", "round": 1},
                    ],
                },
            },
            "round_history": [
                {
                    "round": 1,
                    "node_states": {
                        "root/execute": {"status": "completed", "last_run_id": "writer-r1"},
                        "root/review": {"status": "completed", "last_run_id": "reviewer-r1", "verdict": "approve"},
                    },
                    "settlement": {
                        "round": 1,
                        "candidate_disposition": "advance_incumbent",
                        "measured_candidate": "cand-r1-good",
                        "working_incumbent_head": "cand-r1-good",
                        "comparator_commit": "11112222" * 5,
                        "verdict": "approve",
                    },
                },
                {
                    "round": 2,
                    "node_states": {
                        "root/execute": {"status": "completed", "last_run_id": "writer-r2"},
                        "root/review": {
                            "status": "completed",
                            "last_run_id": "reviewer-r2",
                            "verdict": "request-changes",
                        },
                    },
                    "trial_measurements": [
                        {
                            "round": 2,
                            "candidate_commit": f"cand-{xss_script}",
                            "status": "rejected",
                            "quality_passed": False,
                            "rejection_reason": f"Regressed latency {xss_attr}",
                        }
                    ],
                    "settlement": {
                        "round": 2,
                        "candidate_disposition": "discard_to_incumbent",
                        "measured_candidate": f"cand-{xss_script}",
                        "comparator_commit": "cand-r1-good",
                        "outcome_reason": f"Regressed latency {xss_attr}",
                        "verdict": "request-changes",
                        "abandoned_ref": "refs/ergora/abandoned/0000000000000010/r2",
                        "falsified_constraints": ["p95_latency_ms"],
                    },
                },
            ],
            "round": 3,
            "node_states": {
                "root/execute": {"status": "completed", "attempts": 3, "last_run_id": "writer-r3"},
                "root/review": {
                    "status": "completed",
                    "attempts": 1,
                    "last_run_id": "reviewer-r3",
                    "verdict": "approve",
                },
            },
            "decision_history": [
                {
                    "round": 2,
                    "node": "root/execute",
                    "short_node": "execute",
                    "action": "revise",
                    "note": f"Switch tile size {xss_script}",
                    "options": ["approve", "revise", "abort"],
                }
            ],
            "host_check_receipts": [
                {"check_id": "bench.local", "status": "passed", "certifies_candidate": True},
            ],
            "acceptance_report": {
                "status": "completed",
                "manifest_digest": "a" * 64,
                "all_reviews_approved": True,
                "review_verdicts": [{"node": "root/review", "verdict": "approve"}],
            },
        },
        events=[
            ("leaf_dispatched", {"node": "root/execute", "agent_run_id": "writer-r1", "round": 1}),
            ("trial_writer_reopened", {"node": "root/execute", "round": 1}),
            ("leaf_dispatched", {"node": "root/execute", "agent_run_id": "writer-r2", "round": 1}),
            ("leaf_completed", {"node": "root/execute", "agent_run_id": "writer-r2", "round": 1}),
        ],
        external_ops=[
            *[{"op_id": f"op-done-{i:03d}", "state": "succeeded", "provider": "local"} for i in range(68)],
            {"op_id": "op-zzz-wait-1", "state": "waiting_external", "provider": "local"},
        ],
    )

    view = rsi_observability.trajectory_view(state, project="demo", window_runs=10)
    assert view["execution_authorized"] is False
    (row,) = view["trajectories"]
    assert row["run_id"] == run_id
    sp = row["search_path"]
    # P1 #7: Round 3 parent is surviving incumbent round 1 (`writer-r1`), NOT discarded round 2 (`writer-r2`) or reviewer!
    assert sp["lineage"]["parent_round"] == 1
    assert sp["lineage"]["parent_attempt"] == "writer-r1"
    assert sp["lineage"]["writer_leaf"] == "root/execute"
    # P1 #7: Rejected candidate is deduplicated once (not duplicated between settlement + trial_measurement) and NEVER a reviewer ID!
    assert len(sp["rejected_candidates"]) == 1
    assert sp["rejected_candidates"][0]["candidate"] == f"cand-{xss_script}"
    assert all("reviewer" not in item["candidate"] for item in sp["rejected_candidates"])
    assert any(v["attempt"] == "reviewer-r2" and v["verdict"] == "request-changes" for v in sp["reviewer_verdicts"])
    # P1 #2: Active wait behind 68 settled rows is still found, with exact total=69 and active=1!
    assert sp["waits"]["status"] == "available"
    assert sp["waits"]["external_operations_total"] == 69
    assert sp["waits"]["open_external_operations_total"] == 1
    assert sp["waits"]["open_external_operations"][0]["op_id"] == "op-zzz-wait-1"
    # P1 #5: Shot counts and exploration vs retries
    assert sp["debits"]["shots_spent"] == 2 and sp["debits"]["shot_limit"] == 5 and sp["debits"]["shots_remaining"] == 3
    assert sp["retry_vs_exploration"]["exploration"] == 1
    assert sp["retry_vs_exploration"]["retries"] == 0
    # P2 #2: Unknown compaction nodes mark `has_missing_data` True with explicit reason!
    assert sp["surface_coverage"]["missingness"]["has_missing_data"] is True
    assert "compaction_unknown" in sp["surface_coverage"]["missingness"]["reasons"]

    # CLI export with --html and --json
    html_out = tmp_path / "dash" / "trajectories.html"
    assert (
        cli.main(
            ["--home", str(state.root), "exp", "trajectories", "--project", "demo", "--json", "--html", str(html_out)]
        )
        == 0
    )
    cli_res = json.loads(capsys.readouterr().out)
    assert Path(cli_res["html_path"]) == html_out.resolve()
    rendered = html_out.read_text(encoding="utf-8")

    expected_csp = (
        '<meta http-equiv="Content-Security-Policy" '
        'content="default-src \'none\'; style-src \'unsafe-inline\'; img-src data:; base-uri \'none\'; form-action \'none\'">'
    )
    assert expected_csp in rendered

    class _SafetyParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.tags: list[str] = []
            self.event_attrs: list[tuple[str, str]] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            self.tags.append(tag.lower())
            for name, _value in attrs:
                if name.lower().startswith("on"):
                    self.event_attrs.append((tag.lower(), name.lower()))

    parser = _SafetyParser()
    parser.feed(rendered)
    assert not (set(parser.tags) & {"script", "img", "iframe", "form", "object", "embed"})
    assert not parser.event_attrs
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
    assert "&quot;&gt;&lt;img src=x onerror=alert(2)&gt;" in rendered

    # Standalone YAML + --html works too
    html_out_2 = tmp_path / "dash" / "trajectories-yaml.html"
    assert (
        cli.main(["--home", str(state.root), "exp", "trajectories", "--project", "demo", "--html", str(html_out_2)])
        == 0
    )
    yaml_res = yaml.safe_load(capsys.readouterr().out)
    assert Path(yaml_res["html_path"]) == html_out_2.resolve()

    # Overwriting existing regular file leaves zero temp files
    rsi_observability.write_static_html(html_out, rendered)
    assert sorted(p.name for p in html_out.parent.iterdir()) == ["trajectories-yaml.html", "trajectories.html"]

    # Symlink target and symlinked parent directory are rejected fail-closed
    real_target = tmp_path / "real.txt"
    real_target.write_text("keep", encoding="utf-8")
    symlink_target = tmp_path / "escape.html"
    symlink_target.symlink_to(real_target)
    with pytest.raises(ValueError, match="symlink"):
        rsi_observability.write_static_html(symlink_target, rendered)
    assert real_target.read_text(encoding="utf-8") == "keep"

    real_dir = tmp_path / "real-dir"
    real_dir.mkdir()
    symlink_dir = tmp_path / "link-dir"
    symlink_dir.symlink_to(real_dir)
    with pytest.raises(ValueError, match="symlink"):
        rsi_observability.write_static_html(symlink_dir / "out.html", rendered)

    # render_static_html_document blocks </style> injection and invalid CSP
    with pytest.raises(ValueError, match="</style>"):
        evidence_report.render_static_html_document(
            "Title", "<p>ok</p>", extra_css="body{}</style><script>alert(1)</script>"
        )
    with pytest.raises(ValueError, match="Content-Security-Policy"):
        evidence_report.render_static_html_document("Title", "<p>ok</p>", csp='default-src "none"')


def test_search_path_landing_semantics_html_truncation_and_dir_fd_parent_rename(tmp_path: Path, monkeypatch):
    # P1 #8: Distinguish completion, acceptance, review approval, and landing!
    base_snap = {"status": "completed"}
    run_with_reviewer = {
        "status": "completed",
        "leaves": [{"path": "root/review", "role": "reviewer", "review_requirement": "required"}],
        "acceptance_report": {"status": "completed", "all_reviews_approved": False},
    }
    # Incomplete receipts (fallback when archive damaged) -> landed MUST be None (unknown)!
    incomplete_out = _search_path._extract_outcomes(run_with_reviewer, base_snap, {}, complete=False)
    assert incomplete_out["completed"] is True
    assert incomplete_out["accepted"] is False
    assert incomplete_out["landing"]["landed"] is None

    # Manual acceptance with unresolved blockers (`all_reviews_approved=False`) -> landed MUST be False!
    unapproved_out = _search_path._extract_outcomes(
        run_with_reviewer,
        base_snap,
        {"review_outcome": "completed_unapproved", "all_reviews_approved": False, "unresolved_blockers": 2},
        complete=True,
    )
    assert unapproved_out["accepted"] is True
    assert unapproved_out["manual_acceptance_unapproved"] is True
    assert unapproved_out["landing"]["landed"] is False

    # Approved completion with verified receipts -> landed is True!
    approved_out = _search_path._extract_outcomes(
        run_with_reviewer,
        base_snap,
        {"review_outcome": "approved", "all_reviews_approved": True, "unresolved_blockers": 0},
        complete=True,
    )
    assert approved_out["landing"]["landed"] is True

    # P1 #2: SQLite error on external_operations surfaces `status="unavailable"` instead of `[]`!
    state = State(tmp_path / "err-state")
    monkeypatch.setattr(state, "read_query", lambda _fn: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    ext_err = rsi_observability._external_ops_for_run(state, "0000000000000001")
    assert ext_err["status"] == "unavailable" and ext_err["total"] is None

    # P1 #9: Partial/truncated HTML dashboard discloses partial window and oversized-first-row omission!
    partial_html = rsi_observability.render_trajectories_html(
        {
            "execution_authorized": False,
            "truncated": True,
            "window_coverage": {"window_limit": 50, "matched_runs": 50, "returned_runs": 2, "truncated": True},
            "trajectories": [
                {
                    "run_id": "r1",
                    "project": "p",
                    "workflow_id": "w",
                    "status": "completed",
                    "retries": 0,
                    "search_path": {},
                },
                {
                    "run_id": "r2",
                    "project": "p",
                    "workflow_id": "w",
                    "status": "completed",
                    "retries": 1,
                    "search_path": {},
                },
            ],
        }
    )
    assert "Partial window: displaying 2 of 50 matching runs" in partial_html
    assert "Runs (Displayed)" in partial_html

    omitted_first_html = rsi_observability.render_trajectories_html(
        {
            "execution_authorized": False,
            "truncated": True,
            "window_coverage": {"window_limit": 50, "matched_runs": 1, "returned_runs": 0, "truncated": True},
            "trajectories": [],
        }
    )
    assert "No matching trajectories in window." not in omitted_first_html
    assert "exceeded the output size limit" in omitted_first_html

    # P1 #10: Controlled parent-directory rename during POSIX write_static_html lands in ORIGINAL pinned inode!
    if sys.platform != "win32":
        orig_parent = tmp_path / "export-parent"
        moved_parent = tmp_path / "export-parent-moved"
        decoy_parent = tmp_path / "export-decoy"
        orig_parent.mkdir()
        decoy_parent.mkdir()

        def rename_parent_mid_write() -> None:
            orig_parent.rename(moved_parent)
            orig_parent.symlink_to(decoy_parent)

        rsi_observability.write_static_html(
            orig_parent / "dashboard.html",
            "<!doctype html><html><body>pinned</body></html>",
            on_staged=rename_parent_mid_write,
        )
        assert (moved_parent / "dashboard.html").read_text(
            encoding="utf-8"
        ) == "<!doctype html><html><body>pinned</body></html>"
        assert not (decoy_parent / "dashboard.html").exists()


# ---------------------------------------------------------------------------
# 3. HTTP API & Console JS Safety + Async Lifecycle (P2 #1)
# ---------------------------------------------------------------------------


def test_http_trajectory_endpoints_and_console_js_lifecycle(tmp_path: Path, supported_headless_preflight):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from ergora.interfaces.http.web import create_app

    state, _repo, wf_id = _make_demo_state(tmp_path)
    run = engine.start_run(
        state,
        raw_config={"project": "demo", "workflow": wf_id, "goal": "Check search path"},
        options=engine.StartOptions(auto_advance=False),
    )
    run_id = run["run_id"]
    headers = {"Origin": "http://127.0.0.1:8977", "X-Ergora-Request": "1"}
    with TestClient(create_app(state.root), base_url="http://127.0.0.1:8977", headers=headers) as client:
        single = client.get(f"/api/autopilot/runs/{run_id}/trajectory")
        assert single.status_code == 200
        single_body = single.json()
        assert single_body["execution_authorized"] is False
        assert single_body["trajectory"]["run_id"] == run_id
        assert "retry_vs_exploration" in single_body["trajectory"]["search_path"]
        assert "surface_coverage" in single_body["trajectory"]["search_path"]

        assert client.get("/api/autopilot/runs/0000000000000099/trajectory").status_code == 404

        listed = client.get("/api/autopilot/trajectories", params={"project": "demo", "window": 10})
        assert listed.status_code == 200
        listed_body = listed.json()
        assert listed_body["execution_authorized"] is False
        assert [t["run_id"] for t in listed_body["trajectories"]] == [run_id]

    js_text = (CONSOLE_DIR / "autopilot.js").read_text(encoding="utf-8")
    for pattern in (
        r"\.\s*innerHTML\b",
        r"\.\s*outerHTML\b",
        r"\.\s*insertAdjacentHTML\b",
        r"\beval\s*\(",
        r"\bnew\s+Function\b",
    ):
        assert not re.search(pattern, js_text), f"Forbidden sink {pattern} found in autopilot.js"

    # P2 #1: Exercise real async Load Search-Path button lifecycle, stale response/error guarding, and fence invalidation!
    node_out = run_console("""
        const { app } = await import("./state.js");
        const { autopilotView, renderSearchPathSection } = await import("./autopilot.js");
        app.bootstrap = { state_directory: "/tmp/scope-a", projects: [{ id: "demo" }] };
        app.project = "demo";

        const xss = '<script>alert(1)</script>';
        const mkRun = (id, epoch) => ({
          run_id: id, project: "demo", workflow: { id: "wf", version: "1.0.0" },
          status: "running", round: 1, fencing_epoch: epoch, updated_at: `2026-12-22T00:00:0${epoch}Z`,
          config: { budget: { max_rounds: 3, wall_seconds: 120 } }, leaves: [], node_states: {}, events: [],
        });
        const mkTraj = (id, label) => ({
          execution_authorized: false,
          trajectory: {
            run_id: id,
            search_path: {
              lineage: { parent_round: 1, parent_attempt: "abcdef1234567890" },
              retry_vs_exploration: { exploration: 2, retries: 1 },
              debits: { shots_spent: 2, shot_limit: 4 },
              waits: { status: "available", open_external_operations: [], open_external_operations_total: 0 },
              open_attempts: [],
              outcomes: { review_outcome: "approved", landing: { landed: true } },
              rejected_candidates: [{ round: 1, candidate: label, disposition: "discard", reason: label }],
              alternatives: [{ source: "decision", round: 1, label, reason: "tested" }],
              surface_coverage: {
                skills: { count: 1 }, nodes: { count: 2, compaction_unknown_nodes: 0, compaction_unknown_attempts: 0 },
                knowledge: { count: 0 }, tools: { count: 1 }, prompt_sections: { count: 3 },
                missingness: { has_missing_data: false, sidecar_missing_attempts: 0, reasons: [] },
              },
            },
          },
        });

        let resolveTrajA = null;
        let rejectTrajAFail = null;
        let trajCalls = 0;
        let runAEpoch = 1;
        serve(async (req) => {
          if (req.url === "/api/autopilot/profiles") return ok({ profiles: [] });
          if (req.url.startsWith("/api/autopilot/runs?")) return ok({
            runs: [
              { run_id: "run-a", project: "demo", workflow: "wf", status: "running", round: 1 },
              { run_id: "run-b", project: "demo", workflow: "wf", status: "running", round: 1 },
            ],
          });
          if (req.url === "/api/autopilot/sessions") return ok({ sessions: [] });
          if (req.url === "/api/autopilot/runs/run-a") return ok(mkRun("run-a", runAEpoch));
          if (req.url === "/api/autopilot/runs/run-b") return ok(mkRun("run-b", 1));
          if (req.url === "/api/autopilot/runs/run-a/trajectory") {
            trajCalls += 1;
            if (trajCalls === 1) {
              return await new Promise((res) => { resolveTrajA = () => res(ok(mkTraj("run-a", xss))); });
            }
            return await new Promise((res) => { rejectTrajAFail = () => res(failure(500, "boom-from-run-a")); });
          }
          if (req.url === "/api/autopilot/runs/run-b/trajectory") return ok(mkTraj("run-b", "cand-b"));
          return null;
        });

        const parts = autopilotView();
        const root = parts[1];
        document.body.append(root);
        await settle(); await settle();

        // 1. Trigger async trajectory load for run-a, then switch to run-b before run-a resolves.
        const loadBtn1 = root.querySelector('[data-autopilot-load-trajectory="1"]');
        const p1 = loadBtn1.dispatch("click");
        const runBBtn = root.querySelector('[data-autopilot-run-id="run-b"]');
        await runBBtn.dispatch("click");
        await settle();
        resolveTrajA();
        await p1;
        await settle();
        const staleRunAInjectedIntoB = Boolean(root.querySelector('[data-autopilot-search-path="1"]'));

        // 2. Load run-b trajectory cleanly, then switch back to run-a and trigger failing request,
        //    then switch to run-b before failure returns -> run-b must NOT see run-a's error banner!
        await root.querySelector('[data-autopilot-load-trajectory="1"]').dispatch("click");
        await settle();
        const runBLoaded = root.querySelector('[data-autopilot-search-path="1"]')?.textContent.includes("cand-b") || false;

        await root.querySelector('[data-autopilot-run-id="run-a"]').dispatch("click");
        await settle();
        const pFail = root.querySelector('[data-autopilot-load-trajectory="1"]').dispatch("click");
        await root.querySelector('[data-autopilot-run-id="run-b"]').dispatch("click");
        await settle();
        rejectTrajAFail();
        await pFail;
        await settle();
        const staleErrorLeakedToB = Boolean(root.querySelector('[data-autopilot-error="1"]'));

        // 3. Direct XSS literal rendering check
        const directEl = renderSearchPathSection(mkRun("r-x", 1), mkTraj("r-x", xss).trajectory);
        const directText = directEl ? directEl.textContent : "";

        console.log(JSON.stringify({
          staleRunAInjectedIntoB,
          runBLoaded,
          staleErrorLeakedToB,
          hasLiteralXss: directText.includes(xss),
          hasExploration: directText.includes("exploration: 2"),
          hasShots: directText.includes("shots: 2/4"),
        }));
    """)
    assert json.loads(node_out.strip()) == {
        "staleRunAInjectedIntoB": False,
        "runBLoaded": True,
        "staleErrorLeakedToB": False,
        "hasLiteralXss": True,
        "hasExploration": True,
        "hasShots": True,
    }


# ---------------------------------------------------------------------------
# 4. Dual-Host Release Helper (`scripts/ci/release_deploy.py`, P1 #11-#12, P2 #3-#4)
# ---------------------------------------------------------------------------


def test_release_deploy_cli_build_local_ssh_isolation_concurrency_and_privacy(tmp_path: Path):
    mod = _load_release_deploy()

    # Privacy hygiene check: zero hardcoded private home paths, IPs, or SSH targets in script defaults
    src_text = _RELEASE_DEPLOY_PATH.read_text(encoding="utf-8")
    assert not re.search(r"/(?:home|Users)/[A-Za-z0-9._-]+", src_text), "Hardcoded home path in release_deploy.py"
    assert not re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", src_text), "Hardcoded IP address found in release_deploy.py"
    defaults = mod.build_parser().parse_args(["--build"])
    assert defaults.ssh is None and defaults.ssh_port is None and defaults.remote_home is None

    # P2 #3: Relative --python is anchored via abspath without dereferencing symlinks!
    venv_dir = tmp_path / "rel-venv" / "bin"
    venv_dir.mkdir(parents=True)
    py_link = venv_dir / "python"
    py_link.symlink_to(Path(sys.executable))
    rel_py = os.path.relpath(py_link, Path.cwd())
    anchored = mod.anchor_executable(rel_py)
    assert os.path.isabs(anchored) and anchored.endswith("rel-venv/bin/python")

    # P2 #3: Hard-link probe fails hard on stat/traversal errors (never silently prints MULTI_NLINK=0)!
    assert "onerror=_on_error" in mod._MULTI_NLINK_PROBE
    assert "except OSError" not in mod._MULTI_NLINK_PROBE

    # Build flow: detached worktree, isolated env, owned cleanup checked, NO repo-wide `git worktree prune`!
    outdir = tmp_path / "dist"
    calls: list[list[str]] = []

    def fake_build_runner(argv, **kwargs):
        calls.append(list(argv))
        if len(argv) >= 2 and argv[1].endswith("build_wheel.py"):
            assert "PYTHONPATH" not in (kwargs.get("env") or {})
            whl = outdir / "ergora-0.2.0-py3-none-any.whl"
            whl.write_bytes(b"wheel-build-one")
            return subprocess.CompletedProcess(argv, 0, stdout=f"{whl}\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    built = mod.build_reproducible_wheel(
        outdir, repo_root=tmp_path, ref="HEAD", python_bin=rel_py, runner=fake_build_runner
    )
    assert built["wheel_filename"] == "ergora-0.2.0-py3-none-any.whl"
    assert built["wheel_sha256"] == hashlib.sha256(b"wheel-build-one").hexdigest()
    assert calls[0][:3] == ["git", "worktree", "add"] and "--detach" in calls[0]
    assert calls[1][0] == anchored and "--verify-reproducible" in calls[1]
    assert calls[2][:3] == ["git", "worktree", "remove"]
    assert not any(c[:3] == ["git", "worktree", "prune"] for c in calls)

    # P2 #3: Worktree removal failure surfaces RuntimeError instead of being ignored!
    def fail_remove_runner(argv, **kwargs):
        if argv[:3] == ["git", "worktree", "remove"]:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="permission denied")
        if len(argv) >= 2 and argv[1].endswith("build_wheel.py"):
            d = tmp_path / "dist-rm-fail"
            d.mkdir(exist_ok=True)
            whl = d / "ergora-0.2.0-py3-none-any.whl"
            whl.write_bytes(b"wheel-rm-fail")
            return subprocess.CompletedProcess(argv, 0, stdout=f"{whl}\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    with pytest.raises(RuntimeError, match="Failed to remove detached build worktree"):
        mod.build_reproducible_wheel(tmp_path / "dist-rm-fail", repo_root=tmp_path, runner=fail_remove_runner)

    # P1 #12: Local install runs isolated `python -I`, scrubs PYTHONPATH, checks origin+RECORD BEFORE doctor & presets!
    wheel_file = Path(built["wheel_path"])
    local_calls: list[tuple[list[str], dict[str, str] | None, str | None]] = []
    dynamic_presets = [{"id": "alpha-preset"}, {"id": "beta-preset"}]

    def fake_local_runner(argv, **kwargs):
        local_calls.append((list(argv), kwargs.get("env"), kwargs.get("cwd")))
        if argv[-2:] == ["workflow", "presets"]:
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(dynamic_presets), stderr="")
        if "-c" in argv and any("MULTI_NLINK" in tok for tok in argv):
            return subprocess.CompletedProcess(argv, 0, stdout="MULTI_NLINK=0\n", stderr="")
        if "-c" in argv and any("VERIFIED_ORIGIN" in tok for tok in argv):
            return subprocess.CompletedProcess(argv, 0, stdout="VERIFIED_ORIGIN=/site/ergora/__init__.py\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="{}", stderr="")

    loc = mod.install_local_wheel(wheel_file, python_bin=sys.executable, extras="task-mcp", runner=fake_local_runner)
    assert loc["uv_link_mode"] == "copy" and loc["multi_nlink"] == 0
    assert loc["verified_origin"] == "/site/ergora/__init__.py"
    assert loc["installed_presets"] == ["alpha-preset", "beta-preset"]
    # Every verification and CLI command after install uses `-I`, scrubbed PYTHONPATH, and temp cwd outside repo!
    for argv, env, cwd in local_calls[1:]:
        assert "-I" in argv, argv
        assert env is not None and "PYTHONPATH" not in env
        assert cwd != str(ROOT)
    origin_idx = next(i for i, (a, _, _) in enumerate(local_calls) if any("VERIFIED_ORIGIN" in t for t in a))
    doctor_idx = next(i for i, (a, _, _) in enumerate(local_calls) if "doctor" in a)
    preset_idx = next(i for i, (a, _, _) in enumerate(local_calls) if "install-preset" in a)
    assert origin_idx < doctor_idx < preset_idx

    # P1 #11 + P2 #4: Two same-named wheels with different contents get distinct unique private staging dirs & bound SHA-256!
    wheel_a = tmp_path / "a" / "ergora-0.2.0-py3-none-any.whl"
    wheel_b = tmp_path / "b" / "ergora-0.2.0-py3-none-any.whl"
    wheel_a.parent.mkdir()
    wheel_b.parent.mkdir()
    wheel_a.write_bytes(b"content-A")
    wheel_b.write_bytes(b"content-B")
    sha_a = hashlib.sha256(b"content-A").hexdigest()
    sha_b = hashlib.sha256(b"content-B").hexdigest()
    assert sha_a != sha_b

    stage_seq = iter(["/tmp/my release dir/ergora-stage-AAAA", "/tmp/my release dir/ergora-stage-BBBB"])
    ssh_records: list[tuple[list[str], str | None]] = []

    def fake_ssh_runner(argv, **kwargs):
        ssh_records.append((list(argv), kwargs.get("input")))
        if argv[0] == "ssh" and "mktemp -d" in argv[-1]:
            return subprocess.CompletedProcess(argv, 0, stdout=next(stage_seq) + "\n", stderr="")
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout="MULTI_NLINK=0\nVERIFIED_ORIGIN=/remote/site/ergora/__init__.py\nINSTALLED_PRESETS=alpha-preset\n",
            stderr="",
        )

    dep_a = mod.deploy_ssh_wheel(
        wheel_a,
        target="operator@example-host",
        remote_dir="/tmp/my release dir",
        port=2222,
        runner=fake_ssh_runner,
    )
    dep_b = mod.deploy_ssh_wheel(
        wheel_b,
        target="operator@example-host",
        remote_dir="/tmp/my release dir",
        port=2222,
        runner=fake_ssh_runner,
    )
    assert dep_a["stage_dir"] != dep_b["stage_dir"]
    assert dep_a["wheel_sha256"] == sha_a and dep_b["wheel_sha256"] == sha_b
    # Script passed on stdin to `bash -s` (no heredoc!) with exact SHA-256 bound to staged wheel & spaced path quoted!
    script_a = next(inp for argv, inp in ssh_records[:4] if argv[-1] == "bash -s")
    script_b = next(inp for argv, inp in ssh_records[4:] if argv[-1] == "bash -s")
    assert (
        script_a is not None and sha_a in script_a and "ergora-stage-AAAA" in script_a and "bash -s <<" not in script_a
    )
    assert script_b is not None and sha_b in script_b and "ergora-stage-BBBB" in script_b
    assert "trap 'rm -rf -- \"$STAGE_DIR\"' EXIT" in script_a
    assert " -I " in script_a and "VERIFIED_ORIGIN" in script_a

    # P2 #4: Failed scp transfer cleans up the created remote staging dir in finally!
    cleanup_calls: list[list[str]] = []

    def failing_scp_runner(argv, **kwargs):
        cleanup_calls.append(list(argv))
        if argv[0] == "ssh" and "mktemp -d" in argv[-1]:
            return subprocess.CompletedProcess(argv, 0, stdout="/tmp/my release dir/ergora-stage-FAIL\n", stderr="")
        if argv[0] == "scp":
            raise subprocess.CalledProcessError(1, argv, stderr="network reset")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    with pytest.raises(subprocess.CalledProcessError):
        mod.deploy_ssh_wheel(
            wheel_a,
            target="operator@example-host",
            remote_dir="/tmp/my release dir",
            runner=failing_scp_runner,
        )
    assert any(c[0] == "ssh" and "rm -rf -- '/tmp/my release dir/ergora-stage-FAIL'" in c[-1] for c in cleanup_calls)

    # Invalid SSH target, port, and newline remote paths rejected
    with pytest.raises(ValueError, match="Invalid SSH target"):
        mod.build_remote_stage_command(target="-oProxyCommand=evil", remote_dir="/tmp/rel")
    with pytest.raises(ValueError, match="SSH port"):
        mod.build_remote_stage_command(target="operator@example-host", remote_dir="/tmp/rel", port=99999)
    with pytest.raises(ValueError, match="Invalid remote directory"):
        mod.build_remote_stage_command(target="operator@example-host", remote_dir="/tmp/rel\nrm -rf /")


# ---------------------------------------------------------------------------
# 5. Round 2 Review Regressions (P1 #1-#8 Direct Reproductions)
# ---------------------------------------------------------------------------


def test_release_deploy_interleaved_shared_outdir_and_relative_remote_paths(tmp_path: Path, monkeypatch, capsys):
    mod = _load_release_deploy()

    # R2 P1 #1: Interleaved concurrent builds sharing --outdir MUST keep a private per-build wheel
    # and enforce the original build SHA-256 on BOTH local and SSH installers!
    shared_outdir = tmp_path / "shared_dist"
    shared_outdir.mkdir()
    wheel_name = "ergora-0.1.0-py3-none-any.whl"
    bytes_a = b"wheel-build-A-5b4a43f1"
    bytes_b = b"wheel-build-B-63d3a5a1-CONCURRENT-OVERWRITE"
    sha_a = hashlib.sha256(bytes_a).hexdigest()
    sha_b = hashlib.sha256(bytes_b).hexdigest()
    assert sha_a != sha_b

    observed_local: dict[str, Any] = {}
    observed_ssh: dict[str, Any] = {}

    def fake_build(outdir, *, ref="HEAD", epoch=None, python_bin=sys.executable, stage_dir=None, runner=subprocess.run):
        assert stage_dir is not None
        staged = Path(stage_dir) / wheel_name
        staged.write_bytes(bytes_a)
        published = Path(outdir) / wheel_name
        published.write_bytes(bytes_a)
        # Immediately simulate build B clobbering the shared outdir filename!
        published.write_bytes(bytes_b)
        return {
            "ref": ref,
            "wheel_path": str(published),
            "wheel_filename": wheel_name,
            "wheel_sha256": sha_a,
            "staged_wheel_path": str(staged),
        }

    def fake_install_local(wheel, **kwargs):
        observed_local["wheel"] = Path(wheel)
        observed_local["bytes"] = Path(wheel).read_bytes()
        observed_local["expected_sha256"] = kwargs.get("expected_sha256")
        return {
            "target": "local",
            "wheel_path": str(wheel),
            "wheel_sha256": kwargs["expected_sha256"],
            "multi_nlink": 0,
            "installed_presets": ["p1"],
        }

    def fake_deploy_ssh(wheel, **kwargs):
        observed_ssh["wheel"] = Path(wheel)
        observed_ssh["bytes"] = Path(wheel).read_bytes()
        observed_ssh["expected_sha256"] = kwargs.get("expected_sha256")
        return {
            "target": kwargs["target"],
            "remote_wheel": f"/tmp/stage/{wheel_name}",
            "wheel_sha256": kwargs["expected_sha256"],
            "multi_nlink": 0,
            "installed_presets": ["p1"],
        }

    monkeypatch.setattr(mod, "build_reproducible_wheel", fake_build)
    monkeypatch.setattr(mod, "install_local_wheel", fake_install_local)
    monkeypatch.setattr(mod, "deploy_ssh_wheel", fake_deploy_ssh)

    rc = mod.main(
        [
            "--build",
            "--install-local",
            "--ssh",
            "operator@example-host",
            "--outdir",
            str(shared_outdir),
            "--json",
        ]
    )
    assert rc == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["build"]["wheel_sha256"] == sha_a
    # Shared outdir now holds build B, yet BOTH local and SSH received build A's private bytes & digest!
    assert (shared_outdir / wheel_name).read_bytes() == bytes_b
    assert observed_local["bytes"] == bytes_a
    assert observed_local["expected_sha256"] == sha_a
    assert observed_ssh["bytes"] == bytes_a
    assert observed_ssh["expected_sha256"] == sha_a
    # Private staging copy is cleaned up after main() returns.
    assert not observed_local["wheel"].exists()

    # Mismatched expected_sha256 fails closed BEFORE installing locally or uploading via SSH.
    real_install_local = _load_release_deploy().install_local_wheel
    real_deploy_ssh = _load_release_deploy().deploy_ssh_wheel
    tampered = shared_outdir / wheel_name
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        real_install_local(tampered, expected_sha256=sha_a)
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        real_deploy_ssh(tampered, target="operator@example-host", expected_sha256=sha_a)

    # R2 P1 #2: Relative --remote-home / --remote-dir / --remote-python / --remote-uv MUST anchor
    # against initial remote login cwd BEFORE `cd /tmp` (never installing presets under /tmp!).
    stage_cmd = mod.build_remote_stage_command(target="operator@example-host", remote_dir="rel/stage parent")
    assert "DIR=$(cd -- 'rel/stage parent' && pwd)" in stage_cmd[-1]

    remote_cwd = tmp_path / "remote_login"
    remote_cwd.mkdir()
    rel_stage = remote_cwd / "rel_stage"
    rel_stage.mkdir()
    staged_whl = rel_stage / wheel_name
    staged_whl.write_bytes(bytes_a)
    bin_dir = remote_cwd / "rel_bin"
    bin_dir.mkdir()
    log_file = remote_cwd / "invocations.log"

    fake_py = bin_dir / "python3"
    fake_py.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "PY cwd=%s args=%s\\n" "$(pwd)" "$*" >> {shlex.quote(str(log_file))}\n'
        'if [[ "$*" == *"workflow presets"* ]]; then\n'
        '  printf \'{"presets":[{"id":"alpha"}]}\\n\'\n'
        'elif [[ "$*" == *"json.load(sys.stdin)"* ]]; then\n'
        '  cat >/dev/null\n'
        '  printf "alpha\\n"\n'
        'elif [[ "$*" == *"MULTI_NLINK="* ]]; then\n'
        '  printf "MULTI_NLINK=0\\n"\n'
        'elif [[ "$*" == *"VERIFIED_ORIGIN="* ]]; then\n'
        '  printf "VERIFIED_ORIGIN=/remote/site/ergora/__init__.py\\n"\n'
        "fi\n",
        encoding="utf-8",
    )
    fake_py.chmod(0o755)
    fake_uv = bin_dir / "uv"
    fake_uv.write_text(
        f"#!/usr/bin/env bash\nprintf \"UV cwd=%s args=%s\\n\" \"$(pwd)\" \"$*\" >> {shlex.quote(str(log_file))}\n",
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)

    script = mod.build_remote_install_script(
        f"rel_stage/{wheel_name}",
        stage_dir="rel_stage",
        expected_sha256=sha_a,
        remote_python="rel_bin/python3",
        remote_uv="rel_bin/uv",
        remote_home="rel_home",
        extras="task-mcp",
    )
    proc = subprocess.run(
        ["bash", "-s"],
        input=script,
        cwd=str(remote_cwd),
        text=True,
        capture_output=True,
        check=True,
    )
    assert "INSTALLED_PRESETS=alpha" in proc.stdout
    log_text = log_file.read_text(encoding="utf-8")
    expected_home = str(remote_cwd / "rel_home")
    assert f"--home {expected_home} doctor --json" in log_text
    assert f"--home {expected_home} workflow install-preset alpha" in log_text
    assert "/tmp/rel_home" not in log_text
    assert f"{remote_cwd / 'rel_stage' / wheel_name}[task-mcp]" in log_text
    assert not rel_stage.exists()


@pytest.mark.usefixtures("supported_headless_preflight")
def test_session_next_r2_provider_contract_slice_waiver_failed_distill_and_live_grants(tmp_path: Path):
    state, _repo, wf_id = _make_demo_state(tmp_path)
    run = engine.start_run(
        state,
        raw_config={"project": "demo", "workflow": wf_id, "mode": "text-only", "goal": "R2 checks"},
        options=engine.StartOptions(auto_advance=False),
    )
    run_id = run["run_id"]
    first_leaf = run["leaves"][0]["path"]
    base_inspected = engine.inspect_run(state, run_id)

    # R2 P1 #3: Pre-dispatch remote measurement contract (no pending_measurement yet!) must NOT emit bare `run advance`.
    pre_dispatch = dict(base_inspected)
    pre_dispatch["status"] = "running"
    pre_dispatch["in_flight_leaves"] = []
    pre_dispatch["pending_measurement"] = None
    pre_dispatch["admission"] = {
        **(base_inspected.get("admission") or {}),
        "measurement_contract": {"provider": "simulated_queue_collector", "shot_limit": 4},
    }
    pre_proj = _session_projection.project_session_next(
        state,
        run_id,
        home=state.root,
        inspect_fn=lambda _st, _rid, clock=None: pre_dispatch,
        workflow_label_fn=lambda r: str(r.get("workflow", {}).get("id") or "test-loop"),
        retry_eligible_fn=lambda _st, _run: False,
    )
    assert pre_proj["phase"] == "runnable_remote_measurement"
    assert pre_proj["next_action"] == "inspect"
    assert "run status" in pre_proj["next_command"]
    assert "advance" not in pre_proj["action_commands"]
    assert "--measurement-provider" in pre_proj["input_required_actions"]["advance_with_provider"]["required_flags"]
    assert "stop" in pre_proj["action_commands"]

    # Non-final checkpoint on a remote-contract run requires `--measurement-provider` for `approve`,
    # whereas final acceptance `approve` (no writer dispatch) does NOT.
    pre_gate = dict(pre_dispatch)
    pre_gate["status"] = "awaiting_decision"
    pre_gate["pending_decision"] = {
        "decision_id": "dec-remote-1",
        "kind": "human_gate",
        "node": first_leaf,
        "short_node": "flow/map",
        "phase": "before",
        "round": 1,
        "options": ["approve", "abort"],
    }
    pre_gate_proj = _session_projection.project_session_next(
        state,
        run_id,
        home=state.root,
        inspect_fn=lambda _st, _rid, clock=None: pre_gate,
        workflow_label_fn=lambda r: str(r.get("workflow", {}).get("id") or "test-loop"),
        retry_eligible_fn=lambda _st, _run: False,
    )
    assert "approve" not in pre_gate_proj["action_commands"]
    assert "--measurement-provider" in pre_gate_proj["input_required_actions"]["approve"]["required_flags"]

    # R2 P1 #4a: `slice_metrics.budget_exceeded(run)` triggers `--waive-slice-budget` on final approval!
    exceeded_run = dict(base_inspected)
    exceeded_run["status"] = "awaiting_acceptance"
    exceeded_run["compaction_advisory"] = None
    exceeded_run["admission"] = {
        **(base_inspected.get("admission") or {}),
        "slice_policy": {"caps": {"round": {"max_files": 2}}},
    }
    exceeded_run["node_states"] = {
        first_leaf: {
            "status": "completed",
            "workspace_receipt": {
                "change_metrics": {
                    "round": {"status": "ok", "files": 5, "changed_lines": 100},
                }
            },
        }
    }
    exceeded_run["pending_decision"] = {
        "decision_id": "dec-slice-1",
        "kind": "final_acceptance",
        "node": "__final_acceptance__",
        "short_node": "final_acceptance",
        "phase": "after",
        "round": 1,
        "options": ["approve", "revise", "abort"],
    }
    exceeded_proj = _session_projection.project_session_next(
        state,
        run_id,
        home=state.root,
        inspect_fn=lambda _st, _rid, clock=None: exceeded_run,
        workflow_label_fn=lambda r: str(r.get("workflow", {}).get("id") or "test-loop"),
        retry_eligible_fn=lambda _st, _run: False,
    )
    assert "approve" not in exceeded_proj["action_commands"]
    assert "--waive-slice-budget" in exceeded_proj["input_required_actions"]["approve"]["required_flags"]

    # R2 P1 #4b: Settled failed run with failure `stop_reason` and NO operator STOP MUST offer `distill`!
    failed_run = dict(base_inspected)
    failed_run["status"] = "failed"
    failed_run["finished_at"] = "2026-12-22T01:05:00+00:00"
    failed_run["stop_reason"] = "Leaf root/execute failed: compiler error"
    failed_run["stop_request"] = None
    failed_run["pending_decision"] = None
    failed_run["reconciliation"] = None
    failed_run["in_flight_leaves"] = []
    failed_proj = _session_projection.project_session_next(
        state,
        run_id,
        home=state.root,
        inspect_fn=lambda _st, _rid, clock=None: failed_run,
        workflow_label_fn=lambda r: str(r.get("workflow", {}).get("id") or "test-loop"),
        retry_eligible_fn=lambda _st, _run: False,
    )
    assert "distill" in failed_proj["permitted_actions"]
    assert "distill" in failed_proj["action_commands"]
    # Whereas an actual operator `stop_request` blocks `distill`.
    failed_stopped = {**failed_run, "stop_request": {"reason": "operator halted"}}
    failed_stopped_proj = _session_projection.project_session_next(
        state,
        run_id,
        home=state.root,
        inspect_fn=lambda _st, _rid, clock=None: failed_stopped,
        workflow_label_fn=lambda r: str(r.get("workflow", {}).get("id") or "test-loop"),
        retry_eligible_fn=lambda _st, _run: False,
    )
    assert "distill" not in failed_stopped_proj["permitted_actions"]
    assert "distill" not in failed_stopped_proj["action_commands"]

    # R2 P1 #5: Live grants during active writer count active elapsed ONCE (wall + sprint) and exclude idle waits!
    now_mono = 1000.0
    fixed_clock = lambda: now_mono  # noqa: E731
    active_writer_run = {
        "status": "running",
        "round": 1,
        "config": {"budget": {"wall_seconds": 2400, "max_rounds": 3}},
        "execution_elapsed_seconds": 0.0,
        "pending_window_seconds": 0.5,
        "sprint_budget": {"active_limit_ms": 500_000, "active_spent_ms": 0},
        "sprint_window": {"writer": first_leaf, "started": now_mono - 2.38, "opening_spent_ms": 0},
        "in_flight_leaves": [{"node": first_leaf, "agent_run_id": "att-live-1", "round": 1}],
        "node_states": {first_leaf: {"status": "dispatched", "last_run_id": "att-live-1"}},
    }
    live_bal = engine.remaining_grant_balances(active_writer_run, clock=fixed_clock)
    assert live_bal["active_window_seconds"] == pytest.approx(2.38, abs=0.01)
    assert live_bal["wall_seconds_remaining"] == pytest.approx(2397.62, abs=0.01)
    assert live_bal["sprint_budget"]["active_remaining_seconds"] == pytest.approx(497.62, abs=0.01)

    # Idle external wait excludes live ticking (only persisted pending_window_seconds=0.5 applies).
    idle_wait_run = {**active_writer_run, "status": "waiting_external"}
    idle_bal = engine.remaining_grant_balances(idle_wait_run, clock=fixed_clock)
    assert idle_bal["active_window_seconds"] == pytest.approx(0.5, abs=0.01)
    assert idle_bal["wall_seconds_remaining"] == pytest.approx(2399.5, abs=0.01)
    assert idle_bal["sprint_budget"]["active_remaining_seconds"] == pytest.approx(499.5, abs=0.01)


def test_r2_external_ops_single_snapshot_and_html_unknown_waits(tmp_path: Path, monkeypatch):
    state = State(tmp_path / "state")
    run_id = _seed_trajectory_run(
        state,
        "0000000000000041",
        status="waiting_external",
        external_ops=[{"op_id": "op-snap-1", "state": "running_external", "provider": "slurm"}],
    )

    # R2 P1 #6a: Commit a second active op from a separate connection BETWEEN query 1 (COUNT)
    # and query 2 (SELECT rows) inside `_external_ops_for_run`; single BEGIN DEFERRED snapshot
    # MUST keep total == active_count == len(active) == 1 (NEVER 2 rows with total=1!).
    orig_connect = state.connect
    inserted = {"done": False}

    class _ProxyConn:
        def __init__(self, conn):
            self._conn = conn

        def __getattr__(self, name):
            return getattr(self._conn, name)

        def execute(self, sql, params=()):
            if "ORDER BY CASE state" in sql and not inserted["done"]:
                inserted["done"] = True
                ts = "2026-12-22T01:02:00+00:00"
                with State(state.root).transaction() as writer_db:
                    writer_db.execute(
                        "INSERT INTO external_operations(op_id, run_id, leaf_path, attempt_id, operation_key, request_digest, "
                        "provider, state, external_handle, result_document, owner_epoch, fencing_epoch, created_at, updated_at) "
                        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            "op-snap-2",
                            run_id,
                            "root/execute",
                            "att-2",
                            "op-snap-2-key",
                            "d" * 64,
                            "slurm",
                            "running_external",
                            "job-2",
                            None,
                            json.dumps([1, 1, "boot-1"]),
                            1,
                            ts,
                            ts,
                        ),
                    )
            return self._conn.execute(sql, params)

    from contextlib import contextmanager

    @contextmanager
    def wrapped_connect(*args, **kwargs):
        with orig_connect(*args, **kwargs) as db:
            yield _ProxyConn(db)

    monkeypatch.setattr(state, "connect", wrapped_connect)
    ops_snap = rsi_observability._external_ops_for_run(state, run_id)
    assert inserted["done"] is True
    assert ops_snap["status"] == "available"
    assert ops_snap["total"] == 1
    assert ops_snap["active_count"] == 1
    assert len(ops_snap["active"]) == 1

    # R2 P1 #6b: HTML summary preserves unknown wait counts explicitly instead of rendering 0!
    all_unknown_html = rsi_observability.render_trajectories_html(
        {
            "trajectories": [
                {
                    "run_id": "run-unavail-1",
                    "project": "demo",
                    "status": "running",
                    "search_path": {
                        "waits": {
                            "status": "unavailable",
                            "open_external_operations_total": None,
                            "open_external_operations": [],
                        }
                    },
                }
            ]
        }
    )
    assert "0 / unknown" in all_unknown_html
    assert "unavailable for 1 run(s)" in all_unknown_html

    mixed_html = rsi_observability.render_trajectories_html(
        {
            "trajectories": [
                {
                    "run_id": "run-known-1",
                    "project": "demo",
                    "status": "running",
                    "search_path": {
                        "waits": {
                            "status": "available",
                            "open_external_operations_total": 2,
                            "open_external_operations": [],
                        }
                    },
                },
                {
                    "run_id": "run-unavail-2",
                    "project": "demo",
                    "status": "running",
                    "search_path": {
                        "waits": {
                            "status": "unavailable",
                            "open_external_operations_total": None,
                            "open_external_operations": [],
                        }
                    },
                },
            ]
        }
    )
    assert "0 / 2 (+1 unknown)" in mixed_html


def test_r2_candidate_history_clean_skip_shot_rejections_and_diagnostic_only_landing():
    # R2 P1 #7: Clean exploration skip in round 1 must NOT become round 2's parent, and a 3-shot sprint
    # containing `oom`, `numerical_rejected`, and `measured` winner must report both rejections with commit IDs!
    baseline = "1" * 40
    commit_oom = "2" * 40
    commit_num = "3" * 40
    commit_win = "4" * 40
    run_trial: dict[str, Any] = {
        "run_id": "0000000000000042",
        "project": "demo",
        "status": "completed",
        "round": 2,
        "working_incumbent_head": commit_win,
        "initial_context": {"workspace_baseline_head": baseline},
        "admission": {"trial_roles": {"writer": "root/execute", "reviewer": "root/review"}},
        "leaves": [
            {
                "path": "root/execute",
                "short_path": "execute",
                "role": "implementer",
                "permissions": {"write": ["workspace"]},
            },
            {
                "path": "root/review",
                "short_path": "review",
                "role": "reviewer",
                "review_requirement": "required",
                "permissions": {},
            },
        ],
        "round_history": [
            {
                "round": 1,
                "partial": True,
                "review_skip": {
                    "reason": "clean_unchanged_exploration",
                    "round": 1,
                    "working_incumbent_head": baseline,
                },
                "node_states": {
                    "root/execute": {"status": "completed", "last_run_id": "writer-r1-skip"},
                    "root/review": {"status": "pending", "last_run_id": None},
                },
                "trial_measurements": [
                    {
                        "round": 1,
                        "ordinal": 1,
                        "op_id": "m-r1-1",
                        "candidate_commit": "a" * 40,
                        "purpose": "trial",
                        "status": "measured",
                    }
                ],
            }
        ],
        "node_states": {
            "root/execute": {"status": "completed", "last_run_id": "writer-r2"},
            "root/review": {"status": "completed", "last_run_id": "reviewer-r2", "verdict": "approve"},
        },
        "trial_measurements": [
            {
                "round": 2,
                "ordinal": 1,
                "op_id": "m-r2-1",
                "candidate_commit": commit_oom,
                "purpose": "trial",
                "status": "oom",
            },
            {
                "round": 2,
                "ordinal": 2,
                "op_id": "m-r2-2",
                "candidate_commit": commit_num,
                "purpose": "trial",
                "status": "numerical_rejected",
            },
            {
                "round": 2,
                "ordinal": 3,
                "op_id": "m-r2-3",
                "candidate_commit": commit_win,
                "purpose": "milestone",
                "status": "measured",
            },
        ],
        "settlement": {
            "round": 2,
            "candidate_disposition": "advance_incumbent",
            "measured_candidate": commit_win,
            "comparator_commit": baseline,
            "working_incumbent_head": commit_win,
            "verdict": "approve",
        },
        "acceptance_report": {"status": "completed", "candidate_disposition": "advance_incumbent"},
    }
    lineage, _ = _search_path._extract_lineage(run_trial)
    r2_step = next(step for step in lineage["steps"] if step["round"] == 2)
    assert r2_step["parent_round"] is None
    assert r2_step["parent_attempt"] is None
    assert r2_step["comparator_commit"] == baseline

    rejected, _, _, _ = _search_path._extract_candidates_failures_and_verdicts(run_trial)
    by_commit = {item.get("candidate_commit"): item for item in rejected}
    assert commit_oom in by_commit and by_commit[commit_oom]["status"] == "oom"
    assert commit_num in by_commit and by_commit[commit_num]["status"] == "numerical_rejected"
    assert commit_win not in by_commit

    # R2 P1 #8: Approved, manually accepted `diagnostic_only` trial with unchanged baseline MUST report `landed=False`!
    diag_run = {
        "run_id": "0000000000000043",
        "project": "demo",
        "status": "completed",
        "round": 1,
        "working_incumbent_head": baseline,
        "initial_context": {"workspace_baseline_head": baseline},
        "admission": {"trial_roles": {"writer": "root/execute", "reviewer": "root/review"}},
        "leaves": run_trial["leaves"],
        "settlement": {
            "round": 1,
            "candidate_disposition": "diagnostic_only",
            "measured_candidate": baseline,
            "comparator_commit": baseline,
            "working_incumbent_head": baseline,
            "verdict": "approve",
        },
        "acceptance_report": {
            "status": "completed",
            "candidate_disposition": "diagnostic_only",
            "working_incumbent_head": baseline,
        },
    }
    snap = {"status": "completed"}
    approved_review = {
        "review_outcome": "approved",
        "all_reviews_approved": True,
        "acceptance_source": "human_final_accept",
    }
    diag_outcomes = _search_path._extract_outcomes(diag_run, snap, approved_review, complete=True)
    assert diag_outcomes["completed"] is True
    assert diag_outcomes["accepted"] is True
    assert diag_outcomes["all_reviews_approved"] is True
    assert diag_outcomes["landing"]["landed"] is False
    assert diag_outcomes["landing"]["incumbent_advanced"] is False
    assert diag_outcomes["landing"]["landing_evidence"] == "diagnostic_only"

    # By contrast, verified `advance_incumbent` with changed incumbent reports `landed=True`.
    adv_outcomes = _search_path._extract_outcomes(run_trial, snap, approved_review, complete=True)
    assert adv_outcomes["landing"]["landed"] is True
    assert adv_outcomes["landing"]["incumbent_advanced"] is True
    assert adv_outcomes["landing"]["landing_evidence"] == "advance_incumbent"


def test_r3_remote_contract_without_active_measurement_keeps_stop_and_retry_template(tmp_path: Path):
    state = State(tmp_path / "state")
    run_id = "0000000000000042"
    base_run = {
        "run_id": run_id,
        "admission": {"measurement_contract": {"provider": "simulated_queue_collector", "shot_limit": 4}},
        "pending_measurement": None,
    }
    agent_op = {"op_id": "job-1", "operation_key": "agent-key-1", "state": "running_external"}

    # Agent wait with remote contract & no active measurement keeps bare `stop`.
    _, perm_wait, _, _, cmds_wait, req_wait = _session_projection._plan_actions(
        state,
        {**base_run, "status": "waiting_external"},
        prefix=["ergora"],
        pending_gate=None,
        ops_info={"active": [agent_op]},
        selected_op=agent_op,
        stop_requested=False,
        retry_eligible_fn=lambda _st, _r: False,
    )
    assert "stop" in perm_wait
    assert "stop" in cmds_wait
    assert "stop_with_provider" not in req_wait

    # Reconciliation with remote contract & no active measurement keeps bare `stop`.
    _, perm_rec, _, _, cmds_rec, req_rec = _session_projection._plan_actions(
        state,
        {**base_run, "status": "needs_reconciliation"},
        prefix=["ergora"],
        pending_gate=None,
        ops_info={"active": [], "unknown_count": 0},
        selected_op=None,
        stop_requested=False,
        retry_eligible_fn=lambda _st, _r: False,
    )
    assert "stop" in perm_rec
    assert "stop" in cmds_rec
    assert "stop_with_provider" not in req_rec

    # Retry-eligible failed run with remote contract uses aligned `"retry_failed"` key in BOTH sets (B1).
    _, perm_fail, _, _, cmds_fail, req_fail = _session_projection._plan_actions(
        state,
        {**base_run, "status": "failed", "finished_at": "2026-12-22T01:05:00+00:00"},
        prefix=["ergora"],
        pending_gate=None,
        ops_info={},
        selected_op=None,
        stop_requested=False,
        retry_eligible_fn=lambda _st, _r: True,
    )
    assert "retry_failed" in perm_fail
    assert "retry_failed" not in cmds_fail
    assert "retry_failed" in req_fail
    assert "--retry-failed" in req_fail["retry_failed"]["command_template"]
    assert "--measurement-provider" in req_fail["retry_failed"]["required_flags"]

    # Mixed active operations: selected agent wait + separate active remote measurement MUST hide bare `stop` (B2).
    remote_meas_op = {
        "op_id": "meas-op-1",
        "operation_key": "meas-op-1",
        "provider": "simulated_queue_collector",
        "state": "running_external",
    }
    _, perm_mixed, _, _, cmds_mixed, req_mixed = _session_projection._plan_actions(
        state,
        {**base_run, "status": "waiting_external"},
        prefix=["ergora"],
        pending_gate=None,
        ops_info={"active": [agent_op, remote_meas_op]},
        selected_op=agent_op,
        stop_requested=False,
        retry_eligible_fn=lambda _st, _r: False,
    )
    assert "stop" not in perm_mixed
    assert "stop" not in cmds_mixed
    assert "stop_with_provider" in req_mixed


def test_release_deploy_offline_no_deps_and_uv_cache_dir_quoting(tmp_path: Path):
    mod = _load_release_deploy()

    # Defaults leave air-gapped knobs disabled and emit no extra UV env/flags.
    defaults = mod.build_parser().parse_args(["--build"])
    assert defaults.remote_offline is False
    assert defaults.remote_no_deps is False
    assert defaults.remote_uv_cache_dir is None
    default_script = mod.build_remote_install_script(
        "/tmp/stage/ergora-0.2.0-py3-none-any.whl",
        stage_dir="/tmp/stage",
        expected_sha256="a" * 64,
    )
    assert "UV_OFFLINE=1" not in default_script
    assert "UV_CACHE_DIR=" not in default_script
    assert "--no-deps" not in default_script

    # CLI parsing & invalid cache path rejection.
    parsed = mod.build_parser().parse_args([
        "--wheel",
        str(tmp_path / "pkg.whl"),
        "--ssh",
        "operator@example-host",
        "--remote-offline",
        "--remote-no-deps",
        "--remote-uv-cache-dir",
        "/var/cache/uv mirror",
    ])
    assert parsed.remote_offline is True
    assert parsed.remote_no_deps is True
    assert parsed.remote_uv_cache_dir == "/var/cache/uv mirror"
    for bad_cache in ("/tmp/bad\nrm -rf /", "/tmp/cache\n", "\t/tmp/cache", "--evil-flag"):
        with pytest.raises(ValueError, match="Invalid remote uv cache directory"):
            mod.build_remote_install_script(
                "/tmp/stage/ergora.whl",
                stage_dir="/tmp/stage",
                expected_sha256="a" * 64,
                remote_uv_cache_dir=bad_cache,
            )

    # P2-9: Invalid cache path fails BEFORE any remote staging/SCP/upload command is invoked!
    bad_wheel = tmp_path / "precheck.whl"
    bad_wheel.write_bytes(b"wheel-precheck")
    runner_calls: list[list[str]] = []
    for bad_cache in ("/tmp/cache\n", "\t/tmp/cache", "/tmp/bad\nrm -rf /"):
        with pytest.raises(ValueError, match="Invalid remote uv cache directory"):
            mod.deploy_ssh_wheel(
                bad_wheel,
                target="operator@example-host",
                remote_uv_cache_dir=bad_cache,
                runner=lambda argv, **kwargs: runner_calls.append(list(argv)),  # type: ignore[arg-type]
            )
    assert runner_calls == []

    # Validated (stripped) cache path matches identically in remote script and returned summary.
    seen_scripts: list[str] = []

    def ok_ssh_runner(argv, **kwargs):
        if argv[0] == "ssh" and "mktemp -d" in argv[-1]:
            return subprocess.CompletedProcess(argv, 0, stdout="/tmp/stage-ok\n", stderr="")
        if argv[-1] == "bash -s":
            seen_scripts.append(str(kwargs.get("input") or ""))
        return subprocess.CompletedProcess(
            argv, 0, stdout="MULTI_NLINK=0\nVERIFIED_ORIGIN=/site/ergora/__init__.py\nINSTALLED_PRESETS=a\n", stderr="",
        )

    dep_summary = mod.deploy_ssh_wheel(
        bad_wheel,
        target="operator@example-host",
        remote_uv_cache_dir="  /var/cache/uv mirror  ",
        remote_offline=True,
        remote_no_deps=True,
        runner=ok_ssh_runner,
    )
    assert dep_summary["remote_uv_cache_dir"] == "/var/cache/uv mirror"
    assert seen_scripts and "REMOTE_UV_CACHE_DIR=$(_anchor '/var/cache/uv mirror')" in seen_scripts[0]
    assert 'UV_OFFLINE=1 "$REMOTE_UV" pip check --python "$REMOTE_PY"' in seen_scripts[0]
    assert "VERIFIED_NO_DEPS=ok" in seen_scripts[0]

    # P2-10: Offline --remote-no-deps probe fails loudly when a required distribution is missing
    # AND when `uv pip check` reports an incompatible installed specifier (e.g. nh3==0.3.7 vs nh3>=0.3.8)!
    missing_probe = (
        "import importlib.metadata as m\n"
        "orig = m.distribution\n"
        "class FakeDist:\n"
        "    requires = ['definitely-missing-required-pkg-xyz>=1.0']\n"
        "m.distribution = lambda name: FakeDist() if name == 'ergora' else orig(name)\n"
        + mod._NO_DEPS_REQUIREMENTS_PROBE
    )
    fail_probe = subprocess.run(
        [sys.executable, "-c", missing_probe, ""],
        text=True,
        capture_output=True,
        check=False,
    )
    assert fail_probe.returncode != 0
    assert "definitely-missing-required-pkg-xyz" in fail_probe.stderr
    ok_probe = subprocess.run(
        [sys.executable, "-c", mod._NO_DEPS_REQUIREMENTS_PROBE, ""],
        text=True,
        capture_output=True,
        check=False,
    )
    assert ok_probe.returncode == 0, ok_probe.stderr
    assert "VERIFIED_NO_DEPS=ok" in ok_probe.stdout

    # P2-10 without `packaging`: active extra pin `mcp==2.3.0` MUST reject installed `mcp==2.4.0`,
    # accept `mcp==2.3.0`, and fail closed on unsupported specifiers like `~=1.0`!
    def _run_no_packaging_probe(fake_reqs: list[str], fake_versions: dict[str, str], extras_arg: str):
        code = (
            "import importlib.metadata as m, sys\n"
            "sys.modules['packaging'] = None\n"
            "sys.modules['packaging.requirements'] = None\n"
            f"REQS = {fake_reqs!r}\n"
            f"VERS = {fake_versions!r}\n"
            "class FakeDist:\n"
            "    def __init__(self, ver, reqs=None):\n"
            "        self.version = ver\n"
            "        self.requires = reqs\n"
            "def _dist(name):\n"
            "    if name == 'ergora':\n"
            "        return FakeDist('0.2.0', REQS)\n"
            "    if name in VERS:\n"
            "        return FakeDist(VERS[name])\n"
            "    raise m.PackageNotFoundError(name)\n"
            "m.distribution = _dist\n"
            + mod._NO_DEPS_REQUIREMENTS_PROBE
        )
        return subprocess.run([sys.executable, "-c", code, extras_arg], text=True, capture_output=True, check=False)

    bad_extra = _run_no_packaging_probe(["mcp==2.3.0; extra == 'task-mcp'"], {"mcp": "2.4.0"}, "task-mcp")
    assert bad_extra.returncode != 0
    assert "mcp==2.4.0 does not satisfy ==2.3.0" in bad_extra.stderr
    good_extra = _run_no_packaging_probe(["mcp==2.3.0; extra == 'task-mcp'"], {"mcp": "2.3.0"}, "task-mcp")
    assert good_extra.returncode == 0, good_extra.stderr
    assert "VERIFIED_NO_DEPS=ok" in good_extra.stdout
    unsupported_spec = _run_no_packaging_probe(["foo~=1.0; extra == 'task-mcp'"], {"foo": "1.2"}, "task-mcp")
    assert unsupported_spec.returncode != 0
    assert "requires packaging to verify" in unsupported_spec.stderr

    # Generated script quotes spaced & relative cache dirs, anchors before `cd /tmp`, and passes UV_OFFLINE + --no-deps.
    wheel_name = "ergora-0.2.0-py3-none-any.whl"
    wheel_bytes = b"airgapped-wheel-payload"
    wheel_sha = hashlib.sha256(wheel_bytes).hexdigest()
    remote_cwd = tmp_path / "airgap_remote"
    rel_stage = remote_cwd / "stage_dir"
    rel_stage.mkdir(parents=True)
    (rel_stage / wheel_name).write_bytes(wheel_bytes)
    bin_dir = remote_cwd / "bin"
    bin_dir.mkdir()
    log_file = remote_cwd / "uv_env.log"

    fake_py = bin_dir / "python3"
    fake_py.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$*" == *"workflow presets"* ]]; then\n'
        '  printf \'{"presets":[{"id":"alpha"}]}\\n\'\n'
        'elif [[ "$*" == *"json.load(sys.stdin)"* ]]; then\n'
        '  cat >/dev/null\n'
        '  printf "alpha\\n"\n'
        'elif [[ "$*" == *"MULTI_NLINK="* ]]; then\n'
        '  printf "MULTI_NLINK=0\\n"\n'
        'elif [[ "$*" == *"VERIFIED_ORIGIN="* ]]; then\n'
        '  printf "VERIFIED_ORIGIN=/remote/site/ergora/__init__.py\\n"\n'
        'elif [[ "$*" == *"VERIFIED_NO_DEPS=ok"* ]]; then\n'
        '  printf "VERIFIED_NO_DEPS=ok\\n"\n'
        "fi\n",
        encoding="utf-8",
    )
    fake_py.chmod(0o755)
    fake_uv = bin_dir / "uv"
    fake_uv.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1 $2" == "pip check" && "${FAIL_PIP_CHECK:-0}" == "1" ]]; then\n'
        '  echo "ergora requires nh3>=0.3.8, but nh3 0.3.7 is installed" >&2\n'
        "  exit 1\n"
        "fi\n"
        f'printf "LINK=%s OFFLINE=%s CACHE=%s ARGS=%s\\n" "${{UV_LINK_MODE:-}}" "${{UV_OFFLINE:-}}" "${{UV_CACHE_DIR:-}}" "$*" >> {shlex.quote(str(log_file))}\n',
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)

    script = mod.build_remote_install_script(
        f"stage_dir/{wheel_name}",
        stage_dir="stage_dir",
        expected_sha256=wheel_sha,
        remote_python="bin/python3",
        remote_uv="bin/uv",
        remote_offline=True,
        remote_no_deps=True,
        remote_uv_cache_dir="uv cache/offline mirror",
    )
    assert "REMOTE_UV_CACHE_DIR=$(_anchor 'uv cache/offline mirror')" in script
    assert (
        'UV_LINK_MODE=copy UV_OFFLINE=1 UV_CACHE_DIR="$REMOTE_UV_CACHE_DIR" '
        '"$REMOTE_UV" pip install --python "$REMOTE_PY" --reinstall-package ergora --no-deps "$REMOTE_SPEC"'
    ) in script
    assert 'UV_OFFLINE=1 "$REMOTE_UV" pip check --python "$REMOTE_PY"' in script

    # Non-zero `uv pip check` MUST abort the remote deploy BEFORE doctor or preset installation!
    bad_stage = remote_cwd / "stage_bad"
    bad_stage.mkdir()
    (bad_stage / wheel_name).write_bytes(wheel_bytes)
    bad_script = mod.build_remote_install_script(
        f"stage_bad/{wheel_name}",
        stage_dir="stage_bad",
        expected_sha256=wheel_sha,
        remote_python="bin/python3",
        remote_uv="bin/uv",
        remote_offline=True,
        remote_no_deps=True,
    )
    clean_env = {k: v for k, v in os.environ.items() if k != "UV_CACHE_DIR"}
    failed_check = subprocess.run(
        ["bash", "-s"],
        input=bad_script,
        cwd=str(remote_cwd),
        env={**clean_env, "FAIL_PIP_CHECK": "1"},
        text=True,
        capture_output=True,
        check=False,
    )
    assert failed_check.returncode != 0
    assert "nh3>=0.3.8" in failed_check.stderr
    assert "INSTALLED_PRESETS=" not in failed_check.stdout

    proc = subprocess.run(
        ["bash", "-s"],
        input=script,
        cwd=str(remote_cwd),
        env=clean_env,
        text=True,
        capture_output=True,
        check=True,
    )
    assert "INSTALLED_PRESETS=alpha" in proc.stdout
    expected_cache = str(remote_cwd / "uv cache/offline mirror")
    log_text = log_file.read_text(encoding="utf-8")
    assert f"LINK=copy OFFLINE=1 CACHE={expected_cache}" in log_text
    assert "--reinstall-package ergora --no-deps" in log_text
    assert "OFFLINE=1 CACHE= ARGS=pip check --python" in log_text


def test_run_start_preview_landlock_abi_diagnostic(tmp_path: Path, monkeypatch, capsys):
    import shutil
    import sqlite3

    from ergora.autopilot.workspace.execution import sandbox as ws_sandbox
    from ergora.runtime import landlock

    # P1-1A: Absent home MUST NOT create any directory, database, or .schema.lock on `--preview`!
    absent_home = tmp_path / "absent-home"
    missing_cfg = tmp_path / "missing.json"
    assert cli.main(["--home", str(absent_home), "run", "start", str(missing_cfg), "--preview"]) == 2
    assert "No existing Ergora state" in capsys.readouterr().err
    assert not absent_home.exists()

    state, repo, wf_id = _make_demo_state(tmp_path)
    cfg_path = tmp_path / "run.json"
    cfg_path.write_text(
        json.dumps({
            "project": "demo",
            "workflow": wf_id,
            "workspace_dir": str(repo),
            "goal": "Preview Landlock ABI compatibility",
        }),
        encoding="utf-8",
    )

    # P1-1B: Existing home in DELETE journal mode with no .schema.lock MUST stay byte-identical on `--preview`!
    delete_home = tmp_path / "delete-home"
    shutil.copytree(state.root, delete_home)
    for sidecar in (".schema.lock", "ergora.sqlite3-wal", "ergora.sqlite3-shm"):
        (delete_home / sidecar).unlink(missing_ok=True)
    with sqlite3.connect(delete_home / "ergora.sqlite3") as conn:
        assert conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
    for sidecar in (".schema.lock", "ergora.sqlite3-wal", "ergora.sqlite3-shm"):
        (delete_home / sidecar).unlink(missing_ok=True)

    def _home_inventory(root: Path) -> dict[str, tuple[int, str]]:
        return {
            str(p.relative_to(root)): (p.stat().st_size, hashlib.sha256(p.read_bytes()).hexdigest())
            for p in sorted(root.rglob("*"))
            if p.is_file()
        }

    before_inventory = _home_inventory(delete_home)
    assert cli.main(["--home", str(delete_home), "run", "start", str(cfg_path), "--preview"]) == 0
    assert json.loads(capsys.readouterr().out)["diagnostics"] == []
    assert _home_inventory(delete_home) == before_inventory
    assert not (delete_home / ".schema.lock").exists()
    with sqlite3.connect(f"{(delete_home / 'ergora.sqlite3').as_uri()}?mode=ro", uri=True) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"

    abi1 = landlock.LandlockProbe(
        supported=True, abi_version=1, platform="linux", machine="x86_64", handled_access_fs=0x1FFF, reason="",
    )
    abi4 = landlock.LandlockProbe(
        supported=True, abi_version=4, platform="linux", machine="x86_64", handled_access_fs=0xFFFF, reason="",
    )

    # 1. ABI v1 + strict_acceptance (--acceptance-arg) -> surfaces actionable error diagnostic in JSON & human preview!
    monkeypatch.setattr(landlock, "probe_landlock", lambda: abi1)
    monkeypatch.setattr(
        ws_sandbox,
        "probe_acceptance_host_sandbox",
        lambda workspace, *, profile="strict_acceptance", min_abi=None: (
            (True, None)
            if profile != "strict_acceptance"
            else (False, "sandbox_unavailable: Landlock ABI v1 < required v4")
        ),
    )
    assert cli.main([
        "--home", str(state.root), "run", "start", str(cfg_path),
        "--preview", "--acceptance-arg", "pytest", "--acceptance-arg=-q",
    ]) == 0
    preview_v1 = json.loads(capsys.readouterr().out)
    assert len(preview_v1["diagnostics"]) == 1
    diag = preview_v1["diagnostics"][0]
    assert diag["code"] == "acceptance_sandbox_incompatible"
    assert diag["severity"] == "error"
    assert diag["profile"] == "strict_acceptance"
    assert diag["observed_abi"] == 1
    assert diag["required_abi"] == 4
    assert "ABI v1" in diag["message"] and ">= 4" in diag["message"]
    assert "read_only_detached" in diag["remediation"]

    # Human preview output also renders both the diagnostic message and remediation.
    assert cli.main([
        "--home", str(state.root), "run", "start", str(cfg_path),
        "--preview", "--format", "human", "--acceptance-arg", "pytest",
    ]) == 0
    human_out = capsys.readouterr().out
    assert "Detected Landlock ABI v1" in human_out
    assert "remediation:" in human_out and "read_only_detached" in human_out

    # P1-2: Preview matches live admission for verifier `-I` (strict ABI 4) vs `-I -B` (pinned offline verifier ABI 1),
    # invalid detached packager, and missing workspace_dir!
    ext_verifier = (tmp_path / "external_verifier.py").resolve()
    ext_verifier.write_text("print('ok')\n", encoding="utf-8")
    mc = {
        "shot_limit": 2,
        "configurations": {"final_cold": {"role": "final"}},
        "workload_digest": "1" * 64,
        "hardware_class": "1x-gpu",
        "scoring_window_digest": "2" * 64,
        "comparison_policy_digest": "3" * 64,
        "metric": "goodput_rps",
        "unit": "req/s",
        "direction": "at_least",
    }
    # 2a. `python -I /abs/verify.py` (missing `-B`) -> strict_acceptance -> ABI 1 incompatible!
    cfg_no_b = tmp_path / "verifier_no_b.json"
    cfg_no_b.write_text(
        json.dumps({
            "project": "demo",
            "workflow": "training-optimization-loop",
            "workspace_dir": str(repo),
            "goal": "Test -I without -B",
            "measurement_contract": mc,
            "acceptance_command": {"argv": [sys.executable, "-I", str(ext_verifier)]},
        }),
        encoding="utf-8",
    )
    assert cli.main(["--home", str(state.root), "run", "start", str(cfg_no_b), "--preview"]) == 0
    prev_no_b = json.loads(capsys.readouterr().out)
    assert len(prev_no_b["diagnostics"]) == 1
    assert prev_no_b["diagnostics"][0]["profile"] == "strict_acceptance"
    assert prev_no_b["diagnostics"][0]["required_abi"] == 4

    # 2b. `python -I -B /abs/verify.py` -> pinned_offline_verifier -> ABI 1 compatible!
    cfg_with_b = tmp_path / "verifier_with_b.json"
    cfg_with_b.write_text(
        json.dumps({
            "project": "demo",
            "workflow": "training-optimization-loop",
            "workspace_dir": str(repo),
            "goal": "Test -I -B",
            "measurement_contract": mc,
            "acceptance_command": {"argv": [sys.executable, "-I", "-B", str(ext_verifier)]},
        }),
        encoding="utf-8",
    )
    assert cli.main(["--home", str(state.root), "run", "start", str(cfg_with_b), "--preview"]) == 0
    prev_with_b = json.loads(capsys.readouterr().out)
    assert prev_with_b["diagnostics"] == []

    # 2c. Invalid read_only_detached packager (missing `-I -B`) fails closed just like live admission!
    cfg_bad_pack = tmp_path / "bad_packager.json"
    cfg_bad_pack.write_text(
        json.dumps({
            "project": "demo",
            "workflow": wf_id,
            "workspace_dir": str(repo),
            "goal": "Invalid detached packager",
            "acceptance_command": {"argv": [sys.executable, "-I", str(ext_verifier)], "read_only_detached": True},
        }),
        encoding="utf-8",
    )
    assert cli.main(["--home", str(state.root), "run", "start", str(cfg_bad_pack), "--preview"]) == 2
    assert "read_only_detached requires the host interpreter, -I -B" in capsys.readouterr().err

    # 2d. Missing workspace_dir with acceptance_command fails closed just like live admission!
    cfg_no_ws = tmp_path / "no_workspace.json"
    cfg_no_ws.write_text(
        json.dumps({
            "project": "demo",
            "workflow": wf_id,
            "goal": "Missing workspace",
            "acceptance_command": {"argv": ["pytest"]},
        }),
        encoding="utf-8",
    )
    assert cli.main(["--home", str(state.root), "run", "start", str(cfg_no_ws), "--preview"]) == 2
    assert "acceptance_command requires workspace_dir" in capsys.readouterr().err

    # 3. ABI v1 WITHOUT --acceptance-arg -> stays completely silent!
    assert cli.main(["--home", str(state.root), "run", "start", str(cfg_path), "--preview"]) == 0
    preview_no_acc = json.loads(capsys.readouterr().out)
    assert preview_no_acc["diagnostics"] == []

    # 4. ABI v4 + passing sandbox probe -> stays completely silent even WITH --acceptance-arg!
    monkeypatch.setattr(landlock, "probe_landlock", lambda: abi4)
    monkeypatch.setattr(
        ws_sandbox,
        "probe_acceptance_host_sandbox",
        lambda workspace, *, profile="strict_acceptance", min_abi=None: (True, None),
    )
    assert cli.main([
        "--home", str(state.root), "run", "start", str(cfg_path),
        "--preview", "--acceptance-arg", "pytest", "--acceptance-arg=-q",
    ]) == 0
    preview_v4 = json.loads(capsys.readouterr().out)
    assert preview_v4["diagnostics"] == []
def test_session_projection_approval_requirements_ignore_unproduced_flags_and_keep_adjudication_optional():
    # Unproduced advisory fields (`hard_violation`, `blocks_acceptance`) and unproduced ledger fields
    # (`unresolved_blocking_findings`) must NOT fabricate required flags; only real slice_metrics.budget_exceeded applies.
    run_with_unproduced = {
        "status": "awaiting_acceptance",
        "compaction_advisory": {"hard_violation": True, "blocks_acceptance": True},
        "acceptance_report": {"review_ledger": {"unresolved_blocking_findings": [{"id": "f1"}]}},
    }
    assert _session_projection._approval_extra_input_requirements(
        run_with_unproduced, {"unresolved_blockers": 2},
    ) == []

    run_with_exceeded_slice = {
        "status": "awaiting_acceptance",
        "admission": {"slice_policy": {"caps": {"round": {"max_files": 2}}}},
        "node_states": {
            "root/worker": {
                "status": "completed",
                "workspace_receipt": {
                    "change_metrics": {"round": {"status": "ok", "files": 5, "changed_lines": 100}},
                },
            }
        },
    }
    assert _session_projection._approval_extra_input_requirements(
        run_with_exceeded_slice, {},
    ) == ["--waive-slice-budget"]
