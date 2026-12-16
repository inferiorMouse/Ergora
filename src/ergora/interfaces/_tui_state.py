"""Session initialization, checkpoints and persisted Goal Lock transitions."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from threading import Event
from typing import Any

import ergora.autopilot.supervisor as autopilot_supervisor
import ergora.configuration.projects as projects
from ergora.interfaces._tui_input import CommandResult
from ergora.storage.state import State, now

MODE_ORDER: tuple[str, ...] = ("plan", "guided", "goal_lock")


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
    banner: bool = False
    allow_shell: bool = False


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


class SessionState:
    """Own the local session and persist goal changes through its supervisor."""

    def __init__(
        self,
        state: State,
        config: TuiLaunchConfig | None = None,
        *,
        color: bool = True,
    ) -> None:
        cfg = config or TuiLaunchConfig()
        if cfg.initial_mode not in MODE_ORDER:
            raise ValueError(f"Unsupported execution mode: {cfg.initial_mode!r}")
        self.state = state
        self.project = cfg.project or self._infer_default_project()
        self.mode = cfg.initial_mode
        self.model = cfg.model
        self.resume_session = cfg.resume_session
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
        if self.goal_state.active is None:
            raise RuntimeError("Resumed goal state is missing an active contract")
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
