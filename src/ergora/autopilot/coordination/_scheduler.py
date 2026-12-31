"""Durable Autopilot reservations, checkpoint gates, settlement and recovery."""

from __future__ import annotations

import os
import shlex
import threading
import time
import uuid
from collections.abc import Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ergora.agents import run_inspection
from ergora.agents.attempts import run_records
from ergora.agents.backend_adapters.antigravity import cleanup_workspace_scratch_dir
from ergora.agents.workflows import flow_map
from ergora.autopilot.attempts import _agent_receipts, _completion, _outcomes, _receipts, tool_nodes
from ergora.autopilot.attempts._routing import LeafAdmissionRejectionError
from ergora.autopilot.dispatch import _dispatch, _external_wait, _invocation
from ergora.autopilot.inputs import _admission, _grants, _provenance
from ergora.autopilot.policy import _control_flow, _isolation_hints, profiles
from ergora.autopilot.policy._types import (
    MAX_SUMMARY_CHARS,
    SUPPORTED_INSTANCE_KINDS,
    TERMINAL_STATUSES,
    AutopilotConflictError,
    DispatchTicket,
    ExecContext,
    LeafOutcome,
    MeasurementProvider,
    RunVerificationPolicy,
    current_epoch,
    measure_tick,
)
from ergora.autopilot.prompts import _feedback, _tickets
from ergora.autopilot.prompts._feedback import FlowMapBlockError
from ergora.autopilot.settlement import _pauses, _preverify, _progression, _settlement
from ergora.autopilot.state import _checkpoints, _counterfactual, _events, _measurements, _records, _store, external_ops
from ergora.autopilot.state._rounds import trial_slots
from ergora.autopilot.workspace.execution import recovery as ws_recovery
from ergora.autopilot.workspace.execution import rollback as ws_rollback
from ergora.autopilot.workspace.execution import sandbox as ws_sandbox
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.receipts import capture as ws_capture
from ergora.autopilot.workspace.receipts import seal as ws_seal
from ergora.definitions import workflows as workflow_definitions
from ergora.definitions.graph_contracts import fixed_check_review, is_readonly_agent, is_search_reader
from ergora.definitions.workflows import PromptCapacityError
from ergora.evidence import agent_sources
from ergora.graph import kernel
from ergora.storage import assets
from ergora.storage.assets import canonical_sha256, is_link
from ergora.storage.state import State, now


def extract_leaves(composition: dict[str, Any]) -> list[dict[str, Any]]:
    if fixed_check_review(composition) is not None:
        raise ValueError(
            "Autopilot does not execute fixed-check-review gated graphs directly; run via `ergora workflow plumbing run`"
        )
    instances = list(composition["instances"])
    unsupported = sorted({
        str(item.get("kind"))
        for item in instances
        if item.get("kind") not in SUPPORTED_INSTANCE_KINDS
    })
    if unsupported:
        raise ValueError(
            f"Autopilot does not support workflow graph constructs ({', '.join(unsupported)}); "
            "run via `ergora workflow plumbing run`"
        )
    agent_items = [item for item in instances if item.get("kind") in {"agent", "tool"}]
    if not agent_items:
        raise ValueError("Resolved workflow contains no executable agent leaves")
    _admission.require_unique_leaf_paths(agent_items, "Autopilot composition")
    plan = kernel.RoundPlan(instances)
    canonical_producers = flow_map.flow_map_producers(plan.nodes)
    resolved_deps = plan.leaf_dependencies()
    leaves: list[dict[str, Any]] = []
    for item in agent_items:
        perms = item["permissions"]
        readonly_safe = not (perms.get("write") or perms.get("shell") or perms.get("network"))
        path = str(item["path"])
        entry: dict[str, Any] = {
            "path": path,
            "short_path": path.removeprefix("root/"),
            **{key: item[key] for key in ("stage", "min_start_seconds", "response_contract", "required_host_check") if key in item},
            "role": str(item.get("role", "tool")),
            **({"capability": item["capability"]} if item["kind"] == "tool" else {"ref": dict(item["ref"])}),
            "depends_on": resolved_deps.get(path, []),
            **({"concurrency_scopes": item["concurrency_scopes"]} if item.get("concurrency_scopes") else {}),
            "readonly_safe": readonly_safe,
            "permissions": dict(perms),
        }
        if item["kind"] == "tool":
            entry["concurrency_scopes"] = list(plan.scopes[path])
        if entry["role"] == "reviewer":
            entry["review_requirement"] = item.get("review_requirement", "required")
        if isinstance(item.get("required_flow_map"), str) and item["required_flow_map"]:
            entry["required_flow_map"] = item["required_flow_map"]
            entry["flow_map_producer"] = canonical_producers.get(path)
        leaves.append(entry)
    return leaves


def _verify_frozen_leaf_dependencies(
    manifest: dict[str, Any], run: dict[str, Any], *, complete: bool = True,
) -> list[dict[str, Any]]:
    resolved = _provenance.active_manifest_leaves(run, extract_leaves(manifest["composition"]))
    _admission.verify_manifest_roles(manifest["composition"], run, resolved)
    active = {leaf["path"] for leaf in run["leaves"]}
    if "benchmark" in run["config"].get("loop", {}) and run["leaves"] != resolved:
        raise ValueError("Benchmark leaf permissions or bindings differ from the frozen manifest")
    dependencies = {leaf["path"]: leaf["depends_on"] for leaf in resolved}
    if active != dependencies.keys():
        raise ValueError(f"Autopilot run {run['run_id']} leaves differ from its frozen graph")
    _admission.verify_leaf_dependencies(run["leaves"], dependencies)
    if complete and isinstance(manifest.get("path"), str):
        _admission.verify_admitted_agent_membership(Path(manifest["path"]).parent, run, resolved, complete=True)
    return resolved


def verify_dispatch_leaves(
    manifest: dict[str, Any], run: dict[str, Any], selected: list[dict[str, Any]], *, observation: bool = False,
) -> list[dict[str, Any]]:
    """Check the complete frozen graph before dispatch or observation."""
    resolved = _verify_frozen_leaf_dependencies(manifest, run, complete=True)
    if (observation or "owner_clock" in run) and [leaf["path"] for leaf in run["leaves"]] != [leaf["path"] for leaf in resolved]:
        raise ValueError("Autopilot leaf order differs from its frozen graph")
    if observation and any(saved.get("readonly_safe") != frozen["readonly_safe"] for saved, frozen in zip(run["leaves"], resolved, strict=True)):
        raise ValueError("Autopilot leaf readonly_safe differs from its frozen graph")
    if "owner_clock" not in run:
        return selected
    by_path = {leaf["path"]: leaf for leaf in resolved}
    return [by_path[leaf["path"]] for leaf in selected]


def _apply_observed_leaf_result(
    run: dict[str, Any],
    leaf_path: str,
    outcome: LeafOutcome,
) -> None:
    _isolation_hints.record(run["admission"], leaf_path, outcome.isolation_warning)
    nstate = run["node_states"][leaf_path]
    if outcome.workspace_receipt is not None:
        nstate.update(workspace_receipt=outcome.workspace_receipt, workspace_artifact=outcome.workspace_artifact,
                      last_round_start_head=outcome.workspace_receipt["round_start_head"])
        # A changed trial HEAD requires independent native process cleanup.
        if (not nstate.get("used_custom_runner") and outcome.workspace_receipt.get("native_interruption")
                and ws_identity.verified_clean(outcome.workspace_receipt) and "workspace_round" in nstate):
            nstate["workspace_round"]["interrupted_head"] = outcome.workspace_receipt["round_end_head"]
    nstate.pop("external_wait", None)
    if outcome.status == "succeeded":
        nstate.update(status="completed", completed_round=run["round"])
        nstate["summary"] = outcome.summary
        nstate["response_excerpt"] = outcome.response_excerpt
        nstate["verdict"] = outcome.verdict
        nstate["output_sha256"] = outcome.output_sha256
        if "assumption_challenge" in (outcome.trial_fields or {}):
            nstate["challenge_requested"] = True
        nstate["timeout_reason"] = None
        nstate.pop("failure_kind", None)
        nstate.pop("failure_diagnostic", None)
        nstate.pop("retry_context", None)
        nstate.pop("retry_origin", None)
        nstate.pop("last_round_start_head", None)
    else:
        nstate["status"] = "cancelled" if outcome.status == "cancelled" else "failed"
        nstate["summary"] = outcome.summary
        nstate["timeout_reason"] = outcome.timeout_reason
        for name, value in (("failure_kind", outcome.failure_kind), ("failure_diagnostic", outcome.failure_diagnostic)):
            if value is None:
                nstate.pop(name, None)
            else:
                nstate[name] = value


def _verification_policy_for_entry(run: dict[str, Any], leaf: dict, entry: dict[str, Any]) -> RunVerificationPolicy:
    grant = entry.get("grant_sha256")
    if (_agent_receipts.requires_mcp_receipt(run, leaf) or "grant_sha256" in run["node_states"][leaf["path"]]) and (
            not grant or grant != run["node_states"][leaf["path"]].get("grant_sha256")):
        raise ValueError(f"{leaf['path']}: missing or mismatched Task MCP reservation")
    return replace(
        _agent_receipts.host_verification_policy(run, leaf, entry),
        has_leaf_timeout_cap=bool(entry.get("has_leaf_timeout_cap", False)),
        require_repo_view=_agent_receipts.requires_repo_view(run, leaf),
        allow_external_wait=ws_identity.workspace_authorized(run["config"], leaf),
    )


def _observe_single_stop_entry(
    state: State,
    run: dict[str, Any],
    entry: dict[str, Any],
    leaves_by_path: dict[str, dict[str, Any]],
    *,
    observed: dict[str, LeafOutcome] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    leaf = leaves_by_path.get(str(entry.get("node") or ""))
    agent_run_id = str(entry.get("agent_run_id") or "")
    input_digest = str(entry.get("input_digest") or "")
    has_wait_cancel = bool(observed and agent_run_id in observed and observed[agent_run_id].external_wait_cancelled)
    if leaf is None or (entry.get("used_custom_runner") and not has_wait_cancel):
        rec = {
            "recorded_at": now(),
            "node": entry.get("node"),
            "agent_run_id": agent_run_id or None,
            "input_digest": input_digest or None,
            "observed_status": "lost_parent",
            "reason": f"Stopped after lost parent while attempt {agent_run_id} was unreconciled",
        }
        return rec, agent_run_id or None
    if observed and agent_run_id in observed:
        outcome = observed[agent_run_id]
    elif "capability" in leaf:
        outcome = tool_nodes.reconcile(state, run, leaf, entry)
    else:
        outcome = _outcomes.inspect_verified_leaf_outcome(
            state,
            _outcomes.LeafVerificationTarget(
                project_id=run["project"],
                agent_run_id=agent_run_id,
                expected_input_digest=input_digest,
                role=leaf["role"],
                policy=_verification_policy_for_entry(run, leaf, entry),
            ),
        )
    if outcome.needs_reconciliation:
        rec = {
            "recorded_at": now(),
            "node": leaf["path"],
            "agent_run_id": agent_run_id,
            "input_digest": input_digest,
            "observed_status": outcome.status,
            "reason": outcome.summary,
        }
        return rec, agent_run_id or None
    _apply_observed_leaf_result(run, leaf["path"], outcome)
    return None, None


def observe_in_flight_for_stop(
    state: State, run: dict[str, Any], *, observed: dict[str, LeafOutcome] | None = None,
) -> dict[str, Any] | None:
    entries = _store.active_in_flight_list(run)
    if not entries:
        return None
    leaves_by_path = {item["path"]: item for item in (run.get("leaves") or ())}
    unreconciled_ids: list[str] = []
    first_reconciliation: dict[str, Any] | None = None
    for entry in entries:
        rec, missing_id = _observe_single_stop_entry(state, run, entry, leaves_by_path, observed=observed)
        if rec is not None and first_reconciliation is None:
            first_reconciliation = rec
        if missing_id is not None:
            unreconciled_ids.append(missing_id)
    if first_reconciliation is None:
        run["reconciliation"] = None
        return None
    run["reconciliation"] = first_reconciliation
    if not unreconciled_ids:
        return None
    extra: dict[str, Any] = {"unreconciled_agent_run_id": unreconciled_ids[0]}
    if len(unreconciled_ids) > 1:
        extra["unreconciled_agent_run_ids"] = unreconciled_ids
    return extra


def finalize_stopping_if_idle(ctx: ExecContext, run_id: str) -> None:
    if not _store.stop_flag_present(ctx.run_dir):
        return
    try:
        with _store.state_lock(ctx.run_dir):
            if _store.driver_is_active(ctx.run_dir):
                return
            _, latest = _store.load_run_state(ctx.state, run_id)
            if latest["status"] in ("running", "stopping"):
                if not settle_grader_locked(ctx, latest):
                    return
                if ws_recovery.has_pending_acceptance_artifacts(ctx.run_dir):
                    return
                unresolved = {entry["node"] for entry in _store.active_in_flight_list(latest)}
                cfg = latest.get("config") or {}
                if any(
                    leaf["path"] in unresolved
                    and ("capability" in leaf or ws_identity.workspace_authorized(cfg, leaf))
                    for leaf in (latest.get("leaves") or ())
                ):
                    return
                extra_event = observe_in_flight_for_stop(ctx.state, latest)
                if "pending_window_seconds" in latest:
                    _charge_window(latest)
                _progression.finalize_stopped(
                    ctx.run_dir,
                    latest,
                    _store.read_stop_reason(ctx.run_dir, latest) or "stopped by operator",
                    extra_event=extra_event,
                    on_event=ctx.on_event,
                )
    except (OSError, ValueError):
        pass


def _needs_capture_reconcile_outcome(msg: str) -> LeafOutcome:
    return LeafOutcome(status="needs_reconciliation", summary=msg, needs_reconciliation=True, error=msg)


def _load_or_match_capture(
    ctx: ExecContext, leaf: dict[str, Any], entry: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    agent_run_id = str(entry.get("agent_run_id") or "")
    pre_map = ctx.preverified_captures if isinstance(ctx.preverified_captures, dict) else None
    pre_cap = pre_map.get("settlement_capture") if pre_map is not None else None
    if isinstance(pre_cap, tuple) and len(pre_cap) == 3:
        key, loaded, err = pre_cap
        if key != _preverify.entry_capture_key(ctx.run_dir, entry):
            raise _preverify.PreverifyStaleError(f"Workspace capture changed during settlement for {leaf['path']}")
        if err is not None or loaded is None:
            raise ValueError(err or "verified host capture unavailable")
        return loaded
    return ws_seal.recover_and_load_round_capture(
        ctx.run_dir,
        instance=leaf["path"],
        agent_run_id=agent_run_id,
        expected_round=entry.get("round"),
        expected_workspace_dir=entry.get("workspace_dir"),
        expected_start_head=entry.get("round_start_head", ws_identity._UNSET),
    )


def _require_workspace_capture(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    entry: dict[str, Any],
    outcome: LeafOutcome,
) -> LeafOutcome:
    if not ws_identity.workspace_authorized(run["config"], leaf) or outcome.needs_reconciliation:
        return outcome
    agent_run_id = str(entry.get("agent_run_id") or "")
    if outcome.status != "succeeded":
        if not entry.get("used_custom_runner"):
            ws_dir = Path(entry["workspace_dir"]) if isinstance(entry.get("workspace_dir"), str) else None
            protocol = ctx.state.root / "runs" / f"{agent_run_id}.protocol"
            if not cleanup_workspace_scratch_dir(protocol, cwd=ws_dir):
                msg = f"{outcome.summary}; workspace scratch HOME cleanup is unconfirmed"
                return replace(outcome, needs_reconciliation=True, summary=msg, error=msg)
        return outcome
    try:
        receipt, artifact = _load_or_match_capture(ctx, leaf, entry)
    except (OSError, ValueError) as error:
        return _needs_capture_reconcile_outcome(
            f"Original workspace attempt {agent_run_id} lacks verified host capture: {error}"
        )
    if (slots := trial_slots(run)) and leaf["path"] == slots.writer and (
            not ws_identity.verified_clean(receipt) or not receipt.get("round_end_head")
            or receipt.get("git_observations_ok") is not True):
        return replace(_needs_capture_reconcile_outcome("Unverified trial workspace, preserving the original candidate"),
                       workspace_receipt=receipt, workspace_artifact=artifact)
    acc = receipt.get("acceptance_check")
    if (isinstance(acc, dict) and acc.get("needs_reconciliation")) or ws_recovery.has_pending_acceptance_artifacts(ctx.run_dir):
        return _needs_capture_reconcile_outcome(
            f"Original workspace attempt {agent_run_id} has unconfirmed acceptance_command cleanup; reconciliation required"
        )
    return replace(outcome, workspace_receipt=receipt, workspace_artifact=artifact)


def _recover_writer(ctx, run, entry, leaf, outcome):
    """Under the advance lock, confirm cleanup before inspecting the surviving workspace."""
    if outcome.status not in ("failed", "timed_out", "running") or _store.read_stop_reason(ctx.run_dir, run):
        return outcome
    aid = entry["agent_run_id"]
    ok, detail = ws_recovery.reconcile_stopped_writer(ctx.state, run, entry)
    if not ok:
        return _needs_capture_reconcile_outcome(detail)
    try:
        workspace = Path(entry["workspace_dir"])
        if outcome.status == "running":
            run_records.record_interrupted_attempt(ctx.state, run["project"], aid, entry["input_digest"])
            outcome = LeafOutcome("failed", "Writer interrupted after dispatch", None, None, None)
        root = ctx.run_dir / "artifacts" / "workspace"
        if (root / f"ws-{aid}.md").exists() or (root / f"ws-{aid}.receipt.json").exists():
            receipt, artifact = _load_or_match_capture(ctx, leaf, entry)
        else:
            grant = entry.get("timeout_grant") or {}
            remaining = min(90.0, _tickets.remaining_wall_seconds(run, ctx),
                            entry["window_deadline"] - measure_tick(ctx.clock),
                            grant.get("deadline_epoch", float("inf")) - current_epoch(ctx.clock))
            if remaining <= 0:
                return outcome
            with ws_identity.workspace_lock(workspace):
                receipt, artifact = ws_capture.capture_round_evidence(ctx.run_dir, workspace, ws_identity.CaptureRequest(
                    instance=leaf["path"], agent_run_id=aid, round_num=entry["round"],
                    baseline_head=entry["workspace_baseline_head"], round_start_head=entry["round_start_head"],
                    evidence_drop_dir=Path(entry["round_evidence_dir"]), expected_identity=entry["workspace_identity"],
                    expected_drop_identity=entry["round_evidence_identity"], slice_policy=run["admission"].get("slice_policy"),
                    interrupted_status=outcome.status, deadline=time.monotonic() + remaining,
                    stop_requested=_store.make_stop_poll(ctx.run_dir),
                ))
        return replace(outcome, workspace_receipt=receipt, workspace_artifact=artifact)
    except ws_identity.NoSurvivingWork:
        return outcome
    except (KeyError, OSError, ValueError, ws_identity.CaptureStoppedError, ws_identity.CaptureTimeoutError) as error:
        return _needs_capture_reconcile_outcome(f"Interrupted workspace capture unavailable: {error}")


def _recover_measurement(ctx: ExecContext, run: dict, entry: dict, leaf: dict, outcome: LeafOutcome) -> LeafOutcome:
    """Resume only an authenticated, completed writer, outside the coordinator lock."""
    original = entry["agent_run_id"]
    root = ctx.run_dir / "artifacts/workspace"
    pending = run.get("pending_measurement")
    if outcome.status != "succeeded" or outcome.needs_reconciliation:
        return _needs_capture_reconcile_outcome("Original measurement writer result is unavailable")
    try:
        # A sealed outcome or prepared journal always wins. Never execute a verifier over an uncertain local shot.
        if any(os.path.lexists(root / name) for name in (
            f"ws-{original}.md", f"ws-{original}.receipt.json", f"accept-{original}.outcome.json",
        )):
            capture = _require_workspace_capture(ctx, run, leaf, entry, outcome)
            if capture.workspace_receipt:
                _invocation.store_measurement_receipt(ctx, capture.workspace_receipt)
            return capture
        if ws_recovery.has_pending_acceptance_artifacts(ctx.run_dir):
            raise ValueError("Previous acceptance cleanup needs confirmation")
        if not pending and external_ops.operation_for_attempt(ctx.state, run["run_id"], original):
            raise ValueError("Existing measurement lost its reservation")
        stop = _store.make_stop_poll(ctx.run_dir)
        if stop():
            raise ValueError("Original measurement requires confirmed cleanup after STOP")
        prepared = workflow_definitions.inspect_input(
            Path(entry["input_dir"]), material=True, expected_digest=entry["input_digest"], expected_owner=str(ctx.run_dir),
        )
        _, task = _agent_receipts.read_bound_leaf_task(prepared, run, leaf, entry["round"], ctx.run_dir)
        envelope = prepared["leaf_envelope"]
        manifest = workflow_definitions.inspect_manifest(ctx.run_dir / "manifest")
        binding = _tickets.bind_tickets(run, ctx.run_dir, [leaf], manifest)[leaf["path"]]
        ticket = _tickets._dispatch_ticket(run, leaf, entry, (
            task, envelope.get("spilled_upstream"), envelope.get("workspace_artifacts"),
        ), binding)
        if ticket.grant_sha256 != entry.get("grant_sha256") or not ticket.workspace_dir or not ticket.measurement_enabled:
            raise ValueError("Original writer grant differs from measurement reservation")
        left = min(_tickets.remaining_wall_seconds(run, ctx) - run.get("pending_window_seconds", 0),
                   profiles.remaining_sprint_seconds(run["sprint_budget"]), entry["hard_timeout_seconds"])
        started = measure_tick(ctx.clock)
        if not pending:
            # A pin alone is not a grant. The original writer still has to have time to make the first reservation.
            left = min(left, entry["window_deadline"] - started)
        if left <= 0:
            if (
                pending is not None
                and _measurements.has_confirmed_cleanup(ctx, run["run_id"], original)
                and not ws_recovery.has_pending_acceptance_artifacts(ctx.run_dir)
            ):
                return LeafOutcome(
                    status="timed_out",
                    summary="No remaining active time to verify original measurement",
                    timeout_reason="wall_timeout",
                    needs_reconciliation=False,
                )
            raise ValueError("No remaining active time to verify original measurement")
        with ws_identity.workspace_lock(ticket.workspace_dir):
            ticket = replace(ticket, hard_timeout_seconds=left, window_deadline=started + left)
            wait_intervals: list[tuple[float, float]] = []
            try:
                return _invocation._capture_workspace_outcome(
                    ctx, ticket, outcome, started, stop, recovery=run, wait_intervals=wait_intervals,
                )
            finally:
                _measurements.charge_recovery(
                    ctx, entry, started, resumed=pending is not None,
                    excluded_wait=_measurements.merged_wait_seconds(wait_intervals),
                )
    except (KeyError, OSError, ValueError) as error:
        return _needs_capture_reconcile_outcome(f"Original measurement requires reconciliation: {error}")


def _inspect_reconcile_entry(
    ctx: ExecContext,
    run: dict[str, Any],
    entry: dict[str, Any],
    leaf: dict[str, Any],
) -> LeafOutcome:
    agent_run_id = str(entry.get("agent_run_id") or "")
    input_digest = str(entry.get("input_digest") or "")
    if "capability" in leaf:
        return tool_nodes.reconcile(ctx.state, run, leaf, entry)
    ws_auth = ws_identity.workspace_authorized(run["config"], leaf)
    policy = _verification_policy_for_entry(run, leaf, entry) if not entry.get("used_custom_runner") else None
    if (wait_out := _external_wait.reconcile_external_wait(
        ctx.state, run, entry, cancel=_store.stop_flag_present(ctx.run_dir), policy=policy,
    )) is not None:
        return wait_out
    if entry.get("used_custom_runner"):
        return LeafOutcome(
            status="lost_parent",
            summary=f"Previous driver exited while custom runner attempt {agent_run_id} was in flight; manual reconciliation required.",
            needs_reconciliation=True,
        )
    outcome = _outcomes.inspect_verified_leaf_outcome(
        ctx.state,
        _outcomes.LeafVerificationTarget(
            project_id=run["project"],
            agent_run_id=agent_run_id,
            expected_input_digest=input_digest,
            role=leaf["role"],
            policy=policy,
        ),
    )
    if ws_auth and (run.get("pending_measurement") or (outcome.trial_fields or {}).get("measure_request")):
        return _recover_measurement(ctx, run, entry, leaf, outcome)
    if outcome.external_wait_handoff is not None and ws_auth:
        return _external_wait.suspend_entry_on_recovery(ctx.run_dir, run, entry, outcome)
    if ws_auth and not entry.get("used_custom_runner"):
        outcome = _recover_writer(ctx, run, entry, leaf, outcome)
    outcome = _require_workspace_capture(ctx, run, leaf, entry, outcome)
    if (
        outcome.status != "succeeded"
        and not outcome.needs_reconciliation
        and _store.read_stop_reason(ctx.run_dir, run) is None
        and not _is_retryable_recovered_failure(run, leaf, outcome)
    ):
        return LeafOutcome(
            status=outcome.status,
            summary=f"Original attempt {agent_run_id} ended with status={outcome.status}: {outcome.summary}",
            verdict=None,
            output_sha256=None,
            response_excerpt=None,
            needs_reconciliation=True,
            timeout_reason=outcome.timeout_reason,
        )
    return outcome


def _is_retryable_recovered_failure(run: dict[str, Any], leaf: dict[str, Any], outcome: LeafOutcome) -> bool:
    if outcome.needs_reconciliation or not is_leaf_retry_eligible(run, leaf):
        return False
    if ws_identity.workspace_authorized(run["config"], leaf):
        return outcome.status in ("failed", "timed_out")
    return outcome.status == "failed" and (
        outcome.failure_kind in _agent_receipts.VALIDATION_FAILURE_KINDS or _outcomes.transport_drop(outcome.summary)
        or outcome.failure_diagnostic == {"transport_drop": True}
    )


def _save_leaf_result(ctx: ExecContext, run: dict, node: dict, changes: list[tuple[str, dict]]) -> None:
    """Publish the outcome, reservation removal and overlapping time at one epoch."""
    for event, details in changes:
        if event == "leaf_failed":
            _settlement.warn_external_submission(ctx, run, details)
    run["pending_window_seconds"] = max(run.get("pending_window_seconds", 0.0), node["elapsed_seconds"])
    # A restart after the last promotion must be able to settle without an in-flight entry.
    if not run["in_flight"] and run["status"] in ("needs_reconciliation", external_ops.WAITING):
        run.update(status="running", reconciliation=None, stop_reason=None)
    pending = run.get("pending_measurement")
    if pending and pending["attempt_id"] == node.get("last_run_id"):
        if node["status"] == "completed" and node.get("workspace_receipt"):
            _measurements.close(ctx, run, node["workspace_receipt"], changes)
        elif node["status"] in ("failed", "cancelled"):
            capture_status = (
                "cancelled"
                if node["status"] == "cancelled"
                else ("timed_out" if node.get("timeout_reason") else "failed")
            )
            if not _measurements.close_terminated(ctx, run, capture_status, changes):
                raise ValueError("Original measurement has no completed workspace receipt")
        else:
            raise ValueError("Original measurement has no completed workspace receipt")
    else:
        _store.save_run_state(ctx.run_dir, run, changes=changes, on_event=ctx.on_event)


def _commit_recovered_failed_leaf(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    outcome: LeafOutcome,
) -> None:
    nstate = run["node_states"][leaf["path"]]
    _apply_observed_leaf_result(run, leaf["path"], outcome)
    elapsed = outcome.elapsed_seconds
    if elapsed is None:
        grant = nstate.get("timeout_grant")
        elapsed = (min(current_epoch(ctx.clock), grant["deadline_epoch"]) - grant["booked_epoch"]
                   if grant else float(nstate.get("elapsed_seconds") or 0.0))
    nstate["elapsed_seconds"] = round(max(0.0, float(elapsed)), 4)
    _, last_failed, last_completed, conflict = _current_round_leaf_tail(ctx.run_dir, int(run["round"]), leaf["path"])
    agent_run_id = nstate.get("last_run_id")
    changes = []
    if last_failed and last_failed.get("agent_run_id") == agent_run_id:
        nstate["elapsed_seconds"] = last_failed["elapsed_seconds"]
    if (
        not conflict
        and last_completed is None
        and (last_failed is None or last_failed.get("agent_run_id") != agent_run_id)
    ):
        event_details: dict[str, Any] = {
            "node": leaf["path"],
            "short_node": leaf["short_path"],
            "round": run["round"],
            "agent_run_id": agent_run_id,
            "status": outcome.status,
            "error": outcome.summary,
            "elapsed_seconds": nstate["elapsed_seconds"],
            "reconciled": True,
        }
        if outcome.timeout_reason is not None:
            event_details["timeout_reason"] = outcome.timeout_reason
        if outcome.failure_kind is not None:
            event_details["failure_kind"] = outcome.failure_kind
        changes.append(("leaf_failed", event_details))
    _save_leaf_result(ctx, run, nstate, changes)


def _merge_advisory_blockers(ctx: ExecContext, run: dict[str, Any], leaf: dict[str, Any]) -> None:
    nstate = run["node_states"][leaf["path"]]
    extracted = _feedback.extract_advisory_blockers_for_leaf(ctx.state, run, leaf, nstate)
    if not extracted:
        return
    existing = run.setdefault("advisory_blocker_handoffs", [])
    if not isinstance(existing, list):
        existing = []
        run["advisory_blocker_handoffs"] = existing
    seen_ids = {str(item.get("id")) for item in existing if isinstance(item, dict)}
    for item in extracted:
        if len(existing) >= profiles.MAX_CARRYOVER_BLOCKERS:
            break
        if item["id"] not in seen_ids:
            seen_ids.add(item["id"])
            existing.append(item)


def _build_leaf_completed_event_details(
    run: dict[str, Any],
    leaf: dict[str, Any],
    nstate: dict[str, Any],
    outcome: LeafOutcome,
    *,
    reconciled: bool = False,
) -> dict[str, Any]:
    details: dict[str, Any] = {
        "node": leaf["path"],
        "short_node": leaf["short_path"],
        "round": run["round"],
        "agent_run_id": nstate["last_run_id"],
        "verdict": outcome.verdict,
        "input_digest": nstate["last_input_digest"],
        "output_sha256": outcome.output_sha256,
        "elapsed_seconds": nstate["elapsed_seconds"],
        "resource_meter": _events.leaf_resource_meter(run, leaf["path"]),
    }
    if reconciled:
        details["reconciled"] = True
    return details


def _commit_promoted_leaf(ctx: ExecContext, run: dict, leaf: dict, entry: dict, outcome: LeafOutcome) -> None:
    nstate = run["node_states"][leaf["path"]]
    if "capability" in leaf:
        nstate["tool_attempt"] = entry.copy()
    if outcome.elapsed_seconds is not None:
        nstate["elapsed_seconds"] = round(max(0.0, float(outcome.elapsed_seconds)), 4)
    elif type(nstate.get("elapsed_seconds")) not in (int, float) or float(nstate["elapsed_seconds"]) < 0:
        nstate["elapsed_seconds"] = 0.0
    if run.get("pending_measurement"):
        nstate["elapsed_seconds"] = max(nstate["elapsed_seconds"], run.get("pending_window_seconds", 0.0))
    _apply_observed_leaf_result(run, leaf["path"], outcome)
    _merge_advisory_blockers(ctx, run, leaf)
    details = _build_leaf_completed_event_details(run, leaf, nstate, outcome, reconciled=True)
    _save_leaf_result(ctx, run, nstate, [("leaf_completed", details)])


def _retry_readonly_failures(ctx, run, failed, changes) -> bool:
    """Reopen only known read-only failures within both original deadline clocks."""
    if "owner_clock" in run or (remaining := _tickets.remaining_wall_seconds(run, ctx)) <= 0:
        return False
    plan = []
    for leaf in failed:
        path = leaf["path"]
        node = run["node_states"][path]
        grant = node.get("timeout_grant") or {}
        if not (
            leaf["readonly_safe"] and "capability" not in leaf and node["status"] == "failed"
            and node.get("last_run_id") and not node.get("timeout_reason")
            and grant.get("round") == run["round"]
            and grant.get("deadline", 0) > measure_tick(ctx.clock)
            and grant.get("deadline_epoch", 0) > current_epoch(ctx.clock)
        ):
            return False
        if _agent_receipts.retryable_response(run, leaf, node):
            if remaining < 1.0:
                return False
            retries = sum(event["event"] == _provenance.RESPONSE_RETRY_EVENT
                          and event["details"]["round"] == run["round"] and event["details"]["node"] == path
                          for event in _events._iter_events(ctx.run_dir, expected_epoch=run["fencing_epoch"]))
            if retries >= run["config"]["budget"].get("max_retries", profiles.DEFAULT_MAX_RETRIES):
                return False
            retry = _admission.build_retry_state(run, leaf, node, _retry_attempt_binding(run, node))
            retry["retry_context"]["source"] = _provenance.RESPONSE_RETRY_EVENT
            plan.append((path, _provenance.RESPONSE_RETRY_EVENT, retry))
        elif (not node.get("failure_kind") and node.get("transport_retry_round") != run["round"]
              and (_outcomes.transport_drop(node.get("summary") or "") or node.get("failure_diagnostic") == {"transport_drop": True})):
            plan.append((path, "transport_retry", {"transport_retry_round": run["round"]}))
        else:
            return False
    for path, event, retry in plan:
        node = run["node_states"][path]
        changes.append((event, {"node": path, "round": run["round"], "agent_run_id": node["last_run_id"]}))
        _admission.reset_node_outcome(node, retry_round=run["round"])
        node.update(retry)
    return bool(plan)


def _settle_terminal_leaves(ctx, run, changes, outcomes=None) -> bool:
    states = run["node_states"]
    leaf = kernel.first_failure(run["leaves"], states)
    if leaf is not None:
        failed, _ = kernel.RoundPlan(run["leaves"]).retry_selection(states)
        if not _retry_readonly_failures(ctx, run, failed, changes):
            node = states[leaf["path"]]
            original = (outcomes or {}).get(leaf["path"])
            status = original.status if original else node["status"]
            run["stop_reason"] = f"Leaf {leaf['short_path']} {status}: {node.get('summary') or status}"
            changes.extend(_settle_failure(ctx, run, leaf, (node.get("timeout_reason"), node.get("failure_kind")), "after"))
            return False
    if pending := _pending_after(run):
        changes.extend(_pauses.pause_at_leaf(ctx, run, pending, kind="node_checkpoint", phase="after"))
        return False
    return True


def _settle_failure(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    failure: tuple[str | None, str | None],
    phase: str,
) -> list[tuple[str, dict]]:
    timeout_reason, failure_kind = failure
    if failure_kind in _provenance.FALLBACK_DECISION_KINDS:
        kind = failure_kind
    elif timeout_reason == "wall_timeout":
        kind = "budget_exhausted"
    else:
        run.update(status="failed", finished_at=now())
        return []
    run["finished_at"] = None
    return _pauses.pause_at_leaf(ctx, run, leaf, kind=kind, phase=phase)


def refresh_tool_attempts(state, run, *, cancel=False):
    """Read the original provider handles outside the coordinator lock."""
    tools = {leaf["path"]: leaf for leaf in run["leaves"] if "capability" in leaf}
    return {entry["agent_run_id"]: tool_nodes.reconcile(state, run, tools[entry["node"]], entry,
                                                       refresh=True, cancel=cancel)
            for entry in _store.active_in_flight_list(run) if entry["node"] in tools}


def refresh_workspace_attempts(
    state: State, run: dict[str, Any], *, cancel: bool = False, measurement_provider: MeasurementProvider | None = None,
) -> dict[str, LeafOutcome]:
    """Verify termination and scratch cleanup for in-flight workspace writers outside the coordinator lock."""
    if not cancel:
        return {}
    cfg = run.get("config") or {}
    writers = {
        leaf["path"]: leaf for leaf in (run.get("leaves") or ()) if ws_identity.workspace_authorized(cfg, leaf)
    }
    observed: dict[str, LeafOutcome] = {}
    for entry in _store.active_in_flight_list(run):
        if entry.get("node") not in writers:
            continue
        if (wait_out := _external_wait.reconcile_external_wait(state, run, entry, cancel=cancel)) is not None:
            observed[str(entry["agent_run_id"])] = wait_out
            continue
        ok, detail = ws_recovery.reconcile_stopped_writer(state, run, entry)
        observed[str(entry["agent_run_id"])] = LeafOutcome(
            status="cancelled" if ok else "lost_parent", summary=detail, needs_reconciliation=not ok, error=None if ok else detail,
        )
    run_id = str(run.get("run_id") or "")
    if run_id:
        acc_ok, acc_detail = ws_recovery.reconcile_run_acceptance_artifacts(state.root / "autopilot" / "runs" / run_id)
        if not acc_ok:
            observed["__acceptance_cleanup__"] = LeafOutcome(
                status="lost_parent", summary=acc_detail, needs_reconciliation=True, error=acc_detail,
            )
    if pending := run.get("pending_measurement"):
        attempt = pending["attempt_id"]
        local_cleanup = bool(attempt in observed and not observed[attempt].needs_reconciliation
                             and "__acceptance_cleanup__" not in observed)
        ctx = ExecContext(state, _store.run_dir(state, run_id), measurement_provider=measurement_provider)
        try:
            _measurements.stop(ctx, run, local_cleanup=local_cleanup)
            if not local_cleanup:
                raise ValueError("Workspace or verifier cleanup is unconfirmed")
        except (AttributeError, KeyError, TypeError, ValueError, OSError, RuntimeError) as error:
            observed[attempt] = _needs_capture_reconcile_outcome(f"Measurement STOP requires reconciliation: {error}")
    return observed


def _charge_window(run, elapsed=0.0, *, mark_charged: str | None = None):
    """Count overlapping live or recovered work once, retaining the longest observation."""
    seconds = max(elapsed, run.pop("pending_window_seconds", 0.0))
    profiles.charge_writer_window(run, seconds)
    run["execution_elapsed_seconds"] = round(run.get("execution_elapsed_seconds", 0.0) + seconds, 4)
    if mark_charged is not None:
        run["node_states"][mark_charged]["elapsed_charged"] = True


def settle_grader_locked(ctx: ExecContext, run: dict, *, window: _ComparisonWindow | None = None) -> bool:
    """Only a normally settled, unfenced comparison returns unused time to the run."""
    pending = run.get("pending_counterfactual")
    if not pending:
        return True
    confirmed = window is not None and not window.active
    if confirmed and window is not None and run["fencing_epoch"] == window.epoch:
        run.pop("pending_window_seconds", None)
    _charge_window(run, window.elapsed() if window else 0.0)
    output = pending.get("output")
    if not confirmed and output and not ws_recovery.grader_cleanup_confirmed(Path(output)):
        reason = "Original counterfactual grader subtree cleanup is unconfirmed"
        _settlement.record_reconciliation(ctx, run, pending["request"]["leaf"], reason)
        return False
    del run["pending_counterfactual"]
    if run["status"] == "needs_reconciliation":
        run.update(status="running", reconciliation=None, stop_reason=None)
    _store.save_run_state(ctx.run_dir, run)
    return True


def _apply_reconciled_outcome(ctx, run, leaf, entry, outcome) -> None:
    if outcome.status in ("unsent", "confirmed_absent") and "owner_clock" not in run:
        node = run["node_states"][leaf["path"]]
        _admission.reset_node_outcome(node, retry_round=run["round"])
        node.pop("tool_attempt", None)
        if outcome.status == "confirmed_absent":
            node["before_approved_round"] = 0
    elif outcome.status == external_ops.EXTERNAL_WAIT_RESOLVED and outcome.external_wait_resolved is not None:
        _external_wait.apply_external_resume(run, leaf["path"], entry, outcome.external_wait_resolved)
    elif outcome.status == "succeeded":
        _commit_promoted_leaf(ctx, run, leaf, entry, outcome)
    elif (
        tool_nodes.detached(run, leaf["path"])
        or _is_retryable_recovered_failure(run, leaf, outcome)
        or (run.get("pending_measurement") and outcome.status in ("failed", "timed_out"))
    ):
        _commit_recovered_failed_leaf(ctx, run, leaf, outcome)
    else:
        _apply_observed_leaf_result(run, leaf["path"], outcome)


def reconcile_in_flight_locked(ctx: ExecContext, run: dict[str, Any], observed=None) -> bool:
    """Reconcile pre-dispatched in-flight attempts after a lost parent without re-dispatching."""
    entries = _store.active_in_flight_list(run)
    if not entries:
        return True
    for item in run.get("prepared_reservation", {}).get("attempts", ()):
        _dispatch._require_unsent_attempt(ctx.state, item)
    leaves_by_path = {item["path"]: item for item in run["leaves"]}
    remaining_entries: list[dict[str, Any]] = []
    first_unreconciled: tuple[str, LeafOutcome] | None = None
    for index, entry in enumerate(entries):
        leaf = leaves_by_path.get(str(entry.get("node") or ""))
        if leaf is None:
            run["status"] = "needs_reconciliation"
            run["stop_reason"] = "In-flight record references an unknown workflow node"
            _store.save_run_state(ctx.run_dir, run)
            return False
        raw_out = (observed or {}).get(entry["agent_run_id"]) or _inspect_reconcile_entry(ctx, run, entry, leaf)
        _, outcome = _external_wait.commit_external_wait_locked(ctx, run, leaf, entry, raw_out)
        if outcome.status == "abandoned":
            _apply_observed_leaf_result(run, leaf["path"], replace(outcome, status="cancelled"))
            _charge_window(run)
            run["reconciliation"] = None
            _progression.finalize_stopped(ctx.run_dir, run, outcome.summary, on_event=ctx.on_event)
            return False
        if outcome.needs_reconciliation:
            remaining_entries.append(entry)
            first_unreconciled = first_unreconciled or (leaf["path"], outcome)
        else:
            # Keep both unresolved siblings and those we have not inspected yet.
            _store.set_in_flight_leaves(run, remaining_entries + entries[index + 1:])
            pending = run.get("pending_measurement")
            try:
                _apply_reconciled_outcome(ctx, run, leaf, entry, outcome)
            except (OSError, ValueError) as error:
                if not pending or isinstance(error, _records.StaleEpochError):
                    raise
                _, latest = _store.load_run_state(ctx.state, run["run_id"])
                if latest.get("pending_measurement") != pending:
                    raise
                _settlement.record_reconciliation(ctx, latest, leaf["path"], str(error))
                return False
    if not first_unreconciled or (not run.get("pending_measurement") and first_unreconciled[1].status != external_ops.WAITING
                                  and not tool_nodes.detached(run, first_unreconciled[0])):
        _charge_window(run, mark_charged=(first_unreconciled or (None,))[0])
    if first_unreconciled is not None:
        _settlement.record_reconciliation(ctx, run, first_unreconciled[0], first_unreconciled[1].summary, first_unreconciled[1].status)
        return False
    return _finish_settled_locked(ctx, run, _store.read_stop_reason(ctx.run_dir, run))


def commit_single_leaf_in_batch_locked(
    ctx: ExecContext,
    run: dict[str, Any],
    ticket: DispatchTicket,
    outcome: LeafOutcome,
    leaf_elapsed: float,
) -> LeafOutcome:
    """Atomically commit one finished leaf under the coordinator lock while siblings may still run."""
    leaf = ticket.leaf
    nstate = run["node_states"][leaf["path"]]
    if "capability" in leaf:
        nstate["tool_attempt"] = {"round": ticket.round_num, "input_dir": str(ticket.input_dir), "input_digest": ticket.input_digest,
                                 "agent_run_id": ticket.agent_run_id}
    nstate["elapsed_seconds"] = round(max(0.0, leaf_elapsed), 4)
    if outcome.external_wait_seconds > 0:
        run["external_wait_seconds"] = round(
            float(run.get("external_wait_seconds") or 0.0) + outcome.external_wait_seconds, 4,
        )
    in_flight = _store.active_in_flight_list(run)
    entry = next((item for item in in_flight if item.get("node") == leaf["path"]), None)
    recorded, outcome = _external_wait.commit_external_wait_locked(ctx, run, leaf, entry, outcome)
    if recorded:
        return outcome
    if entry is not None:
        outcome = _require_workspace_capture(ctx, run, leaf, entry, outcome)
    if outcome.needs_reconciliation:
        nstate["timeout_reason"] = outcome.timeout_reason
        if outcome.workspace_receipt is not None:
            nstate.update(workspace_receipt=outcome.workspace_receipt, workspace_artifact=outcome.workspace_artifact)
        if run.get("pending_measurement"):
            profiles.charge_writer_window(run, run.get("pending_window_seconds", leaf_elapsed), close=False)
        _store.save_run_state(ctx.run_dir, run)
        return outcome
    remaining_in_flight = [item for item in in_flight if item.get("node") != leaf["path"]]
    _store.set_in_flight_leaves(run, remaining_in_flight)
    if outcome.status == "succeeded":
        _apply_observed_leaf_result(run, leaf["path"], outcome)
        _merge_advisory_blockers(ctx, run, leaf)
        change = ("leaf_completed", _build_leaf_completed_event_details(run, leaf, nstate, outcome))
    else:
        if entry is not None and "round_start_head" in entry:
            nstate["last_round_start_head"] = entry["round_start_head"]
        _apply_observed_leaf_result(run, leaf["path"], outcome)
        event_details: dict[str, Any] = {
            "node": leaf["path"],
            "short_node": leaf["short_path"],
            "round": run["round"],
            "agent_run_id": nstate["last_run_id"],
            "status": outcome.status,
            "error": outcome.summary,
            "elapsed_seconds": nstate["elapsed_seconds"],
        }
        if outcome.timeout_reason is not None:
            event_details["timeout_reason"] = outcome.timeout_reason
        if outcome.failure_kind is not None:
            event_details["failure_kind"] = outcome.failure_kind
        if outcome.launched is False:
            event_details["launched"] = False
        change = ("leaf_failed", event_details)
    _save_leaf_result(ctx, run, nstate, [change])
    return outcome


def _reset_aborted_siblings_for_reconciliation(
    run: dict[str, Any],
    tickets: list[DispatchTicket],
    outcomes: dict[str, LeafOutcome],
) -> None:
    """Restore healthy batch_abort-cancelled siblings to pending so recovery never bricks the DAG."""
    for ticket in tickets:
        outcome = outcomes[ticket.leaf["path"]]
        if outcome.status == "cancelled" and not outcome.needs_reconciliation and "capability" not in ticket.leaf:
            _admission.reset_node_outcome(run["node_states"][ticket.leaf["path"]], retry_round=run["round"])


@dataclass(frozen=True)
class _BackfillRejection:
    """Pre-dispatch rejection encountered while sibling leaves in the window are still in flight."""

    leaf: dict[str, Any] | None
    status: str
    error: str
    timeout_reason: str | None = None
    flow_map_block: dict[str, Any] | None = None
    headroom: _control_flow.InsufficientHeadroom | None = None
    remaining_wall_seconds: float | None = None


def _flow_map_block_record(error: BaseException) -> dict[str, Any] | None:
    if not isinstance(error, flow_map.FlowMapBlocked):
        return None
    raw_reason = getattr(error, "reason", None)
    reason = str(raw_reason) if isinstance(raw_reason, str) and raw_reason else str(error)
    producer = dict(error.producer) if isinstance(error.producer, dict) else None
    return {"reason": reason, "producer": producer}


@dataclass(frozen=True)
class _WindowResult:
    """Settled tickets, outcomes, active-span wall clock, and any backfill rejection for one window."""

    tickets: list[DispatchTicket]
    outcomes: dict[str, LeafOutcome]
    elapsed_seconds: float
    backfill_rejection: _BackfillRejection | None = None


_LEAF_REJECTIONS = (
    FlowMapBlockError,
    PromptCapacityError,
    LeafAdmissionRejectionError,
    _control_flow.InsufficientHeadroom,
    _control_flow.WallBudgetExhausted,
)


def _admission_rejection(candidates: list[dict[str, Any]], error: ValueError) -> _BackfillRejection | None:
    by_path = {item["path"]: item for item in candidates}
    if isinstance(error, _control_flow.InsufficientHeadroom):
        leaf_path = error.leaf.get("path") if isinstance(error.leaf, dict) else None
        leaf = by_path.get(leaf_path) if isinstance(leaf_path, str) else None
        if leaf is None:
            return None
        return _BackfillRejection(leaf, "budget_exhausted", str(error), headroom=error)
    if isinstance(error, _control_flow.WallBudgetExhausted):
        leaf_path = error.leaf.get("path") if isinstance(error.leaf, dict) else None
        if leaf_path is not None:
            leaf = by_path.get(leaf_path)
            if leaf is None:
                return None
            return _BackfillRejection(
                leaf, "budget_exhausted", str(error), timeout_reason="wall_timeout",
                remaining_wall_seconds=error.remaining_wall_seconds,
            )
        return _BackfillRejection(
            None, "budget_exhausted", str(error), timeout_reason="wall_timeout",
            remaining_wall_seconds=error.remaining_wall_seconds,
        )
    leaf_path = getattr(error, "leaf_path", None)
    if not isinstance(leaf_path, str) or leaf_path not in by_path:
        return None
    return _BackfillRejection(
        leaf=by_path[leaf_path],
        status="failed",
        error=str(error),
        flow_map_block=_flow_map_block_record(error),
    )


def _record_pre_dispatch_failure_locked(
    ctx: ExecContext,
    run: dict[str, Any],
    rejection: _BackfillRejection,
) -> dict[str, Any]:
    if rejection.headroom:
        return _pauses.pause_for_headroom(ctx, run, rejection.headroom)
    err = rejection.error[:MAX_SUMMARY_CHARS]
    leaf = rejection.leaf
    if leaf is None:
        return _pauses.pause_for_batch_wall_timeout(
            ctx, run, err, remaining_wall_seconds=rejection.remaining_wall_seconds,
        )
    if rejection.status == "needs_reconciliation":
        return _settlement.record_reconciliation(ctx, run, leaf["path"], err)
    nstate = run["node_states"][leaf["path"]]
    nstate["status"] = "failed"
    nstate["summary"] = err
    nstate["timeout_reason"] = rejection.timeout_reason
    if rejection.flow_map_block is not None:
        nstate["flow_map_block"] = dict(rejection.flow_map_block)
    run["stop_reason"] = f"Leaf {leaf['short_path']} {rejection.status}: {err}"
    event_details: dict[str, Any] = {
        "node": leaf["path"], "short_node": leaf["short_path"], "round": run["round"],
        "status": rejection.status, "error": err,
    }
    if rejection.timeout_reason is not None:
        event_details["timeout_reason"] = rejection.timeout_reason
    if rejection.flow_map_block is not None:
        event_details["flow_map_block"] = dict(rejection.flow_map_block)
    changes = [("leaf_failed", event_details)]
    changes.extend(_settle_failure(ctx, run, leaf, (rejection.timeout_reason, None), "before"))
    return _store.save_run_state(ctx.run_dir, run, changes=changes, on_event=ctx.on_event)


def _expire_run_if_due_locked(ctx: ExecContext, run: dict[str, Any]) -> bool:
    if run["status"] == "expired":
        _store.save_run_state(ctx.run_dir, run)
        return True
    return (
        run.get("pending_decision") is not None
        and _checkpoints.expire_if_past_deadline(ctx.run_dir, run, ctx.clock, on_event=ctx.on_event) is not None
    )


def _finish_settled_locked(ctx, run, stop_reason, window=None, *, unresolved=False):
    """Live and recovered windows follow the same STOP, failure and checkpoint order."""
    run["reconciliation"] = None
    if stop_reason is not None:
        _progression.finalize_stopped(ctx.run_dir, run, stop_reason, on_event=ctx.on_event)
        return False
    _store.set_in_flight_leaves(run, [])
    if _expire_run_if_due_locked(ctx, run):
        return False
    if _settlement.diagnostic_exit(ctx, run):
        return False
    if window and window.backfill_rejection:
        _record_pre_dispatch_failure_locked(ctx, run, window.backfill_rejection)
        return False
    run.update(status="running", stop_reason=None)
    changes = []
    advance = _settle_terminal_leaves(ctx, run, changes, window.outcomes if window else None)
    _checkpoints.sync_cursor(run)
    if advance and unresolved:
        run.update(status="failed", stop_reason="Autopilot DAG reached a state with no runnable leaves", finished_at=now())
        advance = False
    _store.save_run_state(ctx.run_dir, run, changes=changes, on_event=ctx.on_event)
    return advance


def _finalize_window_locked(
    ctx: ExecContext, run: dict[str, Any], window: _WindowResult, *, unresolved: bool,
) -> bool:
    """Finalize run state transitions deterministically after all leaves in a window settle."""
    stop_reason = _store.read_stop_reason(ctx.run_dir, run)
    first_reconcile = next(((t, window.outcomes[t.leaf["path"]]) for t in window.tickets
                            if window.outcomes[t.leaf["path"]].needs_reconciliation), None)
    if first_reconcile and run.get("pending_measurement"):
        run["pending_window_seconds"] = max(window.elapsed_seconds, run.get("pending_window_seconds", 0.0))
        profiles.charge_writer_window(run, run["pending_window_seconds"], close=False)
    elif not first_reconcile or first_reconcile[1].status != external_ops.WAITING:
        _charge_window(run, window.elapsed_seconds, mark_charged=first_reconcile[0].leaf["path"] if first_reconcile else None)
    if first_reconcile is not None:
        if stop_reason is None:
            _reset_aborted_siblings_for_reconciliation(run, window.tickets, window.outcomes)
        _settlement.record_reconciliation(ctx, run, first_reconcile[0].leaf["path"], first_reconcile[1].summary, first_reconcile[1].status)
        return False
    return _finish_settled_locked(ctx, run, stop_reason, window, unresolved=unresolved)


def _pending_after(run):
    return next((leaf for leaf in run["leaves"] if _checkpoints.needs_after_checkpoint(run, leaf["path"])), None)


def _needs_workspace_handoff(config, leaf):
    return "capability" not in leaf and not leaf["readonly_safe"] and not is_search_reader(leaf) and not ws_identity.workspace_authorized(config, leaf)


def _before_gate(run, leaf, originals):
    node = run["node_states"][leaf["path"]]
    if _needs_workspace_handoff(run["config"], leaf):
        return leaf, "workspace_handoff_required"
    if _checkpoints.external_action(run, leaf) and node["before_approved_round"] < run["round"]:
        return leaf, "external_action"
    if _checkpoints.needs_before_checkpoint(run, leaf, node):
        return leaf, "node_checkpoint"
    # Preserve the tool-free blind proposal, but gate workspace readers on their downstream writer.
    if (leaf["readonly_safe"] or is_search_reader(leaf)) and "workspace" in leaf["permissions"]["read"]:
        writers = [path for path, writer in originals.items()
                   if _needs_workspace_handoff(run["config"], writer) and run["node_states"][path]["status"] != "completed"]
        if writers:
            downstream = kernel.RoundPlan(run["leaves"]).affected(leaf["path"])
            for path in writers:
                if path in downstream:
                    return originals[path], "workspace_handoff_required"
    return leaf, None


def _gated_batch(ctx, run, ready, *, publish_gate, active_paths=()):
    batch = []
    originals = {leaf["path"]: leaf for leaf in run["leaves"]}
    def exclusive(leaf):
        return (leaf.get("required_host_check") == _counterfactual.CHECK
                or tool_nodes.detached(run, leaf["path"]) or ws_identity.workspace_authorized(run["config"], leaf))
    if any(path in originals and exclusive(originals[path]) for path in active_paths):
        return []
    for leaf, _ in ready:
        target, gate = _before_gate(run, leaf, originals)
        if gate:
            if not batch and publish_gate:
                changes = _pauses.pause_at_leaf(ctx, run, target, kind=gate, phase="before")
                _store.save_run_state(ctx.run_dir, run, changes=changes, on_event=ctx.on_event)
            break
        alone = exclusive(leaf)
        if alone and (batch or active_paths):
            break
        batch.append(leaf)
        if alone:
            break
    return batch


def _expected_trial_head(run: dict, writer: str) -> str | None:
    origin = run["node_states"][writer].get("workspace_round") or {}
    if origin.get("round") == run["round"] and origin.get("interrupted_head"):
        return origin["interrupted_head"]
    return run.get("working_incumbent_head")


def _head_mismatch_message(run_id: str, reason: str, expected_head: str | None = None) -> str:
    run_id_q = shlex.quote(run_id)
    detail = reason
    if expected_head and expected_head not in detail:
        detail = f"{detail} (expected {expected_head})"
    return (
        f"{detail}. Preserve the worktree and original attempt. "
        f"Run `ergora session next {run_id_q} --json` to inspect run state, "
        "and verify the expected commit above before continuing. Do not reset HEAD or relaunch."
    )


def _prepare_batch_locked(
    ctx,
    run,
    batch,
    window_started,
    *,
    workspace_snapshot: tuple[dict[str, Any], str | None] | None = None,
):
    if not batch:
        return [], None
    if (slots := trial_slots(run)) and batch[0]["path"] == slots.writer:
        expected_trial = _expected_trial_head(run, slots.writer)
        if workspace_snapshot is None or workspace_snapshot[1] != expected_trial:
            return [], _BackfillRejection(
                batch[0],
                "needs_reconciliation",
                _head_mismatch_message(
                    str(run.get("run_id") or "RUN_ID"),
                    "Workspace HEAD differs from the working incumbent",
                    expected_head=expected_trial,
                ),
            )
    if ((paused_head := _external_wait.expected_paused_head(run, batch[0]["path"])) is not None
            and (workspace_snapshot is None or workspace_snapshot[1] != paused_head)):
        return [], _BackfillRejection(
            batch[0],
            "needs_reconciliation",
            _head_mismatch_message(
                str(run.get("run_id") or "RUN_ID"),
                "Workspace HEAD differs from the expected paused commit",
                expected_head=paused_head,
            ),
        )
    dispatch_ctx = replace(ctx, workspace_snapshot=workspace_snapshot) if workspace_snapshot is not None else ctx
    try:
        tickets = _dispatch.prepare_tickets_locked(
            dispatch_ctx, run, batch, verify_leaves=verify_dispatch_leaves, window_started=window_started,
        )
    except _LEAF_REJECTIONS as error:
        rejection = _admission_rejection(batch, error)
        if rejection is None:
            raise
        return [], rejection
    if tickets is None:
        return [], _BackfillRejection(
            batch[0] if len(batch) == 1 else None,
            "budget_exhausted",
            "Autopilot execution wall_seconds budget exhausted",
            timeout_reason="wall_timeout",
        )
    return tickets, None


def _advance_round_boundary(ctx, run, *, preverified_captures=None):
    while run["status"] == "running":
        if terminal := _settlement.diagnostic_exit(ctx, run):
            return terminal
        changes = []
        if not _settle_terminal_leaves(ctx, run, changes) or changes:
            return _store.save_run_state(ctx.run_dir, run, changes=changes, on_event=ctx.on_event)
        if transition := _settlement.sprint_boundary(ctx, run):
            run = transition
            preverified_captures = None
            continue
        if terminal := _settlement.triage_short_circuit(ctx, run, preverified_captures=preverified_captures):
            return terminal
        cursor = _checkpoints.sync_cursor(run)
        if cursor >= len(run["leaves"]):
            run = _settlement.finish_round_or_loop(ctx, run, preverified_captures=preverified_captures)
            preverified_captures = None
            continue
        break
    return run


def _needs_round_preverify(run: dict[str, Any]) -> bool:
    if run["status"] != "running":
        return False
    cursor = _checkpoints.sync_cursor(run)
    return cursor >= len(run["leaves"]) or _completion.triage_ready(run)


def _publish_pending_retry_event_locked(ctx: ExecContext, run: dict[str, Any]) -> None:
    pending = run.get("pending_retry_event")
    if not isinstance(pending, dict):
        return
    retry_id = str(pending.get("retry_id") or "")
    details = pending.get("details")
    if retry_id and isinstance(details, dict):
        _events.append_retry_event(
            ctx.run_dir,
            details,
            retry_id=retry_id,
            on_event=ctx.on_event,
        )
    run.pop("pending_retry_event", None)
    _store.save_run_state(ctx.run_dir, run)


def _reconcile_entry_state_key(
    ctx: ExecContext, run: dict[str, Any], leaf: dict[str, Any], entry: dict[str, Any],
) -> str | None:
    agent_run_id = str(entry.get("agent_run_id") or "")
    if not agent_run_id:
        return None
    runs_dir = ctx.state.root / "runs"
    native_paths = run_records.attempt_artifact_paths(ctx.state, agent_run_id)
    run_tree = _preverify._tree_generations(runs_dir / agent_run_id)
    input_gens = _preverify._prepared_input_generations(runs_dir, agent_run_id, entry.get("input_dir"))
    protocol_tree = _preverify._tree_generations(runs_dir / f"{agent_run_id}.protocol")
    if run_tree is None or input_gens is None or protocol_tree is None:
        return None
    ws_part: dict[str, Any] | None = None
    if ws_identity.workspace_authorized(run["config"], leaf):
        capture_key = _preverify.entry_capture_key(ctx.run_dir, entry)
        repo_gens = _preverify._tree_generations(ctx.run_dir / "artifacts" / "workspace-repo")
        if capture_key is None or repo_gens is None:
            return None
        ws_part = {
            "capture_key": capture_key,
            "repo_gens": repo_gens,
        }
    return canonical_sha256({
        "agent_run_id": agent_run_id,
        "input_digest": entry.get("input_digest"),
        "round": entry.get("round"),
        "used_custom_runner": entry.get("used_custom_runner"),
        "stop_reason": _store.read_stop_reason(ctx.run_dir, run),
        "native_exists": agent_sources.run_id_exists(ctx.state, agent_run_id),
        "native_row": _preverify._native_agent_row_generation(ctx, run["project"], agent_run_id),
        "native_artifacts": {p.name: _preverify._file_generation(p) for p in native_paths},
        "native_run_tree": run_tree,
        "native_input_gens": input_gens,
        "native_protocol_tree": protocol_tree,
        "workspace": ws_part,
        "external_op": external_ops.operation_state_key(ctx.state, run["run_id"], agent_run_id),
    })


def _preverify_reconcile_entries_unlocked(
    ctx: ExecContext,
    run: dict[str, Any],
    existing_observed: dict[str, LeafOutcome] | None,
) -> dict[str, tuple[str | None, LeafOutcome]]:
    """Inspect in-flight native/workspace reconciliation evidence OUTSIDE the coordinator lock."""
    leaves_by_path = {item["path"]: item for item in run["leaves"]}
    pre: dict[str, tuple[str | None, LeafOutcome]] = {}
    for entry in _store.active_in_flight_list(run):
        aid = str(entry.get("agent_run_id") or "")
        if not aid or (existing_observed and aid in existing_observed):
            continue
        leaf = leaves_by_path.get(str(entry.get("node") or ""))
        if leaf is None:
            continue
        key = _reconcile_entry_state_key(ctx, run, leaf, entry)
        outcome = _inspect_reconcile_entry(ctx, run, entry, leaf)
        pre[aid] = (key, outcome)
    return pre


def _match_preverified_reconcile_locked(
    ctx: ExecContext,
    run: dict[str, Any],
    existing_observed: dict[str, LeafOutcome] | None,
    pre_reconciled: dict[str, tuple[str | None, LeafOutcome]] | None,
) -> dict[str, LeafOutcome] | None:
    """Validate preverified reconcile outcomes under the coordinator lock; return None when unlocked re-inspection is needed."""
    merged: dict[str, LeafOutcome] = dict(existing_observed or {})
    leaves_by_path = {item["path"]: item for item in run["leaves"]}
    for entry in _store.active_in_flight_list(run):
        aid = str(entry.get("agent_run_id") or "")
        if not aid or aid in merged:
            continue
        leaf = leaves_by_path.get(str(entry.get("node") or ""))
        if leaf is None:
            continue
        if pre_reconciled is None or aid not in pre_reconciled:
            return None
        key, outcome = pre_reconciled[aid]
        cur_key = _reconcile_entry_state_key(ctx, run, leaf, entry)
        if key is None or cur_key is None:
            # Never fall back to bulk inspection under the coordinator lock or spin forever on unreadable/symlinked trees.
            if outcome.needs_reconciliation:
                merged[aid] = outcome
            else:
                merged[aid] = LeafOutcome(
                    status="unknown",
                    summary=f"Reconciliation artifacts for {aid} are unreadable or symlinked",
                    verdict=None,
                    output_sha256=None,
                    response_excerpt=None,
                    needs_reconciliation=True,
                    error="indeterminate reconciliation artifact tree",
                )
            continue
        if key != cur_key:
            return None
        merged[aid] = outcome
    return merged


def _reconcile_step_locked(
    ctx: ExecContext,
    run: dict[str, Any],
    observed: dict[str, LeafOutcome] | None,
    pre_reconciled: dict[str, tuple[str | None, LeafOutcome]] | None,
) -> tuple[str, dict[str, Any] | None]:
    """Handle active in-flight reconciliation under the coordinator lock; return ('done'|'reconcile_unlocked'|'return_latest', snapshot)."""
    if run["status"] in TERMINAL_STATUSES:
        return "done", None
    if not settle_grader_locked(ctx, run):
        return "return_latest", None
    if not _store.active_in_flight_list(run):
        if "pending_window_seconds" in run:
            _charge_window(run)
            _store.save_run_state(ctx.run_dir, run)
        return "done", None
    merged_observed = _match_preverified_reconcile_locked(ctx, run, observed, pre_reconciled)
    if merged_observed is None:
        return "reconcile_unlocked", dict(run)
    if not reconcile_in_flight_locked(ctx, run, merged_observed):
        return "return_latest", None
    return "done", None


def _open_round(
    ctx: ExecContext,
    run_id: str,
    observed=None,
    *,
    expected_epoch: int | None = None,
) -> dict[str, Any]:
    """Reconcile original attempts and handle committed boundaries before opening a frame."""
    preverified: dict[str, Any] | None = None
    verified_key = None
    pre_reconciled: dict[str, tuple[str | None, LeafOutcome]] | None = None
    for _attempt in range(8):
        with _store.state_lock(ctx.run_dir):
            _, run = _store.load_run_state(ctx.state, run_id)
            if expected_epoch is not None and int(run["fencing_epoch"]) != expected_epoch:
                raise AutopilotConflictError(
                    f"Autopilot run {run_id} state changed concurrently "
                    f"(expected fencing_epoch={expected_epoch}, actual={run['fencing_epoch']})"
                )
            _publish_pending_retry_event_locked(ctx, run)
            if (expired := _checkpoints.expire_if_past_deadline(ctx.run_dir, run, ctx.clock, on_event=ctx.on_event)) is not None:
                return expired
            rec_state, reconcile_snapshot = _reconcile_step_locked(ctx, run, observed, pre_reconciled)
            if rec_state == "return_latest":
                _, latest = _store.load_run_state(ctx.state, run_id)
                return latest
            if rec_state == "done":
                observed = None
                pre_reconciled = None
                stop_reason = _store.read_stop_reason(ctx.run_dir, run)
                if stop_reason is not None and run["status"] not in TERMINAL_STATUSES:
                    return _progression.finalize_stopped(ctx.run_dir, run, stop_reason, on_event=ctx.on_event)
                if not _needs_round_preverify(run) or (verified_key is not None and verified_key == _preverify.round_state_key(ctx, run)):
                    try:
                        return _advance_round_boundary(ctx, run, preverified_captures=preverified)
                    except _preverify.PreverifyStaleError:
                        pass
        if reconcile_snapshot is not None:
            pre_reconciled = _preverify_reconcile_entries_unlocked(ctx, reconcile_snapshot, observed)
            continue
        # Automatic acceptance can finish here, before drive_run's next dispatch check.
        # Reopen discarded reviews as well as current receipts outside the coordinator lock.
        preverified = _preverify.preverify_round_workspace_evidence(ctx, run, run["leaves"])
        verified_key = _preverify.round_state_key(ctx, run)
        try:
            _verify_resume(ctx, run, False)
        except _records.StaleEpochError:
            preverified = verified_key = None
    raise AutopilotConflictError(f"Autopilot run {run_id} state changed repeatedly while opening round")


def _isolated_failure(run: dict, path: str, outcome: LeafOutcome) -> bool:
    if (outcome.status not in ("failed", "timed_out") or outcome.needs_reconciliation
            or outcome.timeout_reason == "wall_timeout" or outcome.failure_kind in _provenance.FALLBACK_DECISION_KINDS):
        return False
    if all(leaf["readonly_safe"] and leaf["role"] == "reviewer" and not leaf["depends_on"] for leaf in run["leaves"]):
        return True
    if (outcome.failure_kind not in _agent_receipts.FORMAT_FAILURE_KINDS or "owner_clock" in run
            or not run["config"]["budget"].get("max_retries", profiles.DEFAULT_MAX_RETRIES)):
        return False
    # A cancelled sibling would prevent repair. Drain only reserved readers.
    # The committed failure blocks new reservations until window settlement.
    leaves = {leaf["path"]: leaf for leaf in run["leaves"]}
    return (_agent_receipts.retryable_response(run, leaves[path], run["node_states"][path])
            and all(is_readonly_agent(leaves[item["node"]]) for item in _store.active_in_flight_list(run)))


def _commit_effects(ctx, run, path, outcome):
    if outcome.status != "succeeded" or outcome.needs_reconciliation:
        if _isolated_failure(run, path, outcome):
            return kernel.NodeEffects(blocked=[path])
        return kernel.NodeEffects(blocked=[path], control=kernel.RoundControl("failed", outcome.summary, path))
    if _settlement.should_pause_after_leaf(ctx, run, path):
        return kernel.NodeEffects(control=kernel.RoundControl("paused"))
    return kernel.NodeEffects({path: {}})


class _ComparisonWindow:
    """The host grader is exclusive with all leaves and owns one nonrenewable wall grant."""

    def __init__(self, ctx: ExecContext, snapshot: dict, *, on_reserved: Any = None):
        self.ctx = ctx
        self.run_id = snapshot["run_id"]
        self.epoch = snapshot["fencing_epoch"]
        self.started = measure_tick(ctx.clock)
        self.grant_end = self.started
        self.active = False
        self.reserved = False
        self._on_reserved = on_reserved

    def elapsed(self) -> float:
        return max(0.0, measure_tick(self.ctx.clock) - self.started)

    def _current_locked(self) -> dict:
        _, run = _store.load_run_state(self.ctx.state, self.run_id)
        if (self.epoch != run["fencing_epoch"] or run["status"] != "running"
                or _store.read_stop_reason(self.ctx.run_dir, run) is not None):
            raise ValueError("Counterfactual authorization changed before dispatch")
        return run

    def _save_locked(self, run):
        _store.save_run_state(self.ctx.run_dir, run)
        self.epoch = run["fencing_epoch"]

    def reserve(self, request, seconds, runner):
        with _store.state_lock(self.ctx.run_dir):
            run = self._current_locked()
            if seconds > _tickets.remaining_wall_seconds(run, self.ctx, self.started):
                raise ValueError("Insufficient remaining time for the counterfactual comparison")
            self.grant_end = measure_tick(self.ctx.clock) + seconds
            deadline = min(runner.deadline, time.monotonic() + seconds)
            run["pending_window_seconds"] = self.grant_end - self.started
            run["pending_counterfactual"] = {"request": request, "wall_seconds": seconds}
            self._save_locked(run)
            self.reserved = True
            if self._on_reserved is not None:
                self._on_reserved()
        return replace(runner, deadline=deadline, process_scope=self._process)

    @contextmanager
    def _process(self, output: Path):
        # Persist the exact slot before the subreaper is allowed to launch the payload.
        with _store.state_lock(self.ctx.run_dir):
            run = self._current_locked()
            left = min(self.grant_end - measure_tick(self.ctx.clock),
                       _tickets.remaining_wall_seconds(run, self.ctx, self.started))
            deadline = time.monotonic() + left
            run["pending_counterfactual"]["output"] = str(output.absolute())
            self._save_locked(run)
        self.active = True
        yield deadline
        # Exceptions from the process owner leave the original slot pending for recovery.
        self.active = False


def _merge_intervals(intervals: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    ordered = sorted((s, e) for s, e in intervals if e > s)
    if not ordered:
        return []
    merged: list[tuple[float, float]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def _subtract_intervals(
    base: Sequence[tuple[float, float]],
    subtract: Sequence[tuple[float, float]],
) -> list[tuple[float, float]]:
    cuts = _merge_intervals(subtract)
    result: list[tuple[float, float]] = []
    for start, end in _merge_intervals(base):
        cursor = start
        for cut_start, cut_end in cuts:
            if cut_end <= cursor:
                continue
            if cut_start >= end:
                break
            if cut_start > cursor:
                result.append((cursor, cut_start))
            cursor = max(cursor, cut_end)
            if cursor >= end:
                break
        if cursor < end:
            result.append((cursor, end))
    return result


def _excluded_wait_seconds(
    window_start: float,
    now_tick: float,
    wait_intervals: Sequence[tuple[float, float]],
    active_intervals: Sequence[tuple[float, float]],
) -> float:
    """Return total wait duration within [window_start, now_tick] during which no active work executed."""
    if now_tick <= window_start or not wait_intervals:
        return 0.0
    clipped_waits = [
        (max(window_start, s), min(now_tick, e))
        for s, e in wait_intervals
        if min(now_tick, e) > max(window_start, s)
    ]
    if not clipped_waits:
        return 0.0
    clipped_active = [
        (max(window_start, s), min(now_tick, e))
        for s, e in active_intervals
        if min(now_tick, e) > max(window_start, s)
    ]
    return sum(e - s for s, e in _subtract_intervals(clipped_waits, clipped_active))


class _LeafWaitObserver:
    """Routes live remote-wait enter/exit ticks for one in-flight leaf into its owning _RoundWindow."""

    def __init__(self, window: _RoundWindow, path: str, gen: int):
        self._window = window
        self._path = path
        self._gen = gen

    def enter_wait(self, token: str) -> float:
        return self._window._enter_wait(self._gen, self._path, token)

    def exit_wait(self, token: str) -> float:
        return self._window._exit_wait(self._gen, self._path, token)


class _RoundWindow:
    def __init__(
        self,
        ctx: ExecContext,
        opening: dict,
        *,
        preheld_ws: tuple[ExitStack, int | None, tuple[dict[str, Any], str | None]] | None = None,
        expected_epoch: int | None = None,
    ):
        self.ctx = ctx
        self.run_id = opening["run_id"]
        self._opening_config = opening["config"]
        self._opening_admission = opening["admission"]
        self._trial = trial_slots(opening)
        self._opening_context = opening["initial_context"]
        self._expected_head = _expected_trial_head(opening, self._trial.writer) if self._trial else None
        self.plan = kernel.RoundPlan(opening["leaves"])
        self.frame = kernel.RoundFrame.resume(self.plan, opening["node_states"], opening["config"]["budget"]["max_concurrency"])
        self.started: float | None = None
        self._timeline_lock = threading.Lock()
        self._window_gen: int = 0
        self._wait_intervals: list[tuple[float, float]] = []
        self._active_waits: dict[str, tuple[int, str, float]] = {}
        self._active_intervals: list[tuple[float, float]] = []
        self._in_flight_starts: dict[str, float] = {}
        self._in_flight_waits: dict[str, list[tuple[float, float]]] = {}
        self.tickets: list[DispatchTicket] = []
        self.outcomes: dict[str, LeafOutcome] = {}
        self.rejection: _BackfillRejection | None = None
        self._workspace_locks: dict[str, ExitStack] = {}
        self._preheld_ws: tuple[ExitStack, int | None, tuple[dict[str, Any], str | None]] | None = preheld_ws
        self._expected_epoch: int | None = expected_epoch

    def _release_workspace_locks(self) -> None:
        if self._preheld_ws is not None:
            stack, _, _ = self._preheld_ws
            self._preheld_ws = None
            stack.close()
        while self._workspace_locks:
            _, stack = self._workspace_locks.popitem()
            stack.close()

    def _probe_workspace_leaf_unlocked(
        self, ws_dir: Path, expected_identity: Any, expected_paused: str | None = None,
    ) -> tuple[ExitStack | None, int | None, tuple[dict[str, Any], str | None] | None, Exception | None, Exception | None, bool]:
        """Acquire workspace lock and run git identity/HEAD checks OUTSIDE the coordinator lock for an eligible workspace leaf."""
        if self._preheld_ws is not None:
            ws_stack, lock_fd, snapshot = self._preheld_ws
            if not self._trial and expected_paused is None:
                return ws_stack, lock_fd, snapshot, None, None, True
        else:
            ws_stack = ExitStack()
            try:
                lock_fd = ws_stack.enter_context(ws_identity.workspace_lock(ws_dir))
            except (BlockingIOError, OSError, ValueError) as error:
                ws_stack.close()
                return None, None, None, error, None, False
        try:
            skip = ws_sandbox.should_skip_candidate_git_for_admission(ws_dir, self._opening_admission)
            if self._trial:
                if skip or not self._expected_head:
                    raise ValueError("Cannot verify the admitted optimization workspace")
                ws_ident = ws_rollback.verify_trial_workspace(ws_dir, self._opening_context, self._expected_head)
                curr_head = self._expected_head
            elif expected_paused is not None:
                ws_ident, curr_head = _external_wait.verify_paused_workspace_head(ws_dir, expected_identity, expected_paused, skip=skip)
            else:
                ws_ident = ws_identity.verify_workspace_identity(ws_dir, expected_identity, check_git_root=not skip)
                curr_head = None if skip else ws_identity.git_head(ws_dir)
        except (OSError, ValueError) as error:
            ws_stack.close()
            return None, None, None, None, error, False
        return ws_stack, lock_fd, (ws_ident, curr_head), None, None, self._preheld_ws is not None

    def _preverify_settlement_capture(
        self, leaf: dict[str, Any], outcome: LeafOutcome,
    ) -> tuple[str | None, tuple[dict[str, Any], dict[str, Any]] | None, str | None] | None:
        if (
            outcome.status != "succeeded"
            or outcome.needs_reconciliation
            or not ws_identity.workspace_authorized(self._opening_config, leaf)
        ):
            return None
        _, snap = _store.load_run_state(self.ctx.state, self.run_id)
        entry = next((item for item in _store.active_in_flight_list(snap) if item.get("node") == leaf["path"]), None)
        if entry is None:
            return None
        return _preverify.verify_entry_capture(self.ctx.run_dir, leaf, entry)

    @_records.retry_stale_epoch
    def _commit(self, ctx, ticket, outcome, elapsed):
        _, latest = _store.load_run_state(ctx.state, self.run_id)
        latest["pending_window_seconds"] = max(latest.get("pending_window_seconds", 0.0), self.elapsed())
        pending = latest.get("pending_measurement")
        try:
            committed = commit_single_leaf_in_batch_locked(ctx, latest, ticket.payload, outcome, elapsed)
        except (OSError, ValueError) as error:
            if not pending or isinstance(error, _records.StaleEpochError):
                raise
            _, latest = _store.load_run_state(ctx.state, self.run_id)
            if latest.get("pending_measurement") != pending:
                raise
            committed = replace(outcome, needs_reconciliation=True, summary=str(error), error=str(error))
            node = latest["node_states"][ticket.path]
            if outcome.workspace_receipt is not None:
                node.update(workspace_receipt=outcome.workspace_receipt, workspace_artifact=outcome.workspace_artifact)
            _store.save_run_state(ctx.run_dir, latest)
        return latest, committed

    def settle(self, ticket, result):
        if result.draining:
            if stack := self._workspace_locks.pop(ticket.path, None):
                stack.close()
            return kernel.NodeEffects()
        if result.sent:
            outcome, elapsed = result.result()
        else:
            outcome = LeafOutcome(status="cancelled", summary="stopped before leaf dispatch", verdict=None,
                                  output_sha256=None, response_excerpt=None)
            elapsed = 0.0
        try:
            leaf = ticket.payload.leaf
            for _ in range(3):
                pre_cap = self._preverify_settlement_capture(leaf, outcome)
                settle_ctx = replace(self.ctx, preverified_captures={"settlement_capture": pre_cap}) if pre_cap is not None else self.ctx
                try:
                    with _store.state_lock(self.ctx.run_dir):
                        latest, committed = self._commit(settle_ctx, ticket, outcome, elapsed)
                        self.outcomes[ticket.path] = committed
                    return _commit_effects(settle_ctx, latest, ticket.path, committed)
                except _preverify.PreverifyStaleError:
                    continue
            msg = f"Workspace capture changed repeatedly during settlement for {ticket.path}"
            self.outcomes[ticket.path] = _needs_capture_reconcile_outcome(msg)
            return kernel.NodeEffects(blocked=[ticket.path], control=kernel.RoundControl("failed", msg, ticket.path))
        finally:
            if stack := self._workspace_locks.pop(ticket.path, None):
                stack.close()

    def _bind_workspace_lock(
        self,
        ws_leaf: dict[str, Any] | None,
        ws_stack: ExitStack | None,
        ws_lock_fd: int | None,
        tickets: list[DispatchTicket],
    ) -> list[DispatchTicket]:
        if ws_leaf is None or ws_stack is None:
            return tickets
        self._workspace_locks[ws_leaf["path"]] = ws_stack
        if ws_lock_fd is None:
            return tickets
        return [
            replace(ticket, workspace_lock_fd=ws_lock_fd)
            if ticket.leaf["path"] == ws_leaf["path"]
            else ticket
            for ticket in tickets
        ]

    def _prepare_reserved_batch(
        self,
        run: dict[str, Any],
        batch: list[dict[str, Any]],
        ws_stack: ExitStack | None,
        *,
        workspace_snapshot: tuple[dict[str, Any], str | None] | None = None,
    ) -> list[DispatchTicket]:
        try:
            if batch and self.started is not None and not self.frame.active:
                _charge_window(run, self.elapsed())
                _store.save_run_state(self.ctx.run_dir, run)
                with self._timeline_lock:
                    self.started = None
                    self._window_gen += 1
                    self._wait_intervals.clear()
                    self._active_waits.clear()
                    self._active_intervals.clear()
                    self._in_flight_starts.clear()
                    self._in_flight_waits.clear()
            with self._timeline_lock:
                if self.started is None:
                    self.started = measure_tick(self.ctx.clock)
            tickets, self.rejection = _prepare_batch_locked(
                self.ctx, run, batch, self.started, workspace_snapshot=workspace_snapshot,
            )
        except BaseException:
            if ws_stack is not None:
                ws_stack.close()
            raise
        if not tickets and ws_stack is not None:
            ws_stack.close()
        return tickets

    def _claim_probed_workspace(self, ws_leaf, probed):
        ws_stack, ws_lock_fd, ws_snapshot, lock_err, verify_err, from_preheld = probed
        if ws_leaf is None:
            return None, None, None, False, None
        if verify_err is not None and not self._trial and not isinstance(verify_err, _external_wait.PausedHeadMismatchError):
            raise verify_err
        if error := lock_err or verify_err:
            status = "needs_reconciliation" if verify_err else "failed"
            message = (
                _head_mismatch_message(self.run_id, str(verify_err), expected_head=self._expected_head if self._trial else None)
                if verify_err is not None
                else str(error)
            )
            self.rejection = _BackfillRejection(ws_leaf, status, message)
            return None, None, None, False, kernel.Reservation(
                effects=kernel.NodeEffects(control=kernel.RoundControl("failed", message, ws_leaf["path"])),
            )
        if from_preheld:
            self._preheld_ws = None
        return ws_stack, ws_lock_fd, ws_snapshot, True, None

    def _require_expected_epoch_locked(self, run: dict[str, Any]) -> None:
        if self._expected_epoch is not None and int(run["fencing_epoch"]) != self._expected_epoch:
            raise AutopilotConflictError(
                f"Autopilot run {self.run_id} state changed concurrently "
                f"(expected fencing_epoch={self._expected_epoch}, actual={run['fencing_epoch']})"
            )

    def _select_batch_locked(
        self, ready: Sequence[tuple[dict[str, Any], Any]],
    ) -> tuple[dict[str, Any], list[dict[str, Any]], kernel.Reservation | None]:
        _, run = _store.load_run_state(self.ctx.state, self.run_id)
        self._require_expected_epoch_locked(run)
        if run["status"] != "running" or _store.read_stop_reason(self.ctx.run_dir, run) is not None:
            return run, [], kernel.Reservation(effects=kernel.NodeEffects(control=kernel.RoundControl("stopped")))
        _checkpoints.sync_cursor(run)
        if _pending_after(run) or kernel.first_failure(run["leaves"], run["node_states"]):
            return run, [], kernel.Reservation(effects=kernel.NodeEffects(control=kernel.RoundControl("paused")))
        active_paths = self.frame.active_paths | {
            str(item.get("node") or "") for item in _store.active_in_flight_list(run)
        }
        batch = _gated_batch(
            self.ctx, run, ready, publish_gate=not self.tickets and not active_paths, active_paths=active_paths,
        )
        if self._expected_epoch is not None and int(run["fencing_epoch"]) != self._expected_epoch:
            self._expected_epoch = None
        if not batch:
            if active_paths and run["status"] == "running":
                return run, [], kernel.Reservation()
            return run, [], kernel.Reservation(effects=kernel.NodeEffects(control=kernel.RoundControl("paused")))
        return run, batch, None

    def _book_batch_reservation(
        self,
        run: dict[str, Any],
        batch: list[dict[str, Any]],
        ws_claim: tuple[dict[str, Any], ExitStack | None, int | None, tuple[dict[str, Any], str | None] | None] | None = None,
    ) -> kernel.Reservation:
        ws_leaf, ws_stack, ws_fd, ws_snapshot = ws_claim if ws_claim is not None else (None, None, None, None)
        tickets = self._prepare_reserved_batch(run, batch, ws_stack, workspace_snapshot=ws_snapshot)
        if self._expected_epoch is not None and (tickets or int(run["fencing_epoch"]) != self._expected_epoch):
            self._expected_epoch = None
        if not tickets:
            signal = kernel.RoundControl("failed" if self.rejection and not self.rejection.headroom else "paused")
            return kernel.Reservation(effects=kernel.NodeEffects(control=signal))
        tickets = self._bind_workspace_lock(ws_leaf, ws_stack, ws_fd, tickets)
        self.tickets.extend(tickets)
        return kernel.Reservation([kernel.Ticket(ticket.leaf["path"], ticket) for ticket in tickets])

    def _reserve_auditor(self, ready, snapshot, auditor):
        # The writer and any concurrent work have already settled. Keep expensive hashing
        # and the trusted grader outside the coordinator lock, then fence the result.
        ctx = self.ctx
        def _consume_expected_epoch() -> None:
            self._expected_epoch = None
        window = _ComparisonWindow(ctx, snapshot, on_reserved=_consume_expected_epoch)
        check, error, failed = None, None, False
        try:
            check = _preverify.prepare_counterfactual(ctx, snapshot, auditor, window.reserve)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            error = str(exc)
            failed = isinstance(exc, _counterfactual.CheckFailed)
        with _store.state_lock(ctx.run_dir):
            _, run = _store.load_run_state(ctx.state, self.run_id)
            if window.reserved:
                self._expected_epoch = None
            else:
                self._require_expected_epoch_locked(run)
            fenced = run["fencing_epoch"] != window.epoch
            if run.get("pending_counterfactual"):
                if not settle_grader_locked(ctx, run, window=window):
                    return kernel.Reservation(effects=kernel.NodeEffects(control=kernel.RoundControl("paused")))
            elif not fenced:
                _charge_window(run, window.elapsed())
                _store.save_run_state(ctx.run_dir, run)
                self._expected_epoch = None
            if fenced:
                # A fresh reservation can reopen the seal. Even batch selection can publish a checkpoint.
                return kernel.Reservation(effects=kernel.NodeEffects(control=kernel.RoundControl("paused")))
            run, batch, early = self._select_batch_locked(ready)
            if early is not None:
                return early
            if batch != [auditor]:
                return kernel.Reservation(effects=kernel.NodeEffects(control=kernel.RoundControl("paused")))
            changes = []
            if check is not None:
                run.setdefault("host_check_receipts", []).append({**check, "recorded_at": now()})
                changes.append(("host_check_recorded", {k: check[k] for k in (
                    "round", "check_id", "status", "subject_digest", "writer_leaf", "writer_attempt",
                    "archive_sha256", "comparison_manifest_sha256", "winner_arm", "comparative_verdict")}))
                if check["status"] != "passed":
                    error = f"Counterfactual failed ({check['comparative_verdict']})"
                    failed = True
            if error is not None:
                changes.extend(_pauses.pause_at_leaf(ctx, run, auditor, kind="host_check_required", phase="before",
                                                    check_failure=error, check_failed=failed))
            _store.save_run_state(ctx.run_dir, run, changes=changes, on_event=ctx.on_event)
            self._expected_epoch = None
            if error is not None:
                return kernel.Reservation(effects=kernel.NodeEffects(control=kernel.RoundControl("paused")))
            return self._book_batch_reservation(run, batch)

    def reserve(self, ready):
        # Phase 1: select the eligible batch under the coordinator lock BEFORE touching workspace_lock,
        # so a gated run never contends with or fails another run's active writer.
        with _store.state_lock(self.ctx.run_dir):
            run, batch, early = self._select_batch_locked(ready)
            if early is not None:
                return early
            ws_leaf = next((leaf for leaf in batch if ws_identity.workspace_authorized(run["config"], leaf)), None)
            if ws_leaf is None:
                if batch[0].get("required_host_check") != _counterfactual.CHECK:
                    return self._book_batch_reservation(run, batch)
                if self.tickets:
                    return kernel.Reservation(effects=kernel.NodeEffects(control=kernel.RoundControl("paused")))
        if ws_leaf is None:
            return self._reserve_auditor(ready, run, batch[0])
        # Phase 2: acquire workspace lock and run git checks OUTSIDE the coordinator lock ONLY for the selected writer.
        probed = self._probe_workspace_leaf_unlocked(
            Path(run["config"]["workspace_dir"]), (run.get("initial_context") or {}).get("workspace_identity"),
            _external_wait.expected_paused_head(run, ws_leaf["path"]),
        )
        ws_stack, _, _, _, _, from_preheld = probed
        consumed_stack = False
        try:
            # Phase 3: revalidate under the coordinator lock and book.
            with _store.state_lock(self.ctx.run_dir):
                run, batch, early = self._select_batch_locked(ready)
                if early is not None:
                    return early
                ws_leaf = next((leaf for leaf in batch if ws_identity.workspace_authorized(run["config"], leaf)), None)
                active_ws_stack, active_ws_fd, active_ws_snapshot, consumed_stack, rejection = (
                    self._claim_probed_workspace(ws_leaf, probed)
                )
                if rejection is not None:
                    return rejection
                ws_claim = (ws_leaf, active_ws_stack, active_ws_fd, active_ws_snapshot) if ws_leaf is not None else None
                return self._book_batch_reservation(run, batch, ws_claim)
        finally:
            if ws_stack is not None and not consumed_stack and not from_preheld:
                ws_stack.close()

    def _enter_wait(self, gen: int, path: str, token: str) -> float:
        with self._timeline_lock:
            started = measure_tick(self.ctx.clock)
            if gen == self._window_gen:
                self._active_waits[token] = (gen, path, started)
            return started

    def _exit_wait(self, gen: int, path: str, token: str) -> float:
        with self._timeline_lock:
            ended = measure_tick(self.ctx.clock)
            if gen != self._window_gen:
                return ended
            entry = self._active_waits.get(token)
            if entry is None or entry[0] != gen or entry[1] != path:
                return ended
            self._active_waits.pop(token, None)
            if ended > entry[2]:
                span = (entry[2], ended)
                self._wait_intervals.append(span)
                self._in_flight_waits.setdefault(path, []).append(span)
            return ended

    def elapsed(self):
        with self._timeline_lock:
            window_started = self.started
            if window_started is None:
                return 0.0
            now_tick = measure_tick(self.ctx.clock)
            waits = list(self._wait_intervals)
            live_by_path: dict[str, list[tuple[float, float]]] = {}
            for gen, path, wait_start in self._active_waits.values():
                if gen == self._window_gen and now_tick > wait_start:
                    span = (wait_start, now_tick)
                    waits.append(span)
                    live_by_path.setdefault(path, []).append(span)
            active = list(self._active_intervals)
            for path, leaf_start in self._in_flight_starts.items():
                if now_tick > leaf_start:
                    leaf_waits = [*self._in_flight_waits.get(path, ()), *live_by_path.get(path, ())]
                    if leaf_waits:
                        active.extend(_subtract_intervals([(leaf_start, now_tick)], leaf_waits))
                    else:
                        active.append((leaf_start, now_tick))
        excluded = _excluded_wait_seconds(window_started, now_tick, waits, active)
        return max(0.0, now_tick - window_started - excluded)

    def dispatch(self, ticket, stop_requested):
        path = ticket.path
        with self._timeline_lock:
            leaf_start = measure_tick(self.ctx.clock)
            gen = self._window_gen
            self._in_flight_starts[path] = leaf_start
            self._in_flight_waits.pop(path, None)
        observer = _LeafWaitObserver(self, path, gen)
        outcome: LeafOutcome | None = None
        try:
            outcome, elapsed = _invocation.execute_dispatch_unlocked(
                self.ctx, ticket.payload, stop_requested=stop_requested, wait_observer=observer,
            )
            return outcome, elapsed
        finally:
            with self._timeline_lock:
                leaf_end = measure_tick(self.ctx.clock)
                if gen == self._window_gen:
                    self._in_flight_starts.pop(path, None)
                    observed_waits = self._in_flight_waits.pop(path, [])
                    waits = [*observed_waits, *(outcome.external_wait_intervals if outcome is not None else ())]
                    if outcome is not None and outcome.external_wait_intervals:
                        self._wait_intervals.extend(outcome.external_wait_intervals)
                    if waits:
                        self._active_intervals.extend(_subtract_intervals([(leaf_start, leaf_end)], waits))
                    elif leaf_end > leaf_start:
                        self._active_intervals.append((leaf_start, leaf_end))

    def control(self):
        if _store.stop_flag_present(self.ctx.run_dir):
            return kernel.RoundControl("stopped", "stopped by operator")
        return kernel.RoundControl()

    def execute(self):
        try:
            result = kernel.run_round(
                self.plan,
                self.frame,
                reserve=self.reserve,
                dispatch=self.dispatch,
                settle=self.settle,
                control=self.control,
            )
        finally:
            self._release_workspace_locks()
        window = _WindowResult(self.tickets, self.outcomes, self.elapsed(), self.rejection)
        return _finish_round_execution(self.ctx, self.run_id, window, result)


@_records.retry_stale_epoch
def _finish_round_execution(ctx, run_id, window, result):
    with _store.state_lock(ctx.run_dir):
        _, latest = _store.load_run_state(ctx.state, run_id)
        if latest.get("pending_counterfactual") or latest["status"] in TERMINAL_STATUSES or (
            not window.tickets and latest["status"] != "running" and not _store.read_stop_reason(ctx.run_dir, latest)
        ):
            return False, latest
        keep_going = _finalize_window_locked(ctx, latest, window, unresolved=result.status == "unresolved")
        _, final_doc = _store.load_run_state(ctx.state, run_id)
        return keep_going, final_doc


class AdvanceInProgress(ValueError):
    """Another driver holds the original run advance lock."""


def is_leaf_retry_eligible(run: dict[str, Any], leaf: dict[str, Any]) -> bool:
    cfg = run.get("config")
    return "capability" not in leaf and (
        bool(leaf.get("readonly_safe", False))
        or (isinstance(cfg, dict) and ws_identity.workspace_authorized(cfg, leaf))
    )


def _verify_retryable_workspace_access_unlocked(
    run: dict[str, Any], retryable: list[dict[str, Any]],
) -> tuple[ExitStack, int | None, tuple[dict[str, Any], str | None]] | None:
    if not any(ws_identity.workspace_authorized(run["config"], leaf) for leaf in retryable):
        return None
    ws_dir = Path(run["config"]["workspace_dir"])
    expected_ident = (run.get("initial_context") or {}).get("workspace_identity")
    ws_stack = ExitStack()
    try:
        lock_fd = ws_stack.enter_context(ws_identity.workspace_lock(ws_dir))
        if ws_sandbox.should_skip_candidate_git_for_admission(ws_dir, run["admission"]):
            ws_ident = ws_identity.verify_workspace_identity(ws_dir, expected_ident, check_git_root=False)
            curr_head = None
        else:
            ws_ident = ws_identity.verify_workspace_identity(ws_dir, expected_ident, check_git_root=True)
            curr_head = ws_identity.git_head(ws_dir)
    except BaseException:
        ws_stack.close()
        raise
    return ws_stack, lock_fd, (ws_ident, curr_head)


def _validate_retryable_run_fast_locked(
    ctx: ExecContext, run: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Fast under-lock retry eligibility checks without bulk manifest or receipt hashing."""
    run_id = str(run["run_id"])
    if run["status"] != "failed":
        raise ValueError(f"Cannot retry failed leaves for run {run_id}: status is {run['status']!r}, expected 'failed'")
    if _store.active_in_flight_list(run) or run.get("reconciliation") is not None:
        run_id_q = shlex.quote(run_id)
        raise ValueError(
            "Cannot retry failed leaves while unreconciled or in-flight attempts exist. "
            f"Preserve the worktree and original attempt. Run `ergora session next {run_id_q} --json` "
            "to inspect run state, and check the recorded reconciliation details before continuing. "
            "Do not reset HEAD or relaunch."
        )
    if "owner_clock" in run or _store.read_stop_reason(ctx.run_dir, run) is not None:
        raise ValueError("Cannot retry failed leaves on an owner-receipts or stopped run")
    retryable, completed = kernel.RoundPlan(run["leaves"]).retry_selection(run["node_states"])
    for leaf in retryable:
        if not is_leaf_retry_eligible(run, leaf):
            raise ValueError(f"Cannot retry non-readonly or tool leaf {leaf['path']}")
    if not retryable:
        raise ValueError(f"Run {run_id} has no failed leaves eligible for retry")
    return retryable, completed


def _verify_retry_manifest_unlocked(ctx: ExecContext, run: dict[str, Any]) -> None:
    """Verify frozen manifest, review bindings, dependencies, and timeout policies OUTSIDE the coordinator lock."""
    manifest = workflow_definitions.inspect_manifest(ctx.run_dir / "manifest", material=True, include_inventory=True)
    bound_leaves = _admission.bind_frozen_review_requirements(ctx.run_dir, run, complete=True, checked=manifest)
    _verify_frozen_leaf_dependencies(manifest, run, complete=False)
    record = _tickets._read_frozen_timeout_record(run, ctx.run_dir)
    for leaf in bound_leaves:
        if run["node_states"][leaf["path"]]["status"] != "completed":
            _tickets._frozen_timeout_policy(run, leaf["path"], manifest=manifest, timeout_record=record)


def _retry_attempt_binding(run: dict[str, Any], node: dict[str, Any]) -> tuple[Any, Any, Any, Any, bool]:
    attempt, digest = node.get("last_run_id"), node.get("last_input_digest")
    input_dir = node.get("last_input_dir")
    has_start_head = "last_round_start_head" in node
    start_head = node.get("last_round_start_head")
    if attempt is None and digest is None:
        origin = node.get("retry_origin")
        if isinstance(origin, dict) and origin.get("round") == run.get("round"):
            attempt = origin.get("last_run_id")
            digest = origin.get("last_input_digest")
            input_dir = origin.get("last_input_dir")
            has_start_head = "last_round_start_head" in origin
            start_head = origin.get("last_round_start_head")
    return attempt, digest, input_dir, start_head, has_start_head


def _is_link_or_reparse(path: Path) -> bool:
    try:
        return is_link(path)
    except FileNotFoundError:
        return False


def _retry_input_candidates(ctx: ExecContext, attempt: Any, input_dir: Any) -> list[Path]:
    raw_inputs_root = ctx.run_dir / "inputs"
    raw_runs_root = ctx.state.root / "runs"
    if _is_link_or_reparse(raw_inputs_root) or _is_link_or_reparse(raw_runs_root):
        raise ValueError("run input storage root must not be a symlink")
    inputs_root, runs_root = raw_inputs_root.resolve(), raw_runs_root.resolve()
    if input_dir is not None:
        if not isinstance(input_dir, str) or not input_dir:
            raise ValueError("recorded input directory is malformed")
        candidate = Path(input_dir)
        if _is_link_or_reparse(candidate):
            raise ValueError("recorded input directory must not be a symlink")
        resolved = candidate.resolve()
        if not (resolved.is_relative_to(inputs_root) or resolved.is_relative_to(runs_root)):
            raise ValueError("recorded input directory escapes run storage")
        return [candidate]
    candidates: list[Path] = []
    if isinstance(attempt, str) and attempt:
        native_input = raw_runs_root / f"{attempt}.input"
        if native_input.is_dir() and not _is_link_or_reparse(native_input):
            candidates.append(native_input)
    if raw_inputs_root.is_dir():
        candidates.extend(sorted((p for p in raw_inputs_root.iterdir() if p.is_dir() and not _is_link_or_reparse(p)), reverse=True))
    return candidates


def _locate_retry_input(ctx: ExecContext, attempt: Any, digest: str, input_dir: Any) -> dict[str, Any]:
    last_error: Exception | None = None
    for candidate in _retry_input_candidates(ctx, attempt, input_dir):
        try:
            return workflow_definitions.inspect_input(candidate, material=True, expected_digest=digest)
        except (OSError, ValueError) as error:
            last_error = error
    if last_error is not None:
        raise ValueError(f"prepared input for {attempt} could not be verified: {last_error}") from last_error
    raise ValueError(f"prepared input directory for {attempt} is missing")


def _is_leaf_reopen_event(name: Any, details: dict[str, Any], path: str) -> bool:
    if name in _provenance.AUTO_RETRY_EVENTS:
        return details.get("node") == path
    if name == "failed_leaves_retried":
        return path in (details.get("retried_leaves") or ())
    if name == "budget_extended" or name in _provenance.REOPEN_EVENTS:
        explicit = details.get("reopened_leaves")
        return not isinstance(explicit, list) or path in explicit
    return False


def _current_round_leaf_tail(
    run_dir: Path, round_num: int, path: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None, bool]:
    """Return latest durable (dispatch, failed, completed, conflict) for path after its last reopen in round_num."""
    last_dispatch: dict[str, Any] | None = None
    last_failed: dict[str, Any] | None = None
    last_completed: dict[str, Any] | None = None
    conflict = False
    wait_ops: dict[str, str] = {}
    for event in _events._iter_events(run_dir):
        if event.get("run_id", run_dir.name) != run_dir.name:
            continue
        name, details = event.get("event"), event.get("details")
        if not isinstance(details, dict):
            continue
        if _external_wait.track_wait_reopen_event(wait_ops, name, details, round_num, path) or (
            details.get("round") == round_num and _is_leaf_reopen_event(name, details, path)
        ):
            last_dispatch = last_failed = last_completed = None
            continue
        if details.get("round") != round_num or details.get("node") != path:
            continue
        if name == "leaf_dispatched":
            last_dispatch, last_failed, last_completed = details, None, None
        elif name == "leaf_failed":
            conflict = conflict or last_completed is not None
            last_failed = details
        elif name == "leaf_completed":
            conflict = conflict or last_failed is not None
            last_completed = details
    return last_dispatch, last_failed, last_completed, conflict


def _current_round_pre_dispatch_failure(run_dir: Path, round_num: int, path: str) -> bool:
    """Prove from durable current-round events that the leaf failed before dispatch with no unretried launch."""
    last_dispatch, last_failed, last_completed, conflict = _current_round_leaf_tail(run_dir, round_num, path)
    return (
        not conflict
        and last_dispatch is None
        and last_completed is None
        and last_failed is not None
        and last_failed.get("agent_run_id") is None
    )


def _verify_retry_native_record(
    ctx: ExecContext, run: dict[str, Any], path: str, attempt: str, digest: Any,
) -> None:
    node = run["node_states"][path]
    node_status = node.get("status")
    record = agent_sources.find_run(ctx.state, run["project"], attempt)
    if record is not None:
        status = record.get("status")
        allowed = ("cancelled", "failed", "timed_out") if node_status == "cancelled" else ("failed", "timed_out")
        if (
            not digest
            or record.get("input_digest") != digest
            or record.get("kind") != "composition-agent-run"
            or status not in allowed
        ):
            raise ValueError(
                f"Cannot retry {path}: native attempt {attempt} lacks a matching terminal failure (status={status})"
            )
        return
    if node_status == "cancelled":
        if not digest or node.get("output_sha256") is not None:
            raise ValueError(f"Cannot retry {path}: native attempt {attempt} is unavailable")
        _dispatch._require_unsent_attempt(ctx.state, {"agent_run_id": attempt})
        return
    raise ValueError(f"Cannot retry {path}: native attempt {attempt} is unavailable: Unknown agent run in this project")


def _verify_retry_prepared_input(
    ctx: ExecContext, run: dict[str, Any], path: str, binding: tuple[str, Any, Any],
) -> None:
    attempt, digest, input_dir = binding
    leaf_obj = next((item for item in run["leaves"] if item["path"] == path), None)
    if leaf_obj is None:
        raise ValueError(f"Cannot retry {path}: leaf is not present in run")
    try:
        prepared = _locate_retry_input(ctx, attempt, digest, input_dir)
        req = prepared.get("request", {})
        if req.get("instance") != path or req.get("preview_sha256") != run["preview_sha256"]:
            raise ValueError("prepared input belongs to another run or leaf")
        _agent_receipts.read_bound_leaf_task(prepared, run, leaf_obj, run["round"], ctx.run_dir)
    except (OSError, ValueError) as error:
        raise ValueError(f"Cannot retry {path}: {error}") from error


def _verify_retry_target(ctx: ExecContext, run: dict, path: str) -> None:
    node = run["node_states"][path]
    attempt, digest, input_dir, _, _ = _retry_attempt_binding(run, node)
    last_dispatch, last_failed, last_completed, conflict = _current_round_leaf_tail(ctx.run_dir, int(run["round"]), path)
    if conflict:
        raise ValueError(f"Cannot retry {path}: durable event log records conflicting terminal events")
    if last_completed is not None:
        raise ValueError(f"Cannot retry {path}: durable event log already records a completion")
    if attempt is None:
        pre_dispatch_ok = (
            node.get("status") in ("failed", "cancelled")
            and digest is None
            and node.get("output_sha256") is None
            and last_dispatch is None
            and last_failed is not None
            and last_failed.get("agent_run_id") is None
        )
        if not pre_dispatch_ok:
            raise ValueError(f"Cannot retry {path}: missing original attempt binding")
        return
    if (
        last_dispatch is None
        or last_dispatch.get("agent_run_id") != attempt
        or last_dispatch.get("input_digest") != digest
        or last_failed is None
        or last_failed.get("agent_run_id") != attempt
    ):
        raise ValueError(f"Cannot retry {path}: attempt {attempt} does not match the latest durable failure")
    _verify_retry_native_record(ctx, run, path, attempt, digest)
    if node.get("workspace_receipt"):
        capture = ws_seal.load_verified_round_capture(
            ctx.run_dir, instance=path, agent_run_id=attempt, expected_round=run["round"],
            expected_workspace_dir=run["config"]["workspace_dir"], expected_start_head=node["last_round_start_head"],
        )
        ws_seal.verify_saved_workspace_capture_matches(path, node["workspace_receipt"], node["workspace_artifact"], *capture)
    record = agent_sources.find_run(ctx.state, run["project"], attempt) or {}
    if ("host_validation" in record or any(item.get("failure_kind") in _agent_receipts.VALIDATION_FAILURE_KINDS
                                           for item in (node, record, last_failed))):
        leaf = next(item for item in run["leaves"] if item["path"] == path)
        try:
            observed = run_inspection.inspect_run(ctx.state, run["project"], attempt)
            kind = _agent_receipts.verify_host_validation_receipt(
                ctx.state, observed, _agent_receipts.host_verification_policy(run, leaf, last_dispatch),
            )
            if (not kind or kind != node.get("failure_kind") or kind != last_failed.get("failure_kind")
                    or node.get("failure_diagnostic") != record.get("failure_diagnostic")
                    or last_dispatch.get("grant_sha256") != node.get("grant_sha256")):
                raise ValueError("Failure classification differs from the original dispatch")
        except (OSError, ValueError) as error:
            raise _agent_receipts.ReceiptVerificationError(path, str(error)) from error
    _verify_retry_prepared_input(ctx, run, path, (attempt, digest, input_dir))


@assets.without_publication_recovery()
def is_retry_target_eligible_readonly(state: State, run_dir: Path, run: dict[str, Any], path: str) -> bool:
    """Shared read-only eligibility predicate matching _verify_retry_target for CLI recovery hints."""
    try:
        _verify_retry_target(ExecContext(state, run_dir), run, path)
    except (OSError, ValueError, KeyError):
        return False
    return True


@assets.without_publication_recovery()
def is_run_retry_eligible_readonly(state: State, run_dir: Path, run: dict[str, Any]) -> bool:
    """Shared read-only batch retry eligibility predicate matching retry_failed_run."""
    ctx = ExecContext(state, run_dir)
    try:
        _grants.external_context(run_dir, run.get("initial_context") or {}, verify=True)
        retryable, completed = _validate_retryable_run_fast_locked(ctx, run)
        _verify_retry_manifest_unlocked(ctx, run)
        _verify_retry_batch_inputs(ctx, run, retryable, completed)
        if any(ws_identity.workspace_authorized(run["config"], leaf) for leaf in retryable):
            ws_dir = Path(run["config"]["workspace_dir"])
            expected_ident = (run.get("initial_context") or {}).get("workspace_identity")
            check_git = not ws_sandbox.should_skip_candidate_git_for_admission(ws_dir, run["admission"])
            ws_identity.verify_workspace_identity(ws_dir, expected_ident, check_git_root=check_git)
    except (OSError, ValueError, KeyError):
        return False
    return True


def _build_workspace_retry_state(
    run: dict[str, Any],
    leaf: dict[str, Any],
    node: dict[str, Any],
    *,
    curr_head: Any = ws_identity._UNSET,
) -> dict[str, Any] | None:
    if not ws_identity.workspace_authorized(run["config"], leaf):
        return None
    return _admission.build_retry_state(run, leaf, node, _retry_attempt_binding(run, node), curr_head=curr_head)


def _verify_preheld_workspace_locked(
    run: dict[str, Any],
    retryable: list[dict[str, Any]],
    preheld_ws: tuple[ExitStack, int | None, tuple[dict[str, Any], str | None]] | None,
) -> tuple[tuple[ExitStack, int | None, tuple[dict[str, Any], str | None]] | None, str | None]:
    if not any(ws_identity.workspace_authorized(run["config"], leaf) for leaf in retryable):
        if preheld_ws is not None:
            preheld_ws[0].close()
        return None, None
    if preheld_ws is None:
        raise ValueError("Workspace retry state changed while acquiring workspace lock")
    ws_dir = Path(run["config"]["workspace_dir"])
    expected_ident = (run.get("initial_context") or {}).get("workspace_identity")
    ws_ident, curr_head = preheld_ws[2]
    ws_identity.verify_workspace_identity(ws_dir, expected_ident, check_git_root=False)
    ws_identity.verify_workspace_identity(ws_dir, ws_ident, check_git_root=False)
    return preheld_ws, curr_head


def _retry_target_evidence_key(
    ctx: ExecContext, run: dict[str, Any], leaf: dict[str, Any],
) -> dict[str, Any] | None:
    path = leaf["path"]
    node = run["node_states"][path]
    attempt, _, input_dir, _, _ = _retry_attempt_binding(run, node)
    entry: dict[str, Any] = {"node": node}
    if isinstance(attempt, str) and attempt:
        runs_dir = ctx.state.root / "runs"
        input_gens = _preverify._prepared_input_generations(runs_dir, attempt, input_dir)
        if input_gens is None:
            return None
        run_tree = _preverify._tree_generations(runs_dir / attempt, max_entries=1024)
        protocol_tree = _preverify._tree_generations(runs_dir / f"{attempt}.protocol")
        if run_tree is None or protocol_tree is None:
            return None
        fallback_inputs: Any = None
        if input_dir is None:
            fallback_inputs = _preverify._tree_generations(ctx.run_dir / "inputs", max_entries=1024)
            if fallback_inputs is None:
                return None
        native_paths = run_records.attempt_artifact_paths(ctx.state, attempt)
        entry.update({
            "native_exists": agent_sources.run_id_exists(ctx.state, attempt),
            "native_row": _preverify._native_agent_row_generation(ctx, run["project"], attempt),
            "native_artifacts": {p.name: _preverify._file_generation(p) for p in native_paths},
            "native_run_tree": run_tree,
            "native_protocol_tree": protocol_tree,
            "input_gens": input_gens,
            "fallback_inputs": fallback_inputs,
        })
    return entry


def _retry_preverify_key(
    ctx: ExecContext, run: dict[str, Any], retryable: list[dict[str, Any]], completed: list[dict[str, Any]],
) -> str | None:
    manifest_gens = _preverify._tree_generations(ctx.run_dir / "manifest", max_entries=4096)
    if manifest_gens is None:
        return None
    retry_keys: dict[str, Any] = {}
    for leaf in retryable:
        tkey = _retry_target_evidence_key(ctx, run, leaf)
        if tkey is None:
            return None
        retry_keys[leaf["path"]] = tkey
    completed_receipts: dict[str, str] = {}
    for leaf in completed:
        lkey = _preverify._leaf_receipt_state_key(ctx, run, leaf)
        if lkey is None:
            return None
        completed_receipts[leaf["path"]] = lkey
    completed_ws: dict[str, str] = {}
    for leaf in completed:
        if ws_identity.workspace_authorized(run["config"], leaf):
            wkey = _preverify._workspace_capture_state_key(ctx.run_dir, run, leaf)
            if wkey is None:
                return None
            completed_ws[leaf["path"]] = wkey
    return canonical_sha256({
        "fencing_epoch": run.get("fencing_epoch"),
        "round": run["round"],
        "events_gen": _events.generation(ctx.run_dir),
        "manifest_gens": manifest_gens,
        "retryable": retry_keys,
        "completed_receipts": completed_receipts,
        "completed_ws": completed_ws,
    })


def _verify_retry_batch_inputs(
    ctx: ExecContext, run: dict[str, Any], retryable: list[dict[str, Any]], completed: list[dict[str, Any]],
) -> None:
    for leaf in retryable:
        _verify_retry_target(ctx, run, leaf["path"])
    for leaf in completed:
        if _store.live_runner_outcome(ctx, run, leaf["path"]) is None:
            _receipts.verify_leaf(ctx.state, run, leaf)
        if ws_identity.workspace_authorized(run["config"], leaf):
            _completion.verify_completed_workspace_leaf(ctx.run_dir, run, leaf)


def _apply_retry_reset_locked(
    ctx: ExecContext,
    run: dict[str, Any],
    retryable: list[dict[str, Any]],
    completed: list[dict[str, Any]],
    curr_head: str | None,
) -> None:
    for leaf in retryable:
        node = run["node_states"][leaf["path"]]
        prior_ctx, launched = node.get("retry_context"), node.get("last_run_id") is not None
        retry_state = _admission.build_retry_state(run, leaf, node, _retry_attempt_binding(run, node), curr_head=curr_head)
        _admission.reset_node_outcome(node)
        node.pop("timeout_grant", None)
        node.update(retry_state)
        _external_wait.merge_wait_context_on_retry(run, node, prior_ctx, launched=launched)
    retry_details = {
        "round": run["round"],
        "retried_leaves": [leaf["path"] for leaf in retryable],
        "preserved_completed_leaves": [
            {"node": leaf["path"], "agent_run_id": run["node_states"][leaf["path"]].get("last_run_id")}
            for leaf in completed
        ],
    }
    run["status"] = "running"
    run["stop_reason"] = None
    run["finished_at"] = None
    run["pending_retry_event"] = {"retry_id": uuid.uuid4().hex, "details": retry_details}
    _checkpoints.sync_cursor(run)
    _store.save_run_state(ctx.run_dir, run)
    _publish_pending_retry_event_locked(ctx, run)


def _pause_changed_retry_workspace(ctx: ExecContext, before: dict, error: Exception) -> None:
    if not (slots := trial_slots(before)) or isinstance(error, BlockingIOError):
        raise error
    with _store.state_lock(ctx.run_dir):
        _, run = _store.load_run_state(ctx.state, before["run_id"])
        if run["fencing_epoch"] != before["fencing_epoch"]:
            raise AutopilotConflictError("Run changed during workspace retry verification") from error
        _settlement.record_reconciliation(ctx, run, slots.writer, str(error))


def _verify_retry_or_reconcile(ctx, before, retryable, completed) -> bool:
    try:
        _verify_retry_batch_inputs(ctx, before, retryable, completed)
    except _agent_receipts.ReceiptVerificationError as error:
        with _store.state_lock(ctx.run_dir):
            _, latest = _store.load_run_state(ctx.state, before["run_id"])
            if latest["fencing_epoch"] != before["fencing_epoch"]:
                raise AutopilotConflictError("Run changed during retry verification") from error
            _settlement.record_reconciliation(ctx, latest, error.leaf_path, str(error))
        return False
    return True


def _prepare_retry_failed_locked(
    ctx: ExecContext, run_id: str,
) -> tuple[ExitStack, int | None, tuple[dict[str, Any], str | None]] | None:
    for _attempt in range(3):
        # Phase 1: fast validation under the coordinator lock (zero git/manifest/receipt hashing stalls).
        with _store.state_lock(ctx.run_dir):
            _, pre_run = _store.load_run_state(ctx.state, run_id)
            pre_retryable, pre_completed = _validate_retryable_run_fast_locked(ctx, pre_run)
        # Phase 2: acquire workspace lock, verify manifest & all sibling/retry receipts OUTSIDE the coordinator lock.
        try:
            preheld_ws = _verify_retryable_workspace_access_unlocked(pre_run, pre_retryable)
        except (OSError, ValueError) as error:
            _pause_changed_retry_workspace(ctx, pre_run, error)
            return None
        try:
            pre_key = _retry_preverify_key(ctx, pre_run, pre_retryable, pre_completed)
            _verify_retry_manifest_unlocked(ctx, pre_run)
            if not _verify_retry_or_reconcile(ctx, pre_run, pre_retryable, pre_completed):
                if preheld_ws is not None:
                    preheld_ws[0].close()
                return None
            # Phase 3: re-verify fast invariants + lstat/DB generation under the coordinator lock.
            with _store.state_lock(ctx.run_dir):
                _, run = _store.load_run_state(ctx.state, run_id)
                retryable, completed = _validate_retryable_run_fast_locked(ctx, run)
                preheld_ws, curr_head = _verify_preheld_workspace_locked(run, retryable, preheld_ws)
                cur_key = _retry_preverify_key(ctx, run, retryable, completed)
                if pre_key is not None and cur_key is not None and cur_key == pre_key:
                    _apply_retry_reset_locked(ctx, run, retryable, completed, curr_head)
                    return preheld_ws
                if pre_key is None or cur_key is None:
                    raise ValueError(
                        f"Autopilot run {run_id} retry inputs cannot be verified atomically (unreadable or symlinked artifact tree)"
                    )
            if preheld_ws is not None:
                preheld_ws[0].close()
        except BaseException:
            if preheld_ws is not None:
                preheld_ws[0].close()
            raise
    raise AutopilotConflictError(f"Autopilot run {run_id} state changed concurrently while verifying retry inputs")


def _verify_resume(ctx: ExecContext, run: dict, retry_failed: bool) -> None:
    if (run["status"] != "running" and not retry_failed) or _store.stop_flag_present(ctx.run_dir):
        return
    _receipts.verify_pending_response_retries(ctx.run_dir, run, custom_runner=ctx.leaf_runner is not None)
    if (_receipts.requires_review_journal(run)
            or any(entry["phase"] == "after" and entry["action"] == "approve" for entry in run["decision_history"])):
        _receipts.verify_decision_receipts(ctx.run_dir, run, custom_runner=ctx.leaf_runner is not None)


def drive_run(
    ctx: ExecContext,
    run_id: str,
    *,
    retry_failed: bool = False,
    expected_epoch: int | None = None,
) -> dict[str, Any]:
    """Drive a run under .advance.lock, releasing the coordinator lock during every leaf execution."""
    try:
        advance_ctx = _store.advance_lock(ctx.run_dir)
        ctx = replace(ctx, advance_fd=advance_ctx.__enter__().fileno())
    except BlockingIOError as error:
        raise AdvanceInProgress(f"Autopilot run {run_id} is currently advancing in another process") from error
    preheld_ws: tuple[ExitStack, int | None, tuple[dict[str, Any], str | None]] | None = None
    try:
        try:
            if expected_epoch is not None:
                with _store.state_lock(ctx.run_dir):
                    _, opening = _store.load_run_state(ctx.state, run_id)
                    if int(opening["fencing_epoch"]) != expected_epoch:
                        raise AutopilotConflictError(
                            f"Autopilot run {run_id} state changed concurrently "
                            f"(expected fencing_epoch={expected_epoch}, actual={opening['fencing_epoch']})"
                        )
            else:
                _, opening = _store.load_run_state(ctx.state, run_id)
            _verify_resume(ctx, opening, retry_failed)
            verified_epoch = opening["fencing_epoch"]
            preheld_ws = _prepare_retry_failed_locked(ctx, run_id) if retry_failed else None
            observed = {}
            if (ctx.run_dir / "tool-grant.json").exists():
                if retry_failed:
                    _, opening = _store.load_run_state(ctx.state, run_id)
                observed = refresh_tool_attempts(ctx.state, opening, cancel=_store.stop_flag_present(ctx.run_dir))
            if opening.get("pending_measurement") and _store.stop_flag_present(ctx.run_dir):
                observed.update(refresh_workspace_attempts(ctx.state, opening, cancel=True, measurement_provider=ctx.measurement_provider))
            first_expected_epoch = expected_epoch
            while True:
                opening = _open_round(ctx, run_id, observed, expected_epoch=first_expected_epoch)
                if first_expected_epoch is not None and int(opening["fencing_epoch"]) != first_expected_epoch:
                    first_expected_epoch = None
                observed = {}
                if opening["status"] != "running":
                    return opening
                # A decision can reopen a paused run while this driver holds the advance lock.
                if opening["fencing_epoch"] != verified_epoch:
                    _verify_resume(ctx, opening, False)
                    verified_epoch = opening["fencing_epoch"]
                window = _RoundWindow(ctx, opening, preheld_ws=preheld_ws, expected_epoch=first_expected_epoch)
                preheld_ws = None
                keep_going, latest = window.execute()
                if first_expected_epoch is not None and (
                    window._expected_epoch is None or int(latest["fencing_epoch"]) != first_expected_epoch
                ):
                    first_expected_epoch = None
                if not keep_going:
                    if (latest["status"] == external_ops.WAITING or latest.get("pending_measurement")) and _store.stop_flag_present(ctx.run_dir):
                        cancel_observed = {
                            **refresh_tool_attempts(ctx.state, latest, cancel=True),
                            **refresh_workspace_attempts(ctx.state, latest, cancel=True, measurement_provider=ctx.measurement_provider),
                        }
                        return _open_round(ctx, run_id, cancel_observed)
                    return latest
        finally:
            if preheld_ws is not None:
                preheld_ws[0].close()
                preheld_ws = None
            advance_ctx.__exit__(None, None, None)
    finally:
        finalize_stopping_if_idle(ctx, run_id)
