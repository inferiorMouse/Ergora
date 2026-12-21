"""Verify timeout grants and reserve dispatch identities, routes and deadlines."""

from __future__ import annotations

import math
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any, NamedTuple

import ergora.agents.backend_adapters.registry as agent_backends
import ergora.definitions.workflows as workflow_definitions
from ergora.agents.attempts import run_delivery
from ergora.autopilot.attempts import _agent_receipts, _completion, _routing, tool_nodes
from ergora.autopilot.inputs import _provenance, _views
from ergora.autopilot.policy import _control_flow, profiles
from ergora.autopilot.policy._types import (
    AutopilotConflictError,
    DispatchTicket,
    ExecContext,
    current_epoch,
    measure_tick,
)
from ergora.autopilot.prompts import _task_context
from ergora.autopilot.state import _counterfactual, _projections, _records, _rounds, _store
from ergora.autopilot.workspace.execution import drops as ws_drops
from ergora.autopilot.workspace.execution import sandbox as ws_sandbox
from ergora.autopilot.workspace.git import identity as worktree
from ergora.configuration import catalog
from ergora.definitions import evidence_report, graph_contracts
from ergora.storage.assets import canonical_json_bytes, canonical_sha256
from ergora.storage.state import now


def leaf_cap_is_binding(budget: dict[str, Any], remaining: float) -> bool:
    """Return True when an explicit per-leaf hard cap is at least as tight as remaining wall budget."""
    leaf_cap = budget.get("leaf_timeout_seconds")
    return leaf_cap is not None and float(leaf_cap) <= remaining


def compute_leaf_timeouts(budget: dict[str, Any], remaining: float) -> tuple[int | None, float, int]:
    """Return ``(explicit_timeout, hard_timeout_seconds, inactivity_timeout)`` for one leaf."""
    inactivity_timeout = int(budget.get("inactivity_timeout_seconds") or profiles.DEFAULT_INACTIVITY_TIMEOUT_SECONDS)
    leaf_cap = budget.get("leaf_timeout_seconds")
    if leaf_cap is None:
        return None, remaining, inactivity_timeout
    hard_cap = min(float(leaf_cap), remaining)
    explicit_timeout = min(int(leaf_cap), max(1, math.ceil(remaining)))
    return explicit_timeout, hard_cap, inactivity_timeout


def _merge_in_flight_entries(run: dict[str, Any], new_entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    new_nodes = {entry["node"] for entry in new_entries}
    existing = [entry for entry in _store.active_in_flight_list(run) if entry.get("node") not in new_nodes]
    return [*existing, *new_entries]


def remaining_wall_seconds(
    run: dict[str, Any],
    ctx: ExecContext,
    window_started: float | None = None,
) -> float:
    wall_seconds = float(run["config"]["budget"]["wall_seconds"])
    active_elapsed = max(0.0, measure_tick(ctx.clock) - window_started) if window_started is not None else 0.0
    live_elapsed = float(run.get("execution_elapsed_seconds", 0.0)) + active_elapsed
    remaining = wall_seconds - live_elapsed
    if "tool_clock" in run.get("admission", {}):
        remaining = min(remaining, tool_nodes.remaining_budget(run))
    return max(0.0, remaining)


def _seal_completed_dependencies(run: dict[str, Any], leaf: dict[str, Any]) -> None:
    for dep_path in leaf.get("depends_on", ()):
        dep_state = run["node_states"].get(dep_path)
        if dep_state is not None and dep_state.get("status") == "completed":
            completed_round = int(dep_state.get("completed_round") or run["round"])
            dep_state["after_approved_round"] = max(
                int(dep_state.get("after_approved_round", 0)),
                completed_round,
            )


def _read_frozen_timeout_record(run: dict[str, Any], directory: Path) -> dict[str, Any]:
    record = _records.admission(directory, timeout=True)
    admission = run.get("admission")
    digest = admission.get("resolved_timeouts_sha256") if isinstance(admission, dict) else None
    if not digest or record is None:
        raise ValueError("Autopilot requires a frozen timeout policy")
    if (
        not isinstance(record, dict)
        or canonical_sha256(record) != digest
        or type(record.get("schema_version")) is not int
        or record.get("schema_version") != 1
        or record.get("run_id") != run["run_id"]
        or record.get("manifest_digest") != run["manifest_digest"]
        or not isinstance(record.get("resolved_timeouts"), dict)
    ):
        raise ValueError("Autopilot timeout policies differ from the original admission")
    stored = admission.get("resolved_timeouts") if isinstance(admission, dict) else None
    if not isinstance(stored, dict) or canonical_json_bytes(record["resolved_timeouts"]) != canonical_json_bytes(stored):
        raise ValueError("Autopilot timeout policies differ from the original admission")
    return record


def _workflow_default_ancestor(path: str, source: str) -> str | None:
    for ancestor in profiles.leaf_lineage(path):
        if source == f"workflow_defaults[{ancestor!r}].leaf_timeout_seconds":
            return ancestor
    return None


def _verify_extended_default_grant(
    run: dict[str, Any],
    path: str,
    entry: dict[str, Any],
    *,
    manifest: dict[str, Any] | None,
    timeout_record: dict[str, Any] | None,
) -> None:
    source = entry["source"]
    if "leaf_timeout_seconds" in profiles.explicit_leaf_timeouts(run["config"], path):
        raise ValueError(f"Autopilot leaf {path} frozen leaf_timeout_seconds differs from declared timeout override")
    ancestor = _workflow_default_ancestor(path, source)
    if ancestor is None:
        raise ValueError(f"Autopilot leaf {path} frozen leaf_timeout_seconds has invalid workflow_defaults source")
    composition = manifest.get("composition") if isinstance(manifest, dict) else None
    if timeout_record is None:
        raise ValueError(f"Autopilot leaf {path} extended timeout grant requires a frozen timeout policy")
    manifest_meta = manifest.get("manifest") if isinstance(manifest, dict) else None
    if isinstance(manifest_meta, dict) and timeout_record.get("root") != manifest_meta.get("root"):
        raise ValueError(f"Autopilot leaf {path} timeout policy root differs from frozen manifest")
    if isinstance(composition, dict) and not any(
        item.get("kind") == "workflow" and item.get("path") == ancestor
        for item in composition.get("instances", ())
    ):
        raise ValueError(f"Autopilot leaf {path} workflow_defaults ancestor is absent from frozen manifest")
    recorded_entry = (timeout_record["resolved_timeouts"].get(path) or {}).get("leaf_timeout_seconds")
    if canonical_json_bytes(recorded_entry) != canonical_json_bytes(entry):
        raise ValueError(f"Autopilot leaf {path} extended timeout grant differs from frozen admission policy")


def _validate_frozen_timeout_entry(
    run: dict[str, Any],
    path: str,
    field: str,
    entry: Any,
    *,
    binding: tuple[dict[str, Any] | None, dict[str, Any] | None] = (None, None),
) -> None:
    if not isinstance(entry, dict) or "value" not in entry or not isinstance(entry.get("source"), str):
        raise ValueError(f"Autopilot leaf {path} frozen timeout policy is incomplete ({field})")
    value = entry["value"]
    explicit = profiles.explicit_leaf_timeouts(run["config"], path)
    if field in explicit and (
        type(value) is not type(explicit[field]["value"])
        or value != explicit[field]["value"]
        or entry["source"] != explicit[field]["source"]
    ):
        raise ValueError(f"Autopilot leaf {path} frozen {field} differs from declared timeout override")
    if field == "leaf_timeout_seconds":
        if value is None:
            return
        if type(value) is not int or value < 1:
            raise ValueError(f"Autopilot leaf {path} frozen {field} is invalid")
    elif type(value) is not int or value < 1:
        raise ValueError(f"Autopilot leaf {path} frozen {field} is invalid")
    if field == "inactivity_timeout_seconds" and entry["source"] == "effective_hard_deadline":
        route = _routing._selected_route(run, path) or {}
        cap = run["admission"]["resolved_timeouts"][path]["leaf_timeout_seconds"]["value"]
        if route.get("effective_effort") != "persistent" or value > (cap or profiles.MAX_WALL_SECONDS):
            raise ValueError(f"Autopilot leaf {path} frozen inactivity differs from the admitted reasoning mode")
        return
    declared_wall = profiles.declared_budget(run["config"]["budget"]).get("wall_seconds")
    declared_limit = declared_wall if type(declared_wall) is int else 0
    if (field == "leaf_timeout_seconds" and entry["source"].startswith("workflow_defaults[")
            and value > profiles.workflow_default_ceiling(run["admission"], path)):
        raise ValueError(f"Autopilot leaf {path} frozen timeout exceeds its route's workflow default")
    extended_default = field == "leaf_timeout_seconds" and value > max(3600, declared_limit)
    if extended_default:
        manifest, timeout_record = binding
        _verify_extended_default_grant(run, path, entry, manifest=manifest, timeout_record=timeout_record)
    ceiling = max(
        3600,
        declared_limit,
        _agent_receipts._MAX_WORKFLOW_DEFAULT_LEAF_TIMEOUT if extended_default else 0,
    )
    if value > ceiling:
        raise ValueError(f"Autopilot leaf {path} frozen {field} exceeds authorized ceiling ({ceiling})")


def _frozen_timeout_policy(
    run: dict,
    path: str,
    *,
    run_dir: Path | None = None,
    manifest: dict[str, Any] | None = None,
    timeout_record: dict | None = None,
) -> dict:
    if run_dir is not None:
        timeout_record = _read_frozen_timeout_record(run, run_dir)
    admission = run.get("admission")
    if not isinstance(admission, dict) or "resolved_timeouts" not in admission:
        raise ValueError(f"Autopilot leaf {path} is missing its frozen timeout policy")
    resolved = admission["resolved_timeouts"]
    if not isinstance(resolved, dict) or path not in resolved or not isinstance(resolved[path], dict):
        raise ValueError(f"Autopilot leaf {path} is missing its frozen timeout policy")
    policy = resolved[path]
    for field in profiles.TIMEOUT_FIELDS:
        _validate_frozen_timeout_entry(
            run, path, field, policy.get(field), binding=(manifest, timeout_record),
        )
    return policy


def _apply_verified_fallback_routing(
    run: dict[str, Any], path: str, mode: str, resolved: dict[str, Any], *, run_dir: Path | None = None,
) -> dict[str, Any]:
    override = _provenance.verified_leaf_fallback_decision(
        run, path, target_round=run.get("round"), run_dir=run_dir,
    )
    if override is None:
        return resolved
    if override["mode"] != mode:
        raise ValueError(f"Autopilot fallback override mode differs from admitted mode for {path}")
    binding = dict(override["binding"])
    return {
        **resolved,
        "binding_override": binding,
        "backend": binding["tool"],
        "model": binding.get("model"),
        "effort": catalog.binding_effort(binding),
        "allow_provider_switch": True,
        "backend_reason": override["reason"],
    }


def _ticket_routing(run, leaf, pins, *, run_dir: Path | None = None):
    path = leaf["path"]
    routing = _routing.routing_for_leaf(run["config"]["routing"], leaf["role"], leaf_path=path)
    if "capability" in leaf:
        return routing
    mode = _agent_receipts.effective_leaf_mode(run["config"], path, run=run)
    row = _routing._selected_route(run, path)
    pin = pins[path]
    binding = pin["binding"]
    model = binding.get("model")
    if (not row or row["mode"] != mode or mode != pin["mode"] or row["tool"] != binding["tool"]
            or row.get("model") != model or routing["effort"] != pin["requested_effort"]
            or row.get("requested_effort") != pin["requested_effort"]
            or row.get("effective_effort") != catalog.binding_effort(binding)
            or agent_backends.effective_leaf_binding(binding, routing["codex_config"], mode) != binding):
        raise ValueError(f"Autopilot route differs from the admitted leaf binding: {path}")
    base = {**routing, "binding_override": binding, "backend": binding["tool"], "model": binding.get("model"),
            "requested_effort": pin["requested_effort"], "effort": catalog.binding_effort(binding),
            "backend_reason": routing["backend_reason"] or row["source"]}
    return _apply_verified_fallback_routing(run, path, mode, base, run_dir=run_dir)


def _manifest_if_needed(run: dict[str, Any], path: str, run_dir: Path) -> dict[str, Any] | None:
    admission = run.get("admission")
    resolved = admission.get("resolved_timeouts") if isinstance(admission, dict) else None
    entry = resolved.get(path, {}).get("leaf_timeout_seconds") if isinstance(resolved, dict) and isinstance(resolved.get(path), dict) else None
    declared_wall = profiles.declared_budget(run["config"]["budget"]).get("wall_seconds")
    declared_limit = declared_wall if type(declared_wall) is int else 0
    if not isinstance(entry, dict) or type(entry.get("value")) is not int or entry["value"] <= max(3600, declared_limit):
        return None
    manifest_dir = run_dir / "manifest"
    digest = run.get("manifest_digest")
    if not manifest_dir.is_dir() or not isinstance(digest, str):
        return None
    checked = workflow_definitions.inspect_manifest(manifest_dir, material=True)
    if checked["digest"] != digest:
        raise ValueError(f"Autopilot run {run['run_id']} frozen manifest digest mismatch on disk")
    return checked


class TicketBinding(NamedTuple):
    routing: dict
    timeouts: dict


def verify_auditor_checks(run_dir: Path, run: dict, leaves: list[dict]) -> None:
    """Guard both fresh inputs and recovery of a prepared but unsent reservation."""
    for leaf in leaves:
        if leaf.get("required_host_check") == _counterfactual.CHECK:
            writer = graph_contracts.resolve_host_check_writers(run["leaves"])[leaf["path"]]
            scope = _counterfactual.scope(run, writer, _completion.load_admitted_acceptance_command(run_dir, run))
            _counterfactual.require_current(run_dir, scope, run.get("host_check_receipts", []))


def dispatch_pins(run_dir: Path, run: dict, leaves: list[dict]) -> dict:
    """Check effective routes for new tickets and unsent reservations after recovery."""
    pins = _provenance.read_admitted_leaf_bindings(run_dir, run)
    _provenance.check_independent_families(run, pins, directory=run_dir)
    if any(leaf["path"] == run["admission"].get("writer_handoff", {}).get("writer") for leaf in leaves):
        _provenance.verify_writer_handoff(run_dir, run, pins)
    return pins


def bind_tickets(run: dict, run_dir: Path, leaves: list[dict], manifest: dict) -> dict[str, TicketBinding]:
    """Resolve the batch from one frozen timeout record and the inspected manifest."""
    record = _read_frozen_timeout_record(run, run_dir)
    pins = dispatch_pins(run_dir, run, leaves)
    return {
        leaf["path"]: TicketBinding(
            _ticket_routing(run, leaf, pins, run_dir=run_dir),
            _frozen_timeout_policy(run, leaf["path"], manifest=manifest, timeout_record=record),
        )
        for leaf in leaves
    }


def _dispatch_ticket(
    run: dict[str, Any],
    leaf: dict[str, Any],
    entry: dict[str, Any],
    payload: tuple[Any, ...],
    binding: TicketBinding,
) -> DispatchTicket:
    task, spilled_upstream, workspace_artifacts = payload[:3]
    workspace_snapshot: tuple[dict[str, Any], str | None] | None = payload[3] if len(payload) > 3 else None
    run_dir = Path(entry["input_dir"]).parent.parent
    routing, policy = binding
    budget = {k: v["value"] for k, v in policy.items()}
    mode = _agent_receipts.effective_leaf_mode(run["config"], leaf["path"], run=run)
    sample = entry.get("campaign_time", {})
    verification = sample.get("downstream_verification_reserve_seconds", 0.0)
    remaining = max(0.0, entry["remaining_seconds"] - verification)
    timeout, hard_timeout, inactivity = compute_leaf_timeouts(budget, remaining)
    if sample:
        # Staging time can shorten but never extend the model's advertised grant.
        reserved = sample["capture_teardown_reserve_seconds"] + sample["acceptance_command_reserve_seconds"]
        hard_timeout = min(hard_timeout, sample["effective_leaf_seconds"] + reserved)
        if timeout is not None:
            timeout = min(timeout, max(1, math.ceil(hard_timeout)))
    if policy["inactivity_timeout_seconds"]["source"] == "effective_hard_deadline":
        inactivity = max(1, math.ceil(hard_timeout))
    leaf_cap = leaf_cap_is_binding(budget, remaining)
    revision = run.get("project_revision")
    external, repo, grant = None, None, None
    if (_agent_receipts.requires_mcp_receipt(run, leaf, native=not entry.get("used_custom_runner"))
            or spilled_upstream or workspace_artifacts):
        external, repo = _views.leaf_read_grants(
            run_dir,
            run,
            leaf,
            extra_grants=(spilled_upstream, workspace_artifacts),
        )
        grant = run_delivery.task_mcp_grant_digest(external_artifacts=external, repo_view=repo)
    ws_dir: Path | None = None
    ws_identity: dict[str, Any] | None = None
    drop_dir: Path | None = None
    drop_identity: dict[str, Any] | None = None
    round_start_head: str | None = None
    baseline_head = (run.get("initial_context") or {}).get("workspace_baseline_head")
    if worktree.workspace_authorized(run["config"], leaf):
        if "workspace_dir" in entry:
            ws_dir = Path(entry["workspace_dir"])
            ws_identity = entry.get("workspace_identity")
            drop_dir = Path(entry["round_evidence_dir"]) if entry.get("round_evidence_dir") else None
            drop_identity = entry.get("round_evidence_identity")
            round_start_head = entry.get("round_start_head")
            baseline_head = entry.get("workspace_baseline_head", baseline_head)
        else:
            ws_dir = Path(run["config"]["workspace_dir"])
            expected_ident = (run.get("initial_context") or {}).get("workspace_identity")
            if workspace_snapshot is not None:
                snap_ident, round_start_head = workspace_snapshot
                ws_identity = worktree.verify_workspace_identity(ws_dir, expected_ident, check_git_root=False)
                worktree.verify_workspace_identity(ws_dir, snap_ident, check_git_root=False)
            elif ws_sandbox.should_skip_candidate_git_for_admission(ws_dir, run["admission"]):
                ws_identity = worktree.verify_workspace_identity(ws_dir, expected_ident, check_git_root=False)
                round_start_head = None
            else:
                ws_identity = worktree.verify_workspace_identity(ws_dir, expected_ident, check_git_root=True)
                round_start_head = worktree.git_head(ws_dir)
            if "round_evidence_dir" in entry and "round_evidence_identity" in entry:
                drop_dir = Path(entry["round_evidence_dir"])
                drop_identity = entry["round_evidence_identity"]
            else:
                drop_dir, drop_identity = ws_drops.create_round_evidence_dir(
                    run_dir, run["round"], entry["agent_run_id"], exclusive=True,
                )
            # Outcome resets (retry, quota fallback, wall extension) cannot reset the round delta.
            origin = run["node_states"][leaf["path"]].get("workspace_round") or {}
            if origin.get("round") == run["round"]:
                round_start_head = origin["start_head"]
            entry.update(
                workspace_dir=str(ws_dir),
                workspace_identity=ws_identity,
                round_evidence_dir=str(drop_dir),
                round_evidence_identity=drop_identity,
                round_start_head=round_start_head,
                workspace_baseline_head=baseline_head,
            )
    is_trial_review, expected_trial_candidate, expected_trial_comparator = _agent_receipts.expected_trial_review_commits(run, leaf)
    report = evidence_report.is_evidence_report_leaf(leaf)
    # Preserve the engineering review decision card when automatic repair is unavailable or already tried.
    response_json_mode = None if report or is_trial_review else _agent_receipts.response_json_mode(run, leaf)
    if response_json_mode == "review" and (
        "owner_clock" in run or not run["config"]["budget"].get("max_retries", profiles.DEFAULT_MAX_RETRIES)
        or run["node_states"][leaf["path"]].get("retry_context")
    ):
        response_json_mode = None
    command = _completion.load_admitted_acceptance_command(run_dir, run)
    return DispatchTicket(
        response_json_mode=response_json_mode,
        result_schema=_control_flow.route_schema(run, leaf),
        external_artifacts=external, repo_view=repo, grant_sha256=grant,
        max_timeout_seconds=(
            profiles.declared_budget(run["config"]["budget"]).get("wall_seconds")
            or _agent_receipts.extended_wall_grant(run, leaf, dispatch_budget=run["config"]["budget"])
        ),
        leaf=leaf,
        agent_run_id=entry["agent_run_id"],
        input_dir=Path(entry["input_dir"]),
        input_digest=entry["input_digest"],
        task_text=task.decode("utf-8"),
        timeout=timeout,
        hard_timeout_seconds=hard_timeout,
        inactivity_timeout=inactivity,
        mode=mode,
        routing=routing,
        round_num=run["round"],
        project=run["project"],
        run_id=run["run_id"],
        expected_revision=revision if type(revision) is int else None,
        leaf_cap_enforced=leaf_cap,
        hard_timeout_source=policy["leaf_timeout_seconds"]["source"] if leaf_cap else "budget.wall_seconds",
        inactivity_timeout_source=policy["inactivity_timeout_seconds"]["source"],
        window_deadline=entry["window_deadline"],
        owner_manifest_digest=run["manifest_digest"] if "owner_clock" in run else None,
        leaf_skill_manifest_digest=run["manifest_digest"] if any(run.get("admission", {}).get(key) for key in ("leaf_skills", "project_skill_index")) else None,
        workspace_dir=ws_dir,
        workspace_identity=ws_identity,
        round_evidence_dir=drop_dir,
        round_evidence_identity=drop_identity,
        workspace_baseline_head=baseline_head,
        workspace_branch=(run.get("initial_context") or {}).get("workspace_branch"),
        slice_policy=run.get("admission", {}).get("slice_policy"),
        round_start_head=round_start_head,
        require_repo_view=_agent_receipts.requires_repo_view(run, leaf),
        trial_review=is_trial_review,
        council_critic=_projections.opening_council_critic(run, leaf),
        evidence_report=report,
        public_audience=report and evidence_report.public_audience_from_initial_context(run["initial_context"]),
        expected_trial_candidate=expected_trial_candidate,
        expected_trial_comparator=expected_trial_comparator,
        has_acceptance_checklist=bool(_projections.leaf_acceptance_checklist(run, leaf)),
        acceptance_command=command,
        measurement_enabled=bool(ws_dir and run["admission"].get("measurement_contract")),
        strip_commit_subjects=_projections.has_factual_reviewer_downstream(run, leaf),
        capture_reserve_seconds=(sample.get("capture_teardown_reserve_seconds", 0.0)
                                 + sample.get("acceptance_command_reserve_seconds", 0.0)),
        campaign_time=dict(sample) if sample else None,
    )


def _mark_reserved_leaf(
    run: dict[str, Any],
    leaf: dict[str, Any],
    entry: dict[str, Any],
    task_sha: str,
    *,
    factual_tail_sha: str | None = None,
) -> None:
    _seal_completed_dependencies(run, leaf)
    node = run["node_states"][leaf["path"]]
    if "round_start_head" in entry:
        node["workspace_round"] = {"round": run["round"], "start_head": entry["round_start_head"]}
    node["status"] = "dispatched"
    node["attempts"] = int(node["attempts"]) + 1
    node["last_run_id"] = entry["agent_run_id"]
    if run["admission"].get("measurement_contract") and _views.receives_trial_ledger(run, leaf):
        run.setdefault("trial_openings", {})[entry["agent_run_id"]] = _rounds.trial_opening(run)
    if _projections.mode_b_actor(run, leaf):
        run.setdefault("dispatched_siblings_by_attempt", {})[entry["agent_run_id"]] = deepcopy(node.get("sibling_pointers", []))
    node["last_input_digest"] = entry["input_digest"]
    for key in ("campaign_time", "grant_sha256", "prompt_bytes", "timeout_sources", "timeout_grant"):
        if key in entry:
            node[key] = entry[key]
    node["last_input_dir"] = str(entry["input_dir"])
    node["last_task_sha256"] = task_sha
    budget = run.get("config", {}).get("budget")
    if isinstance(budget, dict) and "wall_seconds" in budget and "max_rounds" in budget:
        node["dispatch_budget"] = {
            "wall_seconds": int(budget["wall_seconds"]),
            "max_rounds": int(budget["max_rounds"]),
            "defaulted_fields": list(budget.get("defaulted_fields", ())),
        }
    node.pop("retry_origin", None)
    node["used_custom_runner"] = entry["used_custom_runner"]
    node["timeout_reason"] = None
    if _projections.effective_run_projection(run, leaf).mode == _projections.PROJECTION_REVIEWER_FACTUAL:
        for key in ("host_check_snapshots", "dispatched_host_checks_by_attempt", "dispatched_factual_tails_by_attempt"):
            if key in run and not isinstance(run[key], dict):
                raise ValueError(f"Corrupted {key} field in Autopilot run state")
        live_checks = [
            dict(item) for item in _task_context._round_host_check_receipts(run, leaf, run.get("round"), live_dispatch=True)
        ]
        check_digest = canonical_sha256(live_checks)
        snapshots = run.setdefault("host_check_snapshots", {})
        snapshots[check_digest] = live_checks
        by_attempt = run.setdefault("dispatched_host_checks_by_attempt", {})
        by_attempt[entry["agent_run_id"]] = check_digest
        tails_by_attempt = run.setdefault("dispatched_factual_tails_by_attempt", {})
        tails_by_attempt[entry["agent_run_id"]] = (
            factual_tail_sha if isinstance(factual_tail_sha, str) else _projections.factual_tail_sha256(run, leaf)
        )


def _record_retry_diagnostic_digest(run: dict[str, Any], agent_run_id: str, digest: str | None) -> None:
    if not isinstance(digest, str) or not digest:
        return
    if "dispatched_retry_diagnostics_by_attempt" in run and not isinstance(
        run["dispatched_retry_diagnostics_by_attempt"], dict,
    ):
        raise ValueError("Corrupted dispatched_retry_diagnostics_by_attempt field in Autopilot run state")
    run.setdefault("dispatched_retry_diagnostics_by_attempt", {})[agent_run_id] = digest


def _reserve_deadline(ticket: DispatchTicket, run: dict, booked: float, epoch: float) -> tuple[DispatchTicket, dict]:
    hard = ticket.hard_timeout_seconds
    source = ticket.hard_timeout_source
    capped = ticket.leaf_cap_enforced
    deadline = booked + hard
    if ticket.window_deadline is not None and ticket.window_deadline < deadline:
        deadline = ticket.window_deadline
        hard = max(0.0, deadline - booked)
        source, capped = "budget.wall_seconds", False
    grant = {"round": ticket.round_num, "booked_monotonic": booked, "booked_epoch": epoch,
             "deadline": deadline, "deadline_epoch": epoch + hard,
             "source": source, "has_leaf_timeout_cap": capped}
    previous = run["node_states"][ticket.leaf["path"]].get("timeout_grant")
    if previous and previous["round"] == ticket.round_num:
        # Both clocks bound the original reservation, even across a driver restart.
        if booked < previous["booked_monotonic"] or epoch < previous["booked_epoch"]:
            raise ValueError("Cannot retry the original leaf grant after its clock moved backwards")
        left = min(previous["deadline"] - booked, previous["deadline_epoch"] - epoch)
        if left <= hard:
            grant = previous
            deadline = min(deadline, previous["deadline"], booked + left)
            hard = max(0.0, left)
            source, capped = previous["source"], previous["has_leaf_timeout_cap"]
    return replace(ticket, window_deadline=deadline, hard_timeout_seconds=hard, hard_timeout_source=source,
                   leaf_cap_enforced=capped), grant


def _book_prepared_tickets(
    ctx: ExecContext,
    run: dict[str, Any],
    prepared_items: list[
        tuple[dict[str, Any], Path, _routing.LeafTask, dict[str, Any], str, list[dict[str, Any]], list[dict[str, Any]], tuple[Path, dict[str, Any]] | None]
    ],
    wall_deadline: float,
    bindings: dict[str, TicketBinding],
) -> list[DispatchTicket]:
    verify_auditor_checks(ctx.run_dir, run, [item[0] for item in prepared_items])
    in_flight_entries: list[dict[str, Any]] = []
    tickets: list[DispatchTicket] = []
    dispatched_at = now()
    booked_at = measure_tick(ctx.clock)
    epoch = current_epoch(ctx.clock)
    remaining = max(0.0, wall_deadline - booked_at)
    for leaf, input_dir, task_obj, prepared, agent_run_id, spilled_upstream, ws_artifacts, drop_binding in prepared_items:
        entry = {
            "node": leaf["path"],
            "short_node": leaf["short_path"],
            "role": leaf["role"],
            "round": run["round"],
            "agent_run_id": agent_run_id,
            "input_digest": str(prepared["digest"]),
            "prompt_bytes": prepared["request"]["prompt_bytes"],
            "input_dir": str(input_dir),
            "dispatched_at": dispatched_at,
            "used_custom_runner": ctx.leaf_runner is not None and "capability" not in leaf,
            "remaining_seconds": remaining,
            "window_deadline": wall_deadline,
        }
        if sample := run["node_states"][leaf["path"]].get("campaign_time"):
            entry["campaign_time"] = sample
        if drop_binding is not None:
            entry["round_evidence_dir"] = str(drop_binding[0])
            entry["round_evidence_identity"] = drop_binding[1]
        ticket = _dispatch_ticket(
            run, leaf, entry, (task_obj.content, spilled_upstream, ws_artifacts, ctx.workspace_snapshot), bindings[leaf["path"]],
        )
        if ticket.evidence_report:
            entry["public_audience"] = ticket.public_audience
        if ticket.grant_sha256:
            entry["grant_sha256"] = ticket.grant_sha256
        if "campaign_time" in entry:
            # Prompt compilation and staging belong to this same nonrenewable grant.
            staged = max(0.0, entry["campaign_time"]["remaining_wall_seconds"] - remaining)
            budget = profiles.writer_budget_owner(run, leaf["path"])["sprint_budget"]
            cap = max(0.0, profiles.remaining_sprint_seconds(budget) - staged)
            ticket = replace(ticket, hard_timeout_seconds=min(ticket.hard_timeout_seconds, cap))
            run["sprint_window"] = {"writer": leaf["path"], "started": booked_at - staged,
                                    "opening_spent_ms": budget["active_spent_ms"]}
        ticket, grant = _reserve_deadline(ticket, run, booked_at, epoch)
        entry.update(window_deadline=ticket.window_deadline, hard_timeout_seconds=ticket.hard_timeout_seconds,
                     has_leaf_timeout_cap=ticket.leaf_cap_enforced, timeout_sources=ticket.timeout_sources)
        if "owner_clock" in run:
            entry.update(owner_clock=run["owner_clock"], booked_monotonic=booked_at, charged_seconds=run["execution_elapsed_seconds"],
                         task_sha256=prepared["request"]["task_sha256"])
        else:
            entry["timeout_grant"] = grant
        _mark_reserved_leaf(
            run, leaf, entry, str(prepared["request"]["task_sha256"]), factual_tail_sha=task_obj.factual_tail_sha256,
        )
        _record_retry_diagnostic_digest(run, entry["agent_run_id"], task_obj.retry_diagnostic_sha256)
        in_flight_entries.append(entry)
        tickets.append(ticket)
    merged_in_flight = _merge_in_flight_entries(run, in_flight_entries)
    _store.set_in_flight_leaves(run, merged_in_flight)
    if "owner_clock" in run:
        _, original = _store.load_run_state(ctx.state, run["run_id"])
        if original["fencing_epoch"] != run["fencing_epoch"]:
            raise AutopilotConflictError("Stale Autopilot fencing epoch")
        tails = run.get("dispatched_factual_tails_by_attempt", {})
        original["prepared_reservation"] = {
            "attempts": in_flight_entries,
            "tails": {item["agent_run_id"]: tails[item["agent_run_id"]] for item in in_flight_entries
                      if item["agent_run_id"] in tails},
        }
        run["fencing_epoch"] = _store.save_run_state(ctx.run_dir, original)["fencing_epoch"]
    _authorize_dispatch(ctx, run, tickets)
    return tickets


def _authorize_dispatch(ctx: ExecContext, run: dict, tickets: list[DispatchTicket]) -> None:
    run.pop("prepared_reservation", None)
    active_short = [entry["short_node"] for entry in run["in_flight_leaves"]]
    details = []
    for ticket in tickets:
        node = run["node_states"][ticket.leaf["path"]]
        checks = run.get("dispatched_host_checks_by_attempt", {}).get(ticket.agent_run_id)
        details.append({
                "node": ticket.leaf["path"],
                "short_node": ticket.leaf["short_path"],
                "round": ticket.round_num,
                "role": ticket.leaf["role"],
                "agent_run_id": ticket.agent_run_id,
                "input_digest": ticket.input_digest,
                "task_sha256": node["last_task_sha256"],
                "used_custom_runner": node["used_custom_runner"],
                **({"host_checks_sha256": checks} if ticket.leaf.get("required_host_check") else {}),
                "grant_sha256": ticket.grant_sha256,
                **({"experiment_catalog": dict(node["experiment_catalog"])} if isinstance(node.get("experiment_catalog"), dict) else {}),
                **({"catalog_count": node["catalog_count"]} if type(node.get("catalog_count")) is int else {}),
                "mode": ticket.mode,
                **({"public_audience": ticket.public_audience} if ticket.evidence_report else {}),
                "hard_timeout_seconds": ticket.hard_timeout_seconds,
                "timeout_grant": node.get("timeout_grant"),
                "inactivity_timeout_seconds": ticket.inactivity_timeout if "capability" not in ticket.leaf else None,
                "timeout_sources": ticket.timeout_sources,
                "batch_size": len(tickets),
                "active_leaves": active_short,
                "dispatch_budget": dict(node["dispatch_budget"]),
            })
    _store.save_run_state(ctx.run_dir, run, changes=[("leaf_dispatched", row) for row in details], on_event=ctx.on_event)
