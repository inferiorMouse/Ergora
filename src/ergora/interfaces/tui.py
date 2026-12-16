"""Ergora terminal console with a full-screen interface and a stream fallback."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import re
import sys
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from io import StringIO
from typing import Any

import ergora.autopilot.engine as autopilot_engine
from ergora.interfaces._tui_input import (
    _SLASH_COMMAND_TARGETS,
    SLASH_COMMANDS,
    CommandResult,
    ParsedInput,
    parse_input_line,
)
from ergora.interfaces._tui_progress import (
    _active_supervisor_run,
    _format_autopilot_hud_badge,
    _snapshot_from_run_and_events,
)
from ergora.interfaces._tui_session import (
    DIFF_TIMEOUT_SECONDS,
    MAX_SHELL_OUTPUT_CHARS,
    SHELL_TIMEOUT_SECONDS,
    TuiSession,
)
from ergora.interfaces._tui_state import MODE_ORDER, LocalGoalContract, LocalGoalState, TuiLaunchConfig
from ergora.interfaces.brand import GLYPH_COMPACT_ASCII
from ergora.interfaces.command_completion import CommandCompletionError, resolve_command_token
from ergora.storage.state import State

__all__ = [
    "DIFF_TIMEOUT_SECONDS", "MAX_SHELL_OUTPUT_CHARS", "MODE_ORDER", "SHELL_TIMEOUT_SECONDS", "SLASH_COMMANDS",
    "CommandResult", "LocalGoalContract", "LocalGoalState", "ParsedInput", "TuiLaunchConfig", "TuiSession",
    "parse_input_line", "run_tui",
]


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


def _command_token(document):
    match = re.match(r"\s*(/\S*)", document.text)
    return match if match is not None and match.end(1) == document.cursor_position else None


def _slash_completer():
    from prompt_toolkit.completion import Completer, Completion  # pyright: ignore[reportMissingImports]

    class SlashCompleter(Completer):
        def get_completions(self, document, complete_event):
            match = _command_token(document)
            if match is None:
                return
            prefix = match[1].lower()
            matches = dict.fromkeys(target for name, target in _SLASH_COMMAND_TARGETS.items() if name.startswith(prefix))
            for command, description in matches:
                if command != prefix:
                    yield Completion(command, start_position=-len(prefix), display_meta=description)

    return SlashCompleter()


def _complete_command(event) -> None:
    from prompt_toolkit.document import Document  # pyright: ignore[reportMissingImports]

    buffer = event.current_buffer
    if buffer.complete_state is not None and buffer.complete_state.current_completion is not None:
        buffer.complete_next()
        return
    match = _command_token(buffer.document)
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


@dataclass
class _Terminal:
    session: TuiSession
    screen: Any
    composer: Any
    activity: str = "Ready"
    busy: bool = False

    def append(self, text: str, *, clear: bool = False) -> None:
        from prompt_toolkit.document import Document  # pyright: ignore[reportMissingImports]

        text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
        sanitized = "".join(ch for ch in text if ch in "\n\t" or ch.isprintable())
        current = "" if clear else self.screen.buffer.text
        updated = f"{current}\n\n{sanitized}" if current else sanitized
        self.screen.buffer.set_document(Document(updated, len(updated)), bypass_readonly=True)

    async def submit(self, app, line: str) -> None:
        try:
            should_exit, self.activity = await _execute_terminal_line(self.session, line, self.append, app)
            if should_exit:
                app.exit(result=0)
        finally:
            self.busy = False
            app.invalidate()

    def send(self, event) -> None:
        buffer = self.composer.buffer
        if buffer.complete_state and buffer.complete_state.current_completion:
            buffer.apply_completion(buffer.complete_state.current_completion)
        line = self.composer.text
        if line.strip():
            self.session.shell_stop.clear()
            buffer.reset()
            self.busy, self.activity = True, "Running"
            self.append("> " + line)
            event.app.create_background_task(self.submit(event.app, line))

    def clear_input(self, event) -> None:
        if self.busy:
            self.session.shell_stop.set()
        else:
            self.composer.buffer.reset()

    def close(self, event) -> None:
        if self.busy:
            self.session.shell_stop.set()
            return
        result = self.session.handle_line("/exit")
        if result.should_exit:
            event.app.exit(result=0)
        else:
            self.append(result.output)

    def status_line(self) -> str:
        return _terminal_status_line(self.session, self.activity)


def _terminal_keys(terminal: _Terminal):
    from prompt_toolkit.filters import Condition, has_focus  # pyright: ignore[reportMissingImports]
    from prompt_toolkit.key_binding import KeyBindings  # pyright: ignore[reportMissingImports]

    keys = KeyBindings()
    idle = Condition(lambda: not terminal.busy)
    composing = has_focus(terminal.composer)
    keys.add("enter", filter=composing & idle)(terminal.send)
    keys.add("tab", filter=composing)(_complete_command)
    keys.add("c-c")(terminal.clear_input)
    keys.add("c-d")(terminal.close)

    @keys.add("escape", "enter", filter=composing)
    def _newline(event) -> None:
        event.current_buffer.insert_text("\n")

    @keys.add("s-tab", filter=idle)
    def _cycle_mode(event) -> None:
        terminal.session.cycle_mode()
        event.app.invalidate()

    @keys.add("c-o", filter=idle)
    def _toggle_verbose(event) -> None:
        terminal.session.verbose_transcript = not terminal.session.verbose_transcript
        event.app.invalidate()

    @keys.add("pageup")
    def _page_up(event) -> None:
        terminal.screen.buffer.cursor_up(count=10)

    @keys.add("pagedown")
    def _page_down(event) -> None:
        terminal.screen.buffer.cursor_down(count=10)

    return keys


def _build_terminal(session: TuiSession, startup: str) -> Any:
    from prompt_toolkit import Application  # pyright: ignore[reportMissingImports]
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

    screen = TextArea(text=startup.strip(), read_only=True, focusable=False, scrollbar=True)
    composer = TextArea(multiline=True, height=3, prompt="> ", completer=_slash_completer(),
                        complete_while_typing=True, wrap_lines=True)
    terminal = _Terminal(session, screen, composer)
    body = HSplit([
        Window(FormattedTextControl(" Ergora"), height=1, style="reverse"),
        screen,
        Frame(composer, title="Message"),
        Window(FormattedTextControl(terminal.status_line), height=2, style="reverse"),
        Window(FormattedTextControl(" Enter send  ·  Tab complete  ·  Ctrl+C cancel  ·  /help commands"), height=1),
    ])
    completion = Float(xcursor=True, ycursor=True, content=CompletionsMenu(max_height=6, scroll_offset=1))
    layout = Layout(FloatContainer(body, [completion]), focused_element=composer)
    return Application(layout=layout, key_bindings=_terminal_keys(terminal), full_screen=True)


def _run_prompt_toolkit_loop(session: TuiSession, startup: str) -> int:
    return _build_terminal(session, startup).run()


def _emit_startup_header(
    session: TuiSession,
    cfg: TuiLaunchConfig,
    *,
    is_tty: bool,
    out: Any,
    full_screen: bool = False,
) -> bool:
    if full_screen:
        out.write("Start with /status, /backend, or /help.\n")
    elif is_tty or cfg.banner:
        out.write(GLYPH_COMPACT_ASCII + "\n")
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
        if _emit_startup_header(session, cfg, is_tty=True, out=startup, full_screen=True):
            out.write(startup.getvalue())
            return 0
        return _run_prompt_toolkit_loop(session, startup.getvalue())
    if _emit_startup_header(session, cfg, is_tty=is_tty, out=out):
        return 0
    if not is_tty and cfg.initial_prompt and inp is sys.stdin:
        return 0
    return _run_stdlib_loop(session, is_tty=is_tty, inp=inp, out=out)
