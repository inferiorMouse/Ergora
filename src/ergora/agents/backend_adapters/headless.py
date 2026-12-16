"""Shared process and event helpers for native headless CLIs."""

import json
import sys
from collections.abc import Iterable
from pathlib import Path

from ergora.agents.backend_adapters.base import AgentBackend
from ergora.runtime import processes


def read_events(output: Path):
    with (output / "stdout.txt").open(encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                yield json.loads(line)


def headless_turn(events: Iterable[object], event_key: str, opening_name: str, terminal_name: str, *, interrupted: bool = False) -> tuple[dict, dict]:
    opening = None
    terminal = None
    for event in events:
        if not isinstance(event, dict):
            raise ValueError("Headless output contains an invalid event")
        kind = event.get(event_key)
        if kind == opening_name:
            if opening is not None or terminal is not None:
                raise ValueError("Headless output contains more than one invocation")
            opening = event
        elif kind == terminal_name:
            if opening is None or terminal is not None:
                raise ValueError("Headless output contains an unexpected terminal event")
            terminal = event
    if opening is None or (terminal is None and not interrupted):
        raise ValueError("Headless output has no complete invocation and terminal event")
    return opening, terminal or {}


def check_headless_cwd(observed: object, request_cwd: Path) -> None:
    if not isinstance(observed, str) or Path(observed) != request_cwd.resolve():
        raise ValueError("Headless output does not report the original working directory")


class HeadlessCliBackend(AgentBackend):
    default_executable: str

    def executable(self) -> str:
        return self.binding.get("executable", self.default_executable)

    def check_invocation(self) -> None:
        if sys.platform != "linux":
            raise ValueError(f"{self.binding['tool']} native invocation requires Linux or WSL2")

    def probe_commands(self, cwd: Path) -> list[tuple[str, list[str]]]:
        return [("version", [processes.resolve_program(self.executable(), cwd), "--version"])]
