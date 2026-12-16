"""Dispatch terminal commands and render the current session."""

from __future__ import annotations

import importlib.util
import shlex
import subprocess
from collections.abc import Callable
from pathlib import Path
from threading import Event
from types import EllipsisType
from typing import Any

import ergora.autopilot.engine as autopilot_engine
import ergora.autopilot.supervisor as autopilot_supervisor
import ergora.configuration.projects as projects
import ergora.configuration.routing as model_routing
from ergora import __version__
from ergora.agents import run_inspection, session_records
from ergora.interfaces import _tui_progress
from ergora.interfaces._tui_input import (
    SLASH_COMMAND_TARGETS,
    SLASH_COMMANDS,
    CommandResult,
    ParsedInput,
    handle_shell,
    parse_goal_objective,
    parse_input_line,
    truncate_output,
)
from ergora.interfaces._tui_state import MODE_ORDER, GoalLockManager, LocalGoalState, TuiLaunchConfig
from ergora.interfaces.autopilot_cli import format_admission_lines
from ergora.interfaces.brand import (
    BRAND_NAME,
    GLYPH_INLINE_ASCII,
    GLYPH_INLINE_UNICODE,
    OBSIDIAN_PALETTE,
)
from ergora.interfaces.command_completion import CommandCompletionError, resolve_command_token
from ergora.interfaces.keybindings import format_cheat_sheet, load_keybindings
from ergora.storage.git import offline_git_command
from ergora.storage.state import State, now

DIFF_TIMEOUT_SECONDS = 10


class TuiSession:
    """Stateful inline TUI controller backed by Ergora's local State."""

    def __init__(self, state: State, config: TuiLaunchConfig | None = None, *, color: bool = True) -> None:
        cfg = config or TuiLaunchConfig()
        if cfg.initial_mode not in MODE_ORDER:
            raise ValueError(f"Unsupported execution mode: {cfg.initial_mode!r}")
        self.state = state
        self.project = cfg.resolve_project(state)
        self.mode = cfg.initial_mode
        self.model = cfg.model
        self.resume_session = cfg.resume_session
        self.allow_shell = cfg.allow_shell
        self.color = color
        self.verbose_transcript = False
        self.goals = GoalLockManager(state, self.project, cfg.resume_session)
        if self.goal_state.status == "locked" and cfg.initial_mode == "guided":
            self.mode = "goal_lock"
        self.pinned_refs: list[str] = []
        self.constraints: list[str] = []
        self.queued_prompts: list[str] = []
        self.shell_stop = Event()
        self.transcript: list[dict[str, str]] = []
        self.checkpoints: list[dict[str, Any]] = []
        self._cached_autopilot_progress: dict[str, Any] | None = None

    @property
    def cached_autopilot_progress(self) -> dict[str, Any] | None:
        return self._cached_autopilot_progress

    @cached_autopilot_progress.setter
    def cached_autopilot_progress(self, snapshot: dict[str, Any] | None) -> None:
        self._cached_autopilot_progress = snapshot

    @property
    def goal_state(self) -> LocalGoalState:
        return self.goals.goal_state

    @property
    def supervisor_session_id(self) -> str:
        return self.goals.supervisor_session_id

    def cycle_mode(self) -> str:
        """Cycle Plan -> Guided -> Goal Lock view mode (bound to Shift+Tab; never alters Goal Lock state)."""
        idx = MODE_ORDER.index(self.mode)
        self.mode = MODE_ORDER[(idx + 1) % len(MODE_ORDER)]
        return self.mode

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
        snap = _tui_progress.build_autopilot_progress_snapshot(self.state, self.supervisor_session_id, events_limit=events_limit)
        self.cached_autopilot_progress = snap
        return snap

    def hud_line(self, *, snapshot: dict[str, Any] | None | EllipsisType = ...) -> str:
        """Return one-line Obsidian header / bottom-toolbar HUD summary."""
        glyph = GLYPH_INLINE_UNICODE if self.color else GLYPH_INLINE_ASCII
        proj = self.project or "no-project"
        mode_tag = self.mode.upper().replace("_", " ")
        base = f"{glyph} {BRAND_NAME} v{__version__} | project={proj} | mode={mode_tag} | {self.goal_state.hud_tag()}"
        if snapshot is ...:
            snapshot = self.autopilot_progress_snapshot(events_limit=8)
        badge = _tui_progress.format_autopilot_hud_badge(snapshot)
        return f"{base} | {badge}" if badge else base

    def _cmd_plan(self, _args: str) -> CommandResult:
        self.mode = "plan"
        return CommandResult(output="Switched to PLAN mode (read-only analysis before making edits).")

    def _record_lock(self, result: CommandResult) -> CommandResult:
        active = self.goal_state.active
        if result.status == "ok" and active is not None:
            self.mode = "goal_lock"
            self.snapshot_checkpoint(f"goal-lock-rev-{active.contract_revision}")
        return result

    def prepare_goal_draft(self, objective: str, *, auto_confirm: bool = False) -> CommandResult:
        result = self.goals.prepare(objective, self.constraints, auto_confirm=auto_confirm)
        return self._record_lock(result) if auto_confirm else result

    def _goal_stop(self, reason: str) -> CommandResult:
        result = self.goals.stop(reason)
        if result.status == "ok":
            self.mode = "guided"
        return result

    def _cmd_goal(self, args: str) -> CommandResult:
        if not args or args == "status":
            return self.goals.status()
        parts = args.split(None, 1)
        sub = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""
        if sub == "resume":
            result = self.goals.resume()
            if result.status == "ok":
                self.mode = "goal_lock"
            return result
        if sub == "amend":
            if not rest:
                return CommandResult(output="Usage: /goal amend <updated objective>", status="error")
            return self.prepare_goal_draft(rest)
        handlers = {
            "confirm": lambda: self._record_lock(self.goals.confirm()),
            "cancel": self.goals.cancel,
            "pause": self.goals.pause,
            "stop": lambda: self._goal_stop(rest),
        }
        if sub in handlers:
            return handlers[sub]()
        objective = rest if sub == "on" else args
        objective, auto_confirm = parse_goal_objective(objective)
        return self.prepare_goal_draft(objective, auto_confirm=auto_confirm)

    def _cmd_approve(self, _args: str) -> CommandResult:
        if self.goal_state.draft is not None:
            return self._record_lock(self.goals.confirm())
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
                runs = run_inspection.runs(self.state, self.project)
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
                output=_tui_progress.format_autopilot_panel_text(snapshot, events_limit=12),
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
            output = f"{output}\n\n{_tui_progress.format_autopilot_panel_text(snapshot, events_limit=6)}"
        elif turn["intent"] == "start" and snapshot is not None:
            admission_lines = format_admission_lines(snapshot.get("admission"), indent="", limits=_tui_progress.TUI_ADMISSION_LIMITS)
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
        return CommandResult(output=truncate_output(proc.stdout.strip()) or f"Clean working tree at {target}")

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
            payload = session_records.sessions(self.state, self.project, after=0, limit=10)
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

    def _cmd_keymap(self, _args: str) -> CommandResult:
        return CommandResult(
            output=format_cheat_sheet(self.state.root),
            data={"bindings": load_keybindings(self.state.root)},
        )

    def _cmd_theme(self, args: str) -> CommandResult:
        if args.strip():
            return CommandResult(output="Use /theme without arguments to inspect the palette.", status="error")
        return CommandResult(
            output=f"Theme: Obsidian Minimal (bg={OBSIDIAN_PALETTE['bg_canvas']}, accent={OBSIDIAN_PALETTE['accent_primary']})"
        )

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
            self.hud_line(snapshot=snapshot),
            f"  State root      : {self.state.root}",
            f"  Projects        : {len(items)}",
            f"  Model           : {self.model or '(project default)'}",
            f"  Resumed session : {self.resume_session or '(new)'}",
            f"  Turns / Notes   : {len(self.transcript)} turns, {len(self.constraints)} #constraints",
        ]
        data: dict[str, Any] = {"goal": self.goal_state.to_dict(), "mode": self.mode}
        if snapshot is not None:
            lines.append("")
            lines.append(_tui_progress.format_autopilot_panel_text(snapshot, events_limit=5))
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
            "/help": self._cmd_help,
            "/exit": self._cmd_exit,
        }
        try:
            name = resolve_command_token(parsed.command, SLASH_COMMAND_TARGETS, context="Ergora terminal")
        except CommandCompletionError as error:
            return CommandResult(output=str(error), status="error")
        return handlers[SLASH_COMMAND_TARGETS[name][0]](parsed.args)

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
            "shell": lambda p: handle_shell(p.body, allowed=self.allow_shell, stop=self.shell_stop),
            "context_ref": self._handle_context_ref,
            "prompt": self._handle_prompt,
        }
        return dispatch[parsed.kind](parsed)
