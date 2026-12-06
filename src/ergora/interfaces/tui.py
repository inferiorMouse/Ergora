"""Ergora terminal console with a full-screen interface and a stream fallback."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import Any

import ergora.agents.runs as agent_runs
import ergora.autopilot.engine as autopilot_engine
import ergora.autopilot.supervisor as autopilot_supervisor
import ergora.configuration.projects as projects
import ergora.configuration.routing as model_routing
from ergora import __version__
from ergora.interfaces.animations import (
    VALID_MODES,
    catalog,
    load_local_packs,
    play_startup_animation,
    render_ci_banner,
    render_frame,
    select_animation,
)
from ergora.interfaces.autopilot_cli import (
    AdmissionFormatLimits,
    format_admission_lines,
    format_advisory_blocker_lines,
)
from ergora.interfaces.brand import (
    BRAND_NAME,
    GLYPH_INLINE_ASCII,
    GLYPH_INLINE_UNICODE,
    OBSIDIAN_PALETTE,
)
from ergora.interfaces.command_completion import CommandCompletionError, resolve_command_token
from ergora.interfaces.keybindings import format_cheat_sheet, load_keybindings
from ergora.runtime import processes
from ergora.storage.git import offline_git_command
from ergora.storage.state import State, now

MODE_ORDER: tuple[str, ...] = ("plan", "guided", "goal_lock")
MAX_SHELL_OUTPUT_CHARS = 8192
SHELL_TIMEOUT_SECONDS = 30
DIFF_TIMEOUT_SECONDS = 10
_TUI_ADMISSION_LIMITS = AdmissionFormatLimits(
    max_routes=6,
    max_context_files=4,
    max_evidence_files=4,
    max_diagnostics=4,
)

SLASH_COMMANDS: tuple[tuple[str, str], ...] = (
    ("/autopilot", "Converse with the persistent Autopilot Template Supervisor"),
    ("/goal", "Manage this session's goal"),
    ("/plan", "Switch to read-only Plan mode before editing"),
    ("/status", "Show workspace, project, and local Goal Lock summary"),
    ("/approve", "Confirm pending local Goal Lock draft or inspect approval status"),
    ("/stop", "Stop active turn or stop local Goal Lock"),
    ("/dag", "Show active project tasks and DAG summary"),
    ("/agents", "Show agent runs, sessions, and local Goal Lock state"),
    ("/review", "Show review queue and independent verification gates"),
    ("/evidence", "Show verification evidence summary"),
    ("/diff", "Show git working-tree summary for active project"),
    ("/rewind", "Inspect checkpoints and rewind session notes/transcript"),
    ("/clear", "Clear session transcript while preserving active local Goal Lock"),
    ("/model", "Show or switch session model preference and inspect project role bindings"),
    ("/backend", "Inspect or switch per-role backends/models and routing profiles for the active project"),
    ("/permissions", "Show current execution mode and approval boundary"),
    ("/context", "Show pinned @references, #constraints, and session context"),
    ("/compact", "Compact transcript while preserving #constraints and Goal Lock"),
    ("/resume", "List recent sessions for active project"),
    ("/init", "Show quick Ergora project setup and onboarding commands"),
    ("/config", "Show active TUI theme, animation, and keybindings settings"),
    ("/console", "Show local Obsidian Web Console URL and launch command"),
    ("/doctor", "Inspect local Ergora TUI, state, and optional extras readiness"),
    ("/keymap", "Show customizable keyboard shortcuts (alias: /shortcuts)"),
    ("/theme", "Inspect Obsidian palette, switch animation mode, or preview animation"),
    ("/pet", "Browse character packs"),
    ("/help", "Show all slash commands and input prefixes"),
    ("/exit", "Exit the terminal (alias: /quit)"),
)
_SLASH_COMMAND_TARGETS = {entry[0]: entry for entry in SLASH_COMMANDS}
_SLASH_COMMAND_TARGETS["/shortcuts"] = _SLASH_COMMAND_TARGETS["/keymap"]
_SLASH_COMMAND_TARGETS["/quit"] = _SLASH_COMMAND_TARGETS["/exit"]


@dataclass(frozen=True)
class TuiLaunchConfig:
    """Configuration options for initializing a ``TuiSession`` or ``run_tui``."""

    project: str | None = None
    initial_mode: str = "guided"
    model: str | None = None
    resume_session: str | None = None
    initial_prompt: str | None = None
    goal: str | None = None
    auto_confirm: bool = False
    animation_mode: str = "default"
    banner: bool = False
    allow_shell: bool = False


@dataclass(frozen=True)
class ParsedInput:
    """Normalized representation of one composer line across the five prefixes."""

    kind: str  # command | context_ref | shell | note | help | prompt | empty
    raw: str
    command: str = ""
    args: str = ""
    refs: tuple[str, ...] = ()
    body: str = ""


@dataclass
class LocalGoalContract:
    """Frozen goal contract persisted with the Autopilot Template Supervisor."""

    objective: str
    non_negotiables: tuple[str, ...] = ()
    verification_checks: tuple[str, ...] = ()
    requested_stop_authority: str = "independent_verifier"
    no_progress_rounds: int = 3
    requested_supervisor_mode: str = "goal_mode"
    scope: str = "supervisor_session"
    backend_binding: str = "autopilot-supervisor"
    contract_revision: int = 1
    created_at: str = field(default_factory=now)
    contract_sha256: str = ""

    def __post_init__(self) -> None:
        if not self.contract_sha256:
            canonical = {
                "objective": self.objective,
                "non_negotiables": list(self.non_negotiables),
                "verification_checks": list(self.verification_checks),
                "requested_stop_authority": self.requested_stop_authority,
                "no_progress_rounds": self.no_progress_rounds,
                "requested_supervisor_mode": self.requested_supervisor_mode,
                "scope": self.scope,
                "contract_revision": self.contract_revision,
            }
            self.contract_sha256 = hashlib.sha256(
                json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "objective": self.objective,
            "non_negotiables": list(self.non_negotiables),
            "verification_checks": list(self.verification_checks),
            "requested_stop_authority": self.requested_stop_authority,
            "no_progress_rounds": self.no_progress_rounds,
            "requested_supervisor_mode": self.requested_supervisor_mode,
            "scope": self.scope,
            "backend_binding": self.backend_binding,
            "contract_revision": self.contract_revision,
            "created_at": self.created_at,
            "contract_sha256": self.contract_sha256,
        }


@dataclass
class LocalGoalState:
    """Lifecycle state for the TUI Goal Lock persisted to the Autopilot Supervisor."""

    status: str = "inactive"  # inactive | draft | locked | paused | stopped
    enforcement: str = "inactive"  # inactive | supervisor_persisted
    draft: LocalGoalContract | None = None
    active: LocalGoalContract | None = None
    stop_reason: str | None = None
    supervisor_session_id: str | None = None
    history: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "enforcement": self.enforcement,
            "scope": "supervisor_session",
            "backend_binding": "autopilot-supervisor",
            "supervisor_session_id": self.supervisor_session_id,
            "draft": self.draft.to_dict() if self.draft else None,
            "active": self.active.to_dict() if self.active else None,
            "stop_reason": self.stop_reason,
            "revisions": len(self.history),
        }


@dataclass
class CommandResult:
    """Structured result emitted by ``TuiSession.handle_line``."""

    output: str
    should_exit: bool = False
    status: str = "ok"
    data: dict[str, Any] = field(default_factory=dict)


def _truncate_output(text: str, limit: int = MAX_SHELL_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + f"\n... (output truncated at {limit} chars)"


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


def _snapshot_from_run_and_events(
    run: dict[str, Any],
    events_doc: dict[str, Any],
    *,
    heartbeat_events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    recent_events = list(events_doc["events"])
    hb_source = heartbeat_events if heartbeat_events is not None else recent_events
    active_leaves = _active_leaves_from_run(run, hb_source)
    base_elapsed = float(run.get("execution_elapsed_seconds") or 0.0)
    live_extra = max((item["elapsed_seconds"] for item in active_leaves), default=0.0)
    completed = sum(1 for item in run["node_states"].values() if item.get("status") == "completed")
    raw_admission = run.get("admission")
    raw_blockers = run.get("advisory_blocker_handoffs")
    raw_report = run.get("acceptance_report")
    report_trust = raw_report.get("evidence_trust") if isinstance(raw_report, dict) else None
    return {
        "run_id": run["run_id"],
        "workflow": run["workflow"]["preset"] or run["workflow"]["id"],
        "status": run["status"],
        "phase": run["status"],
        "round": run["round"],
        "max_rounds": run["config"]["budget"]["max_rounds"],
        "mode": run["config"].get("mode", "text-only"),
        "max_concurrency": run["config"]["budget"].get("max_concurrency", 1),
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


def _active_supervisor_run(state: State, session_id: str) -> str | None:
    try:
        session = autopilot_supervisor.load_session(state, session_id)
    except autopilot_engine.AutopilotNotFoundError:
        return None
    run_id = session.get("active_run_id")
    return run_id if isinstance(run_id, str) and run_id else None


def _build_autopilot_progress_snapshot(
    state: State,
    supervisor_session_id: str,
    *,
    events_limit: int = 10,
) -> dict[str, Any] | None:
    try:
        run_id = _active_supervisor_run(state, supervisor_session_id)
        if run_id is None:
            return None
        run = autopilot_engine.inspect_run(state, run_id)
        events_doc = autopilot_engine.read_run_events(state, run_id, after_seq=0, limit=events_limit)
    except (OSError, ValueError) as error:
        return {"error": str(error)}
    return _snapshot_from_run_and_events(run, events_doc)


def _format_autopilot_hud_badge(snapshot: dict[str, Any] | None) -> str:
    if snapshot is None:
        return ""
    if "error" in snapshot:
        return f"autopilot error: {snapshot['error']}"
    cp = snapshot.get("pending_checkpoint")
    if isinstance(cp, dict):
        return (
            f"autopilot={snapshot['phase']} r{snapshot['round']}/{snapshot['max_rounds']} "
            f"[CHECKPOINT:{cp['short_node']}:{cp['phase']}] {snapshot['elapsed_seconds']:.1f}s"
        )
    active = snapshot.get("active_leaves") or []
    if active:
        names = ",".join(f"{item['short_node']}({item['elapsed_seconds']:.1f}s)" for item in active)
        return (
            f"autopilot={snapshot['phase']} r{snapshot['round']}/{snapshot['max_rounds']} "
            f"active={len(active)}[{names}] {snapshot['elapsed_seconds']:.1f}s"
        )
    return (
        f"autopilot={snapshot['phase']} r{snapshot['round']}/{snapshot['max_rounds']} "
        f"{snapshot['completed_leaves']}/{snapshot['total_leaves']} {snapshot['elapsed_seconds']:.1f}s"
    )


def _format_autopilot_panel_text(snapshot: dict[str, Any] | None, *, events_limit: int = 8) -> str:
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
    admission_lines = format_admission_lines(snapshot.get("admission"), indent="  ", limits=_TUI_ADMISSION_LIMITS)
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


def _terminal_status_line(session: TuiSession, activity: str) -> str:
    badge = _format_autopilot_hud_badge(session._cached_autopilot_progress)
    line1 = (
        f" {activity}  |  Project {session.project or 'none'}  |  "
        f"Session {session.resume_session or 'local'}"
    )
    line2 = (
        f" Mode {session.mode}  |  Goal {session.goal_state.status}  |  "
        f"Model {session.model or 'project default'}"
    )
    return f"{line1}\n{line2}  |  {badge}" if badge else f"{line1}\n{line2}"


def _fetch_live_autopilot_update(
    session: TuiSession,
    cursor_run_id: str | None,
    cursor_seq: int,
) -> tuple[str | None, int, list[dict[str, Any]], dict[str, Any] | None]:
    """Read supervisor session, run state, and incremental events in one single off-loop pass."""
    try:
        run_id = _active_supervisor_run(session.state, session.supervisor_session_id)
        if run_id is None:
            return None, 0, [], None
        after_seq = cursor_seq if cursor_run_id == run_id else 0
        run = autopilot_engine.inspect_run(session.state, run_id)
        events_doc = autopilot_engine.read_run_events(session.state, run_id, after_seq=after_seq, limit=50)
    except (OSError, ValueError) as error:
        return cursor_run_id, cursor_seq, [], {"error": str(error)}
    new_events = list(events_doc["events"])
    next_seq = int(events_doc["last_seq"]) if new_events else after_seq
    prev_recent = (
        list(session._cached_autopilot_progress.get("recent_events") or ())
        if isinstance(session._cached_autopilot_progress, dict)
        and session._cached_autopilot_progress.get("run_id") == run_id
        else []
    )
    merged_recent = [*prev_recent, *new_events][-50:] if after_seq > 0 else new_events
    snap = _snapshot_from_run_and_events(run, events_doc, heartbeat_events=merged_recent)
    snap["recent_events"] = merged_recent
    return run_id, next_seq, new_events, snap


async def _poll_autopilot_events_once(
    session: TuiSession,
    cursor: dict[str, Any],
    append: Callable[[str], None],
    app: Any,
) -> None:
    run_id, next_seq, new_events, snap = await asyncio.to_thread(
        _fetch_live_autopilot_update,
        session,
        cursor.get("run_id"),
        int(cursor.get("seq") or 0),
    )
    session._cached_autopilot_progress = snap
    app.invalidate()
    if run_id is None:
        return
    cursor["run_id"] = run_id
    cursor["seq"] = next_seq
    if new_events:
        lines = [autopilot_engine.format_event_line(ev) for ev in new_events]
        append("\n".join(lines))


async def _run_live_autopilot_poller(
    session: TuiSession,
    stop_poll: asyncio.Event,
    append: Callable[[str], None],
    app: Any,
) -> None:
    initial = await asyncio.to_thread(session.autopilot_progress_snapshot, events_limit=1)
    cursor: dict[str, Any] = {
        "run_id": (initial or {}).get("run_id"),
        "seq": (initial or {}).get("latest_event_seq", 0),
    }
    while not stop_poll.is_set():
        await asyncio.sleep(0.25)
        if stop_poll.is_set():
            break
        await _poll_autopilot_events_once(session, cursor, append, app)


async def _execute_terminal_line(
    session: TuiSession,
    line: str,
    append: Callable[..., None],
    app: Any,
) -> tuple[bool, str]:
    stop_poll = asyncio.Event()
    poller = app.create_background_task(_run_live_autopilot_poller(session, stop_poll, append, app))
    try:
        result = await asyncio.to_thread(session.handle_line, line)
        if result.should_exit:
            return True, "Ready"
        append(result.output, clear=result.data.get("clear_screen") is True)
        status_label = {"error": "Error", "blocked": "Blocked", "cancelled": "Cancelled"}.get(result.status, "Ready")
        return False, status_label
    except (OSError, ValueError, RuntimeError) as error:
        append(str(error))
        return False, "Error"
    finally:
        stop_poll.set()
        poller.cancel()
        with suppress(asyncio.CancelledError):
            await poller
        await asyncio.to_thread(session.autopilot_progress_snapshot, events_limit=8)


def parse_input_line(raw: str) -> ParsedInput:
    """Parse one input line into command, @ref, !shell, #note, ?help, or prompt."""
    stripped = raw.strip()
    if not stripped:
        result = ParsedInput(kind="empty", raw=raw)
    elif stripped == "?":
        result = ParsedInput(kind="help", raw=raw)
    elif stripped.startswith("/"):
        parts = stripped.split(None, 1)
        result = ParsedInput(kind="command", raw=raw, command=parts[0].lower(), args=parts[1].strip() if len(parts) > 1 else "")
    elif stripped.startswith("!"):
        result = ParsedInput(kind="shell", raw=raw, body=stripped[1:].strip())
    elif stripped.startswith("#"):
        result = ParsedInput(kind="note", raw=raw, body=stripped[1:].strip())
    else:
        tokens = stripped.split()
        refs = tuple(token[1:] for token in tokens if token.startswith("@") and len(token) > 1)
        if refs:
            remainder = " ".join(token for token in tokens if not (token.startswith("@") and len(token) > 1))
            result = ParsedInput(kind="context_ref", raw=raw, refs=refs, body=remainder)
        else:
            result = ParsedInput(kind="prompt", raw=raw, body=stripped)
    return result


class TuiSession:
    """Stateful inline TUI controller backed by Ergora's local State."""

    def __init__(
        self,
        state: State,
        config: TuiLaunchConfig | None = None,
        *,
        color: bool = True,
    ) -> None:
        cfg = config or TuiLaunchConfig()
        if cfg.animation_mode not in VALID_MODES:
            raise ValueError(f"Unsupported animation mode: {cfg.animation_mode!r}")
        if cfg.initial_mode not in MODE_ORDER:
            raise ValueError(f"Unsupported execution mode: {cfg.initial_mode!r}")
        self.state = state
        self.project = cfg.project or self._infer_default_project()
        self.mode = cfg.initial_mode
        self.model = cfg.model
        self.resume_session = cfg.resume_session
        self.animation_mode = cfg.animation_mode
        self.allow_shell = cfg.allow_shell
        self.color = color
        self.verbose_transcript = False
        self.supervisor_session_id = self._resolve_supervisor_session_id(cfg.resume_session)
        self.goal_state = self._hydrate_goal_state(cfg.resume_session)
        if self.goal_state.status == "locked" and cfg.initial_mode == "guided":
            self.mode = "goal_lock"
        self.pinned_refs: list[str] = []
        self.constraints: list[str] = []
        self.queued_prompts: list[str] = []
        self.shell_stop = Event()
        self.transcript: list[dict[str, str]] = []
        self.checkpoints: list[dict[str, Any]] = []
        self._cached_autopilot_progress: dict[str, Any] | None = None

    @staticmethod
    def _resolve_supervisor_session_id(resume_session: str | None) -> str:
        if resume_session:
            try:
                return autopilot_supervisor.validate_session_id(resume_session)
            except ValueError:
                pass
        return f"tui-{uuid.uuid4().hex[:10]}"

    @staticmethod
    def _contract_from_dict(raw: Any) -> LocalGoalContract | None:
        if not isinstance(raw, dict) or not isinstance(raw.get("objective"), str):
            return None
        return LocalGoalContract(
            objective=raw["objective"],
            non_negotiables=tuple(str(x) for x in raw.get("non_negotiables", ())),
            verification_checks=tuple(str(x) for x in raw.get("verification_checks", ())),
            requested_stop_authority=str(raw.get("requested_stop_authority", "independent_verifier")),
            no_progress_rounds=int(raw.get("no_progress_rounds", 3)),
            requested_supervisor_mode=str(raw.get("requested_supervisor_mode", "goal_mode")),
            scope=str(raw.get("scope", "supervisor_session")),
            backend_binding=str(raw.get("backend_binding", "autopilot-supervisor")),
            contract_revision=int(raw.get("contract_revision", 1)),
            created_at=str(raw.get("created_at") or now()),
            contract_sha256=str(raw.get("contract_sha256", "")),
        )

    def _hydrate_goal_state(self, resume_session: str | None) -> LocalGoalState:
        empty = LocalGoalState(supervisor_session_id=self.supervisor_session_id)
        if not resume_session:
            return empty
        try:
            persisted = autopilot_supervisor.load_session(self.state, self.supervisor_session_id)
            raw_goal = persisted.get("goal_contract")
            if not isinstance(raw_goal, dict):
                return empty
            status = str(raw_goal.get("status", "inactive"))
            enforcement = str(raw_goal.get("enforcement", "inactive"))
            if status not in ("inactive", "draft", "locked", "paused", "stopped"):
                return empty
            if enforcement not in ("inactive", "supervisor_persisted"):
                enforcement = "inactive"
            active = self._contract_from_dict(raw_goal.get("active"))
            draft = self._contract_from_dict(raw_goal.get("draft"))
            if status in ("locked", "paused") and active is None:
                return empty
            raw_revs = raw_goal.get("revisions", 0)
            revisions = max(0, min(100, int(raw_revs))) if type(raw_revs) is int else 0
            history = [active.to_dict()] * revisions if active is not None and revisions > 0 else []
            return LocalGoalState(
                status=status,
                enforcement=enforcement,
                draft=draft,
                active=active,
                stop_reason=raw_goal.get("stop_reason") if isinstance(raw_goal.get("stop_reason"), str) else None,
                supervisor_session_id=self.supervisor_session_id,
                history=history,
            )
        except (OSError, ValueError, TypeError):
            return empty

    def _persist_goal_contract(self, candidate: LocalGoalState) -> str | None:
        try:
            autopilot_supervisor.sync_goal_contract(
                self.state,
                self.supervisor_session_id,
                candidate.to_dict(),
                project=self.project,
            )
        except (OSError, ValueError) as error:
            return f"Failed to persist Goal Lock to Autopilot Supervisor: {error}"
        return None

    def _infer_default_project(self) -> str | None:
        try:
            items = projects.list_projects(self.state)
        except Exception:
            return None
        if len(items) == 1:
            return str(items[0].get("id") or "") or None
        return None

    def cycle_mode(self) -> str:
        """Cycle Plan -> Guided -> Goal Lock view mode (bound to Shift+Tab; never alters Goal Lock state)."""
        idx = MODE_ORDER.index(self.mode)
        self.mode = MODE_ORDER[(idx + 1) % len(MODE_ORDER)]
        return self.mode

    def queue_prompt(self, text: str) -> int:
        """Queue a follow-up prompt (bound to Tab)."""
        cleaned = text.strip()
        if cleaned:
            self.queued_prompts.append(cleaned)
        return len(self.queued_prompts)

    def snapshot_checkpoint(self, label: str) -> dict[str, Any]:
        snap = {
            "index": len(self.checkpoints) + 1,
            "label": label,
            "created_at": now(),
            "mode": self.mode,
            "transcript_len": len(self.transcript),
            "constraints": list(self.constraints),
            "pinned_refs": list(self.pinned_refs),
        }
        self.checkpoints.append(snap)
        return snap

    def autopilot_progress_snapshot(self, *, events_limit: int = 10) -> dict[str, Any] | None:
        """Return live Autopilot progress snapshot (phase, active leaves, elapsed, checkpoint badge, events)."""
        snap = _build_autopilot_progress_snapshot(self.state, self.supervisor_session_id, events_limit=events_limit)
        self._cached_autopilot_progress = snap
        return snap

    def format_autopilot_panel(self, snapshot: dict[str, Any] | None = None, *, events_limit: int = 8) -> str:
        """Format the TUI Autopilot / Supervisor real-time progress panel."""
        snap = snapshot if snapshot is not None else self.autopilot_progress_snapshot(events_limit=events_limit)
        return _format_autopilot_panel_text(snap, events_limit=events_limit)

    def hud_line(self) -> str:
        """Return one-line Obsidian header / bottom-toolbar HUD summary."""
        glyph = GLYPH_INLINE_UNICODE if self.color else GLYPH_INLINE_ASCII
        proj = self.project or "no-project"
        mode_tag = self.mode.upper().replace("_", " ")
        if self.goal_state.status == "locked" and self.goal_state.active is not None:
            short_sha = self.goal_state.active.contract_sha256[:8]
            pending_note = " +amend-draft" if self.goal_state.draft is not None else ""
            goal_tag = f"GOAL LOCK rev.{self.goal_state.active.contract_revision} ({short_sha}){pending_note} [supervisor]"
        elif self.goal_state.status == "draft":
            goal_tag = "LOCAL GOAL DRAFT (awaiting /goal confirm)"
        elif self.goal_state.status == "paused" and self.goal_state.active is not None:
            goal_tag = f"LOCAL GOAL PAUSED rev.{self.goal_state.active.contract_revision}"
        else:
            goal_tag = "local-goal=inactive"
        base = f"{glyph} {BRAND_NAME} v{__version__} | project={proj} | mode={mode_tag} | {goal_tag}"
        badge = _format_autopilot_hud_badge(self.autopilot_progress_snapshot(events_limit=8))
        return f"{base} | {badge}" if badge else base

    def prepare_goal_draft(self, objective: str, *, auto_confirm: bool = False) -> CommandResult:
        """Prepare a local Goal Lock contract draft; freeze immediately if ``auto_confirm``."""
        text = objective.strip()
        if not text:
            return CommandResult(
                output="Usage: /goal <objective> [--yes]  or  /goal status|confirm|pause|resume|amend|stop",
                status="error",
            )
        next_rev = len(self.goal_state.history) + 1
        draft = LocalGoalContract(
            objective=text,
            non_negotiables=tuple(self.constraints),
            verification_checks=("independent_acceptance_evidence", "no_unverified_stop"),
            contract_revision=next_rev,
        )
        prev_draft = self.goal_state.draft
        self.goal_state.draft = draft
        if auto_confirm:
            result = self.confirm_goal_draft()
            if result.status == "error":
                self.goal_state.draft = prev_draft
            return result
        if self.goal_state.active is None:
            self.goal_state.status = "draft"
        lines = [
            "Goal Contract Draft (Step 1/2 — not yet locked; persists to Autopilot Supervisor on confirm):",
            f"  Objective         : {draft.objective}",
            f"  Scope             : {draft.scope} ({draft.backend_binding}, session={self.supervisor_session_id})",
            f"  Requested Mode    : {draft.requested_supervisor_mode} (stop_authority={draft.requested_stop_authority})",
            f"  No-Progress Limit : {draft.no_progress_rounds} rounds",
            f"  Revision          : rev.{draft.contract_revision}",
            f"  Contract SHA-256  : {draft.contract_sha256}",
        ]
        if draft.non_negotiables:
            lines.append("  Non-Negotiables   : " + "; ".join(draft.non_negotiables))
        lines.append("Run `/goal confirm` (or `/approve`) to activate the Goal Lock, or `/goal cancel`.")
        return CommandResult(output="\n".join(lines), data={"goal": self.goal_state.to_dict()})

    def confirm_goal_draft(self) -> CommandResult:
        """Step 2/2: freeze pending draft and persist it to the Autopilot Supervisor session."""
        if self.goal_state.draft is None:
            return CommandResult(output="No pending goal draft. Run `/goal <objective>` first.", status="error")
        frozen = self.goal_state.draft
        candidate = LocalGoalState(
            status="locked",
            enforcement="supervisor_persisted",
            draft=None,
            active=frozen,
            stop_reason=None,
            supervisor_session_id=self.supervisor_session_id,
            history=[*self.goal_state.history, frozen.to_dict()],
        )
        error = self._persist_goal_contract(candidate)
        if error is not None:
            return CommandResult(output=error, status="error", data={"goal": self.goal_state.to_dict()})
        self.goal_state = candidate
        self.mode = "goal_lock"
        self.snapshot_checkpoint(f"goal-lock-rev-{frozen.contract_revision}")
        output = (
            f"GOAL LOCKED (rev.{frozen.contract_revision}, sha={frozen.contract_sha256[:12]}).\n"
            f"Scope: TUI exit guard active and contract persisted to Autopilot Supervisor session "
            f"`{self.supervisor_session_id}`.\n"
            f"Objective: {frozen.objective}"
        )
        return CommandResult(output=output, data={"goal": self.goal_state.to_dict()})

    def _goal_status(self) -> CommandResult:
        state_doc = self.goal_state.to_dict()
        if self.goal_state.active is not None:
            active = self.goal_state.active
            text = (
                f"Local Goal Lock: {self.goal_state.status} (enforcement={self.goal_state.enforcement}; {active.backend_binding})\n"
                f"  Revision   : rev.{active.contract_revision} ({active.contract_sha256[:12]})\n"
                f"  Objective  : {active.objective}\n"
                f"  Pending    : {'amend draft awaiting /goal confirm' if self.goal_state.draft else 'none'}"
            )
        elif self.goal_state.draft is not None:
            text = (
                f"Local Goal Lock: draft pending confirmation ({self.goal_state.draft.contract_sha256[:12]})\n"
                f"  Objective  : {self.goal_state.draft.objective}\n"
                "  Next step  : /goal confirm"
            )
        else:
            text = "Local Goal Lock: inactive (in-session). Run `/goal <objective>` to draft a contract."
        return CommandResult(output=text, data={"goal": state_doc})

    def _goal_cancel(self, _rest: str) -> CommandResult:
        if self.goal_state.draft is None:
            return CommandResult(output="No pending goal draft to cancel.", data={"goal": self.goal_state.to_dict()})
        self.goal_state.draft = None
        if self.goal_state.status == "draft":
            self.goal_state.status = "inactive"
        return CommandResult(
            output=f"Cancelled pending goal draft (status remains {self.goal_state.status}).",
            data={"goal": self.goal_state.to_dict()},
        )

    def _goal_pause(self, _rest: str) -> CommandResult:
        if self.goal_state.status != "locked" or self.goal_state.active is None:
            return CommandResult(output="No locked Goal Lock to pause.", status="error")
        candidate = LocalGoalState(
            status="paused",
            enforcement=self.goal_state.enforcement,
            draft=self.goal_state.draft,
            active=self.goal_state.active,
            stop_reason=self.goal_state.stop_reason,
            supervisor_session_id=self.supervisor_session_id,
            history=list(self.goal_state.history),
        )
        error = self._persist_goal_contract(candidate)
        if error is not None:
            return CommandResult(output=error, status="error", data={"goal": self.goal_state.to_dict()})
        self.goal_state = candidate
        return CommandResult(
            output="Goal Lock paused (contract preserved in Supervisor session; run `/goal resume` to re-lock).",
            data={"goal": self.goal_state.to_dict()},
        )

    def _goal_resume(self, _rest: str) -> CommandResult:
        if self.goal_state.status != "paused" or self.goal_state.active is None:
            return CommandResult(
                output="No paused Goal Lock to resume. Run `/goal <objective>` to draft a new one.",
                status="error",
            )
        candidate = LocalGoalState(
            status="locked",
            enforcement="supervisor_persisted",
            draft=self.goal_state.draft,
            active=self.goal_state.active,
            stop_reason=None,
            supervisor_session_id=self.supervisor_session_id,
            history=list(self.goal_state.history),
        )
        error = self._persist_goal_contract(candidate)
        if error is not None:
            return CommandResult(output=error, status="error", data={"goal": self.goal_state.to_dict()})
        self.goal_state = candidate
        self.mode = "goal_lock"
        assert self.goal_state.active is not None
        return CommandResult(
            output=f"Goal Lock resumed (rev.{self.goal_state.active.contract_revision}, supervisor={self.supervisor_session_id}).",
            data={"goal": self.goal_state.to_dict()},
        )

    def _goal_stop(self, rest: str) -> CommandResult:
        reason = rest or "explicit user stop"
        candidate = LocalGoalState(
            status="stopped",
            enforcement="inactive",
            draft=None,
            active=None,
            stop_reason=reason,
            supervisor_session_id=self.supervisor_session_id,
            history=list(self.goal_state.history),
        )
        error = self._persist_goal_contract(candidate)
        if error is not None:
            return CommandResult(output=error, status="error", data={"goal": self.goal_state.to_dict()})
        self.goal_state = candidate
        self.mode = "guided"
        return CommandResult(
            output=f"Goal Lock stopped by human override (reason: {reason}). Re-locking requires a new `/goal` draft.",
            data={"goal": self.goal_state.to_dict()},
        )

    def _goal_amend(self, rest: str) -> CommandResult:
        if not rest:
            return CommandResult(output="Usage: /goal amend <updated objective>", status="error")
        return self.prepare_goal_draft(rest, auto_confirm=False)

    def _cmd_goal(self, args: str) -> CommandResult:
        if not args or args == "status":
            return self._goal_status()
        parts = args.split(None, 1)
        sub = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""
        sub_handlers: dict[str, Callable[[str], CommandResult]] = {
            "confirm": lambda _: self.confirm_goal_draft(),
            "cancel": self._goal_cancel,
            "pause": self._goal_pause,
            "resume": self._goal_resume,
            "stop": self._goal_stop,
            "amend": self._goal_amend,
        }
        if sub in sub_handlers:
            return sub_handlers[sub](rest)
        objective = rest if sub == "on" else args
        auto_confirm = False
        if objective.endswith(" --yes"):
            auto_confirm = True
            objective = objective[: -len(" --yes")].strip()
        elif objective.startswith("--yes "):
            auto_confirm = True
            objective = objective[len("--yes ") :].strip()
        return self.prepare_goal_draft(objective, auto_confirm=auto_confirm)

    def _cmd_plan(self, _args: str) -> CommandResult:
        self.mode = "plan"
        return CommandResult(output="Switched to PLAN mode (read-only analysis before making edits).")

    def _cmd_approve(self, _args: str) -> CommandResult:
        if self.goal_state.draft is not None:
            return self.confirm_goal_draft()
        return CommandResult(output="No pending in-session approval or goal draft.")

    def _cmd_stop(self, args: str) -> CommandResult:
        if self.goal_state.status in ("locked", "paused"):
            return self._goal_stop(args)
        self.queued_prompts.clear()
        return CommandResult(output="Cleared queued turns; no active local Goal Lock running.")

    def _cmd_dag(self, _args: str) -> CommandResult:
        items = projects.list_projects(self.state)
        lines = [f"Registered projects ({len(items)}):"]
        for item in items[:10]:
            marker = "*" if item.get("id") == self.project else " "
            lines.append(f"  {marker} {item.get('id')} -> {item.get('repo')}")
        if not items:
            lines.append("  (none yet — register a project via `ergora project add <id> <repo>`)")
        return CommandResult(output="\n".join(lines), data={"projects": items})

    def _cmd_agents(self, _args: str) -> CommandResult:
        lines = [
            f"Local Goal Lock : {self.goal_state.status} (enforcement={self.goal_state.enforcement})",
            f"Active project  : {self.project or '(none selected)'}",
        ]
        runs: list[dict[str, Any]] = []
        if self.project:
            try:
                runs = agent_runs.runs(self.state, self.project)
            except Exception:
                runs = []
        lines.append(f"Recorded runs   : {len(runs)}")
        for run in runs[:5]:
            lines.append(f"  - {run.get('id', '?')} [{run.get('role', '?')}] status={run.get('status', '?')}")
        return CommandResult(output="\n".join(lines), data={"runs": runs, "goal": self.goal_state.to_dict()})

    def _cmd_autopilot(self, args: str) -> CommandResult:
        message = args.strip() or "status"
        if message.lower() in ("panel", "progress"):
            snapshot = self.autopilot_progress_snapshot(events_limit=12)
            return CommandResult(
                output=self.format_autopilot_panel(snapshot, events_limit=12),
                data={"autopilot_progress": snapshot},
                status="error" if snapshot and "error" in snapshot else "ok",
            )
        try:
            try:
                autopilot_supervisor.load_session(self.state, self.supervisor_session_id)
            except autopilot_engine.AutopilotNotFoundError:
                autopilot_supervisor.open_session(
                    self.state,
                    autopilot_supervisor.OpenSessionOptions(
                        session_id=self.supervisor_session_id,
                        project=self.project,
                    ),
                )
            turn = autopilot_supervisor.handle_message(self.state, self.supervisor_session_id, message)
        except (ValueError, OSError) as error:
            return CommandResult(output=str(error), status="error")
        snapshot = self.autopilot_progress_snapshot(events_limit=10)
        output = turn["reply"]
        if turn["intent"] == "status" and snapshot is not None:
            output = f"{output}\n\n{self.format_autopilot_panel(snapshot, events_limit=6)}"
        elif turn["intent"] == "start" and snapshot is not None:
            admission_lines = format_admission_lines(snapshot.get("admission"), indent="", limits=_TUI_ADMISSION_LIMITS)
            if admission_lines:
                output = f"{output}\n\n" + "\n".join(admission_lines)
        return CommandResult(output=output, data={"autopilot": turn, "autopilot_progress": snapshot})

    def _cmd_review(self, _args: str) -> CommandResult:
        return CommandResult(
            output=(
                "Independent verification & review gates:\n"
                "  - Review packets  : ergora run review ...\n"
                f"  - Goal Lock       : {self.goal_state.status} (autopilot-supervisor session={self.supervisor_session_id})"
            )
        )

    def _cmd_evidence(self, _args: str) -> CommandResult:
        return CommandResult(
            output=(
                f"State directory: {self.state.root}\n"
                f"Active project : {self.project or '(none)'}\n"
                "Inspect verification receipts with `ergora run candidate-check status`."
            )
        )

    def _cmd_diff(self, _args: str) -> CommandResult:
        repo_path: Path | None = None
        if self.project:
            for item in projects.list_projects(self.state):
                if item.get("id") == self.project and item.get("repo"):
                    repo_path = Path(str(item["repo"]))
                    break
        target = repo_path if repo_path and repo_path.is_dir() else Path.cwd()
        command, env = offline_git_command(target, "status", "--short", "--branch")
        try:
            proc = subprocess.run(
                command,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=DIFF_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return CommandResult(output=f"git status timed out after {DIFF_TIMEOUT_SECONDS}s at {target}", status="error")
        except OSError as error:
            return CommandResult(output=f"Could not inspect git diff status: {error}", status="error")
        if proc.returncode != 0:
            return CommandResult(output=f"Not a git repository: {target}")
        return CommandResult(output=_truncate_output(proc.stdout.strip()) or f"Clean working tree at {target}")

    def _cmd_rewind(self, args: str) -> CommandResult:
        if not self.checkpoints:
            return CommandResult(output="No checkpoints recorded in this session yet.")
        if not args:
            lines = ["Session checkpoints (run `/rewind <index>` to restore):"]
            for snap in self.checkpoints:
                lines.append(f"  [{snap['index']}] {snap['label']} (mode={snap['mode']}, turns={snap['transcript_len']})")
            return CommandResult(output="\n".join(lines))
        try:
            idx = int(args.strip())
        except ValueError:
            return CommandResult(output="Usage: /rewind <checkpoint-index>", status="error")
        if idx < 1 or idx > len(self.checkpoints):
            return CommandResult(output=f"Checkpoint index out of range (1..{len(self.checkpoints)})", status="error")
        snap = self.checkpoints[idx - 1]
        self.transcript = self.transcript[: snap["transcript_len"]]
        self.constraints = list(snap["constraints"])
        self.pinned_refs = list(snap["pinned_refs"])
        self.mode = str(snap["mode"])
        return CommandResult(output=f"Rewound session to checkpoint [{idx}] {snap['label']}.")

    @staticmethod
    def _format_binding(binding: dict[str, Any]) -> str:
        parts = [str(binding.get("tool", "?"))]
        if binding.get("model"):
            parts.append(str(binding["model"]))
        effort = binding.get("reasoning_effort") or binding.get("effort")
        if effort:
            parts.append(f"effort={effort}")
        return " / ".join(parts)

    def _cmd_model(self, args: str) -> CommandResult:
        if args.strip():
            self.model = args.strip()
            return CommandResult(output=f"Session model preference set to {self.model!r}.")
        lines = [
            f"Active project : {self.project or '(none)'}",
            f"Session model  : {self.model or '(project default)'}",
        ]
        if self.project:
            try:
                matrix = model_routing.role_matrix(self.state, self.project)
            except ValueError:
                matrix = None
            if matrix is not None:
                lines.append(f"Role bindings (rev.{matrix['project']['revision']}):")
                for row in matrix["roles"]:
                    lines.append(f"  - {row['role']:<20} {self._format_binding(row['binding'])}")
        lines.append("Pass `/model <name>` for session preference, or `/backend` to switch per-role backends/models.")
        return CommandResult(output="\n".join(lines))

    def _backend_show(self, template: str | None) -> CommandResult:
        if not self.project:
            return CommandResult(output="Select a project (`ergora ui terminal --project <id>`) to inspect or switch role backends.", status="error")
        matrix = model_routing.role_matrix(self.state, self.project, template=template)
        header = f"Project {matrix['project']['id']} role bindings (rev.{matrix['project']['revision']})"
        if template:
            header += f" [template={template}]"
        lines = [header + ":"]
        for row in matrix["roles"]:
            lines.append(f"  - {row['role']:<20} {self._format_binding(row['binding'])}")
        lines.append("Routing profiles:")
        for prof in matrix["profiles"]:
            tag = " [recommended]" if prof["recommended"] else ""
            lines.append(f"  - {prof['id']}{tag}: {prof['title']}")
        lines.append("Usage: /backend profile <id> [--template <kind>] [--apply] | /backend set <role=tool[:model[:effort]]> [--apply]")
        return CommandResult(output="\n".join(lines), data=matrix)

    def _backend_commit_or_preview(self, preview: dict[str, Any], *, apply: bool) -> CommandResult:
        project_id = str(preview["project"]["id"])
        if not apply:
            lines = [
                f"Preview role switch for {project_id} (rev.{preview['expected_revision']}, changed={preview['changed_count']}):",
            ]
            for change in preview["changes"]:
                marker = "*" if change["changed"] else "="
                lines.append(
                    f"  {marker} {change['role']:<20} {self._format_binding(change['before'])} -> {self._format_binding(change['after'])}"
                )
            lines.append(f"preview_sha256: {preview['preview_sha256']}")
            lines.append("Re-run with `--apply` to save these bindings atomically.")
            return CommandResult(output="\n".join(lines), data=preview)
        if preview["changed_count"] == 0:
            return CommandResult(
                output=f"No role bindings changed on {project_id} (remains at rev.{preview['expected_revision']}).",
                data={"project": self.state.project(project_id), "updated_roles": []},
            )
        expected_rev = int(preview["expected_revision"])
        saved = model_routing.apply_role_bindings(
            self.state,
            project_id,
            expected_revision=expected_rev,
            bindings=preview["resolved_bindings"],
            preview_sha256=str(preview["preview_sha256"]),
        )
        return CommandResult(
            output=(
                f"Updated {len(saved['updated_roles'])} role binding(s) on {saved['project']['id']} "
                f"(rev.{expected_rev} -> rev.{saved['project']['revision']})."
            ),
            data=saved,
        )

    def _backend_profile(self, tokens: list[str]) -> CommandResult:
        if not self.project:
            return CommandResult(output="Select a project (`ergora ui terminal --project <id>`) first.", status="error")
        if not tokens:
            return CommandResult(output="Usage: /backend profile <id> [--template <kind>] [--apply]", status="error")
        profile_id = tokens[0]
        apply = False
        template: str | None = None
        idx = 1
        while idx < len(tokens):
            tok = tokens[idx]
            if tok == "--apply":
                apply = True
            elif tok == "--template" and idx + 1 < len(tokens):
                template = tokens[idx + 1]
                idx += 1
            else:
                return CommandResult(output=f"Unsupported option {tok!r} for /backend profile.", status="error")
            idx += 1
        project = self.state.project(self.project)
        preview = model_routing.preview_role_bindings(
            self.state,
            self.project,
            model_routing.RoleSwitchRequest(
                expected_revision=project["revision"], profile=profile_id, template=template,
            ),
        )
        return self._backend_commit_or_preview(preview, apply=apply)

    def _backend_set(self, tokens: list[str]) -> CommandResult:
        if not self.project:
            return CommandResult(output="Select a project (`ergora ui terminal --project <id>`) first.", status="error")
        apply = "--apply" in tokens
        specs = [tok for tok in tokens if tok != "--apply"]
        if not specs:
            return CommandResult(output="Usage: /backend set <role=tool[:model[:effort]]> [...] [--apply]", status="error")
        updates = dict(model_routing.parse_role_spec(spec) for spec in specs)
        project = self.state.project(self.project)
        preview = model_routing.preview_role_bindings(
            self.state,
            self.project,
            model_routing.RoleSwitchRequest(expected_revision=project["revision"], bindings=updates),
        )
        return self._backend_commit_or_preview(preview, apply=apply)

    def _cmd_backend(self, args: str) -> CommandResult:
        try:
            tokens = shlex.split(args) if args.strip() else []
        except ValueError as error:
            return CommandResult(output=f"Invalid /backend syntax: {error}", status="error")
        try:
            if not tokens or tokens[0] == "show":
                template = tokens[1] if len(tokens) > 1 and tokens[0] == "show" else None
                return self._backend_show(template)
            if tokens[0] == "profile":
                return self._backend_profile(tokens[1:])
            if tokens[0] == "set":
                return self._backend_set(tokens[1:])
        except ValueError as error:
            return CommandResult(output=f"Backend switch error: {error}", status="error")
        return CommandResult(
            output="Usage: /backend [show [template]] | /backend profile <id> [--template <kind>] [--apply] | /backend set <role=tool[:model[:effort]]> [--apply]",
            status="error",
        )

    def _cmd_permissions(self, _args: str) -> CommandResult:
        return CommandResult(
            output=(
                f"Execution mode   : {self.mode}\n"
                f"Local Goal Lock  : {self.goal_state.status} (enforcement={self.goal_state.enforcement})\n"
                f"Inline !shell    : {'enabled' if self.allow_shell else 'preview-only (pass --allow-shell to execute)'}\n"
                "Cycle view mode anytime with Shift+Tab."
            )
        )

    def _cmd_context(self, _args: str) -> CommandResult:
        lines = [
            f"Project        : {self.project or '(none)'}",
            f"Transcript len : {len(self.transcript)} entries",
            f"Queued prompts : {len(self.queued_prompts)}",
            f"Pinned @refs   : {', '.join(self.pinned_refs) if self.pinned_refs else '(none)'}",
            f"Constraints (#): {len(self.constraints)}",
        ]
        for idx, note in enumerate(self.constraints, 1):
            lines.append(f"  #{idx} {note}")
        return CommandResult(output="\n".join(lines))

    def _cmd_compact(self, _args: str) -> CommandResult:
        before = len(self.transcript)
        self.transcript = self.transcript[-4:]
        return CommandResult(
            output=(
                f"Compacted transcript ({before} -> {len(self.transcript)} entries); "
                f"preserved {len(self.constraints)} #constraints and active Goal Lock."
            )
        )

    def _cmd_resume(self, _args: str) -> CommandResult:
        if not self.project:
            return CommandResult(output="Select a project (`ergora ui terminal --project <id>`) to list resumable sessions.")
        try:
            payload = agent_runs.sessions(self.state, self.project, after=0, limit=10)
        except Exception as error:
            return CommandResult(output=f"Could not list sessions: {error}", status="error")
        items = payload.get("sessions", []) if isinstance(payload, dict) else []
        if not items:
            return CommandResult(output=f"No recorded sessions for project {self.project!r}.")
        lines = [f"Recent sessions for {self.project}:"]
        for item in items:
            lines.append(f"  - {item.get('id', '?')} ({item.get('status', '?')})")
        return CommandResult(output="\n".join(lines))

    def _cmd_console(self, _args: str) -> CommandResult:
        return CommandResult(
            output="Open the Web console with `ergora ui web`."
        )

    def _cmd_doctor(self, _args: str) -> CommandResult:
        extras = {
            name: importlib.util.find_spec(mod) is not None
            for name, mod in (
                ("prompt_toolkit", "prompt_toolkit"),
                ("rich", "rich"),
                ("Pillow", "PIL"),
                ("fastapi", "fastapi"),
            )
        }
        installed_packs = load_local_packs(self.state.root)
        lines = [
            f"{BRAND_NAME} TUI Doctor (v{__version__}):",
            f"  State root        : {self.state.root}",
            f"  Default theme     : obsidian ({OBSIDIAN_PALETTE['bg_canvas']})",
            f"  Animation mode    : {self.animation_mode}",
            f"  Local anim packs  : {len(installed_packs)}",
            "  Optional packages : " + ", ".join(f"{k}={'ok' if v else 'missing'}" for k, v in extras.items()),
        ]
        return CommandResult(output="\n".join(lines), data={"extras": extras})

    def _cmd_keymap(self, _args: str) -> CommandResult:
        return CommandResult(
            output=format_cheat_sheet(self.state.root),
            data={"bindings": load_keybindings(self.state.root)},
        )

    def _cmd_theme(self, args: str) -> CommandResult:
        parts = args.split()
        if parts and parts[0] in VALID_MODES:
            self.animation_mode = parts[0]
            return CommandResult(output=f"Animation mode set to {self.animation_mode!r}.")
        if parts and parts[0] == "preview":
            scene = parts[1] if len(parts) > 1 else "startup"
            pack = select_animation(scene, home=self.state.root, mode=self.animation_mode)
            if pack is None:
                return CommandResult(output="Animations are currently off (`/theme default` to re-enable).")
            frame = render_frame(pack, -1, color=self.color)
            return CommandResult(output=f"[{pack['category']}:{pack['id']}]\n{frame}", data={"animation": pack})
        items = catalog(self.state.root)
        geo = sum(1 for item in items if item["category"] == "geometry")
        eggs = sum(1 for item in items if item["category"] == "easter_egg")
        return CommandResult(
            output=(
                f"Theme: Obsidian Minimal (bg={OBSIDIAN_PALETTE['bg_canvas']}, accent={OBSIDIAN_PALETTE['accent_primary']})\n"
                f"Animation mode: {self.animation_mode} (90% geometry={geo} packs / 10% easter_egg={eggs} packs)\n"
                "Usage: /theme minimal|default|fun|off  or  /theme preview [scene]"
            )
        )

    def _cmd_pet(self, args: str) -> CommandResult:
        if args.strip() == "list":
            local = load_local_packs(self.state.root)
            return CommandResult(output="\n".join([
                f"Installed character packs ({len(local)})",
                *(f"  {pack['id']} · {pack['title']}" for pack in local[:20]),
            ]))
        return CommandResult(output=(
            "Browse, preview, or install a character pack with `ergora ui pet`. "
            "Use `/pet list` to see installed packs."
        ))

    def _cmd_help(self, _args: str) -> CommandResult:
        lines = [
            "Prefixes: /command  @path/ref  !shell  #constraint-note  ?shortcuts",
            "Slash commands:",
        ]
        for cmd, desc in SLASH_COMMANDS:
            lines.append(f"  {cmd:<14} {desc}")
        return CommandResult(output="\n".join(lines))

    def _cmd_status(self, _args: str) -> CommandResult:
        items = projects.list_projects(self.state)
        snapshot = self.autopilot_progress_snapshot(events_limit=5)
        lines = [
            self.hud_line(),
            f"  State root      : {self.state.root}",
            f"  Projects        : {len(items)}",
            f"  Model           : {self.model or '(project default)'}",
            f"  Resumed session : {self.resume_session or '(new)'}",
            f"  Turns / Notes   : {len(self.transcript)} turns, {len(self.constraints)} #constraints",
        ]
        data: dict[str, Any] = {"goal": self.goal_state.to_dict(), "mode": self.mode}
        if snapshot is not None:
            lines.append("")
            lines.append(self.format_autopilot_panel(snapshot, events_limit=5))
            data["autopilot_progress"] = snapshot
        return CommandResult(output="\n".join(lines), data=data)

    def _cmd_clear(self, _args: str) -> CommandResult:
        cleared = len(self.transcript)
        self.transcript.clear()
        self.queued_prompts.clear()
        note = " (active local Goal Lock preserved)" if self.goal_state.status == "locked" else ""
        return CommandResult(output=f"Cleared {cleared} transcript entries{note}.", data={"clear_screen": True})

    def _cmd_init(self, _args: str) -> CommandResult:
        return CommandResult(
            output=(
                "Ergora Quick Init:\n"
                "  1. Register project : ergora project add <id> --repo <repo-path>\n"
                "  2. Check readiness  : ergora doctor\n"
                "  3. Open Web Console : ergora ui web\n"
                "  4. Lock a target    : /goal <objective> -> /goal confirm"
            )
        )

    def _cmd_config(self, _args: str) -> CommandResult:
        return CommandResult(
            output=(
                f"Theme          : obsidian ({OBSIDIAN_PALETTE['bg_canvas']})\n"
                f"Animation mode : {self.animation_mode}\n"
                f"Execution mode : {self.mode}\n"
                f"Model          : {self.model or '(project default)'}\n"
                f"Keybindings    : {self.state.root / 'keybindings.json'}"
            )
        )

    def _cmd_exit(self, args: str) -> CommandResult:
        force = "--force" in args.split()
        if self.goal_state.status == "locked" and not force:
            return CommandResult(
                output=(
                    "Local Goal Lock is active (in-session guard). "
                    "Run `/goal pause`, `/goal stop <reason>`, or `/exit --force` to leave."
                ),
                should_exit=False,
                status="blocked",
            )
        return CommandResult(output="Leaving Ergora TUI.", should_exit=True)

    def _dispatch_command(self, parsed: ParsedInput) -> CommandResult:
        handlers: dict[str, Callable[[str], CommandResult]] = {
            "/autopilot": self._cmd_autopilot,
            "/goal": self._cmd_goal,
            "/plan": self._cmd_plan,
            "/status": self._cmd_status,
            "/approve": self._cmd_approve,
            "/stop": self._cmd_stop,
            "/dag": self._cmd_dag,
            "/agents": self._cmd_agents,
            "/review": self._cmd_review,
            "/evidence": self._cmd_evidence,
            "/diff": self._cmd_diff,
            "/rewind": self._cmd_rewind,
            "/clear": self._cmd_clear,
            "/model": self._cmd_model,
            "/backend": self._cmd_backend,
            "/permissions": self._cmd_permissions,
            "/context": self._cmd_context,
            "/compact": self._cmd_compact,
            "/resume": self._cmd_resume,
            "/init": self._cmd_init,
            "/config": self._cmd_config,
            "/console": self._cmd_console,
            "/doctor": self._cmd_doctor,
            "/keymap": self._cmd_keymap,
            "/theme": self._cmd_theme,
            "/pet": self._cmd_pet,
            "/help": self._cmd_help,
            "/exit": self._cmd_exit,
        }
        try:
            name = resolve_command_token(parsed.command, _SLASH_COMMAND_TARGETS, context="Ergora terminal")
        except CommandCompletionError as error:
            return CommandResult(output=str(error), status="error")
        return handlers[_SLASH_COMMAND_TARGETS[name][0]](parsed.args)

    def _exec_shell_argv(self, argv: list[str], cwd: Path) -> CommandResult:
        try:
            with TemporaryDirectory(prefix="ergora-tui-") as directory:
                output = Path(directory) / "output"
                result = processes.run(argv, cwd, output, SHELL_TIMEOUT_SECONDS,
                                       stop_requested=self.shell_stop.is_set)
                combined = _truncate_output("".join(
                    file.read_text(encoding="utf-8", errors="replace")
                    for file in (output / "stdout.txt", output / "stderr.txt") if file.exists()
                ).strip())
        except OSError as error:
            return CommandResult(output=f"Command failed (cwd={cwd}): {error}", status="error")
        if result["status"] == "cancelled":
            return CommandResult(output="Command cancelled.", status="cancelled")
        if result["status"] == "timed_out":
            return CommandResult(output=f"Command timed out after {SHELL_TIMEOUT_SECONDS}s.", status="error")
        code = result["returncode"]
        return CommandResult(output=combined or f"(exit {code})", status="ok" if code == 0 else "error",
                             data={"returncode": code, "cwd": str(cwd)})

    def _handle_shell(self, command_text: str) -> CommandResult:
        if not command_text:
            return CommandResult(output="Usage: !<command> (executes without shell expansion when --allow-shell is set)")
        try:
            argv = shlex.split(command_text)
        except ValueError as error:
            return CommandResult(output=f"Invalid command syntax: {error}", status="error")
        if not argv:
            return CommandResult(output="Empty command.")
        cwd = Path.cwd()
        if not self.allow_shell:
            return CommandResult(
                output=f"[preview cwd={cwd}] !{' '.join(argv)} (restart with `ergora ui terminal --allow-shell` to execute locally)"
            )
        return self._exec_shell_argv(argv, cwd)

    def _handle_note(self, parsed: ParsedInput) -> CommandResult:
        if not parsed.body:
            return CommandResult(output="Usage: #<constraint or non-negotiable note>")
        self.constraints.append(parsed.body)
        self.snapshot_checkpoint(f"note-{len(self.constraints)}")
        return CommandResult(output=f"Pinned constraint #{len(self.constraints)}: {parsed.body}")

    def _handle_context_ref(self, parsed: ParsedInput) -> CommandResult:
        for ref in parsed.refs:
            if ref not in self.pinned_refs:
                self.pinned_refs.append(ref)
        self.transcript.append({"role": "user", "text": parsed.raw.strip()})
        self.snapshot_checkpoint(f"ref-{len(self.pinned_refs)}")
        suffix = f"\nRecorded prompt ({self.mode}): {parsed.body}" if parsed.body else ""
        return CommandResult(output=f"Attached context reference(s): {', '.join(parsed.refs)}{suffix}")

    def _handle_prompt(self, parsed: ParsedInput) -> CommandResult:
        self.transcript.append({"role": "user", "text": parsed.body})
        self.snapshot_checkpoint(f"turn-{len(self.transcript)}")
        scope_note = (
            f"bound to local Goal Lock rev.{self.goal_state.active.contract_revision}"
            if self.goal_state.status == "locked" and self.goal_state.active is not None
            else f"mode={self.mode}"
        )
        return CommandResult(output=f"[{scope_note}] Recorded turn #{len(self.transcript)}: {parsed.body}")

    def handle_line(self, raw: str) -> CommandResult:
        """Process one user input line and update session state."""
        parsed = parse_input_line(raw)
        dispatch: dict[str, Callable[[ParsedInput], CommandResult]] = {
            "empty": lambda _: CommandResult(output=""),
            "help": lambda _: self._cmd_keymap(""),
            "command": self._dispatch_command,
            "note": self._handle_note,
            "shell": lambda p: self._handle_shell(p.body),
            "context_ref": self._handle_context_ref,
            "prompt": self._handle_prompt,
        }
        return dispatch[parsed.kind](parsed)


def _build_terminal(session: TuiSession, startup: str) -> Any:
    from prompt_toolkit import Application  # pyright: ignore[reportMissingImports]
    from prompt_toolkit.completion import Completer, Completion  # pyright: ignore[reportMissingImports]
    from prompt_toolkit.document import Document  # pyright: ignore[reportMissingImports]
    from prompt_toolkit.filters import Condition, has_focus  # pyright: ignore[reportMissingImports]
    from prompt_toolkit.key_binding import KeyBindings  # pyright: ignore[reportMissingImports]
    from prompt_toolkit.layout import (  # pyright: ignore[reportMissingImports]
        Float,
        FloatContainer,
        HSplit,
        Layout,
        Window,
    )
    from prompt_toolkit.layout.controls import FormattedTextControl  # pyright: ignore[reportMissingImports]
    from prompt_toolkit.layout.menus import CompletionsMenu  # pyright: ignore[reportMissingImports]
    from prompt_toolkit.widgets import Frame, TextArea  # pyright: ignore[reportMissingImports]

    def command_token(document):
        match = re.match(r"\s*(/\S*)", document.text)
        return match if match is not None and match.end(1) == document.cursor_position else None

    class SlashCompleter(Completer):
        def get_completions(self, document, complete_event):
            match = command_token(document)
            if match is None:
                return
            prefix = match[1].lower()
            matches = dict.fromkeys(target for name, target in _SLASH_COMMAND_TARGETS.items() if name.startswith(prefix))
            for command, description in matches:
                if command != prefix:
                    yield Completion(command, start_position=-len(prefix), display_meta=description)

    screen = TextArea(text=startup.strip(), read_only=True, focusable=False, scrollbar=True)
    composer = TextArea(multiline=True, height=3, prompt="> ", completer=SlashCompleter(),
                        complete_while_typing=True, wrap_lines=True)
    keys = KeyBindings()
    activity = "Ready"
    busy = False

    def append(text: str, *, clear: bool = False) -> None:
        text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
        sanitized = "".join(ch for ch in text if ch in "\n\t" or ch.isprintable())
        current = "" if clear else screen.buffer.text
        updated = f"{current}\n\n{sanitized}" if current else sanitized
        screen.buffer.set_document(Document(updated, len(updated)), bypass_readonly=True)

    async def submit(app, line: str) -> None:
        nonlocal busy, activity
        try:
            should_exit, activity = await _execute_terminal_line(session, line, append, app)
            if should_exit:
                app.exit(result=0)
        finally:
            busy = False
            app.invalidate()

    @keys.add("enter", filter=has_focus(composer) & Condition(lambda: not busy))
    def _send(event) -> None:
        nonlocal busy, activity
        buffer = composer.buffer
        if buffer.complete_state and buffer.complete_state.current_completion:
            buffer.apply_completion(buffer.complete_state.current_completion)
        line = composer.text
        if line.strip():
            session.shell_stop.clear()
            buffer.reset()
            busy, activity = True, "Running"
            append("> " + line)
            event.app.create_background_task(submit(event.app, line))

    @keys.add("escape", "enter", filter=has_focus(composer))
    def _newline(event) -> None:
        event.current_buffer.insert_text("\n")

    @keys.add("tab", filter=has_focus(composer))
    def _complete_command(event) -> None:
        buffer = composer.buffer
        if buffer.complete_state is not None and buffer.complete_state.current_completion is not None:
            buffer.complete_next()
            return
        match = command_token(buffer.document)
        if match is None:
            return
        prefix = match[1].lower()
        if prefix == "/":
            buffer.complete_next()
            return
        try:
            name = resolve_command_token(prefix, _SLASH_COMMAND_TARGETS, context="Ergora terminal")
        except CommandCompletionError as error:
            if error.kind == "ambiguous":
                buffer.complete_next()
            return
        command = _SLASH_COMMAND_TARGETS[name][0]
        start, end = match.span(1)
        text = buffer.text[:start] + command + buffer.text[end:]
        buffer.complete_state = None
        buffer.set_document(Document(text, start + len(command)))

    @keys.add("s-tab", filter=Condition(lambda: not busy))
    def _cycle_mode(event) -> None:
        session.cycle_mode()
        event.app.invalidate()

    @keys.add("c-o", filter=Condition(lambda: not busy))
    def _toggle_verbose(event) -> None:
        session.verbose_transcript = not session.verbose_transcript
        event.app.invalidate()

    @keys.add("pageup")
    def _page_up(event) -> None:
        screen.buffer.cursor_up(count=10)

    @keys.add("pagedown")
    def _page_down(event) -> None:
        screen.buffer.cursor_down(count=10)

    @keys.add("c-c")
    def _clear_input(event) -> None:
        if busy:
            session.shell_stop.set()
        else:
            composer.buffer.reset()

    @keys.add("c-d")
    def _close(event) -> None:
        if busy:
            session.shell_stop.set()
            return
        result = session.handle_line("/exit")
        if result.should_exit:
            event.app.exit(result=0)
        else:
            append(result.output)

    def status_line() -> str:
        return _terminal_status_line(session, activity)

    body = HSplit([
        Window(FormattedTextControl(" Ergora"), height=1, style="reverse"),
        screen,
        Frame(composer, title="Message"),
        Window(FormattedTextControl(status_line), height=2, style="reverse"),
        Window(FormattedTextControl(" Enter send  ·  Tab complete  ·  Ctrl+C cancel  ·  /help commands"), height=1),
    ])
    completion = Float(xcursor=True, ycursor=True, content=CompletionsMenu(max_height=6, scroll_offset=1))
    layout = Layout(FloatContainer(body, [completion]), focused_element=composer)
    return Application(layout=layout, key_bindings=keys, full_screen=True)


def _run_prompt_toolkit_loop(session: TuiSession, startup: str) -> int:
    return _build_terminal(session, startup).run()


def _emit_startup_header(
    session: TuiSession,
    cfg: TuiLaunchConfig,
    *,
    is_tty: bool,
    inp: Any,
    out: Any,
    full_screen: bool = False,
) -> bool:
    if full_screen:
        out.write("Start with /status, /backend, or /help.\n")
    elif is_tty:
        play_startup_animation(out, stdin=inp, home=session.state.root, mode=cfg.animation_mode)
    elif cfg.banner:
        text_banner = render_ci_banner("startup", home=session.state.root, mode=cfg.animation_mode)
        if text_banner:
            out.write(text_banner + "\n")
    if not full_screen:
        out.write(session.hud_line() + "\n")
        out.write("Type /help for commands or /status for project status.\n")
    if cfg.resume_session:
        out.write(f"Bound to session: {cfg.resume_session}\n")
    if cfg.goal:
        res = session.prepare_goal_draft(cfg.goal, auto_confirm=cfg.auto_confirm)
        if res.output:
            out.write(res.output + "\n")
    if cfg.initial_prompt:
        prompt_res = session.handle_line(cfg.initial_prompt)
        if prompt_res.output:
            out.write(prompt_res.output + "\n")
        if prompt_res.should_exit:
            out.flush()
            return True
    out.flush()
    return False


def _run_stdlib_loop(session: TuiSession, *, is_tty: bool, inp: Any, out: Any) -> int:
    while True:
        if is_tty:
            out.write("ergora> ")
            out.flush()
        raw = inp.readline()
        if raw == "":
            return 0
        result = session.handle_line(raw)
        if result.output:
            out.write(result.output + "\n")
            out.flush()
        if result.should_exit:
            return 0


def run_tui(
    state: State,
    config: TuiLaunchConfig | None = None,
    *,
    stdin: Any | None = None,
    stdout: Any | None = None,
) -> int:
    """Open the terminal console or consume a stream of command input."""
    cfg = config or TuiLaunchConfig()
    out = sys.stdout if stdout is None else stdout
    inp = sys.stdin if stdin is None else stdin
    is_tty = bool(getattr(inp, "isatty", lambda: False)()) and bool(getattr(out, "isatty", lambda: False)())
    session = TuiSession(state, cfg, color=is_tty and "NO_COLOR" not in os.environ)
    full_screen = (is_tty and inp is sys.stdin and out is sys.stdout
                   and importlib.util.find_spec("prompt_toolkit") is not None)
    if full_screen:
        startup = StringIO()
        if _emit_startup_header(session, cfg, is_tty=True, inp=inp, out=startup, full_screen=True):
            out.write(startup.getvalue())
            return 0
        return _run_prompt_toolkit_loop(session, startup.getvalue())
    if _emit_startup_header(session, cfg, is_tty=is_tty, inp=inp, out=out):
        return 0
    if not is_tty and cfg.initial_prompt and inp is sys.stdin:
        return 0
    return _run_stdlib_loop(session, is_tty=is_tty, inp=inp, out=out)
