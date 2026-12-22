"""Autopilot progress projection backed by engine.project_session_next + advisory heartbeats."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import ergora.autopilot.coordination.engine as autopilot_engine
from ergora.interfaces.terminal.autopilot_cli import (
    AdmissionFormatLimits,
    format_admission_lines,
    format_advisory_blocker_lines,
)
from ergora.storage.state import State

TUI_ADMISSION_LIMITS = AdmissionFormatLimits(
    max_routes=6,
    max_context_files=4,
    max_evidence_files=4,
    max_diagnostics=4,
)


def _parse_iso_epoch(raw: Any) -> float | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return datetime.fromisoformat(raw.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _heartbeat_elapsed_by_run_id(recent_events: list[dict[str, Any]]) -> dict[str, float]:
    by_run_id: dict[str, float] = {}
    for ev in recent_events:
        if ev.get("event") != "leaf_heartbeat":
            continue
        details = ev.get("details")
        if not isinstance(details, dict):
            continue
        run_id = details.get("agent_run_id")
        elapsed = details.get("elapsed_seconds")
        if isinstance(run_id, str) and run_id and isinstance(elapsed, int | float):
            by_run_id[run_id] = float(elapsed)
    return by_run_id


def _active_leaves_from_run(run: dict[str, Any], recent_events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    raw_active = run.get("in_flight_leaves")
    if isinstance(raw_active, list) and raw_active:
        entries = [item for item in raw_active if isinstance(item, dict)]
    elif isinstance(run.get("in_flight"), dict):
        entries = [run["in_flight"]]
    else:
        entries = []
    heartbeats = _heartbeat_elapsed_by_run_id(recent_events)
    now_epoch = time.time()
    result: list[dict[str, Any]] = []
    for entry in entries:
        node = str(entry.get("node") or "")
        short_node = str(entry.get("short_node") or node.removeprefix("root/"))
        agent_run_id = entry.get("agent_run_id")
        elapsed = heartbeats.get(agent_run_id) if isinstance(agent_run_id, str) and agent_run_id else None
        if elapsed is None:
            started = _parse_iso_epoch(entry.get("dispatched_at"))
            elapsed = max(0.0, now_epoch - started) if started is not None else 0.0
        result.append({
            "node": node,
            "short_node": short_node,
            "role": entry.get("role"),
            "agent_run_id": agent_run_id,
            "elapsed_seconds": round(float(elapsed), 1),
        })
    return result


def _expiry_due(projection: dict[str, Any] | None) -> bool:
    if not isinstance(projection, dict):
        return False
    gate = projection.get("pending_gate")
    if not isinstance(gate, dict):
        return False
    exp = _parse_iso_epoch(gate.get("expires_at"))
    return exp is not None and time.time() >= exp


def snapshot_from_projection(
    projection: dict[str, Any],
    run: dict[str, Any],
    events_doc: dict[str, Any],
) -> dict[str, Any]:
    """Compose a TUI progress snapshot from fenced project_session_next + advisory heartbeats."""
    recent_events = list(events_doc["events"])
    active_leaves = _active_leaves_from_run(run, recent_events)
    base_elapsed = float(run.get("execution_elapsed_seconds") or 0.0)
    live_extra = max((item["elapsed_seconds"] for item in active_leaves), default=0.0)
    rnd = projection.get("round") or {}
    wf = projection.get("workflow") or {}
    raw_admission = run.get("admission")
    raw_blockers = run.get("advisory_blocker_handoffs")
    raw_report = run.get("acceptance_report")
    report_trust = raw_report.get("evidence_trust") if isinstance(raw_report, dict) else None
    return {
        "run_id": projection["run_id"],
        "project": projection.get("project"),
        "workflow": wf.get("label") or wf.get("id") or "unknown",
        "status": projection["status"],
        "phase": projection["phase"],
        **autopilot_engine.summarize_review_outcome(run),
        "round": int(rnd.get("current") or 0),
        "max_rounds": rnd.get("max") or 1,
        "mode": projection.get("mode", "auto"),
        "max_concurrency": (raw_admission or {}).get(
            "effective_max_concurrency", run["config"]["budget"].get("max_concurrency", 1)
        ),
        "completed_leaves": int(rnd.get("completed_leaves") or 0),
        "total_leaves": int(rnd.get("total_leaves") or 0),
        "active_leaves": active_leaves,
        "elapsed_seconds": round(base_elapsed + live_extra, 1),
        "pending_gate": projection.get("pending_gate"),
        "permitted_actions": list(projection.get("permitted_actions") or ()),
        "input_required_actions": dict(projection.get("input_required_actions") or {}),
        "remaining_grants": dict(projection.get("remaining_grants") or {}),
        "original_operation": projection.get("original_operation"),
        "projection": projection,
        "admission": raw_admission if isinstance(raw_admission, dict) else None,
        "advisory_blocker_handoffs": list(raw_blockers) if isinstance(raw_blockers, list) else [],
        "evidence_trust": report_trust if isinstance(report_trust, dict) else None,
        "recent_events": recent_events,
        "latest_event_seq": int(events_doc["latest_seq"]),
    }


@dataclass
class AutopilotPollCursor:
    """Attachment-lifetime event cursor and cached fenced projection for one bound run."""

    run_id: str | None = None
    seq: int = 0
    recent_events: list[dict[str, Any]] = field(default_factory=list)
    cached_projection: dict[str, Any] | None = None
    cached_run: dict[str, Any] | None = None
    last_refresh_monotonic: float = 0.0

    def reset(self) -> None:
        self.run_id = None
        self.seq = 0
        self.recent_events = []
        self.cached_projection = None
        self.cached_run = None
        self.last_refresh_monotonic = 0.0

    def advance(self, run_id: str, events: list[dict[str, Any]], last_seq: int, limit: int) -> None:
        previous = self.recent_events if run_id == self.run_id else []
        self.run_id = run_id
        self.seq = last_seq
        self.recent_events = [*previous, *events][-limit:]


def fetch_live_autopilot_update(
    state: State,
    run_id: str | None,
    cursor: AutopilotPollCursor,
    *,
    events_limit: int = 50,
    force_projection: bool = False,
    grant_refresh_seconds: float = 5.0,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Return newly delivered events and a snapshot using fenced projection without redundant full reads."""
    if not run_id:
        cursor.reset()
        return [], None
    switched = cursor.run_id != run_id
    if switched:
        cursor.reset()
    try:
        after_seq = cursor.seq
        page = autopilot_engine.read_run_events(state, run_id, after_seq=after_seq, limit=events_limit)
        events = page["events"]
        last_seq = int(page["last_seq"]) if events else after_seq

        now_mono = time.monotonic()
        cached_proj = cursor.cached_projection
        cached_run = cursor.cached_run
        need_projection = (
            force_projection
            or switched
            or cached_proj is None
            or cached_run is None
            or bool(events)
            or _expiry_due(cached_proj)
            or (now_mono - cursor.last_refresh_monotonic) >= grant_refresh_seconds
        )
        if need_projection or cached_proj is None or cached_run is None:
            projection = autopilot_engine.project_session_next(state, run_id)
            run = autopilot_engine.inspect_run(state, run_id)
            cursor.cached_projection = projection
            cursor.cached_run = run
            cursor.last_refresh_monotonic = now_mono
        else:
            projection = cached_proj
            run = cached_run
        cursor.advance(run_id, events, last_seq, events_limit)
    except (OSError, ValueError) as error:
        return [], {"error": str(error)}
    return events, snapshot_from_projection(projection, run, {**page, "events": cursor.recent_events})


def build_autopilot_progress_snapshot(
    state: State,
    run_id: str | None,
    *,
    events_limit: int = 10,
) -> dict[str, Any] | None:
    _, snapshot = fetch_live_autopilot_update(
        state, run_id, AutopilotPollCursor(), events_limit=events_limit, force_projection=True,
    )
    return snapshot


def format_autopilot_hud_badge(snapshot: dict[str, Any] | None) -> str:
    if snapshot is None:
        return ""
    if "error" in snapshot:
        return f"autopilot error: {snapshot['error']}"
    marker = {
        "completed_unapproved": "[UNAPPROVED]",
        "contract_gap": "[CONTRACT GAP]",
        "changes_requested": "[CHANGES REQUESTED]",
    }.get(snapshot.get("review_outcome") or "", "")
    run_id = str(snapshot.get("run_id") or "")
    run_tag = f"run={run_id[:8]} " if run_id else "autopilot="
    prefix = f"{run_tag}{snapshot['phase']}{marker} r{snapshot['round']}/{snapshot['max_rounds']}"
    gate = snapshot.get("pending_gate")
    if isinstance(gate, dict):
        overdue = ":OVERDUE" if gate.get("overdue") else ""
        return f"{prefix} [GATE:{gate.get('short_node') or gate.get('node')}:{gate.get('phase')}{overdue}] {snapshot['elapsed_seconds']:.1f}s"
    active = snapshot.get("active_leaves") or []
    if active:
        names = ",".join(f"{item['short_node']}({item['elapsed_seconds']:.1f}s)" for item in active)
        return f"{prefix} active={len(active)}[{names}] {snapshot['elapsed_seconds']:.1f}s"
    return f"{prefix} {snapshot['completed_leaves']}/{snapshot['total_leaves']} {snapshot['elapsed_seconds']:.1f}s"


def format_autopilot_panel_text(snapshot: dict[str, Any] | None, *, events_limit: int = 8) -> str:
    if snapshot is None:
        return "Autopilot panel: no run attached. Attach one via `/autopilot attach <run_id>` or `--run <run_id>`."
    if "error" in snapshot:
        return f"Autopilot panel error: {snapshot['error']}"
    lines = [
        f"Autopilot Run — {snapshot['run_id']} ({snapshot['workflow']})",
        f"  Phase      : {snapshot['phase']} (status={snapshot['status']}, round {snapshot['round']}/{snapshot['max_rounds']}, "
        f"mode={snapshot['mode']}, max_concurrency={snapshot['max_concurrency']})",
        f"  Progress   : {snapshot['completed_leaves']}/{snapshot['total_leaves']} leaves completed | "
        f"elapsed={snapshot['elapsed_seconds']:.1f}s",
        f"  Permitted  : {', '.join(snapshot.get('permitted_actions') or ()) or '(none)'}",
    ]
    if review := autopilot_engine.format_review_outcome(snapshot):
        lines.append(f"  Review     : {review}")
    active = snapshot.get("active_leaves") or []
    if active:
        active_desc = ", ".join(f"{item['short_node']} ({item['elapsed_seconds']:.1f}s)" for item in active)
        lines.append(f"  Active ({len(active)}) : {active_desc}")
    gate = snapshot.get("pending_gate")
    if isinstance(gate, dict):
        opts = ", ".join(gate.get("options") or ())
        overdue = " [OVERDUE]" if gate.get("overdue") else ""
        lines.append(
            f"  Gate       : {gate.get('kind')} on {gate.get('short_node')} ({gate.get('phase')}) "
            f"decision_id={gate.get('decision_id') or ''} options=[{opts}]{overdue}"
        )
        if gate.get("review_warnings"):
            lines.append(f"  Warnings   : {'; '.join(gate['review_warnings'])}")
    op = snapshot.get("original_operation")
    if isinstance(op, dict):
        op_id = op.get("op_id") or op.get("agent_run_id") or op.get("decision_id") or op.get("node")
        lines.append(f"  Operation  : {op.get('kind')} ({op_id})")
    admission_lines = format_admission_lines(snapshot.get("admission"), indent="  ", limits=TUI_ADMISSION_LIMITS)
    if admission_lines:
        lines.extend(admission_lines)
    blocker_lines = format_advisory_blocker_lines(
        snapshot.get("advisory_blocker_handoffs"),
        indent="  ",
        max_items=4,
    )
    if blocker_lines:
        lines.extend(blocker_lines)
    events = (snapshot.get("recent_events") or [])[-events_limit:]
    if events:
        lines.append(f"  Recent events (latest seq #{snapshot['latest_event_seq']}):")
        lines.extend(f"    {autopilot_engine.format_event_line(ev)}" for ev in events)
    return "\n".join(lines)
