"""Select admitted backends, bound compilation and freeze prompt capacity."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import ergora.agents.backend_adapters.registry as agent_backends
import ergora.agents.mcp.scope as mcp_scope
import ergora.definitions.workflows as workflow_definitions
from ergora.autopilot.attempts import _agent_receipts
from ergora.autopilot.inputs import _grants, _provenance, _views
from ergora.autopilot.policy import profiles
from ergora.configuration import validation as contracts
from ergora.review import ledger
from ergora.runtime.budget_clock import LEAF_CLOCK_FRAMING_BYTES
from ergora.storage.state import State

_COMPOSITION_PROMPT_CEILING = contracts.COMPOSITION_INPUT["properties"]["max_prompt_bytes"]["maximum"]
_CODEX_CONFIG_REMEDIATION = (
    "Pass --codex-config <path> or set routing.codex_config or routing.backend_configs.codex in the profile or config. "
    'To use the built-in provider, pass a minimal TOML file containing model_provider = "openai".'
)


def verify_run_binding(state: State, run: dict[str, Any]) -> None:
    """Re-verify pinned project revision before dispatch/resume."""
    project = state.project(run["project"])
    expected_rev = run.get("project_revision")
    if expected_rev is not None and project.get("revision") != expected_rev:
        raise ValueError("Project revision changed before Autopilot leaf admission")


class LeafAdmissionRejectionError(ValueError):
    """A particular consumer cannot be admitted with its upstream evidence."""

    def __init__(self, leaf_path: str, reason: str) -> None:
        self.leaf_path = leaf_path
        self.reason = reason
        super().__init__(f"Autopilot leaf {leaf_path} {reason}")


class LeafPromptCapacityError(workflow_definitions.PromptCapacityError):
    """A prompt capacity error explicitly attributed to one consumer leaf."""

    def __init__(
        self,
        leaf_path: str,
        message: str,
        *,
        measured_bytes: int | None = None,
        limit_bytes: int | None = None,
    ) -> None:
        super().__init__(message, measured_bytes=measured_bytes, limit_bytes=limit_bytes)
        self.leaf_path = leaf_path


def bind_leaf_capacity_error(
    leaf_path: str, error: workflow_definitions.PromptCapacityError,
) -> LeafPromptCapacityError:
    """Attach consumer-leaf attribution to an unbound PromptCapacityError while preserving byte counts."""
    if isinstance(error, LeafPromptCapacityError) and error.leaf_path == leaf_path:
        return error
    return LeafPromptCapacityError(
        leaf_path,
        str(error),
        measured_bytes=error.measured_bytes,
        limit_bytes=error.limit_bytes,
    )


def _selected_route(run: dict[str, Any], path: str) -> dict[str, Any] | None:
    routes = (run.get("admission") or {}).get("routes", ())
    return next((route for route in routes if isinstance(route, dict) and route.get("path") == path), None)


def _effective_leaf_tool(run: dict[str, Any], path: str, *, run_dir: Path | None = None) -> str | None:
    override = _provenance.verified_leaf_fallback_decision(
        run, path, target_round=run.get("round"), run_dir=run_dir,
    )
    if override is not None:
        return str(override["backend"])
    selected = _selected_route(run, path)
    return str(selected["tool"]) if selected is not None else None


def _effective_compiled_limit(run: dict[str, Any], path: str, *, run_dir: Path | None = None) -> int:
    config_limit = int(run["config"]["budget"]["max_prompt_bytes"])
    tool = _effective_leaf_tool(run, path, run_dir=run_dir)
    if tool is None:
        return config_limit
    adapter = agent_backends.for_binding({"tool": tool})
    mode = _agent_receipts.effective_leaf_mode(run["config"], path, run=run)
    transport_limit = adapter.max_prompt_bytes(mode)
    limit = config_limit if transport_limit is None else min(config_limit, transport_limit)
    delivery = ((run.get("admission") or {}).get("packet_diff_delivery") or {}).get(path)
    if delivery and delivery["route"] == "inline":
        tools = _packet_prompt_tools(run, _leaf_by_path(run, path))
        limit = min(limit, profiles.DEFAULT_MAX_PROMPT_BYTES) - adapter.task_prompt_framing_bytes(mode, tools) - LEAF_CLOCK_FRAMING_BYTES
    return limit


@dataclass(frozen=True)
class LeafTask:
    content: bytes
    shared_size: int | None
    factual_tail_sha256: str | None = None
    compact_sources: bool = False
    retry_diagnostic_sha256: str | None = None
    section_spans: tuple[tuple[str, int], ...] = ()
    spilled_bytes: int = 0
    knowledge_observation: dict[str, Any] | None = None
    delivered_lessons: tuple[dict[str, Any], ...] = ()


def _compiled_prompt_bytes(composition: dict[str, Any], path: str, task: LeafTask) -> int:
    if len(task.content) > _COMPOSITION_PROMPT_CEILING:
        # Measure the same resource framing with a short task when the original exceeds the parser ceiling.
        sample = LeafTask(b"xy", 1 if task.shared_size is not None else None, compact_sources=task.compact_sources)
        framing = _compiled_prompt_bytes(composition, path, sample) - len(sample.content)
        return framing + len(task.content.removeprefix(b"\xef\xbb\xbf"))
    try:
        request, _ = workflow_definitions.compile_input(
            composition, path, task.content, _COMPOSITION_PROMPT_CEILING, shared_task_bytes=task.shared_size, compact_sources=task.compact_sources,
        )
    except workflow_definitions.PromptCapacityError as error:
        if error.measured_bytes is None:
            raise bind_leaf_capacity_error(path, error) from error
        return error.measured_bytes
    return request["prompt_bytes"]


def _backend_overflow_detail(
    run: dict[str, Any], path: str, compiled_bytes: int, *, run_dir: Path | None = None,
) -> str:
    tool = _effective_leaf_tool(run, path, run_dir=run_dir)
    if tool is None:
        return ""
    adapter = agent_backends.for_binding({"tool": tool})
    try:
        adapter.check_prompt_size(_agent_receipts.effective_leaf_mode(run["config"], path, run=run), compiled_bytes)
    except ValueError as error:
        return f" ({error})"
    return ""


def _packet_prompt_tools(run: dict, leaf: dict) -> list[str]:
    context = run["initial_context"]
    grants = {}
    if leaf.get("depends_on") or _grants.spilled_evidence(context) or leaf["path"] in ledger.history_artifacts(context):
        grants["query"] = True
    if _grants.spilled_context(context, leaf):
        grants["context/"] = True
    if context.get("review_packet", {}).get("inventory_sha256"):
        grants["packet/"] = True
    repo = _views.leaf_receives_initial_repo_view(run, leaf) or _agent_receipts.requires_repo_view(run, leaf)
    return mcp_scope.scope_tools(grants, {} if repo else None, web_search=leaf.get("permissions", {}).get("network") == ["web_search"])


def _leaf_by_path(run: dict[str, Any], path: str) -> dict[str, Any]:
    return next(item for item in run["leaves"] if item["path"] == path)


def _codex_config_path(routing: dict[str, Any]) -> str | None:
    return routing.get("backend_configs", {}).get("codex") or routing.get("codex_config")


def _apply_leaf_routing_override(
    backend: str | None,
    model: str | None,
    effort: str | None,
    role: str,
    override: dict[str, Any],
) -> tuple[str | None, str | None, str | None]:
    eff_backend = override.get("backend", backend)
    switched_backend = "backend" in override and eff_backend != backend
    if "model" in override:
        eff_model: str | None = override["model"]
    elif switched_backend:
        eff_model = None
    else:
        eff_model = model
    if "effort" in override:
        eff_effort: str | None = override["effort"]
    elif switched_backend and effort == "persistent":
        if eff_backend != "codex":
            raise ValueError("A backend override cannot silently replace persistent reasoning")
        eff_effort = effort
    elif switched_backend:
        eff_effort = (
            profiles.antigravity_default_review_effort(eff_model)
            if eff_backend == "antigravity-cli" and role in ("reviewer", "supervisor")
            else None
        )
    elif "model" in override and eff_backend == "antigravity-cli" and eff_model != model:
        eff_effort = profiles.antigravity_fixed_effort(eff_model) or effort
    else:
        eff_effort = effort
    return eff_backend, eff_model, eff_effort


def routing_for_leaf(routing: dict[str, Any], role: str, *, leaf_path: str | None = None) -> dict[str, Any]:
    if role == "reviewer":
        backend = routing["review_backend"] or routing["backend"]
        same_backend = backend == routing["backend"]
        model = routing["review_model"] or (routing["model"] if same_backend else None)
        # A writer's opt-in to a long-running mode never changes the reviewer contract.
        inherited_effort = routing["effort"] if same_backend and routing["effort"] != "persistent" else None
        effort = routing["review_effort"] or (
            profiles.antigravity_default_review_effort(model) if backend == "antigravity-cli" else inherited_effort
        )
    else:
        backend = routing["backend"]
        model = routing["model"]
        effort = routing["effort"]
        if role == "supervisor" and effort == "persistent":
            effort = None
        if effort is None and role == "supervisor" and backend == "antigravity-cli":
            effort = profiles.antigravity_default_review_effort(model)
    override = routing.get("node_overrides", {}).get(leaf_path, {}) if leaf_path is not None else {}
    eff_backend, eff_model, eff_effort = _apply_leaf_routing_override(backend, model, effort, role, override)
    explicit_node_switch = "model" in override or ("backend" in override and eff_backend != backend)
    explicit_review_switch = role == "reviewer" and (
        routing["review_model"] is not None
        or (routing["review_backend"] is not None and routing["review_backend"] != routing["backend"])
    )
    allow_switch = bool(routing["allow_provider_switch"] or explicit_node_switch or explicit_review_switch)
    backend_reason = routing["backend_reason"]
    if backend_reason is None and allow_switch:
        if explicit_node_switch:
            backend_reason = f"explicit routing.node_overrides[{leaf_path!r}]"
        elif explicit_review_switch:
            backend_reason = "explicit routing.review_backend/review_model"
    codex_cfg = _codex_config_path(routing)
    return {
        "backend": eff_backend,
        "model": eff_model,
        "effort": eff_effort,
        "use_project_bindings": routing["use_project_bindings"],
        "codex_config": Path(codex_cfg).expanduser() if codex_cfg else None,
        "allow_provider_switch": allow_switch,
        "backend_reason": backend_reason,
    }


def _check_compiled_prompt_capacity(
    run: dict[str, Any],
    composition: dict[str, Any],
    path: str,
    task_limit: tuple[LeafTask, int],
    *,
    run_dir: Path | None = None,
) -> None:
    task, limit = task_limit
    if (run.get("admission") or {}).get("packet_diff_delivery", {}).get(path, {}).get("route") == "inline":
        limit = min(limit, _effective_compiled_limit(run, path, run_dir=run_dir))
    try:
        request, _ = workflow_definitions.compile_input(
            composition,
            path,
            task.content,
            limit,
            shared_task_bytes=task.shared_size, compact_sources=task.compact_sources,
            inlined_evidence=_agent_receipts.inlined_packet_diff(run, path),
        )
    except workflow_definitions.PromptCapacityError as error:
        raise bind_leaf_capacity_error(path, error) from error
    tool = _effective_leaf_tool(run, path, run_dir=run_dir)
    if tool is not None:
        adapter = agent_backends.for_binding({"tool": tool})
        mode = _agent_receipts.effective_leaf_mode(run["config"], path, run=run)
        try:
            adapter.check_prompt_size(mode, request["prompt_bytes"])
        except ValueError as error:
            raise LeafPromptCapacityError(
                path,
                str(error),
                measured_bytes=request["prompt_bytes"],
                limit_bytes=adapter.max_prompt_bytes(mode),
            ) from error


def validate_codex_routing(config: dict[str, Any], routes: list[dict[str, Any]]) -> None:
    path = _codex_config_path(config["routing"])
    for row in routes:
        if row["tool"] != "codex":
            continue
        binding = {"tool": "codex"}
        if row.get("model"):
            binding["model"] = row["model"]
        if row.get("effective_effort"):
            binding["reasoning_effort"] = row["effective_effort"]
        routing = agent_backends.for_binding(binding, {"codex": {"config": path}}).inference_routing(row["mode"])
        if routing and routing.get("provider_table_missing"):
            raise ValueError("Selected Codex custom provider requires a model_providers table in --codex-config")
        if routing and routing.get("ambient_custom_provider_ignored"):
            ambient_path = "$CODEX_HOME/config.toml" if os.environ.get("CODEX_HOME", "").strip() else "~/.codex/config.toml"
            raise ValueError(
                f"Restricted Codex leaves ignore the ambient custom provider configured in {ambient_path}. "
                f"{_CODEX_CONFIG_REMEDIATION}"
            )
