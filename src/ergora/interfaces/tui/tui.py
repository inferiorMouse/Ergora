"""Ergora terminal console with a full-screen interface and a non-TTY-safe stream fallback."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import re
import sys
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from io import StringIO
from typing import Any

import ergora.autopilot.coordination.engine as autopilot_engine
from ergora.interfaces.presentation.brand import GLYPH_COMPACT_ASCII
from ergora.interfaces.presentation.command_completion import CommandCompletionError, resolve_command_token
from ergora.interfaces.tui._tui_input import (
    MAX_SHELL_OUTPUT_CHARS,
    SHELL_TIMEOUT_SECONDS,
    SLASH_COMMAND_TARGETS,
    SLASH_COMMANDS,
    TUI_SHORTCUTS,
    CommandResult,
    ParsedInput,
    format_tui_shortcuts,
    parse_input_line,
)
from ergora.interfaces.tui._tui_progress import (
    AutopilotPollCursor,
    fetch_live_autopilot_update,
    format_autopilot_hud_badge,
)
from ergora.interfaces.tui._tui_session import (
    DIFF_TIMEOUT_SECONDS,
    TuiSession,
)
from ergora.interfaces.tui._tui_state import TuiLaunchConfig
from ergora.storage.state import State

__all__ = [
    "DIFF_TIMEOUT_SECONDS",
    "MAX_SHELL_OUTPUT_CHARS",
    "SHELL_TIMEOUT_SECONDS",
    "SLASH_COMMANDS",
    "TUI_SHORTCUTS",
    "CommandResult",
    "ParsedInput",
    "TuiLaunchConfig",
    "TuiSession",
    "format_tui_shortcuts",
    "parse_input_line",
    "run_tui",
]


def _terminal_status_line(session: TuiSession, activity: str) -> str:
    badge = format_autopilot_hud_badge(session.cached_autopilot_progress)
    native = (
        session.native_session_id[:12]
        if session.native_session_id
        else (f"role:{session.agent_role}" if session.agent_role else "none")
    )
    line1 = f" {activity}  |  Project {session.project or 'none'}  |  Native {native}"
    line2 = (
        f" Turns {'on' if session.allow_agent_turns else 'off'}  |  "
        f"Run {session.active_run_id[:12] if session.active_run_id else 'none'}"
    )
    return f"{line1}\n{line2}  |  {badge}" if badge else f"{line1}\n{line2}"


async def _poll_autopilot_events_once(
    session: TuiSession,
    cursor: AutopilotPollCursor,
    append: Callable[[str], None],
    app: Any,
    *,
    force_projection: bool = False,
) -> None:
    new_events, snapshot = await asyncio.to_thread(
        fetch_live_autopilot_update,
        session.state,
        session.active_run_id,
        cursor,
        force_projection=force_projection,
    )
    session.cached_autopilot_progress = snapshot
    app.invalidate()
    if new_events:
        lines = [autopilot_engine.format_event_line(ev) for ev in new_events]
        append("\n".join(lines))


async def _run_live_autopilot_poller(
    session: TuiSession,
    cursor: AutopilotPollCursor,
    stop_poll: asyncio.Event,
    append: Callable[[str], None],
    app: Any,
) -> None:
    await _poll_autopilot_events_once(session, cursor, append, app, force_projection=cursor.cached_projection is None)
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
    cursor: AutopilotPollCursor | None = None,
) -> tuple[bool, str]:
    result = None
    poll_cursor = cursor if cursor is not None else AutopilotPollCursor()
    stop_poll = asyncio.Event()
    poller = app.create_background_task(_run_live_autopilot_poller(session, poll_cursor, stop_poll, append, app))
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
        if result is not None and "autopilot_progress" in result.data:
            session.cached_autopilot_progress = result.data["autopilot_progress"]
        else:
            _, refreshed = await asyncio.to_thread(
                fetch_live_autopilot_update,
                session.state,
                session.active_run_id,
                poll_cursor,
                events_limit=8,
                force_projection=True,
            )
            session.cached_autopilot_progress = refreshed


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
            matches = dict.fromkeys(target for name, target in SLASH_COMMAND_TARGETS.items() if name.startswith(prefix))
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
        name = resolve_command_token(prefix, SLASH_COMMAND_TARGETS, context="Ergora terminal")
    except CommandCompletionError as error:
        if error.kind == "ambiguous":
            buffer.complete_next()
        return
    command = SLASH_COMMAND_TARGETS[name][0]
    start, end = match.span(1)
    text = buffer.text[:start] + command + buffer.text[end:]
    buffer.complete_state = None
    buffer.set_document(Document(text, start + len(command)))


def _is_stop_line(raw: str) -> bool:
    parsed = parse_input_line(raw)
    if parsed.kind != "command":
        return False
    with suppress(CommandCompletionError):
        resolved = resolve_command_token(parsed.command, SLASH_COMMAND_TARGETS, context="Ergora terminal")
        return SLASH_COMMAND_TARGETS[resolved][0] == "/stop"
    return False


@dataclass
class _Terminal:
    session: TuiSession
    screen: Any
    composer: Any
    activity: str = "Ready"
    busy: bool = False
    cursor: AutopilotPollCursor = field(default_factory=AutopilotPollCursor)

    def append(self, text: str, *, clear: bool = False) -> None:
        from prompt_toolkit.document import Document  # pyright: ignore[reportMissingImports]

        text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
        sanitized = "".join(ch for ch in text if ch in "\n\t" or ch.isprintable())
        current = "" if clear else self.screen.buffer.text
        updated = f"{current}\n\n{sanitized}" if current else sanitized
        self.screen.buffer.set_document(Document(updated, len(updated)), bypass_readonly=True)

    async def submit(self, app, line: str) -> None:
        try:
            should_exit, self.activity = await _execute_terminal_line(
                self.session, line, self.append, app, self.cursor,
            )
            if should_exit:
                app.exit(result=0)
        finally:
            self.session.finish_foreground_command()
            self.busy = False
            app.invalidate()

    async def submit_urgent_stop(self, app, captured: Any) -> None:
        try:
            result = await asyncio.to_thread(self.session.execute_captured_stop, captured)
            if result.output:
                self.append(result.output)
            if "autopilot_progress" in result.data:
                self.session.cached_autopilot_progress = result.data["autopilot_progress"]
        except (OSError, ValueError, RuntimeError) as error:
            self.append(str(error))
        finally:
            app.invalidate()

    def send(self, event) -> None:
        buffer = self.composer.buffer
        if buffer.complete_state and buffer.complete_state.current_completion:
            buffer.apply_completion(buffer.complete_state.current_completion)
        line = self.composer.text
        if not line.strip():
            return
        if self.busy:
            if not _is_stop_line(line):
                return
            captured = self.session.capture_stop_target(line)
            buffer.reset()
            self.activity = "Stopping"
            self.append("> " + line)
            event.app.create_background_task(self.submit_urgent_stop(event.app, captured))
            return
        self.session.begin_foreground_command(line)
        buffer.reset()
        self.busy, self.activity = True, "Running"
        self.append("> " + line)
        event.app.create_background_task(self.submit(event.app, line))

    def clear_input(self, event) -> None:
        if self.busy:
            notice = self.session.request_foreground_interrupt()
            self.activity = "Stopping"
            self.append(notice)
            event.app.invalidate()
        else:
            self.composer.buffer.reset()

    def close(self, event) -> None:
        if self.busy:
            notice = self.session.request_foreground_interrupt()
            self.activity = "Stopping"
            self.append(notice)
            event.app.invalidate()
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
    can_send = Condition(lambda: (not terminal.busy) or _is_stop_line(terminal.composer.text))
    composing = has_focus(terminal.composer)
    keys.add("enter", filter=composing & can_send)(terminal.send)
    keys.add("tab", filter=composing)(_complete_command)
    keys.add("c-c")(terminal.clear_input)
    keys.add("c-d")(terminal.close)

    @keys.add("escape", "enter", filter=composing)
    def _newline(event) -> None:
        event.current_buffer.insert_text("\n")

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
    composer = TextArea(
        multiline=True,
        height=3,
        prompt="> ",
        completer=_slash_completer(),
        complete_while_typing=True,
        wrap_lines=True,
    )
    terminal = _Terminal(session, screen, composer)
    body = HSplit([
        Window(FormattedTextControl(" Ergora"), height=1, style="reverse"),
        screen,
        Frame(composer, title="Message"),
        Window(FormattedTextControl(terminal.status_line), height=2, style="reverse"),
        Window(
            FormattedTextControl(" Enter send  ·  Tab complete  ·  Ctrl+C interrupt  ·  ? shortcuts  ·  /help commands"),
            height=1,
        ),
    ])
    completion = Float(xcursor=True, ycursor=True, content=CompletionsMenu(max_height=6, scroll_offset=1))
    layout = Layout(FloatContainer(body, [completion]), focused_element=composer)
    return Application(layout=layout, key_bindings=_terminal_keys(terminal), full_screen=True)


def _emit_startup_header(
    session: TuiSession,
    cfg: TuiLaunchConfig,
    *,
    is_tty: bool,
    out: Any,
    full_screen: bool = False,
) -> bool:
    if full_screen:
        out.write("Start with /status, /autopilot, /card, /session, /backend, or /help.\n")
    elif is_tty or cfg.banner:
        out.write(GLYPH_COMPACT_ASCII + "\n")
    if not full_screen:
        out.write(session.hud_line() + "\n")
        out.write("Type /help for commands or /status for project status.\n")
    if session.native_session_id:
        out.write(f"Attached native session: {session.native_session_id}\n")
    if session.active_run_id:
        out.write(f"Attached Autopilot run: {session.active_run_id}\n")
    if cfg.initial_prompt:
        parsed = parse_input_line(cfg.initial_prompt)
        if not is_tty and parsed.kind == "prompt" and not cfg.allow_agent_turns:
            out.write("Non-TTY plain prompt ignored without --enable-turns; pass a slash command or --enable-turns.\n")
            out.flush()
            return False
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
        parsed = parse_input_line(raw)
        if not is_tty and parsed.kind == "prompt" and not session.launch_allow_agent_turns:
            out.write("Non-TTY piped text is not sent to a backend without explicit --enable-turns.\n")
            out.flush()
            continue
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
    """Open the terminal console or consume a stream of command input safely."""
    cfg = config or TuiLaunchConfig()
    out = sys.stdout if stdout is None else stdout
    inp = sys.stdin if stdin is None else stdin
    is_tty = bool(getattr(inp, "isatty", lambda: False)()) and bool(getattr(out, "isatty", lambda: False)())
    session = TuiSession(
        state,
        cfg,
        color=is_tty and "NO_COLOR" not in os.environ,
        interactive=is_tty,
    )
    full_screen = (
        is_tty
        and inp is sys.stdin
        and out is sys.stdout
        and importlib.util.find_spec("prompt_toolkit") is not None
    )
    if full_screen:
        startup = StringIO()
        if _emit_startup_header(session, cfg, is_tty=True, out=startup, full_screen=True):
            out.write(startup.getvalue())
            return 0
        return _build_terminal(session, startup.getvalue()).run()
    if _emit_startup_header(session, cfg, is_tty=is_tty, out=out):
        return 0
    if not is_tty and cfg.initial_prompt and inp is sys.stdin:
        return 0
    return _run_stdlib_loop(session, is_tty=is_tty, inp=inp, out=out)
