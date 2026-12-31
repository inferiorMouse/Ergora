"""Declarative Autopilot configuration parsing and reusable profile storage."""

from __future__ import annotations

import json
import math
import os
import re
import tomllib
from pathlib import Path
from typing import Any

import yaml

from ergora.autopilot.policy import _control_flow, slice_metrics, trial_custody
from ergora.autopilot.policy._types import AutopilotConflictError, AutopilotNotFoundError
from ergora.configuration import catalog
from ergora.configuration import validation as contracts
from ergora.configuration.document_yaml import load_document_yaml
from ergora.definitions import graph_contracts, skills
from ergora.definitions import workflows as workflow_definitions
from ergora.review import tiering
from ergora.runtime.budget_clock import MAX_AGENT_WALL_SECONDS
from ergora.storage.assets import (
    canonical_json_bytes,
    canonical_sha256,
    check_document_tree,
    is_link,
    parse_json,
    read_regular_bytes,
    relative_input_path,
    write_atomic_bytes,
)
from ergora.storage.state import State, file_lock, now

FINAL_ACCEPT_GATE = "final_accept"
MAX_CONFIG_BYTES = 262_144
MAX_EXTRA_BYTES = 65_536
MAX_CONTEXT_FILES = 32
MAX_CARRYOVER_BLOCKERS = 32
VALID_MODES = frozenset({"text-only", "task-mcp"})
VALID_LEAF_MODES = frozenset({"text-only", "task-mcp", "workspace-task-mcp"})
VALID_GATE_MODES = frozenset({"auto", "human"})
VALID_CHECKPOINT_WHEN = frozenset({"before", "after", "both"})
VALID_EFFORTS = frozenset({
    level for _, levels in catalog.TOOL_EFFORT_SPECS.values() for level in levels
})

DEFAULT_WALL_SECONDS = 1800
MAX_WALL_SECONDS = MAX_AGENT_WALL_SECONDS
DEFAULT_INACTIVITY_TIMEOUT_SECONDS = 1200
OPTIMIZATION_LEAF_TIMEOUT_SECONDS = 7_200
PERSISTENT_TRIAL_WRITER_TIMEOUT_SECONDS = 14_400
_OPTIMIZATION_READER_TIMEOUT_SECONDS = 4_200
REVIEW_DEFAULT_WALL_SECONDS = 3600
DEFAULT_MAX_CONCURRENCY = 2
MIN_MAX_CONCURRENCY = 1
MAX_MAX_CONCURRENCY = 8
DEFAULT_MAX_ROUNDS = 3
DEFAULT_MAX_RETRIES = 1
MAX_ROUNDS = 20
REVIEW_DEFAULT_MAX_ROUNDS = 1
DEFAULT_MAX_PROMPT_BYTES = 131_072
GEMINI_REVIEW_DEFAULT_EFFORT = "high"

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_NODE_TARGET_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_ACRONYM_BOUNDARY_RE = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

_DISALLOWED_KEY_EXACT = frozenset({"token", "tokens"})
_DISALLOWED_KEY_SEGMENTS = (
    "api_key",
    "apikey",
    "access_key",
    "secret_key",
    "private_key",
    "secret",
    "password",
    "passwd",
    "passphrase",
    "credential",
    "authorization",
    "bearer",
    "auth_token",
    "access_token",
    "api_token",
    "refresh_token",
    "bearer_token",
    "id_token",
    "session_token",
    "oauth_token",
    "hf_token",
    "github_token",
    "gitlab_token",
    "client_secret",
)
_DISALLOWED_KEY_SEGMENT_RE = re.compile(
    r"_(?:" + "|".join(re.escape(marker) + r"s?" for marker in _DISALLOWED_KEY_SEGMENTS) + r")_"
)

VALID_ACCEPTANCE_ISOLATIONS = frozenset({"workspace", "detached-worktree"})
DEFAULT_ACCEPTANCE_TIMEOUT_SECONDS = 600
MAX_ACCEPTANCE_TIMEOUT_SECONDS = 3600
MAX_ACCEPTANCE_ARGV = 64

_TOP_LEVEL_KEYS = frozenset({
    "acceptance_command",
    "measurement_contract",
    "loop",
    "distill_lessons",
    "mode_defaulted",
    "schema_version",
    "name",
    "description",
    "project",
    "workflow",
    "workflow_version",
    "leaf_skills", "project_skills",
    "goal",
    "mode",
    "budget",
    "routing",
    "default_gate",
    "human_gates",
    "checkpoints",
    "auto_accept",
    "inputs",
    "workspace_dir",
})
TIMEOUT_FIELDS = frozenset({"leaf_timeout_seconds", "inactivity_timeout_seconds"})
_WORKFLOW_BUDGET_FIELDS = TIMEOUT_FIELDS | {"wall_seconds", "max_rounds", "max_concurrency"}
_BUDGET_KEYS = frozenset({
    "defaulted_fields",
    "wall_seconds",
    "inactivity_timeout_seconds",
    "leaf_timeout_seconds",
    "min_leaf_start_seconds",
    "max_retries",
    "max_concurrency",
    "max_rounds",
    "max_prompt_bytes",
    "checkpoint_ttl_seconds",
})
_ROUTING_KEYS = frozenset({
    "backend",
    "model",
    "effort",
    "use_project_bindings",
    "codex_config",
    "backend_configs",
    "node_overrides",
    "review_backend",
    "review_model",
    "review_effort",
    "swap_review_models", "allowed_backends", *tiering.REVIEW_OPTIONS,
    "allow_provider_switch",
    "backend_reason",
})
_BACKEND_CONFIG_KEYS = frozenset({"codex"})
_NODE_OVERRIDE_KEYS = TIMEOUT_FIELDS | {"backend", "model", "effort", "mode", "mode_defaulted"}
_INSTANCE_PATH_SCHEMA = contracts.COMPOSITION_INPUT["properties"]["instance"]
_INSTANCE_PATH_RE = re.compile(_INSTANCE_PATH_SCHEMA["pattern"])
_INPUT_KEYS = frozenset({
    "problem_brief",
    "acceptance_checklist",
    "repo_view",
    "task_text",
    "task_file",
    "context_files",
    "source_excerpts",
    "carryover_blockers",
    "extra",
})
_SOURCE_EXCERPT_KEYS = frozenset({"path", "start_line", "end_line", "source_commit"})
_CARRYOVER_BLOCKER_KEYS = frozenset({
    "producer_leaf",
    "attempt",
    "round",
    "blocker",
    "suggested_direction",
    "needed_result",
    "evidence_ref",
    "authority_effect",
})
_CHECKPOINT_SPEC_KEYS = frozenset({"mode", "when"})


def ensure_safe_dir(path: Path, *, create: bool, label: str = "Autopilot") -> Path:
    """Verify a real non-symlink directory, creating it atomically with 0o700 if requested."""
    if not create:
        if (path.exists() or path.is_symlink()) and (is_link(path) or not path.is_dir()):
            raise ValueError(f"{label} storage path must be a real directory: {path.name}")
        return path
    try:
        path.mkdir(mode=0o700, exist_ok=False)
        if os.name != "nt":
            os.chmod(path, 0o700)
        return path
    except FileExistsError:
        if is_link(path) or not path.is_dir():
            raise ValueError(f"{label} storage path must be a real directory: {path.name}") from None
        return path


def validate_profile_name(name: str) -> str:
    """Validate a saved Autopilot profile name."""
    if not isinstance(name, str) or _NAME_RE.fullmatch(name) is None:
        raise ValueError(
            "Autopilot profile name must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
        )
    return name


def validate_checkpoint_target(target: str) -> str:
    """Validate a checkpoint node target path, suffix, or ``final_accept``."""
    if not isinstance(target, str) or not target or len(target) > 256:
        raise ValueError("Checkpoint target must be a non-empty string up to 256 characters")
    if target == FINAL_ACCEPT_GATE:
        return target
    if _NODE_TARGET_RE.fullmatch(target) is None or any(part in (".", "..") for part in target.split("/")):
        raise ValueError(f"Invalid checkpoint node target: {target!r}")
    return target


def looks_like_credential_key(key: str) -> bool:
    split = _ACRONYM_BOUNDARY_RE.sub(r"\1_\2", key.strip())
    camel = _CAMEL_BOUNDARY_RE.sub(r"\1_\2", split)
    norm = _NON_ALNUM_RE.sub("_", camel.lower()).strip("_")
    if not norm:
        return False
    if norm in _DISALLOWED_KEY_EXACT:
        return True
    return _DISALLOWED_KEY_SEGMENT_RE.search(f"_{norm}_") is not None


def _validate_mapping_children(mapping: dict[Any, Any], path: str, pending: list[tuple[Any, str]]) -> None:
    for key, child in mapping.items():
        if not isinstance(key, str):
            raise ValueError(f"{path} keys must be strings")
        if path not in ("config.routing.node_overrides", "config.leaf_skills") and looks_like_credential_key(key):
            raise ValueError(
                f"Autopilot configs must not embed secret or credential fields: {path}.{key}"
            )
        pending.append((child, f"{path}.{key}"))


def _validate_finite_json_tree(value: Any, label: str) -> None:
    pending: list[tuple[Any, str]] = [(value, label)]
    while pending:
        current, path = pending.pop()
        if isinstance(current, dict):
            _validate_mapping_children(current, path, pending)
        elif isinstance(current, list):
            pending.extend((child, f"{path}[{idx}]") for idx, child in enumerate(current))
        elif current is None or type(current) in (bool, int, str) or (type(current) is float and math.isfinite(current)):
            continue
        elif type(current) is float:
            raise ValueError(f"Non-finite floating-point value in {path}")
        else:
            raise ValueError(
                f"Unsupported non-JSON value type {type(current).__name__} in {path}; use plain JSON primitives"
            )


def _check_allowed_keys(mapping: dict[str, Any], allowed: frozenset[str], label: str) -> None:
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        raise ValueError(f"Unknown key(s) in {label}: {', '.join(unknown)}")


def _require_str(value: Any, label: str, *, max_len: int = 4096) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError(f"{label} must be a non-empty string without NUL bytes")
    cleaned = value.strip()
    if len(cleaned) > max_len:
        raise ValueError(f"{label} exceeds maximum length of {max_len} characters")
    return cleaned


def _optional_str(value: Any, label: str, *, max_len: int = 4096, allow_newlines: bool = False) -> str | None:
    if value is None:
        return None
    cleaned = _require_str(value, label, max_len=max_len)
    if not allow_newlines and ("\n" in cleaned or "\r" in cleaned):
        raise ValueError(f"{label} must be a single line")
    return cleaned


def _require_bool(value: Any, label: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{label} must be a boolean")
    return value


def _require_int_range(value: Any, label: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not (minimum <= value <= maximum):
        raise ValueError(f"{label} must be an integer between {minimum} and {maximum}")
    return value


def _workflow_budget_kind(workflow: str, version: str | None) -> str | None:
    item = workflow_definitions.preset_for_workflow_id(workflow_definitions.presets_by_id(), workflow, version)
    return item.get("runtime") if item is not None else None


def _workflow_defaults(kind: str | None) -> dict[str, int | None]:
    if kind == "review-leaves":
        return {"wall_seconds": REVIEW_DEFAULT_WALL_SECONDS, "max_rounds": REVIEW_DEFAULT_MAX_ROUNDS,
                "leaf_timeout_seconds": REVIEW_DEFAULT_WALL_SECONDS,
                "inactivity_timeout_seconds": DEFAULT_INACTIVITY_TIMEOUT_SECONDS}
    if kind == "optimization-loop":
        return {"wall_seconds": 28_800, "max_rounds": 12,
                "leaf_timeout_seconds": OPTIMIZATION_LEAF_TIMEOUT_SECONDS, "inactivity_timeout_seconds": 1_800}
    if kind == "workspace-loop":
        return {"wall_seconds": 7_200, "max_rounds": 6,
                "leaf_timeout_seconds": 2400,
                "inactivity_timeout_seconds": DEFAULT_INACTIVITY_TIMEOUT_SECONDS}
    return {"wall_seconds": DEFAULT_WALL_SECONDS, "max_rounds": DEFAULT_MAX_ROUNDS,
            "leaf_timeout_seconds": None, "inactivity_timeout_seconds": DEFAULT_INACTIVITY_TIMEOUT_SECONDS}


def declared_budget(budget: dict[str, Any], expected_defaults: dict | None = None) -> dict[str, Any]:
    """Recover the operator's budget selections from a materialized profile."""
    defaults = budget.get("defaulted_fields", [])
    if not isinstance(defaults, list) or any(not isinstance(k, str) or k not in _WORKFLOW_BUDGET_FIELDS for k in defaults):
        raise ValueError("budget.defaulted_fields must list workflow-dependent budget fields")
    if expected_defaults is not None:
        # Editing a materialized value makes it explicit, including on a loaded profile.
        defaults = [k for k in defaults if type(budget.get(k)) is type(expected_defaults[k]) and budget.get(k) == expected_defaults[k]]
    return {k: v for k, v in budget.items() if k != "defaulted_fields" and k not in defaults}


def timeout_ceiling(budget: dict) -> int:
    # Existing small overrides may exceed the remaining wall. Dispatch clamps them at launch.
    return max(3600, declared_budget(budget).get("wall_seconds", 0))


def _normalize_budget(raw: Any, *, budget_kind: str | None, default_concurrency: int = DEFAULT_MAX_CONCURRENCY) -> dict[str, Any]:
    defaults = {**_workflow_defaults(budget_kind), "max_concurrency": default_concurrency}
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("Autopilot budget must be a mapping")
    _check_allowed_keys(raw, _BUDGET_KEYS, "budget")
    raw = declared_budget(raw, defaults)
    wall = _require_int_range(raw.get("wall_seconds", defaults["wall_seconds"]), "budget.wall_seconds", 10, MAX_AGENT_WALL_SECONDS)
    maximum = timeout_ceiling(raw)
    inactivity = _require_int_range(raw.get("inactivity_timeout_seconds", defaults["inactivity_timeout_seconds"]),
                                    "budget.inactivity_timeout_seconds", 1, maximum)
    leaf = raw.get("leaf_timeout_seconds", defaults["leaf_timeout_seconds"])
    if "leaf_timeout_seconds" in raw and leaf is not None:
        leaf = _require_int_range(leaf, "budget.leaf_timeout_seconds", 1, maximum)
        # An installed workflow's implicit wall is known only after graph admission.
        if leaf > wall and (budget_kind is not None or "wall_seconds" in raw):
            raise ValueError("budget.leaf_timeout_seconds must not exceed budget.wall_seconds")
    max_concurrency = _require_int_range(
        raw.get("max_concurrency", defaults["max_concurrency"]),
        "budget.max_concurrency",
        MIN_MAX_CONCURRENCY,
        MAX_MAX_CONCURRENCY,
    )
    rounds = _require_int_range(raw.get("max_rounds", defaults["max_rounds"]), "budget.max_rounds", 1, 20)
    max_prompt = _require_int_range(
        raw.get("max_prompt_bytes", DEFAULT_MAX_PROMPT_BYTES),
        "budget.max_prompt_bytes",
        1024,
        524_288,
    )
    ttl_raw = raw.get("checkpoint_ttl_seconds")
    ttl = (
        None
        if ttl_raw is None
        else _require_int_range(ttl_raw, "budget.checkpoint_ttl_seconds", 1, 604_800)
    )
    minimum = _require_int_range(raw.get("min_leaf_start_seconds", 0), "budget.min_leaf_start_seconds", 0, 3600)
    retries = raw.get("max_retries", DEFAULT_MAX_RETRIES)
    if type(retries) is not int or retries < 0:
        raise ValueError("budget.max_retries must be a nonnegative integer")
    return {
        "defaulted_fields": sorted(_WORKFLOW_BUDGET_FIELDS.difference(raw)),
        "wall_seconds": wall,
        "inactivity_timeout_seconds": inactivity,
        "leaf_timeout_seconds": leaf,
        **({"min_leaf_start_seconds": minimum} if minimum else {}),
        **({"max_retries": retries} if "max_retries" in raw else {}),
        "max_concurrency": max_concurrency,
        "max_rounds": rounds,
        "max_prompt_bytes": max_prompt,
        "checkpoint_ttl_seconds": ttl,
    }


def bind_workflow_budget(config: dict, kind: str | None, default_concurrency: int = DEFAULT_MAX_CONCURRENCY) -> bool:
    """Apply the admitted runtime defaults without replacing explicit selections.

    Returns whether the admitted runtime's default max_rounds exceeds one so admission can freeze
    that historical fact rather than recomputing it from future preset defaults on readback.
    """
    config["budget"] = _normalize_budget(declared_budget(config["budget"]), budget_kind=kind, default_concurrency=default_concurrency)
    return (_workflow_defaults(kind)["max_rounds"] or 1) > 1


def antigravity_fixed_effort(model: str | None) -> str | None:
    """Return the fixed effort tier baked into an Antigravity model ID, if any."""
    if model is None:
        return None
    info = catalog.antigravity_model_effort_info(model)
    return info[0] if info is not None else None


def antigravity_default_review_effort(model: str | None) -> str:
    """Default reviewer/supervisor effort for Antigravity, honoring fixed-effort model tiers."""
    return antigravity_fixed_effort(model) or GEMINI_REVIEW_DEFAULT_EFFORT


def _default_review_effort(
    backend: str | None,
    review_backend: str | None,
    review_effort: str | None,
    *,
    model: str | None = None,
    review_model: str | None = None,
) -> str | None:
    if review_effort is not None:
        return review_effort
    effective_review_backend = review_backend or backend
    if effective_review_backend == "antigravity-cli":
        effective_model = review_model if review_model is not None else (model if review_backend is None else None)
        return antigravity_default_review_effort(effective_model)
    return None


def _is_fixed_antigravity_model(model: str | None) -> bool:
    return antigravity_fixed_effort(model) is not None


def _validate_direct_antigravity_routing(normalized: dict[str, Any]) -> None:
    """Validate only directly supplied Antigravity (model, effort) pairs.

    Auto-filled GEMINI_REVIEW_DEFAULT_EFFORT when review_model is omitted is left to
    actual-leaf workflow admission because config normalization does not know which
    roles a workflow executes (and must remain idempotent across re-normalization in
    start_run / save_profile).
    """
    backend = normalized["backend"]
    model = normalized["model"]
    effort = normalized["effort"]
    review_backend = normalized["review_backend"]
    review_model = normalized["review_model"]
    review_effort = normalized["review_effort"]

    if (backend == "antigravity-cli" or (backend is None and _is_fixed_antigravity_model(model))) and (
        model is not None and effort is not None
    ):
        catalog.validate_antigravity_model_effort(model, effort)

    inherit_primary = review_backend is None and backend == "antigravity-cli"
    review_targets_agy = (
        review_backend == "antigravity-cli"
        or inherit_primary
        or (review_backend is None and _is_fixed_antigravity_model(review_model))
    )
    if not review_targets_agy or review_effort is None:
        return
    if review_model is not None:
        catalog.validate_antigravity_model_effort(review_model, review_effort)
        return
    if inherit_primary and model is not None:
        catalog.validate_antigravity_model_effort(model, review_effort)


def _normalize_single_node_override(override: Any, entry: str, maximum: int) -> dict[str, Any]:
    if not isinstance(override, dict):
        raise ValueError(f"{entry} must be a mapping")
    _check_allowed_keys(override, _NODE_OVERRIDE_KEYS, entry)
    if not override:
        raise ValueError(f"{entry} must contain at least one of backend, model, effort, or mode, or a timeout field")
    fields: dict[str, Any] = {
        k: _require_int_range(override[k], f"{entry}.{k}", 1, maximum) for k in TIMEOUT_FIELDS.intersection(override)
    }
    if fields.keys() >= TIMEOUT_FIELDS:
        _check_timeout_pair(fields, entry)
    for key, max_len in (("backend", 64), ("model", 128)):
        if key in override:
            text = _optional_str(override[key], f"{entry}.{key}", max_len=max_len)
            if text is None:
                raise ValueError(f"{entry}.{key} must be a non-empty string")
            fields[key] = text
    for key, allowed in (("effort", VALID_EFFORTS), ("mode", VALID_LEAF_MODES)):
        if key in override:
            value = override[key]
            if not isinstance(value, str) or value not in allowed:
                raise ValueError(f"{entry}.{key} must be one of {sorted(allowed)}")
            fields[key] = value
    return fields


def _check_timeout_pair(values: dict[str, Any], label: str) -> None:
    hard = values["leaf_timeout_seconds"]
    if hard is not None and values["inactivity_timeout_seconds"] > hard:
        raise ValueError(f"{label}: inactivity_timeout_seconds must not exceed leaf_timeout_seconds")


def _normalize_node_overrides(raw: Any, maximum: int) -> dict[str, dict[str, Any]]:
    label = "routing.node_overrides"
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a mapping")
    normalized: dict[str, dict[str, Any]] = {}
    for path, override in raw.items():
        if path != "root" and (len(path) > _INSTANCE_PATH_SCHEMA["maxLength"] or not _INSTANCE_PATH_RE.fullmatch(path)):
            raise ValueError(f"Malformed leaf path in {label}: {path!r}")
        entry = f"{label}[{path!r}]"
        fields = _normalize_single_node_override(override, entry, maximum)
        # Run-local pins must be resolved again on another host or with a different binding.
        if "mode_defaulted" in override:
            if "mode" not in fields:
                raise ValueError(f"{entry}.mode_defaulted requires a mode")
            if _require_bool(override["mode_defaulted"], f"{entry}.mode_defaulted"):
                del fields["mode"]
        if fields:
            normalized[path] = fields
    return normalized


def _timeout_selections(values: dict, source: str) -> dict:
    return {field: {"value": values[field], "source": f"{source}.{field}"}
            for field in TIMEOUT_FIELDS.intersection(values)}


def leaf_lineage(path: str) -> list[str]:
    """Return ``[path, parent, ..., 'root']`` for a composition instance path."""
    lineage = [path]
    while "/" in lineage[-1]:
        lineage.append(lineage[-1].rsplit("/", 1)[0])
    return lineage


def explicit_leaf_timeouts(config: dict[str, Any], path: str) -> dict[str, dict[str, Any]]:
    """Return the exact timeout selections fixed by declared budget and routing.node_overrides."""
    lineage = leaf_lineage(path)
    explicit = _timeout_selections(declared_budget(config["budget"]), "budget")
    overrides = config["routing"].get("node_overrides", {})
    for node in reversed(lineage):
        if node in overrides:
            explicit.update(_timeout_selections(overrides[node], f"routing.node_overrides[{node!r}]"))
    return explicit


def _resolve_leaf_timeouts(config: dict, leaf: dict, template_kinds: dict[str, str]) -> dict:
    path = leaf["path"]
    lineage = leaf_lineage(path)
    template = next((ancestor for ancestor in lineage if ancestor in template_kinds), None)
    source = f"workflow_defaults[{template!r}]" if template else "global_defaults"
    kind = template_kinds[template] if template is not None else "default"
    defaults = _timeout_selections(_workflow_defaults(kind), source)
    if kind == "optimization-loop" and leaf["readonly_safe"]:
        defaults["leaf_timeout_seconds"]["value"] = _OPTIMIZATION_READER_TIMEOUT_SECONDS
    explicit = explicit_leaf_timeouts(config, path)
    if explicit.keys() >= TIMEOUT_FIELDS and any(v["source"].startswith("routing.") for v in explicit.values()):
        _check_timeout_pair({k: v["value"] for k, v in explicit.items()}, path)
    return {**defaults, **explicit}


def resolve_timeouts(config: dict, leaves: list[dict], instances: list[dict], presets: dict, runtime: str) -> dict:
    template_kinds = {}
    for node in instances:
        if node["kind"] == "workflow":
            if node["path"] == "root":
                kind = runtime
            else:
                matched = workflow_definitions.preset_for_workflow(presets, node["ref"])
                kind = matched["runtime"] if matched is not None else None
            if kind in ("review-leaves", "workspace-loop", "optimization-loop"):
                template_kinds[node["path"]] = kind
    # Custom graphs receive this runtime only after trial_roles admission. Re-inferring
    # their roles here would lose an explicit choice among several eligible readers.
    trial = runtime == "optimization-loop"
    if trial:
        root = next(node["ref"] for node in instances if node["path"] == "root")
        preset = next((item for item in presets.values() if item["root"] == root), None)
        if preset:
            # Only the frozen root declaration grants trial privileges.
            trial = graph_contracts.resolve_trial_roles(leaves, declared=preset.get("trial_roles")) is not None
    policies = {}
    for leaf in leaves:
        path = leaf["path"]
        policy = _resolve_leaf_timeouts(config, leaf, template_kinds)
        hard = policy["leaf_timeout_seconds"]
        if trial and graph_contracts.is_workspace_writer_leaf(leaf) and hard["source"].startswith("workflow_defaults["):
            hard["persistent_default"] = PERSISTENT_TRIAL_WRITER_TIMEOUT_SECONDS
        if "capability" in leaf:
            idle = policy["inactivity_timeout_seconds"]
            if idle["source"].startswith("routing.node_overrides"):
                raise ValueError(f"{path}: {leaf['capability']} does not expose output activity for {idle['source']}")
            idle["enforced"] = False
        policies[path] = policy
    return policies


def persistent_writer_route(route: dict) -> bool:
    return (route.get("mode") == "workspace-task-mcp" and route.get("tool") == "codex"
            and route.get("effective_effort") == "persistent")


def workflow_default_ceiling(admission: dict, path: str) -> int:
    """Only a bound persistent trial writer can use the extended default on replay."""
    route = next((row for row in admission.get("routes", ()) if row.get("path") == path), {})
    if (admission.get("trial_roles") or {}).get("writer") == path and persistent_writer_route(route):
        return PERSISTENT_TRIAL_WRITER_TIMEOUT_SECONDS
    return OPTIMIZATION_LEAF_TIMEOUT_SECONDS


def bind_reasoning_timeouts(config: dict, routes: list[dict], policies: dict) -> None:
    """Bind only the optimization writer default to the effective provider-qualified reasoning mode."""
    for route in routes:
        path = route["path"]
        policy = policies[path]
        hard = policy["leaf_timeout_seconds"]
        persistent = hard.pop("persistent_default", None)
        if route.get("effective_effort") != "persistent":
            continue
        explicit = explicit_leaf_timeouts(config, path)
        if persistent is not None and persistent_writer_route(route) and "leaf_timeout_seconds" not in explicit:
            hard["value"] = persistent
        if "inactivity_timeout_seconds" not in explicit:
            wall = config["budget"]["wall_seconds"]
            policy["inactivity_timeout_seconds"] = {
                "value": min(wall, hard["value"] or wall),
                "source": "effective_hard_deadline",
            }


def _active_milliseconds(seconds: float, *, charge: bool) -> int:
    if type(seconds) not in (int, float) or not 0 <= seconds <= MAX_WALL_SECONDS:
        raise ValueError("Invalid active sprint duration")
    return (math.ceil if charge else math.floor)(seconds * 1000)


def sprint_budget(active_limit_seconds: float) -> dict[str, int]:
    """Open a logical sprint once. Neither a new attempt nor a wait grants more active time."""
    return {"active_limit_ms": _active_milliseconds(active_limit_seconds, charge=False), "active_spent_ms": 0}


def writer_budget_owner(run: dict, path: str) -> dict:
    """A loop has one writer. Keep distinct grants for writers in custom multi-writer graphs."""
    if any(leaf["path"] != path and graph_contracts.is_workspace_writer_leaf(leaf) for leaf in run["leaves"]):
        return run["node_states"][path]
    return run


def extend_writer_wall(run: dict, leaf: dict, extra_seconds: int) -> None:
    """Apply only the operator's wall increase, retaining every debit and the admitted leaf cap."""
    if not graph_contracts.is_workspace_writer_leaf(leaf):
        return
    path = leaf["path"]
    owner = writer_budget_owner(run, path)
    if budget := owner.get("sprint_budget"):
        cap = run["admission"]["resolved_timeouts"][path]["leaf_timeout_seconds"]["value"] or MAX_WALL_SECONDS
        limit = min(cap * 1000, budget["active_limit_ms"] + extra_seconds * 1000)
        owner["sprint_budget"] = {**budget, "active_limit_ms": limit}


def remaining_sprint_seconds(budget: dict) -> float:
    limit, spent = budget.get("active_limit_ms"), budget.get("active_spent_ms")
    if (type(limit) is not int or type(spent) is not int or not 0 <= limit <= MAX_WALL_SECONDS * 1000 or spent < 0):
        raise ValueError("Invalid active sprint budget")
    return max(0, limit - spent) / 1000


def charge_sprint_budget(budget: dict, active_seconds: float) -> dict[str, int]:
    """Account for measured active work only, retaining any overrun for reconciliation."""
    remaining_sprint_seconds(budget)
    spent = budget["active_spent_ms"] + _active_milliseconds(active_seconds, charge=True)
    return {"active_limit_ms": budget["active_limit_ms"], "active_spent_ms": spent}


def charge_writer_window(run: dict, elapsed: float, *, close: bool = True) -> None:
    """Debit only the unpaid part of this active window, including pre-send and recovery checkpoints."""
    if window := run.get("sprint_window"):
        owner = writer_budget_owner(run, window["writer"])
        budget = owner["sprint_budget"]
        opening = {**budget, "active_spent_ms": window["opening_spent_ms"]}
        charged = charge_sprint_budget(opening, elapsed)
        if charged["active_spent_ms"] >= budget["active_spent_ms"]:
            owner["sprint_budget"] = charged
        if close:
            run.pop("sprint_window")


def writer_reservation(remaining: float, hard: float, *, downstream: str | None,
                       acceptance_seconds: float = 0, trial_review_cap: float | None = None) -> dict[str, float]:
    """Split a single nonrenewable grant into model, capture, inline verification and downstream time."""
    if any(type(value) not in (int, float) or not math.isfinite(value) or value < 0
           for value in (remaining, hard, acceptance_seconds)):
        raise ValueError("Invalid workspace reservation time")
    hard = min(hard, remaining, MAX_WALL_SECONDS)
    capture = min(120.0, 0.10 * hard)
    if downstream == "host_check":
        verification = min(600.0, 40 * remaining / 100)
    elif downstream == "review":
        verification = min(480.0, 35 * remaining / 100)
    elif downstream == "trial":
        verification = min(remaining / 2, trial_review_cap if trial_review_cap is not None else remaining)
    elif downstream is None:
        verification = 0.0
    else:
        raise ValueError("Unknown downstream workspace obligation")
    writer = max(0.0, min(hard - capture, remaining - verification - capture))
    # The inline command runs inside the ticket. Preserve the original half-window
    # ceiling for large command timeouts and leave the capture reserve intact.
    command = min(acceptance_seconds, max(0.0, (writer - capture) / 2))
    return {
        "remaining_wall_seconds": remaining, "effective_leaf_seconds": writer - command,
        "acceptance_command_reserve_seconds": command,
        "downstream_verification_reserve_seconds": verification, "capture_teardown_reserve_seconds": capture,
    }


def normalize_leaf_skills(raw: object) -> dict[str, list[str]]:
    if not isinstance(raw, dict):
        raise ValueError("leaf_skills must map full leaf paths to Skill selectors")
    bindings = {}
    for path, value in raw.items():
        if not isinstance(path, str) or len(path) > _INSTANCE_PATH_SCHEMA["maxLength"] or not _INSTANCE_PATH_RE.fullmatch(path):
            raise ValueError(f"Malformed leaf path in leaf_skills: {path!r}")
        ids = [value] if isinstance(value, str) else value
        if not isinstance(ids, list) or not ids:
            raise ValueError(f"leaf_skills[{path!r}] requires one or more Skill selectors")
        for item in ids:
            skills.parse_leaf_selector(item)
        bindings[path] = sorted(set(ids))
    return dict(sorted(bindings.items()))


def _normalize_backend_configs(raw: Any) -> dict[str, str]:
    label = "routing.backend_configs"
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a mapping")
    _check_allowed_keys(raw, _BACKEND_CONFIG_KEYS, label)
    normalized = {}
    for backend, value in raw.items():
        path = _optional_str(value, f"{label}.{backend}", max_len=1024)
        if path is None:
            raise ValueError(f"{label}.{backend} must be a non-empty path string")
        normalized[backend] = path
    return normalized


def normalize_codex_config(raw: Any, backend_configs: dict[str, str]) -> str | None:
    """Check a profile or start override against the normalized backend paths."""
    path = _optional_str(raw, "routing.codex_config", max_len=1024)
    if path is not None and "codex" in backend_configs and backend_configs["codex"] != path:
        raise ValueError("routing.codex_config and routing.backend_configs.codex disagree")
    return path


def has_route_override(fields: dict) -> bool:
    return bool(fields.keys() - TIMEOUT_FIELDS)


def _allowed_backends(allowed: object) -> list[str]:
    if not isinstance(allowed, list) or not all(isinstance(name, str) and name.strip() for name in allowed):
        raise ValueError("routing.allowed_backends must be a list of backend names")
    names = dict.fromkeys(name.strip() for name in allowed)
    if unknown := [name for name in names if catalog.COMPONENTS.get(name, {}).get("kind") != "agent"]:
        raise ValueError(f"Unknown agent backends in routing.allowed_backends: {unknown}")
    return list(names)


def _normalize_routing(raw: Any, maximum: int) -> dict[str, Any]:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("Autopilot routing must be a mapping")
    _check_allowed_keys(raw, _ROUTING_KEYS, "routing")
    backend = _optional_str(raw.get("backend"), "routing.backend", max_len=64)
    model = _optional_str(raw.get("model"), "routing.model", max_len=128)
    review_backend = _optional_str(raw.get("review_backend"), "routing.review_backend", max_len=64)
    review_model = _optional_str(raw.get("review_model"), "routing.review_model", max_len=128)
    effort = _optional_str(raw.get("effort"), "routing.effort", max_len=32)
    if effort is not None and effort not in VALID_EFFORTS:
        raise ValueError(f"routing.effort must be one of {sorted(VALID_EFFORTS)}")
    review_effort = _optional_str(raw.get("review_effort"), "routing.review_effort", max_len=32)
    if review_effort is not None and review_effort not in VALID_EFFORTS:
        raise ValueError(f"routing.review_effort must be one of {sorted(VALID_EFFORTS)}")
    review_effort = _default_review_effort(backend, review_backend, review_effort, model=model, review_model=review_model)
    allow_switch = _require_bool(raw.get("allow_provider_switch", False), "routing.allow_provider_switch")
    backend_reason = _optional_str(raw.get("backend_reason"), "routing.backend_reason", max_len=512)
    if allow_switch and backend_reason is None:
        raise ValueError("routing.allow_provider_switch requires a non-empty routing.backend_reason")
    backend_configs = _normalize_backend_configs(raw.get("backend_configs", {}))
    codex_config = normalize_codex_config(raw.get("codex_config"), backend_configs)
    node_overrides = _normalize_node_overrides(raw.get("node_overrides", {}), maximum)
    normalized: dict[str, Any] = {
        "backend": backend,
        "model": model,
        "effort": effort,
        "use_project_bindings": _require_bool(raw.get("use_project_bindings", False), "routing.use_project_bindings"),
        "codex_config": codex_config,
        "review_backend": review_backend,
        "review_model": review_model,
        "review_effort": review_effort,
        "allow_provider_switch": allow_switch,
        "backend_reason": backend_reason,
        **({"backend_configs": backend_configs} if backend_configs else {}),
        **({"node_overrides": node_overrides} if node_overrides else {}),
    }
    for key in tiering.REVIEW_OPTIONS.keys() & raw.keys():
        tiering.validate_option(key, raw[key])
        normalized[key] = raw[key]
    if "allowed_backends" in raw:
        normalized["allowed_backends"] = _allowed_backends(raw["allowed_backends"])
    if "swap_review_models" in raw:
        normalized["swap_review_models"] = _require_bool(raw["swap_review_models"], "routing.swap_review_models")
    # Leaf routing overrides can change the backend/model/effort pair checked at admission.
    if not any(
        key in override for override in node_overrides.values() for key in ("backend", "model", "effort")
    ):
        _validate_direct_antigravity_routing(normalized)
    return normalized


def normalize_checkpoint_spec(target: str, spec: Any) -> dict[str, str]:
    """Normalize a single node checkpoint entry into ``{mode, when}``."""
    canonical_target = validate_checkpoint_target(target)
    default_when = "after" if canonical_target == FINAL_ACCEPT_GATE else "before"
    if isinstance(spec, str):
        mode, when = spec.strip(), default_when
    elif isinstance(spec, dict):
        _check_allowed_keys(spec, _CHECKPOINT_SPEC_KEYS, f"checkpoints[{canonical_target}]")
        mode = _require_str(spec.get("mode"), f"checkpoints[{canonical_target}].mode", max_len=16)
        when = _optional_str(spec.get("when"), f"checkpoints[{canonical_target}].when", max_len=16) or default_when
    else:
        raise ValueError(f"Checkpoint for {canonical_target!r} must be 'auto', 'human', or a mapping")
    if mode not in VALID_GATE_MODES:
        raise ValueError(f"Checkpoint mode for {canonical_target!r} must be 'auto' or 'human'")
    if when not in VALID_CHECKPOINT_WHEN:
        raise ValueError(f"Checkpoint timing for {canonical_target!r} must be 'before', 'after', or 'both'")
    if canonical_target == FINAL_ACCEPT_GATE and when != "after":
        raise ValueError("final_accept checkpoint timing must be 'after'")
    return {"mode": mode, "when": when}


def _apply_checkpoint_mapping(
    result: dict[str, dict[str, str]],
    checkpoints_raw: dict[Any, Any],
    from_human_gates: set[str],
    auto_accept_explicit: bool,
    auto_accept: bool,
) -> None:
    for target, spec in checkpoints_raw.items():
        canonical = validate_checkpoint_target(target)
        normalized = normalize_checkpoint_spec(canonical, spec)
        if canonical in from_human_gates and normalized["mode"] != "human":
            raise ValueError(
                f"Conflicting policy: {canonical!r} is listed in human_gates but set to {normalized['mode']!r} in checkpoints"
            )
        if canonical == FINAL_ACCEPT_GATE and auto_accept_explicit:
            expected_mode = "auto" if auto_accept else "human"
            if normalized["mode"] != expected_mode:
                raise ValueError(
                    f"Conflicting policy: auto_accept={auto_accept} conflicts with checkpoints.final_accept={normalized['mode']}"
                )
        result[canonical] = normalized


def _normalize_checkpoints(
    human_gates: Any,
    checkpoints_raw: Any,
    auto_accept: bool,
    *,
    auto_accept_explicit: bool,
) -> tuple[dict[str, dict[str, str]], bool]:
    result: dict[str, dict[str, str]] = {
        FINAL_ACCEPT_GATE: {"mode": "auto" if auto_accept else "human", "when": "after"},
    }
    from_human_gates: set[str] = set()
    if human_gates is not None:
        if not isinstance(human_gates, list):
            raise ValueError("human_gates must be a list of node targets")
        for entry in human_gates:
            target = validate_checkpoint_target(entry)
            if target == FINAL_ACCEPT_GATE and auto_accept:
                raise ValueError("Conflicting policy: auto_accept=true cannot be combined with final_accept in human_gates")
            result[target] = normalize_checkpoint_spec(target, "human")
            from_human_gates.add(target)
    if checkpoints_raw is not None:
        if not isinstance(checkpoints_raw, dict):
            raise ValueError("checkpoints must be a mapping from node target to gate specification")
        _apply_checkpoint_mapping(result, checkpoints_raw, from_human_gates, auto_accept_explicit, auto_accept)
    effective_auto_accept = result[FINAL_ACCEPT_GATE]["mode"] == "auto"
    return result, effective_auto_accept



def _normalize_source_excerpt(entry: Any) -> dict[str, Any]:
    if not isinstance(entry, dict):
        raise ValueError("inputs.source_excerpts[] entries must be mappings")
    _check_allowed_keys(entry, _SOURCE_EXCERPT_KEYS, "inputs.source_excerpts[]")
    raw_path = _optional_str(entry.get("path"), "inputs.source_excerpts[].path", max_len=1024)
    if raw_path is None:
        raise ValueError("inputs.source_excerpts[].path is required")
    rel_path = relative_input_path(raw_path)
    start_line = _require_int_range(entry.get("start_line"), "inputs.source_excerpts[].start_line", 1, 1_000_000)
    end_line = _require_int_range(entry.get("end_line"), "inputs.source_excerpts[].end_line", start_line, 1_000_000)
    source_commit = _optional_str(entry.get("source_commit"), "inputs.source_excerpts[].source_commit", max_len=64)
    if source_commit is not None and _COMMIT_SHA_RE.fullmatch(source_commit) is None:
        raise ValueError(
            "inputs.source_excerpts[].source_commit must be a 40- or 64-character lowercase hexadecimal Git commit SHA"
        )
    normalized: dict[str, Any] = {"path": rel_path, "start_line": start_line, "end_line": end_line}
    if source_commit is not None:
        normalized["source_commit"] = source_commit
    return normalized


def _normalize_source_excerpts(raw: Any, context_file_count: int) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("inputs.source_excerpts must be a list of source excerpt descriptors")
    if context_file_count + len(raw) > MAX_CONTEXT_FILES:
        raise ValueError(f"Combined inputs.context_files and inputs.source_excerpts exceed {MAX_CONTEXT_FILES} entries")
    return [_normalize_source_excerpt(entry) for entry in raw]


def _normalize_carryover_blocker(entry: Any) -> dict[str, Any]:
    if not isinstance(entry, dict):
        raise ValueError("inputs.carryover_blockers[] entries must be mappings")
    _check_allowed_keys(entry, _CARRYOVER_BLOCKER_KEYS, "inputs.carryover_blockers[]")
    effect = entry.get("authority_effect", "none")
    if effect != "none":
        raise ValueError("inputs.carryover_blockers[].authority_effect must be 'none'")
    producer = validate_checkpoint_target(_require_str(entry.get("producer_leaf"), "inputs.carryover_blockers[].producer_leaf", max_len=256))
    attempt = _require_int_range(entry.get("attempt"), "inputs.carryover_blockers[].attempt", 1, 10_000)
    round_num = _require_int_range(entry.get("round"), "inputs.carryover_blockers[].round", 1, 1000)
    blocker = _require_str(entry.get("blocker"), "inputs.carryover_blockers[].blocker", max_len=512)
    direction = _require_str(entry.get("suggested_direction"), "inputs.carryover_blockers[].suggested_direction", max_len=256)
    needed = _optional_str(entry.get("needed_result"), "inputs.carryover_blockers[].needed_result", max_len=512, allow_newlines=True)
    evidence_ref = _require_str(entry.get("evidence_ref"), "inputs.carryover_blockers[].evidence_ref", max_len=256)
    for field, text in (
        ("blocker", blocker),
        ("suggested_direction", direction),
        ("needed_result", needed),
        ("evidence_ref", evidence_ref),
    ):
        if text is not None:
            try:
                text.encode("utf-8")
            except UnicodeEncodeError as error:
                raise ValueError(f"inputs.carryover_blockers[].{field} must contain valid UTF-8 text") from error
    return {
        "producer_leaf": producer,
        "attempt": attempt,
        "round": round_num,
        "blocker": blocker,
        "suggested_direction": direction,
        "needed_result": needed,
        "evidence_ref": evidence_ref,
        "authority_effect": "none",
    }


def _normalize_carryover_blockers(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_CARRYOVER_BLOCKERS:
        raise ValueError(f"inputs.carryover_blockers must be a list of at most {MAX_CARRYOVER_BLOCKERS} items")
    return [_normalize_carryover_blocker(entry) for entry in raw]


def normalize_context_files(raw: Any) -> list[str]:
    if not isinstance(raw, list) or len(raw) > MAX_CONTEXT_FILES:
        raise ValueError(f"inputs.context_files must be a list of at most {MAX_CONTEXT_FILES} paths")
    context_files: list[str] = []
    for item in raw:
        text = _optional_str(item, "inputs.context_files[]", max_len=1024)
        if text is None:
            raise ValueError("inputs.context_files cannot contain null entries")
        context_files.append(relative_input_path(text))
    return context_files


def _normalize_repo_view(view) -> dict:
    if (not isinstance(view, dict) or view.keys() - {"commit", "paths"} or not isinstance(view.get("commit"), str)
            or not re.fullmatch(r"packet-head|[a-f0-9]{40}(?:[a-f0-9]{24})?", view["commit"])):
        raise ValueError("inputs.repo_view requires a full commit OID or packet-head and optional relative paths")
    result = {"commit": view["commit"]}
    if "paths" in view:
        if not isinstance(view["paths"], list):
            raise ValueError("inputs.repo_view.paths must be a list of repository paths")
        result["paths"] = [relative_input_path(path) for path in view["paths"]]
    return result


def normalize_extra(extra: Any, *, reviewer_only: bool = False) -> dict[str, Any]:
    """Validate structured inputs, including any default added after workflow resolution."""
    if not isinstance(extra, dict):
        raise ValueError("inputs.extra must be a mapping")
    if reviewer_only and "review_scope" not in extra:
        extra = {**extra, "review_scope": "static-only"}
    if "review_scope" in extra and extra["review_scope"] not in ("static-only", "verified-ci"):
        raise ValueError("inputs.extra.review_scope must be 'static-only' or 'verified-ci'")
    try:
        encoded_extra = canonical_json_bytes(extra)
    except (TypeError, ValueError) as error:
        raise ValueError(f"inputs.extra must contain finite JSON values: {error}") from error
    if len(encoded_extra) > MAX_EXTRA_BYTES:
        raise ValueError(f"inputs.extra exceeds serialized limit of {MAX_EXTRA_BYTES} bytes")
    return extra


LEGACY_PROBLEM_BRIEF_KEYS = (
    "objective",
    "hard_constraints",
    "measured_target",
    "relevant_physics_summary",
)
PROBLEM_BRIEF_STR_KEYS = (
    "objective",
    "measured_target",
    "relevant_physics_summary",
    "profile_summary",
    "roofline_gap",
    "runtime_stack",
)
PROBLEM_BRIEF_LIST_KEYS = frozenset({"hard_constraints", "falsified_leads"})
PROBLEM_BRIEF_KEYS = frozenset(PROBLEM_BRIEF_STR_KEYS) | PROBLEM_BRIEF_LIST_KEYS
PROBLEM_BRIEF_FACT_KEYS = (
    *LEGACY_PROBLEM_BRIEF_KEYS,
    "profile_summary",
    "roofline_gap",
    "runtime_stack",
    "falsified_leads",
)


def _problem_brief(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or not value:
        raise ValueError("inputs.problem_brief requires a non-empty mapping")
    _check_allowed_keys(value, PROBLEM_BRIEF_KEYS, "inputs.problem_brief")
    result: dict[str, Any] = {}
    for key, item in value.items():
        label = f"inputs.problem_brief.{key}"
        if key in PROBLEM_BRIEF_LIST_KEYS:
            if not isinstance(item, list) or len(item) > 32:
                raise ValueError(f"{label} must be a list of at most 32 strings")
            result[key] = [_require_str(row, label) for row in item]
        else:
            result[key] = _require_str(item, label)
    if len(canonical_json_bytes(result)) > MAX_EXTRA_BYTES:
        raise ValueError("inputs.problem_brief exceeds the context budget")
    return result


MAX_ACCEPTANCE_CHECKLIST_ITEMS = 64
MAX_ACCEPTANCE_CHECKLIST_BYTES = MAX_EXTRA_BYTES
_CHECKLIST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_ACCEPTANCE_CHECKLIST_ITEM_KEYS = frozenset({"id", "requirement", "verification"})


def normalize_acceptance_checklist(raw: Any) -> list[dict[str, str]]:
    """Validate and canonicalize an optional host-frozen acceptance checklist."""
    if not isinstance(raw, list) or not raw:
        raise ValueError("inputs.acceptance_checklist must be a non-empty list")
    if len(raw) > MAX_ACCEPTANCE_CHECKLIST_ITEMS:
        raise ValueError(
            f"inputs.acceptance_checklist supports at most {MAX_ACCEPTANCE_CHECKLIST_ITEMS} items"
        )
    items: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for idx, entry in enumerate(raw):
        label = f"inputs.acceptance_checklist[{idx}]"
        if isinstance(entry, str):
            item_id = f"item-{idx + 1}"
            item: dict[str, str] = {
                "id": item_id,
                "requirement": _require_str(entry, label, max_len=2048),
            }
        elif isinstance(entry, dict):
            _check_allowed_keys(entry, _ACCEPTANCE_CHECKLIST_ITEM_KEYS, label)
            item_id = _require_str(entry.get("id"), f"{label}.id", max_len=64)
            if _CHECKLIST_ID_RE.fullmatch(item_id) is None:
                raise ValueError(
                    f"{label}.id must match ^[A-Za-z0-9][A-Za-z0-9._:-]{{0,63}}$"
                )
            item = {
                "id": item_id,
                "requirement": _require_str(entry.get("requirement"), f"{label}.requirement", max_len=2048),
            }
            if "verification" in entry:
                item["verification"] = _require_str(
                    entry["verification"], f"{label}.verification", max_len=1024
                )
        else:
            raise ValueError(f"{label} must be a non-empty string or mapping")
        if item_id in seen_ids:
            raise ValueError(f"Duplicate acceptance_checklist item id: {item_id!r}")
        seen_ids.add(item_id)
        items.append(item)
    try:
        encoded = canonical_json_bytes(items)
    except (TypeError, ValueError, UnicodeEncodeError) as error:
        raise ValueError(f"inputs.acceptance_checklist must be valid UTF-8 JSON: {error}") from error
    if len(encoded) > MAX_ACCEPTANCE_CHECKLIST_BYTES:
        raise ValueError("inputs.acceptance_checklist exceeds the context budget")
    return items


def _normalize_inputs(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {"task_text": None, "task_file": None, "context_files": [], "extra": {}}
    if not isinstance(raw, dict):
        raise ValueError("Autopilot inputs must be a mapping")
    _check_allowed_keys(raw, _INPUT_KEYS, "inputs")
    task_file = _optional_str(raw.get("task_file"), "inputs.task_file", max_len=1024)
    if task_file is not None:
        task_file = relative_input_path(task_file)
    context_files = normalize_context_files(raw.get("context_files", []))
    source_excerpts = _normalize_source_excerpts(raw.get("source_excerpts"), len(context_files))
    carryover_blockers = _normalize_carryover_blockers(raw.get("carryover_blockers"))
    result: dict[str, Any] = {
        "task_text": _optional_str(raw.get("task_text"), "inputs.task_text", max_len=65_536, allow_newlines=True),
        "task_file": task_file,
        "context_files": context_files,
        "extra": normalize_extra(raw.get("extra", {})),
    }
    if "problem_brief" in result["extra"]:
        if "problem_brief" in raw:
            raise ValueError("Provide a single inputs.problem_brief")
        nested = result["extra"]["problem_brief"]
        if not isinstance(nested, dict) or not nested:
            raise ValueError("inputs.extra.problem_brief requires a non-empty mapping")
        if "hard_constraints" in nested and not isinstance(nested["hard_constraints"], list):
            raise ValueError("inputs.extra.problem_brief.hard_constraints must be a list")
        brief = dict(nested)
        if "falsified_leads" in brief:
            leads = brief["falsified_leads"]
            if not isinstance(leads, list) or len(leads) > 32:
                raise ValueError("inputs.extra.problem_brief.falsified_leads must be a list of at most 32 strings")
            brief["falsified_leads"] = [_require_str(row, "inputs.extra.problem_brief.falsified_leads") for row in leads]
        # Scalar fields must not carry arbitrary structured state into a blind brief.
        for key in ("objective", "measured_target", "profile_summary", "roofline_gap", "runtime_stack"):
            if key in brief:
                brief[key] = _require_str(brief[key], f"inputs.extra.problem_brief.{key}")
        result["extra"] = {**result["extra"], "problem_brief": brief}
    elif "problem_brief" in raw:
        result["problem_brief"] = _problem_brief(raw["problem_brief"])
    if "acceptance_checklist" in raw:
        result["acceptance_checklist"] = normalize_acceptance_checklist(raw["acceptance_checklist"])
    if "repo_view" in raw:
        result["repo_view"] = _normalize_repo_view(raw["repo_view"])
    if source_excerpts:
        result["source_excerpts"] = source_excerpts
    if carryover_blockers:
        result["carryover_blockers"] = carryover_blockers
    return result


def _validate_config_header(raw: dict[str, Any]) -> tuple[str | None, str, str, str, str]:
    schema_version = raw.get("schema_version", 1)
    if type(schema_version) is not int or schema_version != 1:
        raise ValueError("Autopilot config schema_version must be 1")
    name = raw.get("name")
    validated_name = validate_profile_name(name) if name is not None else None
    project = _require_str(raw.get("project"), "project", max_len=128)
    if "\n" in project or "\r" in project or "/" in project or "\\" in project:
        raise ValueError("project must be a valid project ID")
    workflow = _require_str(raw.get("workflow"), "workflow", max_len=128)
    if "\n" in workflow or "\r" in workflow:
        raise ValueError("workflow must be a single-line preset or workflow ID")
    mode = _optional_str(raw.get("mode"), "mode", max_len=32) or "text-only"
    if mode not in VALID_MODES:
        raise ValueError(f"mode must be one of {sorted(VALID_MODES)}")
    default_gate = _optional_str(raw.get("default_gate"), "default_gate", max_len=16) or "auto"
    if default_gate not in VALID_GATE_MODES:
        raise ValueError("default_gate must be 'auto' or 'human'")
    return validated_name, project, workflow, mode, default_gate


MAX_ACCEPTANCE_COMMAND_BYTES = 32_768
MAX_ACCEPTANCE_PATH_PREFIXES = 128


def _normalize_acceptance_path_prefixes(raw: Any, label: str) -> list[str]:
    if not isinstance(raw, list) or len(raw) > MAX_ACCEPTANCE_PATH_PREFIXES:
        raise ValueError(f"{label} must be a list of at most {MAX_ACCEPTANCE_PATH_PREFIXES} relative path prefixes")
    normalized: set[str] = set()
    for idx, entry in enumerate(raw):
        if not isinstance(entry, str) or not entry or len(entry) > 1024 or "\x00" in entry or "\\" in entry:
            raise ValueError(f"{label}[{idx}] must be a non-empty normalized relative POSIX path prefix")
        cleaned = entry[:-1] if entry.endswith("/") and len(entry) > 1 else entry
        if not cleaned or cleaned.startswith("/") or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
            raise ValueError(f"{label}[{idx}] must be a non-empty normalized relative POSIX path prefix")
        rel = relative_input_path(cleaned)
        if ".git" in rel.split("/"):
            raise ValueError(f"{label}[{idx}] must not reference .git")
        normalized.add(rel)
    return sorted(normalized)


def _path_prefixes_overlap(left: list[str], right: list[str]) -> bool:
    return any(
        a == b or a.startswith(b + "/") or b.startswith(a + "/")
        for a in left
        for b in right
    )


def _normalize_acceptance_command(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("acceptance_command must be a mapping")
    _check_allowed_keys(
        raw,
        frozenset({
            "argv", "timeout_seconds", "isolation", "expose_output", "read_only_detached",
            "immutable_paths", "overlay_from_baseline", "min_tests_executed", "junit_xml_relpath",
        }),
        "acceptance_command",
    )
    raw_argv = raw.get("argv")
    if not isinstance(raw_argv, list) or not raw_argv or len(raw_argv) > MAX_ACCEPTANCE_ARGV:
        raise ValueError(f"acceptance_command.argv must be a non-empty list of 1..{MAX_ACCEPTANCE_ARGV} strings")
    argv: list[str] = []
    for idx, item in enumerate(raw_argv):
        if not isinstance(item, str) or not item or "\0" in item or len(item) > 4096:
            raise ValueError(f"acceptance_command.argv[{idx}] must be a non-empty NUL-free string (<= 4096 chars)")
        argv.append(item)
    timeout = _require_int_range(
        raw.get("timeout_seconds", DEFAULT_ACCEPTANCE_TIMEOUT_SECONDS),
        "acceptance_command.timeout_seconds",
        1,
        MAX_ACCEPTANCE_TIMEOUT_SECONDS,
    )
    isolation = _optional_str(raw.get("isolation"), "acceptance_command.isolation", max_len=32) or "detached-worktree"
    if isolation not in VALID_ACCEPTANCE_ISOLATIONS:
        raise ValueError(
            f"acceptance_command.isolation must be one of {sorted(VALID_ACCEPTANCE_ISOLATIONS)}"
        )
    expose_output = _require_bool(raw.get("expose_output", False), "acceptance_command.expose_output")
    read_only = _require_bool(raw.get("read_only_detached", False), "acceptance_command.read_only_detached")
    if read_only and isolation != "detached-worktree":
        raise ValueError("acceptance_command.read_only_detached requires isolation: detached-worktree")
    immutable_paths = (
        _normalize_acceptance_path_prefixes(raw["immutable_paths"], "acceptance_command.immutable_paths")
        if raw.get("immutable_paths") is not None
        else []
    )
    overlay_from_baseline = (
        _normalize_acceptance_path_prefixes(raw["overlay_from_baseline"], "acceptance_command.overlay_from_baseline")
        if raw.get("overlay_from_baseline") is not None
        else []
    )
    if immutable_paths and overlay_from_baseline and _path_prefixes_overlap(immutable_paths, overlay_from_baseline):
        raise ValueError(
            "acceptance_command.immutable_paths and acceptance_command.overlay_from_baseline must not overlap"
        )
    min_tests_executed = (
        _require_int_range(raw["min_tests_executed"], "acceptance_command.min_tests_executed", 1, 1_000_000)
        if raw.get("min_tests_executed") is not None
        else None
    )
    junit_xml_relpath: str | None = None
    if raw.get("junit_xml_relpath") is not None:
        raw_junit = raw["junit_xml_relpath"]
        if (
            not isinstance(raw_junit, str)
            or not raw_junit
            or len(raw_junit) > 256
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_junit)
        ):
            raise ValueError("acceptance_command.junit_xml_relpath must be a non-empty relative path (<= 256 chars)")
        junit_xml_relpath = relative_input_path(raw_junit)
        if ".git" in junit_xml_relpath.split("/"):
            raise ValueError("acceptance_command.junit_xml_relpath must not reference .git")
    if read_only and (min_tests_executed is not None or junit_xml_relpath is not None):
        raise ValueError(
            "acceptance_command.min_tests_executed and junit_xml_relpath require a writable scratch profile "
            "(cannot be used with read_only_detached)"
        )
    normalized: dict[str, Any] = {
        "argv": argv,
        "timeout_seconds": timeout,
        "isolation": isolation,
        "expose_output": expose_output,
        "read_only_detached": read_only,
    }
    if immutable_paths:
        normalized["immutable_paths"] = immutable_paths
    if overlay_from_baseline:
        normalized["overlay_from_baseline"] = overlay_from_baseline
    if min_tests_executed is not None:
        normalized["min_tests_executed"] = min_tests_executed
    if junit_xml_relpath is not None:
        normalized["junit_xml_relpath"] = junit_xml_relpath
    if len(canonical_json_bytes(normalized)) > MAX_ACCEPTANCE_COMMAND_BYTES:
        raise ValueError(f"acceptance_command exceeds maximum serialized size ({MAX_ACCEPTANCE_COMMAND_BYTES} bytes)")
    return normalized


def _apply_optional_config_fields(
    raw: dict[str, Any], result: dict[str, Any],
) -> None:
    workspace_dir = _optional_str(raw.get("workspace_dir"), "workspace_dir", max_len=4096)
    if workspace_dir is not None:
        if not Path(workspace_dir).is_absolute():
            raise ValueError("workspace_dir must be an absolute path")
        result["workspace_dir"] = workspace_dir
    if raw.get("measurement_contract") is not None:
        result["measurement_contract"] = trial_custody.validate_measurement_contract(raw["measurement_contract"])
    if raw.get("acceptance_command") is not None:
        result["acceptance_command"] = _normalize_acceptance_command(raw["acceptance_command"])
    if _require_bool(raw.get("distill_lessons", False), "distill_lessons"):
        result["distill_lessons"] = True
    if _require_bool(raw.get("mode_defaulted", raw.get("mode") is None), "mode_defaulted"):
        result["mode_defaulted"] = True
        result["mode"] = "text-only"  # Portable placeholder until the selected routes are admitted.
    if "loop" in raw:
        result["loop"] = _control_flow.normalize_loop_rule(raw["loop"], result["budget"]["max_rounds"], validate_checkpoint_target)
    if "leaf_skills" in raw:
        result["leaf_skills"] = normalize_leaf_skills(raw["leaf_skills"])


def normalize_config(raw: dict[str, Any], *, require_goal: bool = False) -> dict[str, Any]:
    """Validate and canonicalize an Autopilot configuration mapping."""
    if not isinstance(raw, dict):
        raise ValueError("Autopilot configuration must be a mapping")
    check_document_tree(raw, "Autopilot config")
    _validate_finite_json_tree(raw, "config")
    _check_allowed_keys(raw, _TOP_LEVEL_KEYS, "Autopilot config")
    validated_name, project, workflow, mode, default_gate = _validate_config_header(raw)
    auto_accept_explicit = "auto_accept" in raw
    auto_accept = _require_bool(raw.get("auto_accept", False), "auto_accept")
    checkpoints, effective_auto_accept = _normalize_checkpoints(
        raw.get("human_gates"),
        raw.get("checkpoints"),
        auto_accept,
        auto_accept_explicit=auto_accept_explicit,
    )
    goal = _optional_str(raw.get("goal"), "goal", max_len=16_384, allow_newlines=True)
    inputs = _normalize_inputs(raw.get("inputs"))
    version = _optional_str(raw.get("workflow_version"), "workflow_version", max_len=64)
    if require_goal and goal is None and inputs["task_text"] is None and inputs["task_file"] is None:
        raise ValueError("Autopilot run requires a goal, inputs.task_text, or inputs.task_file")
    kind = _workflow_budget_kind(workflow, version)
    if kind == "workspace-loop":
        slice_metrics.development_policy(inputs["extra"])
    budget = _normalize_budget(raw.get("budget"), budget_kind=kind)
    result: dict[str, Any] = {
        "schema_version": 1,
        "name": validated_name,
        "description": _optional_str(raw.get("description"), "description", max_len=512),
        "project": project,
        "workflow": workflow,
        "workflow_version": version,
        "goal": goal,
        "mode": mode,
        "default_gate": default_gate,
        "auto_accept": effective_auto_accept,
        "project_skills": _require_bool(raw.get("project_skills", True), "project_skills"),
        "budget": budget,
        "routing": _normalize_routing(raw.get("routing"), timeout_ceiling(budget)),
        "checkpoints": checkpoints,
        "inputs": inputs,
    }
    _apply_optional_config_fields(raw, result)
    return result


def config_document(raw: bytes, suffix: str) -> dict[str, Any]:
    """Read an operator configuration before applying run-specific options."""
    ext = suffix.lower()
    text = raw.decode("utf-8-sig")
    if ext in (".yaml", ".yml"):
        loaded = load_document_yaml(text, "Autopilot config YAML", reject_anchors=True)
    elif ext == ".toml":
        try:
            loaded = tomllib.loads(text)
        except (tomllib.TOMLDecodeError, RecursionError) as error:
            raise ValueError(f"Invalid TOML in Autopilot config: {error}") from error
    elif ext == ".json":
        try:
            loaded = parse_json(text, "Autopilot config", finite=True, bounded=True)
        except (json.JSONDecodeError, RecursionError) as error:
            raise ValueError(f"Invalid JSON in Autopilot config: {error}") from error
    else:
        raise ValueError(f"Unsupported Autopilot config extension {ext!r}; use .yaml, .yml, .toml, or .json")
    if not isinstance(loaded, dict):
        raise ValueError("Autopilot config file must decode to a mapping")
    return loaded


def parse_config_bytes(raw: bytes, suffix: str, *, require_goal: bool = False) -> dict[str, Any]:
    return normalize_config(config_document(raw, suffix), require_goal=require_goal)


def read_config_document(path: Path) -> dict[str, Any]:
    resolved = path.expanduser()
    raw = read_regular_bytes(resolved, max_bytes=MAX_CONFIG_BYTES)
    return config_document(raw, resolved.suffix)


def load_config_file(path: Path, *, require_goal: bool = False) -> dict[str, Any]:
    return normalize_config(read_config_document(path), require_goal=require_goal)


def autopilot_root(state: State, *, create: bool = False) -> Path:
    """Return the verified ``$ERGORA_HOME/autopilot`` directory."""
    return ensure_safe_dir(state.root / "autopilot", create=create, label="Autopilot")


def _profiles_dir(state: State, *, create: bool = False) -> Path:
    base = autopilot_root(state, create=create)
    return ensure_safe_dir(base / "profiles", create=create, label="Autopilot profiles")


def _profile_path(state: State, name: str, *, create_dir: bool = False) -> Path:
    safe_name = validate_profile_name(name)
    directory = _profiles_dir(state, create=create_dir)
    candidate = directory / f"{safe_name}.json"
    if candidate.parent != directory:
        raise ValueError("Invalid Autopilot profile path")
    return candidate


def save_profile(
    state: State,
    name: str,
    raw_config: dict[str, Any],
    *,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Persist a validated reusable Autopilot configuration profile."""
    safe_name = validate_profile_name(name)
    normalized = normalize_config({**raw_config, "name": safe_name}, require_goal=False)
    digest = canonical_sha256(normalized)
    record = {
        "schema_version": 1,
        "kind": "autopilot-profile",
        "name": safe_name,
        "saved_at": now(),
        "config_sha256": digest,
        "config": normalized,
    }
    encoded = canonical_json_bytes(record) + b"\n"
    if len(encoded) > MAX_CONFIG_BYTES:
        raise ValueError(f"Serialized Autopilot profile exceeds {MAX_CONFIG_BYTES} byte limit")
    directory = _profiles_dir(state, create=True)
    target = _profile_path(state, safe_name, create_dir=True)
    with file_lock(directory / ".profiles.lock"):
        if not overwrite and (target.exists() or target.is_symlink()):
            raise AutopilotConflictError(f"Autopilot profile already exists: {safe_name}")
        write_atomic_bytes(target, encoded, mode=0o600, exclusive=not overwrite)
    return {**record, "path": str(target)}


def _read_profile_record(path: Path, expected_name: str) -> dict[str, Any]:
    raw = read_regular_bytes(path, max_bytes=MAX_CONFIG_BYTES)
    try:
        record = parse_json(raw.decode("utf-8"), f"Autopilot profile {expected_name}", finite=True, bounded=True)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise ValueError(f"Corrupted Autopilot profile record {expected_name}: {error}") from error
    if (
        not isinstance(record, dict)
        or record.get("kind") != "autopilot-profile"
        or record.get("schema_version") != 1
        or not isinstance(record.get("saved_at"), str)
        or not record["saved_at"].strip()
    ):
        raise ValueError(f"Corrupted Autopilot profile record: {expected_name}")
    if record.get("name") != expected_name:
        raise ValueError(f"Autopilot profile name mismatch on disk: {expected_name}")
    stored = record.get("config", {})
    config = normalize_config(stored)
    if "defaulted_fields" not in (stored.get("budget") or {}):
        # Records predating timeout provenance are sealed over their materialized values.
        config["budget"].pop("defaulted_fields")
    expected_digest = canonical_sha256(config)
    if record.get("config_sha256") != expected_digest:
        raise ValueError(f"Autopilot profile digest mismatch: {expected_name}")
    return {**record, "config": config, "path": str(path)}


def load_profile(state: State, name: str) -> dict[str, Any]:
    """Load and verify a saved Autopilot configuration profile by name."""
    safe_name = validate_profile_name(name)
    path = _profile_path(state, safe_name, create_dir=False)
    if not path.exists() and not path.is_symlink():
        raise AutopilotNotFoundError(f"Unknown Autopilot profile: {safe_name}")
    return _read_profile_record(path, safe_name)


def list_profiles(state: State) -> list[dict[str, Any]]:
    """List valid saved Autopilot profiles sorted by name, skipping corrupted entries safely."""
    directory = _profiles_dir(state, create=False)
    if not directory.exists():
        return []
    entries: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        if path.name.startswith("."):
            continue
        name = path.stem
        try:
            validate_profile_name(name)
            record = _read_profile_record(path, name)
        except (OSError, ValueError):
            continue
        cfg = record["config"]
        entries.append({
            "name": name,
            "project": cfg["project"],
            "workflow": cfg["workflow"],
            "mode": cfg["mode"],
            "default_gate": cfg["default_gate"],
            "human_checkpoints": sorted(k for k, v in cfg["checkpoints"].items() if v["mode"] == "human"),
            "saved_at": record["saved_at"],
            "config_sha256": record["config_sha256"],
        })
    return entries


def delete_profile(state: State, name: str) -> dict[str, Any]:
    """Remove a saved Autopilot configuration profile."""
    safe_name = validate_profile_name(name)
    directory = _profiles_dir(state, create=False)
    if not directory.exists():
        raise AutopilotNotFoundError(f"Unknown Autopilot profile: {safe_name}")
    target = _profile_path(state, safe_name, create_dir=False)
    with file_lock(directory / ".profiles.lock"):
        if not target.exists() and not target.is_symlink():
            raise AutopilotNotFoundError(f"Unknown Autopilot profile: {safe_name}")
        if is_link(target):
            raise ValueError(f"Refusing symlink profile path: {safe_name}")
        try:
            target.unlink()
        except FileNotFoundError:
            raise AutopilotNotFoundError(f"Unknown Autopilot profile: {safe_name}") from None
    return {"deleted": True, "name": safe_name}


def export_profile_yaml(profile: dict[str, Any]) -> str:
    """Render a saved profile or normalized config as clean human-editable YAML."""
    cfg = profile["config"] if "config" in profile and profile.get("kind") == "autopilot-profile" else profile
    normalized = normalize_config(cfg, require_goal=False)
    clean: dict[str, Any] = {
        "project": normalized["project"],
        "workflow": normalized["workflow"],
        "project_skills": normalized["project_skills"],
    }
    if normalized["workflow_version"]:
        clean["workflow_version"] = normalized["workflow_version"]
    if normalized.get("leaf_skills"):
        clean["leaf_skills"] = normalized["leaf_skills"]
    for key in ("name", "description", "goal", "workspace_dir", "acceptance_command", "measurement_contract", "distill_lessons"):
        if normalized.get(key):
            clean[key] = normalized[key]
    if not normalized.get("mode_defaulted"):
        clean["mode"] = normalized["mode"]
    clean["default_gate"] = normalized["default_gate"]
    clean["auto_accept"] = normalized["auto_accept"]
    clean["budget"] = declared_budget(normalized["budget"])
    if "loop" in normalized:
        clean["loop"] = normalized["loop"]
    routing = {k: v for k, v in normalized["routing"].items()
               if v is not None and (v is not False or k == "swap_review_models")}
    if routing:
        clean["routing"] = routing
    clean["checkpoints"] = normalized["checkpoints"]
    inputs = {k: v for k, v in normalized["inputs"].items() if v not in (None, [], {})}
    if inputs:
        clean["inputs"] = inputs
    return yaml.safe_dump(clean, sort_keys=False, allow_unicode=True)
