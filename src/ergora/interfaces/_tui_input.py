"""Terminal input syntax, command catalog and results."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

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
_SLASH_COMMAND_TARGETS = {entry[0]: entry for entry in SLASH_COMMANDS}
_SLASH_COMMAND_TARGETS["/shortcuts"] = _SLASH_COMMAND_TARGETS["/keymap"]
_SLASH_COMMAND_TARGETS["/quit"] = _SLASH_COMMAND_TARGETS["/exit"]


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
