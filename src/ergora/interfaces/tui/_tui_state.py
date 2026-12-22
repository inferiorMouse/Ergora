"""Terminal launch configuration with strictly separated session and run identities."""

from __future__ import annotations

from dataclasses import dataclass

import ergora.configuration.projects as projects
from ergora.storage.state import State


@dataclass(frozen=True)
class TuiLaunchConfig:
    """Configuration options for initializing a ``TuiSession`` or ``run_tui``."""

    project: str | None = None
    native_session: str | None = None
    supervisor_session: str | None = None
    run_id: str | None = None
    agent_role: str | None = None
    initial_prompt: str | None = None
    banner: bool = False
    allow_shell: bool = False
    allow_agent_turns: bool = False
    turn_timeout: int = 300

    def resolve_project(self, state: State) -> str | None:
        if self.project:
            return self.project
        try:
            items = projects.list_projects(state)
        except Exception:
            return None
        if len(items) == 1:
            return str(items[0].get("id") or "") or None
        return None
