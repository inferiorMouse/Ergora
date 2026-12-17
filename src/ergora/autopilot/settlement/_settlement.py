"""Settle candidate trials, verify incumbents and advance the bounded loop."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ergora.autopilot.attempts import _agent_receipts, _completion
from ergora.autopilot.inputs import _admission
from ergora.autopilot.policy import _control_flow, profiles, slice_metrics
from ergora.autopilot.policy._types import TERMINAL_STATUSES, ExecContext
from ergora.autopilot.prompts import _task_context
from ergora.autopilot.settlement import _acceptance, _pauses, _preverify, _progression
from ergora.autopilot.state import _store, external_ops
from ergora.autopilot.state._rounds import (
    advancement_measurement,
    incumbent_at,
    stagnation_advisory,
    trial_exclusion,
    trial_slots,
    verified_advance,
)
from ergora.autopilot.workspace.execution import rollback as ws_rollback
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.review import ledger, tiering
from ergora.storage.assets import canonical_sha256
from ergora.storage.state import now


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


def _resolve_trial_disposition(run: dict, trial: dict, receipt: dict, report: dict) -> tuple[str, str | None, str | None]:
    """Return the disposition, host measurement identity and any explicit check failure."""
    requested = trial["candidate_disposition"]
    changed = receipt.get("round_end_head") != receipt.get("round_start_head")
    view = receipt.get("workspace_repo_view") or {}
    if changed and view.get("commit") != receipt.get("round_end_head"):
        raise ValueError("missing_workspace_repo_view: preserve candidate for reconciliation")
    if requested != "advance_incumbent":
        return requested, None, None
    acceptance = report.get("acceptance_command") or {}
    if acceptance.get("passed") is False:
        reason = next((check["reason"] for check in acceptance["checks"]
                       if not check["passed"] and check.get("reason")), "failed")
        return "discard_to_incumbent", None, f"acceptance_command_failed:{reason}"
    measurement = advancement_measurement(run, receipt, trial)
    if not measurement or report.get("evidence_incomplete") or acceptance.get("passed") is not True:
        raise ValueError("Incumbent advancement requires a complete, verified paired measurement from acceptance_command")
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
    disposition, measurement, downgrade_reason = _resolve_trial_disposition(run, trial, receipt, report)
    advance = disposition == "advance_incumbent"
    settlement: dict[str, Any] = {
        "round": run["round"], "candidate_disposition": disposition, "measured_candidate": candidate,
        "comparator_commit": incumbent, "verdict": review["verdict"], "artifact_sha256": artifact["sha256"],
        "review_sha256": review["output_sha256"], "review_summary": review["summary"][:512],
        "measured_delta_summary": trial["measured_delta_summary"],
        "falsified_constraints": trial["falsified_constraints"],
        "advisory_observations": rows[slots.writer].get("advisory_observations", []),
    }
    if measurement is not None:
        settlement["measurement_sha256"] = measurement
    settlement.update(trial_exclusion(rows[slots.writer], review))
    if (report.get("acceptance_command") or {}).get("passed") is False:
        settlement["evidence_incomplete"] = True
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
    if advisory := stagnation_advisory(run):
        run["stagnation_advisory"] = advisory
    else:
        run.pop("stagnation_advisory", None)
    report.update(_acceptance.incumbent_fields(run))
    return intent_id


def _verified_advancement(run: dict, report: dict, slots) -> bool:
    rows = {row["node"]: row for row in report.get("leaf_results", ())}
    review = rows.get(slots.reviewer, {})
    if slots.writer not in rows or trial_exclusion(rows[slots.writer], review):
        return False
    receipt = run.get("node_states", {}).get(slots.writer, {}).get("workspace_receipt") or {}
    acceptance = report.get("acceptance_command") or {}
    settlement = run.get("settlement") or {}
    checks = [item for item in acceptance.get("checks", ()) if item.get("node") == slots.writer]
    return (not report.get("evidence_incomplete") and acceptance.get("passed") is True
            and len(checks) == 1 and checks[0].get("passed") is True
            and checks[0].get("measurement_sha256") == settlement.get("measurement_sha256")
            and checks[0].get("verifier_sha256") == (receipt.get("acceptance_check") or {}).get("verifier_sha256")
            and verified_advance(run, settlement, receipt, review.get("trial") or {}))


def verify_settled_incumbent(run: dict, report: dict) -> None:
    if not (slots := trial_slots(run)):
        return
    settlement = run.get("settlement") or {}
    entering, _ = incumbent_at(run, run["round"], slots)
    candidate = run["node_states"][slots.writer]["workspace_receipt"]["round_end_head"]
    advanced = settlement.get("candidate_disposition") == "advance_incumbent"
    if advanced and not _verified_advancement(run, report, slots):
        raise ValueError("Acceptance lacks a verified incumbent measurement")
    incumbent = candidate if advanced else entering
    if (not incumbent or settlement.get("comparator_commit") != entering
            or settlement.get("working_incumbent_view") != run.get("working_incumbent_view")
            or (advanced and (run.get("working_incumbent_view") or {}).get("commit") != candidate)
            or settlement.get("measured_candidate") != candidate
            or run.get("working_incumbent_head") != incumbent or settlement.get("working_incumbent_head") != incumbent
            or any(report.get(k) != v for k, v in _acceptance.incumbent_fields(run).items())):
        raise ValueError("Acceptance differs from settled working incumbent")


def _save_settled(
    ctx: ExecContext,
    run: dict,
    intent_id: str | None,
    event: tuple[str, dict],
    settlement: dict | None = None,
) -> dict:
    changes: list[tuple[str, dict]] = []
    if advisory := run.get("stagnation_advisory"):
        number = run["round"] if "settlement" in run else run["round"] - 1
        changes.append(("stagnation_advisory", {"round": number, **advisory}))
    if event[0] == "checkpoint_waiting":
        changes.insert(0, event)
    else:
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
    persisted = _store.save_run_state(ctx.run_dir, run, changes=changes, on_event=ctx.on_event)
    if intent_id is not None:
        ws_rollback.clear_rollback_intent(ctx.run_dir, intent_id)
    return persisted


def _can_auto_accept(
    run: dict[str, Any],
    leaves: Sequence[dict[str, Any]],
    report: dict[str, Any],
    evidence_trust: dict[str, Any] | None,
) -> bool:
    if (report.get("host_check_failure") or report.get("evidence_incomplete") or slice_metrics.budget_exceeded(run)
            or not ledger.settled(run.get("initial_context", {}), report)):
        return False
    if (slots := trial_slots(run)) and (
        report.get("candidate_disposition") != "advance_incumbent" or not _verified_advancement(run, report, slots)
    ):
        return False
    acc = report.get("acceptance_command")
    if isinstance(acc, dict) and not acc.get("passed"):
        return False
    outcome = _completion.review_outcome(report["review_verdicts"], report["leaf_results"])
    if outcome.failure or report.get("all_reviews_approved") is not outcome.approved:
        return False
    if outcome.approved:
        return True
    if not leaves or report["review_verdicts"] or evidence_trust is not None or "benchmark" in run["config"].get("loop", {}):
        return False
    return (
        all(row["status"] == "completed" for row in report["leaf_results"])
        and all("capability" not in leaf and bool(leaf.get("readonly_safe")) for leaf in leaves)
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
            {"continue", "target", "max_rounds", "ceiling_reached", "recurring_stall"}):
        detail = run["loop_feedback"].get("review_error")
        return _progression._end_failed_round(ctx, run, f"{decision}: {detail}" if detail else decision)
    intent_id, settled = None, None
    if slots := trial_slots(run):
        try:
            intent_id = _settle_trial(ctx, run, report, preverified_captures, slots)
            settled = run.get("settlement")
        except (OSError, ValueError) as error:
            return record_reconciliation(ctx, run, slots.writer, str(error))
    if revision_notes is not None:
        notes, blockers = revision_notes
        details = _progression.begin_next_round(
            run, source="loop-feedback" if metric_loop else "independent-reviewer", note=carried if metric_loop else notes,
            revision=_control_flow.revision_fields(report), review_blockers=blockers,
        )
        return _save_settled(ctx, run, intent_id, ("round_started", details), settled)
    final_gate = run["checkpoints"].get(profiles.FINAL_ACCEPT_GATE, {"mode": "human", "when": "after"})
    run["acceptance_report"] = report
    adoption_blocked = evidence_trust is not None and not evidence_trust["measured_adoption_eligible"]
    if decision in ("max_rounds", "recurring_stall"):
        run["loop_stop_reason"] = decision
    if (final_gate["mode"] == "human" or rejected or not _can_auto_accept(run, leaves, report, evidence_trust)
            or adoption_blocked or decision in ("max_rounds", "recurring_stall")):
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
    if not gap and result["verdict"] == "approve":
        diagnostic = tiering.diagnostic(
            "review_triage_passed", "Proceeding to specialist review", "triage approved the candidate",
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
