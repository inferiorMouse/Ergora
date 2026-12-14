"""Autopilot DAG execution engine facade with pluggable per-node human checkpoints."""

from __future__ import annotations

import json
import math
import time
import uuid
from collections.abc import Callable, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import ergora.agents.invocation as agent_invocation
import ergora.agents.mcp as task_mcp
import ergora.configuration.routing as configuration_routing
import ergora.definitions.agents as agent_definitions
import ergora.definitions.skills as skill_assets
import ergora.definitions.workflows as workflow_definitions
from ergora.agents import backends, graphs
from ergora.autopilot import (
    _agent_receipts,
    _checkpoints,
    _dispatch,
    _events,
    _evidence,
    _owner_receipts,
    _projections,
    _provenance,
    _scheduler,
    _store,
    _workspace,
    observer_input,
    profiles,
    slice_metrics,
    specialist_selection,
    tool_nodes,
)
from ergora.autopilot._rounds import RoundHistoryError, revision_leaves
from ergora.autopilot._types import (
    DEFAULT_EVENT_READ_LIMIT,
    MAX_CONTEXT_FILE_BYTES,
    MAX_RESPONSE_EXCERPT_CHARS,
    MAX_RUN_STATE_BYTES,
    MAX_SUMMARY_CHARS,
    MAX_TOTAL_CONTEXT_BYTES,
    NON_EDITABLE_STATUSES,
    RUN_ID_RE,
    TERMINAL_STATUSES,
    AutopilotConflictError,
    AutopilotNotFoundError,
    CheckpointOptions,
    ClockFn,
    DecisionOptions,
    EventCallback,
    ExecContext,
    LeafRunner,
    StartOptions,
)
from ergora.configuration import catalog
from ergora.development.review import findings, ledger, preflight
from ergora.evidence.mcp_cleanup import require_same_git_repository
from ergora.execution.capabilities import execution_capability_matrix
from ergora.improvement import lessons, rsi_policy
from ergora.storage.assets import (
    canonical_json_bytes,
    canonical_sha256,
    fsync_directory,
    is_link,
    read_regular_bytes,
    write_immutable_record,
)
from ergora.storage.state import State, now

AdvanceInProgress = _scheduler.AdvanceInProgress
is_leaf_retry_eligible = _scheduler.is_leaf_retry_eligible
resolve_checkpoint_target = _checkpoints.resolve_checkpoint_target
format_event_line = _events.format_event_line

__all__ = [
    "MAX_CONTEXT_FILE_BYTES",
    "MAX_RESPONSE_EXCERPT_CHARS",
    "MAX_RUN_STATE_BYTES",
    "MAX_SUMMARY_CHARS",
    "MAX_TOTAL_CONTEXT_BYTES",
    "AdvanceInProgress",
    "AutopilotConflictError",
    "AutopilotNotFoundError",
    "CheckpointOptions",
    "ClockFn",
    "DecisionOptions",
    "EventCallback",
    "LeafRunner",
    "StartOptions",
    "advance_run",
    "append_note",
    "bind_start_options",
    "decide_run",
    "distill_terminal_lessons",
    "format_event_line",
    "inspect_run",
    "is_leaf_retry_eligible",
    "list_runs",
    "read_recent_run_events",
    "read_run_events",
    "resolve_checkpoint_target",
    "set_checkpoint",
    "start_run",
    "stop_run",
]


def bind_start_options(overrides, *, auto_advance: bool, on_event: EventCallback | None = None) -> StartOptions:
    """Bind the present transport values, retaining absent profile overrides."""
    values = {key: value for key, value in overrides.items() if value is not None}
    for key in ("human_gates", "allowed_tools", "evidence_files", "context_files"):
        if key in values:
            values[key] = tuple(values[key])
    return StartOptions(**values, auto_advance=auto_advance, on_event=on_event)


def _copy_config_for_overrides(config: dict[str, Any], options: StartOptions) -> dict[str, Any]:
    if not isinstance(config, dict):
        raise ValueError("Autopilot config must be a mapping")
    budget = config.get("budget")
    if budget is None:
        budget = {}
    if not isinstance(budget, dict):
        raise ValueError("Autopilot budget must be a mapping")
    merged = {**config, "budget": dict(budget)}
    if "defaulted_fields" in budget:
        profiles.declared_budget(budget)  # Validate provenance before removing overridden defaults.
        merged["budget"]["defaulted_fields"] = [
            key for key in budget["defaulted_fields"] if getattr(options, key, None) is None]
    if options.leaf_skills is not None:
        bindings = profiles.normalize_leaf_skills(config.get("leaf_skills", {}))
        for path, ids in profiles.normalize_leaf_skills(options.leaf_skills).items():
            bindings[path] = [*bindings.get(path, ()), *ids]
        merged["leaf_skills"] = bindings
    if options.repo_view is not None or options.context_files:
        merged["inputs"] = _override_inputs(merged.get("inputs"), options)
    return merged


def _override_inputs(inputs: Any, options: StartOptions) -> dict:
    if inputs is None:
        inputs = {}
    if not isinstance(inputs, dict) or not isinstance(inputs.get("repo_view", {}), dict):
        raise ValueError("inputs and inputs.repo_view must be mappings")
    result = dict(inputs)
    if options.repo_view is not None:
        result["repo_view"] = {**inputs.get("repo_view", {}), "commit": options.repo_view}
    if options.context_files:
        prior = profiles.normalize_context_files(inputs.get("context_files", []))
        result["context_files"] = [*prior, *options.context_files]
    return result


def _apply_budget_start_overrides(merged: dict[str, Any], options: StartOptions) -> None:
    if options.wall_seconds is not None:
        merged["budget"]["wall_seconds"] = options.wall_seconds
        if (
            type(merged["budget"].get("leaf_timeout_seconds")) is int
            and type(options.wall_seconds) is int
            and merged["budget"]["leaf_timeout_seconds"] > options.wall_seconds
        ):
            merged["budget"]["leaf_timeout_seconds"] = options.wall_seconds
    for attr in ("inactivity_timeout_seconds", "max_concurrency", "max_rounds", "checkpoint_ttl_seconds"):
        value = getattr(options, attr)
        if value is not None:
            merged["budget"][attr] = value


def _apply_start_overrides(config: dict[str, Any], options: StartOptions) -> dict[str, Any]:
    merged = _copy_config_for_overrides(config, options)
    if options.swap_review_models:
        routing = merged.get("routing", {})
        if not isinstance(routing, dict):
            raise ValueError("Autopilot routing must be a mapping")
        merged["routing"] = {**routing, "swap_review_models": True}
    if options.goal is not None:
        merged["goal"] = options.goal
    if options.workspace_dir is not None:
        merged["workspace_dir"] = str(options.workspace_dir)
    if options.acceptance_command is not None:
        merged["acceptance_command"] = options.acceptance_command
    if options.mode is not None:
        merged.pop("mode_defaulted", None)
        merged["mode"] = options.mode
    _apply_budget_start_overrides(merged, options)
    if options.auto_accept is True and profiles.FINAL_ACCEPT_GATE in options.human_gates:
        raise ValueError("Conflicting options: --auto-accept cannot be combined with --human-gate final_accept")
    normalized = profiles.normalize_config(merged, require_goal=True)
    if options.codex_config is not None:
        routing = normalized["routing"]
        routing["codex_config"] = profiles.normalize_codex_config(options.codex_config, routing.get("backend_configs", {}))
    return normalized


def _apply_runtime_checkpoint_overrides(
    resolved_checkpoints: dict[str, dict[str, str]],
    config: dict[str, Any],
    leaves: list[dict[str, Any]],
    options: StartOptions,
) -> dict[str, dict[str, str]]:
    updated = {k: dict(v) for k, v in resolved_checkpoints.items()}
    if options.auto_accept is not None:
        updated[profiles.FINAL_ACCEPT_GATE] = {
            "mode": "auto" if options.auto_accept else "human",
            "when": "after",
        }
        config["auto_accept"] = options.auto_accept
    for gate in options.human_gates:
        canonical = _checkpoints.resolve_checkpoint_target(gate, leaves)
        updated[canonical] = profiles.normalize_checkpoint_spec(canonical, "human")
        if canonical == profiles.FINAL_ACCEPT_GATE:
            config["auto_accept"] = False
    config["checkpoints"] = {k: dict(v) for k, v in updated.items()}
    return updated


def _resolve_workflow(
    state: State, workflow_name: str, workflow_version: str | None, preset_map: dict[str, dict],
) -> tuple[str, str, str | None]:
    if workflow_name in preset_map:
        root_ref = preset_map[workflow_name]["root"]
        root_id, root_version = str(root_ref["id"]), str(root_ref["version"])
        if workflow_version is not None and workflow_version != root_version:
            raise ValueError(
                f"Preset {workflow_name!r} pins workflow {root_id}@{root_version}, not version {workflow_version!r}"
            )
        installed = {(item["id"], item["version"]) for item in workflow_definitions.definitions(state)}
        if (root_id, root_version) not in installed:
            workflow_definitions.install_preset(state, workflow_name)
        return root_id, root_version, workflow_name

    matches = [item for item in workflow_definitions.definitions(state) if item["id"] == workflow_name]
    if workflow_version is not None:
        exact = [item for item in matches if item["version"] == workflow_version]
        if not exact:
            raise ValueError(f"Installed workflow not found: {workflow_name}@{workflow_version}")
        return workflow_name, workflow_version, None
    if len(matches) == 1:
        return workflow_name, str(matches[0]["version"]), None
    if len(matches) > 1:
        versions = ", ".join(sorted(str(item["version"]) for item in matches))
        raise ValueError(f"Multiple versions installed for {workflow_name!r} ({versions}); set workflow_version")
    available = ", ".join(sorted(preset_map))
    raise ValueError(f"Unknown preset or installed workflow {workflow_name!r}; bundled presets: {available}")


def _load_base_config(
    state: State,
    profile_name: str | None,
    config_path: Path | None,
    raw_config: dict[str, Any] | None,
) -> dict[str, Any]:
    sources = sum(item is not None for item in (profile_name, config_path, raw_config))
    if sources != 1:
        raise ValueError("Provide exactly one of profile_name, config_path, or raw_config")
    if profile_name is not None:
        return profiles.load_profile(state, profile_name)["config"]
    if config_path is not None:
        return profiles.read_config_document(config_path)
    if raw_config is None:
        raise RuntimeError("Run admission requires either config_path or raw_config")
    return raw_config


def _validate_coverage_leaf(
    spec: Any,
    by_path: dict[str, dict[str, Any]],
    *,
    path_key: str = "path",
    label: str = "coverage leaf",
) -> str:
    if not isinstance(spec, dict):
        raise ValueError(f"Invalid {label} declaration: expected mapping")
    leaf_path = spec.get(path_key)
    if not isinstance(leaf_path, str) or not leaf_path.strip():
        raise ValueError(f"Invalid {label} declaration: missing {path_key}")
    leaf = by_path.get(leaf_path)
    if leaf is None:
        raise ValueError(f"Declared {label} missing from compiled workflow: {leaf_path}")
    role = spec.get("role")
    if role is not None and leaf["role"] != role:
        raise ValueError(f"Declared {label} role mismatch at {leaf_path}: expected {role!r}, got {leaf['role']!r}")
    ref = leaf.get("ref") or {}
    agent_id = spec.get("agent_id")
    if agent_id is not None and ref.get("id") != agent_id:
        raise ValueError(f"Declared {label} agent_id mismatch at {leaf_path}: expected {agent_id!r}, got {ref.get('id')!r}")
    agent_ver = spec.get("agent_version")
    if agent_ver is not None and ref.get("version") != agent_ver:
        raise ValueError(
            f"Declared {label} agent_version mismatch at {leaf_path}: expected {agent_ver!r}, got {ref.get('version')!r}"
        )
    leaf_deps = set(leaf.get("depends_on") or ())
    raw_deps = spec.get("depends_on") or ()
    if not isinstance(raw_deps, list | tuple):
        raise ValueError(f"Declared {label} depends_on must be a list at {leaf_path}")
    for dep in raw_deps:
        if not isinstance(dep, str) or dep not in by_path or dep not in leaf_deps:
            raise ValueError(f"Declared {label} dependency edge missing at {leaf_path}: {dep!r}")
    return leaf_path


def _validate_role_summary_leaves(raw_coverage: dict[str, Any], by_path: dict[str, dict[str, Any]]) -> None:
    for key in ("probe_leaf", "design_leaf", "review_leaf"):
        entry = raw_coverage.get(key)
        if entry is not None:
            _validate_coverage_leaf(entry, by_path, label=key)


def _validate_required_coverage_leaves(raw_coverage: dict[str, Any], by_path: dict[str, dict[str, Any]]) -> list[str]:
    required_raw = raw_coverage.get("required_leaves") or ()
    if not isinstance(required_raw, list | tuple):
        raise ValueError("Preset coverage required_leaves must be a list")
    paths: list[str] = []
    seen: set[str] = set()
    for item in required_raw:
        leaf_path = _validate_coverage_leaf(item, by_path, label="required leaf")
        if leaf_path in seen:
            raise ValueError(f"Duplicate declared required coverage leaf: {leaf_path}")
        seen.add(leaf_path)
        paths.append(leaf_path)
    return paths


def _select_specialist_groups(
    optional_groups: dict[str, Any],
    requested_groups: list[str] | None,
    min_specialists: int,
) -> tuple[list[str], list[str]]:
    if requested_groups is None:
        return list(optional_groups.keys()), []
    unknown = [group for group in requested_groups if group not in optional_groups]
    if unknown:
        raise ValueError(
            f"Unknown specialist_groups: {', '.join(unknown)}; available: {', '.join(sorted(optional_groups))}"
        )
    if len(requested_groups) < min_specialists:
        raise ValueError(
            f"specialist_groups requires at least {min_specialists} domain group(s), got {len(requested_groups)}"
        )
    selected_groups = list(requested_groups)
    selected_set = set(selected_groups)
    skipped_groups = [group for group in optional_groups if group not in selected_set]
    return selected_groups, skipped_groups


def _admit_specialist_fanout(
    raw_coverage: dict[str, Any],
    preview_leaves: list[dict[str, Any]],
    requested_groups: list[str] | None,
    root_digest: str,
) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, str]]]:
    by_path = {leaf["path"]: leaf for leaf in preview_leaves}
    if len(by_path) != len(preview_leaves):
        raise ValueError("Compiled workflow contains duplicate leaf paths")
    _validate_role_summary_leaves(raw_coverage, by_path)
    required_paths = _validate_required_coverage_leaves(raw_coverage, by_path)
    optional_groups = raw_coverage.get("optional_domain_groups")
    if not isinstance(optional_groups, dict) or not optional_groups:
        raise ValueError("specialist-fanout preset coverage requires a non-empty optional_domain_groups mapping")
    seen_paths = set(required_paths)
    group_leaf_paths: dict[str, str] = {}
    for group_id, spec in optional_groups.items():
        if not isinstance(group_id, str) or not group_id.strip():
            raise ValueError(f"Invalid optional_domain_groups key: {group_id!r}")
        leaf_path = _validate_coverage_leaf(spec, by_path, path_key="leaf_path", label=f"domain group {group_id}")
        if leaf_path in seen_paths:
            raise ValueError(f"Duplicate leaf path in preset coverage: {leaf_path}")
        seen_paths.add(leaf_path)
        group_leaf_paths[group_id] = leaf_path
    raw_min = raw_coverage.get("min_specialists")
    if type(raw_min) is not int or not (1 <= raw_min <= len(optional_groups)):
        raise ValueError(f"Invalid specialist-fanout min_specialists: {raw_min!r}")
    selected_groups, skipped_groups = _select_specialist_groups(optional_groups, requested_groups, raw_min)
    skipped_leaf_paths = [group_leaf_paths[group] for group in skipped_groups]
    effective_leaves = _scheduler.filter_specialist_leaves(preview_leaves, skipped_leaf_paths)
    coverage_doc: dict[str, Any] = {
        "coverage_status": "specialist-fanout",
        "kind": "specialist-fanout",
        "root_digest": root_digest,
        "active_specialist_leaves": len(selected_groups),
        "total_available_specialists": len(optional_groups),
        "min_specialists": raw_min,
        "recommended_preset": raw_coverage.get("recommended_preset"),
        "selected_groups": selected_groups,
        "skipped_groups": skipped_groups,
        "skipped_leaf_paths": skipped_leaf_paths,
        "declared_leaves": [leaf["path"] for leaf in effective_leaves],
        "probe_leaf": raw_coverage.get("probe_leaf"),
        "design_leaf": raw_coverage.get("design_leaf"),
        "review_leaf": raw_coverage.get("review_leaf"),
        "canonical_directions": list(raw_coverage.get("canonical_directions") or ()),
    }
    return effective_leaves, coverage_doc, []


def _admit_generic_base(
    raw_coverage: dict[str, Any],
    preview_leaves: list[dict[str, Any]],
    requested_groups: list[str] | None,
    root_digest: str,
) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, str]]]:
    by_path = {leaf["path"]: leaf for leaf in preview_leaves}
    if len(by_path) != len(preview_leaves):
        raise ValueError("Compiled workflow contains duplicate leaf paths")
    _validate_role_summary_leaves(raw_coverage, by_path)
    required_paths = _validate_required_coverage_leaves(raw_coverage, by_path)
    recommended = raw_coverage.get("recommended_preset")
    if requested_groups is not None:
        hint = f" Use preset {recommended!r} instead." if isinstance(recommended, str) and recommended else ""
        raise ValueError(f"specialist_groups is not supported on generic-base workflow.{hint}")
    coverage_doc: dict[str, Any] = {
        "coverage_status": "generic-base",
        "kind": "generic-base",
        "root_digest": root_digest,
        "active_specialist_leaves": 0,
        "total_available_specialists": 0,
        "recommended_preset": recommended,
        "selected_groups": [],
        "skipped_groups": [],
        "skipped_leaf_paths": [],
        "declared_leaves": required_paths,
        "probe_leaf": raw_coverage.get("probe_leaf"),
        "design_leaf": raw_coverage.get("design_leaf"),
        "review_leaf": raw_coverage.get("review_leaf"),
        "canonical_directions": list(raw_coverage.get("canonical_directions") or ()),
    }
    diag: dict[str, str] = {
        "code": "generic_base_coverage",
        "severity": "info",
        "message": "Workflow uses generic-base coverage (active_specialist_leaves=0).",
    }
    if isinstance(recommended, str) and recommended.strip():
        diag["remediation"] = f"Use preset {recommended} for specialist domain fan-out coverage."
    return list(preview_leaves), coverage_doc, [diag]


def _admit_preset_coverage(
    previewed: dict[str, Any],
    preview_leaves: list[dict[str, Any]],
    raw_coverage: dict[str, Any] | None,
    requested_groups: list[str] | None,
    *,
    preset_runtime: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, str]]]:
    root_digest = str(previewed["root"]["digest"])
    if raw_coverage is None:
        if requested_groups is not None:
            raise ValueError("specialist_groups is only supported on specialist-fanout workflows with declared coverage")
        kind = preset_runtime or "custom-unclassified"
        coverage_doc: dict[str, Any] = {
            "coverage_status": kind,
            "kind": kind,
            "root_digest": root_digest,
            "active_specialist_leaves": 0,
            "total_available_specialists": 0,
            "recommended_preset": None,
            "selected_groups": [],
            "skipped_groups": [],
            "skipped_leaf_paths": [],
            "declared_leaves": [leaf["path"] for leaf in preview_leaves] if preset_runtime else [],
            "probe_leaf": None,
            "design_leaf": None,
            "review_leaf": None,
            "canonical_directions": [],
        }
        diagnostics = [] if preset_runtime else [{
            "code": "workflow_coverage_unclassified",
            "severity": "info",
            "message": "Workflow has no preset coverage classification (custom-unclassified; active_specialist_leaves=0).",
        }]
        return list(preview_leaves), coverage_doc, diagnostics
    kind = raw_coverage.get("kind")
    if kind == "generic-base":
        return _admit_generic_base(raw_coverage, preview_leaves, requested_groups, root_digest)
    if kind == "specialist-fanout":
        return _admit_specialist_fanout(raw_coverage, preview_leaves, requested_groups, root_digest)
    raise ValueError(f"Unsupported preset coverage kind: {kind!r}")


def _build_flow_map_requirements(
    leaves: list[dict[str, Any]],
    initial_context: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    active_paths = {leaf["path"] for leaf in leaves}
    original_identities, identity_error = _dispatch.extract_flow_map_identities(initial_context)
    requirements: list[dict[str, Any]] = []
    diagnostics: list[dict[str, str]] = []
    for leaf in leaves:
        port = leaf.get("required_flow_map")
        if not isinstance(port, str) or not port:
            continue
        producer = leaf.get("flow_map_producer")
        producer_ok = (
            isinstance(producer, str)
            and producer in active_paths
            and producer in set(leaf.get("depends_on") or ())
        )
        compatible = producer_ok and original_identities is not None
        reason = None if compatible else ("unverified-producer" if not producer_ok else identity_error)
        entry: dict[str, Any] = {
            "leaf": leaf["path"],
            "short_leaf": leaf["short_path"],
            "port": port,
            "producer": producer if isinstance(producer, str) else None,
            "compatible": compatible,
            "satisfied": compatible,
            "status": "satisfied" if compatible else "incompatible",
        }
        if compatible and original_identities is not None:
            entry["baseline_sha256"] = str(original_identities["baseline"]["raw_sha256"])
            entry["source_sha256"] = str(original_identities["source"]["source_sha256"])
        elif reason is not None:
            entry["reason"] = reason
            diagnostics.append({
                "code": "required_flow_map_unsatisfied",
                "severity": "warning",
                "message": (
                    f"Leaf {leaf['path']} cannot satisfy required_flow_map port {port!r} ({reason}); "
                    "dispatch will fail closed unless the FlowMap contract is satisfied."
                ),
                "remediation": (
                    "Supply inputs.extra.baseline.raw_sha256 and inputs.extra.source.source_sha256 "
                    "with an upstream FlowMap producer, or select a workflow without required_flow_map."
                ),
            })
        requirements.append(entry)
    return requirements, diagnostics


def _initial_advisory_blockers(config: dict[str, Any]) -> list[dict[str, Any]]:
    raw_items = config["inputs"].get("carryover_blockers") or ()
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in raw_items:
        item = _store.build_advisory_blocker_item(
            producer_leaf=entry["producer_leaf"],
            attempt=entry["attempt"],
            round_num=entry["round"],
            payload=entry,
            source="carryover",
        )
        if item is not None and item["id"] not in seen:
            seen.add(item["id"])
            items.append(item)
    return items


def _skill_attachment_requirements(
    store_root: Path,
    previewed: dict[str, Any],
    routes: list[dict[str, str]],
) -> tuple[list[dict[str, Any]], list[str]]:
    by_path = {
        str(item["path"]): item
        for item in previewed.get("instances") or ()
        if isinstance(item, dict) and item.get("kind") == "agent"
    }
    bundle_cache: dict[tuple[str, str], dict[str, Any]] = {}
    mandatory = []
    diagnostics: list[dict[str, Any]] = []
    for route in routes:
        leaf_path = route["path"]
        compiled_leaf = by_path.get(leaf_path)
        if compiled_leaf is None:
            continue
        attachments = task_mcp.uninlined_skill_attachments(store_root, compiled_leaf, bundle_cache=bundle_cache)
        if attachments and route["mode"] == "text-only":
            diagnostics.append(
                task_mcp.text_only_skill_attachment_diagnostic(leaf_path, attachments, tool=route["tool"])
            )
        elif attachments:
            mandatory.append(leaf_path)
    return diagnostics, mandatory


def _admit_evidence_trust(
    initial_context: dict[str, Any],
) -> tuple[dict[str, Any] | None, list[dict[str, str]]]:
    trust = _store.evaluate_evidence_trust(initial_context)
    if trust is None:
        return None, []
    if trust["tier"] == 1:
        raise ValueError(f"measured-adoption requires frozen execution evidence: {trust['reason']}")
    return trust, [{
        "code": "evidence_operator_attestation_only",
        "severity": "info",
        "message": (
            "Measured-adoption review uses operator-attested evidence only "
            f"(evidence_trust_level={trust['evidence_trust_level']}, measured_adoption_eligible=false, "
            f"status={trust['measured_adoption_status']})."
        ),
    }]


def _build_initial_run_doc(
    run_id: str,
    config: dict[str, Any],
    profile_name: str | None,
    metadata: dict[str, Any],
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "dependency_graph_version": 2,
        "render_policy": workflow_definitions.RENDER_POLICY_V3,
        "projection_policy": _projections.PROJECTION_POLICY_V1,
        "resource_meter": {},
        "kind": "autopilot-run",
        "run_id": run_id,
        "project": config["project"],
        "project_revision": metadata["project_revision"],
        "profile_name": profile_name or config.get("name"),
        "workflow": metadata["workflow"],
        "manifest_digest": metadata["manifest_digest"],
        "preview_sha256": metadata["preview_sha256"],
        "config": config,
        "checkpoints": metadata["checkpoints"],
        "checkpoint_changes": [],
        "leaves": metadata["leaves"],
        "node_states": _store.initial_node_states(metadata["leaves"]),
        "initial_context": metadata["initial_context"],
        "admission": metadata["admission"],
        "advisory_blocker_handoffs": metadata["advisory_blocker_handoffs"],
        "feedback_notes": [],
        "decision_history": [],
        "round_history": [],
        "in_flight": None,
        "in_flight_leaves": [],
        "stop_request": None,
        "reconciliation": None,
        "input_seq": 0,
        "round": 1,
        "cursor": 0,
        "status": "running",
        "pending_decision": None,
        "acceptance_report": None,
        "stop_reason": None,
        "acceptance_note": None,
        "execution_elapsed_seconds": 0.0,
        "created_at": now(),
        "updated_at": now(),
        "finished_at": None,
    }


def _initialize_incumbent(run: dict) -> None:
    admission = run["admission"]
    if _store.is_optimization_loop(run) and admission.get("workspace_dir"):
        context = run["initial_context"]
        context["workspace_branch"] = _workspace.workspace_branch(Path(admission["workspace_dir"]))
        run["working_incumbent_head"] = context["workspace_baseline_head"]
        run["working_incumbent_view"] = context.get("repo_view")
        if run["working_incumbent_view"] and run["working_incumbent_view"]["commit"] != run["working_incumbent_head"]:
            raise ValueError("Optimization planner repo_view must match the workspace baseline")


def _admission_stub_run(
    config: dict[str, Any],
    leaves: list[dict[str, Any]],
    context: dict[str, Any] | None = None,
    *,
    admission: dict[str, Any] | None = None,
) -> dict[str, Any]:
    stub: dict[str, Any] = {
        "projection_policy": _projections.PROJECTION_POLICY_V1,
        "config": config,
        "leaves": leaves,
    }
    if context is not None:
        stub["initial_context"] = context
    if admission:
        stub["admission"] = admission
    return stub


def _initial_admission_meta(
    coverage_doc: dict[str, Any],
    root: dict[str, Any],
    preset_map: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    meta: dict[str, Any] = {"coverage": coverage_doc}
    if coverage_doc.get("kind") == "optimization-loop":
        meta["ledger_window"] = 4
    locked = workflow_definitions.preset_leaf_projections_for_root(
        root, catalog=preset_map, include_historical=True,
    )
    if locked is not None:
        meta["preset_leaf_projections"] = locked
    return meta


def _swap_review_models(config: dict, previewed: dict, bundled: dict) -> None:
    """Resolve the opposite preset requests before mode selection and native binding."""
    routing = config["routing"]
    if not routing.get("swap_review_models"):
        return
    if bundled.get("id") != "engineering-review":
        raise ValueError("Model rotation requires the bundled engineering-review preset")
    requests = {node["path"]: node["backend_request"] for node in previewed["instances"] if node["kind"] == "agent"}
    overrides = routing.setdefault("node_overrides", {})
    for left, right in (("root/architecture", "root/correctness"), ("root/code-quality", "root/test-quality")):
        for path, partner in ((left, right), (right, left)):
            target = requests[partner]
            spec = catalog.tool_effort_spec(target["tool"])
            if not spec:
                raise ValueError("Engineering review model lacks an effort binding")
            effort_key = spec[0]
            overrides.setdefault(path, {}).update(
                backend=target["tool"], model=target["model"], effort=target[effort_key],
            )
    routing["allow_provider_switch"] = True
    routing["backend_reason"] = "Explicit routing.swap_review_models for engineering-review"


def _round_options(previewed, config, leaves, opts):
    if "feedback_node" in config.get("loop", {}) and not any(item["kind"] == "agent" and item["path"] == config["loop"]["feedback_node"]
                                    for item in previewed["instances"]):
        raise ValueError("Loop feedback_node must select an admitted Agent leaf")
    overrides = config["routing"].get("node_overrides", {})
    mode_paths = frozenset(path for path, fields in overrides.items() if "mode" in fields)
    return graphs.RoundOptions("autopilot", config["budget"]["max_prompt_bytes"],
        allowed_tools=opts.allowed_tools, mode_paths=mode_paths,
        max_concurrency=config["budget"]["max_concurrency"],
        leaf_routes={leaf["path"]: _dispatch.routing_for_leaf(config["routing"], leaf["role"], leaf_path=leaf["path"])
                     for leaf in leaves
                     if leaf["readonly_safe"] or _workspace.workspace_authorized(config, leaf) or leaf["path"] in mode_paths},
        resolved_timeouts=profiles.resolve_timeouts(config, leaves, previewed["instances"], workflow_definitions.presets_by_id()))


def _default_readonly_mode(project, instance, options, *, required):
    path = instance["path"]
    binding, _ = graphs.select_graph_leaf_binding(project, instance, {}, options)
    try:
        adapter = backends.for_binding(binding, {"codex": {"config": options.leaf_routes[path]["codex_config"]}})
        return backends.scoped_mode(
            None, adapter=adapter, path=path, required=required, check_available=task_mcp.check_available,
        )
    except (OSError, ValueError) as error:
        raise ValueError(
            f"Autopilot leaf {path} (role={instance['role']}) cannot use {binding['tool']}: {error}"
        ) from error


def _resolve_leaf_modes(project, previewed, options, stub_run, *, native):
    """Freeze modes before budgeting inline evidence. Never probe a blind or custom runner."""
    config = stub_run["config"]
    overrides = config["routing"].setdefault("node_overrides", {})
    diagnostics = []
    defaults = {}
    instances = {item["path"]: item for item in previewed["instances"]}
    for leaf in stub_run["leaves"]:
        path = leaf["path"]
        if "capability" in leaf:
            continue
        explicit = overrides.get(path, {}).get("mode")
        if _projections.is_blind_proposer_leaf(config, path, run=stub_run):
            overrides.setdefault(path, {}).update(mode="text-only", mode_defaulted=explicit is None)
        elif _workspace.workspace_authorized(config, leaf):
            if explicit not in (None, "workspace-task-mcp"):
                raise ValueError(f"{path}: workspace-authorized leaf requires mode='workspace-task-mcp', got {explicit!r}")
            if explicit is None:
                overrides.setdefault(path, {}).update(mode="workspace-task-mcp", mode_defaulted=True)
        elif native and leaf["readonly_safe"] and config.get("mode_defaulted") and explicit is None:
            mode, diagnostic = _default_readonly_mode(
                project, instances[path], options,
                required="repo_view" in config["inputs"] and "workspace" in leaf["permissions"]["read"],
            )
            defaults[path] = mode
            if diagnostic:
                diagnostics.append(diagnostic)

    _pin_default_modes(config, defaults)
    return diagnostics


def _pin_default_modes(config, defaults):
    """Keep homogeneous defaults at run scope and freeze differences for dispatch and recovery."""
    overrides = config["routing"]["node_overrides"]
    if set(defaults.values()) == {"task-mcp"}:
        config["mode"] = "task-mcp"
    for path, mode in defaults.items():
        if mode != config["mode"]:
            overrides.setdefault(path, {}).update(mode=mode, mode_defaulted=True)


def _workspace_dependent_paths(leaves: list[dict[str, Any]], ws_paths: set[str]) -> set[str]:
    if not ws_paths:
        return set()
    by_path = {leaf["path"]: leaf for leaf in leaves}
    dependent: set[str] = set()

    def _depends(path: str, seen: set[str]) -> bool:
        if path in ws_paths or path in dependent:
            return True
        if path in seen or path not in by_path:
            return False
        seen.add(path)
        if any(_depends(dep, seen) for dep in by_path[path].get("depends_on", ())):
            dependent.add(path)
            return True
        return False

    for leaf in leaves:
        _depends(leaf["path"], set())
    return dependent - ws_paths


def _admit_readonly_resource_mode(
    stub_run: dict[str, Any],
    leaf: dict[str, Any],
    opts: StartOptions,
    workspace_flags: tuple[bool, bool],
) -> tuple[set[str], bool]:
    config = stub_run["config"]
    context = stub_run["initial_context"]
    has_workspace_peer, depends_on_workspace = workspace_flags
    path = leaf["path"]
    if _projections.is_blind_proposer_leaf(config, path, run=stub_run):
        return set(), False
    mode = _dispatch.effective_leaf_mode(config, path, run=stub_run)
    selected = [
        item["source"] for item in _store.spilled_context(context, leaf)
        if _projections.attachment_entry_visible_for_leaf(stub_run, leaf, item)
    ]
    spilled = selected[0] if selected else None
    spilled_ev = [
        item for item in _store.spilled_evidence(context)
        if _projections.attachment_entry_visible_for_leaf(stub_run, leaf, item)
    ]
    if spilled and (mode != "task-mcp" or opts.leaf_runner is not None):
        raise ValueError(f"{path}: context file {spilled} requires a native task-mcp backend (mode={mode})")
    if spilled_ev and (mode != "task-mcp" or opts.leaf_runner is not None):
        raise ValueError(
            f"{path}: oversized evidence {spilled_ev[0]['name']} requires a native task-mcp backend (mode={mode})"
        )
    reads_workspace = "workspace" in leaf["permissions"]["read"]
    if reads_workspace and "repo_view" in config["inputs"] and mode != "task-mcp":
        raise ValueError(f"{path}: inputs.repo_view requires an admitted native task-mcp leaf with workspace read permission")
    needs_capture = depends_on_workspace or (has_workspace_peer and (reads_workspace or _store.is_round_planner(stub_run, leaf)))
    if needs_capture and opts.leaf_runner is None and mode != "task-mcp":
        raise ValueError(
            f"{path}: depends on a workspace-authorized leaf and requires native task-mcp mode (mode={mode})"
        )
    return set(selected), reads_workspace and mode == "task-mcp"


def _resource_modes(config, leaves, context, opts, *, admission_meta: dict[str, Any] | None = None):
    unclaimed = {item["source"] for item in _store.spilled_context(context)}
    view = config["inputs"].get("repo_view")
    ws_paths = {item["path"] for item in leaves if _workspace.workspace_authorized(config, item)}
    ws_dependents = _workspace_dependent_paths(leaves, ws_paths)
    has_workspace_peer = bool(ws_paths)
    stub_run = _admission_stub_run(config, leaves, context, admission=admission_meta)
    repo_paths = []
    for leaf in leaves:
        path = leaf["path"]
        if "capability" in leaf:
            continue
        if path in ws_paths:
            unclaimed.difference_update(
                item["source"]
                for item in _store.spilled_context(context, leaf)
                if _projections.attachment_entry_visible_for_leaf(stub_run, leaf, item)
            )
        elif leaf["readonly_safe"]:
            claimed, uses_repo = _admit_readonly_resource_mode(
                stub_run, leaf, opts, (has_workspace_peer, path in ws_dependents),
            )
            unclaimed.difference_update(claimed)
            if uses_repo:
                repo_paths.append(path)
    if unclaimed:
        raise ValueError(f"No Agent leaf has a read grant for spilled context: {sorted(unclaimed)}")
    if view and (not repo_paths or opts.leaf_runner is not None):
        raise ValueError("inputs.repo_view requires an admitted native task-mcp leaf with workspace read permission")
    return repo_paths


def _unsupported_override_paths(overrides: dict, leaves: list[dict]) -> set[str]:
    paths = {leaf["path"] for leaf in leaves}
    return {
        path for path, fields in overrides.items() if path not in paths and (
            fields.keys() - profiles.TIMEOUT_FIELDS or not any(leaf.startswith(path + "/") for leaf in paths)
        )
    }


def _validate_override_paths(config: dict, raw_leaves: list[dict], selected: list[dict], coverage: dict) -> None:
    overrides = config["routing"].get("node_overrides", {})
    unknown = _unsupported_override_paths(overrides, raw_leaves + selected)
    if unknown:
        raise ValueError(f"routing.node_overrides refers to unknown leaf path(s): {', '.join(sorted(unknown))}")
    excluded = _unsupported_override_paths(overrides, selected)
    if excluded:
        raise ValueError(
            f"routing.node_overrides leaf path(s) excluded by specialist selection: {', '.join(sorted(excluded))} "
            f"(selected groups: {', '.join(coverage['selected_groups'])})"
        )


def _freeze_lessons(state, config, context, scope, routes):
    recalled = lessons.recall_lessons(state, config["project"], repo_scope=scope, backends=frozenset(row["tool"] for row in routes),
                                      goal=config["goal"] or config["inputs"]["task_text"] or "", limit=3, max_bytes=4096)
    if scope:
        context["repo_scope"] = scope
    if recalled["handles"]:
        context["recalled_lessons"] = {**recalled, "handles": list(recalled["handles"])}


def _admit_workspace_dir(state: State, config: dict[str, Any], *, check_git_root: bool = True) -> Path | None:
    if not config.get("workspace_dir"):
        return None
    resolved = _workspace.validate_workspace_dir(
        config["workspace_dir"], state_root=state.root, check_git_root=check_git_root,
    )
    config["workspace_dir"] = str(resolved)
    return resolved


def _attach_workspace_admission(
    state: State,
    config: dict[str, Any],
    initial_context: dict[str, Any],
    admission: dict[str, Any],
    *,
    workspace_authorized: bool = True,
) -> None:
    has_acc = config.get("acceptance_command") is not None
    if has_acc:
        resolved = _admit_workspace_dir(state, config, check_git_root=False)
        if resolved is None:
            raise ValueError("acceptance_command requires workspace_dir")
        sandbox_ok, sandbox_err = _workspace.probe_acceptance_host_sandbox(resolved)
        if not sandbox_ok:
            reason = sandbox_err or "sandbox_unavailable"
            raise ValueError(
                f"Host cannot enforce acceptance_command sandbox ({reason}). "
                "Omit acceptance_command / --acceptance-arg or run on Linux with Landlock ABI >= 4."
            )
        _workspace.verify_workspace_identity(resolved, check_git_root=True)
        admission["acceptance_command"] = dict(config["acceptance_command"])
        admission["acceptance_command_sha256"] = canonical_sha256(config["acceptance_command"])
    else:
        resolved = _admit_workspace_dir(state, config, check_git_root=True)
    if resolved is not None:
        if workspace_authorized:
            _workspace.verify_workspace_clean_for_admission(resolved)
        initial_context["workspace_baseline_head"] = _workspace.git_head(resolved)
        initial_context["workspace_identity"] = _workspace.workspace_identity(resolved)
        admission["workspace_dir"] = str(resolved)


def _admit_slice_policy(admission: dict, config: dict, project: dict) -> None:
    if admission["coverage"]["kind"] == "workspace-loop":
        policy = admission["slice_policy"] = slice_metrics.development_policy(config["inputs"]["extra"])
        if base := policy["review_base"]:
            _workspace._verify_commit_exists(Path(admission.get("workspace_dir") or project["repo"]), base, label="review_base")


def _leaf_paged_evidence_mode(
    stub_run: dict[str, Any],
    leaf: dict[str, Any],
    evidence: tuple[list[dict[str, Any]], list[dict[str, Any]], bool, bool],
) -> str | None:
    spilled_ev_items, inline_ev_items, named_spill, named_inline = evidence
    context = stub_run["initial_context"]
    leaf_spilled_ctx = any(
        _projections.attachment_entry_visible_for_leaf(stub_run, leaf, item)
        for item in _store.spilled_context(context, leaf)
    )
    leaf_spilled_ev = (
        any(_projections.attachment_entry_visible_for_leaf(stub_run, leaf, item) for item in spilled_ev_items)
        if named_spill
        else bool(spilled_ev_items)
    )
    if named_inline:
        if not any(_projections.attachment_entry_visible_for_leaf(stub_run, leaf, item) for item in inline_ev_items):
            return None
    elif named_spill and not leaf_spilled_ev and not leaf_spilled_ctx:
        return None
    return _dispatch.effective_leaf_mode(stub_run["config"], leaf["path"], run=stub_run)


def _paged_evidence_admitted(
    config: dict[str, Any],
    leaf_spec: tuple[list[dict[str, Any]], dict[str, Any] | None],
    context: dict[str, Any],
) -> bool:
    leaves, admission_meta = leaf_spec
    spilled_ev_items = _store.spilled_evidence(context)
    inline_ev_items = [item for item in (context.get("evidence_files") or ()) if isinstance(item, dict)]
    named_spill = bool(spilled_ev_items) and all(isinstance(item.get("name"), str) for item in spilled_ev_items)
    named_inline = bool(inline_ev_items) and all(isinstance(item.get("name"), str) for item in inline_ev_items)
    stub_run = _admission_stub_run(config, leaves, context, admission=admission_meta)
    evidence = (spilled_ev_items, inline_ev_items, named_spill, named_inline)
    modes = {
        mode
        for leaf in leaves
        if "capability" not in leaf
        and not _projections.is_blind_proposer_leaf(config, leaf["path"], run=stub_run)
        and (mode := _leaf_paged_evidence_mode(stub_run, leaf, evidence)) is not None
    }
    if (named_inline or named_spill) and not modes:
        return True
    return bool(modes) and modes <= {"task-mcp", "workspace-task-mcp"}


def _freeze_start_context(config, project, leaf_spec, opts, artifacts):
    leaves, admission_meta = leaf_spec if isinstance(leaf_spec, tuple) else (leaf_spec, None)
    if config["inputs"].get("repo_view", {}).get("commit") == "packet-head" and opts.review_packet is None:
        raise ValueError("inputs.repo_view commit packet-head requires --review-packet")
    initial_context = _store.snapshot_initial_context(
        config,
        project,
        options=opts,
        artifact_staging=artifacts,
        paged_evidence=lambda context: _paged_evidence_admitted(config, (leaves, admission_meta), context),
    )
    view = config["inputs"].get("repo_view")
    if admission_meta is not None and "problem_brief" in initial_context:
        admission_meta["problem_brief_sha256"] = canonical_sha256(initial_context["problem_brief"])
    if view and view["commit"] == "packet-head":
        view["commit"] = initial_context["review_packet"]["repository"]["head"]
    if opts.preflight is not None:
        packet = initial_context.get("review_packet")
        if not packet or not all(leaf["role"] == "reviewer" for leaf in leaves):
            raise ValueError("--preflight requires --review-packet and a reviewer-only workflow")
        subject = view["commit"] if view else packet["packet_sha256"]
        expected = preflight.binding(packet, subject, initial_context["extra"].get("review_scope", "static-only"))
        initial_context["preflight"] = preflight.read(opts.preflight, expected)
    return initial_context, _resource_modes(config, leaves, initial_context, opts, admission_meta=admission_meta)


def _bind_revision_target(admission, config, bundled, leaves):
    rule = config.get("loop", {})
    revise_from = rule.get("revise_from")
    if bundled and "benchmark" not in rule and revise_from is None:
        revise_from = bundled.get("revise_from")
    if revise_from is not None:
        reset = revision_leaves({leaf["path"]: leaf for leaf in leaves}, revise_from)
        if "feedback_node" in rule and rule["feedback_node"] not in reset:
            raise ValueError("revise_from must rerun the loop feedback_node for each measurement")
        admission["revise_from"] = revise_from


def _format_spilled_admission_error(error: ValueError, initial_context: dict[str, Any]) -> ValueError:
    sources = [item["source"] for item in _store.spilled_context(initial_context)]
    spilled_ev = [item["name"] for item in _store.spilled_evidence(initial_context)]
    details = []
    if sources:
        details.append(f"Frozen context files: {', '.join(sources)}")
    if spilled_ev:
        details.append(f"Spilled evidence files: {', '.join(spilled_ev)}")
    return ValueError(f"{error}. {'; '.join(details)}") if details else error


def _stage_specialist_selection(
    state: State,
    staging: ExitStack,
    config: dict[str, Any],
    previewed: dict[str, Any],
    coverage: tuple[dict[str, Any] | None, list[dict[str, Any]], dict[str, Any], bool],
) -> tuple[Path, dict[str, Any], list[dict[str, Any]], dict[str, Any], str, str]:
    raw_coverage, effective_leaves, coverage_doc, benchmark = coverage
    if raw_coverage is None:
        raise RuntimeError("Specialist staging requires raw coverage metadata")
    definitions_root = Path(staging.enter_context(TemporaryDirectory(prefix="ergora-specialists-")))
    staged, selection_sha = specialist_selection.stage_selected_workflow(
        state.root, definitions_root, previewed, raw_coverage, config,
    )
    selected_leaves = _scheduler.extract_leaves(staged)
    if benchmark:
        coverage_doc["declared_leaves"] = [leaf["path"] for leaf in selected_leaves]
    elif selected_leaves != effective_leaves:
        raise ValueError("Frozen specialist selection differs from the admitted leaf schedule")
    coverage_doc.update(root_digest=staged["root"]["digest"], skipped_leaf_paths=[], selection_sha256=selection_sha)
    return definitions_root, staged, selected_leaves, staged["grant"], staged["root"]["id"], staged["root"]["version"]


def _resolve_project_skills(state: State, stub_run: dict) -> dict[str, Path]:
    config = stub_run["config"]
    selection = config.get("leaf_skills", {})
    for path in selection:
        if _projections.is_blind_proposer_leaf(config, path, run=stub_run):
            raise ValueError(f"Cannot attach leaf_skills to a blind proposer: {path}")
    sources = {}
    for selector in sorted({item for items in selection.values() for item in items}):
        name, digest = skill_assets.parse_leaf_selector(selector)
        if digest is not None:
            doc = skill_assets.get(state, config["project"], digest)
            if doc["name"] != name:
                raise ValueError(f"Project Skill name differs from selector: {selector}")
            sources[selector] = Path(doc["path"])
    return sources


def _freeze_execution_capabilities(admission: dict, bound: graphs.BoundRoundOptions) -> None:
    rows = {}
    operations = set()
    if admission.get("workspace_dir"):
        operations.update(("workspace_shell", "resource_limits"))
    if admission.get("acceptance_command"):
        operations.add("strict_acceptance")
    for path, pin in bound.leaf_bindings.items():
        adapter = backends.for_binding(pin["binding"])
        capabilities = adapter.composition_policy(pin["mode"])["capabilities"]
        sandbox = capabilities["backend_sandbox"]
        rows[path] = {**sandbox, "mode": pin["mode"], "task_mcp": capabilities["task_mcp"]["status"]}
        if sandbox.get("requested") == "current-container":
            operations.add("current_container")
    for path, row in bound.tool_bindings.items():
        if row["capability"] == "job.local":
            intent = row["intent"]
            rows[path] = {"requested": intent.get("isolation"), "effective": intent.get("qualified_cpu_profile", "host")}
            operations.add("resource_limits")
    if operations:
        matrix = execution_capability_matrix(strict_acceptance_enforced="strict_acceptance" in operations)
        rows.update({name: matrix[name] for name in sorted(operations)})
    if rows:
        admission["execution_capabilities"] = rows


def _check_review_inputs(stub: dict, opts: StartOptions) -> None:
    if opts.preflight is None and opts.prior_review is None:
        return
    for leaf in stub["leaves"]:
        projection = _projections.effective_run_projection(stub, leaf)
        if projection.mode == _projections.PROJECTION_BLIND_PROBLEM_BRIEF:
            raise ValueError(f"Blind leaf {leaf['path']} cannot receive preflight or prior review evidence")
        if opts.prior_review and _projections.has_attachment_exclusions(stub, projection):
            raise ValueError("Cannot expose prior review obligations across attachment exclusions")


def _admit_review_context(state: State, run_id: str | None, config: dict, context: dict, root: dict) -> None:
    if findings.engineering(root) and "review_packet" in context:
        ledger.candidate({**context, "repo_view": config["inputs"].get("repo_view", {})})
    if run_id is None:
        return
    directory, prior = _store.load_run_state(state, run_id)
    if (not findings.engineering(root) or not findings.engineering(prior["workflow"])
            or prior["project"] != config["project"] or "review_packet" not in context
            or prior["status"] not in ("awaiting_acceptance", "completed", "aborted")):
        raise ValueError("Select a settled engineering review of the same project and a new packet")
    report = prior.get("acceptance_report") or {}
    if not report.get("review_ledger"):
        raise ValueError("Prior review lacks a complete original ledger")
    leaves = _store.bind_frozen_review_requirements(directory, prior, complete=True)
    receipts = []
    for leaf in leaves:
        original = _agent_receipts.verify_agent_leaf(state, prior, leaf)
        _dispatch.verify_opening_rendering(original.task, prior, leaf,
            _dispatch.OpeningAttempt(original.dispatch_round, original.receipt["agent_run_id"]), original.supplied_input["request"])
        receipts.append(original.receipt)
    _store.verify_report_reviewer_verdicts(run_id, report, {leaf["path"]: leaf for leaf in leaves}, receipts)
    _provenance.verify_report_review_provenance(directory, prior, report, receipts)
    rounds = report["review_ledger"]["rounds"]
    current = ledger.candidate(context)
    if (current["baseline"] != rounds[0]["baseline"]
            or any(record["candidate_head"] == current["candidate_head"] for record in rounds)):
        raise ValueError("Re-review requires an unchanged baseline and requirements with a new candidate")
    context["prior_review"] = rounds


def _prepare_start_admission(
    state: State,
    config: dict[str, Any],
    project: dict[str, Any],
    opts: StartOptions,
    staging: ExitStack,
) -> dict[str, Any]:
    preset_map = workflow_definitions.presets_by_id()
    root_id, root_version, preset_id = _resolve_workflow(
        state, config["workflow"], config["workflow_version"], preset_map,
    )
    root_doc = workflow_definitions.get(state, root_id, root_version, material=True)
    definition = root_doc["definition"]
    grant = {"schema_version": 1, "permissions": definition["permissions"], "limits": definition["limits"]}
    previewed = workflow_definitions.preview(state.root, root_id, root_version, grant)
    profiles.bind_workflow_budget(config, previewed["root"], preset_map)
    raw_leaves = _scheduler.extract_leaves(previewed)
    raw_coverage = workflow_definitions.preset_coverage_for_root(
        previewed["root"], preset_id=preset_id, catalog=preset_map,
    )
    bundled = next((item for item in preset_map.values() if item["root"] == previewed["root"]), {})
    preset_runtime = bundled.get("runtime")
    effective_leaves, coverage_doc, coverage_diags = _admit_preset_coverage(
        previewed, raw_leaves, raw_coverage, config.get("specialist_groups"), preset_runtime=preset_runtime
    )
    definitions_root = state.root
    benchmark = specialist_selection.benchmark_binding(config)
    if benchmark and coverage_doc["kind"] != "specialist-fanout":
        raise ValueError("Benchmark jobs require the specialist workflow")
    if coverage_doc["skipped_leaf_paths"] or benchmark:
        definitions_root, previewed, effective_leaves, grant, root_id, root_version = _stage_specialist_selection(
            state, staging, config, previewed, (raw_coverage, effective_leaves, coverage_doc, bool(benchmark)),
        )
    _swap_review_models(config, previewed, bundled)
    _validate_override_paths(config, raw_leaves, effective_leaves, coverage_doc)
    base_resolved_checkpoints = _checkpoints.resolve_checkpoint_map(config["checkpoints"], effective_leaves)
    effective_checkpoints = _apply_runtime_checkpoint_overrides(base_resolved_checkpoints, config, effective_leaves, opts)
    needs_staging = bool(config["inputs"]["context_files"] or opts.review_packet is not None or opts.evidence_files)
    scratch = Path(staging.enter_context(TemporaryDirectory(dir=state.root))) if needs_staging else None
    artifacts = scratch / "artifacts" if scratch else None
    _admit_workspace_dir(state, config, check_git_root=(config.get("acceptance_command") is None))
    admission_meta = _initial_admission_meta(coverage_doc, previewed["root"], preset_map)
    stub_run = _admission_stub_run(config, effective_leaves, admission=admission_meta)
    if _projections.is_reviewer_only_workflow(stub_run):
        config["inputs"]["extra"] = profiles.normalize_extra(config["inputs"]["extra"], reviewer_only=True)
    _projections.validate_run_projections(stub_run)
    _check_review_inputs(stub_run, opts)
    project_skills = _resolve_project_skills(state, stub_run)
    options = _round_options(previewed, config, effective_leaves, opts)
    mode_diags = _resolve_leaf_modes(project, previewed, options, stub_run, native=opts.leaf_runner is None)
    initial_context, repo_paths = _freeze_start_context(
        config, project, (effective_leaves, admission_meta), opts, artifacts,
    )
    _admit_review_context(state, opts.prior_review, config, initial_context, previewed["root"])
    packet = ({"directory": str(opts.review_packet.absolute()), "packet_sha256": initial_context["review_packet"]["packet_sha256"]}
              if opts.review_packet else None)
    leaf_modes = {leaf["path"]: _dispatch.effective_leaf_mode(config, leaf["path"], run=stub_run)
                  for leaf in effective_leaves}
    overrides = config["routing"]["node_overrides"]
    options = replace(options, review_packet=packet, mode=config["mode"], modes=leaf_modes,
                      report_effort=any(fields.keys() - profiles.TIMEOUT_FIELDS for fields in overrides.values()))
    owner_clock = _owner_receipts.admit(state.root, config, effective_leaves, opts, leaf_modes)
    root_inputs = config["inputs"]["extra"]
    if benchmark:
        root_inputs = {**root_inputs, "benchmark-request": config["loop"]["benchmark"]["request"]}
    try:
        bound = graphs.bind_round_options(previewed, root_inputs, options, native=(state, project), selected_paths=leaf_modes)
    except ValueError as error:
        detailed = _format_spilled_admission_error(error, initial_context)
        if detailed is not error:
            raise detailed from error
        raise
    routes = bound.bindings
    _dispatch.validate_codex_routing(config, routes)
    scope = _store.admission_repo_scope(project, config, initial_context, previewed["root"], routes)
    _freeze_lessons(state, config, initial_context, scope, routes)
    evidence_trust, trust_diags = _admit_evidence_trust(initial_context)
    flow_map_reqs, flow_map_diags = _build_flow_map_requirements(effective_leaves, initial_context)
    workspace_requested = any(
        path == "workspace" or path.startswith("workspace/")
        for leaf in effective_leaves if leaf["readonly_safe"] and leaf_modes[leaf["path"]] == "text-only"
        for path in leaf["permissions"]["read"]
    )
    skill_diagnostics, mandatory_skills = _skill_attachment_requirements(definitions_root, previewed, routes)
    all_diagnostics: list[dict[str, Any]] = [
        *coverage_diags,
        *mode_diags,
        *flow_map_diags,
        *trust_diags,
        *skill_diagnostics,
    ]
    admission = _store.admission_report(
        config,
        initial_context,
        routes,
        _store.AdmissionSections(
            workspace_requested=workspace_requested,
            diagnostics=all_diagnostics,
            metadata=admission_meta,
            flow_map_requirements=flow_map_reqs,
            evidence_trust=evidence_trust,
        ),
    )
    admission["mandatory_skill_attachments"] = mandatory_skills
    _bind_revision_target(admission, config, bundled, effective_leaves)
    admission["resolved_timeouts"] = bound.resolved_timeouts
    _attach_workspace_admission(
        state,
        config,
        initial_context,
        admission,
        workspace_authorized=(
            _store.is_optimization_loop(_admission_stub_run(config, effective_leaves, admission=admission))
            and any(_workspace.workspace_authorized(config, leaf) for leaf in effective_leaves)
        ),
    )
    _admit_slice_policy(admission, config, project)
    if opts.leaf_runner is None:
        _freeze_execution_capabilities(admission, bound)
    repo_paths = _admit_repo_view_paths(
        _admission_stub_run(config, effective_leaves, initial_context, admission=admission), repo_paths, project,
    )
    if benchmark:
        admission["diagnostic_rounds"] = int("diagnostic" in config["loop"]["benchmark"])
    if bound.tool_bindings:
        admission["tool_bindings"] = bound.tool_bindings
    return {
        "artifacts": artifacts,
        "repo_paths": repo_paths,
        "owner_clock": owner_clock,
        "leaf_bindings": bound.leaf_bindings,
        "definitions_root": definitions_root,
        "project_skills": project_skills,
        "root_id": root_id,
        "root_version": root_version,
        "preset_id": preset_id,
        "grant": grant,
        "previewed": previewed,
        "leaves": effective_leaves,
        "checkpoints": effective_checkpoints,
        "initial_context": initial_context,
        "admission": admission,
        "coverage": coverage_doc,
        "advisory_blocker_handoffs": _initial_advisory_blockers(config),
    }


def _prepare_run_manifest(directory: Path, admitted: dict, config: dict, owner_run_id: str | None) -> dict:
    root, identity, version = admitted["definitions_root"], admitted["root_id"], admitted["root_version"]
    grant = admitted["grant"]
    with ExitStack() as staging:
        skills = None
        expected = admitted["previewed"]
        if selection := config.get("leaf_skills"):
            skills = Path(staging.enter_context(TemporaryDirectory(prefix="ergora-leaf-skills-"))) / "leaf-skills"
            stub_run = _admission_stub_run(config, admitted["leaves"], admission=admitted["admission"])
            indexed = {
                path for path in selection
                if _dispatch.effective_leaf_mode(config, path, run=stub_run) in ("task-mcp", "workspace-task-mcp")
            }
            workflow_definitions.stage_leaf_skills(
                skills, selection, indexed_leaves=indexed, project_sources=admitted["project_skills"],
            )
            expected = workflow_definitions.preview(root, identity, version, grant, leaf_skill_root=skills)
        manifest = workflow_definitions.prepare_manifest(
            root, identity, version, grant, directory, owner_run_id=owner_run_id, leaf_skill_root=skills,
        )
    checked = workflow_definitions.inspect_manifest(directory, material=True, include_inventory=True)
    if (
        checked["manifest"]["preview_sha256"] != expected["preview_sha256"]
        or checked["digest"] != manifest["digest"]
        or checked["manifest"]["root"]["digest"] != admitted["coverage"]["root_digest"]
        or checked.get("owner_run_id") != owner_run_id
    ):
        raise ValueError("Frozen Autopilot manifest differs from the admitted preview")
    if selection:
        admitted["admission"]["leaf_skills"] = _store.leaf_skill_bindings(checked)
    return checked


def _admit_repo_view_paths(run: dict, repo_paths: list[str], project: dict) -> list[str]:
    """Check workspace-derived grants before dispatch and return the initial view recipients."""
    config, admission, leaves = run["config"], run["admission"], run["leaves"]
    explicit = config["inputs"].get("repo_view")
    initial = repo_paths if explicit else []
    writers = {leaf["path"] for leaf in leaves if _workspace.workspace_authorized(config, leaf)}
    if not writers:
        return initial
    downstream = _workspace_dependent_paths(leaves, writers)
    readers = {route["path"] for route in admission["routes"] if route["mode"] == "task-mcp"} & set(repo_paths)
    candidate = False
    for leaf in leaves:
        path = leaf["path"]
        if path not in readers or not leaf["readonly_safe"]:
            continue
        if path in downstream or _agent_receipts.requires_candidate_repo_view(run, leaf):
            candidate = True
        elif not explicit and run["initial_context"].get("workspace_baseline_head"):
            initial.append(path)
    if candidate or (initial and not explicit):
        require_same_git_repository(admission["workspace_dir"], project["repo"])
    return initial


def _publish_repo_view_grant(run_dir: Path, admitted: dict[str, Any], config: dict[str, Any], project: dict[str, Any]) -> None:
    context = admitted["initial_context"]
    if request := config["inputs"].get("repo_view"):
        repo, paths, commit = Path(project["repo"]), admitted["repo_paths"], request["commit"]
    elif (
        (ws_dir := admitted["admission"].get("workspace_dir"))
        and (commit := context.get("workspace_baseline_head"))
        and (paths := admitted["repo_paths"])
    ):
        repo, request = Path(ws_dir), {"commit": commit}
    else:
        return
    context["repo_view"] = _store.freeze_repo_view(run_dir, repo, request)
    _store.record_repo_view_ci_dirs(context, repo, run_dir / "artifacts/repo-view.json")
    for route in admitted["admission"]["routes"]:
        if route["path"] not in paths:
            continue
        route.update(requested_mode="repo-ro", effective_mode="task-mcp", commit=commit)


def _publish_read_grants(run_dir, admitted, config, project):
    artifacts = admitted["artifacts"]
    if artifacts and artifacts.exists():
        for subdir in ("context", "evidence", "blocks"):
            target = artifacts / subdir
            if target.exists():
                fsync_directory(target)
        fsync_directory(artifacts)
        artifacts.rename(run_dir / "artifacts")
        fsync_directory(run_dir)
    _evidence.publish(run_dir, admitted["initial_context"])
    _publish_repo_view_grant(run_dir, admitted, config, project)


def _save_opening(run_dir: Path, run: dict[str, Any]) -> dict[str, Any]:
    if "owner_clock" not in run:
        return _store.save_run_state(run_dir, run)
    _owner_receipts.create(run_dir)
    return _store.save_run_state(run_dir, run, owner_opening=True)


def _write_admitted_acceptance_record(
    run_dir: Path, run_id: str, manifest_digest: str, admission: dict[str, Any],
) -> str | None:
    if admission.get("workspace_dir") is None and admission.get("acceptance_command") is None:
        return None
    acc_record = {
        "schema_version": 1,
        "run_id": run_id,
        "manifest_digest": manifest_digest,
        "workspace_dir": admission.get("workspace_dir"),
        "acceptance_command": admission.get("acceptance_command"),
        "slice_policy": admission.get("slice_policy"),
    }
    if len(canonical_json_bytes(acc_record)) > 65_536:
        raise ValueError("Frozen acceptance-command admission record exceeds 65536-byte limit")
    write_immutable_record(run_dir / "acceptance-command.json", acc_record)
    acc_record_sha = canonical_sha256(acc_record)
    admission["acceptance_command_record_sha256"] = acc_record_sha
    return acc_record_sha


def start_run(
    state: State,
    *,
    profile_name: str | None = None,
    config_path: Path | None = None,
    raw_config: dict[str, Any] | None = None,
    options: StartOptions | None = None,
) -> dict[str, Any]:
    """Bootstrap, freeze manifest, and launch an Autopilot run from a profile or config."""
    opts = options or StartOptions()
    base_config = _load_base_config(state, profile_name, config_path, raw_config)
    config = _apply_start_overrides(base_config, opts)
    project = state.project(config["project"])
    project_revision = int(project["revision"])
    staging = ExitStack()
    run_dir = None
    state_persisted = False
    try:
        admitted = _prepare_start_admission(state, config, project, opts, staging)
        root_id, root_version, preset_id = admitted["root_id"], admitted["root_version"], admitted["preset_id"]
        owner_clock = admitted["owner_clock"]
        admission = admitted["admission"]

        run_id = uuid.uuid4().hex[:16]
        run_dir = _store.run_dir(state, run_id, create=True)
        with _store.state_lock(run_dir):
            owner_run_id = run_id if owner_clock is not None else None
            _publish_read_grants(run_dir, admitted, config, project)
            checked = _prepare_run_manifest(run_dir / "manifest", admitted, config, owner_run_id)
            acc_record_sha = _write_admitted_acceptance_record(run_dir, run_id, checked["digest"], admission)
            bindings: dict[str, Any] = {
                "run_id": run_id, "manifest_digest": checked["digest"], "leaves": admitted["leaf_bindings"],
            }
            if acc_record_sha is not None:
                bindings["acceptance_command_record_sha256"] = acc_record_sha
            write_immutable_record(run_dir / "leaf-bindings.json", bindings)
            admission["leaf_bindings_sha256"] = canonical_sha256(bindings)
            timeout_record = {
                "schema_version": 1,
                "run_id": run_id,
                "manifest_digest": checked["digest"],
                "root": checked["manifest"]["root"],
                "resolved_timeouts": admission["resolved_timeouts"],
            }
            write_immutable_record(run_dir / "timeout-policies.json", timeout_record)
            admission["resolved_timeouts_sha256"] = canonical_sha256(timeout_record)
            workflow_meta = {"id": root_id, "version": root_version, "preset": preset_id}
            run = _build_initial_run_doc(
                run_id,
                config,
                profile_name,
                {
                    "project_revision": project_revision,
                    "workflow": workflow_meta,
                    "manifest_digest": checked["digest"],
                    "preview_sha256": checked["manifest"]["preview_sha256"],
                    "checkpoints": admitted["checkpoints"],
                    "leaves": admitted["leaves"],
                    "initial_context": admitted["initial_context"],
                    "admission": admission,
                    "advisory_blocker_handoffs": admitted["advisory_blocker_handoffs"],
                },
            )
            _initialize_incumbent(run)
            specialist_selection.verify_frozen_selection(checked, run, _scheduler.extract_leaves)
            _projections.validate_manifest_projections(run, checked["composition"], checked["manifest"]["root"])
            _dispatch.freeze_packet_diff_delivery_plan(run, checked["composition"])
            prompt_budgets = _dispatch.compute_initial_prompt_budgets(run, checked["composition"])
            if run["initial_context"].get("recalled_lessons") and any(b["base_headroom_bytes"] < 0 for b in prompt_budgets.values()):
                del run["initial_context"]["recalled_lessons"]
                _dispatch.freeze_packet_diff_delivery_plan(run, checked["composition"])
                prompt_budgets = _dispatch.compute_initial_prompt_budgets(run, checked["composition"])
            _dispatch.check_initial_prompt_capacity(run, checked["composition"], prompt_budgets)
            admission["prompt_budgets"] = prompt_budgets
            admission["diagnostics"].extend(_dispatch.prompt_headroom_diagnostics(prompt_budgets))
            _dispatch.verify_run_binding(state, run)
            if owner_clock is not None:
                run["owner_clock"] = owner_clock
            if "tool_bindings" in admission:
                admission["tool_clock"] = tool_nodes.grant_clock(config["budget"]["wall_seconds"])
                write_immutable_record(run_dir / "tool-grant.json", {
                    "run_id": run_id, "manifest_digest": run["manifest_digest"], "project_revision": run["project_revision"],
                    "bindings": admission["tool_bindings"], "clock": admission["tool_clock"],
                    **tool_nodes.benchmark_grant(run)})
            if admission.get("leaf_skills"):
                workflow_definitions.seal_attachment_manifest(checked)
            persisted = _save_opening(run_dir, run)
            state_persisted = True
            run_started_details: dict[str, Any] = {
                "project": config["project"],
                "workflow": workflow_meta,
                "manifest_digest": checked["digest"],
                "mode": config["mode"],
                "max_concurrency": config["budget"]["max_concurrency"],
                "diagnostics": admission["diagnostics"],
            }
            if acc_record_sha is not None:
                run_started_details["acceptance_command_record_sha256"] = acc_record_sha
            _events.append_event(
                run_dir,
                "run_started",
                run_started_details,
                on_event=opts.on_event,
            )
            _events.append_event(
                run_dir,
                "round_started",
                {
                    "round": 1,
                    "max_rounds": config["budget"]["max_rounds"],
                    "source": "initial",
                },
                on_event=opts.on_event,
            )
        staging.close()
        if not opts.auto_advance:
            return persisted
        ctx = ExecContext(
            state,
            run_dir,
            opts.leaf_runner,
            opts.clock,
            opts.on_event,
            opts.heartbeat_interval_seconds,
        )
        return _after_transition(state, _scheduler.drive_run(ctx, run_id))
    except Exception:
        if run_dir is not None and not state_persisted and _owner_receipts.directory(run_dir) is None:
            # TemporaryDirectory also reclaims sealed read-only trees on rollback.
            with TemporaryDirectory(dir=run_dir.parent) as cleanup:
                run_dir.rename(Path(cleanup) / "unpublished")
        raise
    finally:
        staging.close()


_DISTILL_MIN_WALL_SECONDS = 180.0
_DISTILL_MAX_WALL_SECONDS = 300.0
_DISTILL_MIN_TOKENS = 65_536
_DISTILL_MAX_TOKENS = 262_144


def _decode_synthesis_response(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, str):
        raise ValueError("Synthesis backend returned non-string artifacts.response")
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 2 and lines[-1].strip() == "```":
            text = "\n".join(lines[1:-1]).strip()
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("Synthesis backend artifacts.response must be a JSON object")
    return parsed


def _metered_synthesis_tokens(document: dict[str, Any]) -> int:
    telemetry = document.get("telemetry")
    if isinstance(telemetry, dict) and type(telemetry.get("total_tokens")) is int and telemetry["total_tokens"] > 0:
        return int(telemetry["total_tokens"])
    native = document.get("native_usage")
    if isinstance(native, dict) and native.get("available"):
        sdk_tokens = native.get("sdk_tokens")
        if isinstance(sdk_tokens, dict) and type(sdk_tokens.get("totalTokens")) is int and sdk_tokens["totalTokens"] > 0:
            return int(sdk_tokens["totalTokens"])
    raise ValueError("Synthesis backend returned no positive metered token count")


def _build_distill_sender(
    backend: str,
    *,
    model: str | None = None,
    effort: str | None = None,
    codex_config: Path | str | None = None,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    binding: dict[str, Any] = {"tool": backend}
    if model is not None:
        binding["model"] = model
    if effort is not None:
        binding = configuration_routing.apply_tool_effort(binding, effort)
    agent_invocation.validate_binding("reviewer", binding, formal=True)
    schema = agent_definitions.result_schema(["response"], False)
    resolved_codex = Path(codex_config).expanduser() if codex_config is not None else None

    def send(request: dict[str, Any]) -> dict[str, Any]:
        payload = canonical_json_bytes(request).decode("utf-8")
        prompt = (
            "You are performing a read-only 2-pass lesson distillation on a verified Ergora terminal signal.\n"
            "Follow request.passes strictly against the observation JSON below without assuming unverified causes.\n"
            "Set artifacts.response to ONLY one raw JSON object (no prose, no markdown fences) with exact keys:\n"
            '{"evidence_sha256": "<exact request.evidence_sha256>", "selected_fact": "<category>" or null}\n'
            "Use null for selected_fact unless the evidence unambiguously supports the requested category.\n\n"
            f"Observation JSON:\n{payload}\n"
        )
        raw_timeout = request["timeout_seconds"]
        if not isinstance(raw_timeout, int | float) or isinstance(raw_timeout, bool) or not math.isfinite(raw_timeout) or raw_timeout <= 0:
            raise ValueError("Retrospective wall or cost cap exhausted")
        timeout = min(_DISTILL_MAX_WALL_SECONDS, float(raw_timeout))
        deadline = time.monotonic() + timeout
        inactivity = min(180.0, timeout)
        with TemporaryDirectory(prefix="ergora-distill-") as tmp:
            root = Path(tmp)
            cwd = root / "cwd"
            cwd.mkdir(mode=0o700)
            output = root / "out"
            doc = agent_invocation.invoke(
                binding,
                "reviewer",
                prompt,
                cwd,
                output,
                timeout,
                schema,
                codex_config=resolved_codex,
                mode="text-only",
                deadline=deadline,
                inactivity_timeout=inactivity,
            )
            if doc.get("status") != "succeeded" or not isinstance(doc.get("result"), str):
                raise RuntimeError(f"Synthesis backend failed: {doc.get('error') or doc.get('status')}")
            result = json.loads(read_regular_bytes(Path(doc["result"]), max_bytes=262_144).decode("utf-8"))
            response = _decode_synthesis_response((result.get("artifacts") or {}).get("response"))
            return {"tokens": _metered_synthesis_tokens(doc), "response": response}

    return send


@dataclass(frozen=True)
class DistillSynthesisOptions:
    """Opt-in read-only backend routing for synthesizing an ambiguous terminal signal."""

    backend: str
    model: str | None = None
    effort: str | None = None
    codex_config: Path | str | None = None


def _default_distill_budget(evidence: dict[str, Any]) -> rsi_policy.ObserverBudget:
    raw_wall = evidence.get("wall_seconds")
    wall = (
        float(raw_wall)
        if isinstance(raw_wall, int | float) and not isinstance(raw_wall, bool)
        else _DISTILL_MIN_WALL_SECONDS
    )
    seconds = min(_DISTILL_MAX_WALL_SECONDS, max(_DISTILL_MIN_WALL_SECONDS, wall))
    raw_tokens = evidence.get("metered_tokens")
    observed_tokens = int(raw_tokens) if type(raw_tokens) is int and raw_tokens > 0 else _DISTILL_MIN_TOKENS
    tokens = min(_DISTILL_MAX_TOKENS, max(_DISTILL_MIN_TOKENS, observed_tokens))
    return rsi_policy.ObserverBudget(time.monotonic() + seconds, tokens, seconds)


def distill_terminal_lessons(
    state: State,
    run_id: str,
    *,
    send=None,
    budget=None,
    synthesis: DistillSynthesisOptions | None = None,
) -> dict:
    """Read the committed terminal evidence and recheck its identity before saving a local lesson."""
    if synthesis is not None and send is not None:
        raise ValueError("Cannot combine explicit send transport with synthesis options")
    sender = (
        _build_distill_sender(
            synthesis.backend,
            model=synthesis.model,
            effort=synthesis.effort,
            codex_config=synthesis.codex_config,
        )
        if synthesis is not None
        else send
    )
    directory, run = _store.load_run_projection(state, run_id)
    snapshot = run["admission"]["coverage"]["root_digest"]

    def evidence():
        return observer_input.lesson_evidence(state, run["project"], run_id, snapshot)

    @contextmanager
    def commit_guard(expected):
        with _store.state_lock(directory):
            _, current = _store.load_run_projection(state, run_id)
            yield current["state_sha256"] == expected

    current_evidence = evidence()
    effective_budget = budget
    if sender is not None and effective_budget is None and synthesis is not None:
        effective_budget = _default_distill_budget(current_evidence)
    return lessons.distill_lessons(
        state,
        current_evidence,
        send=sender,
        budget=effective_budget,
        recheck=evidence,
        commit_guard=commit_guard,
    )


def _after_transition(state: State, run: dict) -> dict:
    if run["status"] in ("completed", "failed") and run["config"].get("distill_lessons"):
        distill_terminal_lessons(state, run["run_id"])
    return run


def _prepare_advance_context(
    state: State,
    run_id: str,
    *,
    leaf_runner: LeafRunner | None = None,
    clock: ClockFn | None = None,
    on_event: EventCallback | None = None,
) -> ExecContext:
    run_dir, run = _store.load_run_state(state, run_id)
    _checkpoints.require_checkpoint_clock(run, clock)
    if "owner_clock" in run and leaf_runner is not None:
        raise ValueError("Owner-backed dispatch requires the native runner")
    _store.external_context(run_dir, run["initial_context"], verify=True)
    _store.bind_frozen_review_requirements(run_dir, run)
    if specialist_selection.benchmark_binding(run["config"]):
        manifest = workflow_definitions.inspect_manifest(run_dir / "manifest", material=True, include_inventory=True)
        specialist_selection.verify_frozen_selection(manifest, run, _scheduler.extract_leaves)
    _checkpoints.verify_benchmark_history(state, run_dir, run)
    return ExecContext(state, run_dir, leaf_runner, clock, on_event)


def advance_run(
    state: State,
    run_id: str,
    *,
    leaf_runner: LeafRunner | None = None,
    clock: ClockFn | None = None,
    on_event: EventCallback | None = None,
) -> dict[str, Any]:
    """Continue a runnable Autopilot run until completion, checkpoint, or reconciliation."""
    ctx = _prepare_advance_context(state, run_id, leaf_runner=leaf_runner, clock=clock, on_event=on_event)
    return _after_transition(state, _scheduler.drive_run(ctx, run_id))


def retry_failed_run(
    state: State,
    run_id: str,
    *,
    leaf_runner: LeafRunner | None = None,
    clock: ClockFn | None = None,
    on_event: EventCallback | None = None,
) -> dict[str, Any]:
    """Retry failed read-only or authorized workspace Agent leaves in a failed Autopilot run while preserving verified siblings."""
    ctx = _prepare_advance_context(state, run_id, leaf_runner=leaf_runner, clock=clock, on_event=on_event)
    return _after_transition(state, _scheduler.drive_run(ctx, run_id, retry_failed=True))


def has_current_round_pre_dispatch_failure(state: State, run: dict[str, Any], path: str) -> bool:
    """Return True iff durable current-round events prove a pre-dispatch failure for path."""
    run_id = run.get("run_id")
    round_num = run.get("round")
    if not isinstance(run_id, str) or not run_id or type(round_num) is not int:
        return False
    run_dir = _store.runs_dir(state, create=False) / run_id
    if not run_dir.is_dir():
        return False
    return _scheduler._current_round_pre_dispatch_failure(run_dir, round_num, path)


def is_retry_target_eligible(state: State, run: dict[str, Any], path: str) -> bool:
    """Shared read-only check matching scheduler retry verification for CLI recovery hints."""
    run_id = run.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        return False
    return _scheduler.is_retry_target_eligible_readonly(
        state, state.root / "autopilot" / "runs" / run_id, run, path,
    )


def is_run_retry_eligible(state: State, run: dict[str, Any]) -> bool:
    """Shared read-only batch retry eligibility predicate matching retry_failed_run."""
    run_id = run.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        return False
    return _scheduler.is_run_retry_eligible_readonly(
        state, state.root / "autopilot" / "runs" / run_id, run,
    )


def set_checkpoint(
    state: State,
    run_id: str,
    target: str,
    *,
    mode: str,
    options: CheckpointOptions | None = None,
) -> dict[str, Any]:
    """Dynamically register a checkpoint change under the original run identity without blocking on live leaves."""
    opts = options or CheckpointOptions()
    for _attempt in range(3):
        run_dir, snapshot = _store.load_run_state(state, run_id)
        preverified: dict[str, Any] | None = None
        pending_snap = snapshot.get("pending_decision")
        if isinstance(pending_snap, dict) and pending_snap.get("kind") == "final_acceptance":
            preverified = _checkpoints.preverify_round_workspace_evidence(
                ExecContext(state, run_dir), snapshot, snapshot.get("leaves", ()),
            )
        try:
            with _store.state_lock(run_dir):
                _, run = _store.load_run_state(state, run_id)
                if _checkpoints.expire_if_past_deadline(run_dir, run, opts.clock) is not None:
                    raise AutopilotConflictError(f"Autopilot run {run_id} expired: {run['stop_reason']}")
                if run["status"] in NON_EDITABLE_STATUSES:
                    raise AutopilotConflictError(f"Cannot modify checkpoints on run {run_id} (status={run['status']})")
                canonical = _checkpoints.resolve_checkpoint_target(target, run["leaves"])
                spec_input: Any = {"mode": mode, **({"when": opts.when} if opts.when is not None else {})}
                spec = profiles.normalize_checkpoint_spec(canonical, spec_input)
                if "owner_clock" in run and canonical == profiles.FINAL_ACCEPT_GATE:
                    _owner_receipts.require_manual_final(spec)
                scope = _checkpoints.checkpoint_scope(run, canonical, spec)
                released_pending = _checkpoints.release_pending_checkpoint_if_unblocked(
                    ExecContext(state, run_dir, preverified_captures=preverified), run, canonical, spec, opts,
                )
                change_record = {
                    "recorded_at": now(),
                    "run_id": run["run_id"],
                    "manifest_digest": run["manifest_digest"],
                    "preview_sha256": run["preview_sha256"],
                    "round": run["round"],
                    "node": canonical,
                    "previous": run["checkpoints"].get(canonical),
                    "updated": spec,
                    "applies_to": scope,
                    "released_paused_checkpoint": released_pending,
                }
                run["checkpoints"][canonical] = spec
                run["checkpoint_changes"].append(change_record)
                persisted = _store.save_run_state(run_dir, run)
                _events.append_event(run_dir, "checkpoint_updated", change_record)
                return persisted
        except _checkpoints.PreverifyStaleError:
            continue
    raise AutopilotConflictError(f"Autopilot run {run_id} evidence changed concurrently during set_checkpoint")


def stop_run(
    state: State,
    run_id: str,
    *,
    reason: str | None = None,
    clock: ClockFn | None = None,
) -> dict[str, Any]:
    """Explicitly register human STOP without blocking on an in-flight leaf."""
    run_dir, _ = _store.load_run_projection(state, run_id)
    archive_error = None
    with _store.state_lock(run_dir):
        _, run = _store.load_run_projection(state, run_id)
        # An invalid saved expiry cannot prevent an explicit STOP.
        with suppress(_checkpoints.InvalidCheckpointExpiry):
            if _checkpoints.expire_if_past_deadline(run_dir, run, clock) is not None:
                raise AutopilotConflictError(f"Autopilot run {run_id} already expired: {run['stop_reason']}")
        if run["status"] in TERMINAL_STATUSES:
            raise AutopilotConflictError(f"Autopilot run {run_id} is already terminal (status={run['status']})")
        cleaned = reason.strip() if isinstance(reason, str) and reason.strip() else "stopped by operator"
        stop_record = _store.write_stop_flag(run_dir, run_id, cleaned)
        run["stop_request"] = stop_record
        try:
            run = _store.resolve_round_history(run_dir, run)
        except RoundHistoryError as error:
            if _store.driver_is_active(run_dir):
                raise
            archive_error = error
        else:
            completed = _record_stop_locked(state, run_dir, run, cleaned)
            if completed is not None:
                return completed
    # STOP is durable before a provider or workspace writer is contacted. Recovery addresses saved IDs only.
    observed = _scheduler.refresh_tool_attempts(state, run, cancel=True)
    observed.update(_scheduler.refresh_workspace_attempts(state, run, cancel=True))
    if archive_error is not None:
        raise archive_error
    with _store.state_lock(run_dir):
        _, run = _store.load_run_state(state, run_id)
        if run["status"] in TERMINAL_STATUSES:
            return run
        if any(outcome.needs_reconciliation for outcome in observed.values()):
            run["reconciliation"] = {"reason": "Original job or workspace writer cleanup is unconfirmed",
                                     "attempts": {key: value.summary for key, value in observed.items()}}
            return _store.save_run_state(run_dir, run)
        extra_event = _scheduler.observe_in_flight_for_stop(state, run, observed=observed)
        return _checkpoints.finalize_stopped(run_dir, run, cleaned, extra_event=extra_event)


def _record_stop_locked(state: State, run_dir: Path, run: dict, reason: str) -> dict | None:
    if run["status"] in ("running", "stopping") and _store.driver_is_active(run_dir):
        if run["status"] != "stopping":
            run.update(status="stopping", stop_reason=reason)
            _events.append_event(run_dir, "stop_requested", {"run_id": run["run_id"], "round": run["round"], "reason": reason})
        return _store.save_run_state(run_dir, run)
    in_flight = _store.active_in_flight_list(run)
    active_nodes = {str(item.get("node") or "") for item in in_flight}
    cfg = run.get("config") or {}
    has_active_workspace = bool(in_flight) and any(
        leaf["path"] in active_nodes and _workspace.workspace_authorized(cfg, leaf)
        for leaf in (run.get("leaves") or ())
    )
    has_pending_acceptance = _workspace.has_pending_acceptance_artifacts(run_dir)
    if (
        not has_pending_acceptance
        and ((not (run.get("admission") or {}).get("tool_bindings") and not has_active_workspace) or not in_flight)
    ):
        extra_event = _scheduler.observe_in_flight_for_stop(state, run)
        return _checkpoints.finalize_stopped(run_dir, run, reason, extra_event=extra_event)
    run.update(status="stopping", stop_reason=reason)
    _store.save_run_state(run_dir, run)
    return None


def _commit_pending_decision(
    ctx: ExecContext,
    run: dict,
    request: _checkpoints.DecisionRequest,
    expected_id: str | None,
    *,
    preverified_captures: dict[str, Any] | None = None,
) -> tuple[dict, dict]:
    if _checkpoints.expire_if_past_deadline(ctx.run_dir, run, ctx.clock, on_event=ctx.on_event) is not None:
        raise AutopilotConflictError(f"Autopilot checkpoint expired for run {run['run_id']}: {run['stop_reason']}")
    pending = run.get("pending_decision")
    if run["status"] not in ("awaiting_decision", "awaiting_acceptance") or pending is None:
        raise AutopilotConflictError(f"Autopilot run {run['run_id']} has no pending human decision (status={run['status']})")
    if pending["kind"] == "external_action" and expected_id is None:
        raise ValueError(f"External action requires the displayed decision ID {pending['decision_id']}")
    if "owner_clock" in run and request.action in ("approve", "revise", "rollback") and expected_id is None:
        raise ValueError("Owner-backed Autopilot decisions require the original decision ID")
    if expected_id is not None and pending["decision_id"] != expected_id:
        raise AutopilotConflictError(f"Stale or duplicate decision_id {expected_id!r}; current pending is {pending['decision_id']!r}")
    if request.action not in ("rollback", "abort") and _workspace.has_pending_rollback_intent(
        ctx.run_dir, str(pending["decision_id"]),
    ):
        raise AutopilotConflictError(
            f"Pending rollback intent exists for decision {pending['decision_id']!r}; "
            "retry the interrupted 'rollback' decision or 'abort' the run"
        )
    decision_ctx = replace(ctx, preverified_captures=preverified_captures) if preverified_captures is not None else ctx
    entry = _checkpoints.apply_decision(decision_ctx, run, request)
    persisted = _store.save_run_state(ctx.run_dir, run)
    if request.action in ("rollback", "abort"):
        _workspace.clear_rollback_intent(ctx.run_dir, str(entry["decision_id"]))
    return persisted, entry


def _require_pending_id(run: dict, action: str, expected_id: str | None) -> None:
    pending = run.get("pending_decision")
    if pending is None:
        raise AutopilotConflictError(f"No pending decision to {action}. Use status to inspect the current run.")
    if expected_id != pending["decision_id"]:
        raise AutopilotConflictError(f"Review the current decision card and send: {action} {pending['decision_id']}")


def append_note(
    state: State,
    run_id: str,
    note: str,
    *,
    source: str = "operator-guidance",
    on_event: EventCallback | None = None,
) -> dict[str, Any]:
    """Append timestamped operator guidance durably to an active or paused Autopilot run."""
    cleaned = note.strip() if isinstance(note, str) else ""
    if not cleaned:
        raise ValueError("Operator note must be non-empty")
    if len(cleaned) > 16_384:
        raise ValueError("Operator note exceeds 16384 characters")
    directory, _ = _store.load_run_state(state, run_id)
    with _store.state_lock(directory):
        _, run = _store.load_run_state(state, run_id)
        if run["status"] in TERMINAL_STATUSES:
            raise AutopilotConflictError(f"Cannot add note to terminal Autopilot run {run_id} (status={run['status']})")
        entry = {"round": run["round"], "source": source, "note": cleaned, "recorded_at": now()}
        run["feedback_notes"].append(entry)
        persisted = _store.save_run_state(directory, run)
        _events.append_event(
            directory,
            "operator_note_added",
            {"round": run["round"], "source": source, "note": cleaned[:512]},
            on_event=on_event,
        )
        return persisted


def _decide_run_locked_once(
    ctx: ExecContext,
    run_id: str,
    request: _checkpoints.DecisionRequest,
    opts: DecisionOptions,
    preverified_captures: dict[str, Any] | None,
) -> tuple[dict[str, Any], bool]:
    action = request.action
    with _store.state_lock(ctx.run_dir):
        _, run = _store.load_run_state(ctx.state, run_id)
        if "owner_clock" in run and opts.leaf_runner is not None:
            raise ValueError("Owner-backed decisions require the native runner")
        if action != "abort":
            _store.external_context(ctx.run_dir, run["initial_context"], verify=True)
            _checkpoints.verify_benchmark_history(ctx.state, ctx.run_dir, run)
        _checkpoints.require_checkpoint_clock(run, opts.clock)
        expected_id = opts.expected_decision_id
        if opts.require_pending:
            _require_pending_id(run, action, expected_id)
        entry = next((item for item in run["decision_history"] if item["decision_id"] == expected_id), None)
        if entry is None:
            run, entry = _commit_pending_decision(
                ctx, run, request, expected_id, preverified_captures=preverified_captures,
            )
        else:
            _store.bind_frozen_review_requirements(ctx.run_dir, run)
            try:
                request.require_match(entry)
            except ValueError as error:
                raise AutopilotConflictError(str(error)) from error
            _store.confirm_decision_view(ctx.run_dir, run)
            if entry.get("action") in ("rollback", "abort"):
                _workspace.clear_rollback_intent(ctx.run_dir, str(entry["decision_id"]))
        _checkpoints.publish_decision_events(ctx, entry)
        resumable = run["status"] == "running" and run["decision_history"][-1]["decision_id"] == entry["decision_id"]
        return run, resumable


def record_host_check_receipt(
    state: State,
    run_id: str,
    receipt: dict[str, Any],
    *,
    expected_round: int | None = None,
    on_event: EventCallback | None = None,
) -> dict[str, Any]:
    """Durably record a host-verified fixed-check receipt onto an active or paused Autopilot run."""
    normalized = _projections.normalize_host_check_receipt(receipt)
    if expected_round is not None and (type(expected_round) is not int or expected_round < 1):
        raise ValueError(f"Host check expected_round must be a positive integer, got {expected_round!r}")
    if expected_round is not None and "round" in normalized and normalized["round"] != expected_round:
        raise ValueError(
            f"Host check receipt round {normalized['round']} disagrees with expected_round {expected_round}"
        )
    bound_round = expected_round if expected_round is not None else normalized.get("round")
    if bound_round is None:
        raise ValueError("Host check receipt requires an explicit round or expected_round binding")
    directory, _ = _store.load_run_state(state, run_id)
    with _store.state_lock(directory):
        _, run = _store.load_run_state(state, run_id)
        if run["status"] in TERMINAL_STATUSES:
            raise AutopilotConflictError(
                f"Cannot record host check on terminal Autopilot run {run_id} (status={run['status']})"
            )
        if bound_round != run["round"]:
            raise AutopilotConflictError(
                f"Host check receipt round {bound_round} differs from active Autopilot round {run['round']}"
            )
        entry = {**normalized, "round": run["round"], "recorded_at": now()}
        receipts = run.setdefault("host_check_receipts", [])
        if not isinstance(receipts, list):
            raise ValueError("Corrupted host_check_receipts list in Autopilot run state")
        receipts.append(entry)
        persisted = _store.save_run_state(directory, run)
        _events.append_event(
            directory,
            "host_check_recorded",
            {
                "round": run["round"],
                "check_id": entry["check_id"],
                "status": entry["status"],
                "subject_digest": entry["subject_digest"],
            },
            on_event=on_event,
        )
        return persisted


def decide_run(
    state: State,
    run_id: str,
    action: str,
    options: DecisionOptions | None = None,
    *,
    carryover_blockers: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Commit a human decision or finish publishing a matching committed request."""
    opts = options or DecisionOptions()
    request = _checkpoints.DecisionRequest.from_options(action, opts, carryover_blockers)
    run: dict[str, Any] | None = None
    resumable = False
    ctx: ExecContext | None = None
    for _attempt in range(3):
        directory, snapshot = _store.load_run_state(state, run_id)
        ctx = ExecContext(state, directory, opts.leaf_runner, opts.clock, opts.on_event, opts.heartbeat_interval_seconds)
        preverified_captures: dict[str, Any] | None = None
        if (
            action in ("approve", "extend")
            and isinstance(snapshot.get("pending_decision"), dict)
            and snapshot["pending_decision"].get("kind") == "final_acceptance"
        ):
            preverified_captures = _checkpoints.preverify_round_workspace_evidence(ctx, snapshot, snapshot.get("leaves", ()))
        try:
            run, resumable = _decide_run_locked_once(ctx, run_id, request, opts, preverified_captures)
            break
        except _checkpoints.PreverifyStaleError:
            continue
    if run is None or ctx is None:
        raise AutopilotConflictError(f"Autopilot run {run_id} evidence changed concurrently during decide_run")
    if resumable and opts.auto_advance:
        try:
            return _after_transition(state, _scheduler.drive_run(ctx, run_id))
        except _scheduler.AdvanceInProgress:
            if opts.expected_decision_id is None:
                raise
            return _store.load_run_state(state, run_id)[1]
    return _after_transition(state, run)


def inspect_run(state: State, run_id: str, *, clock: ClockFn | None = None) -> dict[str, Any]:
    """Read the verified run and flag an overdue decision against its stored deadline."""
    directory, run = _store.load_run_state(state, run_id)
    committed = _checkpoints.verify_benchmark_history(state, directory, run)
    if committed is not None:
        run["committed_loop_round"] = committed
    if "attempt_total_leaf_wall_ms" not in run.get("resource_meter", {}):
        run["resource_meter"] = _store.resource_summary(run, directory)
    if advisory := slice_metrics.status_advisory(run):
        run["compaction_advisory"] = advisory
    if _checkpoints.checkpoint_is_due(run, clock):
        return {**run, "checkpoint_overdue": True}
    return run


def read_run_events(
    state: State,
    run_id: str,
    after_seq: int = 0,
    limit: int = DEFAULT_EVENT_READ_LIMIT,
) -> dict[str, Any]:
    """Return bounded structured progress events for an Autopilot run."""
    directory, _ = _store.load_run_state(state, run_id)
    return _events.read_run_events(directory, after_seq=after_seq, limit=limit)


def read_recent_run_events(
    state: State, run_id: str, *, limit: int = DEFAULT_EVENT_READ_LIMIT,
) -> list[dict[str, Any]]:
    """Return the newest journal records within the bounded detail window."""
    run_dir, _ = _store.load_run_state(state, run_id)
    return _events.read_recent_events(run_dir, limit)


def list_runs(state: State, *, project_id: str | None = None) -> list[dict[str, Any]]:
    """List valid recorded Autopilot runs, newest first, skipping corrupted entries safely."""
    base = _store.runs_dir(state, create=False)
    if not base.exists():
        return []
    rows: list[dict[str, Any]] = []
    for child in sorted(base.iterdir()):
        if RUN_ID_RE.fullmatch(child.name) is None:
            continue
        try:
            if not child.is_dir() or is_link(child):
                continue
            if not (child / "state.json").exists() and not _owner_receipts.has_committed_head(child):
                continue
            _, run = _store.load_run_state(state, child.name)
        except (OSError, ValueError):
            continue
        if project_id is not None and run["project"] != project_id:
            continue
        rows.append({
            "run_id": run["run_id"],
            "project": run["project"],
            "profile_name": run["profile_name"],
            "workflow": run["workflow"]["preset"] or run["workflow"]["id"],
            "status": run["status"],
            "round": run["round"],
            "pending_node": run["pending_decision"]["short_node"] if run["pending_decision"] else None,
            "created_at": run["created_at"],
            "updated_at": run["updated_at"],
        })
    rows.sort(key=lambda item: (item["updated_at"], item["run_id"]), reverse=True)
    return rows
