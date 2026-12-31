"""Bind operator requests to the active decision and apply approved transitions."""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

from ergora.autopilot.attempts import _agent_receipts, _completion, _receipts, tool_nodes
from ergora.autopilot.dispatch import _external_wait
from ergora.autopilot.inputs import _admission, _provenance
from ergora.autopilot.policy import _control_flow, profiles, slice_metrics
from ergora.autopilot.policy._types import AutopilotConflictError, CheckpointOptions, ExecContext
from ergora.autopilot.settlement import _acceptance, _challenges, _pauses, _progression, _rollback, _settlement
from ergora.autopilot.state import _checkpoints, _rounds
from ergora.autopilot.workspace.execution import rollback as ws_rollback
from ergora.identity import canonical_json_bytes
from ergora.review import ledger
from ergora.storage.state import now


def checkpoint_still_gates_pending(pending: dict[str, Any], spec: dict[str, str]) -> bool:
    if spec["mode"] != "human":
        return False
    if pending["kind"] == "final_acceptance":
        return True
    return spec["when"] in (pending["phase"], "both")


def _completed_node_checkpoint_scope(
    run: dict[str, Any],
    canonical: str,
    node_state: dict[str, Any],
    spec: dict[str, str],
) -> str:
    pending = run.get("pending_decision")
    if isinstance(pending, dict) and pending.get("node") == canonical and pending.get("phase") == "after":
        return "current_round"
    if spec["when"] in ("after", "both") and _checkpoints.needs_after_checkpoint(run, canonical):
        return "current_round"
    completed_round = int(node_state.get("completed_round") or run["round"])
    if int(node_state.get("after_approved_round", 0)) >= completed_round:
        return "next_round"
    if spec["when"] in ("after", "both"):
        cursor = int(run.get("cursor", 0))
        leaf_idx = next((idx for idx, item in enumerate(run["leaves"]) if item["path"] == canonical), -1)
        if leaf_idx >= cursor:
            return "current_round"
    return "next_round"


def checkpoint_scope(run: dict[str, Any], canonical: str, spec: dict[str, str]) -> str:
    if canonical == profiles.FINAL_ACCEPT_GATE:
        return "current_round"
    node_state = run["node_states"][canonical]
    node_status = node_state["status"]
    if node_status == "dispatched":
        return "next_round" if spec["when"] == "before" else "current_round"
    if node_status == "completed":
        return _completed_node_checkpoint_scope(run, canonical, node_state, spec)
    return "current_round"


def _approve_node_checkpoint(ctx: ExecContext, run: dict) -> None:
    pending = run["pending_decision"]
    path = pending["node"]
    node = run["node_states"][path]
    if pending["phase"] == "before":
        node["before_approved_round"] = run["round"]
    else:
        leaf = next((item for item in run["leaves"] if item["path"] == path), None)
        if leaf is None:
            raise ValueError(f"Checkpoint leaf {path} is missing from the admitted run")
        result = _acceptance._acceptance_leaf_row(ctx, run, leaf)
        if result["status"] != "completed":
            raise ValueError(result["summary"])
        node["after_approved_round"] = int(node.get("completed_round") or run["round"])
    run["pending_decision"] = None
    run["status"] = "running"


def release_pending_checkpoint_if_unblocked(
    ctx: ExecContext,
    run: dict[str, Any],
    canonical: str,
    spec: dict[str, str],
    edit: CheckpointOptions,
) -> bool:
    leaves = _admission.bind_frozen_review_requirements(ctx.run_dir, run, complete=canonical == profiles.FINAL_ACCEPT_GATE)
    pending = run.get("pending_decision")
    if (
        not isinstance(pending, dict)
        or pending.get("kind") not in ("node_checkpoint", "final_acceptance")
        or pending.get("writer_handoff")
        or pending.get("node") != canonical
        or checkpoint_still_gates_pending(pending, spec)
    ):
        return False
    if ws_rollback.has_pending_rollback_intent(ctx.run_dir, str(pending["decision_id"])):
        raise AutopilotConflictError(
            f"Pending rollback intent exists for decision {pending['decision_id']!r}; "
            "retry the interrupted 'rollback' decision or 'abort' the run"
        )

    def verify_release():
        if edit.expected_decision_id != pending["decision_id"]:
            raise AutopilotConflictError(
                f"Review the current decision card and pass decision_id {pending['decision_id']} to release it"
            )
        if _receipts.requires_review_journal(run):
            _receipts.verify_decision_receipts(ctx.run_dir, run)

    if pending["kind"] == "node_checkpoint":
        verify_release()
        _approve_node_checkpoint(ctx, run)
        return True
    report = _acceptance.build_acceptance_report(ctx, run, leaves, preverified_captures=ctx.preverified_captures)
    evidence_trust = report.get("evidence_trust")
    run["acceptance_report"] = report
    adoption_blocked = evidence_trust is not None and not evidence_trust["measured_adoption_eligible"]
    exhausted = run.get("loop_stop_reason") == "max_rounds"
    if _settlement._can_auto_accept(run, leaves, report, evidence_trust) and not adoption_blocked and not exhausted:
        verify_release()
        run["pending_decision"] = None
        run["status"] = "running"
        return True
    rejected = any(
        row["review_requirement"] == "required" and row["verdict"] == "request-changes"
        for row in report["review_verdicts"]
    )
    choices = _pauses.final_choices(run, report, rejected=rejected, evidence_trust=evidence_trust)
    if choices.get("decision_card") != pending.get("decision_card"):
        raise ValueError("Decision card differs from verified review receipts")
    pending.update(choices)
    return False


def apply_final_decision(
    ctx: ExecContext,
    run: dict,
    request: _checkpoints.DecisionRequest,
    leaves: Sequence[dict],
    *,
    preverified_captures: dict[str, tuple[str, tuple[dict[str, Any], dict[str, Any]] | None, str | None]] | None = None,
) -> tuple[str, dict]:
    action, note = request.action, request.note
    if action == "retry":
        return _apply_review_retry(ctx, run, request, leaves, preverified_captures)
    if action == "approve":
        report = _acceptance.build_acceptance_report(ctx, run, leaves, preverified_captures=preverified_captures)
        evidence_trust = report.get("evidence_trust")
        failure = _acceptance._receipt_failure(report)
        if evidence_trust is not None and not evidence_trust["measured_adoption_eligible"]:
            reason = (
                f"Cannot approve measured-adoption acceptance (tier={evidence_trust['tier']}, "
                f"evidence_trust_level={evidence_trust['evidence_trust_level']!r}, "
                f"measured_adoption_eligible=false, status={evidence_trust['measured_adoption_status']!r}): "
                f"{evidence_trust['reason']}"
            )
            raise ValueError(f"{failure}. {reason}" if failure else reason)
        if failure is not None:
            raise ValueError(failure)
        if evidence_trust is not None and not _completion.review_outcome(report["review_verdicts"], report["leaf_results"]).approved:
            raise ValueError("Cannot approve measured-adoption acceptance without independent reviewer approval")
        if request.finding_adjudications:
            # The decision is already canonical. Reject any receipt change since selector binding.
            ledger.verify_report_ledger(run.get("acceptance_report") or {}, report.get("review_ledger"))
        if slice_metrics.budget_exceeded(run) and not request.slice_budget_waiver:
            raise ValueError("Binding slice budget exceeded or unavailable. Approval requires --waive-slice-budget REASON")
        _completion.verify_settled_incumbent(run, report)
        run["acceptance_report"] = report
        run["status"] = "completed"
        run["acceptance_note"] = note
        run["pending_decision"] = None
        run["finished_at"] = now()
        return "run_completed", {"round": run["round"], "auto_accepted": False, "note": note}
    if _rounds.is_unsettled_trial(run):
        raise ValueError("Cannot revise an unsettled trial round; abort or retry the reviewer if offered")
    if note is None:
        raise ValueError("Action 'revise' requires a non-empty --note describing what to change")
    if run["round"] >= run["config"]["budget"]["max_rounds"]:
        raise ValueError("Cannot start another revision round: budget.max_rounds reached")
    context, blockers = _progression._reviewer_rejection_notes(ctx, run, leaves)
    run["pending_decision"] = None
    run["status"] = "running"
    details = _progression.begin_next_round(
        run,
        source="operator-acceptance",
        note=note,
        review_blockers=blockers,
        review_context=context,
        carryover_blockers=request.carryover_blockers,
    )
    return "round_started", details


def apply_node_decision(ctx: ExecContext, run: dict, request: _checkpoints.DecisionRequest) -> tuple[str, dict[str, Any]] | None:
    pending = run["pending_decision"]
    target_path = pending["node"]
    nstate = run["node_states"][target_path]
    note = request.note
    if request.action == "approve":
        if pending["kind"] == "external_action":
            leaf = next(item for item in run["leaves"] if item["path"] == target_path)
            tool_nodes.verify_grant(ctx.run_dir, run)
            action = tool_nodes.request(ctx.state, run, leaf, pending["decision_id"])
            if _checkpoints.action_digest(action) != pending["action_sha256"] or action["binding"]["request"] != pending["action"]:
                raise ValueError("External action differs from the displayed decision")
        _approve_node_checkpoint(ctx, run)
        if note is not None:
            run["feedback_notes"].append({"round": run["round"], "source": "operator-checkpoint", "note": note})
        return None
    if note is None:
        raise ValueError("Action 'revise' requires a non-empty --note describing what to adjust")
    source = f"operator-revise:{pending['short_node']}"
    event = None
    if pending["phase"] == "before":
        run["feedback_notes"].append({"round": run["round"], "source": source, "note": note})
        nstate["before_approved_round"] = run["round"]
    else:
        if run["round"] >= run["config"]["budget"]["max_rounds"]:
            raise ValueError("Cannot re-run node after revision: budget.max_rounds reached")
        if error := _control_flow.node_revision_error(run, target_path):
            raise ValueError(error)
        carried = _progression._select_carryover_blockers(run, request.carryover_blockers)
        _progression._archive_round(run, revised_node=pending["short_node"])
        run["round"] += 1
        run["acceptance_report"] = None
        run["host_check_receipts"] = []
        run["advisory_blocker_handoffs"] = carried
        run["feedback_notes"].append({"round": run["round"], "source": source, "note": note})
        _admission.reset_node_outcome(nstate)
        if isinstance(run.get("leaf_backend_overrides"), dict):
            run["leaf_backend_overrides"].pop(target_path, None)
        nstate["before_approved_round"] = run["round"]
        target_idx = next((idx for idx, item in enumerate(run["leaves"]) if item["path"] == target_path), 0)
        run["cursor"] = min(int(run.get("cursor", 0)), target_idx)
        event = "round_started", _progression._round_started_details(run, source, note)
    run["pending_decision"] = None
    run["status"] = "running"
    return event


def _validated_budget_extension(
    run: dict[str, Any], request: _checkpoints.DecisionRequest, kind: str,
) -> tuple[dict[str, int], dict[str, int]]:
    budget = run["config"]["budget"]
    elapsed_ceil = math.ceil(float(run.get("execution_elapsed_seconds") or 0.0))
    if request.wall_seconds is not None and "tool_clock" in (run.get("admission") or {}):
        raise ValueError("Cannot extend wall_seconds on a run with a frozen tool grant; start a fresh run")
    if request.wall_seconds is not None and request.wall_seconds <= max(int(budget["wall_seconds"]), elapsed_ceil):
        raise ValueError(
            f"wall_seconds ({request.wall_seconds}) must exceed current budget ({budget['wall_seconds']}) and elapsed ({elapsed_ceil})"
        )
    if request.max_rounds is not None and request.max_rounds <= max(int(budget["max_rounds"]), int(run["round"])):
        raise ValueError(
            f"max_rounds ({request.max_rounds}) must exceed current budget ({budget['max_rounds']}) and round ({run['round']})"
        )
    if kind == "budget_exhausted" and request.wall_seconds is None:
        raise ValueError("Extending a budget_exhausted checkpoint requires --wall-seconds")
    if kind == "final_acceptance" and request.max_rounds is None:
        raise ValueError("Extending a final_acceptance checkpoint requires --max-rounds")
    previous_budget = {"wall_seconds": int(budget["wall_seconds"]), "max_rounds": int(budget["max_rounds"])}
    updated_budget = {
        "wall_seconds": request.wall_seconds if request.wall_seconds is not None else int(budget["wall_seconds"]),
        "max_rounds": request.max_rounds if request.max_rounds is not None else int(budget["max_rounds"]),
    }
    return previous_budget, updated_budget


def _commit_budget_fields(run: dict[str, Any], request: _checkpoints.DecisionRequest) -> None:
    budget = run["config"]["budget"]
    defaulted = list(budget["defaulted_fields"]) if isinstance(budget.get("defaulted_fields"), list) else None
    for key, new_val in (("wall_seconds", request.wall_seconds), ("max_rounds", request.max_rounds)):
        if new_val is not None:
            budget[key] = new_val
            if defaulted is not None and key in defaulted:
                defaulted.remove(key)
    if defaulted is not None:
        budget["defaulted_fields"] = defaulted


def _apply_wall_budget_extension(
    run: dict[str, Any],
    request: _checkpoints.DecisionRequest,
    leaves: Sequence[dict[str, Any]],
    budgets: tuple[dict[str, int], dict[str, int]],
) -> tuple[str, dict[str, Any]]:
    previous_budget, updated_budget = budgets
    if request.carryover_blockers:
        raise ValueError("carryover_blockers is not supported when extending a mid-round budget_exhausted pause")
    _commit_budget_fields(run, request)
    reopened_leaves: list[str] = []
    for leaf in leaves:
        nstate = run["node_states"][leaf["path"]]
        if nstate["status"] != "completed":
            profiles.extend_writer_wall(run, leaf, updated_budget["wall_seconds"] - previous_budget["wall_seconds"])
        if nstate["status"] == "cancelled" or (
            nstate["status"] == "failed" and nstate.get("timeout_reason") == "wall_timeout"
        ):
            prior_wait_ctx = nstate.get("retry_context")
            _admission.reset_node_outcome(nstate, retry_round=run["round"])
            _external_wait.restore_wait_context_after_reset(run, nstate, prior_wait_ctx)
            nstate.pop("timeout_grant", None)
            reopened_leaves.append(leaf["path"])
    if request.note is not None:
        run["feedback_notes"].append({"round": run["round"], "source": "operator-extend", "note": request.note})
    run["pending_decision"] = None
    run["stop_reason"] = None
    run["finished_at"] = None
    run["status"] = "running"
    _checkpoints.sync_cursor(run)
    return "budget_extended", {
        "round": run["round"],
        "previous_budget": previous_budget,
        "updated_budget": updated_budget,
        "reopened_leaves": reopened_leaves,
        "note": request.note,
    }


def _apply_round_budget_extension(
    ctx: ExecContext,
    run: dict[str, Any],
    request: _checkpoints.DecisionRequest,
    leaves: Sequence[dict[str, Any]],
    *,
    preverified_captures: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    previous_budget, updated_budget = _validated_budget_extension(run, request, "final_acceptance")
    # Validate carryover blocker IDs BEFORE mutating budget or decision state.
    _progression._select_carryover_blockers(run, request.carryover_blockers)
    context = ""
    if request.note is not None:
        context, blockers = _progression._reviewer_rejection_notes(ctx, run, leaves)
        source, effective_note = "operator-extend", request.note
        revision = _acceptance.verified_revision(ctx, run)
    else:
        report = _acceptance.build_acceptance_report(ctx, run, leaves, preverified_captures=preverified_captures)
        rejected = {
            row["node"] for row in report["review_verdicts"]
            if row["review_requirement"] == "required" and row["verdict"] == "request-changes"
        }
        if not rejected:
            raise ValueError("Action 'extend' at final_acceptance requires --note when no reviewer requested changes")
        source = "independent-reviewer"
        executed = _completion.report_leaves(run, list(leaves), report=report)
        effective_note, blockers = _progression._reviewer_rejection_notes(ctx, run, executed, report)
        revision = _control_flow.revision_fields(report)
    _commit_budget_fields(run, request)
    run["pending_decision"] = None
    run.pop("loop_stop_reason", None)
    run["status"] = "running"
    details = _progression.begin_next_round(
        run,
        source=source,
        note=effective_note,
        review_blockers=blockers,
        review_context=context,
        revision=revision,
        carryover_blockers=request.carryover_blockers,
    )
    return "round_started", {**details, "previous_budget": previous_budget, "updated_budget": updated_budget}


def _apply_budget_extension(
    ctx: ExecContext,
    run: dict[str, Any],
    request: _checkpoints.DecisionRequest,
    leaves: Sequence[dict[str, Any]],
    *,
    preverified_captures: dict[str, tuple[str, tuple[dict[str, Any], dict[str, Any]] | None, str | None]] | None = None,
) -> tuple[str, dict[str, Any]]:
    pending = run["pending_decision"]
    kind = pending["kind"]
    if kind not in ("budget_exhausted", "final_acceptance"):
        raise ValueError("Action 'extend' is only supported on budget_exhausted or final_acceptance checkpoints")
    if "extend" not in (pending.get("options") or ()):
        raise ValueError("Action 'extend' is not offered for this checkpoint")
    if not _pauses._can_extend_budget(run, kind=kind):
        raise ValueError("Cannot extend this Autopilot run's budget; start a fresh run with a new grant")
    if kind == "final_acceptance" and int(run["round"]) < int(run["config"]["budget"]["max_rounds"]):
        raise ValueError("Action 'extend' at final_acceptance is only available once budget.max_rounds is reached")
    if kind == "budget_exhausted":
        budgets = _validated_budget_extension(run, request, kind)
        return _apply_wall_budget_extension(run, request, leaves, budgets)
    return _apply_round_budget_extension(
        ctx, run, request, leaves, preverified_captures=preverified_captures,
    )


def _quota_reopen_candidates(
    run: dict[str, Any],
    leaves: Sequence[dict[str, Any]],
    target_path: str,
    *,
    pause_kind: str | None = None,
) -> list[str]:
    pending = run.get("pending_decision")
    effective_kind = pause_kind or (
        pending.get("kind")
        if isinstance(pending, dict) and pending.get("kind") in _provenance.FALLBACK_DECISION_KINDS
        else _provenance.QUOTA_DECISION_KIND
    )
    reopen: list[str] = []
    for leaf in leaves:
        path = leaf["path"]
        nstate = run["node_states"][path]
        if (
            path == target_path
            or nstate["status"] == "cancelled"
            or (nstate["status"] == "failed" and nstate.get("failure_kind") == effective_kind)
        ):
            reopen.append(path)
    return reopen


def _reopen_quota_paused_leaves(
    run: dict[str, Any],
    leaves: Sequence[dict[str, Any]],
    target_path: str,
    *,
    pause_kind: str | None = None,
) -> list[str]:
    reopen_set = set(_quota_reopen_candidates(run, leaves, target_path, pause_kind=pause_kind))
    reopened: list[str] = []
    min_idx = len(leaves)
    for idx, leaf in enumerate(leaves):
        path = leaf["path"]
        if path in reopen_set:
            nstate = run["node_states"][path]
            prior_wait_ctx = nstate.get("retry_context")
            _admission.reset_node_outcome(nstate, retry_round=run["round"])
            _external_wait.restore_wait_context_after_reset(run, nstate, prior_wait_ctx)
            nstate.pop("timeout_grant", None)
            reopened.append(path)
            min_idx = min(min_idx, idx)
    run["cursor"] = min(int(run.get("cursor", 0)), min_idx)
    run["pending_decision"] = None
    run["stop_reason"] = None
    run["finished_at"] = None
    run["status"] = "running"
    _checkpoints.sync_cursor(run)
    return reopened


def _quota_override_paths(
    ctx: ExecContext,
    run: dict[str, Any],
    reopen_paths: Sequence[str],
    target_path: str,
    pending: dict[str, Any],
) -> list[str]:
    exhausted_backend = _provenance._optional_str(pending.get("exhausted_backend"))
    exhausted_model = _provenance._optional_str(pending.get("exhausted_model"))
    pause_kind = pending.get("kind")
    if exhausted_backend is None:
        return [target_path]
    pins = _provenance.read_admitted_leaf_bindings(ctx.run_dir, run)
    overrides = run.get("leaf_backend_overrides")
    selected = [target_path]
    for path in reopen_paths:
        if path == target_path:
            continue
        nstate = run["node_states"][path]
        if not (
            nstate["status"] == "failed"
            and nstate.get("failure_kind") == pause_kind
        ):
            continue
        active_override = overrides.get(path) if isinstance(overrides, dict) else None
        if (
            isinstance(active_override, dict)
            and active_override.get("round") == run["round"]
            and isinstance(active_override.get("binding"), dict)
        ):
            current = active_override["binding"]
        else:
            pin = pins.get(path)
            current = pin.get("binding") if isinstance(pin, dict) else None
        if not isinstance(current, dict):
            continue
        cur_backend, cur_model, _ = _provenance.binding_identity(current)
        if cur_backend == exhausted_backend and (exhausted_model is None or cur_model == exhausted_model):
            selected.append(path)
    return selected


def _apply_quota_retry_decision(
    ctx: ExecContext,
    run: dict[str, Any],
    request: _checkpoints.DecisionRequest,
    leaves: Sequence[dict[str, Any]],
    entry: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    pending = run["pending_decision"]
    pause_kind = pending["kind"]
    if pause_kind not in _provenance.FALLBACK_DECISION_KINDS:
        raise ValueError(
            "Action 'retry' is only supported on provider_quota_exhausted or provider_content_policy_rejected checkpoints"
        )
    if "retry" not in (pending.get("options") or ()) or "owner_clock" in run:
        raise ValueError("Action 'retry' is not offered for this checkpoint")
    target_path = str(pending["node"])
    if not any(leaf["path"] == target_path for leaf in leaves):
        raise ValueError(f"Paused leaf {target_path} is missing from the admitted run")
    reopen_paths = _quota_reopen_candidates(run, leaves, target_path, pause_kind=pause_kind)
    details: dict[str, Any] = {
        "node": target_path,
        "short_node": pending["short_node"],
        "round": run["round"],
        "exhausted_backend": pending.get("exhausted_backend"),
        "exhausted_model": pending.get("exhausted_model"),
        "note": request.note,
    }
    _provenance.verified_leaf_fallback_decision(
        run, target_path, target_round=run["round"], run_dir=ctx.run_dir,
    )
    if request.fallback_backend is not None:
        override_paths = _quota_override_paths(ctx, run, reopen_paths, target_path, pending)
        reason = f"{pause_kind}: {request.note}" if request.note else pause_kind
        overrides = run.setdefault("leaf_backend_overrides", {})
        if not isinstance(overrides, dict):
            raise ValueError("Corrupted leaf_backend_overrides in Autopilot run state")
        resolved_overrides: dict[str, tuple[dict[str, Any], str]] = {}
        for path in override_paths:
            if path != target_path:
                _provenance.verified_leaf_fallback_decision(
                    run, path, target_round=run["round"], run_dir=ctx.run_dir,
                )
            leaf_mode = _agent_receipts.effective_leaf_mode(run["config"], path, run=run)
            binding = _provenance.validate_fallback_binding(
                ctx.run_dir,
                run,
                path,
                (request.fallback_backend, request.fallback_model),
                leaf_mode=leaf_mode,
            )
            resolved_overrides[path] = (dict(binding), leaf_mode)
        pins = _provenance.read_admitted_leaf_bindings(ctx.run_dir, run)
        effective_pins: dict[str, dict[str, Any]] = {}
        for pin_path, pin in pins.items():
            if pin_path in resolved_overrides:
                effective_binding = resolved_overrides[pin_path][0]
            else:
                prior_fb = _provenance.verified_leaf_fallback_decision(
                    run, pin_path, target_round=run["round"], run_dir=ctx.run_dir,
                )
                effective_binding = prior_fb["binding"] if prior_fb is not None else pin["binding"]
            effective_pins[pin_path] = {**pin, "binding": effective_binding}
        _provenance.check_independent_families(run, effective_pins)
        for path, (binding, leaf_mode) in resolved_overrides.items():
            overrides[path] = {
                "decision_id": pending["decision_id"],
                "round": run["round"],
                "binding": dict(binding),
                "backend": str(binding["tool"]),
                "model": binding.get("model"),
                "mode": leaf_mode,
                "reason": reason,
                "exhausted_backend": pending.get("exhausted_backend"),
                "exhausted_model": pending.get("exhausted_model"),
            }
        primary_binding, primary_mode = resolved_overrides[target_path]
        entry["effective_binding"] = dict(primary_binding)
        entry["effective_mode"] = primary_mode
        entry["fallback_reason"] = reason
        details.update(
            fallback_backend=request.fallback_backend,
            fallback_model=request.fallback_model,
            effective_backend=str(primary_binding["tool"]),
            effective_model=primary_binding.get("model"),
            reason=reason,
        )
        leaf_bindings = {
            path: {"binding": dict(binding), "mode": leaf_mode}
            for path, (binding, leaf_mode) in resolved_overrides.items()
        }
        entry["leaf_bindings"] = leaf_bindings
        details["leaf_bindings"] = leaf_bindings
        event_name = _provenance.FALLBACK_APPROVED_EVENT
    else:
        event_name = _provenance.QUOTA_RETRY_EVENT
    details["reopened_leaves"] = _reopen_quota_paused_leaves(run, leaves, target_path, pause_kind=pause_kind)
    return event_name, details


def _verified_review_pause(ctx: ExecContext, run: dict, leaves: Sequence[dict], preverified: dict | None) -> dict:
    pending = run["pending_decision"]
    if ctx.leaf_runner is not None:
        raise ValueError("Review retry or continuation requires the native runner")
    report = _acceptance.build_acceptance_report(ctx, run, leaves, preverified_captures=preverified)
    if (run["status"] != "awaiting_acceptance" or pending["kind"] != "final_acceptance"
            or pending["round"] != run["round"] or pending["node"] != profiles.FINAL_ACCEPT_GATE or pending["phase"] != "after"
            or canonical_json_bytes(report) != canonical_json_bytes(run.get("acceptance_report"))):
        raise ValueError("Review report differs from verified original receipts")
    return report


def _resume_review(run: dict) -> None:
    run.update(status="running", pending_decision=None, acceptance_report=None, stop_reason=None, finished_at=None)
    run.pop("loop_stop_reason", None)
    _checkpoints.sync_cursor(run)


def _continue_specialists(ctx: ExecContext, run: dict, request: _checkpoints.DecisionRequest,
                          leaves: Sequence[dict], preverified: dict | None) -> None:
    report = _verified_review_pause(ctx, run, leaves, preverified)
    choices = _pauses.final_choices(run, report, rejected=True, evidence_trust=report.get("evidence_trust"))
    if canonical_json_bytes(choices.get("decision_card")) != canonical_json_bytes(run["pending_decision"]["decision_card"]):
        raise ValueError("Specialist continuation differs from the verified triage or remaining budget")
    _resume_review(run)


_CARD_HANDLERS = {"continue_specialists": _continue_specialists,
                  "amend_contract": _challenges.decide, "reject_challenge": _challenges.decide}


def _apply_review_retry(ctx: ExecContext, run: dict, request: _checkpoints.DecisionRequest,
                        leaves: Sequence[dict], preverified: dict | None) -> tuple[str, dict]:
    pending = run["pending_decision"]
    if "retry" not in pending["options"] or "owner_clock" in run:
        raise ValueError(
            "Action 'retry' is only supported on provider_quota_exhausted, "
            "provider_content_policy_rejected, or retryable review contract gaps"
        )
    if request.fallback_backend is not None:
        raise ValueError("A review contract retry cannot change the admitted backend")
    report = _verified_review_pause(ctx, run, leaves, preverified)
    paths = _acceptance.retryable_review_gaps(run, report)
    if not paths or not (report.get("evidence_trust") or {}).get("measured_adoption_eligible", True):
        raise ValueError("No safe review contract gap to retry")
    previous = {path: run["node_states"][path]["last_run_id"] for path in paths}
    preserved = {row["node"]: row["agent_run_id"] for row in report["leaf_results"] if row["node"] not in previous}
    details = {"round": run["round"], "reopened_leaves": paths, "previous_attempts": previous, "preserved_attempts": preserved}
    contexts = _receipts.verify_decision_receipts(ctx.run_dir, run, proposed_retry=details)
    for path in paths:
        node = run["node_states"][path]
        _admission.reset_node_outcome(node)
        node.pop("timeout_grant", None)
        node["after_approved_round"] = 0
        node["retry_context"] = contexts[path]
    _resume_review(run)
    return _provenance.REVIEW_RETRY_EVENT, details


def _apply_transition(
    ctx: ExecContext,
    run: dict,
    request: _checkpoints.DecisionRequest,
    entry: dict[str, Any],
    *,
    preverified_captures: dict[str, tuple[str, tuple[dict[str, Any], dict[str, Any]] | None, str | None]] | None = None,
) -> tuple[str, dict] | None:
    pending = run["pending_decision"]
    kind = pending["kind"]
    final = kind == "final_acceptance"
    handler = _CARD_HANDLERS.get(request.action)
    complete = final and (handler is not None or request.action in ("approve", "retry"))
    leaves = _admission.bind_frozen_review_requirements(ctx.run_dir, run, complete=complete)
    if kind == "node_checkpoint" and pending["phase"] == "before" and request.action != "abort":
        handoff = _checkpoints.pending_writer_handoff(run, pending["node"])
        if handoff or pending.get("writer_handoff"):
            pending_issuance = pending.get("issuance", 0)
            if (not handoff or pending.get("writer_handoff") != handoff or request.action != "approve"
                    or type(pending_issuance) is not int or pending_issuance < 0
                    or pending["decision_id"] != _checkpoints.new_decision_id(
                        run, pending["node"], "before", card=handoff, issuance=pending_issuance)):
                raise ValueError("Web-derived writer handoff requires inspection of the original dossier and isolation policy")
            _provenance.read_admitted_leaf_bindings(ctx.run_dir, run)
            entry["writer_handoff"] = handoff
    if request.action in _checkpoints.CARD_ACTIONS:
        if not handler or request.action not in pending["options"]:
            raise ValueError(f"Action {request.action!r} is unavailable on this decision card")
        entry["decision_card"] = _checkpoints.verified_card(run["run_id"], len(run["decision_history"]) + 1, request.action, pending)
        return handler(ctx, run, request, leaves, preverified_captures)
    if request.action == "revise" and "benchmark" in run["config"].get("loop", {}) and (
        final or run["pending_decision"]["phase"] == "after"
    ):
        raise ValueError("A benchmark round requires its committed design and review before another job")
    if request.action == "abort":
        run["status"] = "aborted"
        run["stop_reason"] = request.note or "aborted by operator"
        run["pending_decision"] = None
        run["finished_at"] = now()
        return "run_aborted", {"reason": run["stop_reason"], "round": run["round"]}
    if kind == "host_check_required":
        if request.action not in ("retry", "revise") or request.action not in pending["options"]:
            raise ValueError("A required host check cannot be replaced by operator approval")
        if request.fallback_backend or request.fallback_model:
            raise ValueError("Host checks have no agent fallback")
        run.update(status="running", pending_decision=None)
        if request.action == "retry":
            return None
        details = _progression.begin_next_round(run, source="host-check", note=request.note or "Revisit package acceptance and comparison",
                                                carryover_blockers=request.carryover_blockers)
        return "round_started", details
    if request.action == "retry" and not final:
        return _apply_quota_retry_decision(ctx, run, request, leaves, entry)
    if kind in _provenance.FALLBACK_DECISION_KINDS:
        raise ValueError(
            f"Checkpoint {kind} only supports 'retry' (optionally with --fallback-backend) or 'abort'"
        )
    if request.action == "extend":
        return _apply_budget_extension(ctx, run, request, leaves, preverified_captures=preverified_captures)
    if kind == "budget_exhausted":
        raise ValueError("Further execution requires extending budget.wall_seconds or starting a fresh wall grant")
    if kind == "external_action" and request.action != "approve":
        raise ValueError("The external action requires approval of the displayed decision ID")
    if kind == "workspace_handoff_required":
        raise ValueError("Abort this Autopilot run. The leaf requires formal workspace authorization through the project's development workflow.")
    if final:
        return apply_final_decision(ctx, run, request, leaves, preverified_captures=preverified_captures)
    return apply_node_decision(ctx, run, request)


def _build_decision_entry(pending: dict[str, Any], run: dict[str, Any], request: _checkpoints.DecisionRequest) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "decision_id": pending["decision_id"], "recorded_at": now(), "action": request.action,
        "node": pending["node"], "short_node": pending["short_node"], "phase": pending["phase"],
        "round": run["round"], "note": request.note, "carryover_blockers": list(request.carryover_blockers),
    }
    if pending["kind"] in _provenance.FALLBACK_DECISION_KINDS:
        entry["kind"] = pending["kind"]
        entry["exhausted_backend"] = pending.get("exhausted_backend")
        entry["exhausted_model"] = pending.get("exhausted_model")
    for field in ("wall_seconds", "max_rounds", "fallback_backend", "fallback_model", "slice_budget_waiver"):
        value = getattr(request, field)
        if value is not None:
            entry[field] = value
    if request.finding_adjudications:
        entry["finding_adjudications"] = list(ledger.normalize_adjudications(request.finding_adjudications))
    if "issuance" in pending:
        entry["issuance"] = pending["issuance"]
    if "action_sha256" in pending:
        entry["action_sha256"] = pending["action_sha256"]
    if pending["kind"] == "node_checkpoint" and pending["phase"] == "after" and request.action == "approve":
        entry["agent_run_id"] = run["node_states"][pending["node"]]["last_run_id"]
    return entry


def apply_decision(
    ctx: ExecContext,
    run: dict,
    request: _checkpoints.DecisionRequest,
    *,
    preverified_captures: dict[str, tuple[str, tuple[dict[str, Any], dict[str, Any]] | None, str | None]] | None = None,
) -> dict[str, Any]:
    if (run["pending_decision"].get("kind") == "assumption_challenge"
            and request.action != "abort" and _checkpoints.CARD_ACTIONS.get(request.action) != "assumption_challenge"):
        raise ValueError("Action unavailable on the held assumption challenge")
    if request.carryover_blockers and request.action not in ("revise", "extend"):
        raise ValueError("carryover_blockers is only supported with action='revise' or 'extend'")
    if request.finding_adjudications and run["pending_decision"]["kind"] != "final_acceptance":
        raise ValueError("Only final approval can record finding adjudications")
    if request.slice_budget_waiver and run["pending_decision"]["kind"] != "final_acceptance":
        raise ValueError("Only final approval can waive a slice budget")
    entry = _build_decision_entry(run["pending_decision"], run, request)
    effective_preverified = (
        preverified_captures if preverified_captures is not None else ctx.preverified_captures
    )
    planned: list[dict[str, Any]] = [{"event": "decision_recorded"}]
    if request.action == "rollback":
        if run["pending_decision"]["kind"] == "final_acceptance" and _rounds.is_unsettled_trial(run):
            raise ValueError("Cannot roll back an unsettled trial round; abort or retry the reviewer if offered")
        leaves = _admission.bind_frozen_review_requirements(ctx.run_dir, run, complete=False)
        for index, (name, details) in enumerate(_rollback._apply_rollback(ctx, run, request, leaves, entry)):
            planned.insert(index, {"event": name, "details": details})
    else:
        event = _apply_transition(ctx, run, request, entry, preverified_captures=effective_preverified)
        if event is not None:
            name, details = event
            planned.insert(1 if request.action == "abort" else 0, {"event": name, "details": details})
    entry["planned_events"] = planned
    run["decision_history"].append(entry)
    if entry["phase"] == "after" and entry["action"] == "approve":
        _checkpoints.sync_cursor(run)
    return entry
