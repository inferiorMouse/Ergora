"""Configurable keybindings for the Ergora inline TUI and Obsidian Web console.

Provides Claude Code, Codex, and VS Code-aligned defaults with user overrides
stored in ``<ergora_home>/keybindings.json``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ergora.storage.assets import is_link, read_regular_bytes, write_atomic_text
from ergora.storage.state import resolve_home

KEYBINDINGS_SCHEMA_VERSION = 1
MAX_KEYBINDINGS_BYTES = 65_536
_CHORD_RE = re.compile(r"^[A-Za-z0-9?+/_ -]{1,40}\Z")

DEFAULT_KEYBINDINGS: tuple[dict[str, str], ...] = (
    {
        "action": "mode.cycle",
        "keys": "Shift+Tab",
        "scope": "global",
        "description": "Cycle execution mode (Plan -> Guided -> Goal Lock)",
    },
    {
        "action": "prompt.queue",
        "keys": "Tab",
        "scope": "composer",
        "description": "Queue a follow-up instruction while agents are running",
    },
    {
        "action": "command.palette",
        "keys": "Ctrl+P",
        "scope": "global",
        "description": "Open fuzzy slash-command and action palette",
    },
    {
        "action": "command.palette_alt",
        "keys": "Ctrl+K",
        "scope": "global",
        "description": "Open command palette (VS Code / Cursor alias)",
    },
    {
        "action": "run.interrupt",
        "keys": "Esc",
        "scope": "global",
        "description": "Interrupt active turn or close current overlay",
    },
    {
        "action": "session.rewind",
        "keys": "Esc Esc",
        "scope": "global",
        "description": "Open rewind and checkpoint menu",
    },
    {
        "action": "transcript.expand",
        "keys": "Ctrl+O",
        "scope": "global",
        "description": "Toggle full transcript and tool-output details",
    },
    {
        "action": "history.search",
        "keys": "Ctrl+R",
        "scope": "composer",
        "description": "Reverse-search prompt and slash-command history",
    },
    {
        "action": "editor.external",
        "keys": "Ctrl+G",
        "scope": "composer",
        "description": "Compose multiline prompt in $EDITOR",
    },
    {
        "action": "screen.clear",
        "keys": "Ctrl+L",
        "scope": "global",
        "description": "Clear viewport while preserving the pinned HUD",
    },
    {
        "action": "panel.tasks",
        "keys": "Ctrl+1",
        "scope": "workspace",
        "description": "Focus Tasks and DAG workspace view",
    },
    {
        "action": "panel.agents",
        "keys": "Ctrl+2",
        "scope": "workspace",
        "description": "Focus Agents and Goal Lock view",
    },
    {
        "action": "panel.review",
        "keys": "Ctrl+3",
        "scope": "workspace",
        "description": "Focus Diff and Review queue",
    },
    {
        "action": "panel.evidence",
        "keys": "Ctrl+4",
        "scope": "workspace",
        "description": "Focus Evidence and Verification checks",
    },
    {
        "action": "help.shortcuts",
        "keys": "?",
        "scope": "composer",
        "description": "Show keyboard shortcut cheat sheet",
    },
)

KNOWN_ACTIONS = frozenset(entry["action"] for entry in DEFAULT_KEYBINDINGS)


def keybindings_path(home: Path | None = None) -> Path:
    """Return the user keybindings JSON path under ``<ergora_home>``."""
    return resolve_home(home) / "keybindings.json"


def validate_overrides(overrides: dict[str, str]) -> dict[str, str]:
    """Validate user keybinding overrides mapping action IDs to key chords."""
    if not isinstance(overrides, dict):
        raise ValueError("Keybinding overrides must be a JSON object mapping action -> keys")
    cleaned: dict[str, str] = {}
    for action, chord in overrides.items():
        if action not in KNOWN_ACTIONS:
            raise ValueError(f"Unknown keybinding action: {action!r}")
        if not isinstance(chord, str) or not _CHORD_RE.match(chord.strip()):
            raise ValueError(f"Invalid key chord for {action!r}: {chord!r}")
        cleaned[action] = chord.strip()
    return cleaned


def _is_existing_link(path: Path) -> bool:
    try:
        return is_link(path)
    except FileNotFoundError:
        return False


def _read_user_overrides(path: Path) -> dict[str, str]:
    if _is_existing_link(path.parent) or _is_existing_link(path):
        raise ValueError(f"Refusing symlinked keybindings path: {path}")
    if not path.exists():
        return {}
    raw = read_regular_bytes(path, max_bytes=MAX_KEYBINDINGS_BYTES)
    try:
        loaded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"Corrupt keybindings file {path.name}: {error}") from error
    if not isinstance(loaded, dict):
        raise ValueError(f"Keybindings file {path.name} must contain a JSON object")
    candidate = loaded.get("bindings", loaded)
    if not isinstance(candidate, dict):
        raise ValueError(f"Keybindings file {path.name} 'bindings' field must be a JSON object")
    return validate_overrides(candidate)


def load_keybindings(home: Path | None = None) -> list[dict[str, str]]:
    """Load default keybindings merged with validated overrides from ``<home>/keybindings.json``."""
    overrides = _read_user_overrides(keybindings_path(home))
    merged: list[dict[str, str]] = []
    for entry in DEFAULT_KEYBINDINGS:
        item = dict(entry)
        if item["action"] in overrides:
            item["keys"] = overrides[item["action"]]
            item["source"] = "user"
        else:
            item["source"] = "default"
        merged.append(item)
    return merged


def save_keybindings(home: Path | None, overrides: dict[str, str]) -> Path:
    """Validate and atomically write user keybinding overrides to ``<home>/keybindings.json``."""
    cleaned = validate_overrides(overrides)
    target = keybindings_path(home)
    if _is_existing_link(target.parent) or _is_existing_link(target):
        raise ValueError(f"Refusing to write symlinked keybindings path: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "schema_version": KEYBINDINGS_SCHEMA_VERSION,
        "bindings": cleaned,
    }
    write_atomic_text(target, json.dumps(document, ensure_ascii=False, indent=2) + "\n")
    return target


def reset_keybindings(home: Path | None = None) -> bool:
    """Remove custom keybinding overrides if present. Returns True if removed."""
    path = keybindings_path(home)
    if _is_existing_link(path.parent) or _is_existing_link(path):
        raise ValueError(f"Refusing to modify symlinked keybindings path: {path}")
    if path.is_file():
        path.unlink()
        return True
    return False


def keybindings_payload(home: Path | None = None) -> dict[str, Any]:
    """Return JSON payload for CLI and Web console shortcut help."""
    return {
        "schema_version": KEYBINDINGS_SCHEMA_VERSION,
        "path": str(keybindings_path(home)),
        "bindings": load_keybindings(home),
    }


def format_cheat_sheet(home: Path | None = None) -> str:
    """Render a compact ANSI-free shortcut reference table for inline TUI / CLI output."""
    bindings = load_keybindings(home)
    lines = ["Keyboard shortcuts (customize via <ergora_home>/keybindings.json):"]
    for item in bindings:
        lines.append(f"  {item['keys']:<12}  {item['action']:<20}  {item['description']}")
    return "\n".join(lines)
