"""Terminal cockpit controller with separated identities, independent STOP, native turns, and Phase 1 advisory cards."""

from __future__ import annotations

import importlib.util
import shlex
import subprocess
import threading
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from types import EllipsisType
from typing import Any, cast

import ergora.autopilot.coordination.engine as autopilot_engine
import ergora.autopilot.supervisor as autopilot_supervisor
import ergora.configuration.projects as projects
import ergora.configuration.routing as model_routing
from ergora import __version__
from ergora.agents import run_inspection
from ergora.agents import runs as agent_runs
from ergora.agents.sessions import continuations, session_dispatch, session_records
from ergora.interfaces.presentation.brand import (
    BRAND_NAME,
    GLYPH_INLINE_ASCII,
    GLYPH_INLINE_UNICODE,
    OBSIDIAN_PALETTE,
)
from ergora.interfaces.presentation.command_completion import CommandCompletionError, resolve_command_token
from ergora.interfaces.tui import _tui_progress
from ergora.interfaces.tui._advisory_card import (
    AdvisoryCard,
    AdvisoryComparisonLog,
    build_advisory_card,
    format_advisory_card,
)
from ergora.interfaces.tui._tui_input import (
    SLASH_COMMAND_TARGETS,
    SLASH_COMMANDS,
    CommandResult,
    ParsedInput,
    format_tui_shortcuts,
    handle_shell,
    parse_input_line,
    truncate_output,
)
from ergora.interfaces.tui._tui_state import TuiLaunchConfig
from ergora.storage.git import offline_git_command
from ergora.storage.state import State

DIFF_TIMEOUT_SECONDS = 10
_NATIVE_BIRTH_NS = uuid.NAMESPACE_URL


def _birth_session_id(project_id: str, session_intent: str) -> str:
    return uuid.uuid5(_NATIVE_BIRTH_NS, f"ergora:native-session:{project_id}:{session_intent}").hex


@dataclass
class _ForegroundOp:
    """Active foreground operation state for independent interrupt routing and birth latching."""

    op_id: int = 0
    kind: str = "none"  # none | shell | pending_turn | native_turn | autopilot_advance
    cancel_requested: bool = False
    stop_sent: bool = False
    project_id: str | None = None
    session_id: str | None = None
    run_id: str | None = None
    parent_run_id: str | None = None
    intent_id: str | None = None
    stop_intent_id: str | None = None


@dataclass(frozen=True)
class _LastTurnIntent:
    project_id: str
    session_id: str
    parent_run_id: str | None
    intent_id: str
    run_id: str
    stop_intent_id: str


@dataclass(frozen=True)
class _StopTargetTurn:
    project_id: str
    session_id: str
    run_id: str
    stop_intent_id: str


@dataclass(frozen=True)
class _CapturedStopTarget:
    """Snapshot of explicit STOP target captured synchronously at submission time."""

    raw: str
    target_kind: str  # run | turn | detach | unknown | empty
    reason: str | None = None
    run_id: str | None = None
    active_op_id: int = 0
    active_op_kind: str = "none"
    active_op_project_id: str | None = None
    active_op_session_id: str | None = None
    active_op_run_id: str | None = None
    active_op_stop_intent_id: str | None = None
    stop_target_turn: _StopTargetTurn | None = None
    project_id: str | None = None
    native_session_id: str | None = None


class TuiSession:
    """Stateful inline TUI controller backed by Ergora's local State."""

    def __init__(
        self,
        state: State,
        config: TuiLaunchConfig | None = None,
        *,
        color: bool = True,
        interactive: bool = False,
    ) -> None:
        cfg = config or TuiLaunchConfig()
        self.state = state
        self.color = color
        self.interactive = interactive
        self.allow_shell = cfg.allow_shell
        self._launch_allow_agent_turns = bool(cfg.allow_agent_turns)
        self.allow_agent_turns = bool(cfg.allow_agent_turns)
        self.turn_timeout = cfg.turn_timeout

        if cfg.project is not None and not cfg.project.strip():
            raise ValueError("project must be non-empty")
        if cfg.run_id is not None and not cfg.run_id.strip():
            raise ValueError("run_id must be non-empty")
        if cfg.supervisor_session is not None and not cfg.supervisor_session.strip():
            raise ValueError("supervisor_session must be non-empty")
        if cfg.native_session is not None and not cfg.native_session.strip():
            raise ValueError("native_session must be non-empty")
        if cfg.agent_role is not None and not cfg.agent_role.strip():
            raise ValueError("agent_role must be non-empty")

        self.project: str | None = cfg.resolve_project(state)
        self.native_session_id: str | None = None
        self.native_session_info: dict[str, Any] | None = None
        self.agent_role: str | None = cfg.agent_role.strip() if cfg.agent_role is not None else None
        self.supervisor_session_id: str | None = None
        self.active_run_id: str | None = None

        self.shell_stop = threading.Event()
        self._op_lock = threading.Lock()
        self._next_op_id: int = 0
        self._active_op = _ForegroundOp()
        self._binding_generation: int = 0
        self.last_turn_intent: _LastTurnIntent | None = None
        self._stop_target_turn: _StopTargetTurn | None = None
        self.uncertain_birth_intent: str | None = None
        self._uncertain_birth_project: str | None = None
        self.cached_autopilot_progress: dict[str, Any] | None = None
        self.advisory_log = AdvisoryComparisonLog()
        self.last_advisory_card: AdvisoryCard | None = None

        self._bind_initial_identities(cfg)

    @property
    def launch_allow_agent_turns(self) -> bool:
        """Immutable launch-time permission for non-TTY native agent turns."""
        return self._launch_allow_agent_turns

    def _require_project_consistent(self, candidate_project: str | None, *, label: str) -> None:
        if not candidate_project:
            return
        if self.project is None:
            self.project = candidate_project
            return
        if self.project != candidate_project:
            raise ValueError(
                f"Cross-project mismatch: terminal is bound to project {self.project!r}, "
                f"but {label} belongs to project {candidate_project!r}"
            )

    def _bind_initial_identities(self, cfg: TuiLaunchConfig) -> None:
        if cfg.run_id:
            run = autopilot_engine.inspect_run(self.state, cfg.run_id)
            self._require_project_consistent(str(run.get("project") or ""), label=f"run {cfg.run_id!r}")
            self.active_run_id = str(run["run_id"])

        if cfg.supervisor_session:
            sup = autopilot_supervisor.load_session(self.state, cfg.supervisor_session)
            self._require_project_consistent(
                str(sup["project"]) if sup.get("project") else None,
                label=f"supervisor session {cfg.supervisor_session!r}",
            )
            self.supervisor_session_id = str(sup["session_id"])
            sup_run = sup.get("active_run_id")
            if isinstance(sup_run, str) and sup_run:
                if self.active_run_id is None:
                    run = autopilot_engine.inspect_run(self.state, sup_run)
                    self._require_project_consistent(str(run.get("project") or ""), label=f"run {sup_run!r}")
                    self.active_run_id = str(run["run_id"])
                elif self.active_run_id != sup_run:
                    raise ValueError(
                        f"Conflicting run bindings: --run {self.active_run_id!r} vs "
                        f"supervisor session {self.supervisor_session_id!r} active_run_id {sup_run!r}"
                    )

        if cfg.native_session:
            if not self.project:
                raise ValueError(
                    f"Cannot attach native session {cfg.native_session!r} without a project; pass --project <id>"
                )
            info = session_records.inspect_session(
                self.state, self.project, cfg.native_session, verify_executable=False,
            )
            self._require_project_consistent(
                str(info.get("project") or ""), label=f"native session {cfg.native_session!r}",
            )
            self.native_session_id = str(info["id"])
            self.native_session_info = info
            self.agent_role = str(info.get("role") or self.agent_role or "") or None
            latest_run = info.get("latest_run")
            if isinstance(latest_run, str) and latest_run and self.project:
                self._stop_target_turn = _StopTargetTurn(
                    project_id=self.project,
                    session_id=self.native_session_id,
                    run_id=latest_run,
                    stop_intent_id=f"tui-stop-{uuid.uuid4().hex[:12]}",
                )

    def refresh_native_session_info(self, *, verify_executable: bool = False) -> dict[str, Any] | None:
        if not self.project or not self.native_session_id:
            self.native_session_info = None
            return None
        info = session_records.inspect_session(
            self.state, self.project, self.native_session_id, verify_executable=verify_executable,
        )
        self.native_session_info = info
        return info

    def autopilot_progress_snapshot(self, *, events_limit: int = 10) -> dict[str, Any] | None:
        """Return live Autopilot progress snapshot backed by engine.project_session_next."""
        snap = _tui_progress.build_autopilot_progress_snapshot(
            self.state, self.active_run_id, events_limit=events_limit,
        )
        self.cached_autopilot_progress = snap
        return snap

    def hud_line(self, *, snapshot: dict[str, Any] | None | EllipsisType = ...) -> str:
        """Return one-line Obsidian header / bottom-toolbar HUD summary."""
        glyph = GLYPH_INLINE_UNICODE if self.color else GLYPH_INLINE_ASCII
        proj = self.project or "no-project"
        native_tag = (
            f"native={self.native_session_id[:12]}"
            if self.native_session_id
            else (f"role={self.agent_role}" if self.agent_role and self.allow_agent_turns else "native=none")
        )
        turns_tag = "turns=on" if self.allow_agent_turns else "turns=off"
        base = f"{glyph} {BRAND_NAME} v{__version__} | project={proj} | {native_tag} ({turns_tag})"
        if snapshot is ...:
            snapshot = self.autopilot_progress_snapshot(events_limit=8)
        badge = _tui_progress.format_autopilot_hud_badge(snapshot)
        return f"{base} | {badge}" if badge else base

    def begin_foreground_command(self, raw: str) -> None:
        """Register foreground operation synchronously before scheduling worker execution."""
        parsed = parse_input_line(raw)
        op_kind = "none"
        op_run_id: str | None = None
        if parsed.kind == "shell":
            self.shell_stop.clear()
            op_kind = "shell"
        elif parsed.kind == "prompt":
            op_kind = "pending_turn"
        elif parsed.kind == "command":
            with suppress(CommandCompletionError):
                resolved = resolve_command_token(parsed.command, SLASH_COMMAND_TARGETS, context="Ergora terminal")
                if SLASH_COMMAND_TARGETS[resolved][0] == "/autopilot":
                    try:
                        tokens = shlex.split(parsed.args) if parsed.args.strip() else []
                    except ValueError:
                        tokens = []
                    if tokens and tokens[0].lower() == "advance" and self.active_run_id:
                        op_kind = "autopilot_advance"
                        op_run_id = self.active_run_id
        if op_kind != "none":
            with self._op_lock:
                self._next_op_id += 1
                self._active_op = _ForegroundOp(op_id=self._next_op_id, kind=op_kind, run_id=op_run_id)

    def finish_foreground_command(self) -> None:
        """Ensure foreground operation tracking is reset after worker completion."""
        with self._op_lock:
            self._active_op = _ForegroundOp()

    def request_foreground_interrupt(self) -> str:
        """Interrupt active foreground operation independently of !shell."""
        with self._op_lock:
            op = self._active_op
            if op.kind == "none":
                return "No foreground operation active."
            op.cancel_requested = True
            kind = op.kind
            if kind == "shell":
                self.shell_stop.set()
                return "Interrupting local !shell command."
            project_id = op.project_id
            session_id = op.session_id
            run_id = op.run_id
            stop_intent = op.stop_intent_id
        if kind == "autopilot_advance" and run_id:
            try:
                stopped = autopilot_engine.stop_run(self.state, run_id, reason="interrupted from terminal")
            except (OSError, ValueError) as error:
                return f"Cancellation latched for Autopilot advance on {run_id[:12]} ({error})."
            with self._op_lock:
                if self._active_op.kind == "autopilot_advance" and self._active_op.run_id == run_id:
                    self._active_op.stop_sent = True
            return f"Autopilot STOP recorded for run {run_id} (status={stopped['status']})."
        if kind == "pending_turn":
            return "Cancellation latched for pending native turn (will abort before dispatch)."
        if project_id and session_id and run_id and stop_intent:
            try:
                session_dispatch.stop_session(
                    self.state, project_id, session_id, run_id, intent_id=stop_intent,
                )
            except (OSError, ValueError):
                return f"Cancellation latched for native turn {run_id[:12]} (waiting for birth/cleanup)."
            with self._op_lock:
                if self._active_op.run_id == run_id:
                    self._active_op.stop_sent = True
            return f"Stop sent for native turn {run_id[:12]} (intent={stop_intent}); awaiting cleanup."
        return "Cancellation latched for active native turn."

    @staticmethod
    def _format_binding(binding: dict[str, Any]) -> str:
        parts = [str(binding.get("tool", "?"))]
        if binding.get("model"):
            parts.append(str(binding["model"]))
        effort = binding.get("reasoning_effort") or binding.get("effort")
        if effort:
            parts.append(f"effort={effort}")
        return " / ".join(parts)

    @staticmethod
    def _format_native_session_lines(info: dict[str, Any]) -> list[str]:
        raw_binding = info.get("binding")
        binding: dict[str, Any] = raw_binding if isinstance(raw_binding, dict) else {}
        lines = [
            f"Native Session : {info.get('id')}",
            f"  Project      : {info.get('project')} ({info.get('repo')})",
            f"  Role         : {info.get('role')} | binding={TuiSession._format_binding(binding)}",
            f"  Sandbox      : {info.get('sandbox')}",
            f"  Latest Run   : {info.get('latest_run')} (status={info.get('status')})",
            f"  Can Continue : {info.get('can_continue')}",
        ]
        if info.get("reason"):
            lines.append(f"  Reason       : {info['reason']}")
        return lines

    def _format_turn_cleanup(self, run_doc: dict[str, Any]) -> str:
        stopped = run_doc.get("execution_stopped")
        status = run_doc.get("status", "unknown")
        if stopped is True:
            return f"cleanup=confirmed (status={status})"
        return f"cleanup=UNCERTAIN (execution_stopped={stopped!r}, status={status}); inspect /session receipt"

    def _build_birth_run_doc(self, project_id: str, born: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        """Load the original birth turn strictly by its birth ID (never substituting latest_run)."""
        sid = str(born.get("id") or "")
        if not sid:
            return None, "birth session record lacks original run ID"
        try:
            detail = session_records.inspect_session(
                self.state, project_id, sid, after=0, limit=1, verify_executable=False,
            )
        except Exception as error:
            return None, f"verified output unavailable ({error})"
        turns = detail.get("turns") or []
        if turns and isinstance(turns[0], dict) and str(turns[0].get("id") or "") == sid:
            return turns[0], None
        return None, "verified output unavailable (original birth turn not found)"

    def _recover_turn_after_error(
        self,
        *,
        project_id: str,
        session_id: str,
        parent_run_id: str | None,
        intent_id: str,
        error: Exception,
        start_generation: int,
    ) -> CommandResult:
        if parent_run_id is not None:
            try:
                receipt = continuations.continuation_receipt(
                    self.state, project_id, session_id, parent_run_id, intent_id,
                )
            except (OSError, ValueError) as rec_err:
                return CommandResult(
                    output=f"Native turn error ({error}); receipt check also failed: {rec_err}",
                    status="error",
                )
            run_doc = receipt.get("run") if isinstance(receipt.get("run"), dict) else None
            if run_doc is not None:
                output = self._render_native_turn_output(run_doc, recovered=True)
                return CommandResult(
                    output=output,
                    status="ok" if run_doc.get("status") == "succeeded" else "error",
                    data={"native_run": run_doc, "continuation_receipt": receipt},
                )
            return CommandResult(
                output=(
                    f"Native turn lost reply ({error}). Original intent={intent_id} "
                    f"dispatch={receipt.get('dispatch')} native_start={receipt.get('native_start', {}).get('status')}. "
                    "Do not resend blindly; inspect with `/session receipt`."
                ),
                status="error",
                data={"continuation_receipt": receipt},
            )
        if isinstance(error, session_records.SessionRejected):
            if self.uncertain_birth_intent == intent_id:
                self.uncertain_birth_intent = None
                self._uncertain_birth_project = None
            return CommandResult(output=f"Native session birth rejected before launch: {error}", status="error")
        # Arm uncertainty BEFORE querying storage so any DB/IO exception leaves the guard active.
        self.uncertain_birth_intent = intent_id
        self._uncertain_birth_project = project_id
        try:
            found = session_records.sessions(self.state, project_id, after=0, limit=5, intent_id=intent_id)
            items = found.get("sessions", []) if isinstance(found, dict) else []
        except Exception as lookup_err:
            return CommandResult(
                output=(
                    f"Native session birth outcome UNCERTAIN ({error}); birth lookup also failed ({lookup_err}). "
                    f"Original intent={intent_id}. Reconcile with `/session receipt` or start fresh explicitly with `/session start <role> --fresh`."
                ),
                status="error",
                data={"uncertain_birth_intent": intent_id},
            )
        if items:
            born = items[0]
            self.uncertain_birth_intent = None
            self._uncertain_birth_project = None
            latest_run = born.get("latest_run")
            with self._op_lock:
                if self._binding_generation == start_generation:
                    self.native_session_id = str(born["id"])
                    self.native_session_info = born
                    if isinstance(latest_run, str) and latest_run:
                        self._stop_target_turn = _StopTargetTurn(
                            project_id=project_id,
                            session_id=self.native_session_id,
                            run_id=latest_run,
                            stop_intent_id=f"tui-stop-{uuid.uuid4().hex[:12]}",
                        )
            birth_run_doc, birth_err = self._build_birth_run_doc(project_id, born)
            if birth_run_doc is not None:
                rendered = self._render_native_turn_output(birth_run_doc, recovered=True)
                return CommandResult(
                    output=rendered,
                    status="ok" if birth_run_doc.get("status") == "succeeded" else "error",
                    data={"native_session": born, "native_run": birth_run_doc},
                )
            return CommandResult(
                output=f"[recovered via original intent] Native birth {str(born.get('id', '?'))[:12]}: {birth_err}.",
                status="error",
                data={"native_session": born},
            )
        return CommandResult(
            output=(
                f"Native session birth outcome UNCERTAIN ({error}); no session observed yet for intent={intent_id}. "
                "Do not resend blindly; inspect with `/session receipt` or start fresh explicitly with `/session start <role> --fresh`."
            ),
            status="error",
            data={"uncertain_birth_intent": intent_id},
        )

    def _render_native_turn_output(self, run_doc: dict[str, Any], *, recovered: bool = False) -> str:
        prefix = "[recovered via original intent] " if recovered else ""
        status = str(run_doc.get("status") or "unknown")
        run_id = str(run_doc.get("id") or "?")
        project_id = str(run_doc.get("project") or self.project or "")
        session_id = str((run_doc.get("session") or {}).get("id") or self.native_session_id or "?")
        cleanup = self._format_turn_cleanup(run_doc)
        body = ""
        artifact_reason = ""
        stderr_excerpt = ""
        if project_id and run_id and run_id != "?":
            try:
                inspected = run_inspection.output(self.state, project_id, run_id)
                result_info = inspected.get("result") if isinstance(inspected, dict) else None
                if isinstance(result_info, dict):
                    if result_info.get("available") and isinstance(result_info.get("text"), str):
                        body = result_info["text"].strip()
                    elif isinstance(result_info.get("reason"), str) and result_info["reason"].strip():
                        artifact_reason = result_info["reason"].strip()
                streams = inspected.get("streams") if isinstance(inspected, dict) else None
                if isinstance(streams, dict):
                    stderr_info = streams.get("stderr")
                    if isinstance(stderr_info, dict) and stderr_info.get("available") and isinstance(stderr_info.get("text"), str):
                        stderr_excerpt = stderr_info["text"].strip()
            except Exception as error:
                artifact_reason = f"verified output unavailable ({error})"
        err = str(run_doc.get("error") or "").strip()
        lines = [f"{prefix}Native turn {run_id[:12]} (session={session_id[:12]}, {cleanup}):"]
        if body:
            lines.append(truncate_output(body))
        if err:
            lines.append(f"Error: {err}")
        elif not body:
            detail = f"; {artifact_reason}" if artifact_reason else ""
            lines.append(f"(no verified text output; status={status}{detail})")
        if status != "succeeded" and stderr_excerpt and stderr_excerpt != err:
            lines.append(f"Stderr: {truncate_output(stderr_excerpt)}")
        return "\n".join(lines)

    def _execute_native_turn(self, prompt: str) -> CommandResult:
        if not self.allow_agent_turns or (not self.interactive and not self._launch_allow_agent_turns):
            return CommandResult(
                output=(
                    "Plain prompts are disabled by default (no silent backend send). "
                    "Use slash commands (`/help`), or launch with `--enable-turns`."
                ),
                status="error",
            )
        if not self.project:
            return CommandResult(
                output="No project bound; launch with `--project <id>` before sending a native agent turn.",
                status="error",
            )

        with self._op_lock:
            start_generation = self._binding_generation
            if self._active_op.kind == "none":
                self._next_op_id += 1
                self._active_op = _ForegroundOp(op_id=self._next_op_id, kind="pending_turn")
            elif self._active_op.kind == "pending_turn" and self._active_op.cancel_requested:
                self._active_op = _ForegroundOp()
                return CommandResult(output="Native turn cancelled before dispatch.", status="cancelled")
            turn_op_id = self._active_op.op_id

        setup_ok = False
        try:
            native_sid = self.native_session_id
            role = self.agent_role
            is_continuation = native_sid is not None
            if is_continuation:
                try:
                    info = session_records.inspect_session(
                        self.state, self.project, native_sid, verify_executable=False,
                    )
                except (OSError, ValueError) as error:
                    return CommandResult(output=f"Cannot inspect attached native session: {error}", status="error")
                self.native_session_info = info
                if info.get("project") != self.project:
                    return CommandResult(output="Attached native session belongs to a different project.", status="error")
                if not info.get("can_continue"):
                    return CommandResult(
                        output=f"Cannot continue native session {native_sid}: {info.get('reason')}",
                        status="error",
                    )
                parent_run_id = str(info["latest_run"])
                session_id = native_sid
                intent_id = f"tui-turn-{uuid.uuid4().hex[:12]}"
                turn_run_id = continuations.continuation_run_id(session_id, intent_id)
            else:
                if self.uncertain_birth_intent is not None:
                    return CommandResult(
                        output=(
                            f"Previous native session birth intent {self.uncertain_birth_intent} has uncertain outcome; "
                            "inspect with `/session receipt` or start fresh explicitly with `/session start <role> --fresh`."
                        ),
                        status="error",
                    )
                if not role:
                    return CommandResult(
                        output="No native session or role attached. Run `/session attach <id>` or `/session start <role>` first.",
                        status="error",
                    )
                parent_run_id = None
                intent_id = f"tui-birth-{uuid.uuid4().hex[:12]}"
                session_id = _birth_session_id(self.project, intent_id)
                turn_run_id = session_id

            try:
                project_doc = self.state.project(self.project)
                expected_revision = int(project_doc["revision"])
            except (OSError, ValueError) as error:
                return CommandResult(output=f"Cannot read project revision: {error}", status="error")

            stop_intent_id = f"tui-stop-{uuid.uuid4().hex[:12]}"
            with self._op_lock:
                if self._active_op.cancel_requested or self._binding_generation != start_generation:
                    self._active_op = _ForegroundOp()
                    return CommandResult(output="Native turn cancelled before dispatch.", status="cancelled")
                self._active_op = _ForegroundOp(
                    op_id=turn_op_id,
                    kind="native_turn",
                    cancel_requested=False,
                    stop_sent=False,
                    project_id=self.project,
                    session_id=session_id,
                    run_id=turn_run_id,
                    parent_run_id=parent_run_id,
                    intent_id=intent_id,
                    stop_intent_id=stop_intent_id,
                )
            setup_ok = True
        finally:
            if not setup_ok:
                with self._op_lock:
                    self._active_op = _ForegroundOp()

        self.last_turn_intent = _LastTurnIntent(
            project_id=self.project,
            session_id=session_id,
            parent_run_id=parent_run_id,
            intent_id=intent_id,
            run_id=turn_run_id,
            stop_intent_id=stop_intent_id,
        )
        with self._op_lock:
            if self._binding_generation == start_generation:
                self._stop_target_turn = _StopTargetTurn(
                    project_id=self.project,
                    session_id=session_id,
                    run_id=turn_run_id,
                    stop_intent_id=stop_intent_id,
                )
        if not is_continuation:
            self.uncertain_birth_intent = intent_id
            self._uncertain_birth_project = self.project
        done_event = threading.Event()

        def _deliver_latched_cancel() -> None:
            while not done_event.wait(0.05):
                with self._op_lock:
                    should_stop = self._active_op.cancel_requested and not self._active_op.stop_sent
                if not should_stop:
                    continue
                try:
                    session_dispatch.stop_session(
                        self.state, self.project or "", session_id, turn_run_id, intent_id=stop_intent_id,
                    )
                except (OSError, ValueError):
                    continue
                with self._op_lock:
                    if self._active_op.run_id == turn_run_id:
                        self._active_op.stop_sent = True

        watcher = threading.Thread(target=_deliver_latched_cancel, daemon=True)
        watcher.start()

        try:
            if is_continuation and parent_run_id is not None:
                run_doc = session_dispatch.continue_session(
                    self.state,
                    self.project,
                    session_id,
                    parent_run_id,
                    prompt,
                    expected_revision=expected_revision,
                    intent_id=intent_id,
                    timeout=self.turn_timeout,
                )
            else:
                if role is None:
                    return CommandResult(output="No native role attached.", status="error")
                run_doc = agent_runs.run_agent(
                    self.state,
                    self.project,
                    role,
                    prompt,
                    timeout=self.turn_timeout,
                    session_intent=intent_id,
                    expected_revision=expected_revision,
                )
        except Exception as error:
            return self._recover_turn_after_error(
                project_id=self.project,
                session_id=session_id,
                parent_run_id=parent_run_id,
                intent_id=intent_id,
                error=error,
                start_generation=start_generation,
            )
        finally:
            done_event.set()
            watcher.join(timeout=0.5)
            with self._op_lock:
                was_cancelled = self._active_op.cancel_requested
                already_sent = self._active_op.stop_sent
                self._active_op = _ForegroundOp()
            if was_cancelled and not already_sent:
                with suppress(OSError, ValueError):
                    session_dispatch.stop_session(
                        self.state, self.project, session_id, turn_run_id, intent_id=stop_intent_id,
                    )

        recorded_sid = (run_doc.get("session") or {}).get("id")
        if isinstance(recorded_sid, str) and recorded_sid:
            if self.uncertain_birth_intent == intent_id:
                self.uncertain_birth_intent = None
                self._uncertain_birth_project = None
            with self._op_lock:
                still_bound = self._binding_generation == start_generation
                if still_bound:
                    self.native_session_id = recorded_sid
            if still_bound:
                with suppress(OSError, ValueError):
                    self.refresh_native_session_info(verify_executable=False)

        if run_doc.get("status") == "unknown" and parent_run_id is not None:
            with suppress(OSError, ValueError):
                receipt = continuations.continuation_receipt(
                    self.state, self.project, session_id, parent_run_id, intent_id,
                )
                if isinstance(receipt.get("run"), dict):
                    run_doc = receipt["run"]

        rendered = self._render_native_turn_output(run_doc)
        status = "ok" if run_doc.get("status") == "succeeded" else ("cancelled" if was_cancelled else "error")
        return CommandResult(output=rendered, status=status, data={"native_run": run_doc})

    # ── Slash command handlers ──────────────────────────────────────────────────

    def _cmd_status(self, _args: str) -> CommandResult:
        items = projects.list_projects(self.state)
        snapshot = self.autopilot_progress_snapshot(events_limit=5)
        lines = [
            self.hud_line(snapshot=snapshot),
            f"  State root         : {self.state.root}",
            f"  Projects           : {len(items)}",
            f"  Native session     : {self.native_session_id or '(none)'}",
            f"  Supervisor session : {self.supervisor_session_id or '(none)'}",
            f"  Bound Autopilot run: {self.active_run_id or '(none)'}",
            f"  Inline !shell      : {'enabled' if self.allow_shell else 'preview-only (--allow-shell)'}",
        ]
        if self.native_session_id:
            try:
                info = self.refresh_native_session_info(verify_executable=False)
                if info is not None:
                    lines.append("")
                    lines.extend(self._format_native_session_lines(info))
            except (OSError, ValueError) as error:
                lines.append(f"  Native error       : {error}")
        card: AdvisoryCard | None = None
        if snapshot is not None and isinstance(snapshot.get("projection"), dict):
            lines.append("")
            lines.append(_tui_progress.format_autopilot_panel_text(snapshot, events_limit=5))
            card = build_advisory_card(snapshot["projection"])
            if card is not None:
                rendered_card = format_advisory_card(card)
                self.advisory_log.mark_shown(card)
                self.last_advisory_card = card
                lines.append("")
                lines.append(rendered_card)
        return CommandResult(
            output="\n".join(lines),
            data={
                "project": self.project,
                "native_session": self.native_session_info,
                "supervisor_session_id": self.supervisor_session_id,
                "active_run_id": self.active_run_id,
                "autopilot_progress": snapshot,
                "advisory_card": card.to_dict() if card else None,
            },
        )

    def _cmd_autopilot(self, args: str) -> CommandResult:
        try:
            tokens = shlex.split(args) if args.strip() else ["status"]
        except ValueError as error:
            return CommandResult(output=f"Invalid /autopilot syntax: {error}", status="error")
        sub = tokens[0].lower()
        rest = tokens[1:]

        if sub == "attach":
            if len(rest) != 1:
                return CommandResult(output="Usage: /autopilot attach <run_id>", status="error")
            try:
                run = autopilot_engine.inspect_run(self.state, rest[0])
                run_project = str(run.get("project") or "")
                if self.project is not None and run_project and self.project != run_project:
                    raise ValueError(
                        f"Cross-project mismatch: terminal is bound to project {self.project!r}, "
                        f"but run {rest[0]!r} belongs to project {run_project!r}"
                    )
                target_run_id = str(run["run_id"])
                if self.supervisor_session_id:
                    autopilot_supervisor.bind_run(self.state, self.supervisor_session_id, target_run_id)
            except (OSError, ValueError) as error:
                return CommandResult(output=str(error), status="error")
            with self._op_lock:
                if self.project is None and run_project:
                    self.project = run_project
                self.active_run_id = target_run_id
            self.last_advisory_card = None
            snapshot = self.autopilot_progress_snapshot(events_limit=8)
            return CommandResult(
                output=f"Attached Autopilot run {self.active_run_id}.\n\n{_tui_progress.format_autopilot_panel_text(snapshot, events_limit=8)}",
                data={"active_run_id": self.active_run_id, "autopilot_progress": snapshot},
            )

        if sub == "detach":
            with self._op_lock:
                prev = self.active_run_id
                self.active_run_id = None
            self.cached_autopilot_progress = None
            self.last_advisory_card = None
            return CommandResult(
                output=f"Detached Autopilot run {prev}." if prev else "No Autopilot run was attached.",
                data={"autopilot_progress": None},
            )

        if not self.active_run_id:
            return CommandResult(
                output="No Autopilot run attached. Run `/autopilot attach <run_id>` or launch with `--run <run_id>`.",
                status="error",
            )
        run_id = self.active_run_id

        if sub in ("status", "panel", "progress"):
            snapshot = self.autopilot_progress_snapshot(events_limit=12)
            if snapshot is None or "error" in snapshot:
                return CommandResult(
                    output=_tui_progress.format_autopilot_panel_text(snapshot, events_limit=12),
                    status="error",
                    data={"autopilot_progress": snapshot},
                )
            handoff_summary = autopilot_supervisor.summarize_run_handoffs(self.state, run_id)
            out = (
                f"{_tui_progress.format_autopilot_panel_text(snapshot, events_limit=12)}\n"
                f"{autopilot_supervisor.format_handoff_summary(handoff_summary)}"
            )
            return CommandResult(
                output=out,
                data={"autopilot_progress": snapshot, "handoff_summary": handoff_summary},
            )

        if sub == "events":
            limit = 20
            if rest:
                try:
                    limit = max(1, min(200, int(rest[0])))
                except ValueError:
                    return CommandResult(output="Usage: /autopilot events [limit]", status="error")
            try:
                page = autopilot_engine.read_run_events(self.state, run_id, after_seq=0, limit=limit)
            except (OSError, ValueError) as error:
                return CommandResult(output=str(error), status="error")
            lines = [f"Run {run_id} events ({len(page['events'])}/{page['total_events']}):"]
            lines.extend(f"  {autopilot_engine.format_event_line(ev)}" for ev in page["events"])
            return CommandResult(output="\n".join(lines), data={"events": page["events"]})

        if sub == "advance":
            with self._op_lock:
                if self._active_op.kind == "autopilot_advance" and self._active_op.cancel_requested:
                    self._active_op = _ForegroundOp()
                    return CommandResult(output=f"Autopilot advance on {run_id} cancelled before start.", status="cancelled")
                self._active_op = _ForegroundOp(kind="autopilot_advance", run_id=run_id)
            try:
                run = autopilot_engine.advance_run(self.state, run_id)
            except (OSError, ValueError) as error:
                return CommandResult(output=str(error), status="error")
            finally:
                with self._op_lock:
                    if self._active_op.kind == "autopilot_advance":
                        self._active_op = _ForegroundOp()
            snapshot = self.autopilot_progress_snapshot(events_limit=10)
            return CommandResult(
                output=_tui_progress.format_autopilot_panel_text(snapshot, events_limit=10),
                data={"run": run, "autopilot_progress": snapshot},
            )

        if sub == "pause":
            try:
                run = autopilot_engine.pause_run(self.state, run_id)
            except (OSError, ValueError) as error:
                return CommandResult(output=str(error), status="error")
            snapshot = self.autopilot_progress_snapshot(events_limit=8)
            return CommandResult(
                output=f"Pause checkpoint requested on {run_id}.\n\n{_tui_progress.format_autopilot_panel_text(snapshot, events_limit=8)}",
                data={"run": run, "autopilot_progress": snapshot},
            )

        if sub == "checkpoint":
            if len(rest) < 2 or rest[1] not in ("human", "auto"):
                return CommandResult(
                    output="Usage: /autopilot checkpoint <node> <human|auto> [before|after|both] [decision_id]",
                    status="error",
                )
            node_name, mode = rest[0], rest[1]
            when: str | None = None
            decision_id: str | None = None
            for tok in rest[2:]:
                if tok in ("before", "after", "both") and when is None:
                    when = tok
                elif decision_id is None:
                    decision_id = tok
                else:
                    return CommandResult(
                        output="Usage: /autopilot checkpoint <node> <human|auto> [before|after|both] [decision_id]",
                        status="error",
                    )
            try:
                run = autopilot_engine.set_checkpoint(
                    self.state,
                    run_id,
                    node_name,
                    mode=mode,
                    options=autopilot_engine.CheckpointOptions(when=when, expected_decision_id=decision_id),
                )
            except (OSError, ValueError) as error:
                return CommandResult(output=str(error), status="error")
            snapshot = self.autopilot_progress_snapshot(events_limit=8)
            latest = run["checkpoint_changes"][-1]
            return CommandResult(
                output=(
                    f"Checkpoint updated on {latest['node']} -> mode={latest['updated']['mode']} "
                    f"when={latest['updated']['when']} ({latest['applies_to']}).\n\n"
                    f"{_tui_progress.format_autopilot_panel_text(snapshot, events_limit=8)}"
                ),
                data={"run": run, "autopilot_progress": snapshot},
            )

        if sub == "note":
            note_text = " ".join(rest).strip()
            if not note_text:
                return CommandResult(output="Usage: /autopilot note <text>", status="error")
            try:
                run = autopilot_engine.append_note(self.state, run_id, note_text)
            except (OSError, ValueError) as error:
                return CommandResult(output=str(error), status="error")
            return CommandResult(
                output=f"Recorded operator note on run {run_id} (round {run['round']}, total notes={len(run['feedback_notes'])}).",
                data={"run": run},
            )

        if sub == "decide":
            if len(rest) < 2:
                return CommandResult(
                    output="Usage: /autopilot decide <action> <decision_id> [note]",
                    status="error",
                )
            action = rest[0].lower()
            decision_id = rest[1]
            note = " ".join(rest[2:]).strip() or None
            if action not in autopilot_engine.DECISION_ACTIONS:
                return CommandResult(
                    output=f"Unknown decision action {action!r}. Allowed: {', '.join(autopilot_engine.DECISION_ACTIONS)}",
                    status="error",
                )
            try:
                run = autopilot_engine.decide_run(
                    self.state,
                    run_id,
                    action,
                    autopilot_engine.DecisionOptions(
                        note=note,
                        expected_decision_id=decision_id,
                        require_pending=True,
                        auto_advance=False,
                    ),
                )
            except (OSError, ValueError) as error:
                return CommandResult(output=str(error), status="error")
            if (
                self.last_advisory_card is not None
                and self.last_advisory_card.run_id == run_id
                and self.last_advisory_card.decision_id == decision_id
            ):
                self.advisory_log.record_choice(self.last_advisory_card, action, note=note)
            snapshot = self.autopilot_progress_snapshot(events_limit=8)
            return CommandResult(
                output=_tui_progress.format_autopilot_panel_text(snapshot, events_limit=8),
                data={"run": run, "autopilot_progress": snapshot},
            )

        if sub == "stop":
            reason = " ".join(rest).strip() or None
            return self._stop_autopilot_run(reason)

        return CommandResult(
            output=(
                "Usage: /autopilot <status|attach <run_id>|detach|advance|pause|"
                "checkpoint <node> <human|auto> [when] [decision_id]|"
                "decide <action> <decision_id> [note]|note <text>|stop [reason]|events [limit]>"
            ),
            status="error",
        )

    def _cmd_card(self, args: str) -> CommandResult:
        try:
            tokens = shlex.split(args) if args.strip() else ["show"]
        except ValueError as error:
            return CommandResult(output=f"Invalid /card syntax: {error}", status="error")
        sub = tokens[0].lower()
        rest = tokens[1:]

        if sub == "history":
            return CommandResult(
                output=self.advisory_log.format_history(),
                data={"comparisons": self.advisory_log.records},
            )

        if not self.active_run_id:
            return CommandResult(
                output="No Autopilot run attached for advisory preparation card. Run `/autopilot attach <run_id>` first.",
                status="error",
            )
        run_id = self.active_run_id

        if sub == "show":
            try:
                projection = autopilot_engine.project_session_next(self.state, run_id)
            except (OSError, ValueError) as error:
                return CommandResult(output=str(error), status="error")
            card = build_advisory_card(projection)
            if card is None:
                return CommandResult(output=f"No advisory card available for run {run_id}.")
            rendered_card = format_advisory_card(card)
            changed = self.advisory_log.mark_shown(card)
            self.last_advisory_card = card
            suffix = "" if changed else "\n(deduplicated: unchanged card since last display)"
            return CommandResult(
                output=rendered_card + suffix,
                data={"advisory_card": card.to_dict(), "deduplicated": not changed},
            )

        if sub == "decline":
            target_card = (
                self.last_advisory_card
                if self.last_advisory_card is not None and self.last_advisory_card.run_id == run_id
                else None
            )
            if target_card is None:
                try:
                    projection = autopilot_engine.project_session_next(self.state, run_id)
                except (OSError, ValueError) as error:
                    return CommandResult(output=str(error), status="error")
                target_card = build_advisory_card(projection)
            self.last_advisory_card = None
            if target_card is None:
                return CommandResult(output="No active advisory card to decline.", status="error")
            reason = " ".join(rest).strip() or None
            entry = self.advisory_log.record_choice(target_card, "decline", note=reason)
            return CommandResult(
                output=f"Declined advisory proposal ({target_card.proposed_action}) locally; no engine state changed.",
                data={"comparison": entry},
            )

        if sub == "confirm":
            if self.last_advisory_card is None or self.last_advisory_card.run_id != run_id:
                return CommandResult(
                    output="Inspect the current card with `/card show` before confirming.",
                    status="error",
                )
            shown = self.last_advisory_card
            try:
                fresh_projection = autopilot_engine.project_session_next(self.state, run_id)
            except (OSError, ValueError) as error:
                return CommandResult(output=f"Could not refresh card before confirmation: {error}", status="error")
            fresh = build_advisory_card(fresh_projection)
            if fresh is None or fresh.card_digest != shown.card_digest:
                self.last_advisory_card = None
                return CommandResult(
                    output="Advisory card changed since last display; re-inspect with `/card show` before confirming.",
                    status="error",
                    data={"advisory_card": fresh.to_dict() if fresh else None, "stale": True},
                )
            if fresh.dispatch_suppressed:
                return CommandResult(
                    output=f"Advisory dispatch is suppressed: {fresh.suppression_reason}",
                    status="error",
                    data={"advisory_card": fresh.to_dict()},
                )
            action = fresh.proposed_action
            if action in fresh.input_required_actions:
                flags = ", ".join(fresh.input_required_actions[action].get("required_flags") or ())
                return CommandResult(
                    output=f"Cannot confirm incomplete action {action!r}; missing required input: {flags}",
                    status="error",
                )
            note = " ".join(rest).strip() or None
            try:
                if action == "advance":
                    updated = autopilot_engine.advance_run(
                        self.state, run_id, expected_epoch=fresh.fencing_epoch,
                    )
                elif action in ("approve", "abort", "retry"):
                    if not fresh.decision_id:
                        return CommandResult(output="Pending card lacks decision_id; cannot submit.", status="error")
                    updated = autopilot_engine.decide_run(
                        self.state,
                        run_id,
                        action,
                        autopilot_engine.DecisionOptions(
                            note=note,
                            expected_decision_id=fresh.decision_id,
                            expected_epoch=fresh.fencing_epoch,
                            require_pending=True,
                            auto_advance=False,
                        ),
                    )
                else:
                    return CommandResult(
                        output=f"Proposal {action!r} is inspection-only and not dispatchable via /card confirm.",
                        status="error",
                    )
            except (OSError, ValueError) as error:
                self.last_advisory_card = None
                return CommandResult(output=str(error), status="error")
            self.last_advisory_card = None
            comparison = self.advisory_log.record_choice(fresh, action, note=note)
            snapshot = self.autopilot_progress_snapshot(events_limit=8)
            return CommandResult(
                output=(
                    f"Confirmed advisory action '{action}' on run {run_id}.\n\n"
                    f"{_tui_progress.format_autopilot_panel_text(snapshot, events_limit=8)}"
                ),
                data={"run": updated, "comparison": comparison, "autopilot_progress": snapshot},
            )

        return CommandResult(output="Usage: /card [show|confirm [note]|decline [reason]|history]", status="error")

    def _cmd_session(self, args: str) -> CommandResult:
        try:
            tokens = shlex.split(args) if args.strip() else ["inspect"]
        except ValueError as error:
            return CommandResult(output=f"Invalid /session syntax: {error}", status="error")
        sub = tokens[0].lower()
        rest = tokens[1:]

        if sub == "list":
            if not self.project:
                return CommandResult(output="Select a project (`--project <id>`) to list native sessions.", status="error")
            try:
                payload = session_records.sessions(self.state, self.project, after=0, limit=10)
            except (OSError, ValueError) as error:
                return CommandResult(output=f"Could not list native sessions: {error}", status="error")
            items = payload.get("sessions", []) if isinstance(payload, dict) else []
            if not items:
                return CommandResult(output=f"No recorded native sessions for project {self.project!r}.")
            lines = [f"Native sessions for {self.project}:"]
            for item in items:
                lines.append(
                    f"  - {item.get('id', '?')} role={item.get('role', '?')} "
                    f"status={item.get('status', '?')} can_continue={item.get('can_continue')}"
                )
            return CommandResult(output="\n".join(lines), data={"sessions": items})

        if sub == "inspect":
            target_id = rest[0] if rest else self.native_session_id
            if not target_id:
                return CommandResult(output="No native session attached. Run `/session list` or `/session attach <id>`.")
            if not self.project:
                return CommandResult(output="No project bound; cannot inspect native session.", status="error")
            try:
                info = session_records.inspect_session(self.state, self.project, target_id, verify_executable=False)
            except (OSError, ValueError) as error:
                return CommandResult(output=str(error), status="error")
            return CommandResult(output="\n".join(self._format_native_session_lines(info)), data={"native_session": info})

        if sub == "attach":
            if not rest:
                return CommandResult(output="Usage: /session attach <session_id> [--enable-turns]", status="error")
            if not self.project:
                return CommandResult(output="Select a project (`--project <id>`) before attaching a native session.", status="error")
            enable_turns = "--enable-turns" in rest[1:]
            if enable_turns and not self.interactive and not self._launch_allow_agent_turns:
                return CommandResult(
                    output="Non-TTY sessions cannot enable native turns via `/session attach --enable-turns`; launch with `--enable-turns`.",
                    status="error",
                )
            target_id = rest[0]
            try:
                info = session_records.inspect_session(self.state, self.project, target_id, verify_executable=False)
            except (OSError, ValueError) as error:
                return CommandResult(output=str(error), status="error")
            with self._op_lock:
                self._binding_generation += 1
                self.native_session_id = str(info["id"])
                self.native_session_info = info
                self.agent_role = str(info.get("role") or "") or None
                latest_run = info.get("latest_run")
                self._stop_target_turn = (
                    _StopTargetTurn(
                        project_id=self.project,
                        session_id=self.native_session_id,
                        run_id=latest_run,
                        stop_intent_id=f"tui-stop-{uuid.uuid4().hex[:12]}",
                    )
                    if isinstance(latest_run, str) and latest_run
                    else None
                )
            if enable_turns:
                self.allow_agent_turns = True
            lines = [f"Attached native session {self.native_session_id} (turns={'on' if self.allow_agent_turns else 'off'}):"]
            lines.extend(self._format_native_session_lines(info))
            return CommandResult(output="\n".join(lines), data={"native_session": info})

        if sub == "start":
            fresh = "--fresh" in rest
            role_tokens = [tok for tok in rest if tok != "--fresh"]
            if len(role_tokens) != 1:
                return CommandResult(output="Usage: /session start <role> [--fresh]", status="error")
            if not self.project:
                return CommandResult(output="Select a project (`--project <id>`) before starting a native session.", status="error")
            if not self.interactive and not self._launch_allow_agent_turns:
                return CommandResult(
                    output="Non-TTY sessions cannot enable native turns via `/session start`; launch with `--enable-turns`.",
                    status="error",
                )
            if self.uncertain_birth_intent is not None and not fresh:
                return CommandResult(
                    output=(
                        f"Previous native birth intent {self.uncertain_birth_intent} has uncertain outcome; "
                        "run `/session receipt` to reconcile or pass `/session start <role> --fresh` to start a new session explicitly."
                    ),
                    status="error",
                )
            with self._op_lock:
                self._binding_generation += 1
                self.native_session_id = None
                self.native_session_info = None
                self._stop_target_turn = None
                self.agent_role = role_tokens[0]
            if fresh:
                self.uncertain_birth_intent = None
                self._uncertain_birth_project = None
            self.allow_agent_turns = True
            return CommandResult(
                output=f"Ready to start a new native session for project={self.project} role={self.agent_role} (turns=on). Enter a prompt to dispatch one foreground turn."
            )

        if sub == "detach":
            with self._op_lock:
                self._binding_generation += 1
                prev = self.native_session_id
                self.native_session_id = None
                self.native_session_info = None
                self.agent_role = None
                self._stop_target_turn = None
            return CommandResult(output=f"Detached native session {prev}." if prev else "No native session was attached.")

        if sub == "receipt":
            explicit_intent = rest[0].strip() if rest else None
            if explicit_intent:
                lookup_project = self._uncertain_birth_project or self.project
                if not lookup_project:
                    return CommandResult(output="No project bound for birth receipt lookup.", status="error")
                return self._reconcile_birth_receipt(lookup_project, explicit_intent)
            if self.uncertain_birth_intent is not None and (
                self.last_turn_intent is None or self.last_turn_intent.intent_id != self.uncertain_birth_intent
            ):
                lookup_project = self._uncertain_birth_project or self.project
                if lookup_project:
                    return self._reconcile_birth_receipt(lookup_project, self.uncertain_birth_intent)
            if self.last_turn_intent is None:
                return CommandResult(output="No native turn dispatched in this TUI session yet.")
            last = self.last_turn_intent
            if last.parent_run_id is None:
                return self._reconcile_birth_receipt(last.project_id, last.intent_id)
            try:
                receipt = continuations.continuation_receipt(
                    self.state, last.project_id, last.session_id, last.parent_run_id, last.intent_id,
                )
            except (OSError, ValueError) as error:
                return CommandResult(output=str(error), status="error")
            run_doc = receipt.get("run") if isinstance(receipt.get("run"), dict) else None
            cleanup = self._format_turn_cleanup(run_doc) if run_doc else "no outcome yet"
            header = (
                f"Continuation Receipt (intent={last.intent_id}, run={receipt['run_id'][:12]}):\n"
                f"  Dispatch     : {receipt.get('dispatch')}\n"
                f"  Native Start : {receipt.get('native_start', {}).get('status')}\n"
                f"  Outcome      : {cleanup}"
            )
            if run_doc is not None:
                header = f"{header}\n\n{self._render_native_turn_output(run_doc, recovered=True)}"
            return CommandResult(
                output=header,
                data={"continuation_receipt": receipt, **({"native_run": run_doc} if run_doc is not None else {})},
            )

        return CommandResult(
            output="Usage: /session <list|inspect [id]|attach <id> [--enable-turns]|start <role> [--fresh]|detach|receipt [intent_id]>",
            status="error",
        )

    def _reconcile_birth_receipt(self, project_id: str, intent_id: str) -> CommandResult:
        """Inspect a birth intent receipt, clearing matching uncertainty without rebinding an explicitly attached session."""
        try:
            found = session_records.sessions(self.state, project_id, after=0, limit=5, intent_id=intent_id)
        except Exception as error:
            return CommandResult(output=str(error), status="error")
        items = found.get("sessions", []) if isinstance(found, dict) else []
        if not items:
            return CommandResult(output=f"Birth intent {intent_id} has no recorded session yet.")
        born = items[0]
        was_unresolved = self.uncertain_birth_intent == intent_id
        if was_unresolved:
            self.uncertain_birth_intent = None
            self._uncertain_birth_project = None
            with self._op_lock:
                if self.native_session_id is None:
                    self.native_session_id = str(born["id"])
                    self.native_session_info = born
                    latest_run = born.get("latest_run")
                    if isinstance(latest_run, str) and latest_run:
                        self._stop_target_turn = _StopTargetTurn(
                            project_id=project_id,
                            session_id=self.native_session_id,
                            run_id=latest_run,
                            stop_intent_id=f"tui-stop-{uuid.uuid4().hex[:12]}",
                        )
        birth_run_doc, birth_err = self._build_birth_run_doc(project_id, born)
        if birth_run_doc is not None:
            rendered_answer = self._render_native_turn_output(birth_run_doc, recovered=True)
            lines = [*self._format_native_session_lines(born), "", rendered_answer]
            return CommandResult(
                output="\n".join(lines),
                data={"native_session": born, "native_run": birth_run_doc},
            )
        lines = [
            *self._format_native_session_lines(born),
            "",
            f"[recovered via original intent] Native birth {str(born.get('id', '?'))[:12]}: {birth_err}.",
        ]
        return CommandResult(
            output="\n".join(lines),
            status="error",
            data={"native_session": born},
        )

    def capture_stop_target(self, raw: str) -> _CapturedStopTarget:
        """Capture exact STOP target identity synchronously at submission time."""
        parsed = parse_input_line(raw)
        stripped = parsed.args.strip() if parsed.kind == "command" else ""
        if not stripped:
            return _CapturedStopTarget(raw=raw, target_kind="empty")
        parts = stripped.split(None, 1)
        target = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""
        with self._op_lock:
            op = self._active_op
            active_run = self.active_run_id
            stop_turn = self._stop_target_turn
            proj = self.project
            native_sid = self.native_session_id
            op_id = op.op_id
            op_kind = op.kind
            op_proj = op.project_id
            op_sid = op.session_id
            op_rid = op.run_id
            op_stop_intent = op.stop_intent_id
        if target in ("run", "turn", "detach"):
            return _CapturedStopTarget(
                raw=raw,
                target_kind=target,
                reason=rest or None,
                run_id=active_run,
                active_op_id=op_id,
                active_op_kind=op_kind,
                active_op_project_id=op_proj,
                active_op_session_id=op_sid,
                active_op_run_id=op_rid,
                active_op_stop_intent_id=op_stop_intent,
                stop_target_turn=stop_turn,
                project_id=proj,
                native_session_id=native_sid,
            )
        return _CapturedStopTarget(raw=raw, target_kind="unknown")

    def execute_captured_stop(self, captured: _CapturedStopTarget) -> CommandResult:
        """Deliver an explicit /stop strictly against the target captured at submission time."""
        if captured.target_kind == "empty":
            return self._cmd_stop("")
        if captured.target_kind == "unknown":
            return self._cmd_stop("unknown")
        if captured.target_kind == "detach":
            return self._cmd_stop("detach")
        if captured.target_kind == "run":
            if not captured.run_id:
                return CommandResult(
                    output="No active Autopilot run was bound when /stop run was submitted.",
                    status="error",
                )
            return self._stop_autopilot_run(captured.reason, target_run_id=captured.run_id)
        return self._stop_native_turn(captured=captured)

    def _stop_autopilot_run(self, reason: str | None, *, target_run_id: str | None = None) -> CommandResult:
        run_id = target_run_id if target_run_id is not None else self.active_run_id
        if not run_id:
            return CommandResult(output="No Autopilot run attached to stop.", status="error")
        try:
            stopped = autopilot_engine.stop_run(self.state, run_id, reason=reason)
        except (OSError, ValueError) as error:
            return CommandResult(output=str(error), status="error")
        snapshot = (
            self.autopilot_progress_snapshot(events_limit=8)
            if self.active_run_id == run_id
            else _tui_progress.build_autopilot_progress_snapshot(self.state, run_id, events_limit=8)
        )
        data: dict[str, Any] = {"run": stopped}
        if self.active_run_id == run_id:
            data["autopilot_progress"] = snapshot
        return CommandResult(
            output=(
                f"Autopilot STOP recorded for run {run_id} (status={stopped['status']}).\n\n"
                f"{_tui_progress.format_autopilot_panel_text(snapshot, events_limit=8)}"
            ),
            data=data,
        )

    def _stop_native_turn(self, *, captured: _CapturedStopTarget | None = None) -> CommandResult:
        if captured is not None:
            if captured.active_op_kind in ("native_turn", "pending_turn"):
                latched_kind: str | None = None
                latched_proj: str | None = None
                latched_sid: str | None = None
                latched_rid: str | None = None
                latched_stop_intent: str | None = None
                with self._op_lock:
                    if (
                        captured.active_op_id > 0
                        and self._active_op.op_id == captured.active_op_id
                        and self._active_op.kind in ("native_turn", "pending_turn")
                    ):
                        self._active_op.cancel_requested = True
                        latched_kind = self._active_op.kind
                        latched_proj = self._active_op.project_id
                        latched_sid = self._active_op.session_id
                        latched_rid = self._active_op.run_id
                        latched_stop_intent = self._active_op.stop_intent_id
                if latched_kind == "pending_turn":
                    return CommandResult(output="Cancellation latched for pending native turn (will abort before dispatch).")
                if latched_kind == "native_turn":
                    if latched_proj and latched_sid and latched_rid and latched_stop_intent:
                        try:
                            session_dispatch.stop_session(
                                self.state, latched_proj, latched_sid, latched_rid, intent_id=latched_stop_intent,
                            )
                        except (OSError, ValueError):
                            return CommandResult(
                                output=f"Cancellation latched for native turn {latched_rid[:12]} (waiting for birth/cleanup).",
                            )
                        with self._op_lock:
                            if self._active_op.op_id == captured.active_op_id and self._active_op.run_id == latched_rid:
                                self._active_op.stop_sent = True
                        return CommandResult(
                            output=f"Stop sent for native turn {latched_rid[:12]} (intent={latched_stop_intent}); awaiting cleanup.",
                        )
                    return CommandResult(output="Cancellation latched for active native turn.")
                if (
                    captured.active_op_project_id
                    and captured.active_op_session_id
                    and captured.active_op_run_id
                    and captured.active_op_stop_intent_id
                ):
                    target: _StopTargetTurn | None = _StopTargetTurn(
                        project_id=captured.active_op_project_id,
                        session_id=captured.active_op_session_id,
                        run_id=captured.active_op_run_id,
                        stop_intent_id=captured.active_op_stop_intent_id,
                    )
                else:
                    target = captured.stop_target_turn
            else:
                target = captured.stop_target_turn
            proj = captured.project_id
            native_sid = captured.native_session_id
        else:
            with self._op_lock:
                active_kind = self._active_op.kind
                target = self._stop_target_turn
                proj = self.project
                native_sid = self.native_session_id
            if active_kind in ("native_turn", "pending_turn"):
                msg = self.request_foreground_interrupt()
                return CommandResult(output=msg)
        if target is not None:
            try:
                res = session_dispatch.stop_session(
                    self.state,
                    target.project_id,
                    target.session_id,
                    target.run_id,
                    intent_id=target.stop_intent_id,
                )
            except (OSError, ValueError) as error:
                return CommandResult(output=f"Could not stop native turn {target.run_id[:12]}: {error}", status="error")
            raw_run = res.get("run")
            run_doc: dict[str, Any] = raw_run if isinstance(raw_run, dict) else {}
            return CommandResult(
                output=(
                    f"Native turn stop recorded for {target.run_id[:12]} "
                    f"(notification={res.get('notification')}, {self._format_turn_cleanup(run_doc)})."
                ),
                data={"stop_result": res},
            )
        if proj and native_sid:
            try:
                info = session_records.inspect_session(
                    self.state, proj, native_sid, verify_executable=False,
                )
                stop_intent = f"tui-stop-{uuid.uuid4().hex[:12]}"
                res = session_dispatch.stop_session(
                    self.state,
                    proj,
                    native_sid,
                    str(info["latest_run"]),
                    intent_id=stop_intent,
                )
            except (OSError, ValueError) as error:
                return CommandResult(output=f"Could not stop attached native session: {error}", status="error")
            raw_run = res.get("run")
            run_doc = raw_run if isinstance(raw_run, dict) else {}
            return CommandResult(
                output=(
                    f"Native turn stop recorded for {str(info['latest_run'])[:12]} "
                    f"(notification={res.get('notification')}, {self._format_turn_cleanup(run_doc)})."
                ),
                data={"stop_result": res},
            )
        return CommandResult(output="No active or attached native turn to stop.", status="error")

    def _cmd_stop(self, args: str) -> CommandResult:
        stripped = args.strip()
        if not stripped:
            return CommandResult(
                output=(
                    "Specify an explicit STOP target:\n"
                    "  /stop turn          - stop the active/attached native agent turn\n"
                    "  /stop run [reason]  - stop the bound Autopilot run via engine.stop_run\n"
                    "  /stop detach        - detach local native/run bindings without remote stop"
                ),
                status="error",
            )
        parts = stripped.split(None, 1)
        target = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""
        if target == "turn":
            return self._stop_native_turn()
        if target == "run":
            return self._stop_autopilot_run(rest or None)
        if target == "detach":
            with self._op_lock:
                self._binding_generation += 1
                self.active_run_id = None
                self.native_session_id = None
                self.native_session_info = None
                self.agent_role = None
                self._stop_target_turn = None
            self.cached_autopilot_progress = None
            self.last_advisory_card = None
            return CommandResult(output="Detached local Autopilot run and native session bindings.", data={"autopilot_progress": None})
        return CommandResult(
            output="Unknown /stop target. Use `/stop turn`, `/stop run [reason]`, or `/stop detach`.",
            status="error",
        )

    def _cmd_agents(self, _args: str) -> CommandResult:
        lines = [
            f"Active project  : {self.project or '(none selected)'}",
            f"Native session  : {self.native_session_id or '(none)'}",
            f"Autopilot run   : {self.active_run_id or '(none)'}",
        ]
        runs: list[dict[str, Any]] = []
        if self.project:
            try:
                runs = run_inspection.runs(self.state, self.project)
            except Exception:
                runs = []
        lines.append(f"Recorded runs   : {len(runs)}")
        for run in runs[:5]:
            lines.append(f"  - {run.get('id', '?')} [{run.get('role', '?')}] status={run.get('status', '?')}")
        return CommandResult(output="\n".join(lines), data={"runs": runs})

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
        return CommandResult(output=truncate_output(proc.stdout.strip()) or f"Clean working tree at {target}")

    def _backend_show(self, template: str | None) -> CommandResult:
        if not self.project:
            return CommandResult(
                output="Select a project (`ergora ui terminal --project <id>`) to inspect or switch role backends.",
                status="error",
            )
        matrix = model_routing.role_matrix(self.state, self.project, template=template)
        header = f"Project {matrix['project']['id']} role bindings (rev.{matrix['project']['revision']})"
        if template:
            header += f" [template={template}]"
        lines = [header + ":"]
        for row in matrix["roles"]:
            lines.append(f"  - {row['role']:<20} {self._format_binding(row['binding'])}")
        lines.append("Usage: /backend [show [template]] | /backend set <role=tool[:model[:effort]]> [--apply]")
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
                data={"project": projects.project_output(self.state.project(project_id)), "updated_roles": []},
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
            data=cast(dict[str, Any], projects.project_output(saved)),
        )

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
            if tokens[0] == "set":
                return self._backend_set(tokens[1:])
        except ValueError as error:
            return CommandResult(output=f"Backend switch error: {error}", status="error")
        return CommandResult(
            output="Usage: /backend [show [template]] | /backend set <role=tool[:model[:effort]]> [--apply]",
            status="error",
        )

    def _cmd_doctor(self, _args: str) -> CommandResult:
        extras = {
            name: importlib.util.find_spec(mod) is not None
            for name, mod in (
                ("prompt_toolkit", "prompt_toolkit"),
                ("rich", "rich"),
                ("fastapi", "fastapi"),
            )
        }
        lines = [
            f"{BRAND_NAME} TUI Doctor (v{__version__}):",
            f"  State root        : {self.state.root}",
            f"  Default theme     : obsidian ({OBSIDIAN_PALETTE['bg_canvas']})",
            "  Optional packages : " + ", ".join(f"{k}={'ok' if v else 'missing'}" for k, v in extras.items()),
        ]
        return CommandResult(output="\n".join(lines), data={"extras": extras})

    def _cmd_clear(self, _args: str) -> CommandResult:
        return CommandResult(output="Cleared terminal transcript display.", data={"clear_screen": True})

    def _cmd_help(self, _args: str) -> CommandResult:
        lines = [
            "Slash commands:",
            *[f"  {cmd:<14} {desc}" for cmd, desc in SLASH_COMMANDS],
            "",
            format_tui_shortcuts(),
        ]
        return CommandResult(output="\n".join(lines))

    def _cmd_exit(self, _args: str) -> CommandResult:
        return CommandResult(output="Leaving Ergora TUI.", should_exit=True)

    def _dispatch_command(self, parsed: ParsedInput) -> CommandResult:
        handlers: dict[str, Callable[[str], CommandResult]] = {
            "/status": self._cmd_status,
            "/autopilot": self._cmd_autopilot,
            "/card": self._cmd_card,
            "/session": self._cmd_session,
            "/stop": self._cmd_stop,
            "/backend": self._cmd_backend,
            "/agents": self._cmd_agents,
            "/diff": self._cmd_diff,
            "/clear": self._cmd_clear,
            "/doctor": self._cmd_doctor,
            "/help": self._cmd_help,
            "/exit": self._cmd_exit,
        }
        try:
            name = resolve_command_token(parsed.command, SLASH_COMMAND_TARGETS, context="Ergora terminal")
        except CommandCompletionError as error:
            return CommandResult(output=str(error), status="error")
        return handlers[SLASH_COMMAND_TARGETS[name][0]](parsed.args)

    def _handle_shell(self, parsed: ParsedInput) -> CommandResult:
        with self._op_lock:
            if self._active_op.kind == "shell":
                if self._active_op.cancel_requested or self.shell_stop.is_set():
                    self._active_op = _ForegroundOp()
                    return CommandResult(output="Local !shell command cancelled before start.", status="cancelled")
            else:
                self.shell_stop.clear()
                self._active_op = _ForegroundOp(kind="shell")
        try:
            return handle_shell(parsed.body, allowed=self.allow_shell, stop=self.shell_stop)
        finally:
            with self._op_lock:
                self._active_op = _ForegroundOp()

    def _handle_prompt(self, parsed: ParsedInput) -> CommandResult:
        return self._execute_native_turn(parsed.body)

    def handle_line(self, raw: str) -> CommandResult:
        """Process one user input line."""
        parsed = parse_input_line(raw)
        dispatch: dict[str, Callable[[ParsedInput], CommandResult]] = {
            "empty": lambda _: CommandResult(output=""),
            "help": lambda _: CommandResult(output=format_tui_shortcuts()),
            "command": self._dispatch_command,
            "shell": self._handle_shell,
            "prompt": self._handle_prompt,
        }
        return dispatch[parsed.kind](parsed)
