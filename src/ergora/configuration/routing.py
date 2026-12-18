"""Multi-agent backend & model routing matrix, previews, and atomic switching."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

import ergora.configuration.bindings as layer_bindings
import ergora.configuration.projects as projects
from ergora.configuration import catalog as components
from ergora.configuration import role_contracts
from ergora.storage.state import State

_ALL_AGENT_ROLES: tuple[str, ...] = tuple(
    role
    for role, _meta in sorted(
        ((name, meta) for name, meta in components.LAYERS.items() if meta["kind"] == "agent"),
        key=lambda item: item[1]["display_order"],
    )
)

def _model_catalog_entry(
    tool: str,
    *,
    provider_family: str,
    supports_model: bool,
    suggested_models: list[str],
) -> dict[str, Any]:
    spec = components.tool_effort_spec(tool)
    return {
        "provider_family": provider_family,
        "supports_model": supports_model,
        "effort_field": spec[0] if spec is not None else None,
        "effort_choices": list(spec[1]) if spec is not None else [],
        "suggested_models": suggested_models,
    }


_DEFAULT_ANTIGRAVITY_MODEL = "gemini-4-neon-xhigh"


MODEL_CATALOG: dict[str, dict[str, Any]] = {
    "codex": _model_catalog_entry(
        "codex",
        provider_family="gpt",
        supports_model=True,
        suggested_models=[components.CODEX_PERSISTENT_MODEL, "gpt-6.2-sol", "gpt-5.4", "gpt-5.3-codex", "o3"],
    ),
    "claude-code": _model_catalog_entry(
        "claude-code",
        provider_family="claude",
        supports_model=True,
        suggested_models=["claude-opus-4-6", "claude-sonnet-4-6", "claude-haiku-4-5"],
    ),
    "antigravity-cli": _model_catalog_entry(
        "antigravity-cli",
        provider_family="gemini",
        supports_model=True,
        suggested_models=[_DEFAULT_ANTIGRAVITY_MODEL, "gemini-2.5-pro", "gemini-2.5-flash"],
    ),
    "pi": _model_catalog_entry(
        "pi",
        provider_family="multi",
        supports_model=True,
        suggested_models=components.COMPONENTS["pi"]["configuration"]["properties"]["model"]["examples"],
    ),
    "deepseek-cli": _model_catalog_entry(
        "deepseek-cli",
        provider_family="deepseek",
        supports_model=False,
        suggested_models=[],
    ),
    "deepseek-harness": _model_catalog_entry(
        "deepseek-harness",
        provider_family="deepseek",
        supports_model=True,
        suggested_models=["deepseek-reasoner", "deepseek-chat"],
    ),
}


def model_family(model: object, *, tool: object = None) -> str | None:
    """Identify observed families, using tool identity only for fixed-model adapters."""
    if model is None or (isinstance(model, str) and not model.strip()):
        entry = MODEL_CATALOG.get(tool) if isinstance(tool, str) else None
        return entry["provider_family"] if entry and entry["supports_model"] is False else None
    if not isinstance(model, str):
        return None
    prefix = model.strip().lower().rsplit("/", 1)[-1].partition("-")[0]
    if prefix in ("gpt", "o1", "o3", "o4"):
        return "gpt"
    return prefix if prefix in ("gemini", "claude", "deepseek") else None


def model_catalog() -> dict[str, dict[str, Any]]:
    """Return an isolated copy of backend model and effort suggestions."""
    return deepcopy(MODEL_CATALOG)


def _template_role_index() -> dict[str, list[str]]:
    membership: dict[str, list[str]] = {role: [] for role in _ALL_AGENT_ROLES}
    for kind in role_contracts.TEMPLATES:
        contract = role_contracts.agent_contract(kind)
        for role in contract["agents"]:
            if role in membership:
                membership[role].append(kind)
    return membership


def template_roles(template: str | None = None) -> tuple[str, ...]:
    """Return ordered agent roles belonging to a workflow template, or all agent roles."""
    if template is None:
        return _ALL_AGENT_ROLES
    if template not in role_contracts.TEMPLATES:
        raise ValueError(f"Unknown template: {template}; choices: {role_contracts.TEMPLATES}")
    contract_roles = set(role_contracts.agent_contract(template)["agents"])
    return tuple(role for role in _ALL_AGENT_ROLES if role in contract_roles)


def apply_tool_effort(binding: dict[str, Any], effort: str) -> dict[str, Any]:
    """Return a copy of binding with effort mapped to the backend's native field."""
    if not isinstance(effort, str) or not effort.strip():
        raise ValueError("Effort level must be a non-empty string")
    tool = binding.get("tool")
    meta = MODEL_CATALOG.get(str(tool))
    effort_field = meta["effort_field"] if meta else None
    if not effort_field:
        raise ValueError(f"Backend {tool!r} does not accept a reasoning effort setting")
    updated = deepcopy(binding)
    updated[effort_field] = effort.strip()
    return updated


def parse_tool_kv(spec: str, *, label: str) -> tuple[str, str]:
    """Parse ``tool=value`` CLI options cleanly."""
    if "=" not in spec:
        raise ValueError(f"Invalid {label} specification {spec!r}; expected tool=value")
    tool, value = spec.split("=", 1)
    tool, value = tool.strip(), value.strip()
    if tool not in components.COMPONENTS or components.COMPONENTS[tool]["kind"] != "agent":
        raise ValueError(f"Unknown agent backend in {label}: {tool!r}")
    if not value:
        raise ValueError(f"Empty value in {label} specification for {tool!r}")
    return tool, value


def parse_role_spec(spec: str) -> tuple[str, dict[str, Any]]:
    """Parse ``role=tool[:model[:effort]]`` into a validated ``(role, binding)`` pair."""
    if "=" not in spec:
        raise ValueError(f"Invalid role specification {spec!r}; expected role=tool[:model[:effort]]")
    role, raw_target = spec.split("=", 1)
    role = role.strip()
    if role not in components.ROLE_CAPABILITIES:
        raise ValueError(f"Unknown agent role: {role!r}; choices: {sorted(components.ROLE_CAPABILITIES)}")
    raw_tool, _, target = raw_target.partition(":")
    tool = raw_tool.strip()
    if not tool:
        raise ValueError(f"Missing backend tool in role specification: {spec!r}")
    binding: dict[str, Any] = {"tool": tool}
    model, _, effort = target.partition(":")
    if tool == "pi" and effort:
        # Custom pi IDs can include a colon, e.g. a router's ":free" model variant.
        model, _, effort = target.rpartition(":")
        if effort.strip() and effort.strip() not in MODEL_CATALOG[tool]["effort_choices"]:
            model, effort = target, ""
    if model.strip():
        binding["model"] = model.strip()
    if effort.strip():
        binding = apply_tool_effort(binding, effort.strip())
    layer_bindings.validate_agent_binding(role, binding)
    return role, binding


def _apply_tool_overrides(
    binding: dict[str, Any],
    *,
    tool_models: dict[str, str] | None,
    tool_efforts: dict[str, str] | None,
) -> dict[str, Any]:
    updated = deepcopy(binding)
    tool = str(updated.get("tool", ""))
    if tool_models and tool in tool_models:
        model = tool_models[tool]
        if not isinstance(model, str) or not model.strip():
            raise ValueError(f"Model override for {tool!r} must be a non-empty string")
        updated["model"] = model.strip()
    if tool_efforts and tool in tool_efforts:
        updated = apply_tool_effort(updated, tool_efforts[tool])
    return updated


def _selected_roles(template: str | None, allowed_roles: Collection[str] | None) -> tuple[str, ...]:
    roles = template_roles(template)
    if allowed_roles is None:
        return roles
    if template is not None:
        raise ValueError("Select a template or preset exclusively")
    if not allowed_roles or set(allowed_roles) - set(roles):
        raise ValueError("Preset lacks a complete set of configurable Agent roles")
    return tuple(role for role in roles if role in allowed_roles)


def role_matrix(state: State, project_id: str, *, template: str | None = None,
                allowed_roles: Collection[str] | None = None) -> dict[str, Any]:
    """Return the project's current per-role backend/model matrix for CLI, TUI, and Web Console."""
    project = state.project(project_id)
    config = projects.effective_configuration(project)
    selected_roles = _selected_roles(template, allowed_roles)
    membership = _template_role_index()
    rows = []
    for role in selected_roles:
        layer_meta = components.LAYERS[role]
        resolved = config["layers"][role]
        rows.append(
            {
                "role": role,
                "title": layer_meta["title"],
                "description": layer_meta["description"],
                "icon": layer_meta["icon"],
                "binding": resolved["binding"],
                "source": resolved["source"],
                "validation": resolved["validation"],
                "templates": membership[role],
                "compatible_tools": list(components.CHOICES[role]),
            }
        )
    return {
        "schema_version": 1,
        "project": {key: project[key] for key in ("id", "repo", "revision")},
        "template": template,
        "templates": list(role_contracts.TEMPLATES),
        "roles": rows,
        "model_catalog": deepcopy(MODEL_CATALOG),
    }


def _preview_digest(project_id: str, expected_revision: int, resolved_bindings: dict[str, dict[str, Any]]) -> str:
    canonical = json.dumps(
        {
            "schema_version": 1,
            "project": project_id,
            "expected_revision": expected_revision,
            "resolved_bindings": resolved_bindings,
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _validate_override_map(mapping: dict[str, str] | None, *, label: str) -> None:
    if mapping is None:
        return
    if not isinstance(mapping, dict):
        raise ValueError(f"{label} must be a JSON object mapping tool name to string value")
    for tool, value in mapping.items():
        if tool not in components.COMPONENTS or components.COMPONENTS[tool]["kind"] != "agent":
            raise ValueError(f"Unknown agent backend in {label}: {tool!r}")
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Invalid {label} value for {tool!r}")


@dataclass(frozen=True)
class RoleSwitchRequest:
    """Validated inputs for previewing an atomic multi-role binding update."""

    expected_revision: int
    template: str | None = None
    bindings: dict[str, dict[str, Any]] | None = None
    tool_models: dict[str, str] | None = None
    tool_efforts: dict[str, str] | None = None
    allowed_roles: Collection[str] | None = None


@dataclass(frozen=True)
class LeafBindingRequest:
    """Explicit backend/model selection inputs for one composition leaf."""

    backend: str | None = None
    model: str | None = None
    effort: str | None = None
    use_project_bindings: bool = False
    binding_override: dict[str, Any] | None = None


def _validate_explicit_role_bindings(
    bindings: dict[str, dict[str, Any]],
    *,
    allowed_roles: set[str] | None,
    template: str | None,
    tool_models: dict[str, str] | None,
    tool_efforts: dict[str, str] | None,
) -> dict[str, dict[str, Any]]:
    if not isinstance(bindings, dict):
        raise ValueError("Role bindings must be a JSON object mapping role names to bindings")
    validated: dict[str, dict[str, Any]] = {}
    for role, raw_binding in bindings.items():
        if role not in components.ROLE_CAPABILITIES:
            raise ValueError(f"Unknown agent role: {role}")
        if allowed_roles is not None and role not in allowed_roles:
            if template is None:
                raise ValueError(f"Role {role!r} is outside preset")
            raise ValueError(f"Role {role!r} does not belong to template {template!r}")
        if not isinstance(raw_binding, dict):
            raise ValueError(f"Role binding for {role} must be a JSON object")
        updated = _apply_tool_overrides(raw_binding, tool_models=tool_models, tool_efforts=tool_efforts)
        layer_bindings.validate_agent_binding(role, updated)
        validated[role] = updated
    return validated


def _resolve_requested_roles(project: dict[str, Any], request: RoleSwitchRequest) -> dict[str, dict[str, Any]]:
    selected = _selected_roles(request.template, request.allowed_roles)
    resolved: dict[str, dict[str, Any]] = {}
    if request.bindings is not None:
        resolved.update(
            _validate_explicit_role_bindings(
                request.bindings,
                allowed_roles=set(selected),
                template=request.template,
                tool_models=request.tool_models,
                tool_efforts=request.tool_efforts,
            )
        )
    if not resolved and (request.tool_models or request.tool_efforts):
        for role in selected:
            current = components.resolve_binding(project, role)["binding"]
            updated = _apply_tool_overrides(
                current, tool_models=request.tool_models, tool_efforts=request.tool_efforts
            )
            layer_bindings.validate_agent_binding(role, updated)
            resolved[role] = updated
    if not resolved:
        raise ValueError("Provide explicit role bindings or tool overrides to preview")
    return resolved


def preview_role_bindings(state: State, project_id: str, request: RoleSwitchRequest) -> dict[str, Any]:
    """Compute a zero-write diff and deterministic preview SHA-256 for multi-role switching."""
    if type(request.expected_revision) is not int or request.expected_revision < 1:
        raise ValueError("Expected project revision must be a positive integer")
    _validate_override_map(request.tool_models, label="tool_models")
    _validate_override_map(request.tool_efforts, label="tool_efforts")
    project = state.project(project_id)
    if project["revision"] != request.expected_revision:
        raise ValueError("Project revision changed; reload before previewing")
    if project.get("registration", {}).get("status") == "pending":
        raise ValueError("Project registration is pending; resume it before changing bindings")

    resolved = _resolve_requested_roles(project, request)
    ordered_roles = [role for role in _ALL_AGENT_ROLES if role in resolved]
    ordered_resolved = {role: resolved[role] for role in ordered_roles}
    changes = []
    for role in ordered_roles:
        before = components.resolve_binding(project, role)["binding"]
        after = ordered_resolved[role]
        changes.append({"role": role, "before": before, "after": after, "changed": before != after})
    return {
        "schema_version": 1,
        "project": {key: project[key] for key in ("id", "revision")},
        "expected_revision": request.expected_revision,
        "template": request.template,
        "changes": changes,
        "resolved_bindings": ordered_resolved,
        "changed_count": sum(1 for item in changes if item["changed"]),
        "preview_sha256": _preview_digest(project_id, request.expected_revision, ordered_resolved),
    }


def apply_role_bindings(
    state: State,
    project_id: str,
    *,
    expected_revision: int,
    bindings: dict[str, dict[str, Any]],
    preview_sha256: str | None = None,
) -> dict[str, Any]:
    """Verify optional preview SHA-256 and atomically commit multi-role bindings."""
    if not isinstance(bindings, dict) or not bindings:
        raise ValueError("Role bindings update requires a non-empty mapping of agent roles")
    ordered_roles = [role for role in _ALL_AGENT_ROLES if role in bindings]
    unknown = set(bindings) - set(components.ROLE_CAPABILITIES)
    if unknown:
        raise ValueError(f"Unknown agent role: {sorted(unknown)[0]}")
    ordered_bindings = {role: deepcopy(bindings[role]) for role in ordered_roles}
    if preview_sha256 is not None:
        expected = _preview_digest(project_id, expected_revision, ordered_bindings)
        if preview_sha256 != expected:
            raise ValueError("Role bindings differ from the reviewed preview_sha256; preview again before saving")
    before_project = state.project(project_id)
    before_effective = {role: components.resolve_binding(before_project, role)["binding"] for role in _ALL_AGENT_ROLES}
    updated = projects.bind_roles(state, project_id, ordered_bindings, expected_revision)
    after_effective = {role: components.resolve_binding(updated, role)["binding"] for role in _ALL_AGENT_ROLES}
    actually_updated = [role for role in _ALL_AGENT_ROLES if before_effective[role] != after_effective[role]]
    return {
        "project": updated,
        "configuration": projects.effective_configuration(updated),
        "updated_roles": actually_updated,
    }


def resolve_leaf_binding(
    project: dict[str, Any],
    leaf: dict[str, Any],
    request: LeafBindingRequest,
) -> tuple[dict[str, Any], str]:
    """Resolve one composition leaf's effective binding and explicit source label."""
    if request.binding_override is not None and request.use_project_bindings:
        raise ValueError("Choose at most one of binding_override or use_project_bindings")
    if request.binding_override is not None and (
        request.backend is not None or request.model is not None or request.effort is not None
    ):
        raise ValueError("Choose a complete binding override or backend/model/effort fields")

    role = leaf["role"]
    if request.binding_override is not None:
        return deepcopy(request.binding_override), "binding-override"
    if request.use_project_bindings:
        base = deepcopy(components.resolve_binding(project, role)["binding"])
        source = f"project-binding:{role}"
    else:
        base = deepcopy(leaf["backend_request"])
        source = "operator-override" if (request.backend or request.model or request.effort) else "definition-selected"

    if request.backend is not None and request.backend != base.get("tool"):
        if components.binding_effort(base) == "persistent" and request.effort is None:
            raise ValueError("A provider switch cannot silently replace persistent reasoning")
        base = {"tool": request.backend}
        source = "operator-override"
    if request.model is not None:
        base["model"] = request.model
    if request.effort is not None:
        base = apply_tool_effort(base, request.effort)
        minimum = leaf.get("invocation_minimum")
        if (minimum and request.model is None and not request.use_project_bindings
                and base.get("tool") == minimum.get("tool") and base.get("model") == minimum["model"]):
            base["model"] = components.minimum_effort_model(minimum, request.effort)
    return base, source
