"""Terminal input syntax, real slash command catalog, static shortcuts, and opt-in shell."""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import Any

from ergora.runtime.process import processes

SLASH_COMMANDS: tuple[tuple[str, str], ...] = (
    ("/status", "Show project, native session, bound Autopilot projection, and advisory card"),
    ("/autopilot", "Inspect and control the bound Autopilot run with explicit typed actions"),
    ("/card", "Inspect, confirm, decline, or compare the Phase 1 advisory preparation card"),
    ("/session", "List, inspect, attach, start, detach, or check receipts for native sessions"),
    ("/stop", "Stop an explicit target: /stop turn | /stop run [reason] | /stop detach"),
    ("/backend", "Inspect or preview/apply per-role backends and models for the active project"),
    ("/agents", "Show recent recorded native agent runs and sessions for the active project"),
    ("/diff", "Show git working-tree summary for the active project"),
    ("/clear", "Clear visible terminal transcript"),
    ("/doctor", "Inspect local Ergora TUI, state, and optional extras readiness"),
    ("/help", "Show slash commands, input prefixes, and terminal keyboard shortcuts"),
    ("/exit", "Exit the terminal (alias: /quit)"),
)
SLASH_COMMAND_TARGETS = {entry[0]: entry for entry in SLASH_COMMANDS}
SLASH_COMMAND_TARGETS["/quit"] = SLASH_COMMAND_TARGETS["/exit"]

TUI_SHORTCUTS: tuple[tuple[str, str], ...] = (
    ("Enter", "Send command or prompt (when idle; /stop also accepted while busy)"),
    ("Esc+Enter", "Insert newline in composer"),
    ("Tab", "Complete slash command"),
    ("Ctrl+C", "Clear composer when idle; interrupt active foreground turn, advance, or !shell when busy"),
    ("Ctrl+D", "Exit when idle; interrupt active foreground turn, advance, or !shell when busy"),
    ("PageUp / PageDown", "Scroll transcript viewport up / down"),
    ("?", "Show terminal keyboard shortcuts and input prefixes"),
)


def format_tui_shortcuts() -> str:
    """Render static keyboard shortcut help matching actual terminal bindings."""
    lines = [
        "Terminal keyboard shortcuts (bound in ergora ui terminal):",
        *[f"  {keys:<18} {desc}" for keys, desc in TUI_SHORTCUTS],
        "",
        "Input prefixes:",
        "  /command           Run an explicit slash command (unique prefixes accepted)",
        "  !<command>         Run a local command without shell expansion (requires --allow-shell)",
        "  ?                  Show this shortcut summary",
        "  <plain text>       Send one native agent turn only when explicitly attached with turns enabled",
    ]
    return "\n".join(lines)


@dataclass(frozen=True)
class ParsedInput:
    """Normalized representation of one composer line."""

    kind: str  # command | shell | help | prompt | empty
    raw: str
    command: str = ""
    args: str = ""
    body: str = ""


@dataclass
class CommandResult:
    """Structured result emitted by ``TuiSession.handle_line``."""

    output: str
    should_exit: bool = False
    status: str = "ok"
    data: dict[str, Any] = field(default_factory=dict)


def parse_input_line(raw: str) -> ParsedInput:
    """Parse one input line into command, !shell, ?help, prompt, or empty."""
    stripped = raw.strip()
    if not stripped:
        return ParsedInput(kind="empty", raw=raw)
    if stripped == "?":
        return ParsedInput(kind="help", raw=raw)
    if stripped.startswith("/"):
        parts = stripped.split(None, 1)
        return ParsedInput(
            kind="command",
            raw=raw,
            command=parts[0].lower(),
            args=parts[1].strip() if len(parts) > 1 else "",
        )
    if stripped.startswith("!"):
        return ParsedInput(kind="shell", raw=raw, body=stripped[1:].strip())
    return ParsedInput(kind="prompt", raw=raw, body=stripped)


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
            result = processes.run(argv, cwd, output, SHELL_TIMEOUT_SECONDS, stop_requested=stop.is_set)
            combined = truncate_output(
                "".join(
                    file.read_text(encoding="utf-8", errors="replace")
                    for file in (output / "stdout.txt", output / "stderr.txt")
                    if file.exists()
                ).strip()
            )
    except OSError as error:
        return CommandResult(output=f"Command failed (cwd={cwd}): {error}", status="error")
    if result["status"] == "cancelled":
        return CommandResult(output="Command cancelled.", status="cancelled")
    if result["status"] == "timed_out":
        return CommandResult(output=f"Command timed out after {SHELL_TIMEOUT_SECONDS}s.", status="error")
    code = result["returncode"]
    return CommandResult(
        output=combined or f"(exit {code})",
        status="ok" if code == 0 else "error",
        data={"returncode": code, "cwd": str(cwd)},
    )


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
