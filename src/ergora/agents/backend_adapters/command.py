"""Configured command and stage protocol execution."""

import json

from ergora.agents.backend_adapters.base import AgentBackend, Invocation
from ergora.configuration import catalog as components


class CommandBackend(AgentBackend):
    authentication = "external"
    guidance = ("Verify the configured command's credentials and protocol separately; doctor does not execute arbitrary argv.",)

    def validate_binding(self, role: str, *, formal: bool = False) -> None:
        super().validate_binding(role, formal=formal)
        if ("protocol" in self.binding and not set(components.ROLE_CAPABILITIES[role]) <=
                set(self.binding.get("capabilities", []))):
            raise ValueError(f"Command lacks capabilities for {role}: {components.ROLE_CAPABILITIES[role]}")
        if formal and self.binding.get("protocol") != "stage-json":
            raise ValueError("Formal stages require command protocol stage-json and capabilities")

    def executable(self) -> str:
        return self.binding["argv"][0]

    def command(self, request: Invocation) -> tuple[list[str], str]:
        prompt = request.user_message
        stdin = prompt
        if self.binding.get("protocol") == "stage-json":
            stdin = json.dumps({"schema_version": 1, "role": request.role, "prompt": prompt,
                                "result_schema": request.schema}, ensure_ascii=False)
        return self.binding["argv"], stdin
