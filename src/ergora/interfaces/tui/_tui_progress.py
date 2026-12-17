"""Autopilot event snapshots and terminal progress rendering."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import ergora.autopilot.coordination.engine as autopilot_engine
import ergora.autopilot.supervisor as autopilot_supervisor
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


def _checkpoint_badge_from_run(run: dict[str, Any]) -> dict[str, Any] | None:
    pending = run.get("pending_decision")
    if run.get("status") not in ("awaiting_decision", "awaiting_acceptance") or not isinstance(pending, dict):
        return None
    return {
        "decision_id": pending.get("decision_id"),
        "kind": pending.get("kind"),
        "node": pending.get("node"),
        "short_node": pending.get("short_node"),
        "phase": pending.get("phase"),
        "round": pending.get("round"),
        "options": list(pending.get("options", ())),
        "summary": pending.get("summary"),
    }


def snapshot_from_run_and_events(
    run: dict[str, Any],
    events_doc: dict[str, Any],
) -> dict[str, Any]:
    recent_events = list(events_doc["events"])
    active_leaves = _active_leaves_from_run(run, recent_events)
    base_elapsed = float(run.get("execution_elapsed_seconds") or 0.0)
    live_extra = max((item["elapsed_seconds"] for item in active_leaves), default=0.0)
    completed = sum(1 for item in run["node_states"].values() if item.get("status") == "completed")
    raw_admission = run.get("admission")
    raw_blockers = run.get("advisory_blocker_handoffs")
    raw_report = run.get("acceptance_report")
    report_trust = raw_report.get("evidence_trust") if isinstance(raw_report, dict) else None
    return {
        "run_id": run["run_id"],
        "workflow": autopilot_engine.workflow_label(run["workflow"]),
        "status": run["status"],
        "phase": run["status"],
        **autopilot_engine.summarize_review_outcome(run),
        "round": run["round"],
        "max_rounds": run["config"]["budget"]["max_rounds"],
        "mode": run["config"].get("mode", "text-only"),
        "max_concurrency": (raw_admission or {}).get("effective_max_concurrency", run["config"]["budget"].get("max_concurrency", 1)),
        "completed_leaves": completed,
        "total_leaves": len(run["leaves"]),
        "active_leaves": active_leaves,
        "elapsed_seconds": round(base_elapsed + live_extra, 1),
        "pending_checkpoint": _checkpoint_badge_from_run(run),
        "admission": raw_admission if isinstance(raw_admission, dict) else None,
        "advisory_blocker_handoffs": list(raw_blockers) if isinstance(raw_blockers, list) else [],
        "evidence_trust": report_trust if isinstance(report_trust, dict) else None,
        "recent_events": recent_events,
        "latest_event_seq": int(events_doc["latest_seq"]),
    }


def active_supervisor_run(state: State, session_id: str) -> str | None:
    try:
        session = autopilot_supervisor.load_session(state, session_id)
    except autopilot_engine.AutopilotNotFoundError:
        return None
    run_id = session.get("active_run_id")
    return run_id if isinstance(run_id, str) and run_id else None


@dataclass
class AutopilotPollCursor:
    """Last delivered event and bounded heartbeat history for one supervisor run."""

    run_id: str | None = None
    seq: int = 0
    recent_events: list[dict[str, Any]] = field(default_factory=list)

    def advance(self, run_id: str, events: list[dict[str, Any]], last_seq: int, limit: int) -> None:
        previous = self.recent_events if run_id == self.run_id else []
        self.run_id = run_id
        self.seq = last_seq
        self.recent_events = [*previous, *events][-limit:]


def fetch_live_autopilot_update(
    state: State,
    supervisor_session_id: str,
    cursor: AutopilotPollCursor,
    *,
    events_limit: int = 50,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Return newly delivered events and a snapshot with recent heartbeats."""
    try:
        run_id = active_supervisor_run(state, supervisor_session_id)
        if run_id is None:
            cursor.run_id, cursor.seq, cursor.recent_events = None, 0, []
            return [], None
        after_seq = cursor.seq if cursor.run_id == run_id else 0
        run = autopilot_engine.inspect_run(state, run_id)
        page = autopilot_engine.read_run_events(state, run_id, after_seq=after_seq, limit=events_limit)
    except (OSError, ValueError) as error:
        return [], {"error": str(error)}
    events = page["events"]
    last_seq = int(page["last_seq"]) if events else after_seq
    cursor.advance(run_id, events, last_seq, events_limit)
    return events, snapshot_from_run_and_events(run, {**page, "events": cursor.recent_events})


def build_autopilot_progress_snapshot(
    state: State,
    supervisor_session_id: str,
    *,
    events_limit: int = 10,
) -> dict[str, Any] | None:
    _, snapshot = fetch_live_autopilot_update(state, supervisor_session_id, AutopilotPollCursor(), events_limit=events_limit)
    return snapshot


def format_autopilot_hud_badge(snapshot: dict[str, Any] | None) -> str:
    if snapshot is None:
        return ""
    if "error" in snapshot:
        return f"autopilot error: {snapshot['error']}"
    marker = {"completed_unapproved": "[UNAPPROVED]", "contract_gap": "[CONTRACT GAP]",
              "changes_requested": "[CHANGES REQUESTED]"}.get(snapshot.get("review_outcome") or "", "")
    prefix = f"autopilot={snapshot['phase']}{marker} r{snapshot['round']}/{snapshot['max_rounds']}"
    cp = snapshot.get("pending_checkpoint")
    if isinstance(cp, dict):
        return f"{prefix} [CHECKPOINT:{cp['short_node']}:{cp['phase']}] {snapshot['elapsed_seconds']:.1f}s"
    active = snapshot.get("active_leaves") or []
    if active:
        names = ",".join(f"{item['short_node']}({item['elapsed_seconds']:.1f}s)" for item in active)
        return f"{prefix} active={len(active)}[{names}] {snapshot['elapsed_seconds']:.1f}s"
    return f"{prefix} {snapshot['completed_leaves']}/{snapshot['total_leaves']} {snapshot['elapsed_seconds']:.1f}s"


def format_autopilot_panel_text(snapshot: dict[str, Any] | None, *, events_limit: int = 8) -> str:
    if snapshot is None:
        return "Autopilot panel: no active run bound to this session. Use `/autopilot start <goal>`."
    if "error" in snapshot:
        return f"Autopilot panel error: {snapshot['error']}"
    lines = [
        f"Autopilot Progress Panel — run={snapshot['run_id']} ({snapshot['workflow']})",
        f"  Phase      : {snapshot['phase']} (round {snapshot['round']}/{snapshot['max_rounds']}, "
        f"mode={snapshot['mode']}, max_concurrency={snapshot['max_concurrency']})",
        f"  Progress   : {snapshot['completed_leaves']}/{snapshot['total_leaves']} leaves completed | "
        f"elapsed={snapshot['elapsed_seconds']:.1f}s",
    ]
    if review := autopilot_engine.format_review_outcome(snapshot):
        lines.append(f"  Review     : {review}")
    active = snapshot.get("active_leaves") or []
    if active:
        active_desc = ", ".join(f"{item['short_node']} ({item['elapsed_seconds']:.1f}s)" for item in active)
        lines.append(f"  Active ({len(active)}) : {active_desc}")
    cp = snapshot.get("pending_checkpoint")
    if isinstance(cp, dict):
        opts = ", ".join(cp.get("options") or ())
        lines.append(
            f"  Badge      : [CHECKPOINT WAITING] {cp['short_node']} ({cp['phase']}) "
            f"decision={cp.get('decision_id') or ''} options=[{opts}]"
        )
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
