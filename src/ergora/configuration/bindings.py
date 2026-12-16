"""Validate project layer bindings using their component and domain contracts."""

import re
from pathlib import Path

from ergora.configuration import catalog as components
from ergora.configuration import validation as contracts
from ergora.configuration.catalog import CATALOG
from ergora.storage.urls import parse_http_url, parse_proxy_policy, require_public_host

_TRACKER_APIS = {
    "github": "https://api.github.com",
    "gitlab": "https://gitlab.com/api/v4",
}


def _check_http_url(url_text: str, *, error_message: str, loopback_http_only: bool = False) -> None:
    try:
        url = parse_http_url(url_text)
    except ValueError:
        raise ValueError(error_message) from None
    if loopback_http_only and url.scheme == "http" and not url.is_loopback:
        raise ValueError(error_message)


def validate_agent_binding(role: str, binding: dict, *, formal: bool = False) -> None:
    """Validate an agent role binding without importing backend runtime adapters."""
    tool = binding.get("tool")
    if role not in components.CHOICES or tool not in components.CHOICES[role]:
        raise ValueError(f"Agent {tool!r} does not support role {role}; choices: {components.CHOICES.get(role, ())}")
    # Validate secret-bearing URL input before schema diagnostics can quote it.
    if tool == "deepseek-harness" and "base_url" in binding:
        _check_http_url(
            binding["base_url"],
            error_message="DeepSeek base_url requires HTTP(S), without credentials, query or fragment",
        )
    contracts.validate(binding, components.COMPONENTS[tool]["configuration"], f"{role} binding")
    if tool == "antigravity-cli":
        components.validate_antigravity_model_effort(binding.get("model"), binding.get("effort"))
    elif tool == "command":
        if "protocol" in binding and not set(components.ROLE_CAPABILITIES[role]) <= set(binding.get("capabilities", [])):
            raise ValueError(f"Command lacks capabilities for {role}: {components.ROLE_CAPABILITIES[role]}")
        if formal and binding.get("protocol") != "stage-json":
            raise ValueError("Formal stages require command protocol stage-json and capabilities")


def validate_kernel_binding(binding: dict) -> None:
    """Validate a kernel layer binding without importing kernel runtime helpers."""
    tool = binding.get("tool")
    if tool not in CATALOG["kernel"]:
        raise ValueError("Kernel tool must be manual or forgekernel")
    contracts.validate(binding, components.COMPONENTS[tool]["configuration"], "kernel binding")
    if tool == "manual":
        return
    for name in ("checkout", "python", "task"):
        if not Path(binding[name]).expanduser().is_absolute():
            raise ValueError(f"ForgeKernel {name} must be an absolute path")


def validate_tracker_binding(binding: dict) -> None:
    """Validate a GitHub or GitLab issue-tracker binding without constructing an HTTP client."""
    tool = binding.get("tool")
    if tool not in _TRACKER_APIS:
        raise ValueError("Select a GitHub or GitLab tracker binding to read issues")
    api = binding.get("api_url", _TRACKER_APIS[tool])
    _check_http_url(
        api,
        error_message="Tracker API requires HTTPS (HTTP only on loopback), without credentials, query or fragment",
        loopback_http_only=True,
    )
    contracts.validate(binding, components.COMPONENTS[tool]["configuration"], "tracker binding")
    parse_proxy_policy(binding)
    allowed = {"tool", "project", "api_url", "token_env", "no_proxy", "proxy_url", "proxy_mode"} | ({"api_version"} if tool == "github" else set())
    project = binding.get("project")
    if (
        set(binding) - allowed
        or not isinstance(project, str)
        or len(project) > 300
        or not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+", project)
        or (tool == "github" and len(project.split("/")) != 2)
        or any(part in (".", "..") for part in project.split("/"))
    ):
        raise ValueError("Tracker project must name an ordinary repository namespace")
    for name, pattern in (("token_env", r"[A-Za-z_][A-Za-z0-9_]*"), ("api_version", r"[0-9]{4}-[0-9]{2}-[0-9]{2}")):
        if name in binding and (not isinstance(binding[name], str) or not re.fullmatch(pattern, binding[name])):
            raise ValueError("Invalid tracker configuration field: " + name)


def development_snapshot(project: dict, configuration: dict) -> dict:
    """Freeze the four selectable development roles under one effective configuration."""
    roles = ("inspector", "planner", "implementer", "reviewer")
    selection = {
        "schema_version": 1,
        "reference_project": project["id"],
        "project_revision": project["revision"],
        "bindings": {role: configuration["layers"][role]["binding"] for role in roles},
        "configuration": configuration,
    }
    for role, binding in selection["bindings"].items():
        validate_agent_binding(role, binding, formal=True)
    return selection


def _validate_transport(binding: dict) -> None:
    parse_proxy_policy(binding)
    if binding["tool"] == "search-endpoint":
        endpoint = parse_http_url(binding.get("endpoint", ""))
        private = binding.get("allow_private") is True
        if endpoint.scheme != "https" and not (private and endpoint.is_loopback):
            raise ValueError("Search endpoint requires HTTPS")
        if not private:
            require_public_host(endpoint.hostname)


def validate_binding(layer: str, binding: dict) -> None:
    if layer not in CATALOG or not isinstance(binding, dict) or binding.get("tool") not in CATALOG[layer]:
        raise ValueError(f"Unsupported layer/tool: {layer}; choices: {CATALOG.get(layer, [])}")
    tool = binding["tool"]
    if layer in components.ROLE_CAPABILITIES:
        validate_agent_binding(layer, binding)
        return
    if layer == "kernel":
        validate_kernel_binding(binding)
        return
    if components.COMPONENTS[tool]["kind"] == "issue-tracker":
        validate_tracker_binding(binding)
        return
    if layer in ("research", "memory"):
        _validate_transport(binding)
    if tool == "reme" and "endpoint" in binding:
        _check_http_url(
            binding["endpoint"],
            error_message="ReMe endpoint requires HTTPS (HTTP only on loopback), without credentials, query or fragment",
            loopback_http_only=True,
        )
    contracts.validate(binding, components.COMPONENTS[tool]["configuration"], f"{layer} binding")
    if tool == "reme" and "token_env" in binding and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", binding["token_env"]):
        raise ValueError("token_env must name an environment variable")
