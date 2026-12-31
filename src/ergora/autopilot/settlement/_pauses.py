"""Derive operator choices and publish final and leaf checkpoint summaries."""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

from ergora.autopilot.attempts import tool_nodes
from ergora.autopilot.inputs import _provenance
from ergora.autopilot.policy import _control_flow, profiles, slice_metrics
from ergora.autopilot.policy._types import ExecContext
from ergora.autopilot.settlement import _acceptance
from ergora.autopilot.state import _checkpoints, _rounds, _store
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.storage.assets import canonical_sha256


def _rejected_acceptance_reason(run: dict[str, Any], report: dict, at_max: bool) -> str:
    if "feedback_node" not in run["config"].get("loop", {}) and not _acceptance._has_revision_producer(run, run["leaves"], report):
        return (
            "Independent review requested changes on a review-only workflow "
            "(no producer leaf to revise the candidate). Operator decision required."
        )
    limit = " and max_rounds was reached" if at_max else ""
    return f"Independent review requested changes{limit}. Operator decision required."


def _can_extend_budget(run: dict[str, Any], *, kind: str | None = None) -> bool:
    if "owner_clock" in run or "benchmark" in run["config"].get("loop", {}):
        return False
    budget = run["config"]["budget"]
    if kind == "budget_exhausted":
        if "tool_clock" in (run.get("admission") or {}):
            return False
        elapsed_ceil = math.ceil(float(run.get("execution_elapsed_seconds") or 0.0))
        return int(budget["wall_seconds"]) < profiles.MAX_WALL_SECONDS and elapsed_ceil < profiles.MAX_WALL_SECONDS
    if kind == "final_acceptance":
        return int(budget["max_rounds"]) < profiles.MAX_ROUNDS and not _rounds.is_unsettled_trial(run)
    return True


def _with_extend_option(options: list[str], run: dict[str, Any], *, at_max: bool) -> list[str]:
    if not at_max or not _can_extend_budget(run, kind="final_acceptance") or "extend" in options:
        return options
    if "abort" in options:
        idx = options.index("abort")
        return [*options[:idx], "extend", *options[idx:]]
    return [*options, "extend"]


def _snapshot_has_rollback_head(
    snapshot: dict[str, Any],
    ws_paths: Sequence[str],
    *,
    is_live: bool = False,
) -> bool:
    node_states = snapshot.get("node_states")
    if not isinstance(node_states, dict):
        return False
    completed: list[tuple[int, dict[str, Any] | None]] = []
    for path in ws_paths:
        node = node_states.get(path)
        if not isinstance(node, dict) or node.get("status") != "completed":
            continue
        c_round = node.get("completed_round")
        if type(c_round) is not int or c_round < 1:
            return False
        receipt = node.get("workspace_receipt")
        completed.append((c_round, receipt if isinstance(receipt, dict) else None))
    if not completed or (not is_live and len(completed) != len(ws_paths)):
        return False
    max_round = max(c_round for c_round, _ in completed)
    if is_live and len(completed) < len(ws_paths):
        snap_round = snapshot.get("round")
        if type(snap_round) is not int or max_round != snap_round:
            return False
    latest = [receipt for c_round, receipt in completed if c_round == max_round]
    return all(
        receipt is not None
        and ws_identity.verified_clean(receipt)
        and isinstance(receipt.get("round_end_head"), str)
        and bool(ws_identity._HEX_HASH_RE.fullmatch(receipt["round_end_head"]))
        for receipt in latest
    )


def _can_rollback(run: dict[str, Any], *, kind: str) -> bool:
    if (
        kind not in ("final_acceptance", "node_checkpoint")
        or "benchmark" in run["config"].get("loop", {})
        or not run["config"].get("workspace_dir")
        or int(run["round"]) >= int(run["config"]["budget"]["max_rounds"])
        or (kind == "final_acceptance" and _rounds.is_unsettled_trial(run))
    ):
        return False
    ws_paths = [leaf["path"] for leaf in run.get("leaves", ()) if ws_identity.workspace_authorized(run["config"], leaf)]
    if not ws_paths:
        return False
    if _snapshot_has_rollback_head(run, ws_paths, is_live=True):
        return True
    return any(
        isinstance(entry, dict)
        and entry.get("partial") is not True
        and _snapshot_has_rollback_head(entry, ws_paths, is_live=False)
        for entry in run.get("round_history", ())
    )


def _with_rollback_option(
    options: list[str], run: dict[str, Any], *, kind: str,
) -> list[str]:
    if "rollback" in options or not _can_rollback(run, kind=kind):
        return options
    if "abort" in options:
        idx = options.index("abort")
        return [*options[:idx], "rollback", *options[idx:]]
    return [*options, "rollback"]


def _acceptance_gate_reason(
    run: dict[str, Any], report: dict[str, Any], *, rejected: bool, at_max: bool,
) -> str:
    acc = report.get("acceptance_command")
    if retained := report.get("retained_rejections"):
        return f"Required review requested changes outside the revision scope: {', '.join(retained)}. Operator decision required."
    if rejected:
        return _rejected_acceptance_reason(run, report, at_max)
    if isinstance(acc, dict) and not acc.get("passed"):
        details = "; ".join(f"{item['node']}={item['reason']}" for item in acc.get("checks", ()) if not item.get("passed"))
        return f"Host acceptance_command did not pass ({details or 'failed'}). Operator decision required."
    if not report["all_reviews_approved"]:
        if not report["review_verdicts"]:
            return "All workflow nodes completed (no reviewer leaf declared); ready for operator acceptance."
        return "Required reviewer approval is missing. Operator acceptance required."
    return "All workflow nodes completed; ready for final human acceptance."


def _final_acceptance_reason_and_options(
    run: dict[str, Any],
    report: dict[str, Any],
    *,
    rejected: bool,
    evidence_trust: dict[str, Any] | None,
) -> tuple[str, list[str]]:
    at_max = "benchmark_sha256" in run or run["round"] >= run["config"]["budget"]["max_rounds"]
    unsettled_trial = _rounds.is_unsettled_trial(run)
    failure = _acceptance._receipt_failure(report)
    if evidence_trust is not None and not evidence_trust["measured_adoption_eligible"]:
        reason = (
            f"Measured-adoption review retained evidence_trust_level={evidence_trust['evidence_trust_level']} "
            f"(measured_adoption_eligible=false); {evidence_trust['reason']}"
        )
        base = ["abort"] if (at_max or unsettled_trial) else ["revise", "abort"]
        return (f"{failure}. {reason}" if failure else reason), _with_extend_option(base, run, at_max=at_max)
    if failure is not None:
        base = ["abort"] if (at_max or unsettled_trial) else ["revise", "abort"]
        if _acceptance.retryable_review_gaps(run, report):
            base.insert(0, "retry")
        return failure, _with_extend_option(base, run, at_max=at_max)
    if evidence_trust is not None and not report["all_reviews_approved"]:
        base = ["abort"] if (at_max or unsettled_trial) else ["revise", "abort"]
        return "Measured-adoption acceptance requires independent reviewer approval.", _with_extend_option(base, run, at_max=at_max)
    if run.get("loop_stop_reason") == "max_rounds" and not rejected:
        options = _with_extend_option(["approve", "abort"], run, at_max=at_max)
        if "extend" in options:
            text = "Round budget exhausted. Review the completed evidence. Extend max_rounds or approve/abort."
        else:
            text = "Round budget exhausted. Review the completed evidence and approve or abort."
        return text, options
    reason = _acceptance_gate_reason(run, report, rejected=rejected, at_max=at_max)
    if slice_metrics.budget_exceeded(run):
        reason = "Binding slice budget exceeded or unavailable. Approval requires --waive-slice-budget REASON."
    options = ["approve", "abort"] if at_max else ["approve", "revise", "abort"]
    return reason, _with_extend_option(options, run, at_max=at_max)


def quality_facts(
    run,
    report,
    leaves,
    *,
    historical_tightened: bool | None = None,
    allow_catalog_fallback: bool = True,
):
    workflow = run["workflow"]
    maximum = run["config"]["budget"]["max_rounds"]
    frozen_default = (run.get("admission") or {}).get("default_max_rounds_exceeds_one")
    operator_tightened: bool | None
    if maximum != 1:
        operator_tightened = False
    elif type(frozen_default) is bool:
        operator_tightened = frozen_default
    elif type(historical_tightened) is bool:
        operator_tightened = historical_tightened
    elif allow_catalog_fallback:
        kind = profiles._workflow_budget_kind(workflow["id"], workflow.get("version"))
        operator_tightened = (profiles._workflow_defaults(kind)["max_rounds"] or 1) > 1
    else:
        operator_tightened = None
    rejected = {row["node"] for row in report["review_verdicts"]
                if row["review_requirement"] == "required" and row["verdict"] == "request-changes"}
    producer = (any(leaf["role"] != "reviewer" for leaf in leaves)
                and _acceptance._has_revision_producer(run, leaves, report))
    return {"has_revision_producer": producer, "workflow_id": workflow["id"],
            "loop_stop_reason": run.get("loop_stop_reason"), "max_rounds": maximum,
            "operator_tightened": operator_tightened,
            "acceptance_command_passed": (report.get("acceptance_command") or {}).get("passed"),
            "rejected_reviewers": sorted(leaf["path"] for leaf in leaves if leaf["short_path"] in rejected)}


def final_choices(run: dict, report: dict, *, rejected: bool, evidence_trust: dict | None) -> dict:
    reason, options = _final_acceptance_reason_and_options(
        run, report, rejected=rejected, evidence_trust=evidence_trust,
    )
    fields = {"summary": reason, "options": _with_rollback_option(options, run, kind="final_acceptance"),
              "all_reviews_approved": report["all_reviews_approved"]}
    if report.get("triage_short_circuited") and report["leaf_results"][0].get("triage_grounded"):
        card = _checkpoints.decision_card("triage_short_circuit", **_rounds.triage_binding(run))
        fields["decision_card"] = card
        fields["options"] = [*card["allowed_actions"], *fields["options"]]
    return fields


def _pause_final_acceptance(
    ctx: ExecContext,
    run: dict[str, Any],
    report: dict[str, Any],
    *,
    rejected: bool,
    evidence_trust: dict[str, Any] | None = None,
) -> tuple[str, dict]:
    run["status"] = "awaiting_acceptance"
    choices = final_choices(run, report, rejected=rejected, evidence_trust=evidence_trust)
    expires_epoch, expires_iso = _checkpoints.checkpoint_expiry(run, ctx.clock)
    issuance = _checkpoints.decision_issuance(run)
    decision_id = _checkpoints.new_decision_id(
        run, profiles.FINAL_ACCEPT_GATE, "after", card=choices.get("decision_card"), issuance=issuance,
    )
    pending: dict[str, Any] = {
        "decision_id": decision_id,
        "kind": "final_acceptance",
        "node": profiles.FINAL_ACCEPT_GATE,
        "short_node": profiles.FINAL_ACCEPT_GATE,
        "phase": "after",
        "round": run["round"],
        "role": "operator",
        **({"issuance": issuance} if issuance > 0 else {}),
        **choices,
        **_acceptance.incumbent_fields(run),
        "expires_at": expires_iso,
        "expires_at_epoch": expires_epoch,
    }
    if evidence_trust is not None:
        pending["review_stage"] = evidence_trust["review_stage"]
        pending["evidence_trust_level"] = evidence_trust["evidence_trust_level"]
        pending["measured_adoption_eligible"] = bool(evidence_trust["measured_adoption_eligible"])
        pending["measured_adoption_status"] = evidence_trust["measured_adoption_status"]
    run["pending_decision"] = pending
    return "checkpoint_waiting", {
        **{key: pending[key] for key in ("kind", "node", "short_node", "phase", "round", "decision_id")},
        **choices,
        **_acceptance.incumbent_fields(run),
        **quality_facts(run, report, run["leaves"]),
    }


def _quota_pause_fields(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    nstate: dict[str, Any],
    *,
    kind: str = _provenance.QUOTA_DECISION_KIND,
) -> tuple[str, list[str], dict[str, Any]]:
    path = leaf["path"]
    raw_diag = nstate.get("failure_diagnostic")
    diag: dict[str, Any] = raw_diag if isinstance(raw_diag, dict) else {}
    override = _provenance.verified_leaf_fallback_decision(
        run, path, target_round=run.get("round"), run_dir=ctx.run_dir,
    )
    if override is not None:
        backend, model = override["backend"], override["model"]
    else:
        admitted = _provenance.declared_leaf_binding(ctx.run_dir, run, path)
        decl_backend, decl_model, _ = _provenance.binding_identity(admitted)
        backend = decl_backend or (diag.get("backend") if isinstance(diag.get("backend"), str) else None)
        model = decl_model if decl_backend is not None else (diag.get("model") if isinstance(diag.get("model"), str) else None)
    raw_excerpt = diag.get("excerpt")
    excerpt = raw_excerpt if isinstance(raw_excerpt, str) and raw_excerpt.strip() else nstate.get("summary")
    raw_signal = diag.get("signal")
    backend_label = f"{backend}:{model}" if backend and model else (backend or "provider")
    cause_label = (
        "provider content-policy rejection"
        if kind == _provenance.CONTENT_POLICY_DECISION_KIND
        else "provider quota exhaustion"
    )
    default_excerpt = (
        "provider content policy rejected"
        if kind == _provenance.CONTENT_POLICY_DECISION_KIND
        else "provider quota exhausted"
    )
    if "owner_clock" in run:
        summary = (
            f"Leaf {leaf['short_path']} paused due to {cause_label} on {backend_label} "
            f"({excerpt or default_excerpt}). Abort this owner-backed run and start a fresh run."
        )
        options = ["abort"]
    else:
        summary = (
            f"Leaf {leaf['short_path']} paused due to {cause_label} on {backend_label} "
            f"({excerpt or default_excerpt}). Use 'decide <run_id> retry' (or pass --fallback-backend) or 'abort'."
        )
        options = ["retry", "abort"]
    extra: dict[str, Any] = {
        "failure_kind": kind,
        "exhausted_backend": backend,
        "exhausted_model": model,
        "diagnostic_excerpt": excerpt,
        "failure_signal": raw_signal if isinstance(raw_signal, str) else None,
    }
    return summary, options, extra


def _pause_summary_and_options(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    kind: str,
    phase: str,
) -> tuple[str, list[str], dict[str, Any]]:
    nstate = run["node_states"][leaf["path"]]
    if kind in _provenance.FALLBACK_DECISION_KINDS:
        return _quota_pause_fields(ctx, run, leaf, nstate, kind=kind)
    if kind == "workspace_handoff_required":
        summary = (
            f"Leaf {leaf['short_path']} (role={leaf['role']}) requests workspace write/shell/network permissions "
            "beyond read-only Autopilot execution. Abort this run and obtain authorization through the project's "
            "development workflow before executing that leaf."
        )
        options = ["abort"]
    elif kind == "budget_exhausted":
        if _can_extend_budget(run, kind="budget_exhausted"):
            summary = f"{run['stop_reason']}. Use 'decide <run_id> extend --wall-seconds N' to continue or abort."
            options = ["extend", "abort"]
        else:
            summary = f"{run['stop_reason']}. Further work requires a fresh wall grant."
            options = ["abort"]
    elif kind == "external_action":
        summary = f"Approve the external action by {leaf['path']} for round {run['round']}."
        options = ["approve", "abort"]
    elif phase == "before":
        summary = f"Human checkpoint before node {leaf['short_path']} (role={leaf['role']}, round {run['round']})."
        options = ["approve", "revise", "abort"]
    else:
        summary = f"Human checkpoint after node {leaf['short_path']}: {nstate.get('summary') or '(completed)'}"
        options = ["approve", "abort"] if run["round"] >= run["config"]["budget"]["max_rounds"] else ["approve", "revise", "abort"]
    return summary, options, {}


def pause_at_leaf(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    *,
    kind: str,
    phase: str,
    check_failure: str | None = None,
    check_failed: bool = False,
) -> list[tuple[str, dict]]:
    nstate = run["node_states"][leaf["path"]]
    run["status"] = "awaiting_decision"
    summary, options, extra_fields = _pause_summary_and_options(ctx, run, leaf, kind, phase)
    if kind == "host_check_required":
        summary = f"{leaf['required_host_check']} required before {leaf['path']}. {check_failure}"
        options = ["abort"] if check_failed else ["retry", "abort"]
        extra_fields["host_check_status"] = "failed" if check_failed else "unavailable"
        if run["round"] < run["config"]["budget"]["max_rounds"]:
            options.insert(0, "revise")
    expires_epoch, expires_iso = _checkpoints.checkpoint_expiry(run, ctx.clock)
    handoff = _checkpoints.pending_writer_handoff(run, leaf["path"]) if kind == "node_checkpoint" and phase == "before" else None
    if handoff:
        summary = (f"Inspect web-derived design dossier {handoff['dossier_sha256']} before {leaf['path']}. "
                   f"Writer isolation {handoff['effective']}. {handoff['residual_risk']}")
        extra_fields["writer_handoff"] = handoff
        options = ["approve", "abort"]
    issuance = _checkpoints.decision_issuance(run)
    decision_id = _checkpoints.new_decision_id(run, leaf["path"], phase, card=handoff, issuance=issuance)
    action_fields = {}
    if kind == "external_action":
        action = tool_nodes.request(ctx.state, run, leaf, decision_id)
        action_fields = {"action": action["binding"]["request"], "action_sha256": _checkpoints.action_digest(action)}
        decision_id = canonical_sha256([decision_id, action_fields["action_sha256"]])[:16]
    if phase == "after" and (
        "benchmark" in run["config"].get("loop", {}) or _control_flow.node_revision_error(run, leaf["path"])
    ):
        options = [v for v in options if v != "revise"]
    options = _with_rollback_option(options, run, kind=kind)
    run["pending_decision"] = {
        "decision_id": decision_id,
        "kind": kind,
        "node": leaf["path"],
        "short_node": leaf["short_path"],
        "phase": phase,
        "round": run["round"],
        "role": leaf["role"],
        **({"issuance": issuance} if issuance > 0 else {}),
        "summary": summary,
        "verdict": nstate.get("verdict"),
        **action_fields,
        **extra_fields,
        "agent_run_id": nstate.get("last_run_id"),
        "input_digest": nstate.get("last_input_digest"),
        "expires_at": expires_iso,
        "expires_at_epoch": expires_epoch,
        "options": options,
    }
    changes = []
    if kind in _provenance.FALLBACK_DECISION_KINDS:
        pause_event = (
            _provenance.CONTENT_POLICY_PAUSE_EVENT
            if kind == _provenance.CONTENT_POLICY_DECISION_KIND
            else _provenance.QUOTA_PAUSE_EVENT
        )
        changes.append((
            pause_event,
            {
                "node": leaf["path"],
                "short_node": leaf["short_path"],
                "round": run["round"],
                "decision_id": decision_id,
                "exhausted_backend": extra_fields.get("exhausted_backend"),
                "exhausted_model": extra_fields.get("exhausted_model"),
                "failure_signal": extra_fields.get("failure_signal"),
                "diagnostic_excerpt": extra_fields.get("diagnostic_excerpt"),
                "options": options,
            },
        ))
    changes.append((
        "checkpoint_waiting",
        {
            "kind": kind,
            "node": leaf["path"],
            "short_node": leaf["short_path"],
            "phase": phase,
            "round": run["round"],
            "decision_id": decision_id,
            "options": options,
            "summary": summary,
            **({"writer_handoff": handoff} if handoff else {}),
        },
    ))
    return changes


def pause_for_headroom(ctx, run, error):
    run["stop_reason"] = str(error)
    changes = pause_at_leaf(ctx, run, error.leaf, kind="budget_exhausted", phase="before")
    run["pending_decision"].update(error.details)
    changes[-1][1].update(error.details)
    return _store.save_run_state(ctx.run_dir, run, changes=changes, on_event=ctx.on_event)


def pause_for_batch_wall_timeout(
    ctx: ExecContext,
    run: dict[str, Any],
    error: str,
    *,
    remaining_wall_seconds: float | None = None,
) -> dict[str, Any]:
    """Pause the round on a batch-wide wall timeout without fabricating a failure on any single leaf."""
    run["status"] = "awaiting_decision"
    run["stop_reason"] = f"Batch budget_exhausted: {error}"
    run["finished_at"] = None
    if _can_extend_budget(run, kind="budget_exhausted"):
        summary = f"{run['stop_reason']}. Use 'decide <run_id> extend --wall-seconds N' to continue or abort."
        options = ["extend", "abort"]
    else:
        summary = f"{run['stop_reason']}. Further work requires a fresh wall grant."
        options = ["abort"]
    expires_epoch, expires_iso = _checkpoints.checkpoint_expiry(run, ctx.clock)
    decision_id = _checkpoints.new_decision_id(run, "batch", "before")
    details: dict[str, Any] = {"reason": "batch_wall_timeout"}
    if remaining_wall_seconds is not None:
        details["remaining_wall_seconds"] = remaining_wall_seconds
    pending: dict[str, Any] = {
        "decision_id": decision_id,
        "kind": "budget_exhausted",
        "node": None,
        "short_node": "batch",
        "phase": "before",
        "round": run["round"],
        "role": "operator",
        "summary": summary,
        "options": options,
        "expires_at": expires_iso,
        "expires_at_epoch": expires_epoch,
        **details,
    }
    run["pending_decision"] = pending
    event = {
        "kind": "budget_exhausted",
        "node": None,
        "short_node": "batch",
        "phase": "before",
        "round": run["round"],
        "decision_id": decision_id,
        "options": options,
        "summary": summary,
        **details,
    }
    return _store.save_run_state(ctx.run_dir, run, changes=[("checkpoint_waiting", event)], on_event=ctx.on_event)

def pause_challenge(ctx: ExecContext, run: dict, path: str, card: dict) -> tuple[str, dict]:
    """Use the same card-bound decision ID and expiry as every other operator pause."""
    epoch, expiry = _checkpoints.checkpoint_expiry(run, ctx.clock)
    issuance = _checkpoints.decision_issuance(run)
    decision_id = _checkpoints.new_decision_id(run, path, "after", card=card, issuance=issuance)
    rule = card["rule"]
    pending = {
        "kind": card["kind"], "phase": "after", "node": path, "short_node": path.removeprefix("root/"),
        "decision_id": decision_id, "round": run["round"], "role": "operator", "decision_card": card,
        **({"issuance": issuance} if issuance > 0 else {}),
        "options": [*card["allowed_actions"], "abort"], "expires_at": expiry, "expires_at_epoch": epoch,
        "summary": (f"Hold {card['candidate_commit']} for {card['subject']}. "
                    f"Amend tolerance from {rule['tolerance']} to {rule['replacement']} or retain the original result."),
    }
    run.update(status="awaiting_decision", pending_decision=pending)
    return "checkpoint_waiting", pending
