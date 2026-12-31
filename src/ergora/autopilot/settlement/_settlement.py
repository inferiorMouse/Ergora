"""Settle candidate trials, verify incumbents and advance the bounded loop."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ergora.autopilot.attempts import _agent_receipts, _completion
from ergora.autopilot.inputs import _admission
from ergora.autopilot.policy import _control_flow, confirmation, profiles, slice_metrics, trial_custody
from ergora.autopilot.policy._types import TERMINAL_STATUSES, ExecContext
from ergora.autopilot.prompts import _task_context
from ergora.autopilot.settlement import _acceptance, _challenges, _pauses, _preverify, _progression
from ergora.autopilot.state import _checkpoints, _measurement_history, _store, external_ops
from ergora.autopilot.state._rounds import (
    _capture_exclusion,
    advancement_measurement,
    has_round_assumption_challenge,
    incumbent_at,
    require_conclusive_check,
    trial_exclusion,
    trial_slots,
    verified_shot,
)
from ergora.autopilot.workspace.execution import drops as ws_drops
from ergora.autopilot.workspace.execution import rollback as ws_rollback
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.receipts import acceptance as ws_acceptance
from ergora.evidence.workspace import capture_complete, evidence_exclusion
from ergora.review import findings, ledger, tiering
from ergora.storage.assets import canonical_sha256
from ergora.storage.state import now


def warn_external_submission(ctx: ExecContext, run: dict, details: dict) -> None:
    """Preserve the original diagnostic. An advisory never establishes ownership or cleanup."""
    attempt = details.get("agent_run_id")
    if not attempt or not any(leaf["path"] == details["node"] and ws_identity.workspace_authorized(run["config"], leaf)
                              for leaf in run["leaves"]):
        return
    if (ws_drops.unresolved_submission(ctx.run_dir, run["round"], attempt)
            or external_ops.has_unresolved_submission(ctx.state, run["run_id"], attempt)):
        warning = (f"Writer attempt {attempt} left a submission unresolved. An external job may still be running. "
                   "Use the watchdog to check the original job before retrying.")
        run["active_external_submission_warning"] = details["active_external_submission_warning"] = warning


def record_reconciliation(ctx: ExecContext, run: dict, path: str, reason: str, status: str | None = None) -> dict:
    if status == external_ops.WAITING:
        if run.get("status") in TERMINAL_STATUSES:
            return run
        if run.get("status") == status and run.get("stop_reason") == reason and run.get("reconciliation") is None:
            return run
        run.update(status=status, stop_reason=reason, reconciliation=None)
        return _store.save_run_state(ctx.run_dir, run)
    node = run["node_states"][path]
    run["status"] = "needs_reconciliation"
    run["stop_reason"] = reason
    run["reconciliation"] = {
        "recorded_at": now(), "node": path, "agent_run_id": node.get("last_run_id"),
        "input_digest": node.get("last_input_digest"), "observed_status": status or node["status"], "reason": reason,
    }
    if node["status"] == "dispatched":
        warn_external_submission(ctx, run, run["reconciliation"])
    return _store.save_run_state(ctx.run_dir, run, changes=[("reconciliation_required", run["reconciliation"])], on_event=ctx.on_event)


def _require_verified_trial(
    run: dict, report: dict, review: dict, candidate: str, incumbent: str,
) -> tuple[dict[str, Any], str]:
    trial = review.get("trial")
    if not isinstance(trial, dict) or not trial:
        raise ValueError(f"Missing verified trial review feedback for round {run['round']}; refusing silent rollback")
    requested = trial.get("candidate_disposition")
    valid = (
        requested in _agent_receipts.VALID_CANDIDATE_DISPOSITIONS
        and trial.get("measured_candidate") == candidate
        and trial.get("comparator_commit") == incumbent
        and review["verdict"] in ("approve", "request-changes")
        and not _acceptance._receipt_failure(report)
        and (requested != "diagnostic_only" or candidate == incumbent)
        and isinstance(trial.get("measured_delta_summary"), str)
        and len(trial["measured_delta_summary"]) <= _agent_receipts.MAX_MEASURED_DELTA_SUMMARY_CHARS
        and isinstance(trial.get("falsified_constraints"), list)
    )
    if not valid:
        raise ValueError(f"Invalid or unverified trial review feedback for round {run['round']}; refusing silent rollback")
    return trial, str(requested)


def _resolve_trial_disposition(
    run: dict, trial: dict, receipt: dict, report: dict, reviewer: dict,
) -> tuple[str, str | None, str | None]:
    """Return the disposition, measurement identity and any explicit check failure."""
    requested = trial["candidate_disposition"]
    changed = receipt.get("round_end_head") != receipt.get("round_start_head")
    view = receipt.get("workspace_repo_view") or {}
    if changed and view.get("commit") != receipt.get("round_end_head"):
        raise ValueError("missing_workspace_repo_view: preserve candidate for reconciliation")
    require_conclusive_check(run, receipt, trial, report)
    if requested != "advance_incumbent":
        return requested, None, None
    acceptance = report.get("acceptance_command") or {}
    if acceptance.get("passed") is False:
        reason = next((check["reason"] for check in acceptance["checks"]
                       if not check["passed"] and check.get("reason")), "failed")
        return "discard_to_incumbent", None, f"acceptance_command_failed:{reason}"
    measurement = advancement_measurement(run, receipt, trial, reviewer)
    if (not measurement or evidence_exclusion(report)
            or (run["admission"].get("acceptance_command") is not None and acceptance.get("passed") is not True)):
        raise ValueError("Incumbent advancement requires a complete, verified paired measurement")
    return requested, measurement, None


def _settle_trial(ctx: ExecContext, run: dict, report: dict, captures: dict | None, slots) -> str | None:
    """Bind a verified trial to its entering incumbent before advancing or closing the loop."""
    writer = next(leaf for leaf in run["leaves"] if leaf["path"] == slots.writer)
    verified, error = _preverify._resolve_verified_workspace_capture(ctx, run, writer, captures)
    if not verified:
        raise ValueError(error or "Missing verified experiment capture")
    receipt, artifact = verified
    incumbent = run.get("working_incumbent_head")
    candidate = receipt.get("round_end_head")
    entering, _ = incumbent_at(run, run["round"], slots)
    if (not incumbent or incumbent != entering or not candidate or receipt["round_start_head"] != incumbent
            or not ws_identity.verified_clean(receipt)):
        raise ValueError("Unverified, dirty or mismatched experiment workspace")
    rows = {row["node"]: row for row in report["leaf_results"]}
    review = rows[slots.reviewer]
    trial, requested = _require_verified_trial(run, report, review, candidate, incumbent)
    disposition, measurement, downgrade_reason = _resolve_trial_disposition(
        run, trial, receipt, report, run["node_states"][slots.reviewer],
    )
    advance = disposition == "advance_incumbent"
    settlement: dict[str, Any] = {
        "round": run["round"], "candidate_disposition": disposition, "measured_candidate": candidate,
        "comparator_commit": incumbent, "verdict": review["verdict"], "artifact_sha256": artifact["sha256"],
        "review_sha256": review["output_sha256"], "review_summary": review["summary"][:512],
        "measurement_ref": trial["measurement_ref"], "measured_delta_summary": trial["measured_delta_summary"],
        "falsified_constraints": trial["falsified_constraints"],
        "advisory_observations": rows[slots.writer].get("advisory_observations", []),
    }
    if measurement is not None:
        settlement["measurement_sha256"] = measurement
        for revision in run.get("contract_revisions", ()):
            if revision["measurement_ref"] == measurement and revision["grade"].get("verified_gain") is True:
                settlement["revision_sha256"] = revision["revision_sha256"]

    settlement.update(trial_exclusion(rows[slots.writer], review, receipt))
    if downgrade_reason is not None:
        settlement["requested_disposition"] = requested
        settlement["downgrade_reason"] = downgrade_reason
    context = run["initial_context"]
    workspace = Path(run["config"]["workspace_dir"])
    intent_id = None
    if candidate != incumbent and not advance:
        intent_id = canonical_sha256({"run": run["run_id"], "discard": run["round"]})[:16]
        result = ws_rollback.rollback_workspace_to_commit(workspace, ws_rollback.WorkspaceRollbackRequest(
            run_id=run["run_id"], from_round=run["round"], decision_id=intent_id, intent_dir=ctx.run_dir,
            target_head=incumbent, expected_identity=context["workspace_identity"], expected_abandoned_head=candidate,
            expected_branch=context["workspace_branch"],
        ))
        settlement["abandoned_ref"] = result.abandoned_ref
    else:
        with ws_identity.workspace_lock(workspace):
            ws_rollback.verify_trial_workspace(workspace, context, candidate)
        if advance:
            run["working_incumbent_head"] = candidate
            run["working_incumbent_view"] = receipt["workspace_repo_view"]
    settlement["working_incumbent_head"] = run["working_incumbent_head"]
    settlement["working_incumbent_view"] = run["working_incumbent_view"]
    run["settlement"] = settlement
    if advance:
        run.pop("stagnation_advisory", None)
        run.pop("measurement_cohort", None)
    report.update(_acceptance.incumbent_fields(run))
    return intent_id


def _save_settled(
    ctx: ExecContext,
    run: dict,
    intent_id: str | None,
    event: tuple[str, dict],
    settlement: dict | None = None,
) -> dict:
    changes: list[tuple[str, dict]] = []
    changes.append(event)
    settled = settlement if settlement is not None else run.get("settlement") or {}
    if settled.get("downgrade_reason") is not None:
        changes.insert(0, ("trial_disposition_downgraded", {
            "round": settled["round"],
            "requested_disposition": settled["requested_disposition"],
            "effective_disposition": settled["candidate_disposition"],
            "downgrade_reason": settled["downgrade_reason"],
            "measured_candidate": settled["measured_candidate"],
            "comparator_commit": settled["comparator_commit"],
        }))
    epoch = run["fencing_epoch"]
    try:
        return _store.save_run_state(ctx.run_dir, run, changes=changes, on_event=ctx.on_event)
    finally:
        # save_run_state advances the in-memory epoch only after the transaction commits, before notifying listeners.
        if intent_id is not None and run["fencing_epoch"] == epoch + 1:
            ws_rollback.clear_rollback_intent(ctx.run_dir, intent_id)


def sprint_boundary(ctx: ExecContext, run: dict) -> dict | None:
    """After a terminal trial reopen the writer. A later clean return can end exploration."""
    slots = trial_slots(run)
    if not slots or not run.get("trial_measurements"):
        return None
    writer = run["node_states"][slots.writer]
    reviewer = run["node_states"][slots.reviewer]
    if writer["status"] != "completed" or reviewer["status"] != "pending":
        return None
    if writer.get("challenge_requested") and not run.get("sprint_challenge"):
        leaf = next(item for item in run["leaves"] if item["path"] == slots.writer)
        try:
            if hold := _challenges.hold(ctx, run, _acceptance._acceptance_leaf_row(ctx, run, leaf)):
                return hold
        except (OSError, ValueError) as error:
            return record_reconciliation(ctx, run, slots.writer, str(error))
    shot = run["trial_measurements"][-1]
    receipt = writer["workspace_receipt"]
    check = receipt.get("acceptance_check") or {}
    if check.get("reused_attempt"):
        return None
    candidate = receipt["round_end_head"]
    incumbent = run["working_incumbent_head"]
    has_challenge = has_round_assumption_challenge(run, writer, run=run)
    if shot["purpose"] == "milestone":
        if writer["last_run_id"] != shot["attempt_id"]:
            return None
        grant = run.get("revised_contract") or (run.get("admission") or {}).get("measurement_contract") or {}
        role_map = grant.get("measurement_roles")
        shot_role = shot.get("measurement_role") or confirmation.resolve_measurement_role(
            shot["configuration_ref"], role_map,
        )
        command = (run.get("admission") or {}).get("acceptance_command")
        try:
            verdict_ok = (
                isinstance(command, dict)
                and ws_acceptance.producer_acceptance_verdict(receipt, command, "Trial writer") == "passed"
            )
        except (KeyError, ValueError):
            verdict_ok = False
        custody_ok = bool(
            verdict_ok
            and not _capture_exclusion(receipt)
            and check.get("producer_kind") in trial_custody._INDEPENDENT
            and check.get("measurement_ref") == shot["measurement_ref"]
            and receipt.get("round_start_head") == incumbent
        )
        shots_exhausted = type(grant.get("shot_limit")) is int and run.get("shots_spent", 0) >= grant["shot_limit"]
        if not trial_custody.should_skip_milestone_review(
            purpose=shot["purpose"],
            admitted_optimization_sprint=True,
            round_end_head=candidate,
            incumbent_commit=incumbent,
            has_held_challenge=has_challenge,
            is_final_delivery=run["round"] >= run["config"]["budget"]["max_rounds"] or shots_exhausted,
            needs_reconciliation=bool(run.get("pending_measurement") or run.get("reconciliation")),
            workspace_clean=ws_identity.verified_clean(receipt) and capture_complete(receipt),
            measurement_status=shot["status"],
            verified_gain=shot.get("verified_gain"),
            has_contradictory_controls=bool(shot.get("control_refs")),
            has_optimization_risk_flags=bool(check.get("optimization_risk_flags")),
            custody_verified=custody_ok,
            is_cold_final=confirmation.role_is_final(shot_role),
        ):
            return None
        try:
            leaf = next(item for item in run["leaves"] if item["path"] == slots.writer)
            _completion.verify_completed_workspace_leaf(ctx.run_dir, run, leaf)
            entering, _ = incumbent_at(run, run["round"], slots)
            if entering != incumbent or receipt.get("round_start_head") != incumbent:
                raise ValueError("Unverified or mismatched experiment workspace")
            verified_shot(run, receipt, check)
            workspace = Path(run["config"]["workspace_dir"])
            context = run["initial_context"]
            intent_id = canonical_sha256({"run": run["run_id"], "discard": run["round"]})[:16]
            result = ws_rollback.rollback_workspace_to_commit(workspace, ws_rollback.WorkspaceRollbackRequest(
                run_id=run["run_id"], from_round=run["round"], decision_id=intent_id, intent_dir=ctx.run_dir,
                target_head=incumbent, expected_identity=context["workspace_identity"],
                expected_abandoned_head=candidate, expected_branch=context["workspace_branch"],
            ))
            run["review_skip"] = skip = {
                "reason": "deterministic_non_advancing_milestone",
                "candidate_disposition": "discard_to_incumbent",
                "round": run["round"],
                "measured_candidate": candidate,
                "comparator_commit": incumbent,
                "working_incumbent_head": incumbent,
                "artifact_sha256": receipt["artifact_sha256"],
                "measurement_ref": shot["measurement_ref"],
                "measurement_status": shot["status"],
                "abandoned_ref": result.abandoned_ref,
            }
            details = _progression.begin_next_round(run, source="exploration", note="")
            run["round_history"][-1]["partial"] = True
            epoch = run["fencing_epoch"]
            try:
                return _store.save_run_state(ctx.run_dir, run, changes=[
                    ("milestone_review_skipped", skip), ("round_started", details),
                ], on_event=ctx.on_event)
            finally:
                if run["fencing_epoch"] == epoch + 1:
                    ws_rollback.clear_rollback_intent(ctx.run_dir, intent_id)
        except (OSError, ValueError) as error:
            return record_reconciliation(ctx, run, slots.writer, str(error))
    if shot["purpose"] != "trial":
        return None
    if writer["last_run_id"] == shot["attempt_id"]:
        _measurement_history.retain_attempt(ctx.state, run, slots.writer)
        writer.pop("timeout_grant", None)  # The cumulative sprint grant excludes external waiting.
        _admission.reset_node_outcome(writer, retry_round=run["round"])
        writer["workspace_round"]["interrupted_head"] = candidate
        _checkpoints.sync_cursor(run)
        return _store.save_run_state(ctx.run_dir, run, changes=[("trial_writer_reopened", {
            "round": run["round"], "node": slots.writer, "measurement_ref": shot["measurement_ref"],
        })], on_event=ctx.on_event)
    if not trial_custody.should_skip_milestone_review(
        purpose=shot["purpose"], admitted_optimization_sprint=True, round_end_head=candidate,
        incumbent_commit=incumbent, has_held_challenge=has_challenge,
        is_final_delivery=run["round"] >= run["config"]["budget"]["max_rounds"],
        needs_reconciliation=bool(run.get("pending_measurement") or run.get("reconciliation")),
        workspace_clean=ws_identity.verified_clean(receipt) and capture_complete(receipt),
    ):
        return None
    try:
        leaf = next(item for item in run["leaves"] if item["path"] == slots.writer)
        _completion.verify_completed_workspace_leaf(ctx.run_dir, run, leaf)
        with ws_identity.workspace_lock(Path(run["config"]["workspace_dir"])):
            ws_rollback.verify_trial_workspace(Path(run["config"]["workspace_dir"]), run["initial_context"], incumbent)
            run["review_skip"] = skip = {"reason": "clean_unchanged_exploration", "round": run["round"],
                                          "working_incumbent_head": incumbent, "artifact_sha256": receipt["artifact_sha256"]}
            details = _progression.begin_next_round(run, source="exploration", note="")
            run["round_history"][-1]["partial"] = True
            return _store.save_run_state(ctx.run_dir, run, changes=[
                ("milestone_review_skipped", skip), ("round_started", details),
            ], on_event=ctx.on_event)
    except (OSError, ValueError) as error:
        return record_reconciliation(ctx, run, slots.writer, str(error))


def _can_auto_accept(
    run: dict[str, Any],
    leaves: Sequence[dict[str, Any]],
    report: dict[str, Any],
    evidence_trust: dict[str, Any] | None,
) -> bool:
    if (report.get("host_check_failure") or report.get("evidence_incomplete") or slice_metrics.budget_exceeded(run)
            or not ledger.settled(run.get("initial_context", {}), report)):
        return False
    try:
        _completion.verify_settled_incumbent(run, report, automatic=True)
    except ValueError:
        return False
    acc = report.get("acceptance_command")
    if isinstance(acc, dict) and not acc.get("passed"):
        return False
    outcome = _completion.review_outcome(report["review_verdicts"], report["leaf_results"])
    if outcome.failure or report.get("all_reviews_approved") is not outcome.approved:
        return False
    return outcome.approved or (
        not report["review_verdicts"] and evidence_trust is None
        and _completion.is_readonly_reviewless_auto_eligible(run, report, leaves=leaves)
    )


def finish_round_or_loop(
    ctx: ExecContext,
    run: dict[str, Any],
    *,
    preverified_captures: dict[str, tuple[str, tuple[dict[str, Any], dict[str, Any]] | None, str | None]] | None = None,
) -> dict[str, Any]:
    """Persist a new auto-revision round or the final acceptance state."""
    leaves = _admission.bind_frozen_review_requirements(ctx.run_dir, run, complete=True)
    try:
        report = _acceptance.build_acceptance_report(ctx, run, leaves, preverified_captures=preverified_captures)
        evidence_trust = report.get("evidence_trust")
        rejected = {row["node"] for row in report["review_verdicts"]
                    if row["review_requirement"] == "required" and row["verdict"] == "request-changes"}
        stop = _store.read_stop_reason(ctx.run_dir, run)
        if stop is not None:
            return _progression.finalize_stopped(ctx.run_dir, run, stop, on_event=ctx.on_event)
        decision, carried = _progression._round_decision(ctx, run, leaves, report, bool(rejected))
        metric_loop = "feedback_node" in run["config"].get("loop", {})
        review_only = not metric_loop and bool(rejected) and not _acceptance._has_revision_producer(run, leaves, report)
        revise = decision == "continue" and not report.get("retained_rejections") and not review_only
        revision_notes = _progression._reviewer_rejection_notes(ctx, run, leaves, report) if revise else None
    except (OSError, ValueError, RecursionError) as error:
        return _progression._end_failed_round(ctx, run, f"Invalid loop feedback: {error}")
    if ("benchmark" in run["config"].get("loop", {}) and decision not in
            {"continue", "target", "max_rounds", "ceiling_reached"}):
        detail = run["loop_feedback"].get("review_error")
        return _progression._end_failed_round(ctx, run, f"{decision}: {detail}" if detail else decision)
    intent_id, settled = None, None
    if slots := trial_slots(run):
        try:
            review = next(row for row in report["leaf_results"] if row["node"] == slots.reviewer)
            if not _acceptance.has_pure_review_contract_gap(report):
                if hold := _challenges.hold(ctx, run, review):
                    return hold
                intent_id = _settle_trial(ctx, run, report, preverified_captures, slots)
                settled = run.get("settlement")
        except (OSError, ValueError) as error:
            return record_reconciliation(ctx, run, slots.writer, str(error))
    if revision_notes is not None:
        notes, blockers = revision_notes
        details = _progression.begin_next_round(
            run, source="loop-feedback" if metric_loop else "independent-reviewer", note=carried if metric_loop else notes,
            revision=_control_flow.revision_fields(report), review_blockers=blockers,
            review_context=notes if metric_loop else "",
        )
        return _save_settled(ctx, run, intent_id, ("round_started", details), settled)
    final_gate = run["checkpoints"].get(profiles.FINAL_ACCEPT_GATE, {"mode": "human", "when": "after"})
    run["acceptance_report"] = report
    adoption_blocked = evidence_trust is not None and not evidence_trust["measured_adoption_eligible"]
    if decision == "max_rounds":
        run["loop_stop_reason"] = decision
    if (final_gate["mode"] == "human" or rejected or not _can_auto_accept(run, leaves, report, evidence_trust)
            or adoption_blocked or decision == "max_rounds"):
        event = _pauses._pause_final_acceptance(ctx, run, report, rejected=bool(rejected), evidence_trust=evidence_trust)
    else:
        run["status"] = "completed"
        run["pending_decision"] = None
        run["finished_at"] = now()
        event = ("run_completed", {"round": run["round"], "auto_accepted": True})
    return _save_settled(ctx, run, intent_id, event, settled)


def _verified_stop(ctx, run, policy):
    path = policy["producer"]
    leaves = _admission.bind_frozen_review_requirements(ctx.run_dir, run, complete=False)
    leaf = next(leaf for leaf in leaves if leaf["path"] == path)
    original = _agent_receipts.verify_agent_leaf(ctx.state, run, leaf)
    marker = _control_flow.stop_marker(_agent_receipts.response_text(original.document), policy["dispositions"],
                                       observed_refs=_task_context.diagnostic_evidence_refs(run, leaf, original))
    if marker is not None:
        return {"producer": path, "result_sha256": original.receipt["result_sha256"], **marker}
    return None


def diagnostic_pending(ctx, run, path):
    policy = run["admission"].get("stop_on")
    if not policy or path != policy["producer"]:
        return False
    try:
        return _verified_stop(ctx, run, policy) is not None
    except (OSError, ValueError, RecursionError):
        # Drain before recording the verification failure at the round boundary.
        return True


def should_pause_after_leaf(ctx: ExecContext, run: dict[str, Any], path: str) -> bool:
    """Pause the round after a writer, verified triage, or pending diagnostic stop settles."""
    if (run["admission"].get("trial_roles") or {}).get("writer") == path:
        # Settle the sprint before the DAG can reserve a downstream reviewer.
        return True
    return (path == tiering.TRIAGE_LEAF and _completion.triage_ready(run)) or diagnostic_pending(ctx, run, path)


def diagnostic_exit(ctx, run):
    """Called after draining the live window and on recovery before any new reservation."""
    policy = run.get("admission", {}).get("stop_on")
    if not policy or run["node_states"][policy["producer"]]["status"] != "completed":
        return None
    path = policy["producer"]
    try:
        marker = _verified_stop(ctx, run, policy)
    except (OSError, ValueError, RecursionError) as error:
        return _progression._end_failed_round(ctx, run, f"Invalid diagnostic result for {path}: {error}")
    if marker is None:
        return None
    run["diagnostic_stop"] = marker
    return _progression.finalize_stopped(ctx.run_dir, run, f"diagnostic_stop:{marker['stop_disposition']}", on_event=ctx.on_event)


def triage_short_circuit(ctx, run, *, preverified_captures=None):
    """Settle the verified triage attempt before any specialist becomes dispatchable."""
    if not _completion.triage_ready(run):
        return None
    leaves = _admission.bind_frozen_review_requirements(ctx.run_dir, run, complete=True)
    triage = next(leaf for leaf in leaves if leaf["path"] == tiering.TRIAGE_LEAF)
    entry = _acceptance._acceptance_leaf_entry(ctx, run, triage, preverified=preverified_captures)
    if stop := _store.read_stop_reason(ctx.run_dir, run):
        return _progression.finalize_stopped(ctx.run_dir, run, stop, on_event=ctx.on_event)
    result = entry[0]
    if result["status"] != "completed":
        return _progression._end_failed_round(ctx, run, result["summary"])
    gap = result.get("review_contract_gap")
    if not findings.triage_rejected(result):
        approved = result["verdict"] == "approve"
        diagnostic = tiering.diagnostic(
            "review_triage_passed" if approved else "review_triage_ungrounded", "Proceeding to specialist review",
            "triage approved the candidate" if approved else "triage objection lacks a frozen location or supporting evidence",
            "--triage-prepass off", round=run["round"], agent_run_id=result["agent_run_id"],
        )
        if diagnostic not in run["admission"]["diagnostics"]:
            run["admission"]["diagnostics"].append(diagnostic)
            _store.save_run_state(ctx.run_dir, run, changes=[(diagnostic["code"], diagnostic)], on_event=ctx.on_event)
        return None
    report = _acceptance.build_acceptance_report(
        ctx, run, leaves, preverified_captures=preverified_captures, triage_entry=entry,
    )
    run.update(acceptance_report=report, stop_reason="triage_short_circuited")
    diagnostic = tiering.diagnostic(
        "review_triage_short_circuited", "Skipped specialist dispatch",
        "triage response contract gap" if gap else "triage requested changes", "--triage-prepass off",
        skipped_paths=report["skipped_by_triage"], round=run["round"], agent_run_id=result["agent_run_id"],
    )
    run["admission"]["diagnostics"].append(diagnostic)
    event = _pauses._pause_final_acceptance(ctx, run, report, rejected=True, evidence_trust=report.get("evidence_trust"))
    return _store.save_run_state(ctx.run_dir, run, changes=[(diagnostic["code"], diagnostic), event], on_event=ctx.on_event)
