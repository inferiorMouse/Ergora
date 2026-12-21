"""Run-bound read-only session projection CLI (`ergora session next RUN_ID`)."""

from __future__ import annotations

import json
import shlex
import sqlite3
from pathlib import Path
from typing import Any

from ergora.autopilot.coordination import engine
from ergora.autopilot.state import external_ops
from ergora.stdio import emit_json, emit_utf8
from ergora.storage.state import State

_OPEN_EXTERNAL_STATES = frozenset({external_ops.WAITING, external_ops.RUNNING, external_ops.UNKNOWN})


def register_session_parser(commands: Any) -> None:
    """Register the run-bound `ergora session` command group."""
    session = commands.add_parser("session", help="Inspect the next safe action for a live or historical Autopilot run")
    session.set_defaults(command="session")
    operations = session.add_subparsers(dest="operation", required=True, metavar="ACTION")

    nxt = operations.add_parser(
        "next",
        help="Project live fence, pending gate, remaining grants, and safe next command for RUN_ID",
        description=(
            "Read-only run-bound projection over existing Autopilot state. "
            "Creates no new session ID, table, or schema migration."
        ),
    )
    nxt.add_argument("run_id", help="Autopilot run ID from `ergora run list`")
    nxt.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")


def _cli_prefix(home: Path | None) -> list[str]:
    return ["ergora", "--home", str(home)] if home is not None else ["ergora"]


def _int_or_none(value: Any) -> int | None:
    return value if type(value) is int else None


def _float_or_none(value: Any) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    return None


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _read_run_metadata(state: State, run_id: str) -> tuple[int | None, int, bool, list[dict[str, Any]]]:
    def query(db: sqlite3.Connection) -> tuple[int | None, int, bool, list[dict[str, Any]]]:
        row = db.execute("SELECT fencing_epoch FROM autopilot_runs WHERE run_id=?", (run_id,)).fetchone()
        fence = int(row[0]) if row is not None and row[0] is not None else None
        seq_row = db.execute("SELECT COALESCE(MAX(seq), 0) FROM autopilot_events WHERE run_id=?", (run_id,)).fetchone()
        latest_seq = int(seq_row[0]) if seq_row is not None and seq_row[0] is not None else 0
        stop_row = db.execute(
            "SELECT 1 FROM autopilot_events WHERE run_id=? AND event='stop_requested' LIMIT 1",
            (run_id,),
        ).fetchone()
        ops = db.execute(
            "SELECT op_id, leaf_path, attempt_id, provider, state, external_handle, result_document, fencing_epoch, updated_at "
            "FROM external_operations WHERE run_id=? ORDER BY op_id LIMIT 64",
            (run_id,),
        ).fetchall()
        parsed_ops: list[dict[str, Any]] = []
        for op in ops:
            record = dict(op)
            if isinstance(record.get("result_document"), str):
                try:
                    record["result_document"] = json.loads(record["result_document"])
                except ValueError:
                    record["result_document"] = None
            parsed_ops.append(record)
        return fence, latest_seq, stop_row is not None, parsed_ops

    return state.read_query(query)


def _active_in_flight(run: dict[str, Any]) -> list[dict[str, Any]]:
    raw = run.get("in_flight_leaves")
    if isinstance(raw, list) and raw:
        return [item for item in raw if isinstance(item, dict)]
    single = run.get("in_flight")
    if isinstance(single, dict):
        return [single]
    return []


def _project_pending_gate(run: dict[str, Any]) -> dict[str, Any] | None:
    status = str(run.get("status") or "")
    pending = run.get("pending_decision")
    if status not in {"awaiting_decision", "awaiting_acceptance"} or not isinstance(pending, dict):
        return None
    card = pending.get("decision_card") if isinstance(pending.get("decision_card"), dict) else None
    options = [str(opt) for opt in (pending.get("options") or ()) if isinstance(opt, str)]
    gate: dict[str, Any] = {
        "decision_id": pending.get("decision_id"),
        "kind": pending.get("kind") or ("final_acceptance" if status == "awaiting_acceptance" else "node_checkpoint"),
        "node": pending.get("node"),
        "short_node": pending.get("short_node") or pending.get("node"),
        "phase": pending.get("phase") or ("after" if status == "awaiting_acceptance" else "before"),
        "round": _int_or_none(pending.get("round")) or _int_or_none(run.get("round")),
        "role": pending.get("role") or "operator",
        "options": options,
        "summary": pending.get("summary"),
        "expires_at": pending.get("expires_at"),
        "overdue": bool(run.get("checkpoint_overdue")),
    }
    if card is not None and isinstance(card.get("kind"), str):
        gate["decision_card_kind"] = card["kind"]
    if isinstance(pending.get("action_sha256"), str):
        gate["action_sha256"] = pending["action_sha256"]
    return gate


def _project_original_operation(
    run: dict[str, Any],
    open_ops: list[dict[str, Any]],
    pending_gate: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if open_ops:
        op = open_ops[0]
        agent_wait = external_ops.is_agent_external_wait(op)
        result: dict[str, Any] = {
            "kind": "agent_external_wait" if agent_wait else "external_operation",
            "op_id": str(op["op_id"]),
            "leaf_path": str(op["leaf_path"]),
            "attempt_id": str(op["attempt_id"]),
            "provider": str(op["provider"]),
            "state": str(op["state"]),
            "fencing_epoch": _int_or_none(op.get("fencing_epoch")),
            "updated_at": op.get("updated_at"),
        }
        if op.get("external_handle"):
            result["has_external_handle"] = True
        return result

    pending_measurement = run.get("pending_measurement")
    if isinstance(pending_measurement, dict):
        return {
            "kind": "pending_measurement",
            "op_id": pending_measurement.get("op_id"),
            "leaf_path": pending_measurement.get("leaf_path"),
            "attempt_id": pending_measurement.get("attempt_id"),
            "provider": pending_measurement.get("provider"),
            "configuration_ref": pending_measurement.get("configuration_ref"),
        }

    in_flight = _active_in_flight(run)
    if in_flight:
        first = in_flight[0]
        return {
            "kind": "in_flight_leaf",
            "node": first.get("node"),
            "agent_run_id": first.get("agent_run_id"),
            "round": _int_or_none(first.get("round")) or _int_or_none(run.get("round")),
            "in_flight_count": len(in_flight),
        }

    if pending_gate is not None:
        return {
            "kind": "checkpoint_gate",
            "node": pending_gate["node"],
            "short_node": pending_gate["short_node"],
            "phase": pending_gate["phase"],
            "decision_id": pending_gate["decision_id"],
        }

    if str(run.get("status") or "") not in engine.TERMINAL_STATUSES:
        nodes = _as_dict(run.get("node_states"))
        for leaf in _as_list(run.get("leaves")):
            if not isinstance(leaf, dict):
                continue
            path = leaf.get("path")
            nstate = nodes.get(path) if isinstance(path, str) else None
            if isinstance(nstate, dict) and nstate.get("status") != "completed":
                return {
                    "kind": "next_leaf",
                    "node": path,
                    "short_node": leaf.get("short_path") or path,
                    "role": leaf.get("role"),
                    "leaf_status": nstate.get("status"),
                }
    return None


def _project_remaining_grants(run: dict[str, Any]) -> dict[str, Any]:
    config = _as_dict(run.get("config"))
    budget = _as_dict(config.get("budget"))
    admission = _as_dict(run.get("admission"))

    wall_total = _float_or_none(budget.get("wall_seconds"))
    wall_elapsed = _float_or_none(run.get("execution_elapsed_seconds")) or 0.0
    wall_remaining = max(0.0, round(wall_total - wall_elapsed, 3)) if wall_total is not None else None

    rounds_current = _int_or_none(run.get("round")) or 0
    rounds_max = _int_or_none(budget.get("max_rounds"))
    rounds_remaining = max(0, rounds_max - rounds_current) if rounds_max is not None else None

    revised = run.get("revised_contract")
    contract_dict = _as_dict(revised if isinstance(revised, dict) else admission.get("measurement_contract"))
    shots_limit = _int_or_none(contract_dict.get("shot_limit"))
    shots_spent = _int_or_none(run.get("shots_spent"))
    if shots_spent is None and shots_limit is not None:
        shots_spent = len(_as_list(run.get("measurements")))
    shots_remaining = max(0, shots_limit - shots_spent) if shots_limit is not None and shots_spent is not None else None

    tools: set[str] = set()
    raw_tools = config.get("allowed_tools")
    if isinstance(raw_tools, list):
        tools.update(str(item) for item in raw_tools if isinstance(item, str) and item)
    tool_bindings = admission.get("tool_bindings")
    if isinstance(tool_bindings, dict):
        for binding in tool_bindings.values():
            if isinstance(binding, dict) and isinstance(binding.get("capability"), str) and binding["capability"]:
                tools.add(binding["capability"])

    max_conc = _int_or_none(admission.get("effective_max_concurrency")) or _int_or_none(budget.get("max_concurrency"))

    return {
        "wall_seconds_total": wall_total,
        "wall_seconds_elapsed": wall_elapsed,
        "wall_seconds_remaining": wall_remaining,
        "rounds_max": rounds_max,
        "rounds_current": rounds_current,
        "rounds_remaining": rounds_remaining,
        "shots_limit": shots_limit,
        "shots_spent": shots_spent,
        "shots_remaining": shots_remaining,
        "allowed_tools": sorted(tools),
        "workspace_authorized": bool(admission.get("workspace_dir")),
        "max_concurrency": max_conc,
    }


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def _plan_actions(
    state: State,
    run: dict[str, Any],
    *,
    prefix: list[str],
    pending_gate: dict[str, Any] | None,
    open_ops: list[dict[str, Any]],
) -> tuple[str, list[str], str, str, dict[str, str]]:
    run_id = str(run["run_id"])
    status = str(run.get("status") or "unknown")
    in_flight = _active_in_flight(run)
    action_commands: dict[str, str] = {
        "inspect": shlex.join([*prefix, "run", "status", run_id, "--format", "human"]),
    }

    if status in {"awaiting_decision", "awaiting_acceptance"} and pending_gate is not None:
        phase = (
            "awaiting_final_acceptance"
            if status == "awaiting_acceptance"
            else f"awaiting_checkpoint_{pending_gate['phase']}"
        )
        options = list(pending_gate.get("options") or ())
        permitted = _dedupe([*options, "inspect", "stop"])
        decision_id = pending_gate.get("decision_id")
        for opt in options:
            cmd = [*prefix, "run", "decide", run_id, opt]
            if isinstance(decision_id, str) and decision_id:
                cmd.extend(["--decision-id", decision_id])
            action_commands[opt] = shlex.join(cmd)
        action_commands["stop"] = shlex.join([*prefix, "run", "stop", run_id])
        return phase, permitted, "decide", action_commands["inspect"], action_commands

    if status == "running":
        if in_flight:
            action_commands["events"] = shlex.join([*prefix, "run", "events", run_id, "--after", "0"])
            action_commands["pause"] = shlex.join([*prefix, "run", "pause", run_id])
            action_commands["stop"] = shlex.join([*prefix, "run", "stop", run_id])
            return (
                "in_flight",
                ["inspect", "events", "pause", "stop"],
                "inspect",
                shlex.join([*prefix, "run", "status", run_id, "--events"]),
                action_commands,
            )
        action_commands["advance"] = shlex.join([*prefix, "run", "advance", run_id])
        action_commands["pause"] = shlex.join([*prefix, "run", "pause", run_id])
        action_commands["stop"] = shlex.join([*prefix, "run", "stop", run_id])
        return (
            "runnable",
            ["advance", "inspect", "pause", "stop"],
            "advance",
            action_commands["advance"],
            action_commands,
        )

    if status == "waiting_external":
        action_commands["stop"] = shlex.join([*prefix, "run", "stop", run_id])
        if open_ops and external_ops.is_agent_external_wait(open_ops[0]):
            op_id = str(open_ops[0]["op_id"])
            action_commands["resolve_complete"] = shlex.join([*prefix, "run", "resolve", op_id, "--complete"])
            action_commands["resolve_abandon"] = shlex.join([*prefix, "run", "resolve", op_id, "--abandon"])
            return (
                "waiting_external_agent",
                ["inspect", "resolve_complete", "resolve_abandon", "stop"],
                "inspect",
                shlex.join([*prefix, "run", "status", run_id, "--events"]),
                action_commands,
            )
        action_commands["advance"] = shlex.join([*prefix, "run", "advance", run_id])
        return (
            "waiting_external_job",
            ["advance", "inspect", "stop"],
            "advance",
            action_commands["advance"],
            action_commands,
        )

    if status == "needs_reconciliation":
        action_commands["stop"] = shlex.join([*prefix, "run", "stop", run_id])
        unknown_op = next((op for op in open_ops if op.get("state") == external_ops.UNKNOWN), None)
        if unknown_op is not None:
            op_id = str(unknown_op["op_id"])
            action_commands["resolve_confirm_absent"] = shlex.join(
                [*prefix, "run", "resolve", op_id, "--confirm-absent"]
            )
            action_commands["resolve_abandon"] = shlex.join([*prefix, "run", "resolve", op_id, "--abandon"])
            return (
                "reconciliation_required",
                ["inspect", "resolve_attach", "resolve_confirm_absent", "resolve_abandon"],
                "resolve_external",
                shlex.join([*prefix, "run", "status", run_id, "--events"]),
                action_commands,
            )
        return (
            "reconciliation_required",
            ["inspect", "stop"],
            "inspect",
            shlex.join([*prefix, "run", "status", run_id, "--events"]),
            action_commands,
        )

    if status == "stopping":
        action_commands["events"] = shlex.join([*prefix, "run", "events", run_id, "--after", "0"])
        return (
            "stopping",
            ["inspect", "events"],
            "wait_stop",
            shlex.join([*prefix, "run", "status", run_id, "--events"]),
            action_commands,
        )

    exp_show = shlex.join([*prefix, "exp", "show", run_id])
    action_commands["exp_show"] = exp_show
    action_commands["distill"] = shlex.join([*prefix, "run", "distill", run_id])
    if status == "failed":
        if engine.is_run_retry_eligible(state, run):
            retry_cmd = shlex.join([*prefix, "run", "advance", run_id, "--retry-failed"])
            action_commands["retry_failed"] = retry_cmd
            return "terminal_failed", ["retry_failed", "inspect", "distill"], "retry_failed", retry_cmd, action_commands
        return "terminal_failed", ["inspect", "distill"], "inspect", exp_show, action_commands

    if status == "completed":
        return "terminal_completed", ["inspect", "handoff_export", "distill"], "inspect", exp_show, action_commands

    return f"terminal_{status}", ["inspect", "distill"], "inspect", exp_show, action_commands


def project_session_next(state: State, run_id: str, *, home: Path | None = None) -> dict[str, Any]:
    """Build a strictly read-only run-bound projection over live Autopilot state."""
    try:
        run = engine.inspect_run(state, run_id)
    except engine.AutopilotNotFoundError as error:
        raise ValueError(
            f"Unknown Autopilot run '{run_id}'. Run 'ergora run list' to inspect available runs."
        ) from error

    fence_epoch, latest_seq, stop_requested, all_ops = _read_run_metadata(state, run_id)
    if fence_epoch is None:
        fence_epoch = _int_or_none(run.get("fencing_epoch"))
    open_ops = [op for op in all_ops if op.get("state") in _OPEN_EXTERNAL_STATES]

    workflow = _as_dict(run.get("workflow"))
    workflow_id = str(workflow.get("id") or "")
    workflow_preset = workflow.get("preset")
    workflow_version = workflow.get("version")
    workflow_label = engine.workflow_label(workflow)

    admission = _as_dict(run.get("admission"))
    config = _as_dict(run.get("config"))
    budget = _as_dict(config.get("budget"))
    effective_mode = str(admission.get("mode") or config.get("mode") or "auto")

    nodes = _as_dict(run.get("node_states"))
    leaves = _as_list(run.get("leaves"))
    completed_leaves = sum(1 for item in nodes.values() if isinstance(item, dict) and item.get("status") == "completed")

    pending_gate = _project_pending_gate(run)
    original_op = _project_original_operation(run, open_ops, pending_gate)
    remaining_grants = _project_remaining_grants(run)
    prefix = _cli_prefix(home)
    phase, permitted_actions, next_action, next_command, action_commands = _plan_actions(
        state,
        run,
        prefix=prefix,
        pending_gate=pending_gate,
        open_ops=open_ops,
    )

    project = str(run.get("project") or "")
    telemetry_cmd = [*prefix, "exp", "telemetry"]
    trajectory_cmd = [*prefix, "exp", "trajectories"]
    if project:
        telemetry_cmd.extend(["--project", project])
        trajectory_cmd.extend(["--project", project])
    if workflow_id:
        telemetry_cmd.extend(["--workflow", workflow_id])
        trajectory_cmd.extend(["--workflow", workflow_id])
    telemetry_cmd.append("--json")
    trajectory_cmd.append("--json")

    return {
        "schema_version": 1,
        "execution_authorized": False,
        "run_id": str(run["run_id"]),
        "project": project,
        "status": str(run.get("status") or "unknown"),
        "mode": effective_mode,
        "workflow": {
            "id": workflow_id,
            "preset": workflow_preset,
            "version": workflow_version,
            "label": workflow_label,
        },
        "fence": {
            "fencing_epoch": fence_epoch,
            "latest_seq": latest_seq,
            "manifest_digest": run.get("manifest_digest"),
            "checkpoint_overdue": bool(run.get("checkpoint_overdue")),
            "stop_requested": stop_requested,
        },
        "phase": phase,
        "round": {
            "current": _int_or_none(run.get("round")) or 0,
            "max": _int_or_none(budget.get("max_rounds")),
            "cursor": _int_or_none(run.get("cursor")) or 0,
            "completed_leaves": completed_leaves,
            "total_leaves": len(leaves),
        },
        "permitted_actions": permitted_actions,
        "next_action": next_action,
        "pending_gate": pending_gate,
        "original_operation": original_op,
        "remaining_grants": remaining_grants,
        "next_command": next_command,
        "action_commands": action_commands,
        "telemetry_hint": shlex.join(telemetry_cmd),
        "trajectory_command": shlex.join(trajectory_cmd),
    }


def format_session_next_human(projection: dict[str, Any]) -> str:
    """Render a concise plain-text terminal view without ANSI escapes."""
    wf = projection.get("workflow") or {}
    wf_label = wf.get("label") or wf.get("id") or "unknown"
    wf_ver = f"@{wf['version']}" if wf.get("version") else ""
    rnd = projection.get("round") or {}
    fence = projection.get("fence") or {}
    grants = projection.get("remaining_grants") or {}

    lines = [
        f"Session Next: {projection['run_id']}  status={projection['status']}  phase={projection['phase']}",
        f"  Project  : {projection['project']}  workflow={wf_label}{wf_ver}  mode={projection['mode']}",
        (
            f"  Round    : {rnd.get('current')}/{rnd.get('max')}  "
            f"leaves={rnd.get('completed_leaves')}/{rnd.get('total_leaves')}  "
            f"fence={fence.get('fencing_epoch')}  seq={fence.get('latest_seq')}"
        ),
        f"  Permitted: {', '.join(projection.get('permitted_actions') or ())}",
        f"  Next     : {projection['next_action']} -> {projection['next_command']}",
    ]

    gate = projection.get("pending_gate")
    if isinstance(gate, dict):
        overdue = " (overdue)" if gate.get("overdue") else ""
        lines.append(
            f"  Gate     : {gate.get('kind')} on {gate.get('short_node')} ({gate.get('phase')}) "
            f"decision_id={gate.get('decision_id')}{overdue}"
        )
        if gate.get("options"):
            lines.append(f"  Options  : {', '.join(gate['options'])}")
        if gate.get("summary"):
            lines.append(f"  Summary  : {gate['summary']}")

    op = projection.get("original_operation")
    if isinstance(op, dict):
        op_id = op.get("op_id") or op.get("agent_run_id") or op.get("decision_id") or op.get("node")
        lines.append(f"  Operation: {op.get('kind')} ({op_id})")

    grant_parts = []
    if grants.get("wall_seconds_remaining") is not None:
        grant_parts.append(f"wall_left={grants['wall_seconds_remaining']}s/{grants['wall_seconds_total']}s")
    if grants.get("rounds_remaining") is not None:
        grant_parts.append(f"rounds_left={grants['rounds_remaining']}")
    if grants.get("shots_remaining") is not None:
        grant_parts.append(f"shots_left={grants['shots_remaining']}/{grants['shots_limit']}")
    if grants.get("allowed_tools"):
        grant_parts.append(f"tools={','.join(grants['allowed_tools'])}")
    if grant_parts:
        lines.append(f"  Grants   : {' | '.join(grant_parts)}")

    lines.append(f"  Telemetry: {projection['telemetry_hint']}")
    lines.append(f"  Paths    : {projection['trajectory_command']}")
    return "\n".join(lines) + "\n"


def handle_session(args: Any) -> int:
    """Execute `ergora session next RUN_ID [--json]` strictly read-only."""
    state = State(args.home, read_only=True, existing_only=True)
    projection = project_session_next(state, args.run_id, home=args.home)
    if args.json:
        emit_json(projection)
    else:
        emit_utf8(format_session_next_human(projection))
    return 0
