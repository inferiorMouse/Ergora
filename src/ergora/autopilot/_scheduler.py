"""DAG dependency extraction, bounded parallel scheduling, reconciliation, and driver loop."""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from typing import Any

from ergora.agents import flow_map
from ergora.autopilot import (
    _agent_receipts,
    _checkpoints,
    _dispatch,
    _events,
    _receipts,
    _store,
    profiles,
    specialist_selection,
    tool_nodes,
)
from ergora.autopilot._dispatch import FlowMapBlockError, LeafAdmissionRejectionError
from ergora.autopilot._types import (
    MAX_SUMMARY_CHARS,
    SUPPORTED_INSTANCE_KINDS,
    TERMINAL_STATUSES,
    DispatchTicket,
    ExecContext,
    LeafOutcome,
    RunVerificationPolicy,
    measure_tick,
)
from ergora.definitions.graph_contracts import fixed_check_review
from ergora.definitions.workflows import PromptCapacityError
from ergora.evidence import agent_sources
from ergora.graph import kernel
from ergora.storage.state import State, now


def extract_leaves(composition: dict[str, Any]) -> list[dict[str, Any]]:
    if fixed_check_review(composition) is not None:
        raise ValueError(
            "Autopilot does not execute fixed-check-review gated graphs directly; run via `ergora workflow run`"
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
            "run via `ergora workflow run`"
        )
    agent_items = [item for item in instances if item.get("kind") in {"agent", "tool"}]
    if not agent_items:
        raise ValueError("Resolved workflow contains no executable agent leaves")
    _store.require_unique_leaf_paths(agent_items, "Autopilot composition")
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


def filter_specialist_leaves(
    preview_leaves: list[dict[str, Any]],
    skipped_leaf_paths: list[str],
) -> list[dict[str, Any]]:
    if not skipped_leaf_paths:
        return list(preview_leaves)
    skipped_set = set(skipped_leaf_paths)
    kept: list[dict[str, Any]] = []
    kept_paths: set[str] = set()
    for leaf in preview_leaves:
        if leaf["path"] in skipped_set:
            continue
        filtered = {
            **leaf,
            "depends_on": [dep for dep in leaf.get("depends_on", ()) if dep not in skipped_set],
        }
        kept.append(filtered)
        kept_paths.add(filtered["path"])
    for leaf in kept:
        broken = [dep for dep in leaf["depends_on"] if dep not in kept_paths]
        if broken:
            raise ValueError(f"Filtered specialist leaf {leaf['path']} has broken dependency edge(s): {', '.join(broken)}")
    return kept


def verify_dispatch_leaves(
    manifest: dict[str, Any], run: dict[str, Any], selected: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Verify frozen specialist selection and resolve owner-backed dispatch leaves."""
    specialist_selection.verify_frozen_selection(manifest, run, extract_leaves)
    if "owner_clock" not in run:
        return selected
    graph = extract_leaves(manifest["composition"])
    paths = [leaf["path"] for leaf in run["leaves"]]
    active = set(paths)
    resolved = filter_specialist_leaves(graph, [leaf["path"] for leaf in graph if leaf["path"] not in active])
    if paths != [leaf["path"] for leaf in resolved]:
        raise ValueError("Owner-backed Autopilot leaf order differs from its frozen graph")
    for saved, frozen in zip(run["leaves"], resolved, strict=True):
        if saved["depends_on"] != frozen["depends_on"]:
            raise ValueError(f"Autopilot leaf {saved['path']} dependencies differ from its frozen graph")
    by_path = {leaf["path"]: leaf for leaf in resolved}
    return [by_path[leaf["path"]] for leaf in selected]


def _apply_observed_leaf_result(
    run: dict[str, Any],
    leaf_path: str,
    outcome: LeafOutcome,
) -> None:
    nstate = run["node_states"][leaf_path]
    if outcome.status == "succeeded":
        nstate["status"] = "completed"
        nstate["completed_round"] = run["round"]
        nstate["summary"] = outcome.summary
        nstate["response_excerpt"] = outcome.response_excerpt
        nstate["verdict"] = outcome.verdict
        nstate["output_sha256"] = outcome.output_sha256
        nstate["timeout_reason"] = None
    else:
        nstate["status"] = "cancelled" if outcome.status == "cancelled" else "failed"
        nstate["summary"] = outcome.summary
        nstate["timeout_reason"] = outcome.timeout_reason


def _verification_policy_for_entry(run: dict[str, Any], leaf: dict, entry: dict[str, Any]) -> RunVerificationPolicy:
    mode = _dispatch.effective_leaf_mode(run["config"], str(entry.get("node") or ""))
    expected_ws = run.get("workspace") if mode == "readonly-tools" else None
    grant = entry.get("grant_sha256")
    if _agent_receipts.requires_mcp_receipt(run, leaf) and (
            not grant or grant != run["node_states"][leaf["path"]].get("grant_sha256")):
        raise ValueError(f"{leaf['path']}: missing or mismatched Task MCP reservation")
    return RunVerificationPolicy(
        mode=mode,
        expected_workspace=expected_ws if isinstance(expected_ws, dict) else None,
        has_leaf_timeout_cap=bool(entry.get("has_leaf_timeout_cap", False)),
        mcp_identity=_agent_receipts.mcp_identity(run["run_id"], entry["node"], entry["round"], grant),
    )


def _observe_single_stop_entry(
    state: State,
    run: dict[str, Any],
    entry: dict[str, Any],
    leaves_by_path: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any] | None, str | None]:
    leaf = leaves_by_path.get(str(entry.get("node") or ""))
    agent_run_id = str(entry.get("agent_run_id") or "")
    input_digest = str(entry.get("input_digest") or "")
    if leaf is None or entry.get("used_custom_runner"):
        rec = {
            "recorded_at": now(),
            "node": entry.get("node"),
            "agent_run_id": agent_run_id or None,
            "input_digest": input_digest or None,
            "observed_status": "lost_parent",
            "reason": f"Stopped after lost parent while attempt {agent_run_id} was unreconciled",
        }
        return rec, agent_run_id or None
    outcome = tool_nodes.reconcile(state, run, leaf, entry) if "capability" in leaf else _dispatch.inspect_verified_leaf_outcome(
        state,
        _dispatch.LeafVerificationTarget(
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


def observe_in_flight_for_stop(state: State, run: dict[str, Any]) -> dict[str, Any] | None:
    entries = _store.active_in_flight_list(run)
    if not entries:
        return None
    leaves_by_path = {item["path"]: item for item in run["leaves"]}
    unreconciled_ids: list[str] = []
    first_reconciliation: dict[str, Any] | None = None
    for entry in entries:
        rec, missing_id = _observe_single_stop_entry(state, run, entry, leaves_by_path)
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
            if latest["status"] == "stopping":
                unresolved = {entry["node"] for entry in _store.active_in_flight_list(latest)}
                if any(leaf["path"] in unresolved and "capability" in leaf for leaf in latest["leaves"]):
                    return
                extra_event = observe_in_flight_for_stop(ctx.state, latest)
                _checkpoints.finalize_stopped(
                    ctx.run_dir,
                    latest,
                    _store.read_stop_reason(ctx.run_dir, latest) or "stopped by operator",
                    extra_event=extra_event,
                    on_event=ctx.on_event,
                )
    except (OSError, ValueError):
        pass


def _record_reconciliation_locked(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf_path: str,
    outcome: LeafOutcome,
) -> None:
    nstate = run["node_states"][leaf_path]
    run["status"] = "needs_reconciliation"
    run["stop_reason"] = outcome.summary
    run["reconciliation"] = {
        "recorded_at": now(),
        "node": leaf_path,
        "agent_run_id": nstate.get("last_run_id"),
        "input_digest": nstate.get("last_input_digest"),
        "observed_status": outcome.status,
        "reason": outcome.summary,
    }
    _events.append_event(ctx.run_dir, "reconciliation_required", run["reconciliation"], on_event=ctx.on_event)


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
    if entry.get("used_custom_runner"):
        return LeafOutcome(
            status="lost_parent",
            summary=f"Previous driver exited while custom runner attempt {agent_run_id} was in flight; manual reconciliation required.",
            verdict=None,
            output_sha256=None,
            response_excerpt=None,
            needs_reconciliation=True,
        )
    outcome = _dispatch.inspect_verified_leaf_outcome(
        ctx.state,
        _dispatch.LeafVerificationTarget(
            project_id=run["project"],
            agent_run_id=agent_run_id,
            expected_input_digest=input_digest,
            role=leaf["role"],
            policy=_verification_policy_for_entry(run, leaf, entry),
        ),
    )
    if outcome.status != "succeeded" and not outcome.needs_reconciliation and _store.read_stop_reason(ctx.run_dir, run) is None:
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


def _merge_advisory_blockers(ctx: ExecContext, run: dict[str, Any], leaf: dict[str, Any]) -> None:
    nstate = run["node_states"][leaf["path"]]
    extracted = _dispatch.extract_advisory_blockers_for_leaf(ctx.state, run, leaf, nstate)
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


def _commit_promoted_leaf(ctx: ExecContext, run: dict[str, Any], leaf: dict[str, Any], outcome: LeafOutcome) -> None:
    if "capability" in leaf:
        attempt = next(entry for entry in _store.active_in_flight_list(run) if entry["node"] == leaf["path"])
        run["node_states"][leaf["path"]]["tool_attempt"] = attempt.copy()
    _apply_observed_leaf_result(run, leaf["path"], outcome)
    _merge_advisory_blockers(ctx, run, leaf)
    nstate = run["node_states"][leaf["path"]]
    _events.append_event(
        ctx.run_dir,
        "leaf_completed",
        {
            "node": leaf["path"],
            "short_node": leaf["short_path"],
            "round": run["round"],
            "agent_run_id": nstate["last_run_id"],
            "verdict": outcome.verdict,
            "input_digest": nstate["last_input_digest"],
            "output_sha256": outcome.output_sha256,
            "reconciled": True,
            "resource_meter": _events.leaf_resource_meter(run, leaf["path"]),
        },
        on_event=ctx.on_event,
    )


def _first_failed_or_cancelled_remaining_leaf(run: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]] | None:
    cursor = max(0, int(run.get("cursor", 0)))
    cancelled_match: tuple[dict[str, Any], dict[str, Any]] | None = None
    for leaf in run["leaves"][cursor:]:
        nstate = run["node_states"][leaf["path"]]
        status = nstate.get("status")
        if status in ("failed", "timed_out"):
            return leaf, nstate
        if status == "cancelled" and cancelled_match is None:
            cancelled_match = (leaf, nstate)
    return cancelled_match


def _fail_from_remaining_terminal_leaf(ctx, run: dict[str, Any]) -> bool:
    prior_fail = _first_failed_or_cancelled_remaining_leaf(run)
    if prior_fail is None:
        return False
    leaf, nstate = prior_fail
    run["stop_reason"] = f"Leaf {leaf['short_path']} {nstate['status']}: {nstate.get('summary') or nstate['status']}"
    _settle_failure(ctx, run, leaf, nstate.get("timeout_reason"), "after")
    return True


def _settle_failure(ctx, run, leaf, reason, phase):
    if reason == "wall_timeout":
        _checkpoints.pause_at_leaf(ctx, run, leaf, kind="budget_exhausted", phase=phase)
        run["finished_at"] = None
    else:
        run.update(status="failed", finished_at=now())


def _finish_reconciled_entries(
    ctx: ExecContext,
    run: dict[str, Any],
    promoted_leaves: list[dict[str, Any]],
) -> bool:
    stop_reason = _store.read_stop_reason(ctx.run_dir, run)
    if stop_reason is not None:
        run["reconciliation"] = None
        _checkpoints.finalize_stopped(ctx.run_dir, run, stop_reason, on_event=ctx.on_event)
        return False
    run["reconciliation"] = None
    if _fail_from_remaining_terminal_leaf(ctx, run):
        _store.save_run_state(ctx.run_dir, run)
        return False
    run["status"] = "running"
    run["stop_reason"] = None
    for leaf in promoted_leaves:
        if _checkpoints.needs_after_checkpoint(run, leaf, run["node_states"][leaf["path"]]):
            _checkpoints.pause_at_leaf(ctx, run, leaf, kind="node_checkpoint", phase="after")
            _checkpoints.sync_cursor(run)
            _store.save_run_state(ctx.run_dir, run)
            return False
    _checkpoints.sync_cursor(run)
    _store.save_run_state(ctx.run_dir, run)
    return True


def refresh_tool_attempts(state, run, *, cancel=False):
    """Read the original provider handles outside the coordinator lock."""
    tools = {leaf["path"]: leaf for leaf in run["leaves"] if "capability" in leaf}
    return {entry["agent_run_id"]: tool_nodes.reconcile(state, run, tools[entry["node"]], entry,
                                                       refresh=True, cancel=cancel)
            for entry in _store.active_in_flight_list(run) if entry["node"] in tools}


def reconcile_in_flight_locked(ctx: ExecContext, run: dict[str, Any], observed=None) -> bool:
    """Reconcile pre-dispatched in-flight attempts after a lost parent without re-dispatching."""
    entries = _store.active_in_flight_list(run)
    if not entries:
        return True
    if "owner_clock" in run:
        _dispatch.discard_uncommitted_backfill_locked(ctx, run)
    leaves_by_path = {item["path"]: item for item in run["leaves"]}
    remaining_entries: list[dict[str, Any]] = []
    first_unreconciled: tuple[str, LeafOutcome] | None = None
    promoted_leaves: list[dict[str, Any]] = []
    for entry in entries:
        leaf = leaves_by_path.get(str(entry.get("node") or ""))
        if leaf is None:
            run["status"] = "needs_reconciliation"
            run["stop_reason"] = "In-flight record references an unknown workflow node"
            _store.save_run_state(ctx.run_dir, run)
            return False
        outcome = (observed or {}).get(entry["agent_run_id"]) or _inspect_reconcile_entry(ctx, run, entry, leaf)
        if outcome.needs_reconciliation:
            remaining_entries.append(entry)
            if first_unreconciled is None:
                first_unreconciled = (leaf["path"], outcome)
        elif outcome.status == "succeeded":
            _commit_promoted_leaf(ctx, run, leaf, outcome)
            promoted_leaves.append(leaf)
        else:
            _apply_observed_leaf_result(run, leaf["path"], outcome)
    _store.set_in_flight_leaves(run, remaining_entries)
    if first_unreconciled is not None:
        _record_reconciliation_locked(ctx, run, first_unreconciled[0], first_unreconciled[1])
        _store.save_run_state(ctx.run_dir, run)
        return False
    return _finish_reconciled_entries(ctx, run, promoted_leaves)


def commit_single_leaf_in_batch_locked(
    ctx: ExecContext,
    run: dict[str, Any],
    ticket: DispatchTicket,
    outcome: LeafOutcome,
    leaf_elapsed: float,
) -> None:
    """Atomically commit one finished leaf under .state.lock while siblings may still run."""
    leaf = ticket.leaf
    nstate = run["node_states"][leaf["path"]]
    if "capability" in leaf:
        nstate["tool_attempt"] = {"round": ticket.round_num, "input_dir": str(ticket.input_dir), "input_digest": ticket.input_digest,
                                 "agent_run_id": ticket.agent_run_id}
    nstate["elapsed_seconds"] = round(max(0.0, leaf_elapsed), 4)
    if outcome.needs_reconciliation:
        nstate["timeout_reason"] = outcome.timeout_reason
        _store.save_run_state(ctx.run_dir, run)
        return
    remaining_in_flight = [
        item for item in _store.active_in_flight_list(run) if item.get("node") != leaf["path"]
    ]
    _store.set_in_flight_leaves(run, remaining_in_flight)
    if outcome.status == "succeeded":
        _apply_observed_leaf_result(run, leaf["path"], outcome)
        _merge_advisory_blockers(ctx, run, leaf)
        _events.append_event(
            ctx.run_dir,
            "leaf_completed",
            {
                "node": leaf["path"],
                "short_node": leaf["short_path"],
                "round": run["round"],
                "agent_run_id": nstate["last_run_id"],
                "verdict": outcome.verdict,
                "input_digest": nstate["last_input_digest"],
                "output_sha256": outcome.output_sha256,
                "elapsed_seconds": nstate["elapsed_seconds"],
                "resource_meter": _events.leaf_resource_meter(run, leaf["path"]),
            },
            on_event=ctx.on_event,
        )
    else:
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
        _events.append_event(ctx.run_dir, "leaf_failed", event_details, on_event=ctx.on_event)
    _store.save_run_state(ctx.run_dir, run)


def _select_primary_failure(
    tickets: list[DispatchTicket],
    outcomes: dict[str, LeafOutcome],
) -> tuple[DispatchTicket, LeafOutcome] | None:
    failed = [
        (ticket, outcomes[ticket.leaf["path"]])
        for ticket in tickets
        if outcomes[ticket.leaf["path"]].status != "succeeded"
    ]
    if not failed:
        return None
    non_cancelled = [item for item in failed if item[1].status != "cancelled"]
    return non_cancelled[0] if non_cancelled else failed[0]


def _reset_aborted_siblings_for_reconciliation(
    run: dict[str, Any],
    tickets: list[DispatchTicket],
    outcomes: dict[str, LeafOutcome],
) -> None:
    """Restore healthy batch_abort-cancelled siblings to pending so recovery never bricks the DAG."""
    for ticket in tickets:
        outcome = outcomes[ticket.leaf["path"]]
        if outcome.status == "cancelled" and not outcome.needs_reconciliation and "capability" not in ticket.leaf:
            _store.reset_node_outcome(run["node_states"][ticket.leaf["path"]])


@dataclass(frozen=True)
class _BackfillRejection:
    """Pre-dispatch rejection encountered while sibling leaves in the window are still in flight."""

    leaf: dict[str, Any]
    status: str
    error: str
    timeout_reason: str | None = None
    flow_map_block: dict[str, Any] | None = None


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


def _match_rejected_leaf(candidates: list[dict[str, Any]], error_text: str) -> dict[str, Any]:
    for leaf in candidates:
        prefixes = (f"Autopilot leaf {leaf['path']} ", f"Autopilot leaf {leaf['path']}:")
        if error_text.startswith(prefixes):
            return leaf
    for leaf in candidates:
        if leaf["path"] in error_text:
            return leaf
    return candidates[0]


_LEAF_REJECTIONS = (FlowMapBlockError, PromptCapacityError, LeafAdmissionRejectionError)


def _admission_rejection(candidates: list[dict], error: ValueError) -> _BackfillRejection:
    if isinstance(error, LeafAdmissionRejectionError):
        leaf = next(item for item in candidates if item["path"] == error.leaf_path)
    else:
        leaf = _match_rejected_leaf(candidates, str(error))
    return _BackfillRejection(leaf=leaf, status="failed", error=str(error), flow_map_block=_flow_map_block_record(error))


def _record_pre_dispatch_failure_locked(
    ctx: ExecContext,
    run: dict[str, Any],
    rejection: _BackfillRejection,
) -> dict[str, Any]:
    leaf = rejection.leaf
    err = rejection.error[:MAX_SUMMARY_CHARS]
    nstate = run["node_states"][leaf["path"]]
    nstate["status"] = "failed"
    nstate["summary"] = err
    nstate["timeout_reason"] = rejection.timeout_reason
    if rejection.flow_map_block is not None:
        nstate["flow_map_block"] = dict(rejection.flow_map_block)
    run["stop_reason"] = f"Leaf {leaf['short_path']} {rejection.status}: {err}"
    event_details: dict[str, Any] = {
        "node": leaf["path"],
        "short_node": leaf["short_path"],
        "round": run["round"],
        "status": rejection.status,
        "error": err,
    }
    if rejection.timeout_reason is not None:
        event_details["timeout_reason"] = rejection.timeout_reason
    if rejection.flow_map_block is not None:
        event_details["flow_map_block"] = dict(rejection.flow_map_block)
    _events.append_event(ctx.run_dir, "leaf_failed", event_details, on_event=ctx.on_event)
    _settle_failure(ctx, run, leaf, rejection.timeout_reason, "before")
    return _store.save_run_state(ctx.run_dir, run)


def _pause_first_after_checkpoint_locked(
    ctx: ExecContext,
    run: dict[str, Any],
    tickets: list[DispatchTicket],
) -> bool:
    ticket_paths = {ticket.leaf["path"] for ticket in tickets}
    cursor = max(0, int(run.get("cursor", 0)))
    for leaf in run["leaves"][cursor:]:
        if leaf["path"] in ticket_paths and _checkpoints.needs_after_checkpoint(
            run, leaf, run["node_states"][leaf["path"]]
        ):
            _checkpoints.pause_at_leaf(ctx, run, leaf, kind="node_checkpoint", phase="after")
            _checkpoints.sync_cursor(run)
            _store.save_run_state(ctx.run_dir, run)
            return True
    return False


def _expire_run_if_due_locked(ctx: ExecContext, run: dict[str, Any]) -> bool:
    if run["status"] == "expired":
        return True
    return run.get("pending_decision") is not None and _checkpoints.expire_if_past_deadline(
        ctx.run_dir, run, ctx.clock, on_event=ctx.on_event
    )


def _finalize_window_failure_locked(
    ctx: ExecContext,
    run: dict[str, Any],
    window: _WindowResult,
) -> bool:
    if window.backfill_rejection is not None:
        _record_pre_dispatch_failure_locked(ctx, run, window.backfill_rejection)
        return True
    primary_failure = _select_primary_failure(window.tickets, window.outcomes)
    if primary_failure is None:
        return False
    fail_ticket, fail_outcome = primary_failure
    run["stop_reason"] = f"Leaf {fail_ticket.leaf['short_path']} {fail_outcome.status}: {fail_outcome.summary}"
    _settle_failure(ctx, run, fail_ticket.leaf, fail_outcome.timeout_reason, "after")
    _store.save_run_state(ctx.run_dir, run)
    return True


def _finalize_window_locked(
    ctx: ExecContext,
    run: dict[str, Any],
    window: _WindowResult,
) -> bool:
    """Finalize run state transitions deterministically after all leaves in a window settle."""
    run["execution_elapsed_seconds"] = round(
        float(run["execution_elapsed_seconds"]) + max(0.0, window.elapsed_seconds),
        4,
    )
    stop_reason = _store.read_stop_reason(ctx.run_dir, run)
    first_reconcile = next(
        (
            (ticket, window.outcomes[ticket.leaf["path"]])
            for ticket in window.tickets
            if window.outcomes[ticket.leaf["path"]].needs_reconciliation
        ),
        None,
    )
    if first_reconcile is not None:
        if stop_reason is None:
            _reset_aborted_siblings_for_reconciliation(run, window.tickets, window.outcomes)
        _record_reconciliation_locked(ctx, run, first_reconcile[0].leaf["path"], first_reconcile[1])
        _store.save_run_state(ctx.run_dir, run)
        return False
    if stop_reason is not None:
        run["reconciliation"] = None
        _checkpoints.finalize_stopped(ctx.run_dir, run, stop_reason, on_event=ctx.on_event)
        return False
    _store.set_in_flight_leaves(run, [])
    run["reconciliation"] = None
    if _expire_run_if_due_locked(ctx, run):
        _store.save_run_state(ctx.run_dir, run)
        return False
    if _finalize_window_failure_locked(ctx, run, window):
        return False
    run["status"] = "running"
    run["stop_reason"] = None
    if _pause_first_after_checkpoint_locked(ctx, run, window.tickets):
        return False
    _checkpoints.sync_cursor(run)
    _store.save_run_state(ctx.run_dir, run)
    return True


def _effective_max_concurrency(run: dict[str, Any]) -> int:
    """Force serial execution on runs lacking transitive dependency closure."""
    if run.get("dependency_graph_version") != 2:
        return 1
    config = run.get("config")
    budget = config.get("budget") if isinstance(config, dict) else None
    if not isinstance(budget, dict):
        raise ValueError("Autopilot run config and budget must be objects")
    raw_conc = budget.get("max_concurrency")
    if type(raw_conc) is not int or raw_conc < 1:
        return 1
    return raw_conc


def _round_projection(run):
    leaves = run["leaves"]
    cursor = _checkpoints.sync_cursor(run)
    if run.get("dependency_graph_version") != 2:
        # Historical receipts authorized only the serial cursor, independent of any later DAG metadata.
        leaves = [{**leaf, "depends_on": [leaves[i - 1]["path"]] if i else []} for i, leaf in enumerate(leaves)]
    completed = {leaf["path"]: {} for i, leaf in enumerate(leaves)
                 if i < cursor or run["node_states"][leaf["path"]]["status"] == "completed"}
    return kernel.RoundPlan(leaves), kernel.RoundFrame({}, _effective_max_concurrency(run), completed)


def _pending_after(run):
    return next((leaf for leaf in run["leaves"][run["cursor"]:]
                 if run["node_states"][leaf["path"]]["status"] == "completed"
                 and _checkpoints.needs_after_checkpoint(run, leaf, run["node_states"][leaf["path"]])), None)


def _gated_batch(ctx, run, ready, *, publish_gate):
    batch = []
    originals = {leaf["path"]: leaf for leaf in run["leaves"]}
    for node, _ in ready:
        # The historical serial edge is scheduling metadata. Dispatch uses the original receipt and prompt.
        leaf = originals[node["path"]]
        gate = None
        if "capability" not in leaf and not leaf["readonly_safe"]:
            gate = "workspace_handoff_required"
        elif _checkpoints.external_action(run, leaf) and run["node_states"][leaf["path"]]["before_approved_round"] < run["round"]:
            gate = "external_action"
        elif _checkpoints.needs_before_checkpoint(run, leaf, run["node_states"][leaf["path"]]):
            gate = "node_checkpoint"
        if gate:
            if not batch and publish_gate:
                _checkpoints.pause_at_leaf(ctx, run, leaf, kind=gate, phase="before")
                _store.save_run_state(ctx.run_dir, run)
            break
        batch.append(leaf)
    return batch


def _prepare_batch_locked(ctx, run, batch, window_started):
    if not batch:
        return [], None
    try:
        tickets = _dispatch.prepare_tickets_locked(ctx, run, batch, verify_leaves=verify_dispatch_leaves,
                                                   window_started=window_started)
    except _LEAF_REJECTIONS as error:
        return [], _admission_rejection(batch, error)
    if tickets is None:
        return [], _BackfillRejection(batch[0], "budget_exhausted", "Autopilot execution wall_seconds budget exhausted",
                                      timeout_reason="wall_timeout")
    return tickets, None


def _advance_round_boundary(ctx, run):
    while run["status"] == "running":
        cursor = _checkpoints.sync_cursor(run)
        if cursor >= len(run["leaves"]):
            run = _checkpoints.finish_round_or_loop(ctx, run)
            continue
        if _fail_from_remaining_terminal_leaf(ctx, run):
            return _store.save_run_state(ctx.run_dir, run)
        if pending := _pending_after(run):
            _checkpoints.pause_at_leaf(ctx, run, pending, kind="node_checkpoint", phase="after")
            return _store.save_run_state(ctx.run_dir, run)
        break
    return run


def _open_round(ctx: ExecContext, run_id: str, observed=None) -> dict[str, Any]:
    """Reconcile original attempts and handle committed boundaries before opening a frame."""
    with _store.state_lock(ctx.run_dir):
        _, run = _store.load_run_state(ctx.state, run_id)
        if _checkpoints.expire_if_past_deadline(ctx.run_dir, run, ctx.clock, on_event=ctx.on_event):
            return _store.save_run_state(ctx.run_dir, run)
        if (
            run["status"] not in TERMINAL_STATUSES
            and _store.active_in_flight_list(run)
            and not reconcile_in_flight_locked(ctx, run, observed)
        ):
            _, latest = _store.load_run_state(ctx.state, run_id)
            return latest
        stop_reason = _store.read_stop_reason(ctx.run_dir, run)
        if stop_reason is not None and run["status"] not in TERMINAL_STATUSES:
            return _checkpoints.finalize_stopped(ctx.run_dir, run, stop_reason, on_event=ctx.on_event)
        return _advance_round_boundary(ctx, run)


def _isolated_review_failure(run: dict, outcome: LeafOutcome) -> bool:
    return (
        outcome.status in ("failed", "timed_out") and not outcome.needs_reconciliation
        and outcome.timeout_reason != "wall_timeout"
        and all(leaf["readonly_safe"] and leaf["role"] == "reviewer" and not leaf["depends_on"] for leaf in run["leaves"])
    )


def _settle_ticket(ctx, run_id, outcomes, ticket, result):
    if result.draining:
        # Publication or settlement failed. Reconcile the original in-flight identities on reopen.
        return kernel.NodeEffects()
    if result.sent:
        outcome, elapsed = result.result()
    else:
        outcome = LeafOutcome(status="cancelled", summary="stopped before leaf dispatch", verdict=None,
                              output_sha256=None, response_excerpt=None)
        elapsed = 0.0
    outcomes[ticket.path] = outcome
    with _store.state_lock(ctx.run_dir):
        _, latest = _store.load_run_state(ctx.state, run_id)
        commit_single_leaf_in_batch_locked(ctx, latest, ticket.payload, outcome, elapsed)
        if outcome.status != "succeeded" or outcome.needs_reconciliation:
            if _isolated_review_failure(latest, outcome):
                return kernel.NodeEffects(blocked=[ticket.path])
            return kernel.NodeEffects(blocked=[ticket.path], control=kernel.RoundControl("failed", outcome.summary, ticket.path))
    # Check after-gates under the next reservation lock. Already booked independent tickets keep their identities.
    return kernel.NodeEffects({ticket.path: {}})


class _RoundWindow:
    def __init__(self, ctx: ExecContext, opening: dict):
        self.ctx = ctx
        self.run_id = opening["run_id"]
        self.plan, self.frame = _round_projection(opening)
        self.started: float | None = None
        self.tickets: list[DispatchTicket] = []
        self.outcomes: dict[str, LeafOutcome] = {}
        self.rejection: _BackfillRejection | None = None

    def reserve(self, ready):
        with _store.state_lock(self.ctx.run_dir):
            _, run = _store.load_run_state(self.ctx.state, self.run_id)
            if run["status"] != "running" or _store.read_stop_reason(self.ctx.run_dir, run) is not None:
                return kernel.Reservation(effects=kernel.NodeEffects(control=kernel.RoundControl("stopped")))
            _checkpoints.sync_cursor(run)
            if _pending_after(run) or _first_failed_or_cancelled_remaining_leaf(run):
                return kernel.Reservation(effects=kernel.NodeEffects(control=kernel.RoundControl("paused")))
            batch = _gated_batch(self.ctx, run, ready, publish_gate=not self.tickets)
            if batch and self.started is not None and not self.frame.active:
                # Persist a finished span before another serial booking can survive driver loss.
                run["execution_elapsed_seconds"] = round(run["execution_elapsed_seconds"] + self.elapsed(), 4)
                _store.save_run_state(self.ctx.run_dir, run)
                self.started = None
            tickets, self.rejection = _prepare_batch_locked(self.ctx, run, batch, self.started)
            if not tickets:
                signal = kernel.RoundControl("failed" if self.rejection else "paused")
                return kernel.Reservation(effects=kernel.NodeEffects(control=signal))
            if self.started is None:
                self.started = measure_tick(self.ctx.clock)
            self.tickets.extend(tickets)
            return kernel.Reservation([kernel.Ticket(ticket.leaf["path"], ticket) for ticket in tickets])

    def elapsed(self):
        return max(0.0, measure_tick(self.ctx.clock) - self.started) if self.started is not None else 0.0

    def dispatch(self, ticket, stop_requested):
        return _dispatch.execute_dispatch_unlocked(self.ctx, ticket.payload, stop_requested=stop_requested)

    def control(self):
        if _store.stop_flag_present(self.ctx.run_dir):
            return kernel.RoundControl("stopped", "stopped by operator")
        return kernel.RoundControl()

    def execute(self):
        result = kernel.run_round(self.plan, self.frame, reserve=self.reserve, dispatch=self.dispatch,
                                  settle=partial(_settle_ticket, self.ctx, self.run_id, self.outcomes), control=self.control)
        window = _WindowResult(self.tickets, self.outcomes, self.elapsed(), self.rejection)
        return _finish_round_execution(self.ctx, self.run_id, window, result)


def _finish_round_execution(ctx, run_id, window, result):
    with _store.state_lock(ctx.run_dir):
        _, latest = _store.load_run_state(ctx.state, run_id)
        if not window.tickets and latest["status"] != "running" and not _store.read_stop_reason(ctx.run_dir, latest):
            return False, latest
        keep_going = _finalize_window_locked(ctx, latest, window)
        if keep_going and result.status == "unresolved":
            latest.update(status="failed", stop_reason="Autopilot DAG reached a state with no runnable leaves", finished_at=now())
            return False, _store.save_run_state(ctx.run_dir, latest)
        _, final_doc = _store.load_run_state(ctx.state, run_id)
        return keep_going, final_doc


class AdvanceInProgress(ValueError):
    """Another driver holds the original run advance lock."""


def _validate_retryable_run_locked(ctx: ExecContext, run: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    run_id = str(run["run_id"])
    if run["status"] != "failed":
        raise ValueError(f"Cannot retry failed leaves for run {run_id}: status is {run['status']!r}, expected 'failed'")
    if _store.active_in_flight_list(run) or run.get("reconciliation") is not None:
        raise ValueError("Cannot retry failed leaves while unreconciled or in-flight attempts exist")
    if "owner_clock" in run:
        raise ValueError("Cannot retry failed leaves on an owner-receipts run")
    if _store.read_stop_reason(ctx.run_dir, run) is not None:
        raise ValueError("Cannot retry failed leaves on a stopped run")
    _store.bind_frozen_review_requirements(ctx.run_dir, run)
    retryable: list[dict[str, Any]] = []
    completed: list[dict[str, Any]] = []
    for leaf in run["leaves"]:
        status = run["node_states"][leaf["path"]]["status"]
        if status in ("failed", "cancelled"):
            if "capability" in leaf or not leaf.get("readonly_safe", False):
                raise ValueError(f"Cannot retry non-readonly or tool leaf {leaf['path']}")
            retryable.append(leaf)
        elif status == "completed":
            completed.append(leaf)
    if not retryable:
        raise ValueError(f"Run {run_id} has no failed leaves eligible for retry")
    return retryable, completed


def _verify_retry_target(ctx: ExecContext, run: dict, path: str) -> None:
    node = run["node_states"][path]
    attempt, digest = node.get("last_run_id"), node.get("last_input_digest")
    try:
        record = agent_sources.record(ctx.state, run["project"], attempt)
    except (OSError, ValueError) as error:
        raise ValueError(f"Cannot retry {path}: native attempt {attempt} is unavailable: {error}") from error
    status = record.get("status")
    if (not digest or record.get("input_digest") != digest or record.get("kind") != "composition-agent-run"
            or status not in ("failed", "timed_out")):
        raise ValueError(f"Cannot retry {path}: native attempt {attempt} lacks a matching terminal failure (status={status})")


def _prepare_retry_failed_locked(ctx: ExecContext, run_id: str) -> None:
    with _store.state_lock(ctx.run_dir):
        _, run = _store.load_run_state(ctx.state, run_id)
        retryable, completed = _validate_retryable_run_locked(ctx, run)
        for leaf in retryable:
            _verify_retry_target(ctx, run, leaf["path"])
        for leaf in completed:
            if _store.live_runner_outcome(ctx, run, leaf["path"]) is None:
                _receipts.verify_leaf(ctx.state, run, leaf, require_policy=True)
        for leaf in retryable:
            node = run["node_states"][leaf["path"]]
            _store.reset_node_outcome(node)
            node.pop("timeout_grant", None)
        run["status"] = "running"
        run["stop_reason"] = None
        run["finished_at"] = None
        _checkpoints.sync_cursor(run)
        _store.save_run_state(ctx.run_dir, run)
        _events.append_event(
            ctx.run_dir,
            "failed_leaves_retried",
            {
                "round": run["round"],
                "retried_leaves": [leaf["path"] for leaf in retryable],
                "preserved_completed_leaves": [
                    {"node": leaf["path"], "agent_run_id": run["node_states"][leaf["path"]].get("last_run_id")}
                    for leaf in completed
                ],
            },
            on_event=ctx.on_event,
        )


def drive_run(ctx: ExecContext, run_id: str, *, retry_failed: bool = False) -> dict[str, Any]:
    """Drive a run under .advance.lock, releasing .state.lock during every leaf execution."""
    try:
        advance_ctx = _store.advance_lock(ctx.run_dir)
        advance_ctx.__enter__()
    except BlockingIOError as error:
        raise AdvanceInProgress(f"Autopilot run {run_id} is currently advancing in another process") from error
    try:
        try:
            if retry_failed:
                _prepare_retry_failed_locked(ctx, run_id)
            observed = {}
            if (ctx.run_dir / "tool-grant.json").exists():
                _, opening = _store.load_run_state(ctx.state, run_id)
                observed = refresh_tool_attempts(ctx.state, opening, cancel=_store.stop_flag_present(ctx.run_dir))
            while True:
                opening = _open_round(ctx, run_id, observed)
                observed = {}
                if opening["status"] != "running":
                    return opening
                keep_going, latest = _RoundWindow(ctx, opening).execute()
                if not keep_going:
                    return latest
        finally:
            advance_ctx.__exit__(None, None, None)
    finally:
        finalize_stopping_if_idle(ctx, run_id)
