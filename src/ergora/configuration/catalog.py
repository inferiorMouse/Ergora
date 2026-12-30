"""Built-in component descriptions, shared by configuration consumers."""

import json
from copy import deepcopy

from ergora._paths import DATA_ROOT

_manifest = json.loads((DATA_ROOT / "components.json").read_text(encoding="utf-8"))
if _manifest["schema_version"] != 1:
    raise ValueError("Unsupported built-in component catalog version")
LAYERS = _manifest["layers"]
COMPONENTS = _manifest["components"]
INSTALLATION_PROFILES = _manifest["installation_profiles"]
ROLE_CAPABILITIES = {layer: definition["requires"] for layer, definition in LAYERS.items()
                     if definition["kind"] == "agent"}
GENERAL_CAPABILITIES = sorted({capability for required in ROLE_CAPABILITIES.values() for capability in required})
TOOL_CAPABILITIES = {tool: definition["capabilities"] for tool, definition in COMPONENTS.items()
                     if definition["kind"] == "agent" and not definition.get("declared_capabilities")}
DEFAULT_BINDINGS = {layer: definition["default_binding"] for layer, definition in LAYERS.items()}

# Default support bindings when a project does not override a non-agent layer.
_DEFAULT_SUPPORT_BINDINGS = {
    "memory": {"tool": "sqlite"}, "optimizer": {"tool": "manual"},
    "research": {"tool": "urls"}, "scheduler": {"tool": "manual"},
    "tracker": {"tool": "manual"},
}


def resolve_binding(project: dict, layer: str) -> dict:
    if layer not in LAYERS:
        raise ValueError(f"Unknown project layer: {layer}")
    if layer in project["bindings"]:
        binding = project["bindings"][layer]
        source = {"kind": "project", "path": f"bindings.{layer}"}
    elif LAYERS[layer]["kind"] == "agent":
        binding = project["bindings"]["implementer"]
        if binding.get("reasoning_effort") == "persistent":
            binding = {key: value for key, value in binding.items() if key != "reasoning_effort"}
        source = {"kind": "inherited", "path": "bindings.implementer"}
    else:
        binding = _DEFAULT_SUPPORT_BINDINGS[layer]
        source = {"kind": "default", "path": f"default-bindings.{layer}"}
    return {"binding": deepcopy(binding), "source": source}


def _choices(layer: str) -> list[str]:
    definition = LAYERS[layer]
    if definition["kind"] == "agent":
        return [tool for tool, component in COMPONENTS.items() if component["kind"] == "agent"
                and (component.get("declared_capabilities") or
                     set(definition["requires"]) <= set(component["capabilities"]))]
    return [tool for tool, component in COMPONENTS.items() if layer in component["layers"]]


CATALOG = {layer: _choices(layer) for layer in LAYERS}
CHOICES = {role: CATALOG[role] for role in ROLE_CAPABILITIES}


def _load_tool_effort_specs() -> dict[str, tuple[str, tuple[str, ...]]]:
    specs: dict[str, tuple[str, tuple[str, ...]]] = {}
    for tool, component in COMPONENTS.items():
        if component["kind"] != "agent":
            continue
        properties = component.get("configuration", {}).get("properties", {})
        for field in ("reasoning_effort", "effort"):
            enum = properties.get(field, {}).get("enum")
            if isinstance(enum, list) and enum:
                specs[tool] = (field, tuple(enum))
                break
    return specs


TOOL_EFFORT_SPECS: dict[str, tuple[str, tuple[str, ...]]] = _load_tool_effort_specs()
# Workflow-mode values accepted by a CLI's effort option that are not linear reasoning tiers.
_NON_LINEAR_EFFORT_MODES: dict[str, frozenset[str]] = {
    "codex": frozenset({"persistent"}),
    "claude-code": frozenset({"ultracode"}),
}
CODEX_PERSISTENT_MODEL = "gpt-6.3-astra"
# Empirically verified agy 1.5.22 fixed-effort model families (ordered lowest -> highest).
# Shared single source of truth for minimum-floor validation and backend invocation checks.
ANTIGRAVITY_FIXED_EFFORT_FAMILIES: dict[str, tuple[str, ...]] = {
    "gemini-4-neon": ("low", "medium", "high", "xhigh"),
    "gemini-4-hydrogen": ("low", "medium", "high", "xhigh"),
    "gemini-4-carbon": ("low", "medium", "high"),
}
# Standard cross-provider floor cap when target antigravity-cli model is omitted or generic.
_CROSS_PROVIDER_EFFORT_CAP: dict[str, str] = {
    "antigravity-cli": "xhigh",
}


def antigravity_model_effort_info(model: str) -> tuple[str, str] | None:
    """Return (fixed_tier, family_max_tier) for known fixed-effort agy slugs, else None."""
    family, separator, variant = model.strip().rpartition("-")
    if not separator:
        return None
    tiers = ANTIGRAVITY_FIXED_EFFORT_FAMILIES.get(family)
    if tiers is None or variant not in tiers:
        return None
    return variant, tiers[-1]


def minimum_effort_model(minimum: dict, effort: str | None) -> str:
    """Select a fixed-tier sibling at or above the declared floor when available."""
    model = minimum["model"]
    if minimum.get("tool") != "antigravity-cli":
        return model
    info = antigravity_model_effort_info(model)
    if info is None or not isinstance(effort, str):
        return model
    family = model.strip().rpartition("-")[0]
    tiers = ANTIGRAVITY_FIXED_EFFORT_FAMILIES[family]
    floor = minimum.get("effort")
    if floor not in tiers or effort not in tiers or tiers.index(effort) < tiers.index(floor):
        return model
    return f"{family}-{effort}"


def validate_antigravity_model_effort(model: str | None, effort: str | None) -> None:
    """Reject explicit Antigravity effort values that conflict with a fixed-effort model slug."""
    if not isinstance(model, str) or not isinstance(effort, str):
        return
    clean_model = model.strip()
    clean_effort = effort.strip()
    if not clean_model or not clean_effort:
        return
    fixed = antigravity_model_effort_info(clean_model)
    if fixed is not None and clean_effort != fixed[0]:
        raise ValueError(
            f"Antigravity model {clean_model!r} conflicts with --effort={clean_effort}. "
            f"Use --effort={fixed[0]} or omit --effort."
        )


def _cross_provider_effort_cap(target_tool: str, model: object) -> str | None:
    """Return the cross-provider floor cap for target_tool and optional model."""
    if target_tool == "antigravity-cli":
        if isinstance(model, str):
            info = antigravity_model_effort_info(model)
            if info is not None:
                return info[1]
        return _CROSS_PROVIDER_EFFORT_CAP["antigravity-cli"]
    return _CROSS_PROVIDER_EFFORT_CAP.get(target_tool)


def tool_effort_spec(tool: str) -> tuple[str, tuple[str, ...]] | None:
    """Return (effort_field, supported_values) derived from components.json for an agent tool."""
    return TOOL_EFFORT_SPECS.get(tool)


def binding_effort(binding: dict) -> str | None:
    """Read the selected native effort, including an effort fixed by the model ID."""
    tool = binding.get("tool", "")
    spec = tool_effort_spec(tool)
    if spec and spec[0] in binding:
        return binding[spec[0]]
    if tool == "antigravity-cli" and isinstance(binding.get("model"), str):
        fixed = antigravity_model_effort_info(binding["model"])
        return fixed[0] if fixed else None
    return None


def validate_effort_mode(binding: dict) -> None:
    """Persistent reasoning is qualified for a specific CLI route, independent of fixed tiers."""
    if binding.get("reasoning_effort") != "persistent" and binding.get("effort") != "persistent":
        return
    if (binding.get("tool") != "codex" or binding.get("model") != CODEX_PERSISTENT_MODEL
            or binding.get("reasoning_effort") != "persistent"):
        raise ValueError(f"Persistent reasoning requires explicit Codex model {CODEX_PERSISTENT_MODEL}")


def _linear_effort_spec(tool: str) -> tuple[str, tuple[str, ...]] | None:
    """Return (effort_field, linear_tiers) excluding non-linear workflow modes."""
    spec = tool_effort_spec(tool)
    if spec is None:
        return None
    field, values = spec
    excluded = _NON_LINEAR_EFFORT_MODES.get(tool, frozenset())
    linear = tuple(value for value in values if value not in excluded)
    return (field, linear) if linear else None


def _parse_agent_minimum(minimum: object) -> tuple[str, str, str, tuple[str, ...], str]:
    """Validate and normalize invocation_minimum into (tool, model, effort_field, linear_supported, floor)."""
    if not isinstance(minimum, dict):
        raise ValueError("Invalid Agent invocation minimum")
    if "tool" in minimum:
        min_tool = minimum["tool"]
        if not isinstance(min_tool, str):
            raise ValueError("Invalid Agent invocation minimum")
        spec = _linear_effort_spec(min_tool)
        if spec is None:
            raise ValueError("Invalid Agent invocation minimum")
        effort_field, supported = spec
        expected_keys = {"tool", "model", effort_field}
    else:
        min_tool = "codex"
        spec = _linear_effort_spec("codex")
        if spec is None:
            raise RuntimeError("Codex linear effort specification is required")
        effort_field, supported = spec
        expected_keys = {"model", effort_field}
    if set(minimum) != expected_keys:
        raise ValueError("Invalid Agent invocation minimum")
    model = minimum["model"]
    floor = minimum[effort_field]
    if (
        not isinstance(model, str)
        or not model.strip()
        or "\0" in model
        or floor not in supported[1:]
    ):
        raise ValueError("Invalid Agent invocation minimum")
    return min_tool, model, effort_field, supported, floor


def _agent_route_label(binding: object) -> str:
    tool, model = (binding.get("tool"), binding.get("model")) if isinstance(binding, dict) else (None, None)
    return f"{tool or '(unspecified tool)'}:{model or '(default model)'}"


def _require_agent_effort(binding: dict, effort_field: str, supported: tuple[str, ...], floor: str) -> None:
    effort = binding_effort(binding)
    if effort == "persistent":
        # The model and any provider change have already been checked.
        return
    if effort not in supported or supported.index(effort) < supported.index(floor):
        raise ValueError(
            f"Agent invocation got {effort!r} on {_agent_route_label(binding)}, requires {effort_field} at least {floor}"
        )


def _switched_effort_spec(
    target_tool: str,
    model: str | None,
    min_tool: str,
    min_floor: str,
) -> tuple[str, tuple[str, ...], str] | None:
    spec = _linear_effort_spec(target_tool)
    if spec is None:
        return None
    effort_field, supported = spec
    effective_floor = min_floor if min_floor in supported else supported[-1]
    if target_tool != min_tool:
        cap = _cross_provider_effort_cap(target_tool, model)
        if cap is not None and cap in supported and supported.index(effective_floor) > supported.index(cap):
            effective_floor = cap
    return effort_field, supported, effective_floor


def switched_minimum_effort(target_tool: str, model: str | None, minimum: dict | None) -> tuple[str, str] | None:
    """Return ``(effort_field, effective_floor)`` required when switching from ``minimum`` onto ``target_tool``."""
    if minimum is None:
        return None
    min_tool, _, _, _, min_floor = _parse_agent_minimum(minimum)
    resolved = _switched_effort_spec(target_tool, model, min_tool, min_floor)
    return (resolved[0], resolved[2]) if resolved is not None else None


def _validate_switched_agent_minimum(binding: dict, min_tool: str, min_floor: str) -> None:
    target_tool = binding["tool"]
    model = binding.get("model")
    resolved = _switched_effort_spec(target_tool, model if isinstance(model, str) else None, min_tool, min_floor)
    if resolved is None:
        return
    effort_field, supported, effective_floor = resolved
    _require_agent_effort(binding, effort_field, supported, effective_floor)
    if target_tool == "antigravity-cli" and isinstance(model, str):
        info = antigravity_model_effort_info(model)
        if info is not None and info[0] in supported and supported.index(info[0]) < supported.index(effective_floor):
            raise ValueError(
                f"Agent invocation got model tier {info[0]!r} on {_agent_route_label(binding)}, "
                f"requires Antigravity model tier at least {effective_floor}"
            )


def validate_agent_minimum(
    binding: object,
    minimum: dict | None,
    *,
    allow_provider_switch: bool = False,
) -> None:
    """Check a definition's explicit floor without probing or substituting a model."""
    if isinstance(binding, dict):
        validate_effort_mode(binding)
    if minimum is None:
        return
    min_tool, min_model, min_effort_field, min_supported, min_floor = _parse_agent_minimum(minimum)
    if allow_provider_switch:
        if not isinstance(binding, dict) or not isinstance(binding.get("tool"), str):
            raise ValueError(
                f"Agent invocation minimum got {_agent_route_label(binding)}, requires a valid tool binding "
                f"that satisfies {min_tool}:{min_model} with {min_effort_field} at least {min_floor}"
            )
        _validate_switched_agent_minimum(binding, min_tool, min_floor)
        return
    if (not isinstance(binding, dict) or binding.get("tool") != min_tool
            or binding.get("model") != minimum_effort_model(minimum, binding_effort(binding))):
        provider_label = "Codex" if min_tool == "codex" else min_tool
        raise ValueError(
            f"Agent invocation minimum got {_agent_route_label(binding)}, "
            f"requires explicit {provider_label} model {min_model} with {min_effort_field} at least {min_floor}"
            " (pass --allow-provider-switch with --backend-reason to authorize a cross-provider or alternate-model override)"
        )
    _require_agent_effort(binding, min_effort_field, min_supported, min_floor)


def configuration(layer: str, tool: str, platform: str) -> dict:
    """Copy the binding structure and resolve display-only defaults for this view."""
    component = COMPONENTS[tool]
    schema = deepcopy(component["configuration"])
    for name, field in schema["properties"].items():
        platform_defaults = field.pop("x-ergora-platform-defaults", {})
        if platform in platform_defaults:
            field["default"] = platform_defaults[platform]
        enum_platforms = field.pop("x-ergora-enum-platforms", {})
        if enum_platforms:
            field["enum"] = [value for value in field["enum"]
                             if value not in enum_platforms or platform in enum_platforms[value]]
        if name == "capabilities" and component.get("declared_capabilities"):
            field["default"] = list(ROLE_CAPABILITIES[layer])
    return schema
