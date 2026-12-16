"""Native mini-swe-agent driver commands."""

import json
import subprocess
import sys
from pathlib import Path

from ergora._paths import DATA_ROOT
from ergora.agents.backend_adapters.base import AgentBackend, Invocation, ProviderMetrics, fields, unique_model
from ergora.runtime.process import processes
from ergora.storage.assets import parse_json


class MiniSweBackend(AgentBackend):
    telemetry_artifact = "trajectory.json"
    telemetry_in_protocol = True

    @staticmethod
    def provider_metrics(raw: bytes) -> ProviderMetrics:
        trajectory = fields(parse_json(raw.decode(), "mini-swe-agent trajectory", finite=True, bounded=True))
        models = []
        for message in trajectory.get("messages", []):
            response = fields(fields(message).get("extra")).get("response")
            if isinstance(response, dict):
                models.append(response.get("model"))
        # LiteLLM's serialized responses do not identify the provenance of normalized
        # token counters. Only the returned model identity can be observed here.
        return ProviderMetrics(unique_model(models))

    def executable(self) -> str:
        return self.binding.get("python", sys.executable)

    def check_invocation(self) -> None:
        if sys.platform != "linux":
            raise ValueError("This mini-swe-agent driver requires Linux/bash; use WSL2")

    def available(self, cwd: Path) -> bool:
        if sys.platform != "linux":
            return False
        try:
            program = processes.resolve_program(self.executable(), cwd)
            result = subprocess.run([program, "-c", "import importlib.util;raise SystemExit(0 if importlib.util.find_spec('minisweagent') else 1)"],
                                    cwd=cwd, capture_output=True, timeout=5)
        except (OSError, ValueError, subprocess.SubprocessError):
            return False
        return result.returncode == 0

    def command(self, request: Invocation) -> tuple[list[str], str]:
        document = {"binding": self.binding, "prompt": request.prompt, "cwd": str(request.cwd),
                    "timeout": request.timeout, "trajectory": str(request.protocol / "trajectory.json")}
        path = request.protocol / "request.json"
        path.write_text(json.dumps(document), encoding="utf-8", newline="\n")
        return [self.executable(), str(DATA_ROOT / "drivers/mini.py"), str(path)], ""

    def probe_commands(self, cwd: Path) -> list[tuple[str, list[str]]]:
        return [("version", [self.executable(), "-c",
                "from importlib.metadata import version; print(version('mini-swe-agent'))"])]
