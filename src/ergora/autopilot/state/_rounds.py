"""Bind trial roles and replay immutable Autopilot round archives."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable, Sequence
from contextlib import contextmanager, suppress
from functools import partial
from pathlib import Path
from typing import Any

from ergora.autopilot.policy import confirmation, trial_custody
from ergora.autopilot.policy._types import MAX_RUN_STATE_BYTES
from ergora.autopilot.state import _measurement_history, _records
from ergora.autopilot.workspace.execution import rollback
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.receipts import acceptance as ws_acceptance
from ergora.definitions import graph_contracts
from ergora.evidence.workspace import capture_complete, evidence_exclusion
from ergora.identity import canonical_json_bytes, canonical_sha256, sha256
from ergora.review import findings, tiering
from ergora.storage import run_context
from ergora.storage.assets import (
    check_document_tree,
    decode_record,
    fsync_directory,
    pinned_directory,
    read_regular_bytes,
    write_atomic_bytes,
    write_exclusive_bytes_at,
)


def specialist_paths(leaves: Sequence[dict]) -> list[str]:
    return [leaf["path"] for leaf in leaves if leaf["path"] != tiering.TRIAGE_LEAF]


def triage_binding(run: dict) -> dict:
    """The frozen work the operator can release without buying another round."""
    budget = run["config"]["budget"]
    return {
        "packet_sha256": run["initial_context"]["review_packet"]["packet_sha256"],
        "round": run["round"],
        "triage_attempt_id": run["node_states"][tiering.TRIAGE_LEAF]["last_run_id"],
        "skipped_leaves": specialist_paths(run["leaves"]),
        "remaining_budget": {
            "wall_seconds": max(0.0, budget["wall_seconds"] - run["execution_elapsed_seconds"]),
            "rounds_after_current": budget["max_rounds"] - run["round"],
        },
    }


def triage_ready(run: dict) -> bool:
    if not findings.triaged(run.get("workflow", {})):
        return False
    states = run["node_states"]
    if any(entry.get("action") == "continue_specialists" and entry.get("round") == run["round"]
           and entry.get("decision_card", {}).get("triage_attempt_id") == states[tiering.TRIAGE_LEAF]["last_run_id"]
           for entry in run.get("decision_history", ())):
        return False
    history = run["round_history"]
    previous = history[-1]["node_states"] if history else {}
    return (states[tiering.TRIAGE_LEAF]["status"] == "completed"
            and states[tiering.TRIAGE_LEAF]["completed_round"] == run["round"]
            and all(states[path]["status"] == "pending" and states[path]["last_run_id"] is None
                    and states[path]["attempts"] == previous.get(path, {}).get("attempts", 0)
                    for path in tiering.FULL_LEAVES))


def has_triage_exclusion(report: dict) -> bool:
    return "triage_short_circuited" in report or "skipped_by_triage" in report


def report_leaves(run: dict, leaves: list[dict], *, report: dict | None = None) -> list[dict]:
    """Validate the only permitted partial settlement against the admitted graph and attempt history."""
    if report is None:
        report = run.get("acceptance_report") or {}
    if not has_triage_exclusion(report):
        return leaves
    skipped = specialist_paths(leaves)
    executed = [leaf for leaf in leaves if leaf["path"] == tiering.TRIAGE_LEAF]
    if (report.get("triage_short_circuited") is not True or report.get("skipped_by_triage") != skipped
            or set(skipped) != tiering.FULL_LEAVES or len(executed) != 1 or not triage_ready(run)):
        raise ValueError("Invalid triage exclusions in review report")
    return executed


def admission_coverage(run: dict) -> dict:
    """Read the admitted coverage before classifying a frozen run."""
    admission = run.get("admission")
    if admission is not None and not isinstance(admission, dict):
        raise ValueError("Autopilot admission must be an object")
    coverage = admission.get("coverage") if admission is not None else None
    if coverage is not None and not isinstance(coverage, dict):
        raise ValueError("Autopilot admission coverage must be an object")
    return coverage or {}


def _projection_paths_for_mode(run: dict, target_mode: str) -> frozenset[str]:
    """Honor both frozen preset locks and full or short projection keys."""
    admission = run.get("admission") or {}
    inputs = (run.get("config") or {}).get("inputs") or run.get("initial_context") or {}
    declared = (inputs.get("extra") or {}).get("leaf_projections") or {}
    paths = set()
    for modes in (admission.get("preset_leaf_projections", {}), declared):
        if not isinstance(modes, dict):
            raise ValueError("leaf_projections must be a mapping")
        for key, value in modes.items():
            if not isinstance(key, str):
                raise ValueError("Invalid leaf_projections key")
            mode = value.get("mode") if isinstance(value, dict) else value
            if mode == target_mode:
                paths.add(key if key.startswith("root/") else f"root/{key}")
    return frozenset(paths)


def blind_paths(run: dict) -> frozenset[str]:
    """Return paths projected under the strict offline tool-less blind_problem_brief mode."""
    return _projection_paths_for_mode(run, "blind_problem_brief")


def fact_rich_blind_paths(run: dict) -> frozenset[str]:
    """Return paths projected under the opt-in read-only fact_rich_narrative_blind mode."""
    return _projection_paths_for_mode(run, "fact_rich_narrative_blind") - blind_paths(run)


def all_blind_paths(run: dict) -> frozenset[str]:
    return blind_paths(run) | fact_rich_blind_paths(run)


def trial_slots(run: dict) -> graph_contracts.TrialRoles | None:
    leaves = run.get("leaves", ())
    admission = run.get("admission") or {}
    if "trial_roles" not in admission:
        return None
    return graph_contracts.resolve_trial_roles(
        leaves, declared=admission.get("trial_roles"), blind_paths=all_blind_paths(run),
    )


def amendment_targets(
    slots: graph_contracts.TrialRoles,
    *,
    needs_remeasurement: bool,
) -> tuple[str, ...]:
    """Derive the ordered leaves invalidated by an approved contract amendment."""
    if type(needs_remeasurement) is not bool:
        raise ValueError("needs_remeasurement must be a boolean")
    return (slots.reviewer, slots.writer) if needs_remeasurement else (slots.reviewer,)


_VALID_SETTLEMENT_DISPOSITIONS = frozenset({"advance_incumbent", "discard_to_incumbent", "diagnostic_only"})


def has_current_round_settlement(run: dict) -> bool:
    """Return True only when the run carries a valid settlement record for its current round."""
    settlement = run.get("settlement")
    return (
        isinstance(settlement, dict)
        and type(settlement.get("round")) is int
        and settlement.get("round") == run.get("round")
        and isinstance(settlement.get("candidate_disposition"), str)
        and settlement["candidate_disposition"] in _VALID_SETTLEMENT_DISPOSITIONS
    )


def is_unsettled_trial(run: dict) -> bool:
    """Return True when a trial workflow round has not yet recorded a valid current-round settlement."""
    return bool(trial_slots(run) and not has_current_round_settlement(run))


def _capture_exclusion(receipt: dict) -> dict:
    check = receipt.get("acceptance_check") or {}
    exclusion = {**evidence_exclusion(receipt), **evidence_exclusion(check)}
    if check.get("passed") is False:
        exclusion["evidence_incomplete"] = True
    return exclusion


def trial_exclusion(writer: dict, review: dict, receipt: dict) -> dict:
    """Keep exclusions from any participant, including the sealed host check."""
    return {**evidence_exclusion(writer), **evidence_exclusion(review),
            **evidence_exclusion(review.get("trial") or {}), **_capture_exclusion(receipt)}


def journaled_shot(run: dict, receipt: dict, check: dict) -> dict:
    """Match a sealed capture to its authenticated measurement, including milestone reuse."""
    shot = next((row for row in _measurement_history.shots(run) if row["op_id"] == check.get("op_id")), None)
    if not shot:
        raise ValueError("Trial measurement differs from its original journal entry")
    allow_baseline = (
        shot.get("measurement_role") == "comparable"
        and shot.get("purpose") == "trial"
        and receipt["round_end_head"] == receipt["round_start_head"]
        and shot.get("comparator_commit") == (run.get("initial_context") or {}).get("workspace_baseline_head")
    )
    expected_comparator = _measurement_history.expected_measurement_comparator(
        run,
        role=shot.get("measurement_role") or "comparable",
        candidate_commit=receipt["round_end_head"],
        round_start_head=receipt["round_start_head"],
        allow_baseline=allow_baseline,
    )
    if (shot["candidate_commit"] != receipt["round_end_head"]
            or shot["comparator_commit"] != expected_comparator
            or any(shot.get(k) != check.get(k) for k in ("measurement_ref", "request_sha256", "package_sha256", "contract_sha256"))
            or shot["status"] != check.get("measurement_status") or shot["round"] != receipt["round"]
            or shot["attempt_id"] != check.get("reused_attempt", receipt.get("agent_run_id"))):
        raise ValueError("Trial measurement differs from its original journal entry")
    return shot


def verified_shot(run: dict, receipt: dict, check: dict) -> dict:
    """Bind a score to the same journal entry and immutable Git ref, including cold decisions."""
    shot = journaled_shot(run, receipt, check)
    if workspace := run.get("config", {}).get("workspace_dir"):
        rollback.trial_pin(Path(workspace), shot["candidate_ref"], shot["candidate_commit"])
    return shot


def require_conclusive_check(run: dict, receipt: dict, trial: dict, report: dict | None = None) -> None:
    """Guard both explicit discards and downgrades before acting on a changed tree."""
    check = receipt.get("acceptance_check") or {}
    verdict = (report or {}).get("acceptance_command") or {}
    for row in (check, verdict, *verdict.get("checks", ())):
        reason = row.get("reason")
        if (row.get("timed_out") or row.get("wall_timed_out") or row.get("wall_timeout")
                or reason in ("timed_out", "wall_timeout")):
            raise ValueError(f"Acceptance timeout ({reason}): preserve candidate and original observations")
        if (row.get("needs_reconciliation") or row.get("mutated_workspace") or row.get("tree_clean") is False
                or row.get("measurement_status") in ("infra_failed", "timed_out", "incomplete")
                or evidence_exclusion(row)):
            raise ValueError(f"Inconclusive acceptance ({reason}): preserve candidate and original observations")
    if check.get("measurement_ref"):
        verified_shot(run, receipt, check)
    if receipt.get("round_end_head") == receipt.get("round_start_head"):
        if check.get("measurement_ref"):
            if trial.get("measurement_ref") != check["measurement_ref"]:
                raise ValueError("Unchanged milestone differs from its host measurement")
            return
        if trial.get("measurement_ref") is not None:
            source = next((entry["settlement"] for entry in reversed(run.get("round_history", ()))
                           if entry.get("settlement", {}).get("candidate_disposition") == "advance_incumbent"
                           and entry["settlement"]["measured_candidate"] == receipt["round_start_head"]), {})
            if trial["measurement_ref"] != source.get("measurement_ref"):
                raise ValueError("Unchanged incumbent audit differs from the original verified comparison")
        return
    if (not capture_complete(receipt) or evidence_exclusion(receipt) or evidence_exclusion(trial)
            or (receipt.get("workspace_repo_view") or {}).get("commit") != receipt.get("round_end_head")):
        raise ValueError("Incomplete workspace evidence: preserve candidate for reconciliation")
    command = run.get("admission", {}).get("acceptance_command")
    if not command or not check or check.get("producer_kind") == "unverified_observation":
        raise ValueError("unverified_observation: preserve candidate without a verified paired measurement")
    result = ws_acceptance.producer_acceptance_verdict(receipt, command, "Trial writer")
    if result == "inconclusive":
        raise ValueError("Inconclusive acceptance failure: preserve candidate for reconciliation")
    passed = result == "passed"
    if report is not None and (verdict.get("passed") is not passed or not verdict.get("checks") or verdict.get("integrity_errors")):
        raise ValueError("Missing or inconsistent acceptance receipt: preserve candidate for reconciliation")
    if passed and (not sha256(check.get("measurement_ref")) or not command.get("verifier_sha256")
                   or check.get("measurement_status") not in ("measured", "oom", "numerical_rejected")):
        raise ValueError("unverified_observation: preserve candidate without a verified paired measurement")
    if trial.get("measurement_ref") != check.get("measurement_ref"):
        raise ValueError("Trial measurement_ref differs from the host's verified paired measurement")


def advancement_measurement(run: dict, receipt: dict, trial: dict, reviewer: dict) -> str | None:
    """An independent reviewer can veto a gain. Only authenticated host measurements can prove one."""
    candidate, comparator = receipt.get("round_end_head"), receipt.get("round_start_head")
    if (not candidate or not comparator or candidate == comparator
            or receipt.get("git_observations_ok") is not True or not ws_identity.verified_clean(receipt)
            or not capture_complete(receipt) or _capture_exclusion(receipt) or evidence_exclusion(trial)
            or trial.get("candidate_disposition") != "advance_incumbent"
            or trial.get("measured_candidate") != candidate or trial.get("comparator_commit") != comparator
            or (receipt.get("workspace_repo_view") or {}).get("commit") != candidate):
        return None
    command = run.get("admission", {}).get("acceptance_command")
    if not isinstance(command, dict) or not sha256(command.get("verifier_sha256")):
        return None
    try:
        if not ws_acceptance.producer_acceptance_passed(receipt, command, "Trial writer"):
            return None
    except (KeyError, ValueError):
        return None
    check = receipt["acceptance_check"]
    # A recomputed immutable grade can change only the admitted finite comparison.
    grade = next((item for item in run.get("contract_revisions", ()) if item["measurement_ref"] == check.get("measurement_ref")
                  and item["round"] == receipt["round"] and item["grade"].get("verified_gain") is True), None)
    if grade:
        decision = next((d for d in run["decision_history"] if d["decision_id"] == grade["decision_id"]), None)
        if (not decision or decision["action"] != "amend_contract" or not reviewer.get("last_run_id")
                or decision["decision_card"]["original_attempt"] == reviewer["last_run_id"]
                or decision["decision_card"]["candidate_commit"] != candidate):
            return None
    digest = trial_custody.promotion_reference(check, run_id=run.get("run_id", ""), round=receipt.get("round", 0), revision=grade)
    if not digest or trial.get("measurement_ref") != digest:
        return None
    try:
        shot = verified_shot(run, receipt, check)
    except (KeyError, OSError, ValueError):
        return None
    return digest if shot["verified_gain"] is True or grade is not None else None


def verified_advance(run: dict, settlement: dict, receipt: dict, reviewer: dict, trial: dict | None = None) -> bool:
    """Recheck the original host measurement identity, including archived rounds."""
    measurement = advancement_measurement(run, receipt, settlement if trial is None else trial, reviewer)
    revision = next((r["revision_sha256"] for r in run.get("contract_revisions", ())
                     if r["measurement_ref"] == measurement and r["grade"].get("verified_gain") is True), None)
    return (measurement is not None and not evidence_exclusion(settlement)
            and settlement.get("revision_sha256") == revision
            and settlement.get("candidate_disposition") == "advance_incumbent"
            and settlement.get("working_incumbent_head") == receipt["round_end_head"]
            and settlement.get("working_incumbent_view") == receipt["workspace_repo_view"]
            and settlement.get("artifact_sha256") == receipt.get("artifact_sha256")
            and settlement.get("measurement_sha256") == measurement
            and settlement.get("measured_candidate") == receipt["round_end_head"]
            and settlement.get("comparator_commit") == receipt["round_start_head"])


def verified_trial_settlements(run: dict, receipts: dict) -> list[dict]:
    """Replay every settlement against original Agent responses, including archived trials."""
    _measurement_history.verify_attempt_bindings(run, receipts)
    settlements = []
    slots = trial_slots(run)
    for entry in (*run.get("round_history", []), run):
        if not (record := entry.get("settlement")):
            continue
        if not slots:
            raise ValueError("Settlement without frozen trial roles")
        nodes = entry["node_states"]
        writer, reviewer = nodes[slots.writer], nodes[slots.reviewer]
        review = receipts[reviewer["last_run_id"]]
        trial = review["trial"]
        keys = ("measured_candidate", "comparator_commit", "measurement_ref", "falsified_constraints", "measured_delta_summary")
        if (record["round"] != entry["round"] or record["artifact_sha256"] != writer["workspace_artifact"]["sha256"]
                or record["review_sha256"] != review["result_sha256"] or record["verdict"] != review["verdict"]
                or record["measured_candidate"] != writer["workspace_receipt"]["round_end_head"]
                or record["comparator_commit"] != writer["workspace_receipt"]["round_start_head"]
                or record.get("requested_disposition", record["candidate_disposition"]) != trial["candidate_disposition"]
                or ("requested_disposition" in record and record["candidate_disposition"] != "discard_to_incumbent")
                or any(record[key] != trial[key] for key in keys)):
            raise ValueError("Settlement differs from the original trial")
        require_conclusive_check(run, writer["workspace_receipt"], trial)
        if record["candidate_disposition"] == "advance_incumbent" and not verified_advance(
            run, record, writer["workspace_receipt"], reviewer, trial,
        ):
            raise ValueError("Trial advancement lacks a verified measurement")
        exclusion = trial_exclusion(receipts[writer["last_run_id"]], review, writer["workspace_receipt"])
        if (record.get("outcome_reason") != exclusion.get("outcome_reason")
                or (exclusion and not record.get("evidence_incomplete"))):
            raise ValueError("Trial evidence was incomplete")
        fields = (*keys, "round", "candidate_disposition", "artifact_sha256", "review_sha256", "verdict",
                  "evidence_incomplete", "outcome_reason", "measurement_sha256")
        settlements.append({key: record[key] for key in fields if key in record})
    return settlements


def has_round_assumption_challenge(entry: dict, writer: dict, *, run: dict | None = None) -> bool:
    """Return True if the round or writer attempt carries a held, requested, or raw assumption challenge."""
    if (
        entry.get("sprint_challenge")
        or entry.get("assumption_challenge")
        or entry.get("assumption_challenges")
        or writer.get("challenge_requested")
        or writer.get("assumption_challenge")
        or writer.get("assumption_challenges")
    ):
        return True
    round_num = entry.get("round")
    return bool(
        run is not None
        and type(round_num) is int
        and any(
            d.get("round") == round_num and (d.get("decision_card") or {}).get("kind") == "assumption_challenge"
            for d in run.get("decision_history", ())
        )
    )


def _expected_discard_abandoned_refs(run_id: str, round_num: int) -> tuple[str, str]:
    intent_id = canonical_sha256({"run": run_id, "discard": round_num})[:16]
    primary = f"refs/ergora/abandoned/{run_id}/r{round_num}"
    return primary, f"{primary}-{intent_id[:8]}"


def _verify_skip(run: dict, entry: dict, slots: graph_contracts.TrialRoles, head: str | None) -> None:
    writer = entry["node_states"][slots.writer]
    reviewer = entry["node_states"][slots.reviewer]
    receipt = writer.get("workspace_receipt") or {}
    shots = entry.get("trial_measurements") or []
    skip = entry.get("review_skip")
    if (not isinstance(skip, dict) or not shots or (receipt.get("acceptance_check") or {}).get("reused_attempt")
            or not entry.get("partial") or "settlement" in entry or reviewer["status"] != "pending"
            or reviewer.get("last_run_id") or writer["status"] != "completed"
            or receipt.get("round_start_head") != head):
        raise ValueError("Invalid unchanged exploration archive")
    has_challenge = has_round_assumption_challenge(entry, writer, run=run)
    reason = skip.get("reason")
    if reason == "clean_unchanged_exploration":
        if (writer["last_run_id"] == shots[-1]["attempt_id"]
                or skip != {"reason": "clean_unchanged_exploration", "round": entry["round"],
                            "working_incumbent_head": head, "artifact_sha256": receipt.get("artifact_sha256")}
                or not trial_custody.should_skip_milestone_review(
                    purpose=shots[-1]["purpose"], admitted_optimization_sprint=True,
                    round_end_head=receipt.get("round_end_head"), incumbent_commit=head,
                    has_held_challenge=has_challenge,
                    is_final_delivery=entry["round"] >= run["config"]["budget"]["max_rounds"],
                    needs_reconciliation=bool(entry.get("pending_measurement") or entry.get("reconciliation")),
                    workspace_clean=ws_identity.verified_clean(receipt) and capture_complete(receipt),
                )):
            raise ValueError("Invalid unchanged exploration archive")
        return
    if reason == "deterministic_non_advancing_milestone":
        shot = shots[-1]
        check = receipt.get("acceptance_check") or {}
        candidate = receipt.get("round_end_head")
        command = (run.get("admission") or {}).get("acceptance_command")
        grant = run.get("revised_contract") or (run.get("admission") or {}).get("measurement_contract") or {}
        role_map = grant.get("measurement_roles")
        shot_role = shot.get("measurement_role") or confirmation.resolve_measurement_role(
            shot["configuration_ref"], role_map,
        )
        shots_through = sum(
            len(item.get("trial_measurements") or ()) + len(item.get("terminated_measurements") or ())
            for item in run.get("round_history", ())
            if item["round"] <= entry["round"]
        )
        abandoned_ref = skip.get("abandoned_ref")
        allowed_abandoned_refs = _expected_discard_abandoned_refs(run["run_id"], entry["round"])
        if abandoned_ref not in allowed_abandoned_refs:
            raise ValueError("Invalid deterministic non-advancing milestone archive")
        expected_skip = {
            "reason": "deterministic_non_advancing_milestone",
            "candidate_disposition": "discard_to_incumbent",
            "round": entry["round"],
            "measured_candidate": candidate,
            "comparator_commit": head,
            "working_incumbent_head": head,
            "artifact_sha256": receipt.get("artifact_sha256"),
            "measurement_ref": shot["measurement_ref"],
            "measurement_status": shot["status"],
            "abandoned_ref": abandoned_ref,
        }
        if (writer["last_run_id"] != shot["attempt_id"]
                or skip != expected_skip
                or not isinstance(command, dict)
                or ws_acceptance.producer_acceptance_verdict(receipt, command, "Trial writer") != "passed"
                or bool(_capture_exclusion(receipt))
                or check.get("producer_kind") not in trial_custody._INDEPENDENT
                or check.get("measurement_ref") != shot["measurement_ref"]):
            raise ValueError("Invalid deterministic non-advancing milestone archive")
        journaled_shot(run, receipt, check)
        if not trial_custody.should_skip_milestone_review(
            purpose=shot["purpose"], admitted_optimization_sprint=True,
            round_end_head=candidate, incumbent_commit=head,
            has_held_challenge=has_challenge,
            is_final_delivery=(
                entry["round"] >= run["config"]["budget"]["max_rounds"]
                or (type(grant.get("shot_limit")) is int and shots_through >= grant["shot_limit"])
            ),
            needs_reconciliation=bool(entry.get("pending_measurement") or entry.get("reconciliation")),
            workspace_clean=ws_identity.verified_clean(receipt) and capture_complete(receipt),
            measurement_status=shot["status"],
            verified_gain=shot.get("verified_gain"),
            has_contradictory_controls=bool(shot.get("control_refs")),
            has_optimization_risk_flags=bool(check.get("optimization_risk_flags")),
            custody_verified=True,
            is_cold_final=confirmation.role_is_final(shot_role),
        ):
            raise ValueError("Invalid deterministic non-advancing milestone archive")
        return
    raise ValueError("Invalid unchanged exploration archive")


def incumbent_at(run: dict, number: int, slots: graph_contracts.TrialRoles) -> tuple[str | None, int | None]:
    """Reconstruct the opening commit and its capture round, including explicit rollbacks."""
    head = run["initial_context"].get("workspace_baseline_head")
    source = None
    rollbacks = {item["new_round"]: item for item in run.get("rollback_history", ())}
    for entry in run.get("round_history", ()):
        if entry["round"] >= number:
            break
        if "review_skip" in entry:
            _verify_skip(run, entry, slots, head)
        if settlement := entry.get("settlement"):
            writer = entry["node_states"][slots.writer]
            receipt = writer["workspace_receipt"]
            if (settlement["comparator_commit"] != head or receipt["round_start_head"] != head
                    or settlement["measured_candidate"] != receipt["round_end_head"]
                    or settlement["artifact_sha256"] != writer["workspace_artifact"]["sha256"]
                    or settlement["review_sha256"] != entry["node_states"][slots.reviewer]["output_sha256"]):
                raise ValueError("Experiment history differs from the verified trial")
            if any(settlement.get(k) != v for k, v in _capture_exclusion(receipt).items()):
                raise ValueError("Experiment history lost an exclusion from the sealed workspace")
            require_conclusive_check(run, receipt, settlement)
            if settlement["candidate_disposition"] == "advance_incumbent":
                if not verified_advance(run, settlement, receipt, entry["node_states"][slots.reviewer]):
                    raise ValueError("Experiment history lacks a verified measurement for advancement")
                head, source = settlement["measured_candidate"], entry["round"]
            if settlement["working_incumbent_head"] != head:
                raise ValueError("Experiment history differs from the settled incumbent")
        if rollback := rollbacks.get(entry["round"] + 1):
            head, source = rollback["target_head"], rollback["to_round"]
    return head, source


def trial_opening(run: dict) -> dict:
    grant = run.get("revised_contract") or run["admission"]["measurement_contract"]
    used = run.get("shots_spent", 0)
    due_view: dict[str, Any] | None = None
    if due := run.get("remeasurement_due"):
        due_view = dict(due)
        if ("measurement_roles" in grant or "require_cold_final" in grant) and isinstance(due.get("configuration_ref"), str):
            due_role = confirmation.resolve_measurement_role(due["configuration_ref"], grant.get("measurement_roles"))
            if due_role == "final":
                comparator = _measurement_history.expected_measurement_comparator(
                    run,
                    role="final",
                    candidate_commit=due["candidate_commit"],
                    round_start_head=run.get("working_incumbent_head"),
                )
                has_sel = bool(
                    comparator
                    and comparator != due["candidate_commit"]
                    and _measurement_history.prior_comparable_selection(
                        run,
                        candidate_commit=due["candidate_commit"],
                        comparator_commit=comparator,
                        contract_sha256=canonical_sha256(grant),
                        before_sequence=(int(run.get("round", 1)) + 1, 1),
                    )
                )
                due_view["requires_comparable_trial"] = not has_sel
    advisory = run.get("stagnation_advisory")
    cohort = run.get("measurement_cohort")
    if (isinstance(advisory, dict) and isinstance(cohort, dict)
            and cohort.get("cohort_id") == advisory.get("cohort_id")):
        recent_misses = list(cohort.get("recent_misses") or ())
        projected_advisory: dict[str, Any] | None = {
            "key": advisory["key"],
            "advisory_only": advisory["advisory_only"],
            "recommended_action": advisory["recommended_action"],
            "comparable_non_improvements": cohort["comparable_non_improvements"],
            "oom_streak": cohort.get("oom_streak", 0),
            "numerical_rejection_streak": cohort.get("numerical_rejection_streak", 0),
            "direction": grant["direction"],
            **({"recent_misses": recent_misses} if recent_misses else {}),
            **({"same_nonempty_warnings": True} if cohort.get("same_nonempty_warnings") else {}),
        }
    else:
        projected_advisory = None
    opening: dict[str, Any] = {
        "count": used, "shots_remaining": grant["shot_limit"] - used,
        "contract_sha256": canonical_sha256(grant), "configurations": grant["configurations"],
        "amendable_rules": grant["amendable_rules"], "stagnation_advisory": projected_advisory,
        **({"remeasurement_due": due_view} if due_view is not None else {}),
    }
    if "measurement_roles" in grant or "require_cold_final" in grant:
        role_map = grant.get("measurement_roles") or {}
        resolved_roles = {
            name: confirmation.resolve_measurement_role(name, role_map)
            for name in sorted(grant["configurations"])
        }
        opening["measurement_roles"] = resolved_roles
        opening["allowed_purposes"] = {
            name: [purpose for purpose in ("trial", "milestone") if confirmation.role_allows_purpose(role, purpose)]
            for name, role in resolved_roles.items()
        }
        if "require_cold_final" in grant:
            opening["require_cold_final"] = grant["require_cold_final"]
    return opening


def experiment_ledger(run: dict, number: int, contract: dict, *, attempt_id: str | None = None) -> dict:
    if not (slots := trial_slots(run)):
        raise ValueError("Experiment ledger requires a planning chain")
    head, _ = incumbent_at(run, number, slots)
    ledger: dict[str, Any] = {
        "contract": contract, "working_incumbent_head": head, "trajectory": [], "falsified_constraints": [],
    }
    for entry in run.get("round_history", ()):
        if entry["round"] >= number:
            break
        trial = entry.get("settlement")
        if not trial:
            skip = entry.get("review_skip")
            if isinstance(skip, dict) and skip.get("reason") == "deterministic_non_advancing_milestone":
                ledger["trajectory"].append({
                    "round": entry["round"],
                    "candidate_disposition": "discard_to_incumbent",
                    "measured_candidate": skip["measured_candidate"],
                    "comparator_commit": skip["comparator_commit"],
                    "measured_delta_summary": f"Host-direct discard ({skip['measurement_status']}; no verified gain).",
                    "outcome_reason": skip["reason"],
                    "measurement_sha256": skip["measurement_ref"],
                })
            continue
        ledger["trajectory"].append({k: trial[k] for k in (
            "round", "candidate_disposition", "measured_candidate", "comparator_commit", "measured_delta_summary",
            "outcome_reason", "evidence_incomplete", "measurement_sha256",
        ) if k in trial})
        if "downgrade_reason" in trial:
            ledger["trajectory"][-1].update(
                requested_disposition=trial["requested_disposition"], downgrade_reason=trial["downgrade_reason"],
            )
        if trial["falsified_constraints"] and not evidence_exclusion(trial):
            ledger["falsified_constraints"].append({k: trial[k] for k in (
                "round", "review_sha256", "artifact_sha256", "falsified_constraints",
            )})
        writer = entry["node_states"][slots.writer]
        ledger["prior_trial"] = {
            "uri": writer["workspace_artifact"]["uri"], "sha256": trial["artifact_sha256"],
            "verdict": trial["verdict"], "review_summary": trial["review_summary"],
            "candidate_disposition": trial["candidate_disposition"],
        }
    if run["admission"].get("measurement_contract"):
        opening = run["trial_openings"][attempt_id] if attempt_id else trial_opening(run)
        ledger.update(_measurement_history.inventory(run, number, opening, head))
    window = (run.get("admission") or {}).get("ledger_window")
    if window and len(ledger["trajectory"]) > window:
        for key in ("trajectory", "falsified_constraints"):
            archived = ledger[key][:-window]
            if archived:
                ledger["archived_" + key] = {"count": len(archived), "sha256": canonical_sha256(archived)}
                ledger[key] = ledger[key][-window:]
    return ledger


class RoundHistoryError(ValueError):
    """The committed history cannot be recovered from its original archives."""


def _blob_name(number: Any, digest: Any) -> str:
    if type(number) is not int or number < 1 or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("Invalid Autopilot round blob identity")
    return f"round-{number:04d}-{digest[:12]}.json"


def _blob_relpath(number: Any, digest: Any) -> str:
    return f"rounds/{_blob_name(number, digest)}"


def _review_lists(run: dict) -> tuple[list, list, list, list]:
    def entries(container, key):
        if not isinstance(container, dict) or key not in container:
            return []
        value = container[key]
        if not isinstance(value, list):
            raise ValueError(f"Invalid Autopilot review list: {key}")
        return value

    context = run.get("initial_context")
    report = run.get("acceptance_report")
    ledger = report.get("review_ledger") if isinstance(report, dict) else None
    return (entries(context, "prior_review"), entries(context, "prior_adjudications"),
            entries(ledger, "rounds"), entries(ledger, "adjudications"))


def _check_review_order(lists: tuple[list, list, list, list]) -> None:
    # Compare ordered round references, never a combined document of reviewer outputs.
    prior, _, rounds, _ = lists
    if prior and rounds and canonical_json_bytes(prior) != canonical_json_bytes(rounds[:-1]):
        raise ValueError("Autopilot review rounds differ from the ordered prior history")


def _carried_axes(run: dict) -> dict:
    admission = run.get("admission", {})
    if not isinstance(admission, dict) or not isinstance(axes := admission.get("carried_review_axes", {}), dict):
        raise ValueError("Invalid carried_review_axes mapping")
    for path, row in axes.items():
        if (not isinstance(path, str) or not isinstance(row, dict) or not isinstance(row.get("prior_observation"), dict)
                or type(row.get("carried_from_round")) is not int or row["carried_from_round"] < 1
                or not isinstance(row.get("carried_from_run_id"), str) or not isinstance(row.get("reason"), str)):
            raise ValueError(f"Invalid carried_review_axes entry for {path}")
    return axes


def _with_reviews(run: dict, lists: tuple[list, list, list, list], convert: Callable[[run_context.ReviewBlob, dict], dict]) -> dict:
    prior, carried, rounds, adjudications = lists
    if prior or carried:
        context = dict(run["initial_context"])
        if prior:
            context["prior_review"] = [convert(run_context.ROUND, row) for row in prior]
        if carried:
            context["prior_adjudications"] = [convert(run_context.ADJUDICATION, row) for row in carried]
        run = {**run, "initial_context": context}
    if axes := _carried_axes(run):
        converted = {path: {**row, "prior_observation": convert(run_context.REVIEW, row["prior_observation"])}
                     for path, row in axes.items()}
        run = {**run, "admission": {**run["admission"], "carried_review_axes": converted}}
    if rounds or adjudications:
        report = run["acceptance_report"]
        ledger = dict(report["review_ledger"])
        if rounds:
            ledger["rounds"] = [convert(run_context.ROUND, row) for row in rounds]
        if adjudications:
            ledger["adjudications"] = [convert(run_context.ADJUDICATION, row) for row in adjudications]
        run = {**run, "acceptance_report": {**report, "review_ledger": ledger}}
    return run


def _reference(entry: dict, digest: str) -> dict:
    partial = entry.get("partial", False)
    if type(partial) is not bool or not isinstance(entry.get("node_states"), dict):
        raise ValueError("Invalid Autopilot round blob payload")
    return {
        "schema_version": 1, "storage": "round_blob", "round": entry.get("round"), "partial": partial,
        "completed_at": entry.get("completed_at"), "blob_relpath": _blob_relpath(entry.get("round"), digest),
        "blob_sha256": digest, **{k: entry[k] for k in ("benchmark_sha256", "artifact_handles") if k in entry},
    }


def load_round_history_entry(directory: Path, entry: dict) -> dict:
    """Read a canonical digest-bound archive."""
    if not isinstance(entry, dict):
        raise ValueError("Invalid Autopilot round history entry")
    if entry.get("storage") != "round_blob":
        raise ValueError("Invalid Autopilot round blob discriminator")
    digest = entry.get("blob_sha256", "")
    relative = _blob_relpath(entry.get("round"), digest)
    if relative != entry.get("blob_relpath"):
        raise ValueError("Invalid Autopilot round blob path")
    snapshot = _read_blob(directory, relative, digest, "Autopilot round blob")
    if canonical_json_bytes(_reference(snapshot, digest)) != canonical_json_bytes(entry):
        raise ValueError("Autopilot round blob differs from its canonical metadata")
    return snapshot


def _read_blob(directory: Path, relative: str, digest: str, label: str) -> dict:
    try:
        raw = read_regular_bytes(directory / relative, max_bytes=MAX_RUN_STATE_BYTES, reject_symlink_ancestors=True)
    except OSError as error:
        raise ValueError(f"Cannot read {label}: {relative}") from error
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError(f"{label} digest mismatch")
    snapshot = decode_record(raw)
    check_document_tree(snapshot, label)
    if canonical_sha256(snapshot) != digest:
        raise ValueError(f"{label} differs from its canonical identity")
    return snapshot


def _load_review(directory: Path, kind: run_context.ReviewBlob, entry: dict) -> dict:
    ref = kind.checked_reference(entry)
    snapshot = _read_blob(directory, ref["blob_relpath"], ref["blob_sha256"], kind.label)
    kind.check(snapshot)
    if kind is run_context.ROUND:
        snapshot["reviews"] = [_load_review(directory, run_context.REVIEW, row) for row in snapshot["reviews"]]
    return snapshot


def resolve_round_history(directory: Path, run: dict) -> dict:
    """Expand verified entries for execution without changing the committed state identity."""
    entries = run.get("round_history", [])
    if not isinstance(entries, list):
        raise RoundHistoryError("Invalid Autopilot round history")
    history = []
    try:
        _records.run_round(run)
        for number, entry in enumerate(entries, 1):
            snapshot = load_round_history_entry(directory, entry)
            if snapshot["round"] != number:
                raise ValueError("Autopilot round blob reference is out of order")
            history.append(snapshot)
        if history:
            run = {**run, "round_history": history}
        lists = _review_lists(run)
        _check_review_order(lists)
        return _with_reviews(run, lists, partial(_load_review, directory))
    except (ValueError, RecursionError) as error:
        raise RoundHistoryError(str(error)) from error


def _publish_blob(path: Path, raw: bytes, directory_fd: int | None) -> None:
    try:
        existing = read_regular_bytes(path, max_bytes=len(raw), reject_symlink_ancestors=True)
    except FileNotFoundError:
        try:
            if directory_fd is None:
                write_atomic_bytes(path, raw, mode=0o600, exclusive=True)
            else:
                write_exclusive_bytes_at(directory_fd, path.name, raw)
            return
        except FileExistsError:
            existing = read_regular_bytes(path, max_bytes=len(raw), reject_symlink_ancestors=True)
    if existing != raw:
        raise ValueError("Existing Autopilot round blob differs from its immutable bytes")


def _blob_bytes(entry: dict, label: str) -> bytes:
    check_document_tree(entry, label)
    raw = canonical_json_bytes(entry)
    if len(raw) > MAX_RUN_STATE_BYTES:
        raise ValueError(f"{label} exceeds the single-round state limit")
    return raw


def check_review_entry(entry: dict) -> None:
    """Check the complete, provenance-bound observation before accepting a leaf."""
    run_context.REVIEW.check(entry)
    _blob_bytes(entry, run_context.REVIEW.label)


def _store_entry(directory: Path, descriptor: int | None, number: int, entry: dict) -> dict:
    if entry.get("round") != number:
        raise ValueError("Autopilot archived rounds must be in order")
    raw = _blob_bytes(entry, "Autopilot round blob")
    ref = _reference(entry, hashlib.sha256(raw).hexdigest())
    _publish_blob(directory / ref["blob_relpath"], raw, descriptor)
    return ref


def _store_review(directory: Path, descriptor: int | None, kind: run_context.ReviewBlob, entry: dict) -> dict:
    def publish(blob, row):
        raw = _blob_bytes(row, blob.label)
        ref = blob.reference(hashlib.sha256(raw).hexdigest())
        _publish_blob(directory / ref["blob_relpath"], raw, descriptor)
        return ref

    return kind.compact(entry, publish)


@contextmanager
def _archive_directory(directory: Path, name: str):
    rounds = directory / name
    with pinned_directory(directory) as parent:
        with suppress(FileExistsError):
            os.mkdir(rounds if parent is None else rounds.name, 0o700, dir_fd=parent)
        with pinned_directory(rounds) as descriptor:
            yield descriptor
            # A retry may find entries whose previous directory sync failed.
            fsync_directory(rounds, nofollow_ancestors=True)
        fsync_directory(directory, nofollow_ancestors=True)


def compact_round_history(directory: Path, run: dict) -> dict:
    """Publish all archives before their ordered references can enter a recovery projection."""
    lists = _review_lists(run)
    if run.get("round_history"):
        with _archive_directory(directory, "rounds") as descriptor:
            references = [_store_entry(directory, descriptor, number, entry)
                          for number, entry in enumerate(run["round_history"], 1)]
        run = {**run, "round_history": references}
    if any(lists):
        with _archive_directory(directory, "review-rounds") as descriptor:
            run = _with_reviews(run, lists, partial(_store_review, directory, descriptor))
            _check_review_order(_review_lists(run))
    return run


def iter_completed_round_leaves(state, run: dict[str, Any], leaves: list[dict[str, Any]]):
    by_path = {leaf["path"]: leaf for leaf in leaves}
    for history in (*run.get("round_history", []), run):
        for view, path, node in _measurement_history.retained_views(state, run, history):
            yield view, by_path[path], path, node, node["last_run_id"]
        view = {**run, **history}
        selected = report_leaves(run, leaves) if history is run else leaves
        for leaf in selected:
            path = leaf["path"]
            node = view["node_states"][path]
            attempt = node["last_run_id"]
            if history is not run and history.get("partial") and not attempt and node.get("status") == "pending":
                continue
            yield view, leaf, path, node, attempt
