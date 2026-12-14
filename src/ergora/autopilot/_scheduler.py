"""DAG dependency extraction, bounded parallel scheduling, reconciliation, and driver loop."""

from __future__ import annotations

import time
import uuid
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ergora.agents import flow_map
from ergora.agents import runs as agent_runs
from ergora.autopilot import (
    _agent_receipts,
    _checkpoints,
    _dispatch,
    _events,
    _provenance,
    _receipts,
    _store,
    _workspace,
    profiles,
    specialist_selection,
    tool_nodes,
)
from ergora.autopilot._dispatch import FlowMapBlockError, LeafAdmissionRejectionError
from ergora.autopilot._rounds import revision_leaves
from ergora.autopilot._types import (
    MAX_SUMMARY_CHARS,
    SUPPORTED_INSTANCE_KINDS,
    TERMINAL_STATUSES,
    AutopilotConflictError,
    DispatchTicket,
    ExecContext,
    LeafOutcome,
    RunVerificationPolicy,
    current_epoch,
    measure_tick,
)
from ergora.definitions import workflows as workflow_definitions
from ergora.definitions.graph_contracts import fixed_check_review
from ergora.definitions.workflows import PromptCapacityError
from ergora.evidence import agent_sources
from ergora.graph import kernel
from ergora.storage.assets import canonical_sha256, is_link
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


def _is_legacy_serial_run(run: dict[str, Any]) -> bool:
    return (
        run.get("dependency_graph_version") != 2
        and "owner_clock" not in run
        and not run["config"].get("workspace_dir")
    )


def _verify_frozen_leaf_dependencies(
    manifest: dict[str, Any], run: dict[str, Any], *, complete: bool = True, check_edges: bool = True,
) -> list[dict[str, Any]]:
    specialist_selection.verify_frozen_selection(manifest, run, extract_leaves)
    graph = extract_leaves(manifest["composition"])
    active = {leaf["path"] for leaf in run["leaves"]}
    skipped = [leaf["path"] for leaf in graph if leaf["path"] not in active]
    if complete and skipped:
        agents = {
            item["path"]: item
            for item in manifest["composition"]["instances"]
            if item["kind"] in {"agent", "tool"}
        }
        allowed = (
            specialist_selection.historical_selection(run, agents, manifest["manifest"]["root"]).skipped_paths
            if run["config"].get("specialist_groups")
            else set()
        )
        if set(skipped) != allowed:
            raise ValueError(f"Autopilot run {run['run_id']} leaves do not match the frozen manifest selection")
    resolved = filter_specialist_leaves(graph, skipped)
    resolved_by_path = {leaf["path"]: leaf for leaf in resolved}
    if active != resolved_by_path.keys():
        raise ValueError(f"Autopilot run {run['run_id']} leaves differ from its frozen graph")
    if check_edges:
        for saved in run["leaves"]:
            if saved.get("depends_on") != resolved_by_path[saved["path"]]["depends_on"]:
                raise ValueError(f"Autopilot leaf {saved['path']} dependencies differ from its frozen graph")
    elif [leaf["path"] for leaf in run["leaves"]] != [leaf["path"] for leaf in resolved]:
        raise ValueError(f"Historical Autopilot run {run['run_id']} leaf order differs from its frozen manifest")
    if complete and isinstance(manifest.get("path"), str):
        _store.verify_admitted_agent_membership(Path(manifest["path"]).parent, run, resolved, complete=True)
    return resolved


def verify_dispatch_leaves(
    manifest: dict[str, Any], run: dict[str, Any], selected: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Verify frozen specialist selection, membership, and leaf dependencies against the frozen manifest."""
    legacy_serial = _is_legacy_serial_run(run)
    resolved = _verify_frozen_leaf_dependencies(manifest, run, complete=True, check_edges=not legacy_serial)
    if "owner_clock" not in run:
        return selected
    paths = [leaf["path"] for leaf in run["leaves"]]
    if paths != [leaf["path"] for leaf in resolved]:
        raise ValueError("Owner-backed Autopilot leaf order differs from its frozen graph")
    by_path = {leaf["path"]: leaf for leaf in resolved}
    return [by_path[leaf["path"]] for leaf in selected]


def _apply_observed_leaf_result(
    run: dict[str, Any],
    leaf_path: str,
    outcome: LeafOutcome,
) -> None:
    nstate = run["node_states"][leaf_path]
    if outcome.workspace_receipt is not None:
        nstate.update(workspace_receipt=outcome.workspace_receipt, workspace_artifact=outcome.workspace_artifact,
                      last_round_start_head=outcome.workspace_receipt["round_start_head"])
        # A changed trial HEAD requires independent native process cleanup.
        if (not nstate.get("used_custom_runner") and outcome.workspace_receipt.get("native_interruption")
                and _workspace.verified_clean(outcome.workspace_receipt) and "workspace_round" in nstate):
            nstate["workspace_round"]["interrupted_head"] = outcome.workspace_receipt["round_end_head"]
    if outcome.status == "succeeded":
        nstate["status"] = "completed"
        nstate["completed_round"] = run["round"]
        nstate["summary"] = outcome.summary
        nstate["response_excerpt"] = outcome.response_excerpt
        nstate["verdict"] = outcome.verdict
        nstate["output_sha256"] = outcome.output_sha256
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
        if outcome.failure_kind is not None:
            nstate["failure_kind"] = outcome.failure_kind
        else:
            nstate.pop("failure_kind", None)
        if outcome.failure_diagnostic is not None:
            nstate["failure_diagnostic"] = dict(outcome.failure_diagnostic)
        else:
            nstate.pop("failure_diagnostic", None)


def _verification_policy_for_entry(run: dict[str, Any], leaf: dict, entry: dict[str, Any]) -> RunVerificationPolicy:
    grant = entry.get("grant_sha256")
    if (_agent_receipts.requires_mcp_receipt(run, leaf) or "grant_sha256" in run["node_states"][leaf["path"]]) and (
            not grant or grant != run["node_states"][leaf["path"]].get("grant_sha256")):
        raise ValueError(f"{leaf['path']}: missing or mismatched Task MCP reservation")
    return replace(
        _agent_receipts.host_verification_policy(run, leaf, entry),
        has_leaf_timeout_cap=bool(entry.get("has_leaf_timeout_cap", False)),
        require_repo_view=_agent_receipts.requires_candidate_repo_view(run, leaf),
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
    if observed and agent_run_id in observed:
        outcome = observed[agent_run_id]
    elif "capability" in leaf:
        outcome = tool_nodes.reconcile(state, run, leaf, entry)
    else:
        outcome = _dispatch.inspect_verified_leaf_outcome(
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
            if latest["status"] == "stopping":
                if _workspace.has_pending_acceptance_artifacts(ctx.run_dir):
                    return
                unresolved = {entry["node"] for entry in _store.active_in_flight_list(latest)}
                cfg = latest.get("config") or {}
                if any(
                    leaf["path"] in unresolved
                    and ("capability" in leaf or _workspace.workspace_authorized(cfg, leaf))
                    for leaf in (latest.get("leaves") or ())
                ):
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


def _entry_capture_key(run_dir: Path, entry: dict[str, Any]) -> str | None:
    agent_run_id = str(entry.get("agent_run_id") or "")
    ws_root = run_dir / "artifacts" / "workspace"
    blocks_tree = _checkpoints._tree_generations(run_dir / "artifacts" / "blocks")
    if blocks_tree is None:
        return None
    return canonical_sha256({
        "agent_run_id": agent_run_id,
        "round": entry.get("round"),
        "workspace_dir": entry.get("workspace_dir"),
        "round_start_head": entry.get("round_start_head"),
        "receipt_gen": _checkpoints._file_generation(ws_root / f"ws-{agent_run_id}.receipt.json"),
        "artifact_gen": _checkpoints._file_generation(ws_root / f"ws-{agent_run_id}.md"),
        "blocks_tree": blocks_tree,
        "pending_acc": _workspace.has_pending_acceptance_artifacts(run_dir),
    })


def _preverify_entry_workspace_capture_unlocked(
    run_dir: Path, leaf: dict[str, Any], entry: dict[str, Any],
) -> tuple[str | None, tuple[dict[str, Any], dict[str, Any]] | None, str | None]:
    agent_run_id = str(entry.get("agent_run_id") or "")
    key = _entry_capture_key(run_dir, entry)
    try:
        loaded = _workspace.load_verified_round_capture(
            run_dir,
            instance=leaf["path"],
            agent_run_id=agent_run_id,
            expected_round=entry.get("round"),
            expected_workspace_dir=entry.get("workspace_dir"),
            expected_start_head=entry.get("round_start_head", _workspace._UNSET),
        )
        return key, loaded, None
    except (OSError, ValueError) as error:
        return key, None, str(error)


def _needs_capture_reconcile_outcome(msg: str) -> LeafOutcome:
    return LeafOutcome(
        status="needs_reconciliation",
        summary=msg,
        verdict=None,
        output_sha256=None,
        response_excerpt=None,
        needs_reconciliation=True,
        error=msg,
    )


def _load_or_match_capture(
    ctx: ExecContext, leaf: dict[str, Any], entry: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    agent_run_id = str(entry.get("agent_run_id") or "")
    pre_map = ctx.preverified_captures if isinstance(ctx.preverified_captures, dict) else None
    pre_cap = pre_map.get("settlement_capture") if pre_map is not None else None
    if isinstance(pre_cap, tuple) and len(pre_cap) == 3:
        key, loaded, err = pre_cap
        if key != _entry_capture_key(ctx.run_dir, entry):
            raise _checkpoints.PreverifyStaleError(f"Workspace capture changed during settlement for {leaf['path']}")
        if err is not None or loaded is None:
            raise ValueError(err or "verified host capture unavailable")
        return loaded
    return _workspace.load_verified_round_capture(
        ctx.run_dir,
        instance=leaf["path"],
        agent_run_id=agent_run_id,
        expected_round=entry.get("round"),
        expected_workspace_dir=entry.get("workspace_dir"),
        expected_start_head=entry.get("round_start_head", _workspace._UNSET),
    )


def _require_workspace_capture(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    entry: dict[str, Any],
    outcome: LeafOutcome,
) -> LeafOutcome:
    if not _workspace.workspace_authorized(run["config"], leaf) or outcome.needs_reconciliation:
        return outcome
    agent_run_id = str(entry.get("agent_run_id") or "")
    if outcome.status != "succeeded":
        if not entry.get("used_custom_runner"):
            ws_dir = Path(entry["workspace_dir"]) if isinstance(entry.get("workspace_dir"), str) else None
            protocol = ctx.state.root / "runs" / f"{agent_run_id}.protocol"
            if not _workspace.cleanup_workspace_scratch_dir(protocol, cwd=ws_dir):
                msg = f"{outcome.summary}; workspace scratch HOME cleanup is unconfirmed"
                return replace(outcome, needs_reconciliation=True, summary=msg, error=msg)
        return outcome
    try:
        receipt, artifact = _load_or_match_capture(ctx, leaf, entry)
    except (OSError, ValueError) as error:
        return _needs_capture_reconcile_outcome(
            f"Original workspace attempt {agent_run_id} lacks verified host capture: {error}"
        )
    acc = receipt.get("acceptance_check")
    if (isinstance(acc, dict) and acc.get("needs_reconciliation")) or _workspace.has_pending_acceptance_artifacts(ctx.run_dir):
        return _needs_capture_reconcile_outcome(
            f"Original workspace attempt {agent_run_id} has unconfirmed acceptance_command cleanup; reconciliation required"
        )
    return replace(outcome, workspace_receipt=receipt, workspace_artifact=artifact)


def _recover_writer(ctx, run, entry, leaf, outcome):
    """Under the advance lock, confirm cleanup before inspecting the surviving workspace."""
    if outcome.status not in ("failed", "timed_out", "running") or _store.read_stop_reason(ctx.run_dir, run):
        return outcome
    aid = entry["agent_run_id"]
    ok, detail = _workspace.reconcile_stopped_writer(ctx.state, run, entry)
    if not ok:
        return _needs_capture_reconcile_outcome(detail)
    try:
        workspace = Path(entry["workspace_dir"])
        if outcome.status == "running":
            agent_runs.record_interrupted_attempt(ctx.state, run["project"], aid, entry["input_digest"])
            outcome = LeafOutcome("failed", "Writer interrupted after dispatch", None, None, None)
        root = ctx.run_dir / "artifacts" / "workspace"
        if (root / f"ws-{aid}.md").exists() or (root / f"ws-{aid}.receipt.json").exists():
            receipt, artifact = _load_or_match_capture(ctx, leaf, entry)
        else:
            grant = entry.get("timeout_grant") or {}
            remaining = min(90.0, _dispatch._remaining_wall_seconds(run, ctx),
                            entry["window_deadline"] - measure_tick(ctx.clock),
                            grant.get("deadline_epoch", float("inf")) - current_epoch(ctx.clock))
            if remaining <= 0:
                return outcome
            with _workspace.workspace_lock(workspace):
                receipt, artifact = _workspace.capture_round_evidence(ctx.run_dir, workspace, _workspace.CaptureRequest(
                    instance=leaf["path"], agent_run_id=aid, round_num=entry["round"],
                    baseline_head=entry["workspace_baseline_head"], round_start_head=entry["round_start_head"],
                    evidence_drop_dir=Path(entry["round_evidence_dir"]), expected_identity=entry["workspace_identity"],
                    expected_drop_identity=entry["round_evidence_identity"], slice_policy=run["admission"].get("slice_policy"),
                    interrupted_status=outcome.status, deadline=time.monotonic() + remaining,
                    stop_requested=lambda: _store.stop_flag_present(ctx.run_dir),
                ))
        return replace(outcome, workspace_receipt=receipt, workspace_artifact=artifact)
    except _workspace.NoSurvivingWork:
        return outcome
    except (KeyError, OSError, ValueError, _workspace.CaptureStoppedError, _workspace.CaptureTimeoutError) as error:
        return _needs_capture_reconcile_outcome(f"Interrupted workspace capture unavailable: {error}")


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
    if _workspace.workspace_authorized(run["config"], leaf) and not entry.get("used_custom_runner"):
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
    if _workspace.workspace_authorized(run["config"], leaf):
        return outcome.status in ("failed", "timed_out")
    return outcome.status == "failed" and (
        outcome.failure_kind in _agent_receipts.HOST_VALIDATION_FAILURE_KINDS or _dispatch.transport_drop(outcome.summary)
    )


def _commit_recovered_failed_leaf(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    outcome: LeafOutcome,
) -> float:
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
        _events.append_event(ctx.run_dir, "leaf_failed", event_details, on_event=ctx.on_event)
    return float(nstate["elapsed_seconds"])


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


def _commit_promoted_leaf(
    ctx: ExecContext, run: dict[str, Any], leaf: dict[str, Any], outcome: LeafOutcome,
) -> float:
    if "capability" in leaf:
        attempt = next(entry for entry in _store.active_in_flight_list(run) if entry["node"] == leaf["path"])
        run["node_states"][leaf["path"]]["tool_attempt"] = attempt.copy()
    nstate = run["node_states"][leaf["path"]]
    if outcome.elapsed_seconds is not None:
        nstate["elapsed_seconds"] = round(max(0.0, float(outcome.elapsed_seconds)), 4)
    elif type(nstate.get("elapsed_seconds")) not in (int, float) or float(nstate["elapsed_seconds"]) < 0:
        nstate["elapsed_seconds"] = 0.0
    _apply_observed_leaf_result(run, leaf["path"], outcome)
    _merge_advisory_blockers(ctx, run, leaf)
    event_row = _events.append_leaf_completed_event(
        ctx.run_dir,
        _build_leaf_completed_event_details(run, leaf, nstate, outcome, reconciled=True),
        on_event=ctx.on_event,
    )
    recorded_elapsed = (event_row.get("details") or {}).get("elapsed_seconds")
    if isinstance(recorded_elapsed, int | float) and not isinstance(recorded_elapsed, bool) and recorded_elapsed >= 0.0:
        nstate["elapsed_seconds"] = round(float(recorded_elapsed), 4)
    return float(nstate["elapsed_seconds"])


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


def _retry_transport_failures(ctx, run) -> bool:
    """One automatic read-only retry per round, retaining both original deadline clocks."""
    if "owner_clock" in run or _dispatch._remaining_wall_seconds(run, ctx) <= 0:
        return False
    failed = [(leaf, run["node_states"][leaf["path"]]) for leaf in run["leaves"]
              if run["node_states"][leaf["path"]]["status"] in ("failed", "cancelled")]
    for leaf, node in failed:
        grant = node.get("timeout_grant") or {}
        if not (
            leaf["readonly_safe"] and "capability" not in leaf and node["status"] == "failed"
            and not node.get("failure_kind") and not node.get("timeout_reason")
            and _dispatch.transport_drop(node.get("summary") or "")
            and node.get("transport_retry_round") != run["round"]
            and grant.get("deadline", 0) > measure_tick(ctx.clock)
            and grant.get("deadline_epoch", 0) > current_epoch(ctx.clock)
        ):
            return False
    for leaf, node in failed:
        _events.append_event(ctx.run_dir, "transport_retry", {
            "node": leaf["path"], "round": run["round"], "agent_run_id": node["last_run_id"],
        }, on_event=ctx.on_event)
        _store.reset_node_outcome(node)
        node["transport_retry_round"] = run["round"]
    return bool(failed)


def _fail_from_remaining_terminal_leaf(ctx, run: dict[str, Any]) -> bool:
    prior_fail = _first_failed_or_cancelled_remaining_leaf(run)
    if prior_fail is None:
        return False
    if _retry_transport_failures(ctx, run):
        _store.save_run_state(ctx.run_dir, run)
        return False
    leaf, nstate = prior_fail
    run["stop_reason"] = f"Leaf {leaf['short_path']} {nstate['status']}: {nstate.get('summary') or nstate['status']}"
    _settle_failure(ctx, run, leaf, (nstate.get("timeout_reason"), nstate.get("failure_kind")), "after")
    return True


def _settle_failure(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    failure: tuple[str | None, str | None],
    phase: str,
) -> None:
    timeout_reason, failure_kind = failure
    if failure_kind == _agent_receipts.INVALID_TRIAL_FEEDBACK:
        run.pop("stagnation_advisory", None)
    if failure_kind == _provenance.QUOTA_DECISION_KIND:
        _checkpoints.pause_at_leaf(ctx, run, leaf, kind=_provenance.QUOTA_DECISION_KIND, phase=phase)
        run["finished_at"] = None
    elif timeout_reason == "wall_timeout":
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


def refresh_workspace_attempts(state: State, run: dict[str, Any], *, cancel: bool = False) -> dict[str, LeafOutcome]:
    """Verify termination and scratch cleanup for in-flight workspace writers outside .state.lock."""
    if not cancel:
        return {}
    cfg = run.get("config") or {}
    writers = {
        leaf["path"]: leaf for leaf in (run.get("leaves") or ()) if _workspace.workspace_authorized(cfg, leaf)
    }
    observed: dict[str, LeafOutcome] = {}
    for entry in _store.active_in_flight_list(run):
        if entry.get("node") not in writers:
            continue
        ok, detail = _workspace.reconcile_stopped_writer(state, run, entry)
        observed[str(entry["agent_run_id"])] = LeafOutcome(
            status="cancelled" if ok else "lost_parent",
            summary=detail,
            verdict=None,
            output_sha256=None,
            response_excerpt=None,
            needs_reconciliation=not ok,
            error=None if ok else detail,
        )
    run_id = str(run.get("run_id") or "")
    if run_id:
        run_dir = state.root / "autopilot" / "runs" / run_id
        acc_ok, acc_detail = _workspace.reconcile_run_acceptance_artifacts(run_dir)
        if not acc_ok:
            observed["__acceptance_cleanup__"] = LeafOutcome(
                status="lost_parent",
                summary=acc_detail,
                verdict=None,
                output_sha256=None,
                response_excerpt=None,
                needs_reconciliation=True,
                error=acc_detail,
            )
    return observed


def _apply_reconciled_outcome(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    outcome: LeafOutcome,
) -> tuple[list[dict[str, Any]], list[float]]:
    if outcome.status == "succeeded":
        return [leaf], [_commit_promoted_leaf(ctx, run, leaf, outcome)]
    if _is_retryable_recovered_failure(run, leaf, outcome):
        return [], [_commit_recovered_failed_leaf(ctx, run, leaf, outcome)]
    _apply_observed_leaf_result(run, leaf["path"], outcome)
    return [], []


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
    promoted_durations: list[float] = []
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
        else:
            leaves_add, dur_add = _apply_reconciled_outcome(ctx, run, leaf, outcome)
            promoted_leaves.extend(leaves_add)
            promoted_durations.extend(dur_add)
    if "pending_window_seconds" in run:
        promoted_durations.append(run.pop("pending_window_seconds"))
    if promoted_durations:
        # Charge recovered parallel batch wall time ONCE (max of overlapping sibling durations), never summed.
        run["execution_elapsed_seconds"] = round(
            float(run.get("execution_elapsed_seconds", 0.0)) + max(promoted_durations), 4,
        )
    _store.set_in_flight_leaves(run, remaining_entries)
    if first_unreconciled is not None:
        _checkpoints.record_reconciliation(ctx, run, first_unreconciled[0], first_unreconciled[1].summary, first_unreconciled[1].status)
        _store.save_run_state(ctx.run_dir, run)
        return False
    return _finish_reconciled_entries(ctx, run, promoted_leaves)


def commit_single_leaf_in_batch_locked(
    ctx: ExecContext,
    run: dict[str, Any],
    ticket: DispatchTicket,
    outcome: LeafOutcome,
    leaf_elapsed: float,
) -> LeafOutcome:
    """Atomically commit one finished leaf under .state.lock while siblings may still run."""
    leaf = ticket.leaf
    nstate = run["node_states"][leaf["path"]]
    if "capability" in leaf:
        nstate["tool_attempt"] = {"round": ticket.round_num, "input_dir": str(ticket.input_dir), "input_digest": ticket.input_digest,
                                 "agent_run_id": ticket.agent_run_id}
    nstate["elapsed_seconds"] = round(max(0.0, leaf_elapsed), 4)
    in_flight = _store.active_in_flight_list(run)
    entry = next((item for item in in_flight if item.get("node") == leaf["path"]), None)
    if entry is not None:
        outcome = _require_workspace_capture(ctx, run, leaf, entry, outcome)
    if outcome.needs_reconciliation:
        nstate["timeout_reason"] = outcome.timeout_reason
        _store.save_run_state(ctx.run_dir, run)
        return outcome
    remaining_in_flight = [
        item for item in in_flight if item.get("node") != leaf["path"]
    ]
    # Persist overlapping wall time with the node. Normal finalization replaces this
    # checkpoint with the full window charge, recovery consumes it exactly once.
    run["pending_window_seconds"] = max(run.get("pending_window_seconds", 0.0), nstate["elapsed_seconds"])
    _store.set_in_flight_leaves(run, remaining_in_flight)
    if outcome.status == "succeeded":
        _apply_observed_leaf_result(run, leaf["path"], outcome)
        _merge_advisory_blockers(ctx, run, leaf)
        _events.append_leaf_completed_event(
            ctx.run_dir,
            _build_leaf_completed_event_details(run, leaf, nstate, outcome),
            on_event=ctx.on_event,
        )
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
        _events.append_event(ctx.run_dir, "leaf_failed", event_details, on_event=ctx.on_event)
    _store.save_run_state(ctx.run_dir, run)
    return outcome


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
    if rejection.status == "needs_reconciliation":
        _checkpoints.record_reconciliation(ctx, run, leaf["path"], err)
        return _store.save_run_state(ctx.run_dir, run)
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
    _settle_failure(ctx, run, leaf, (rejection.timeout_reason, None), "before")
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
        _store.save_run_state(ctx.run_dir, run)
        return True
    return (
        run.get("pending_decision") is not None
        and _checkpoints.expire_if_past_deadline(ctx.run_dir, run, ctx.clock, on_event=ctx.on_event) is not None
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
    if primary_failure is None or _retry_transport_failures(ctx, run):
        return False
    fail_ticket, fail_outcome = primary_failure
    run["stop_reason"] = f"Leaf {fail_ticket.leaf['short_path']} {fail_outcome.status}: {fail_outcome.summary}"
    _settle_failure(ctx, run, fail_ticket.leaf, (fail_outcome.timeout_reason, fail_outcome.failure_kind), "after")
    _store.save_run_state(ctx.run_dir, run)
    return True


def _finalize_window_locked(
    ctx: ExecContext,
    run: dict[str, Any],
    window: _WindowResult,
) -> bool:
    """Finalize run state transitions deterministically after all leaves in a window settle."""
    run["execution_elapsed_seconds"] = round(
        float(run["execution_elapsed_seconds"]) + max(run.pop("pending_window_seconds", 0.0), window.elapsed_seconds),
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
        _checkpoints.record_reconciliation(ctx, run, first_reconcile[0].leaf["path"], first_reconcile[1].summary, first_reconcile[1].status)
        _store.save_run_state(ctx.run_dir, run)
        return False
    if stop_reason is not None:
        run["reconciliation"] = None
        _checkpoints.finalize_stopped(ctx.run_dir, run, stop_reason, on_event=ctx.on_event)
        return False
    _store.set_in_flight_leaves(run, [])
    run["reconciliation"] = None
    if _expire_run_if_due_locked(ctx, run):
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


def _needs_workspace_handoff(config, leaf):
    return "capability" not in leaf and not leaf["readonly_safe"] and not _workspace.workspace_authorized(config, leaf)


def _before_gate(run, leaf, originals):
    node = run["node_states"][leaf["path"]]
    if _needs_workspace_handoff(run["config"], leaf):
        return leaf, "workspace_handoff_required"
    if _checkpoints.external_action(run, leaf) and node["before_approved_round"] < run["round"]:
        return leaf, "external_action"
    if _checkpoints.needs_before_checkpoint(run, leaf, node):
        return leaf, "node_checkpoint"
    # Preserve the tool-free blind proposal, but gate workspace readers on their downstream writer.
    if leaf["readonly_safe"] and "workspace" in leaf["permissions"]["read"]:
        writers = [path for path, writer in originals.items()
                   if _needs_workspace_handoff(run["config"], writer) and run["node_states"][path]["status"] != "completed"]
        if writers:
            downstream = revision_leaves(originals, leaf["path"])
            for path in writers:
                if path in downstream:
                    return originals[path], "workspace_handoff_required"
    return leaf, None


def _gated_batch(ctx, run, ready, *, publish_gate, active_paths=()):
    batch = []
    originals = {leaf["path"]: leaf for leaf in run["leaves"]}
    if any(
        path in originals and _workspace.workspace_authorized(run["config"], originals[path])
        for path in active_paths
    ):
        return []
    for node, _ in ready:
        # The historical serial edge is scheduling metadata. Dispatch uses the original receipt and prompt.
        leaf = originals[node["path"]]
        target, gate = _before_gate(run, leaf, originals)
        if gate:
            if not batch and publish_gate:
                _checkpoints.pause_at_leaf(ctx, run, target, kind=gate, phase="before")
                _store.save_run_state(ctx.run_dir, run)
            break
        is_ws = _workspace.workspace_authorized(run["config"], leaf)
        if is_ws and (batch or active_paths):
            break
        batch.append(leaf)
        if is_ws:
            break
    return batch


def _expected_trial_head(run: dict) -> str | None:
    origin = run["node_states"]["root/execute"].get("workspace_round") or {}
    if origin.get("round") == run["round"] and origin.get("interrupted_head"):
        return origin["interrupted_head"]
    return run.get("working_incumbent_head")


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
    if (_store.is_optimization_loop(run) and batch[0]["path"] == "root/execute"
            and (workspace_snapshot is None or workspace_snapshot[1] != _expected_trial_head(run))):
        return [], _BackfillRejection(batch[0], "needs_reconciliation", "Workspace HEAD differs from the working incumbent")
    dispatch_ctx = replace(ctx, workspace_snapshot=workspace_snapshot) if workspace_snapshot is not None else ctx
    try:
        tickets = _dispatch.prepare_tickets_locked(
            dispatch_ctx,
            run,
            batch,
            verify_leaves=verify_dispatch_leaves,
            window_started=window_started,
        )
    except _LEAF_REJECTIONS as error:
        return [], _admission_rejection(batch, error)
    if tickets is None:
        return [], _BackfillRejection(batch[0], "budget_exhausted", "Autopilot execution wall_seconds budget exhausted",
                                      timeout_reason="wall_timeout")
    return tickets, None


def _advance_round_boundary(ctx, run, *, preverified_captures=None):
    while run["status"] == "running":
        cursor = _checkpoints.sync_cursor(run)
        if cursor >= len(run["leaves"]):
            run = _checkpoints.finish_round_or_loop(ctx, run, preverified_captures=preverified_captures)
            preverified_captures = None
            continue
        if _fail_from_remaining_terminal_leaf(ctx, run):
            return _store.save_run_state(ctx.run_dir, run)
        if pending := _pending_after(run):
            _checkpoints.pause_at_leaf(ctx, run, pending, kind="node_checkpoint", phase="after")
            return _store.save_run_state(ctx.run_dir, run)
        break
    return run


def _needs_unlocked_capture_preverify(run: dict[str, Any]) -> bool:
    if run["status"] != "running":
        return False
    cursor = _checkpoints.sync_cursor(run)
    return cursor >= len(run["leaves"])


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


def _ensure_opening_events_locked(ctx: ExecContext, run: dict[str, Any]) -> None:
    """Recover an interrupted opening (crash between _save_opening and run_started) before dispatch."""
    if (
        run.get("status") != "running"
        or run.get("round") != 1
        or _store.active_in_flight_list(run)
        or any(
            isinstance(ns, dict) and ns.get("status") != "pending"
            for ns in (run.get("node_states") or {}).values()
        )
    ):
        return
    existing = list(_events._iter_events(_events._events_path(ctx.run_dir)))
    if any(row.get("event") not in ("run_started", "round_started") for row in existing):
        return
    has_run_started = any(row.get("event") == "run_started" for row in existing)
    has_round_started = any(
        row.get("event") == "round_started" and (row.get("details") or {}).get("round") == 1
        for row in existing
    )
    if has_run_started and has_round_started:
        return
    raw_cfg = run.get("config")
    cfg: dict[str, Any] = raw_cfg if isinstance(raw_cfg, dict) else {}
    if not has_run_started:
        pins_present, pins_has, pins_digest = _store._pins_acceptance_witness(ctx.run_dir, run)
        raw_admission = run.get("admission")
        admission: dict[str, Any] = raw_admission if isinstance(raw_admission, dict) else {}
        run_started_details: dict[str, Any] = {
            "project": run["project"],
            "workflow": run["workflow"],
            "manifest_digest": run["manifest_digest"],
            "mode": cfg.get("mode"),
            "max_concurrency": (cfg.get("budget") or {}).get("max_concurrency"),
            "diagnostics": admission.get("diagnostics", []),
        }
        if pins_present and pins_has:
            if admission.get("acceptance_command_record_sha256") != pins_digest:
                raise ValueError("Interrupted opening admission disagrees with leaf-bindings.json acceptance digest")
            run_started_details["acceptance_command_record_sha256"] = pins_digest
        _events.append_event(ctx.run_dir, "run_started", run_started_details, on_event=ctx.on_event)
    if not has_round_started:
        _events.append_event(
            ctx.run_dir,
            "round_started",
            {
                "round": 1,
                "max_rounds": (cfg.get("budget") or {}).get("max_rounds"),
                "source": "initial",
            },
            on_event=ctx.on_event,
        )


def _native_row_snapshot(state: State, project: str, agent_run_id: str) -> dict[str, Any] | None:
    row = agent_sources.find_run(state, project, agent_run_id)
    if row is None:
        return None
    return {
        "id": row.get("id"),
        "kind": row.get("kind"),
        "status": row.get("status"),
        "input_digest": row.get("input_digest"),
        "result_sha256": row.get("result_sha256"),
        "stage_timing_sha256": row.get("stage_timing_sha256"),
        "host_validation": row.get("host_validation"),
        "failure_kind": row.get("failure_kind"),
        "failure_diagnostic": row.get("failure_diagnostic"),
        "finished": row.get("finished"),
        "error": row.get("error"),
    }


def _reconcile_entry_state_key(
    ctx: ExecContext, run: dict[str, Any], leaf: dict[str, Any], entry: dict[str, Any],
) -> str | None:
    agent_run_id = str(entry.get("agent_run_id") or "")
    if not agent_run_id:
        return None
    runs_dir = ctx.state.root / "runs"
    native_paths = agent_runs.attempt_artifact_paths(ctx.state, agent_run_id)
    run_tree = _checkpoints._tree_generations(runs_dir / agent_run_id)
    input_gens = _checkpoints._prepared_input_generations(runs_dir, agent_run_id, entry.get("input_dir"))
    protocol_tree = _checkpoints._tree_generations(runs_dir / f"{agent_run_id}.protocol")
    if run_tree is None or input_gens is None or protocol_tree is None:
        return None
    ws_part: dict[str, Any] | None = None
    if _workspace.workspace_authorized(run["config"], leaf):
        capture_key = _entry_capture_key(ctx.run_dir, entry)
        repo_gens = _checkpoints._tree_generations(ctx.run_dir / "artifacts" / "workspace-repo")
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
        "native_row": _native_row_snapshot(ctx.state, run["project"], agent_run_id),
        "native_artifacts": {p.name: _checkpoints._file_generation(p) for p in native_paths},
        "native_run_tree": run_tree,
        "native_input_gens": input_gens,
        "native_protocol_tree": protocol_tree,
        "workspace": ws_part,
    })


def _preverify_reconcile_entries_unlocked(
    ctx: ExecContext,
    run: dict[str, Any],
    existing_observed: dict[str, LeafOutcome] | None,
) -> dict[str, tuple[str | None, LeafOutcome]]:
    """Inspect in-flight native/workspace reconciliation evidence OUTSIDE .state.lock."""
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
    """Validate preverified reconcile outcomes under .state.lock; return None when unlocked re-inspection is needed."""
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
            # Never fall back to bulk inspection under .state.lock or spin forever on unreadable/symlinked trees.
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
    """Handle active in-flight reconciliation under .state.lock; return ('done'|'reconcile_unlocked'|'return_latest', snapshot)."""
    if run["status"] in TERMINAL_STATUSES:
        return "done", None
    if not _store.active_in_flight_list(run):
        if "pending_window_seconds" in run:
            run["execution_elapsed_seconds"] = round(run["execution_elapsed_seconds"] + run.pop("pending_window_seconds"), 4)
            _store.save_run_state(ctx.run_dir, run)
        return "done", None
    merged_observed = _match_preverified_reconcile_locked(ctx, run, observed, pre_reconciled)
    if merged_observed is None:
        return "reconcile_unlocked", dict(run)
    if not reconcile_in_flight_locked(ctx, run, merged_observed):
        return "return_latest", None
    return "done", None


def _open_round(ctx: ExecContext, run_id: str, observed=None) -> dict[str, Any]:
    """Reconcile original attempts and handle committed boundaries before opening a frame."""
    preverified: dict[str, Any] | None = None
    pre_reconciled: dict[str, tuple[str | None, LeafOutcome]] | None = None
    for _attempt in range(8):
        snapshot: tuple[dict[str, Any], list[dict[str, Any]]] | None = None
        reconcile_snapshot: dict[str, Any] | None = None
        with _store.state_lock(ctx.run_dir):
            _, run = _store.load_run_state(ctx.state, run_id)
            _publish_pending_retry_event_locked(ctx, run)
            _ensure_opening_events_locked(ctx, run)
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
                    return _checkpoints.finalize_stopped(ctx.run_dir, run, stop_reason, on_event=ctx.on_event)
                if preverified is None and _needs_unlocked_capture_preverify(run):
                    snapshot = (dict(run), list(run["leaves"]))
                else:
                    try:
                        return _advance_round_boundary(ctx, run, preverified_captures=preverified)
                    except _checkpoints.PreverifyStaleError:
                        snapshot = (dict(run), list(run["leaves"]))
        if reconcile_snapshot is not None:
            pre_reconciled = _preverify_reconcile_entries_unlocked(ctx, reconcile_snapshot, observed)
            continue
        if snapshot is None:
            raise RuntimeError("Round evidence verification snapshot is required")
        # Verify immutable sealed workspace captures & materialized repo views OUTSIDE .state.lock.
        preverified = _checkpoints.preverify_round_workspace_evidence(ctx, snapshot[0], snapshot[1])
    raise AutopilotConflictError(f"Autopilot run {run_id} state changed repeatedly while opening round")


def _isolated_review_failure(run: dict, outcome: LeafOutcome) -> bool:
    return (
        outcome.status in ("failed", "timed_out") and not outcome.needs_reconciliation
        and outcome.timeout_reason != "wall_timeout"
        and outcome.failure_kind != _provenance.QUOTA_DECISION_KIND
        and all(leaf["readonly_safe"] and leaf["role"] == "reviewer" and not leaf["depends_on"] for leaf in run["leaves"])
    )


class _RoundWindow:
    def __init__(
        self,
        ctx: ExecContext,
        opening: dict,
        *,
        preheld_ws: tuple[ExitStack, int | None, tuple[dict[str, Any], str | None]] | None = None,
    ):
        self.ctx = ctx
        self.run_id = opening["run_id"]
        self._opening_config = opening["config"]
        self._optimization_loop = _store.is_optimization_loop(opening)
        self._opening_leaves = {leaf["path"]: leaf for leaf in opening["leaves"]}
        self._opening_context = opening["initial_context"]
        self._expected_head = _expected_trial_head(opening) if self._optimization_loop else None
        self.plan, self.frame = _round_projection(opening)
        self.started: float | None = None
        self.tickets: list[DispatchTicket] = []
        self.outcomes: dict[str, LeafOutcome] = {}
        self.rejection: _BackfillRejection | None = None
        self._workspace_locks: dict[str, ExitStack] = {}
        self._preheld_ws: tuple[ExitStack, int | None, tuple[dict[str, Any], str | None]] | None = preheld_ws

    def _release_workspace_locks(self) -> None:
        if self._preheld_ws is not None:
            stack, _, _ = self._preheld_ws
            self._preheld_ws = None
            stack.close()
        while self._workspace_locks:
            _, stack = self._workspace_locks.popitem()
            stack.close()

    def _probe_workspace_leaf_unlocked(
        self, ws_dir: Path, ws_identity: Any,
    ) -> tuple[ExitStack | None, int | None, tuple[dict[str, Any], str | None] | None, Exception | None, Exception | None, bool]:
        """Acquire workspace lock and run git identity/HEAD checks OUTSIDE .state.lock for an eligible workspace leaf."""
        if self._preheld_ws is not None:
            ws_stack, lock_fd, snapshot = self._preheld_ws
            if not self._optimization_loop:
                return ws_stack, lock_fd, snapshot, None, None, True
        else:
            ws_stack = ExitStack()
            try:
                lock_fd = ws_stack.enter_context(_workspace.workspace_lock(ws_dir))
            except (BlockingIOError, OSError, ValueError) as error:
                ws_stack.close()
                return None, None, None, error, None, False
        try:
            skip = _workspace.should_skip_candidate_git_for_acceptance(ws_dir, self._opening_config.get("acceptance_command"))
            if self._optimization_loop:
                if skip or not self._expected_head:
                    raise ValueError("Cannot verify the admitted optimization workspace")
                ws_ident = _workspace.verify_trial_workspace(ws_dir, self._opening_context, self._expected_head)
                curr_head = self._expected_head
            else:
                ws_ident = _workspace.verify_workspace_identity(ws_dir, ws_identity, check_git_root=not skip)
                curr_head = None if skip else _workspace.git_head(ws_dir)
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
            or not _workspace.workspace_authorized(self._opening_config, leaf)
        ):
            return None
        _, snap = _store.load_run_state(self.ctx.state, self.run_id)
        entry = next((item for item in _store.active_in_flight_list(snap) if item.get("node") == leaf["path"]), None)
        if entry is None:
            return None
        return _preverify_entry_workspace_capture_unlocked(self.ctx.run_dir, leaf, entry)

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
            for attempt_idx in range(3):
                pre_cap = self._preverify_settlement_capture(leaf, outcome)
                settle_ctx = replace(self.ctx, preverified_captures={"settlement_capture": pre_cap}) if pre_cap is not None else self.ctx
                try:
                    with _store.state_lock(self.ctx.run_dir):
                        _, latest = _store.load_run_state(self.ctx.state, self.run_id)
                        latest["pending_window_seconds"] = self.elapsed()
                        committed = commit_single_leaf_in_batch_locked(
                            settle_ctx, latest, ticket.payload, outcome, elapsed,
                        )
                        self.outcomes[ticket.path] = committed
                        if committed.status != "succeeded" or committed.needs_reconciliation:
                            if _isolated_review_failure(latest, committed):
                                return kernel.NodeEffects(blocked=[ticket.path])
                            return kernel.NodeEffects(
                                blocked=[ticket.path],
                                control=kernel.RoundControl("failed", committed.summary, ticket.path),
                            )
                    break
                except _checkpoints.PreverifyStaleError:
                    if attempt_idx == 2:
                        msg = f"Workspace capture changed repeatedly during settlement for {ticket.path}"
                        stale = _needs_capture_reconcile_outcome(msg)
                        self.outcomes[ticket.path] = stale
                        return kernel.NodeEffects(
                            blocked=[ticket.path], control=kernel.RoundControl("failed", msg, ticket.path),
                        )
        finally:
            if stack := self._workspace_locks.pop(ticket.path, None):
                stack.close()
        return kernel.NodeEffects({ticket.path: {}})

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
                elapsed = max(self.elapsed(), run.pop("pending_window_seconds", 0.0))
                run["execution_elapsed_seconds"] = round(run["execution_elapsed_seconds"] + elapsed, 4)
                _store.save_run_state(self.ctx.run_dir, run)
                self.started = None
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
        if verify_err is not None and not self._optimization_loop:
            raise verify_err
        if error := lock_err or verify_err:
            status = "needs_reconciliation" if verify_err else "failed"
            self.rejection = _BackfillRejection(ws_leaf, status, str(error))
            return None, None, None, False, kernel.Reservation(
                effects=kernel.NodeEffects(control=kernel.RoundControl("failed", str(error), ws_leaf["path"])),
            )
        if from_preheld:
            self._preheld_ws = None
        return ws_stack, ws_lock_fd, ws_snapshot, True, None

    def _select_batch_locked(
        self, ready: Sequence[tuple[dict[str, Any], Any]],
    ) -> tuple[dict[str, Any], list[dict[str, Any]], kernel.Reservation | None]:
        _, run = _store.load_run_state(self.ctx.state, self.run_id)
        if run["status"] != "running" or _store.read_stop_reason(self.ctx.run_dir, run) is not None:
            return run, [], kernel.Reservation(effects=kernel.NodeEffects(control=kernel.RoundControl("stopped")))
        _checkpoints.sync_cursor(run)
        if _pending_after(run) or _first_failed_or_cancelled_remaining_leaf(run):
            return run, [], kernel.Reservation(effects=kernel.NodeEffects(control=kernel.RoundControl("paused")))
        active_paths = {t.path for t in self.frame.active.values()} | {
            str(item.get("node") or "") for item in _store.active_in_flight_list(run)
        }
        batch = _gated_batch(
            self.ctx, run, ready, publish_gate=not self.tickets and not active_paths, active_paths=active_paths,
        )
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
        if not tickets:
            signal = kernel.RoundControl("failed" if self.rejection else "paused")
            return kernel.Reservation(effects=kernel.NodeEffects(control=signal))
        tickets = self._bind_workspace_lock(ws_leaf, ws_stack, ws_fd, tickets)
        if self.started is None:
            self.started = measure_tick(self.ctx.clock)
        self.tickets.extend(tickets)
        return kernel.Reservation([kernel.Ticket(ticket.leaf["path"], ticket) for ticket in tickets])

    def reserve(self, ready):
        # Phase 1: select the eligible batch under .state.lock BEFORE touching workspace_lock,
        # so a gated run never contends with or fails another run's active writer.
        ws_probe_target: tuple[Path, Any] | None = None
        with _store.state_lock(self.ctx.run_dir):
            run, batch, early = self._select_batch_locked(ready)
            if early is not None:
                return early
            ws_leaf = next((leaf for leaf in batch if _workspace.workspace_authorized(run["config"], leaf)), None)
            if ws_leaf is None:
                return self._book_batch_reservation(run, batch)
            ws_probe_target = (
                Path(run["config"]["workspace_dir"]),
                (run.get("initial_context") or {}).get("workspace_identity"),
            )
        # Phase 2: acquire workspace lock and run git checks OUTSIDE .state.lock ONLY for the selected writer.
        probed = self._probe_workspace_leaf_unlocked(ws_probe_target[0], ws_probe_target[1])
        ws_stack, _, _, _, _, from_preheld = probed
        consumed_stack = False
        try:
            # Phase 3: revalidate under .state.lock and book.
            with _store.state_lock(self.ctx.run_dir):
                run, batch, early = self._select_batch_locked(ready)
                if early is not None:
                    return early
                ws_leaf = next((leaf for leaf in batch if _workspace.workspace_authorized(run["config"], leaf)), None)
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

    def elapsed(self):
        return max(0.0, measure_tick(self.ctx.clock) - self.started) if self.started is not None else 0.0

    def dispatch(self, ticket, stop_requested):
        return _dispatch.execute_dispatch_unlocked(self.ctx, ticket.payload, stop_requested=stop_requested)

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


def is_leaf_retry_eligible(run: dict[str, Any], leaf: dict[str, Any]) -> bool:
    cfg = run.get("config")
    return "capability" not in leaf and (
        bool(leaf.get("readonly_safe", False))
        or (isinstance(cfg, dict) and _workspace.workspace_authorized(cfg, leaf))
    )


def _verify_retryable_workspace_access_unlocked(
    run: dict[str, Any], retryable: list[dict[str, Any]],
) -> tuple[ExitStack, int | None, tuple[dict[str, Any], str | None]] | None:
    if not any(_workspace.workspace_authorized(run["config"], leaf) for leaf in retryable):
        return None
    ws_dir = Path(run["config"]["workspace_dir"])
    expected_ident = (run.get("initial_context") or {}).get("workspace_identity")
    ws_stack = ExitStack()
    try:
        lock_fd = ws_stack.enter_context(_workspace.workspace_lock(ws_dir))
        if _workspace.should_skip_candidate_git_for_acceptance(ws_dir, run["config"].get("acceptance_command")):
            ws_ident = _workspace.verify_workspace_identity(ws_dir, expected_ident, check_git_root=False)
            curr_head = None
        else:
            ws_ident = _workspace.verify_workspace_identity(ws_dir, expected_ident, check_git_root=True)
            curr_head = _workspace.git_head(ws_dir)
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
        raise ValueError("Cannot retry failed leaves while unreconciled or in-flight attempts exist")
    if "owner_clock" in run or _store.read_stop_reason(ctx.run_dir, run) is not None:
        raise ValueError("Cannot retry failed leaves on an owner-receipts or stopped run")
    retryable: list[dict[str, Any]] = []
    completed: list[dict[str, Any]] = []
    for leaf in run["leaves"]:
        status = run["node_states"][leaf["path"]]["status"]
        if status in ("failed", "cancelled"):
            if not is_leaf_retry_eligible(run, leaf):
                raise ValueError(f"Cannot retry non-readonly or tool leaf {leaf['path']}")
            retryable.append(leaf)
        elif status == "completed":
            completed.append(leaf)
    if not retryable:
        raise ValueError(f"Run {run_id} has no failed leaves eligible for retry")
    return retryable, completed


def _verify_retry_manifest_unlocked(ctx: ExecContext, run: dict[str, Any]) -> None:
    """Verify frozen manifest, review bindings, dependencies, and timeout policies OUTSIDE .state.lock."""
    bound_leaves = _store.bind_frozen_review_requirements(ctx.run_dir, run, complete=True)
    manifest = workflow_definitions.inspect_manifest(ctx.run_dir / "manifest", material=True, include_inventory=True)
    _verify_frozen_leaf_dependencies(manifest, run, complete=True, check_edges=not _is_legacy_serial_run(run))
    for leaf in bound_leaves:
        if run["node_states"][leaf["path"]]["status"] != "completed":
            _dispatch._frozen_timeout_policy(run, leaf["path"], run_dir=ctx.run_dir, manifest=manifest)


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
    if name == "failed_leaves_retried":
        return path in (details.get("retried_leaves") or ())
    if name in ("budget_extended", _provenance.QUOTA_RETRY_EVENT, _provenance.FALLBACK_APPROVED_EVENT):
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
    for event in _events._iter_events(_events._events_path(run_dir)):
        if event.get("run_id", run_dir.name) != run_dir.name:
            continue
        name = event.get("event")
        details = event.get("details")
        if not isinstance(details, dict) or details.get("round") != round_num:
            continue
        if _is_leaf_reopen_event(name, details, path):
            last_dispatch = last_failed = last_completed = None
            continue
        if details.get("node") != path:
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
        capture = _workspace.load_verified_round_capture(
            ctx.run_dir, instance=path, agent_run_id=attempt, expected_round=run["round"],
            expected_workspace_dir=run["config"]["workspace_dir"], expected_start_head=node["last_round_start_head"],
        )
        _workspace.verify_saved_workspace_capture_matches(path, node["workspace_receipt"], node["workspace_artifact"], *capture)
    record = agent_sources.find_run(ctx.state, run["project"], attempt) or {}
    if ("host_validation" in record or any(item.get("failure_kind") in _agent_receipts.HOST_VALIDATION_FAILURE_KINDS
                                           for item in (node, record, last_failed))):
        leaf = next(item for item in run["leaves"] if item["path"] == path)
        try:
            observed = agent_runs.inspect_run(ctx.state, run["project"], attempt)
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


def is_retry_target_eligible_readonly(state: State, run_dir: Path, run: dict[str, Any], path: str) -> bool:
    """Shared read-only eligibility predicate matching _verify_retry_target for CLI recovery hints."""
    try:
        _verify_retry_target(ExecContext(state, run_dir), run, path)
    except (OSError, ValueError, KeyError):
        return False
    return True


def is_run_retry_eligible_readonly(state: State, run_dir: Path, run: dict[str, Any]) -> bool:
    """Shared read-only batch retry eligibility predicate matching retry_failed_run."""
    ctx = ExecContext(state, run_dir)
    try:
        _store.external_context(run_dir, run.get("initial_context") or {}, verify=True)
        retryable, completed = _validate_retryable_run_fast_locked(ctx, run)
        _verify_retry_manifest_unlocked(ctx, run)
        _verify_retry_batch_inputs(ctx, run, retryable, completed)
        if any(_workspace.workspace_authorized(run["config"], leaf) for leaf in retryable):
            ws_dir = Path(run["config"]["workspace_dir"])
            expected_ident = (run.get("initial_context") or {}).get("workspace_identity")
            check_git = not _workspace.should_skip_candidate_git_for_acceptance(
                ws_dir, run["config"].get("acceptance_command"),
            )
            _workspace.verify_workspace_identity(ws_dir, expected_ident, check_git_root=check_git)
    except (OSError, ValueError, KeyError):
        return False
    return True


def _verify_completed_workspace_leaf(ctx: ExecContext, run: dict[str, Any], leaf: dict[str, Any]) -> None:
    if not _workspace.workspace_authorized(run["config"], leaf):
        return
    _store.verify_completed_workspace_leaf(ctx.run_dir, run, leaf)


def _build_workspace_retry_state(
    run: dict[str, Any],
    leaf: dict[str, Any],
    node: dict[str, Any],
    *,
    curr_head: Any = _workspace._UNSET,
) -> dict[str, Any] | None:
    if not _workspace.workspace_authorized(run["config"], leaf):
        return None
    prev_run_id, prev_digest, prev_input_dir, prev_start_head, has_start_head = _retry_attempt_binding(run, node)
    baseline_head = (run.get("initial_context") or {}).get("workspace_baseline_head")
    ref_head = prev_start_head if has_start_head else baseline_head
    if curr_head is _workspace._UNSET:
        curr_head = _workspace.git_head(Path(run["config"]["workspace_dir"]))
    reason = str(node.get("timeout_reason") or node.get("summary") or "failed").strip()[:200]
    retry_origin: dict[str, Any] = {
        "round": run["round"],
        "last_run_id": prev_run_id,
        "last_input_digest": prev_digest,
        "last_input_dir": prev_input_dir,
    }
    if has_start_head:
        retry_origin["last_round_start_head"] = prev_start_head
    return {
        "retry_origin": retry_origin,
        "retry_context": {
            "round": run["round"],
            "previous_run_id": str(prev_run_id or "unknown"),
            "reason": reason,
            "previous_start_head": ref_head,
            "current_head": curr_head,
            "head_changed": curr_head != ref_head,
        },
    }


def _verify_preheld_workspace_locked(
    run: dict[str, Any],
    retryable: list[dict[str, Any]],
    preheld_ws: tuple[ExitStack, int | None, tuple[dict[str, Any], str | None]] | None,
) -> tuple[tuple[ExitStack, int | None, tuple[dict[str, Any], str | None]] | None, str | None]:
    if not any(_workspace.workspace_authorized(run["config"], leaf) for leaf in retryable):
        if preheld_ws is not None:
            preheld_ws[0].close()
        return None, None
    if preheld_ws is None:
        raise ValueError("Workspace retry state changed while acquiring workspace lock")
    ws_dir = Path(run["config"]["workspace_dir"])
    expected_ident = (run.get("initial_context") or {}).get("workspace_identity")
    ws_ident, curr_head = preheld_ws[2]
    _workspace.verify_workspace_identity(ws_dir, expected_ident, check_git_root=False)
    _workspace.verify_workspace_identity(ws_dir, ws_ident, check_git_root=False)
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
        input_gens = _checkpoints._prepared_input_generations(runs_dir, attempt, input_dir)
        if input_gens is None:
            return None
        run_tree = _checkpoints._tree_generations(runs_dir / attempt, max_entries=1024)
        if run_tree is None:
            return None
        fallback_inputs: Any = None
        if input_dir is None:
            fallback_inputs = _checkpoints._tree_generations(ctx.run_dir / "inputs", max_entries=1024)
            if fallback_inputs is None:
                return None
        native_paths = agent_runs.attempt_artifact_paths(ctx.state, attempt)
        entry.update({
            "native_exists": agent_sources.run_id_exists(ctx.state, attempt),
            "native_row": _native_row_snapshot(ctx.state, run["project"], attempt),
            "native_artifacts": {p.name: _checkpoints._file_generation(p) for p in native_paths},
            "native_run_tree": run_tree,
            "input_gens": input_gens,
            "fallback_inputs": fallback_inputs,
        })
    return entry


def _retry_preverify_key(
    ctx: ExecContext, run: dict[str, Any], retryable: list[dict[str, Any]], completed: list[dict[str, Any]],
) -> str | None:
    manifest_gens = _checkpoints._tree_generations(ctx.run_dir / "manifest", max_entries=4096)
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
        lkey = _checkpoints._leaf_receipt_state_key(ctx, run, leaf)
        if lkey is None:
            return None
        completed_receipts[leaf["path"]] = lkey
    completed_ws: dict[str, str] = {}
    for leaf in completed:
        if _workspace.workspace_authorized(run["config"], leaf):
            wkey = _checkpoints._workspace_capture_state_key(ctx.run_dir, run, leaf)
            if wkey is None:
                return None
            completed_ws[leaf["path"]] = wkey
    return canonical_sha256({
        "state_sha256": run.get("state_sha256"),
        "round": run["round"],
        "events_gen": _checkpoints._file_generation(_events._events_path(ctx.run_dir)),
        "manifest_gens": manifest_gens,
        "leaf_bindings_gen": _checkpoints._file_generation(ctx.run_dir / "leaf-bindings.json"),
        "timeout_policies_gen": _checkpoints._file_generation(ctx.run_dir / "timeout-policies.json"),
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
            _receipts.verify_leaf(ctx.state, run, leaf, require_policy=True)
        _verify_completed_workspace_leaf(ctx, run, leaf)


def _apply_retry_reset_locked(
    ctx: ExecContext,
    run: dict[str, Any],
    retryable: list[dict[str, Any]],
    completed: list[dict[str, Any]],
    curr_head: str | None,
) -> None:
    for leaf in retryable:
        node = run["node_states"][leaf["path"]]
        retry_state = _build_workspace_retry_state(run, leaf, node, curr_head=curr_head)
        _store.reset_node_outcome(node)
        node.pop("timeout_grant", None)
        if retry_state is not None:
            node.update(retry_state)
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
    if not _store.is_optimization_loop(before) or isinstance(error, BlockingIOError):
        raise error
    with _store.state_lock(ctx.run_dir):
        _, run = _store.load_run_state(ctx.state, before["run_id"])
        if run["state_sha256"] != before["state_sha256"]:
            raise AutopilotConflictError("Run changed during workspace retry verification") from error
        _checkpoints.record_reconciliation(ctx, run, "root/execute", str(error))
        _store.save_run_state(ctx.run_dir, run)


def _verify_retry_or_reconcile(ctx, before, retryable, completed) -> bool:
    try:
        _verify_retry_batch_inputs(ctx, before, retryable, completed)
    except _agent_receipts.ReceiptVerificationError as error:
        with _store.state_lock(ctx.run_dir):
            _, latest = _store.load_run_state(ctx.state, before["run_id"])
            if latest["state_sha256"] != before["state_sha256"]:
                raise AutopilotConflictError("Run changed during retry verification") from error
            _checkpoints.record_reconciliation(ctx, latest, error.leaf_path, str(error))
            _store.save_run_state(ctx.run_dir, latest)
        return False
    return True


def _prepare_retry_failed_locked(
    ctx: ExecContext, run_id: str,
) -> tuple[ExitStack, int | None, tuple[dict[str, Any], str | None]] | None:
    for _attempt in range(3):
        # Phase 1: fast validation under .state.lock (zero git/manifest/receipt hashing stalls).
        with _store.state_lock(ctx.run_dir):
            _, pre_run = _store.load_run_state(ctx.state, run_id)
            pre_retryable, pre_completed = _validate_retryable_run_fast_locked(ctx, pre_run)
        # Phase 2: acquire workspace lock, verify manifest & all sibling/retry receipts OUTSIDE .state.lock.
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
            # Phase 3: re-verify fast invariants + lstat/DB generation under .state.lock.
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


def drive_run(ctx: ExecContext, run_id: str, *, retry_failed: bool = False) -> dict[str, Any]:
    """Drive a run under .advance.lock, releasing .state.lock during every leaf execution."""
    try:
        advance_ctx = _store.advance_lock(ctx.run_dir)
        advance_ctx.__enter__()
    except BlockingIOError as error:
        raise AdvanceInProgress(f"Autopilot run {run_id} is currently advancing in another process") from error
    preheld_ws: tuple[ExitStack, int | None, tuple[dict[str, Any], str | None]] | None = None
    try:
        try:
            if retry_failed:
                preheld_ws = _prepare_retry_failed_locked(ctx, run_id)
            observed = {}
            if (ctx.run_dir / "tool-grant.json").exists():
                _, opening = _store.load_run_state(ctx.state, run_id)
                observed = refresh_tool_attempts(ctx.state, opening, cancel=_store.stop_flag_present(ctx.run_dir))
            while True:
                opening = _open_round(ctx, run_id, observed)
                observed = {}
                if opening["status"] != "running":
                    return opening
                window = _RoundWindow(ctx, opening, preheld_ws=preheld_ws)
                preheld_ws = None
                keep_going, latest = window.execute()
                if not keep_going:
                    return latest
        finally:
            if preheld_ws is not None:
                preheld_ws[0].close()
                preheld_ws = None
            advance_ctx.__exit__(None, None, None)
    finally:
        finalize_stopping_if_idle(ctx, run_id)
