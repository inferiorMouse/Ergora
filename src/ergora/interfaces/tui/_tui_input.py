"""Terminal input syntax, command catalog and results."""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import Any

from ergora.runtime.process import processes

SLASH_COMMANDS: tuple[tuple[str, str], ...] = (
    ("/autopilot", "Converse with the persistent Autopilot Template Supervisor"),
    ("/goal", "Manage this session's goal"),
    ("/plan", "Switch to read-only Plan mode before editing"),
    ("/status", "Show workspace, project, and local Goal Lock summary"),
    ("/approve", "Confirm pending local Goal Lock draft or inspect approval status"),
    ("/stop", "Stop active turn or stop local Goal Lock"),
    ("/dag", "List registered projects and mark the active project"),
    ("/agents", "Show agent runs, sessions, and local Goal Lock state"),
    ("/review", "Show the review CLI and local Goal Lock status"),
    ("/evidence", "Show verification evidence summary"),
    ("/diff", "Show git working-tree summary for active project"),
    ("/rewind", "Inspect checkpoints and rewind session notes/transcript"),
    ("/clear", "Clear session transcript while preserving active local Goal Lock"),
    ("/model", "Show or switch session model preference and inspect project role bindings"),
    ("/backend", "Inspect or switch per-role backends and models for the active project"),
    ("/permissions", "Show current execution mode and approval boundary"),
    ("/context", "Show pinned @references, #constraints, and session context"),
    ("/compact", "Compact transcript while preserving #constraints and Goal Lock"),
    ("/resume", "List recent sessions for active project"),
    ("/init", "Show quick Ergora project setup and onboarding commands"),
    ("/config", "Show active TUI theme and keybindings settings"),
    ("/console", "Show local Obsidian Web Console URL and launch command"),
    ("/doctor", "Inspect local Ergora TUI, state, and optional extras readiness"),
    ("/keymap", "Show customizable keyboard shortcuts (alias: /shortcuts)"),
    ("/theme", "Inspect the Obsidian palette"),
    ("/help", "Show all slash commands and input prefixes"),
    ("/exit", "Exit the terminal (alias: /quit)"),
)
SLASH_COMMAND_TARGETS = {entry[0]: entry for entry in SLASH_COMMANDS}
SLASH_COMMAND_TARGETS["/shortcuts"] = SLASH_COMMAND_TARGETS["/keymap"]
SLASH_COMMAND_TARGETS["/quit"] = SLASH_COMMAND_TARGETS["/exit"]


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
class CommandResult:
    """Structured result emitted by ``TuiSession.handle_line``."""

    output: str
    should_exit: bool = False
    status: str = "ok"
    data: dict[str, Any] = field(default_factory=dict)


def parse_goal_objective(objective: str) -> tuple[str, bool]:
    if objective.endswith(" --yes"):
        return objective.removesuffix(" --yes"), True
    if objective.startswith("--yes "):
        return objective.removeprefix("--yes "), True
    return objective, False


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


MAX_SHELL_OUTPUT_CHARS = 8192
SHELL_TIMEOUT_SECONDS = 30


def truncate_output(text: str, limit: int = MAX_SHELL_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + f"\n... (output truncated at {limit} chars)"


def _exec_shell_argv(argv: list[str], cwd: Path, stop: Event) -> CommandResult:
    try:
        with TemporaryDirectory(prefix="ergora-tui-") as directory:
            output = Path(directory) / "output"
            result = processes.run(argv, cwd, output, SHELL_TIMEOUT_SECONDS,
                                   stop_requested=stop.is_set)
            combined = truncate_output("".join(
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


def handle_shell(command_text: str, *, allowed: bool, stop: Event) -> CommandResult:
    if not command_text:
        return CommandResult(output="Usage: !<command> (executes without shell expansion when --allow-shell is set)")
    try:
        argv = shlex.split(command_text)
    except ValueError as error:
        return CommandResult(output=f"Invalid command syntax: {error}", status="error")
    if not argv:
        return CommandResult(output="Empty command.")
    cwd = Path.cwd()
    if not allowed:
        return CommandResult(
            output=f"[preview cwd={cwd}] !{' '.join(argv)} (restart with `ergora ui terminal --allow-shell` to execute locally)"
        )
    return _exec_shell_argv(argv, cwd, stop)
