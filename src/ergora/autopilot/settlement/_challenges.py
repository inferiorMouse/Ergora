"""Preserve a challenged candidate across a single bounded operator decision."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from ergora.autopilot.attempts import _completion
from ergora.autopilot.inputs import _admission
from ergora.autopilot.policy import trial_custody
from ergora.autopilot.policy._types import ExecContext
from ergora.autopilot.settlement import _acceptance, _pauses
from ergora.autopilot.state import _checkpoints, _measurement_history, _measurements, _rounds, _store
from ergora.autopilot.workspace.execution import rollback
from ergora.autopilot.workspace.git import identity
from ergora.identity import canonical_json_bytes, canonical_sha256
from ergora.storage import blobs
from ergora.storage.assets import decode_record


def _verified_binding(ctx: ExecContext, run: dict, row: dict, writer: dict) -> tuple[dict, dict, dict] | None:
    fields = row.get("trial", row)
    grant = _measurements.active_contract(run)
    if ("assumption_challenge" not in fields or not grant or "sprint_challenge" in run
            or run.get("pending_measurement") or run.get("reconciliation")
            or any(d.get("round") == run["round"] and d.get("decision_card", {}).get("kind") == "assumption_challenge"
                   for d in run["decision_history"])):
        return None
    receipt = writer["workspace_receipt"]
    check = receipt.get("acceptance_check") or {}
    ref = check.get("measurement_ref")
    shot = next((s for s in run.get("trial_measurements", ()) if s["measurement_ref"] == ref), None)
    expected_comparator = (
        _measurement_history.expected_measurement_comparator(
            run,
            role=shot.get("measurement_role") or "comparable",
            candidate_commit=receipt["round_end_head"],
            round_start_head=run["working_incumbent_head"],
        )
        if shot is not None
        else run["working_incumbent_head"]
    )
    if (not isinstance(ref, str) or not shot or not shot.get("control_refs") or shot["contract_sha256"] != canonical_sha256(grant)
            or shot["candidate_commit"] != receipt["round_end_head"] or row["status"] != "completed"
            or shot["comparator_commit"] != expected_comparator
            or not identity.verified_clean(receipt) or check.get("passed") is not True
            or fields.get("measurement_ref", ref) != ref):
        return None
    contract = decode_record(blobs.get_blob(ctx.state, shot["contract_ref"]))
    observed, bound = _measurement_history.authenticate(ctx.state, contract, ref)
    seen = [d["decision_card"]["dedup_key"] for d in run["decision_history"]
            if d.get("decision_card", {}).get("kind") == "assumption_challenge"]
    try:
        claim = trial_custody.build_challenge_decision_card(
            fields, admitted_contract=bound, observed=observed, seen_keys=seen,
        )
    except ValueError:
        # Invalid or unsupported propositions never acquire blocking authority.
        return None
    if not claim:
        return None
    for digest in claim["evidence_refs"]:
        blobs.get_blob(ctx.state, digest)
    replacement = trial_custody.amended_contract(grant, claim["subject"])
    grade = trial_custody.regrade(observed, bound, replacement, claim["subject"])
    card = _checkpoints.decision_card(
        **claim, candidate_commit=shot["candidate_commit"], candidate_ref=shot["candidate_ref"],
        original_output_sha256=row["output_sha256"], original_verdict=row.get("verdict"),
        original_attempt=row["agent_run_id"], held_capture_sha256=writer["workspace_artifact"]["sha256"],
        replacement_sha256=canonical_sha256(replacement), rule=grant["amendable_rules"][claim["subject"]],
        remaining_budget={**run["sprint_budget"], "shots": grant["shot_limit"] - run["shots_spent"]},
    )
    return card, replacement, grade


def _verify_held(ctx: ExecContext, run: dict, card: dict, writer: dict) -> None:
    _completion.load_admitted_acceptance_command(ctx.run_dir, run)
    _completion.verify_completed_workspace_leaf(ctx.run_dir, run, writer)
    workspace = Path(run["config"]["workspace_dir"])
    with identity.workspace_lock(workspace):
        rollback.verify_trial_workspace(workspace, run["initial_context"], card["candidate_commit"])
        rollback.trial_pin(workspace, card["candidate_ref"], card["candidate_commit"])


def hold(ctx: ExecContext, run: dict, row: dict) -> dict | None:
    slots = _rounds.trial_slots(run)
    if not slots:
        return None
    binding = _verified_binding(ctx, run, row, run["node_states"][slots.writer])
    if not binding:
        return None
    card, _, _ = binding
    writer = next(leaf for leaf in run["leaves"] if leaf["path"] == slots.writer)
    _verify_held(ctx, run, card, writer)
    event = _pauses.pause_challenge(ctx, run, row["node"], card)
    return _store.save_run_state(ctx.run_dir, run, changes=[event], on_event=ctx.on_event)


def decide(ctx: ExecContext, run: dict, request: _checkpoints.DecisionRequest,
           leaves: Sequence[dict], preverified: dict | None) -> tuple[str, dict]:
    """Rebuild the authorization from the immutable reservation, control and original leaf response."""
    slots = _rounds.trial_slots(run)
    pending = run["pending_decision"]
    if (not slots or pending["kind"] != "assumption_challenge" or pending["round"] != run["round"]
            or run["status"] != "awaiting_decision" or pending["node"] not in (slots.writer, slots.reviewer)):
        raise ValueError("No matching assumption challenge")
    by_path = {leaf["path"]: leaf for leaf in leaves}
    row = _acceptance._acceptance_leaf_row(ctx, run, by_path[pending["node"]], preverified=preverified)
    writer = run["node_states"][slots.writer]
    binding = _verified_binding(ctx, run, row, writer)
    if not binding or canonical_json_bytes(binding[0]) != canonical_json_bytes(pending["decision_card"]):
        raise ValueError("Challenge differs from original evidence or remaining budget")
    card, replacement, grade = binding
    _verify_held(ctx, run, card, by_path[slots.writer])
    decision = {"decision_id": pending["decision_id"], "challenge_sha256": card["challenge_sha256"],
                "action": request.action, "measurement_ref": grade["measurement_ref"]}
    if request.action == "amend_contract":
        version = len(run.get("contract_revisions", ())) + 1
        revision = {**decision, "version": version, "parent_contract_sha256": card["contract_sha256"],
                    "replacement_sha256": card["replacement_sha256"], "grade": grade, "round": run["round"]}
        blobs.put_blob(ctx.state, canonical_json_bytes(replacement), "application/json")
        digest = blobs.put_blob(ctx.state, canonical_json_bytes(revision), "application/json")
        decision["revision_sha256"] = digest
        run.setdefault("contract_revisions", []).append({**revision, "revision_sha256": digest})
        run["revised_contract"] = replacement
        run.pop("stagnation_advisory", None)
        run.pop("measurement_cohort", None)
        for target in _rounds.amendment_targets(slots, needs_remeasurement=grade["needs_remeasurement"]):
            if target == slots.reviewer:
                reviewer = run["node_states"][slots.reviewer]
                if reviewer["status"] == "completed":
                    _measurement_history.retain_attempt(ctx.state, run, slots.reviewer)
                _admission.reset_node_outcome(reviewer, retry_round=run["round"])
                reviewer["after_approved_round"] = 0
            elif target == slots.writer:
                held = next(shot for shot in run["trial_measurements"] if shot["measurement_ref"] == grade["measurement_ref"])
                run["remeasurement_due"] = {k: held[k] for k in ("candidate_commit", "configuration_ref")}
                _measurement_history.retain_attempt(ctx.state, run, slots.writer)
                writer.pop("timeout_grant", None)  # The cumulative sprint grant excludes external waiting.
                _admission.reset_node_outcome(writer, retry_round=run["round"])
                writer["workspace_round"]["interrupted_head"] = card["candidate_commit"]
    run["sprint_challenge"] = decision
    run.update(status="running", pending_decision=None, acceptance_report=None, stop_reason=None)
    _checkpoints.sync_cursor(run)
    return "challenge_resolved", decision
