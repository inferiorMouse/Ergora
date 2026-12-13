"""Resolve registered Agent tools to their native backend implementations."""

from pathlib import Path

from ergora.agents.backend_adapters.antigravity import AntigravityBackend
from ergora.agents.backend_adapters.base import AgentBackend
from ergora.agents.backend_adapters.base import Invocation as Invocation
from ergora.agents.backend_adapters.claude import ClaudeCodeBackend
from ergora.agents.backend_adapters.codex import CodexBackend
from ergora.agents.backend_adapters.command import CommandBackend
from ergora.agents.backend_adapters.deepseek import DeepSeekCliBackend, DeepSeekHarnessBackend
from ergora.agents.backend_adapters.miniswe import MiniSweBackend
from ergora.configuration import catalog as components

_BACKENDS = {"codex": CodexBackend, "claude-code": ClaudeCodeBackend,
             "mini-swe-agent": MiniSweBackend, "deepseek-harness": DeepSeekHarnessBackend, "command": CommandBackend,
             "antigravity-cli": AntigravityBackend, "deepseek-cli": DeepSeekCliBackend}


def supported_modes(tool: str) -> tuple[str, ...]:
    """Read the registered backend's exact declared invocation modes without constructing it."""
    component = components.COMPONENTS.get(tool)
    if component is None or component.get("kind") != "agent":
        raise ValueError(f"Unknown agent backend: {tool!r}")
    implementation = component["implementation"]
    return _BACKENDS[implementation].invocation_modes


def enrich_model_catalog(catalog: dict) -> None:
    """Project the registered backends' invocation modes into a routing catalog."""
    for tool, meta in catalog.items():
        meta["invocation_modes"] = list(supported_modes(tool))


def supports_mode(tool: str, mode: str) -> bool:
    """Read the registered backend's mode declaration without constructing it."""
    return mode in supported_modes(tool)


def scoped_mode(requested: str | None, *, external_artifacts: dict | None, repo_view: dict | None) -> str:
    """Resolve a frozen read request before selecting and checking the actual backend."""
    if external_artifacts or repo_view is not None:
        if requested not in (None, "task-mcp", "workspace-task-mcp"):
            raise ValueError(f"Frozen resources require task-mcp and cannot be delivered in {requested} mode")
        return "task-mcp" if requested is None else requested
    return "text-only" if requested is None else requested


def for_binding(binding: dict, configurations: dict | None = None) -> AgentBackend:
    if not isinstance(binding, dict):
        raise ValueError("Invalid run binding")
    tool = binding.get("tool")
    component = components.COMPONENTS.get(tool) if isinstance(tool, str) else None
    implementation = component.get("implementation") if component and component.get("kind") == "agent" else None
    if not isinstance(implementation, str) or implementation not in _BACKENDS:
        raise ValueError("Invalid run binding")
    return _BACKENDS[implementation](binding, (configurations or {}).get(implementation, {}))


def attach_inference_routing(admission: dict, *, mode: str, codex_config: Path | str | None = None,
                             for_receipt: bool = False) -> dict:
    """Attach the backend's inference routing diagnostics without running a model."""
    routing = for_binding(admission["binding"], {"codex": {"config": codex_config}}).inference_routing(mode)
    if routing is not None:
        if for_receipt:
            # Keep paths, provider strings, and parent environment details out of persistent receipts.
            receipt = {field: routing[field] for field in
                       ("source", "user_config_ignored", "ambient_user_config_detected") if field in routing}
            if routing.get("ambient_custom_provider_ignored"):
                receipt["ambient_custom_provider_ignored"] = True
            routing = {**receipt, "basis": "composition-admission"}
        admission["inference_routing"] = routing
    return admission
