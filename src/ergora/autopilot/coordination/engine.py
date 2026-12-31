"""Autopilot DAG execution engine facade with pluggable per-node human checkpoints."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from contextlib import ExitStack, suppress
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Unpack

import ergora.agents.mcp.scope as mcp_scope
import ergora.configuration.routing as configuration_routing
import ergora.definitions.workflows as workflow_definitions
from ergora.agents.backend_adapters import registry as backends
from ergora.agents.workflows import graph_bindings
from ergora.autopilot.attempts import _agent_receipts, _completion, _receipts, _routing, tool_nodes
from ergora.autopilot.coordination import (
    _council,
    _dossier,
    _review_planning,
    _scheduler,
    _session_projection,
    distillation,
)
from ergora.autopilot.inputs import _admission, _grants, _provenance, _snapshots, _sources, _views
from ergora.autopilot.policy import _isolation_hints, benchmark, profiles, slice_metrics
from ergora.autopilot.policy._types import (
    DEFAULT_EVENT_READ_LIMIT,
    MAX_CONTEXT_FILE_BYTES,
    MAX_RESPONSE_EXCERPT_CHARS,
    MAX_RUN_STATE_BYTES,
    MAX_SUMMARY_CHARS,
    MAX_TOTAL_CONTEXT_BYTES,
    NON_EDITABLE_STATUSES,
    TERMINAL_STATUSES,
    AutopilotConflictError,
    AutopilotNotFoundError,
    CheckpointOptions,
    ClockFn,
    CounterfactualProvider,
    DecisionOptions,
    EventCallback,
    ExecContext,
    LeafRunner,
    MeasurementProvider,
    StartOptions,
)
from ergora.autopilot.prompts import _capacity, _feedback, _patch_history, _premise, _project_skills, _tasks
from ergora.autopilot.settlement import _acceptance, _decisions, _preverify, _progression
from ergora.autopilot.state import (
    _checkpoints,
    _counterfactual,
    _events,
    _evidence,
    _owner_receipts,
    _projections,
    _records,
    _store,
)
from ergora.autopilot.state._rounds import (
    RoundHistoryError,
    blind_paths,
    fact_rich_blind_paths,
    incumbent_at,
    resolve_round_history,
    trial_slots,
)
from ergora.autopilot.workspace.execution import recovery as ws_recovery
from ergora.autopilot.workspace.execution import rollback as ws_rollback
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.definitions import graph_contracts
from ergora.evidence import surface_facts
from ergora.evidence.mcp_cleanup import require_same_git_repository
from ergora.execution.capabilities import acceptance_capability, execution_capability_matrix
from ergora.graph.kernel import RoundPlan, root_input_port
from ergora.improvement import lessons
from ergora.review import findings, hotspot_tool, packets, preflight, tiering
from ergora.runtime import landlock
from ergora.storage.assets import (
    canonical_json_bytes,
    canonical_sha256,
    fsync_directory,
    without_publication_recovery,
    write_immutable_record,
)
from ergora.storage.state import State, now

verified_review_history = _review_planning.verified_review_history
summarize_review_outcome = _acceptance.summarize_review_outcome
format_review_outcome = _acceptance.format_review_outcome
AdvanceInProgress = _scheduler.AdvanceInProgress
is_leaf_retry_eligible = _scheduler.is_leaf_retry_eligible
resolve_checkpoint_target = _checkpoints.resolve_checkpoint_target
DECISION_ACTIONS = _checkpoints.DECISION_ACTIONS
CARD_ACTIONS = _checkpoints.CARD_ACTIONS
format_event_line = _events.format_event_line
workflow_label = tiering.workflow_label
remaining_grant_balances = _session_projection.remaining_grant_balances

__all__ = [
    "CARD_ACTIONS",
    "DECISION_ACTIONS",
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
    "MeasurementProvider",
    "StartOptions",
    "admitted_review_context",
    "advance_run",
    "append_note",
    "bind_start_options",
    "comparison_arm_digests",
    "decide_run",
    "export_slice_result",
    "format_event_line",
    "incumbent_at",
    "inspect_run",
    "is_leaf_retry_eligible",
    "list_runs",
    "pause_run",
    "preview_start",
    "project_session_next",
    "read_recent_run_events",
    "read_run_events",
    "read_run_events_range",
    "remaining_grant_balances",
    "resolve_checkpoint_target",
    "set_checkpoint",
    "start_run",
    "stop_run",
    "trial_slots",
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


def _apply_routing_start_overrides(merged: dict[str, Any], options: StartOptions) -> None:
    overrides = {key: value for key in ("swap_review_models", *tiering.REVIEW_OPTIONS)
                 if (value := getattr(options, key)) is not None}
    if not overrides and options.use_project_bindings is not True:
        return
    raw = merged.get("routing")
    routing = {} if raw is None else raw
    if not isinstance(routing, dict):
        raise ValueError("Autopilot routing must be a mapping")
    if options.use_project_bindings is True:
        overrides["use_project_bindings"] = True
        if not routing.get("allow_provider_switch"):
            overrides["allow_provider_switch"] = True
        if not (isinstance(routing.get("backend_reason"), str) and routing["backend_reason"].strip()):
            overrides["backend_reason"] = "Operator requested project bindings via --use-project-bindings"
    merged["routing"] = {**routing, **overrides}


def _apply_start_overrides(config: dict[str, Any], options: StartOptions) -> dict[str, Any]:
    merged = _copy_config_for_overrides(config, options)
    _apply_routing_start_overrides(merged, options)
    if options.project_skills is not None:
        merged["project_skills"] = options.project_skills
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
    inputs = normalized["inputs"]
    if "problem_brief" in inputs["extra"]:
        # Freeze one brief before binding root parameters and the initial context.
        extra = dict(inputs["extra"])
        inputs["problem_brief"] = _projections.problem_brief_facts(extra.pop("problem_brief"))
        if not inputs["problem_brief"]:
            raise ValueError(
                "problem_brief requires at least one supported fact field "
                "(objective, hard_constraints, measured_target, relevant_physics_summary, "
                "profile_summary, roofline_gap, runtime_stack, or falsified_leads)"
            )
        inputs["extra"] = extra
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
    state: State, config: dict, preset_map: dict[str, dict], workflow_id: str | None, installed: list[dict],
) -> tuple[str, str, str | None]:
    workflow_name = tiering.ENGINEERING_PRESET if workflow_id else config["workflow"]
    workflow_version = config["workflow_version"]
    if workflow_name in preset_map:
        preset = preset_map[workflow_name]
        root_ref = preset["root"] if workflow_id is None else next(ref for ref in preset["workflows"] if ref["id"] == workflow_id)
        root_id, root_version = str(root_ref["id"]), str(root_ref["version"])
        requested_id = preset["root"]["id"] if config["workflow"] == workflow_name else config["workflow"]
        if workflow_version is not None and (requested_id, workflow_version) != (root_id, root_version):
            raise ValueError(f"workflow_version pins {requested_id}@{workflow_version}, "
                             f"but preset {workflow_name!r} selected {root_id}@{root_version}")
        if not any((item["id"], item["version"]) == (root_id, root_version) for item in installed):
            workflow_definitions.install_preset(state, workflow_name)
        return root_id, root_version, workflow_name

    matches = [item for item in installed if item["id"] == workflow_name]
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


def _build_flow_map_requirements(
    leaves: list[dict[str, Any]],
    initial_context: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    active_paths = {leaf["path"] for leaf in leaves}
    original_identities, identity_error = _feedback.extract_flow_map_identities(initial_context)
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
        item = _admission.build_advisory_blocker_item(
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


def _admit_evidence_trust(
    initial_context: dict[str, Any],
) -> tuple[dict[str, Any] | None, list[dict[str, str]]]:
    trust = _admission.evaluate_evidence_trust(initial_context)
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
        "render_policy": workflow_definitions.RENDER_POLICY,
        "projection_policy": _projections.PROJECTION_POLICY_V1,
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
        "node_states": _admission.initial_node_states(metadata["leaves"]),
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
        "execution_elapsed_seconds": metadata["admission"].get("council_elapsed_seconds", 0.0),
        "created_at": now(),
        "updated_at": now(),
        "finished_at": None,
    }


def _initialize_incumbent(run: dict) -> None:
    admission = run["admission"]
    if trial_slots(run) and admission.get("workspace_dir"):
        context = run["initial_context"]
        context["workspace_branch"] = ws_rollback.workspace_branch(Path(admission["workspace_dir"]))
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
    if admission is not None:
        stub["admission"] = admission
    return stub


def _initial_admission_meta(
    root: dict[str, Any], leaves: list[dict], preset_map: dict[str, dict],
) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    locked = workflow_definitions.preset_leaf_projections_for_root(root, catalog=preset_map, leaves=leaves)
    if locked is not None:
        meta["preset_leaf_projections"] = locked
    return meta


def _admit_topology(stub_run, previewed, bundled):
    leaves, meta, config = stub_run["leaves"], stub_run["admission"], stub_run["config"]
    if "trial_roles" in bundled and bundled["trial_roles"] != previewed.get("trial_roles"):
        raise ValueError("Preset trial_roles differ from the compiled root declaration")
    if "trial_roles" in previewed:
        meta["trial_roles"] = previewed["trial_roles"]
    for key in ("benchmark_roles", "stop_on", "revise_routes"):
        if key in previewed or key in bundled:
            if key in bundled and bundled[key] != previewed.get(key, bundled[key]):
                raise ValueError(f"Preset {key} differs from the compiled workflow")
            meta[key] = dict(previewed.get(key) or bundled[key])
    slots = graph_contracts.admit_workflow_topology(
        leaves, runtime_kind=bundled.get("runtime"), bindings=meta,
        blind_paths=blind_paths(stub_run), fact_rich_blind_paths=fact_rich_blind_paths(stub_run),
        rule=config.get("loop"),
    )
    if "revise_routes" in config.get("loop", {}):
        meta["revise_routes"] = config["loop"]["revise_routes"]
    if "benchmark" in config.get("loop", {}):
        meta["benchmark_roles"] = graph_contracts.benchmark_paths(benchmark.run_slots(stub_run))._asdict()
    kind = bundled.get("runtime", "optimization-loop" if slots else "custom-unclassified")
    meta["coverage"] = {
        "coverage_status": kind, "kind": kind, "root_digest": previewed["root"]["digest"],
        "declared_leaves": [leaf["path"] for leaf in leaves],
    }
    if kind == "optimization-loop":
        meta["ledger_window"] = 4
    return slots, kind


def _round_options(config, leaves, opts, timeouts):
    overrides = config["routing"].get("node_overrides", {})
    mode_paths = frozenset(path for path, fields in overrides.items() if "mode" in fields)
    return graph_bindings.RoundOptions("autopilot", config["budget"]["max_prompt_bytes"],
        allowed_tools=opts.allowed_tools, mode_paths=mode_paths,
        max_concurrency=config["budget"]["max_concurrency"],
        leaf_routes={leaf["path"]: _routing.routing_for_leaf(config["routing"], leaf["role"], leaf_path=leaf["path"])
                     for leaf in leaves
                     if leaf["readonly_safe"] or graph_contracts.is_search_reader(leaf)
                     or ws_identity.workspace_authorized(config, leaf) or leaf["path"] in mode_paths},
        resolved_timeouts=timeouts)


def _default_readonly_mode(project, instance, options, *, required):
    path = instance["path"]
    binding, _ = graph_bindings.select_graph_leaf_binding(project, instance, {}, options)
    try:
        adapter = backends.for_binding(binding, {"codex": {"config": options.leaf_routes[path]["codex_config"]}})
        return backends.scoped_mode(
            None, adapter=adapter, path=path, required=required, check_available=mcp_scope.check_available,
        )
    except (OSError, ValueError) as error:
        family = configuration_routing.model_family(binding.get("model"), tool=binding["tool"])
        raise ValueError(
            f"Autopilot leaf {path} (role={instance['role']}) cannot use {binding['tool']} (family={family}): {error}"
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
        elif _projections.is_fact_rich_narrative_blind_leaf(config, path, run=stub_run):
            if not native:
                raise ValueError(
                    f"{path}: fact_rich_narrative_blind requires an admitted native task-mcp leaf with workspace read permission"
                )
            if explicit not in (None, "task-mcp"):
                raise ValueError(f"{path}: fact_rich_narrative_blind requires 'task-mcp' mode, got {explicit!r}")
            if explicit is None:
                if not config.get("mode_defaulted") and config.get("mode") != "task-mcp":
                    raise ValueError(
                        f"{path}: fact_rich_narrative_blind requires 'task-mcp' mode, conflicting with explicit "
                        f"global mode {config['mode']!r}; set mode='task-mcp' or "
                        f"routing.node_overrides[{path!r}].mode='task-mcp'"
                    )
                mode, diagnostic = _default_readonly_mode(project, instances[path], options, required=True)
                defaults[path] = mode
                if diagnostic:
                    diagnostics.append(diagnostic)
        elif ws_identity.workspace_authorized(config, leaf):
            if explicit not in (None, "workspace-task-mcp"):
                raise ValueError(f"{path}: workspace-authorized leaf requires mode='workspace-task-mcp', got {explicit!r}")
            if explicit is None:
                overrides.setdefault(path, {}).update(mode="workspace-task-mcp", mode_defaulted=True)
        elif graph_contracts.is_search_reader(leaf):
            if explicit is None and config.get("mode_defaulted"):
                defaults[path] = "task-mcp"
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
    if config.get("mode_defaulted") and set(defaults.values()) == {"task-mcp"}:
        config["mode"] = "task-mcp"
    for path, mode in defaults.items():
        if mode != config["mode"]:
            overrides.setdefault(path, {}).update(mode=mode, mode_defaulted=True)


def _workspace_dependent_paths(leaves: list[dict[str, Any]], ws_paths: set[str]) -> set[str]:
    return {path for path, deps in graph_contracts.ancestors_map(leaves).items() if deps & ws_paths} - ws_paths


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
    mode = _agent_receipts.effective_leaf_mode(config, path, run=stub_run)
    selected = [
        item["source"] for item in _grants.spilled_context(context, leaf)
        if _projections.attachment_entry_visible_for_leaf(stub_run, leaf, item)
    ]
    spilled = selected[0] if selected else None
    spilled_ev = [
        item for item in _grants.spilled_evidence(context)
        if _projections.attachment_entry_visible_for_leaf(stub_run, leaf, item)
    ]
    if spilled and (mode != "task-mcp" or opts.leaf_runner is not None):
        raise ValueError(f"{path}: context file {spilled} requires a native task-mcp backend (mode={mode})")
    if spilled_ev and (mode != "task-mcp" or opts.leaf_runner is not None):
        raise ValueError(
            f"{path}: oversized evidence {spilled_ev[0]['name']} requires a native task-mcp backend (mode={mode})"
        )
    reads_workspace = "workspace" in leaf["permissions"]["read"]
    if _projections.is_fact_rich_narrative_blind_leaf(config, path, run=stub_run) and (
        not reads_workspace or mode != "task-mcp" or opts.leaf_runner is not None
    ):
        raise ValueError(
            f"{path}: fact_rich_narrative_blind requires an admitted native task-mcp leaf with workspace read permission"
        )
    if reads_workspace and "repo_view" in config["inputs"] and mode != "task-mcp":
        raise ValueError(f"{path}: inputs.repo_view requires an admitted native task-mcp leaf with workspace read permission")
    needs_capture = depends_on_workspace or (has_workspace_peer and (reads_workspace or _views.is_round_planner(stub_run, leaf)))
    if needs_capture and opts.leaf_runner is None and mode != "task-mcp":
        raise ValueError(
            f"{path}: depends on a workspace-authorized leaf and requires native task-mcp mode (mode={mode})"
        )
    return set(selected), reads_workspace and mode == "task-mcp"


def _resource_modes(config, leaves, context, opts, *, admission_meta: dict[str, Any] | None = None):
    unclaimed = {item["source"] for item in _grants.spilled_context(context)}
    view = config["inputs"].get("repo_view")
    ws_paths = {item["path"] for item in leaves if ws_identity.workspace_authorized(config, item)}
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
                for item in _grants.spilled_context(context, leaf)
                if _projections.attachment_entry_visible_for_leaf(stub_run, leaf, item)
            )
        elif leaf["readonly_safe"] or graph_contracts.is_search_reader(leaf):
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
            profiles.has_route_override(fields) or not any(leaf.startswith(path + "/") for leaf in paths)
        )
    }


def _validate_override_paths(config: dict, leaves: list[dict]) -> None:
    overrides = config["routing"].get("node_overrides", {})
    unknown = _unsupported_override_paths(overrides, leaves)
    if unknown:
        raise ValueError(f"routing.node_overrides refers to unknown leaf path(s): {', '.join(sorted(unknown))}")


def _freeze_lessons(state, run, context, scope, admission, *, neutral=False) -> dict | None:
    config, routes = run["config"], admission["routes"]
    if scope:
        context["repo_scope"] = scope
    if not neutral and not any(_projections.mode_b_actor(run, leaf) for leaf in run["leaves"]):
        return None
    obs: dict = {}
    recalled = lessons.recall_lessons(state, config["project"], repo_scope=scope, backends=frozenset(row["tool"] for row in routes),
                                      goal=config["goal"] or config["inputs"]["task_text"] or "", limit=3, max_bytes=4096,
                                      observation=obs)
    if neutral:
        recalled = lessons.neutral_premise_cards(recalled)
        obs["lessons_offered"] = len(recalled["handles"])
        obs["lessons_delivered_bytes"] = len(recalled["text"].encode("utf-8"))
        obs["offered_pointers"] = [
            {
                "kind": "shared_case" if str(handle.get("uri") or "").startswith("shared-case://") else "lesson",
                "id": (
                    str(handle.get("uri") or "").split("/")[-2]
                    if "/" in str(handle.get("uri") or "")
                    else str(handle.get("uri") or "")
                ),
                "revision": int(handle.get("revision") or 0),
                "sha256": str(handle.get("sha256") or ""),
                "match_reason": str(handle.get("category") or ""),
            }
            for handle in recalled["handles"]
        ]
        if recalled["handles"]:
            admission["neutral_premise_cards"] = {leaf["path"]: recalled["sha256"] for leaf in run["leaves"]}
    if recalled["handles"]:
        context["recalled_lessons"] = {**recalled, "handles": list(recalled["handles"])}
    return obs or None


def _admit_slice_policy(admission: dict, config: dict, project: dict, context: dict, leaves: list[dict]) -> None:
    if admission["coverage"]["kind"] == "workspace-loop":
        policy = admission["slice_policy"] = slice_metrics.development_policy(config["inputs"]["extra"])
        if base := policy["review_base"]:
            workspace = admission.get("workspace_dir")
            ws_rollback.verify_commit_exists(Path(workspace or project["repo"]), base, label="review_base")
            if workspace and (advisory := slice_metrics.preflight_advisory(
                lambda args: ws_identity.run_git_bytes(Path(workspace), args), policy=policy,
                head=context.get("workspace_baseline_head"),
                instance=next((leaf["path"] for leaf in leaves if graph_contracts.is_workspace_writer_leaf(leaf)), None),
            )):
                admission["preflight_compaction_advisory"] = advisory


def _leaf_paged_evidence_mode(
    stub_run: dict[str, Any],
    leaf: dict[str, Any],
    evidence: tuple[list[dict[str, Any]], list[dict[str, Any]], bool, bool],
) -> str | None:
    spilled_ev_items, inline_ev_items, named_spill, named_inline = evidence
    context = stub_run["initial_context"]
    leaf_spilled_ctx = any(
        _projections.attachment_entry_visible_for_leaf(stub_run, leaf, item)
        for item in _grants.spilled_context(context, leaf)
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
    return _agent_receipts.effective_leaf_mode(stub_run["config"], leaf["path"], run=stub_run)


def _paged_evidence_admitted(
    config: dict[str, Any],
    leaf_spec: tuple[list[dict[str, Any]], dict[str, Any] | None],
    context: dict[str, Any],
) -> bool:
    leaves, admission_meta = leaf_spec
    spilled_ev_items = _grants.spilled_evidence(context)
    inline_ev_items = [item for item in (context.get("evidence_files") or ()) if isinstance(item, dict)]
    named_spill = bool(spilled_ev_items) and all(isinstance(item.get("name"), str) for item in spilled_ev_items)
    named_inline = bool(inline_ev_items) and all(isinstance(item.get("name"), str) for item in inline_ev_items)
    stub_run = _admission_stub_run(config, leaves, context, admission=admission_meta)
    evidence = (spilled_ev_items, inline_ev_items, named_spill, named_inline)
    modes = {
        mode
        for leaf in leaves
        if "capability" not in leaf
        and not _projections.is_narrative_blind_leaf(config, leaf["path"], run=stub_run)
        and (mode := _leaf_paged_evidence_mode(stub_run, leaf, evidence)) is not None
    }
    if (named_inline or named_spill) and not modes:
        return True
    return bool(modes) and modes <= {"task-mcp", "workspace-task-mcp"}


def _freeze_start_context(config, project, stub_run, opts, artifacts):
    admission_meta = stub_run.get("admission")
    if config["inputs"].get("repo_view", {}).get("commit") == "packet-head" and opts.review_packet is None:
        raise ValueError("inputs.repo_view commit packet-head requires --review-packet")
    frozen = _snapshots.freeze_inputs(
        config,
        project,
        options=opts,
        artifact_staging=artifacts,
        paged_evidence=lambda context: _paged_evidence_admitted(config, (stub_run["leaves"], admission_meta), context),
    )
    initial_context = frozen.context
    if (packet := initial_context.get("review_packet")) and (counts := _patch_history.review_churn(Path(project["repo"]), packet)):
        packet["commits_last_30_days"] = counts
    view = config["inputs"].get("repo_view")
    if admission_meta is not None and "problem_brief" in initial_context:
        admission_meta["problem_brief_sha256"] = canonical_sha256(initial_context["problem_brief"])
    if admission_meta is not None and "acceptance_checklist" in initial_context:
        admission_meta["acceptance_checklist_sha256"] = canonical_sha256(initial_context["acceptance_checklist"])
    if view and view["commit"] == "packet-head":
        view["commit"] = initial_context["review_packet"]["repository"]["head"]
    if opts.preflight is not None:
        packet = initial_context.get("review_packet")
        if not packet or not all(leaf["role"] == "reviewer" for leaf in stub_run["leaves"]):
            raise ValueError("--preflight requires --review-packet and a reviewer-only workflow")
        subject = view["commit"] if view else packet["packet_sha256"]
        expected = preflight.binding(packet, subject, initial_context["extra"].get("review_scope", "static-only"))
        initial_context["preflight"] = preflight.read(opts.preflight, expected)
    return frozen


def _bind_revision_target(admission, config, default_revision, leaves):
    rule = config.get("loop", {})
    if "revise_routes" in admission:
        return
    revise_from = rule.get("revise_from", None if "benchmark" in rule else default_revision)
    if revise_from is not None:
        reset = RoundPlan(leaves).affected(revise_from)
        if "feedback_node" in rule and rule["feedback_node"] not in reset:
            raise ValueError("revise_from must rerun the loop feedback_node for each measurement")
        admission["revise_from"] = revise_from


def _format_spilled_admission_error(error: ValueError, initial_context: dict[str, Any]) -> ValueError:
    sources = [item["source"] for item in _grants.spilled_context(initial_context)]
    spilled_ev = [item["name"] for item in _grants.spilled_evidence(initial_context)]
    details = []
    if sources:
        details.append(f"Frozen context files: {', '.join(sources)}")
    if spilled_ev:
        details.append(f"Spilled evidence files: {', '.join(spilled_ev)}")
    return ValueError(f"{error}. {'; '.join(details)}") if details else error


def _freeze_execution_capabilities(admission: dict, bound: graph_bindings.BoundRoundOptions | None) -> None:
    rows = {}
    if command := admission.get("acceptance_command"):
        profile = command["acceptance_profile"]
        rows[profile] = acceptance_capability(
            landlock.probe_landlock().abi_version or 0, read_only=profile != "strict_acceptance", probed_floor=command["min_abi"],
        )
        if "packager_sha256" in command:
            rows[profile]["packager_sha256"] = command["packager_sha256"]
    if bound is None:
        if rows:
            admission["execution_capabilities"] = rows
        return
    operations = set()
    if admission.get("workspace_dir"):
        operations.update(("workspace_shell", "resource_limits"))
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
        matrix = execution_capability_matrix()
        rows.update({name: matrix[name] for name in sorted(operations)})
    if rows:
        admission["execution_capabilities"] = rows


def _check_review_inputs(stub: dict, opts: StartOptions) -> None:
    if opts.preflight is None and opts.prior_review is None:
        return
    for leaf in stub["leaves"]:
        projection = _projections.effective_run_projection(stub, leaf)
        if projection.mode in _projections._BLIND_PROJECTION_MODES:
            raise ValueError(f"Blind leaf {leaf['path']} cannot receive preflight or prior review evidence")
        if opts.prior_review and _projections.has_attachment_exclusions(stub, projection):
            raise ValueError("Cannot expose prior review obligations across attachment exclusions")


def _review_concurrency(stub_run: dict, previewed: dict) -> int:
    """Inherit a larger grant only for independent reviewers with no shared serial scope."""
    leaves = stub_run["leaves"]
    grant = previewed["grant"]
    limit = min(grant["limits"]["concurrency"], profiles.MAX_MAX_CONCURRENCY)
    if (limit <= profiles.DEFAULT_MAX_CONCURRENCY or grant["permissions"]["write"]
            or not _projections.is_reviewer_only_workflow(stub_run)
            or any(not leaf["readonly_safe"] or "capability" in leaf for leaf in leaves)
            or any(n["permissions"]["write"] for n in previewed["instances"] if n["kind"] == "workflow")):
        return profiles.DEFAULT_MAX_CONCURRENCY
    ancestors = graph_contracts.ancestors_map(leaves)
    serial = {leaf["path"]: {scope["path"] for scope in leaf.get("concurrency_scopes", ()) if scope["limit"] == 1}
              for leaf in leaves}
    if any(a != b and a not in ancestors[b] and b not in ancestors[a] and not serial[a] & serial[b]
           for a in ancestors for b in ancestors):
        return limit
    return profiles.DEFAULT_MAX_CONCURRENCY


def _validate_routes(config: dict, bound: graph_bindings.BoundRoundOptions) -> None:
    routing = config["routing"]
    for path, pin in bound.leaf_bindings.items():
        binding = pin["binding"]
        try:
            _provenance.require_allowed_backend(routing, path, binding["tool"])
        except ValueError as error:
            family = configuration_routing.model_family(binding.get("model"), tool=binding["tool"])
            raise ValueError(f"{error} (family={family})") from error
    _routing.validate_codex_routing(config, bound.bindings)


def _prepare_start_admission(
    state: State, config: dict[str, Any], project: dict[str, Any], opts: StartOptions, staging: ExitStack,
) -> dict[str, Any]:
    preset_map = workflow_definitions.presets_by_id()
    installed = workflow_definitions.definitions(state)
    review = _review_planning.select(state, config, opts, preset_map, installed)
    root_id, root_version, preset_id = _resolve_workflow(state, config, preset_map, review.workflow_id, installed)
    root_doc = workflow_definitions.get(state, root_id, root_version, material=True)
    definition = root_doc["definition"]
    grant = {"schema_version": 1, "permissions": definition["permissions"], "limits": definition["limits"]}
    previewed = workflow_definitions.preview(state.root, root_id, root_version, grant)
    if previewed["instances"][0].get("completion", {}).get("continue_after_failure"):
        raise ValueError("Autopilot cannot honor continue_after_failure; run via `ergora workflow plumbing run`")
    declared_leaves = _scheduler.extract_leaves(previewed)
    bundled = workflow_definitions.preset_for_workflow(preset_map, previewed["root"], preset_id=preset_id) or {}
    if preset_id and preset_id != bundled.get("id"):
        raise ValueError("Installed workflow differs from the pinned preset root")
    admission_meta = _initial_admission_meta(previewed["root"], declared_leaves, preset_map)
    stub_run = _admission_stub_run(config, declared_leaves, admission=admission_meta)
    slots, kind = _admit_topology(stub_run, previewed, bundled)
    _validate_override_paths(config, declared_leaves)
    _project_skills.validate_targets(config, declared_leaves)
    checkpoints = _checkpoints.resolve_checkpoint_map(config["checkpoints"], declared_leaves)
    effective_checkpoints = _apply_runtime_checkpoint_overrides(checkpoints, config, declared_leaves, opts)
    if _projections.is_reviewer_only_workflow(stub_run):
        config["inputs"]["extra"] = profiles.normalize_extra(config["inputs"]["extra"], reviewer_only=True)
    _projections.validate_run_projections(stub_run)
    stub_run["workflow"] = {"id": root_id, "version": root_version, "preset": bundled.get("id"),
                            **findings.response_binding(previewed)}
    # Gate candidate reads (including source excerpts) and any composed council spend.
    initial_context = review.context
    _admission.attach_workspace_admission(
        state, config, initial_context, admission_meta, workspace_authorized=bool(slots and config.get("workspace_dir")),
    )
    requires_counterfactual = any(
        leaf.get("required_host_check") == _counterfactual.CHECK for leaf in declared_leaves
    )
    has_counterfactual_provider = (
        opts.counterfactual_provider is not None or opts.counterfactual_provider_loader is not None
    )
    counterfactual_diags = _admission.counterfactual_admission_diagnostics(
        requires_counterfactual=requires_counterfactual,
        acceptance_command=admission_meta.get("acceptance_command"),
        has_counterfactual_provider=has_counterfactual_provider,
    )
    if opts.auto_advance and counterfactual_diags:
        _admission.require_counterfactual_readiness(
            requires_counterfactual=requires_counterfactual,
            acceptance_command=admission_meta.get("acceptance_command"),
            has_counterfactual_provider=has_counterfactual_provider,
        )
    council = bool(bundled.get("common_premise"))
    if council:
        config["inputs"]["extra"] = _projections.council_facts(config["inputs"]["extra"])
        if opts.leaf_runner is None and "repo_view" not in config["inputs"]:
            config["inputs"]["repo_view"] = {"commit": ws_identity.git_head(Path(project["repo"]))}
    needs_staging = bool(config["inputs"]["context_files"] or opts.review_packet is not None or opts.evidence_files
                         or opts.with_design_council or opts.council_research or opts.council_disputes)
    scratch = Path(staging.enter_context(TemporaryDirectory(dir=state.root))) if needs_staging else None
    artifacts = scratch / "artifacts" if scratch else None
    # Select carry from the same frozen material that will be delivered and replayed.
    frozen = None
    if opts.prior_review:
        frozen = _freeze_start_context(config, project, stub_run, opts, artifacts)
        initial_context.update(frozen.context)
    effective_leaves = review.active_leaves(stub_run)
    stub_run["leaves"] = effective_leaves
    _bind_revision_target(admission_meta, config, bundled.get("revise_from", slots.revision_target if slots else None), effective_leaves)
    _admission.validate_loop_controls(stub_run, effective_leaves)
    admission_meta["default_max_rounds_exceeds_one"] = profiles.bind_workflow_budget(
        config, kind, default_concurrency=_review_concurrency(stub_run, previewed),
    )
    benchmark_grant = config.get("loop", {}).get("benchmark")
    _check_review_inputs(stub_run, opts)
    frozen = frozen or _freeze_start_context(config, project, stub_run, opts, artifacts)
    _council.prepare(state, stub_run, opts, staging, start_run, bundled, frozen)
    rotation_diags = _provenance.rotate_review_models(config, previewed, initial_context.get("prior_review"),
                                                      workflow=stub_run["workflow"], active_paths={leaf["path"] for leaf in effective_leaves})
    timeouts = profiles.resolve_timeouts(config, effective_leaves, previewed["instances"], preset_map, kind)
    options = _round_options(config, effective_leaves, opts, timeouts)
    mode_diags = _resolve_leaf_modes(project, previewed, options, stub_run, native=opts.leaf_runner is None)
    initial_context.update(frozen.resolve())
    _review_planning.validate_candidate(config, previewed, initial_context, review.packet_digest)
    repo_paths = _resource_modes(config, effective_leaves, initial_context, opts, admission_meta=admission_meta)
    packet = ({"directory": str(opts.review_packet.absolute()), "packet_sha256": initial_context["review_packet"]["packet_sha256"]}
              if opts.review_packet else None)
    leaf_modes = {leaf["path"]: _agent_receipts.effective_leaf_mode(config, leaf["path"], run=stub_run)
                  for leaf in effective_leaves}
    if initial_context.get("prior_review") and artifacts is not None and opts.leaf_runner is None:
        _snapshots.freeze_review_history(artifacts, stub_run, initial_context, leaf_modes)
    options = replace(options, review_packet=packet, mode=config["mode"], modes=leaf_modes)
    owner_clock = _owner_receipts.admit(state.root, config, effective_leaves, opts, leaf_modes)
    root_inputs = config["inputs"]["extra"]
    if benchmark_grant:
        job, _, _ = benchmark.run_slots(stub_run)
        nodes = {node["path"]: node for node in previewed["instances"]}
        port = root_input_port(nodes[job["path"]], nodes, "request")
        if port is None:
            raise ValueError("Benchmark request must bind to a root input")
        root_inputs = {**root_inputs, port: benchmark_grant["request"]}
    try:
        bound = graph_bindings.bind_round_options(previewed, root_inputs, options, native=(state, project), selected_paths=leaf_modes)
    except ValueError as error:
        detailed = _format_spilled_admission_error(error, initial_context)
        if detailed is not error:
            raise detailed from error
        raise
    routes = bound.bindings
    _validate_routes(config, bound)
    _council.admit_writer(stub_run, opts, bound.leaf_bindings)
    if bundled.get("design_council"):
        rotation_diags.extend(_council.recommendation(config, dossier="writer_handoff" in admission_meta,
                                                      task_file=initial_context["task_file"]))
    if families := _provenance.check_independent_families(stub_run, bound.leaf_bindings, composition=previewed):
        admission_meta["independent_families"] = families
    profiles.bind_reasoning_timeouts(config, routes, bound.resolved_timeouts)
    evidence_trust, trust_diags = _admit_evidence_trust(initial_context)
    flow_map_reqs, flow_map_diags = _build_flow_map_requirements(effective_leaves, initial_context)
    workspace_requested = any(
        path == "workspace" or path.startswith("workspace/")
        for leaf in effective_leaves if leaf["readonly_safe"] and leaf_modes[leaf["path"]] == "text-only"
        for path in leaf["permissions"]["read"]
    )
    skill_diagnostics, mandatory_skills, optional_skills = _admission.skill_attachment_requirements(state.root, previewed, routes)
    skill_diagnostics.extend(_project_skills.skill_hints(
        bundled.get("id"), initial_context, effective_leaves, config.get("leaf_skills", {}),
    ))
    measurement_diags = _admission.missing_measurement_provider_diagnostic(
        has_trial_roles=bool(admission_meta.get("trial_roles")),
        acceptance_command=admission_meta.get("acceptance_command"),
        measurement_contract=admission_meta.get("measurement_contract"),
        has_measurement_provider=(opts.measurement_provider is not None or opts.measurement_provider_loader is not None),
    )
    admission = _admission.admission_report(
        config,
        initial_context,
        routes,
        _snapshots.AdmissionSections(
            workspace_requested=workspace_requested,
            diagnostics=[
                *review.diagnostics, *mode_diags, *flow_map_diags, *trust_diags,
                *skill_diagnostics, *rotation_diags, *measurement_diags, *counterfactual_diags,
            ],
            metadata=admission_meta,
            flow_map_requirements=flow_map_reqs,
            evidence_trust=evidence_trust,
        ),
    )
    _admission.record_skill_attachments(admission, mandatory_skills, optional_skills)
    admission.update(configured_max_concurrency=config["budget"]["max_concurrency"], effective_max_concurrency=bound.concurrency)
    admission["resolved_timeouts"] = bound.resolved_timeouts
    scope = _sources.admission_repo_scope(project, config, initial_context, previewed["root"], routes)
    lesson_obs = _freeze_lessons(state, stub_run, initial_context, scope, admission, neutral=council and opts.council_neutral_lessons)
    _admit_slice_policy(admission, config, project, initial_context, effective_leaves)
    _freeze_execution_capabilities(admission, bound if opts.leaf_runner is None else None)
    repo_paths = _admit_repo_view_paths(
        _admission_stub_run(config, effective_leaves, initial_context, admission=admission), repo_paths, project,
    )
    if benchmark_grant:
        admission["diagnostic_rounds"] = int("diagnostic" in config["loop"]["benchmark"])
    if bound.tool_bindings:
        admission["tool_bindings"] = bound.tool_bindings
    return {
        "artifacts": artifacts,
        "repo_paths": repo_paths,
        "owner_clock": owner_clock,
        "leaf_bindings": bound.leaf_bindings,
        "workflow": stub_run["workflow"],
        "grant": grant,
        "previewed": previewed,
        "leaves": effective_leaves,
        "checkpoints": effective_checkpoints,
        "initial_context": initial_context,
        "admission": admission,
        "coverage": admission_meta["coverage"],
        "advisory_blocker_handoffs": _initial_advisory_blockers(config),
        "lesson_recall_observation": lesson_obs,
    }


def _resolve_implicit_fact_rich_repo_source(
    context: dict[str, Any], admission: dict[str, Any], project: dict[str, Any],
) -> tuple[Path, str]:
    """Resolve and verify the implicit (repo, commit) for a fact_rich_narrative_blind view."""
    repo = Path(project["repo"])
    packet = context.get("review_packet")
    if isinstance(packet, dict):
        packet_repo = packet.get("repository")
        packet_head = packet_repo.get("head") if isinstance(packet_repo, dict) else None
        if not isinstance(packet_head, str) or not packet_head:
            raise ValueError("Admitted review packet lacks repository.head commit for fact_rich_narrative_blind")
        ws_rollback.verify_commit_exists(repo, packet_head, label="review_packet.repository.head")
        return repo, packet_head
    ws_dir = admission.get("workspace_dir")
    baseline = context.get("workspace_baseline_head")
    if ws_dir and baseline:
        require_same_git_repository(ws_dir, project["repo"])
        return Path(ws_dir), baseline
    head = ws_identity.git_head(repo)
    if not head:
        raise ValueError("Project repository lacks a HEAD commit for fact_rich_narrative_blind")
    return repo, head


def _admit_repo_view_paths(run: dict, repo_paths: list[str], project: dict) -> list[str]:
    """Check workspace-derived grants before dispatch and return the initial view recipients."""
    config, admission, leaves = run["config"], run["admission"], run["leaves"]
    explicit = config["inputs"].get("repo_view")
    initial = list(repo_paths) if explicit else []
    writers = {leaf["path"] for leaf in leaves if ws_identity.workspace_authorized(config, leaf)}
    readers = {route["path"] for route in admission["routes"] if route["mode"] == "task-mcp"} & set(repo_paths)
    fact_rich = [
        leaf["path"]
        for leaf in leaves
        if "capability" not in leaf and _projections.is_fact_rich_narrative_blind_leaf(config, leaf["path"], run=run)
    ]
    for path in fact_rich:
        if path not in readers:
            raise ValueError(
                f"{path}: fact_rich_narrative_blind requires an admitted native task-mcp leaf with workspace read permission"
            )
    if writers:
        downstream = _workspace_dependent_paths(leaves, writers)
        candidate = False
        for leaf in leaves:
            path = leaf["path"]
            if path not in readers:
                continue
            if path in downstream or _agent_receipts.requires_candidate_repo_view(run, leaf):
                candidate = True
            elif not explicit and run["initial_context"].get("workspace_baseline_head"):
                initial.append(path)
        if candidate or (initial and not explicit):
            require_same_git_repository(admission["workspace_dir"], project["repo"])
        if fact_rich and not explicit and isinstance(run["initial_context"].get("review_packet"), dict):
            _, packet_head = _resolve_implicit_fact_rich_repo_source(run["initial_context"], admission, project)
            baseline = run["initial_context"].get("workspace_baseline_head")
            if isinstance(baseline, str) and baseline and baseline != packet_head:
                raise ValueError(
                    "fact_rich_narrative_blind with an admitted review packet conflicts with a workspace baseline "
                    f"at a different commit ({baseline[:12]} vs {packet_head[:12]}); pass an explicit inputs.repo_view "
                    "or align the workspace checkout"
                )
    elif fact_rich and not explicit:
        initial.extend(path for path in fact_rich if path not in initial)
        _resolve_implicit_fact_rich_repo_source(run["initial_context"], admission, project)
    return initial


def _publish_repo_view_grant(run_dir: Path, admitted: dict[str, Any], config: dict[str, Any], project: dict[str, Any]) -> None:
    context = admitted["initial_context"]
    has_writers = any(ws_identity.workspace_authorized(config, leaf) for leaf in admitted["leaves"])
    if request := config["inputs"].get("repo_view"):
        repo, paths, commit = Path(project["repo"]), admitted["repo_paths"], request["commit"]
    elif (
        has_writers
        and (ws_dir := admitted["admission"].get("workspace_dir"))
        and (commit := context.get("workspace_baseline_head"))
        and (paths := admitted["repo_paths"])
    ):
        repo, request = Path(ws_dir), {"commit": commit}
    elif paths := admitted["repo_paths"]:
        repo, commit = _resolve_implicit_fact_rich_repo_source(context, admitted["admission"], project)
        request = {"commit": commit}
    else:
        return
    context["repo_view"] = _sources.freeze_repo_view(run_dir, repo, request)
    _sources.record_repo_view_ci_dirs(context, repo, run_dir / "artifacts/repo-view.json")
    for route in admitted["admission"]["routes"]:
        if route["path"] not in paths:
            continue
        route.update(requested_mode="repo-ro", effective_mode="task-mcp", commit=commit)


def _publish_read_grants(run_dir, admitted, config, project):
    artifacts = admitted["artifacts"]
    if artifacts and artifacts.exists():
        for subdir in ("context", "evidence", "review-history", "blocks"):
            target = artifacts / subdir
            if target.exists():
                fsync_directory(target)
        fsync_directory(artifacts)
        artifacts.rename(run_dir / "artifacts")
        fsync_directory(run_dir)
    snapshots = {}
    for binding in admitted["admission"].get("tool_bindings", {}).values():
        if binding["capability"] != hotspot_tool.WORKFLOW_NODE["capability"]:
            continue
        request = binding["request"]
        digest = request["packet_sha256"]
        if digest not in snapshots:
            target = run_dir / "artifacts" / f"review-packet-{digest[:12]}"
            packets.read(Path(request["directory"]), sha256=digest, snapshot=target)
            fsync_directory(target.parent)
            snapshots[digest] = str(target)
        binding["request"] = {**request, "directory": snapshots[digest]}
        binding["intent"] = {**binding["intent"], "directory": snapshots[digest]}
        binding["input_sha256"] = canonical_sha256(binding["request"])
    _evidence.publish(run_dir, admitted["initial_context"])
    _publish_repo_view_grant(run_dir, admitted, config, project)


def _write_admitted_acceptance_record(
    run_dir: Path, run_id: str, manifest_digest: str, admission: dict[str, Any],
) -> str | None:
    if admission.get("workspace_dir") is None and admission.get("acceptance_command") is None:
        return None
    command = admission.get("acceptance_command")
    acc_record = {
        "schema_version": 1,
        "run_id": run_id,
        "manifest_digest": manifest_digest,
        "workspace_dir": admission.get("workspace_dir"),
        "acceptance_command": command,
        "acceptance_capability": admission["execution_capabilities"][command["acceptance_profile"]] if command else None,
        "measurement_contract_sha256": (canonical_sha256(admission["measurement_contract"])
                                        if "measurement_contract" in admission else None),
        "slice_policy": admission.get("slice_policy"),
    }
    if len(canonical_json_bytes(acc_record)) > 65_536:
        raise ValueError("Frozen acceptance-command admission record exceeds 65536-byte limit")
    write_immutable_record(run_dir / "acceptance-command.json", acc_record)
    acc_record_sha = canonical_sha256(acc_record)
    admission["acceptance_command_record_sha256"] = acc_record_sha
    return acc_record_sha


def _definition_requires_counterfactual(
    definition: dict[str, Any],
    lookup: Callable[[str, str], dict[str, Any] | None],
    seen: set[tuple[str, str]] | None = None,
) -> bool:
    visited = set() if seen is None else seen
    for node in definition.get("nodes") or ():
        if not isinstance(node, dict):
            continue
        if node.get("required_host_check") == _counterfactual.CHECK:
            return True
        ref = node.get("ref")
        if isinstance(ref, dict) and ref.get("kind") == "workflow":
            key = (str(ref.get("id") or ""), str(ref.get("version") or ""))
            if key not in visited:
                visited.add(key)
                sub = lookup(key[0], key[1])
                if sub is not None and _definition_requires_counterfactual(sub, lookup, visited):
                    return True
    return False


def _preview_workflow_requires_counterfactual(
    state: State, config: dict[str, Any], preset_map: dict[str, dict[str, Any]],
) -> bool:
    """Determine read-only whether the selected workflow declares template-forge.counterfactual."""
    wf_name = config["workflow"]

    for preset in preset_map.values():
        if wf_name in (preset["id"], preset["root"]["id"]):
            root = preset["root"]
            doc = workflow_definitions.preset_workflow_definition(root["id"], root["version"])
            return bool(
                doc is not None
                and _definition_requires_counterfactual(doc, workflow_definitions.preset_workflow_definition)
            )

    installed = workflow_definitions.definitions(state)
    wf_ver = config.get("workflow_version")
    matches = [item for item in installed if item["id"] == wf_name and (wf_ver is None or item["version"] == wf_ver)]
    if len(matches) != 1:
        return False

    def installed_lookup(wf_id: str, wf_version: str) -> dict[str, Any] | None:
        try:
            return workflow_definitions.get(state, wf_id, wf_version)["definition"]
        except (OSError, ValueError, KeyError):
            return None

    definition = installed_lookup(matches[0]["id"], matches[0]["version"])
    return bool(definition is not None and _definition_requires_counterfactual(definition, installed_lookup))


def _preview_workflow_trial_roles(state: State, config: dict[str, Any], preset_map: dict[str, dict[str, Any]]) -> bool:
    """Determine read-only whether the selected workflow declares trial_roles without installing presets."""
    wf_name = config["workflow"]
    for preset in preset_map.values():
        if wf_name in (preset["id"], preset["root"]["id"]):
            return bool(preset.get("trial_roles"))
    installed = workflow_definitions.definitions(state)
    wf_ver = config.get("workflow_version")
    matches = [item for item in installed if item["id"] == wf_name and (wf_ver is None or item["version"] == wf_ver)]
    if len(matches) != 1:
        return False
    definition = workflow_definitions.get(state, matches[0]["id"], matches[0]["version"])["definition"]
    return bool(definition.get("trial_roles"))


def preview_start(state: State, *, profile_name: str | None = None, config_path: Path | None = None,
                  raw_config: dict | None = None, options: StartOptions | None = None) -> dict:
    """Preview composition and advice without installing a preset, contacting sources or starting agents."""
    opts = options or StartOptions()
    config = _apply_start_overrides(_load_base_config(state, profile_name, config_path, raw_config), opts)
    project = state.project(config["project"])
    evidence = _snapshots._collect_evidence_snapshots(
        [], opts.evidence_files, max_file_bytes=_grants.MAX_SPILLED_EVIDENCE_BYTES, enforce_inline_total=False,
    )
    dossier = _dossier.import_evidence(state, config["project"], evidence)
    task = None
    if source := config["inputs"]["task_file"]:
        _, text, _ = _sources.read_repo_text(source, Path(project["repo"]), "inputs.task_file")
        task = {"text": text}
    preset_map = workflow_definitions.presets_by_id()
    offered = any(p.get("design_council") and config["workflow"] in (p["id"], p["root"]["id"])
                  for p in preset_map.values())
    has_trial_roles = _preview_workflow_trial_roles(state, config, preset_map)
    requires_counterfactual = _preview_workflow_requires_counterfactual(state, config, preset_map)
    diagnostics = [
        *(_council.recommendation(config, dossier=bool(dossier) or opts.with_design_council, task_file=task) if offered else []),
        *_admission.preview_acceptance_diagnostics(
            state.root,
            config,
            has_trial_roles=has_trial_roles,
            workspace_authorized=bool(config.get("workspace_dir")),
            has_measurement_provider=(opts.measurement_provider is not None or opts.measurement_provider_loader is not None),
        ),
        *_admission.counterfactual_admission_diagnostics(
            requires_counterfactual=requires_counterfactual,
            acceptance_command=config.get("acceptance_command"),
            has_counterfactual_provider=(
                opts.counterfactual_provider is not None or opts.counterfactual_provider_loader is not None
            ),
        ),
    ]
    return {"workflow": config["workflow"], "with_design_council": opts.with_design_council,
            "public_research": opts.council_research is not None, "design_dossier": dossier,
            "diagnostics": diagnostics}


def _host_provider(admission, client, loader) -> MeasurementProvider | None:
    if loader is None:
        return client
    if client is not None:
        raise ValueError("Select one host measurement provider")
    return loader(admission)


def _host_counterfactual_provider(admission, provider, loader) -> CounterfactualProvider | None:
    if loader is None:
        return provider
    if provider is not None:
        raise ValueError("Select one host counterfactual provider")
    return loader(admission)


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
        owner_clock = admitted["owner_clock"]
        admission = admitted["admission"]
        provider = _host_provider(admission, opts.measurement_provider, opts.measurement_provider_loader)
        cf_provider = _host_counterfactual_provider(
            admission, opts.counterfactual_provider, opts.counterfactual_provider_loader,
        )

        run_id = uuid.uuid4().hex[:16]
        run_dir = _store.run_dir(state, run_id, create=True)
        with _store.state_lock(run_dir):
            owner_run_id = run_id if owner_clock is not None else None
            _publish_read_grants(run_dir, admitted, config, project)
            run = _build_initial_run_doc(
                run_id,
                config,
                profile_name,
                {
                    "project_revision": project_revision,
                    "workflow": admitted["workflow"],
                    "manifest_digest": None,
                    "preview_sha256": admitted["previewed"]["preview_sha256"],
                    "checkpoints": admitted["checkpoints"],
                    "leaves": admitted["leaves"],
                    "initial_context": admitted["initial_context"],
                    "admission": admission,
                    "advisory_blocker_handoffs": admitted["advisory_blocker_handoffs"],
                },
            )
            _initialize_incumbent(run)
            checked = _project_skills.prepare_manifest(state, run_dir / "manifest", run, admitted["previewed"], owner_run_id)
            run.update(manifest_digest=checked["digest"], preview_sha256=checked["manifest"]["preview_sha256"])
            acc_record_sha = _write_admitted_acceptance_record(run_dir, run_id, checked["digest"], admission)
            bindings: dict[str, Any] = {"run_id": run_id, "manifest_digest": checked["digest"],
                                        "leaves": admitted["leaf_bindings"]}
            if controls := _provenance.control_bindings(config):
                bindings["controls"] = controls
            if acc_record_sha is not None:
                bindings["acceptance_command_record_sha256"] = acc_record_sha
            timeout_record = {
                "schema_version": 1,
                "run_id": run_id,
                "manifest_digest": checked["digest"],
                "root": checked["manifest"]["root"],
                "resolved_timeouts": admission["resolved_timeouts"],
            }
            admission["resolved_timeouts_sha256"] = canonical_sha256(timeout_record)
            _projections.validate_manifest_projections(run, checked["composition"], checked["manifest"]["root"])
            for leaf in run["leaves"]:
                if (
                    "capability" not in leaf
                    and _projections.is_fact_rich_narrative_blind_leaf(run["config"], leaf["path"], run=run)
                ):
                    _views.leaf_read_grants(run_dir, run, leaf, verify=True)
            _capacity.freeze_packet_diff_delivery_plan(run, checked["composition"])
            prompt_budgets = _capacity.compute_initial_prompt_budgets(run, checked["composition"])
            if run["initial_context"].get("recalled_lessons") and any(b["base_headroom_bytes"] < 0 for b in prompt_budgets.values()):
                del run["initial_context"]["recalled_lessons"]
                admission.pop("neutral_premise_cards", None)
                _capacity.freeze_packet_diff_delivery_plan(run, checked["composition"])
                prompt_budgets = _capacity.compute_initial_prompt_budgets(run, checked["composition"])
            _capacity.check_initial_prompt_capacity(run, checked["composition"], prompt_budgets)
            _premise.freeze(run, run_dir, checked["composition"])
            admission["prompt_budgets"] = prompt_budgets
            admission["diagnostics"].extend(_capacity.prompt_headroom_diagnostics(prompt_budgets))
            _isolation_hints.warn_degraded_isolation(admission)
            _routing.verify_run_binding(state, run)
            if owner_clock is not None:
                run["owner_clock"] = owner_clock
            _provenance.bind_context(bindings, run)
            admission["leaf_bindings_sha256"] = canonical_sha256(bindings)
            if "tool_bindings" in admission:
                admission["tool_clock"] = tool_nodes.grant_clock(config["budget"]["wall_seconds"])
                write_immutable_record(run_dir / "tool-grant.json", {
                    "run_id": run_id, "manifest_digest": run["manifest_digest"], "project_revision": run["project_revision"],
                    "bindings": admission["tool_bindings"], "clock": admission["tool_clock"],
                    **tool_nodes.benchmark_grant(run)})
            if checked["composition"].get("leaf_skills"):
                workflow_definitions.seal_attachment_manifest(checked)
            persisted = _store.open_run_state(run_dir, run, opening=(bindings, timeout_record), on_event=opts.on_event)
            state_persisted = True
        staging.close()
        if (lesson_obs := admitted.get("lesson_recall_observation")) is not None:
            if not run["initial_context"].get("recalled_lessons"):
                lesson_obs = {**lesson_obs, "lessons_offered": 0, "lessons_delivered_bytes": 0, "offered_pointers": []}
            surface_facts.write_run_knowledge_fact(
                state.root, project=run["project"], run_id=run_id, knowledge=lesson_obs,
            )
        if not opts.auto_advance:
            return _after_transition(state, persisted)
        ctx = ExecContext(state, run_dir, opts.leaf_runner, opts.clock, opts.on_event, opts.heartbeat_interval_seconds,
                          measurement_provider=provider, counterfactual_provider=cf_provider)
        return _after_transition(state, _scheduler.drive_run(ctx, run_id))
    except Exception:
        if run_dir is not None and not state_persisted:
            # TemporaryDirectory also reclaims sealed read-only trees on rollback.
            with TemporaryDirectory(dir=run_dir.parent) as cleanup:
                run_dir.rename(Path(cleanup) / "unpublished")
        raise
    finally:
        staging.close()


def _after_transition(state: State, run: dict) -> dict:
    if run["status"] == "completed" and "council_round" in run.get("admission", {}):
        run["design_dossier"] = _dossier.inspect(state, run, publish=True)
    if run["status"] in ("completed", "failed") and run["config"].get("distill_lessons"):
        distillation.distill_terminal_lessons(state, run["run_id"])
    if advisory := slice_metrics.status_advisory(run):
        run["compaction_advisory"] = advisory
    return run


def _prepare_advance_context(
    state: State,
    run_id: str,
    *,
    leaf_runner: LeafRunner | None = None,
    measurement_provider: MeasurementProvider | None = None,
    counterfactual_provider: CounterfactualProvider | None = None,
    clock: ClockFn | None = None,
    on_event: EventCallback | None = None,
) -> ExecContext:
    run_dir, run = _store.load_run_state(state, run_id)
    _checkpoints.require_checkpoint_clock(run, clock)
    if "owner_clock" in run and leaf_runner is not None:
        raise ValueError("Owner-backed dispatch requires the native runner")
    _grants.external_context(run_dir, run["initial_context"], verify=True)
    bound_leaves = _admission.bind_frozen_review_requirements(run_dir, run, complete=True)
    _progression.verify_benchmark_history(state, run_dir, run)
    _admission.require_counterfactual_readiness(
        requires_counterfactual=any(leaf.get("required_host_check") == _counterfactual.CHECK for leaf in bound_leaves),
        acceptance_command=(run.get("admission") or {}).get("acceptance_command"),
        has_counterfactual_provider=counterfactual_provider is not None,
    )
    return ExecContext(state, run_dir, leaf_runner, clock, on_event, measurement_provider=measurement_provider,
                                   counterfactual_provider=counterfactual_provider)


def advance_run(
    state: State,
    run_id: str,
    *,
    leaf_runner: LeafRunner | None = None,
    measurement_provider: MeasurementProvider | None = None,
    counterfactual_provider: CounterfactualProvider | None = None,
    clock: ClockFn | None = None,
    on_event: EventCallback | None = None,
    expected_epoch: int | None = None,
) -> dict[str, Any]:
    """Continue a runnable Autopilot run until completion, checkpoint, or reconciliation."""
    ctx = _prepare_advance_context(state, run_id, leaf_runner=leaf_runner, clock=clock, on_event=on_event,
                                   measurement_provider=measurement_provider,
                                   counterfactual_provider=counterfactual_provider)
    return _after_transition(state, _scheduler.drive_run(ctx, run_id, expected_epoch=expected_epoch))


def retry_failed_run(
    state: State,
    run_id: str,
    *,
    leaf_runner: LeafRunner | None = None,
    measurement_provider: MeasurementProvider | None = None,
    counterfactual_provider: CounterfactualProvider | None = None,
    clock: ClockFn | None = None,
    on_event: EventCallback | None = None,
) -> dict[str, Any]:
    """Retry failed read-only or authorized workspace Agent leaves in a failed Autopilot run while preserving verified siblings."""
    ctx = _prepare_advance_context(state, run_id, leaf_runner=leaf_runner, clock=clock, on_event=on_event,
                                   measurement_provider=measurement_provider,
                                   counterfactual_provider=counterfactual_provider)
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


def pause_run(state: State, run_id: str) -> dict[str, Any]:
    """Arm a human checkpoint without interrupting or approving any leaf."""
    return _edit_checkpoint(state, run_id, None, CheckpointOptions())


def set_checkpoint(
    state: State,
    run_id: str,
    target: str,
    *,
    mode: str,
    options: CheckpointOptions | None = None,
) -> dict[str, Any]:
    """Dynamically register a checkpoint change under the original run identity without blocking on live leaves."""
    return _edit_checkpoint(state, run_id, (target, mode), options or CheckpointOptions())


def _edit_checkpoint(
    state: State, run_id: str, edit: tuple[str, str] | None, opts: CheckpointOptions,
) -> dict[str, Any]:
    for _attempt in range(3):
        run_dir, snapshot = _store.load_run_state(state, run_id)
        preverified: dict[str, Any] | None = None
        pending_snap = snapshot.get("pending_decision")
        if isinstance(pending_snap, dict) and pending_snap.get("kind") == "final_acceptance":
            preverified = _preverify.preverify_round_workspace_evidence(
                ExecContext(state, run_dir), snapshot, snapshot.get("leaves", ()),
            )
        try:
            with _store.state_lock(run_dir):
                _, run = _store.load_run_state(state, run_id)
                if _checkpoints.expire_if_past_deadline(run_dir, run, opts.clock) is not None:
                    raise AutopilotConflictError(f"Autopilot run {run_id} expired: {run['stop_reason']}")
                if run["status"] in NON_EDITABLE_STATUSES:
                    raise AutopilotConflictError(f"Cannot modify checkpoints on run {run_id} (status={run['status']})")
                if _store.stop_flag_present(run_dir) or run.get("stop_request"):
                    raise AutopilotConflictError(f"Cannot modify checkpoints on run {run_id}: STOP requested")
                if edit is None:
                    if run.get("pending_decision"):
                        return run
                    canonical, when = _checkpoints.pause_boundary(run)
                    mode = "human"
                else:
                    target, mode = edit
                    canonical, when = _checkpoints.resolve_checkpoint_target(target, run["leaves"]), opts.when
                spec_input: Any = {"mode": mode, **({"when": when} if when is not None else {})}
                spec = profiles.normalize_checkpoint_spec(canonical, spec_input)
                if "owner_clock" in run and canonical == profiles.FINAL_ACCEPT_GATE:
                    _owner_receipts.require_manual_final(spec)
                scope = _decisions.checkpoint_scope(run, canonical, spec)
                released_pending = _decisions.release_pending_checkpoint_if_unblocked(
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
                if released_pending:
                    _checkpoints.sync_cursor(run)
                return _store.save_run_state(run_dir, run, changes=[("checkpoint_updated", change_record)])
        except _preverify.PreverifyStaleError:
            continue
    raise AutopilotConflictError(f"Autopilot run {run_id} evidence changed concurrently during set_checkpoint")


def stop_run(
    state: State, run_id: str, *, reason: str | None = None, clock: ClockFn | None = None,
    measurement_provider: MeasurementProvider | None = None,
    measurement_provider_loader: Callable[[dict], MeasurementProvider] | None = None,
) -> dict[str, Any]:
    """Explicitly register human STOP without blocking on an in-flight leaf."""
    run_dir = _store.run_dir(state, run_id)
    cleaned = reason.strip() if isinstance(reason, str) and reason.strip() else "stopped by operator"
    request = None

    @_records.retry_stale_epoch
    def record():
        nonlocal request
        _, run = _store.load_run_projection(state, run_id, strict_round=False)
        if run["status"] in TERMINAL_STATUSES:
            if request is not None:
                return run, run, None
            raise AutopilotConflictError(f"Autopilot run {run_id} is already terminal (status={run['status']})")
        if request is None:
            # Invalid expiry or damaged history cannot prevent an explicit STOP.
            with suppress(_checkpoints.InvalidCheckpointExpiry, RoundHistoryError):
                if _checkpoints.checkpoint_is_due(run, clock):
                    expired = _checkpoints.expire_checkpoint(run_dir, resolve_round_history(run_dir, run))
                    raise AutopilotConflictError(f"Autopilot run {run_id} already expired: {expired['stop_reason']}")
            request = _store.write_stop_flag(run_dir, run_id, cleaned)
        run["stop_request"] = request
        try:
            run = resolve_round_history(run_dir, run)
        except RoundHistoryError as error:
            return run, None, error
        return run, _record_stop_locked(state, run_dir, run, cleaned), None

    with _store.state_lock(run_dir):
        run, completed, archive_error = record()
        if completed is not None:
            return completed
    # STOP is durable before a provider or workspace writer is contacted. Recovery addresses saved IDs only.
    observed = _scheduler.refresh_tool_attempts(state, run, cancel=True)
    provider_error = None
    if run.get("pending_measurement"):
        try:
            measurement_provider = _host_provider(run["admission"], measurement_provider, measurement_provider_loader)
        except Exception as error:
            # A missing collector cannot block local cleanup or lose the original reconciliation obligation.
            measurement_provider, provider_error = None, error
    observed.update(_scheduler.refresh_workspace_attempts(state, run, cancel=True, measurement_provider=measurement_provider))
    if archive_error is not None:
        raise archive_error
    stopped = _finish_stop(state, run_dir, cleaned, observed)
    if provider_error:
        raise provider_error
    return stopped


@_records.retry_stale_epoch
def _finish_stop(state, run_dir, cleaned, observed):
    with _store.state_lock(run_dir):
        _, run = _store.load_run_state(state, run_dir.name)
        if run["status"] in TERMINAL_STATUSES:
            return run
        if any(outcome.needs_reconciliation for outcome in observed.values()):
            run["reconciliation"] = {"reason": "Original job or workspace writer cleanup is unconfirmed",
                                     "attempts": {key: value.summary for key, value in observed.items()}}
            return _store.save_run_state(run_dir, run)
        extra_event = _scheduler.observe_in_flight_for_stop(state, run, observed=observed)
        if "pending_window_seconds" in run:
            _scheduler._charge_window(run)
        return _progression.finalize_stopped(run_dir, run, cleaned, extra_event=extra_event)


def _record_stop_locked(state: State, run_dir: Path, run: dict, reason: str) -> dict | None:
    if run["status"] in ("running", "stopping") and _store.driver_is_active(run_dir):
        if run["status"] != "stopping":
            run.update(status="stopping", stop_reason=reason)
        return _store.save_run_state(run_dir, run)
    if not _scheduler.settle_grader_locked(ExecContext(state, run_dir), run):
        return run
    in_flight = _store.active_in_flight_list(run)
    active_nodes = {str(item.get("node") or "") for item in in_flight}
    cfg = run.get("config") or {}
    has_active_workspace = bool(in_flight) and any(
        leaf["path"] in active_nodes and ws_identity.workspace_authorized(cfg, leaf)
        for leaf in (run.get("leaves") or ())
    )
    active_tools = in_flight and (run.get("admission") or {}).get("tool_bindings")
    if not (run.get("pending_measurement") or ws_recovery.has_pending_acceptance_artifacts(run_dir) or active_tools or has_active_workspace):
        extra_event = _scheduler.observe_in_flight_for_stop(state, run)
        if "pending_window_seconds" in run:
            _scheduler._charge_window(run)
        return _progression.finalize_stopped(run_dir, run, reason, extra_event=extra_event)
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
    if _store.stop_flag_present(ctx.run_dir):
        raise AutopilotConflictError("Pending decision blocked by STOP")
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
    if request.action not in ("rollback", "abort") and ws_rollback.has_pending_rollback_intent(
        ctx.run_dir, str(pending["decision_id"]),
    ):
        raise AutopilotConflictError(
            f"Pending rollback intent exists for decision {pending['decision_id']!r}; "
            "retry the interrupted 'rollback' decision or 'abort' the run"
        )
    if request.note and request.action != "abort":
        _council.require_ordinary_feedback(run, request.note)
    decision_ctx = replace(ctx, preverified_captures=preverified_captures) if preverified_captures is not None else ctx
    entry = _decisions.apply_decision(decision_ctx, run, request)
    events = _provenance.decision_events(entry)
    persisted = _store.save_run_state(ctx.run_dir, run, decision_events=events, on_event=ctx.on_event)
    if request.action in ("rollback", "abort"):
        ws_rollback.clear_rollback_intent(ctx.run_dir, str(entry["decision_id"]))
    return persisted, entry


def _require_pending_id(run: dict, action: str, expected_id: str | None) -> None:
    pending = run.get("pending_decision")
    if pending is None:
        raise AutopilotConflictError(f"No pending decision to {action}. Use status to inspect the current run.")
    if expected_id != pending["decision_id"]:
        raise AutopilotConflictError(f"Review the current decision card and send: {action} {pending['decision_id']}")


@_records.retry_stale_epoch
def append_note(
    state: State, run_id: str, note: str, *,
    source: str = "operator-guidance", on_event: EventCallback | None = None,
) -> dict[str, Any]:
    """Append timestamped operator guidance durably to an active or paused Autopilot run."""
    cleaned = note.strip() if isinstance(note, str) else ""
    if not cleaned:
        raise ValueError("Operator note must be non-empty")
    if len(cleaned) > 16_384:
        raise ValueError("Operator note exceeds 16384 characters")
    directory = _store.run_dir(state, run_id)
    with _store.state_lock(directory):
        _, run = _store.load_run_state(state, run_id)
        if run["status"] in (TERMINAL_STATUSES - {"failed"}):
            raise AutopilotConflictError(f"Cannot add note to terminal Autopilot run {run_id} (status={run['status']})")
        entry = {"round": run["round"], "source": source, "note": cleaned, "recorded_at": now()}
        _council.require_ordinary_feedback(run, entry)
        run["feedback_notes"].append(entry)
        details = {"round": run["round"], "source": source, "note": cleaned[:512]}
        return _store.save_run_state(directory, run, changes=[("operator_note_added", details)], on_event=on_event)


def _verify_decision_inputs(ctx: ExecContext, run: dict, action: str) -> None:
    if "owner_clock" in run and ctx.leaf_runner is not None:
        raise ValueError("Owner-backed decisions require the native runner")
    if action != "abort":
        if _receipts.requires_review_journal(run):
            _receipts.verify_decision_receipts(ctx.run_dir, run, custom_runner=ctx.leaf_runner is not None)
        _grants.external_context(ctx.run_dir, run["initial_context"], verify=True)
        _progression.verify_benchmark_history(ctx.state, ctx.run_dir, run)
    _checkpoints.require_checkpoint_clock(run, ctx.clock)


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
        if opts.expected_epoch is not None and int(run["fencing_epoch"]) != opts.expected_epoch:
            raise AutopilotConflictError(
                f"Autopilot run {run_id} state changed concurrently "
                f"(expected fencing_epoch={opts.expected_epoch}, actual={run['fencing_epoch']})"
            )
        _verify_decision_inputs(ctx, run, action)
        expected_id = opts.expected_decision_id
        if opts.require_pending or action in CARD_ACTIONS:
            _require_pending_id(run, action, expected_id)
        entry = next((item for item in run["decision_history"] if item["decision_id"] == expected_id), None)
        target = entry or run.get("pending_decision")
        # Let the normal pending and replay checks report conflicts before looking up a ledger.
        if request.finding_adjudications and target is not None and (entry is None or entry.get("action") == "approve"):
            if expected_id is not None and expected_id != target.get("decision_id"):
                raise AutopilotConflictError(f"Stale or duplicate decision_id {expected_id!r}")
            if target.get("node") != profiles.FINAL_ACCEPT_GATE or target.get("phase") != "after":
                raise ValueError("Only final approval can record finding adjudications")
            # History verifies the ledger against native results and the ordered decision journal.
            # Replays must check targets against the state immediately before this final decision.
            rounds, _ = verified_review_history(ctx.state, run)
            request = request.bind_adjudications(rounds, run["initial_context"].get("prior_adjudications", ()))
        if entry is None:
            run, entry = _commit_pending_decision(
                ctx, run, request, expected_id, preverified_captures=preverified_captures,
            )
        else:
            _admission.bind_frozen_review_requirements(ctx.run_dir, run)
            try:
                request.require_match(entry)
            except ValueError as error:
                raise AutopilotConflictError(str(error)) from error
            _provenance.verify_decision_events(ctx.run_dir, run, entry)
            if entry.get("action") in ("rollback", "abort"):
                ws_rollback.clear_rollback_intent(ctx.run_dir, str(entry["decision_id"]))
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
    if normalized["check_id"] == _counterfactual.CHECK and normalized["status"] == "passed":
        raise ValueError("Counterfactual certification requires an authenticated archive from the host provider")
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
        details = {key: entry[key] for key in ("round", "check_id", "status", "subject_digest")}
        return _store.save_run_state(directory, run, changes=[("host_check_recorded", details)], on_event=on_event)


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
        ctx = ExecContext(state, directory, opts.leaf_runner, opts.clock, opts.on_event, opts.heartbeat_interval_seconds,
                          measurement_provider=opts.measurement_provider, counterfactual_provider=opts.counterfactual_provider)
        preverified_captures: dict[str, Any] | None = None
        final = (snapshot.get("pending_decision") or {}).get("kind") == "final_acceptance"
        if final and action in ("approve", "extend", "retry", *CARD_ACTIONS):
            preverified_captures = _preverify.preverify_round_workspace_evidence(ctx, snapshot, snapshot.get("leaves", ()))
        try:
            run, resumable = _decide_run_locked_once(ctx, run_id, request, opts, preverified_captures)
            break
        except _preverify.PreverifyStaleError:
            continue
        except _records.StaleEpochError:
            # A competing process may have committed this card before journal verification or write.
            # Only reload an explicit review decision. Revalidate its receipts and canonical request.
            review_retry = action == "retry" and (final or _receipts.has_review_retry(snapshot))
            if not opts.expected_decision_id or not (request.finding_adjudications or review_retry or action in CARD_ACTIONS):
                raise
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


def _inspect_host_checks(state: State, directory: Path, run: dict) -> None:
    """Reopen the factual task that actually carried each certified archive to its auditor."""
    report = run.get("acceptance_report") or {}
    if not (run.get("host_check_receipts") or report.get("host_checks") or report.get("writer_handoff")
            or any(leaf.get("required_host_check") for leaf in run.get("leaves", ()))
            or (_records.admission(directory) or {}).get("design_sha256")):
        return
    leaves = _admission.bind_frozen_review_requirements(directory, run, complete=True)
    _completion.verify_completed_acceptance_command(directory, run, leaves=leaves)
    _completion.verify_report_host_checks(directory, run, leaves, report)
    if report.get("host_checks"):
        specs = {leaf["path"]: leaf for leaf in leaves}
        results = report["leaf_results"]
        if [row.get("node") for row in results] != list(specs):
            raise ValueError("Host check report differs from the executed leaves")
        verdicts = _completion.review_verdicts(run, specs, results)
        if (report.get("review_verdicts") != verdicts
                or report.get("all_reviews_approved") is not _completion.review_outcome(verdicts, results).approved):
            raise ValueError("Host check report contradicts the reviewed verdicts")
    for leaf in leaves:
        if leaf.get("required_host_check") != _counterfactual.CHECK:
            continue
        path = leaf["path"]
        node = run["node_states"][path]
        row = next(row for row in report["leaf_results"] if row["node"] == path)
        if row.get("short_node") != leaf["short_path"]:
            raise ValueError("Host check reviewer differs from the original leaf")
        if node.get("used_custom_runner") is True:
            if (row["status"], row["role"], row["agent_run_id"], row["input_digest"], row["output_sha256"], row["verdict"]) != (
                "completed", leaf["role"], node["last_run_id"], node["last_input_digest"], node["output_sha256"], node["verdict"],
            ):
                raise ValueError(f"Reviewer {path} differs from the original host runner attempt")
            prepared = workflow_definitions.inspect_input(Path(node["last_input_dir"]), material=True,
                expected_digest=node["last_input_digest"], expected_owner=str(directory))
            _, task = _agent_receipts.read_bound_leaf_task(prepared, run, leaf, node["completed_round"], directory)
        else:
            original = _receipts.verify_leaf(state, run, leaf)
            _completion.verify_report_leaf(row, original.receipt)
            prepared, task = original.supplied_input, original.task
        request = prepared["request"]
        if request["task_sha256"] != node["last_task_sha256"]:
            raise ValueError(f"Auditor {path} task differs from the original dispatch")
        attempt = _tasks.OpeningAttempt(node["completed_round"], node["last_run_id"])
        _tasks.verify_opening_rendering(task, run, leaf, attempt, request)


@without_publication_recovery()
def admitted_review_context(state: State, run: dict) -> dict:
    """Check the frozen assignments before a current-round ledger is available."""
    _provenance.read_admitted_leaf_bindings(_store.run_dir(state, run["run_id"]), run)
    return run["initial_context"]


@without_publication_recovery()
def project_session_next(
    state: State,
    run_id: str,
    *,
    home: Path | None = None,
    clock: ClockFn | None = None,
) -> dict[str, Any]:
    """Project snapshot-consistent live fence, gate, grants, and safe next command for one run."""
    return _session_projection.project_session_next(
        state,
        run_id,
        home=home,
        clock=clock,
        inspect_fn=inspect_run,
        workflow_label_fn=workflow_label,
        retry_eligible_fn=is_run_retry_eligible,
    )


@without_publication_recovery()
def inspect_run(state: State, run_id: str, *, clock: ClockFn | None = None) -> dict[str, Any]:
    """Read the verified run and flag an overdue decision against its stored deadline."""
    directory, run = _store.load_run_state(state, run_id)
    if run["status"] == "completed" and "council_round" in run.get("admission", {}):
        run["design_dossier"] = _dossier.inspect(state, run)
    _completion.verify_evidence_reports(state, directory, run)
    if run["status"] == "completed":
        _inspect_host_checks(state, directory, run)
    if (committed := _progression.verify_benchmark_history(state, directory, run)) is not None:
        run["committed_loop_round"] = committed
    if advisory := slice_metrics.status_advisory(run):
        run["compaction_advisory"] = advisory
    if _checkpoints.checkpoint_is_due(run, clock):
        return {**run, "checkpoint_overdue": True}
    return run


def comparison_arm_digests(state: State, run: dict) -> set[str]:
    """Reopen every comparison from an inspected run, including rounds superseded by revision."""
    checks = [(snapshot, check) for snapshot in (*run.get("round_history", ()), run)
              for check in snapshot.get("host_check_receipts", ()) if check.get("check_id") == _counterfactual.CHECK]
    if not checks:
        return set()
    directory = _store.run_dir(state, run["run_id"])
    command = _completion.load_admitted_acceptance_command(directory, run)
    writers = {leaf["path"]: leaf for leaf in run["leaves"]}
    digests = set()
    for snapshot, check in checks:
        writer = writers.get(check.get("writer_leaf"))
        if writer is None:
            raise ValueError("Missing writer for counterfactual comparison")
        subject = _counterfactual.scope({**run, **snapshot}, writer, command)
        digests.update(_counterfactual.arm_digests(directory, subject, check))
    return digests


def read_run_events(
    state: State,
    run_id: str,
    after_seq: int = 0,
    limit: int = DEFAULT_EVENT_READ_LIMIT,
) -> dict[str, Any]:
    """Return bounded structured progress events for an Autopilot run."""
    directory = _store.run_dir(state, run_id)
    return _events.read_run_events(directory, after_seq=after_seq, limit=limit)


def read_recent_run_events(
    state: State, run_id: str, *, limit: int = DEFAULT_EVENT_READ_LIMIT,
) -> list[dict[str, Any]]:
    """Return the newest journal records within the bounded detail window."""
    run_dir = _store.run_dir(state, run_id)
    return _events.read_recent_events(run_dir, limit)


def list_runs(state: State, *, project_id: str | None = None) -> list[dict[str, Any]]:
    """List valid recorded Autopilot runs, newest first, skipping corrupted entries safely."""
    rows: list[dict[str, Any]] = []
    for run in _store.list_runs(state, project_id):
        summary = summarize_review_outcome(run)
        rows.append({
            "run_id": run["run_id"],
            "project": run["project"],
            "profile_name": run["profile_name"],
            "workflow": workflow_label(run["workflow"]),
            "status": run["status"],
            "all_reviews_approved": summary["all_reviews_approved"],
            "review_outcome": summary["review_outcome"],
            "round": run["round"],
            "pending_node": run["pending_decision"]["short_node"] if run["pending_decision"] else None,
            "created_at": run["created_at"],
            "updated_at": run["updated_at"],
        })
    return rows


def read_run_events_range(
    state: State, run_id: str, **bounds: Unpack[_events.EventRangeBounds],
) -> dict[str, Any]:
    """Read forward through one pinned run event snapshot."""
    return _events.read_run_events_range(_store.run_dir(state, run_id), **bounds)


def export_slice_result(
    state: State, run_id: str, *, max_result_bytes: int = 8_388_608,
) -> dict[str, Any]:
    """Export a verified slice_result JSON from a settled Autopilot slice review run."""
    import json

    from ergora.agents import run_inspection
    from ergora.configuration import validation as contracts
    from ergora.review import ledger

    if type(max_result_bytes) is not int or max_result_bytes < 1:
        raise ValueError("max_result_bytes must be a positive integer")
    run = inspect_run(state, run_id)
    if run["status"] not in ("completed", "awaiting_acceptance"):
        raise ValueError(
            f"Slice result export requires a settled run (completed or awaiting_acceptance), got {run['status']!r}"
        )
    review_packet = (run.get("initial_context") or {}).get("review_packet")
    binding = review_packet.get("slice_binding") if isinstance(review_packet, dict) else None
    if not isinstance(binding, dict):
        raise ValueError(
            f"Autopilot run {run_id} lacks a recorded slice_binding; re-run with a slice packet on this version"
        )
    report = run.get("acceptance_report")
    if not isinstance(report, dict) or report.get("round") != run["round"]:
        raise ValueError(f"Autopilot run {run_id} lacks a verified acceptance_report for round {run['round']}")
    reviewers = [leaf for leaf in (run.get("leaves") or ()) if isinstance(leaf, dict) and leaf.get("role") == "reviewer"]
    if not reviewers:
        raise ValueError(f"Autopilot run {run_id} has no reviewer leaves")
    leaf_rows = {
        row["node"]: row for row in (report.get("leaf_results") or ()) if isinstance(row, dict) and "node" in row
    }
    exported_findings: list[dict[str, Any]] = []
    boundary_notes: list[str] = []
    finding_schema = ledger.RESPONSE_SCHEMA["properties"]["findings"]["items"]
    for leaf in reviewers:
        path = leaf["path"]
        nstate = (run.get("node_states") or {}).get(path) or {}
        row = leaf_rows.get(path)
        if nstate.get("status") != "completed" or row is None:
            raise ValueError(f"Reviewer leaf {path} is incomplete in Autopilot run {run_id}")
        if row.get("review_contract_gap") or not findings.is_engineering_review_leaf(leaf):
            raise ValueError(f"Reviewer leaf {path} has a review contract gap or lacks engineering-review contract")
        observed = run_inspection.inspect_run(
            state, run["project"], row["agent_run_id"], max_result_bytes=max_result_bytes,
        )
        result_obs = observed.get("result") or {}
        expected_sha = row.get("output_sha256")
        if (
            not result_obs.get("available")
            or not isinstance(expected_sha, str)
            or expected_sha != nstate.get("output_sha256")
            or result_obs.get("sha256") != expected_sha
        ):
            raise ValueError(f"Verified result.json missing or mismatched for reviewer leaf {path}")
        response = result_obs["document"]["artifacts"]["response"]
        rows, issue = findings.inspect_leaf(run, path, response, row.get("verdict"))
        if issue is not None:
            raise ValueError(f"Reviewer leaf {path} response violates contract: {issue.get('kind')}")
        for item in rows:
            cleaned = {k: v for k, v in item.items() if k != "finding_id"}
            contracts.validate(cleaned, finding_schema, "Slice finding")
            if not findings.valid_file(cleaned["file"], cleaned["line"]):
                raise ValueError(f"Invalid slice finding location in {path}")
            exported_findings.append(cleaned)
        parsed = json.loads(response)
        boundary_notes.extend(note for note in parsed["limitations"] if isinstance(note, str) and note.strip())
    return {**dict(binding), "findings": exported_findings, "boundary_notes": boundary_notes}
