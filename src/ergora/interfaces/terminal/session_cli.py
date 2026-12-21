"""Transport CLI wrapper for run-bound `ergora session next RUN_ID`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ergora.autopilot.coordination import engine
from ergora.stdio import emit_json, emit_utf8
from ergora.storage.state import State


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


def project_session_next(state: State, run_id: str, *, home: Path | None = None) -> dict[str, Any]:
    """Delegate run-bound projection to the Autopilot coordination owner."""
    return engine.project_session_next(state, run_id, home=home)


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
    sprint = grants.get("sprint_budget")
    if isinstance(sprint, dict) and sprint.get("active_remaining_seconds") is not None:
        grant_parts.append(f"sprint_left={sprint['active_remaining_seconds']}s/{sprint['active_limit_seconds']}s")
    if grants.get("rounds_remaining") is not None:
        grant_parts.append(f"rounds_left={grants['rounds_remaining']}")
    if grants.get("shots_remaining") is not None:
        grant_parts.append(f"shots_left={grants['shots_remaining']}/{grants['shots_limit']}")
    if grants.get("allowed_tools"):
        grant_parts.append(f"tools={','.join(grants['allowed_tools'])}")
    if grant_parts:
        lines.append(f"  Grants   : {' | '.join(grant_parts)}")

    input_req = projection.get("input_required_actions")
    if isinstance(input_req, dict) and input_req:
        names = ", ".join(sorted(input_req))
        lines.append(f"  NeedsArg : {names}")

    lines.append(f"  Telemetry: {projection['telemetry_hint']}")
    lines.append(f"  Paths    : {projection['trajectory_command']}")
    return "\n".join(lines) + "\n"


def handle_session(args: Any) -> int:
    """Execute `ergora session next RUN_ID [--json]` strictly read-only."""
    state = State(args.home, read_only=True, existing_only=True)
    projection = engine.project_session_next(state, args.run_id, home=args.home)
    if args.json:
        emit_json(projection)
    else:
        emit_utf8(format_session_next_human(projection))
    return 0
