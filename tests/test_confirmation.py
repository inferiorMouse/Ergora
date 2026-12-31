"""Tests for narrow reopen helpers, ChecklistScope, cold final confirmation, paired CI, GPU drops custody, and remote provider."""

from __future__ import annotations

import importlib.util
import json
import math
import re
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest
from fixtures.autopilot_support import (
    make_project,
    measure_request,
    measurement_contract,
    trial_review,
)
from fixtures.git_support import commit_files, init_git_repo

from ergora.autopilot.attempts import _completion, _receipts
from ergora.autopilot.coordination import engine
from ergora.autopilot.policy import confirmation, paired, trial_custody
from ergora.autopilot.policy._types import DispatchTicket, ExecContext
from ergora.autopilot.state import _measurement_history, _measurements, _projections, _rounds, _store
from ergora.autopilot.workspace.execution import drops as ws_drops
from ergora.autopilot.workspace.execution import rollback
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.receipts import acceptance as ws_acceptance
from ergora.autopilot.workspace.receipts import seal as ws_seal
from ergora.definitions.graph_contracts import TrialRoles
from ergora.interfaces.terminal import measurement_provider as provider_loader
from ergora.runtime.jobs import JobHandle
from ergora.storage import blobs
from ergora.storage.assets import canonical_json_bytes, canonical_sha256
from ergora.storage.state import State

_REPO_ROOT = Path(__file__).resolve().parents[1]
_REMOTE_PROVIDER_PATH = _REPO_ROOT / "examples" / "measurement" / "remote_provider.py"


def _load_remote_provider_module():
    spec = importlib.util.spec_from_file_location("ergora_example_remote_provider", _REMOTE_PROVIDER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _base_contract(**overrides: Any) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "shot_limit": 6,
        "configurations": {
            "screen": {"steps": 10, "mode": "warm"},
            "full": {"steps": 100, "mode": "steady"},
            "cold_final": {"steps": 100, "mode": "cold"},
        },
        "measurement_roles": {
            "screen": "search_only",
            "full": "comparable",
            "cold_final": "final",
        },
        "require_cold_final": True,
        "workload_digest": "1" * 64,
        "hardware_class": "h200-8x",
        "scoring_window_digest": "2" * 64,
        "comparison_policy_digest": "3" * 64,
        "metric": "goodput",
        "unit": "req_per_s",
        "direction": "at_least",
        "amendable_rules": {
            "parity": {"kind": "parity_tolerance", "tolerance": 1e-4, "replacement": 1e-3},
        },
    }
    raw.update(overrides)
    return raw


def _make_receipt(
    *,
    run_id: str = "a" * 32,
    round_num: int = 1,
    ordinal: int = 1,
    candidate: str = "b" * 40,
    comparator: str = "c" * 40,
    contract: dict[str, Any],
    status: str = "measured",
    paired_samples: list[list[float]] | None = None,
    quality_passed: bool = True,
    cleanup_confirmed: bool = True,
    profiled: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    op_id = f"measurement:{run_id}:{round_num}:{ordinal}"
    candidate_ref = f"refs/ergora/trials/{run_id}/r{round_num}/m{ordinal}"
    receipt: dict[str, Any] = {
        "run_id": run_id,
        "round": round_num,
        "ordinal": ordinal,
        "op_id": op_id,
        "request_sha256": contract["request_sha256"],
        "producer_kind": contract["producer_kind"],
        "candidate_commit": candidate,
        "comparator_commit": comparator,
        "package_sha256": contract["package_sha256"],
        "candidate_ref": candidate_ref,
        "workload_digest": contract["workload_digest"],
        "contract_sha256": contract["contract_sha256"],
        "evaluator_digest": contract["evaluator_digest"],
        "hardware_class": contract["hardware_class"],
        "scoring_window_digest": contract["scoring_window_digest"],
        "comparison_policy_digest": contract["comparison_policy_digest"],
        "metric": contract["metric"],
        "unit": contract["unit"],
        "direction": contract["direction"],
        "status": status,
        "quality_passed": quality_passed,
        "cleanup_confirmed": cleanup_confirmed,
        "profiled": profiled,
        **extra,
    }
    if paired_samples is not None:
        receipt["paired_samples"] = paired_samples
    return receipt


# ---------------------------------------------------------------------------
# A1: amendment_targets & invalidate_current replay behavior
# ---------------------------------------------------------------------------


def test_amendment_targets_enforces_strict_bool_and_target_order():
    slots = TrialRoles(writer="root/execute", reviewer="root/review")
    assert _rounds.amendment_targets(slots, needs_remeasurement=False) == ("root/review",)
    assert _rounds.amendment_targets(slots, needs_remeasurement=True) == ("root/review", "root/execute")
    for invalid in (None, 0, 1, "true", []):
        with pytest.raises(ValueError, match="needs_remeasurement must be a boolean"):
            _rounds.amendment_targets(slots, needs_remeasurement=invalid)  # type: ignore[arg-type]


def test_replay_invalidate_current_handles_amend_contract_and_reopen_atomically(monkeypatch):
    leaves = {
        "root/execute": {
            "path": "root/execute",
            "role": "implementer",
            "ref": {"id": "exec"},
            "readonly_safe": False,
            "permissions": {"read": ["workspace"], "write": ["workspace"], "shell": True, "network": []},
        },
        "root/review": {
            "path": "root/review",
            "role": "reviewer",
            "ref": {"id": "rev"},
            "review_requirement": "required",
            "depends_on": ["root/execute"],
            "readonly_safe": True,
            "permissions": {"read": ["workspace"], "write": [], "shell": False, "network": []},
        },
    }
    rev_sha = "r" * 64
    ch_sha = "c" * 64
    base_run: dict[str, Any] = {
        "run_id": "run-amend-1",
        "round": 1,
        "workflow": {"id": "trial-wf"},
        "leaves": list(leaves.values()),
        "admission": {"trial_roles": {"writer": "root/execute", "reviewer": "root/review"}},
        "contract_revisions": [{
            "revision_sha256": rev_sha,
            "decision_id": "dec-1",
            "challenge_sha256": ch_sha,
            "grade": {"needs_remeasurement": False},
        }],
        "pending_decision": None,
    }
    monkeypatch.setattr(_receipts, "_retry_contexts", lambda *a, **kw: {"root/review": {"round": 1, "previous_run_id": "r1"}})

    def disp(node: str, aid: str) -> dict[str, Any]:
        return {
            "event": "leaf_dispatched",
            "details": {
                "node": node, "round": 1, "agent_run_id": aid, "input_digest": "d",
                "dispatch_budget": {"wall_seconds": 60, "max_rounds": 1},
            },
        }

    def done(node: str, aid: str, verdict: str | None = None) -> dict[str, Any]:
        return {
            "event": "leaf_completed",
            "details": {
                "node": node, "round": 1, "agent_run_id": aid, "input_digest": "d",
                "output_sha256": "o", "verdict": verdict, "elapsed_seconds": 1.0,
                "resource_meter": {"prompt_bytes": 10},
            },
        }

    journal = [
        disp("root/execute", "e1"), done("root/execute", "e1"),
        disp("root/review", "r1"), done("root/review", "r1", "approve"),
        {
            "event": "challenge_resolved",
            "details": {"action": "amend_contract", "decision_id": "dec-1", "challenge_sha256": ch_sha, "revision_sha256": rev_sha},
        },
    ]

    # When needs_remeasurement=False, ONLY reviewer is invalidated; writer stays completed.
    pending_reviewer_run = {
        **base_run,
        "node_states": {
            "root/execute": {"status": "completed", "completed_round": 1, "last_run_id": "e1", "last_input_digest": "d", "output_sha256": "o", "verdict": None},
            "root/review": {"status": "pending", "completed_round": 0, "last_run_id": None, "last_input_digest": None, "output_sha256": None, "verdict": None},
        },
    }
    attempts = _receipts._replay_review_decisions(None, pending_reviewer_run, leaves, journal)
    assert attempts["root/execute"][1]["agent_run_id"] == "e1"
    assert "root/review" not in attempts

    # Stale reviewer completion after amend_contract must be rejected.
    stale_reviewer_run = {
        **base_run,
        "node_states": {
            "root/execute": {"status": "completed", "completed_round": 1, "last_run_id": "e1", "last_input_digest": "d", "output_sha256": "o", "verdict": None},
            "root/review": {"status": "completed", "completed_round": 1, "last_run_id": "r1", "last_input_digest": "d", "output_sha256": "o", "verdict": "approve"},
        },
    }
    with pytest.raises(ValueError, match="Review retry lacks its original dispatch and completion"):
        _receipts._replay_review_decisions(None, stale_reviewer_run, leaves, journal)

    # Non-boolean needs_remeasurement fails closed via amendment_targets.
    bad_grade_run = {
        **pending_reviewer_run,
        "contract_revisions": [{
            "revision_sha256": rev_sha,
            "decision_id": "dec-1",
            "challenge_sha256": ch_sha,
            "grade": {"needs_remeasurement": "yes"},
        }],
    }
    with pytest.raises(ValueError, match="needs_remeasurement must be a boolean"):
        _receipts._replay_review_decisions(None, bad_grade_run, leaves, journal)


# ---------------------------------------------------------------------------
# A1: ChecklistScope & shared admitted binding verification
# ---------------------------------------------------------------------------


def test_checklist_scope_and_shared_binding_verification():
    checklist = [{"id": "req-1", "requirement": "Keep outputs verified", "verification": "pytest"}]
    digest = canonical_sha256(checklist)
    leaves = [
        {"path": "root", "kind": "workflow"},
        {"path": "root/join", "kind": "join"},
        {"path": "root/implement", "kind": "agent", "role": "implementer"},
        {"path": "root/review_req", "kind": "agent", "role": "reviewer", "review_requirement": "required"},
        {"path": "root/review_adv", "kind": "agent", "role": "reviewer", "review_requirement": "advisory"},
        {"path": "root/review_blind", "kind": "agent", "role": "reviewer", "review_requirement": "required"},
    ]
    base_run: dict[str, Any] = {
        "run_id": "b" * 32,
        "projection_policy": _projections.PROJECTION_POLICY_V1,
        "leaves": leaves,
        "config": {
            "inputs": {
                "acceptance_checklist": checklist,
                "extra": {"leaf_projections": {"root/review_blind": "blind_problem_brief"}},
            },
        },
        "initial_context": {"acceptance_checklist": checklist},
        "admission": {"acceptance_checklist_sha256": digest, "leaf_bindings_sha256": "f" * 64},
    }

    # Absence stays distinct from an empty applicable set.
    no_checklist_run = {
        "run_id": "b" * 32,
        "leaves": leaves,
        "config": {"inputs": {}},
        "initial_context": {},
        "admission": {},
    }
    assert _projections.resolve_checklist_scope(no_checklist_run, leaves) is None

    scope = _projections.resolve_checklist_scope(base_run, leaves, authenticate=True)
    assert scope == _projections.ChecklistScope(
        recipients=("root/implement", "root/review_adv", "root/review_req"),
        applicable_reviewers=("root/review_adv", "root/review_req"),
        blocking_reviewers=("root/review_req",),
    )

    admitted_record = {
        "acceptance_checklist_sha256": digest,
        "acceptance_checklist_leaves": ["root/implement", "root/review_adv", "root/review_req"],
    }
    assert _projections.verify_admitted_checklist_binding(base_run, admitted_record) == checklist

    with pytest.raises(ValueError, match="admission bindings missing"):
        _projections.verify_admitted_checklist_binding(base_run, None)

    with pytest.raises(ValueError, match="Acceptance checklist differs from admission"):
        _projections.verify_admitted_checklist_binding(
            base_run, {**admitted_record, "acceptance_checklist_sha256": "0" * 64},
        )

    with pytest.raises(ValueError, match="recipient leaves differ from admission"):
        _projections.verify_admitted_checklist_binding(
            base_run, {**admitted_record, "acceptance_checklist_leaves": ["root/implement"]},
        )


# ---------------------------------------------------------------------------
# A2: Measurement roles & confirmation truth table (incl. P1-1 selection rules)
# ---------------------------------------------------------------------------


def test_confirmation_role_helpers_and_verdict_truth_table():
    roles = {"fast": "search_only", "mid": "comparable", "cold": "final"}
    assert confirmation.resolve_measurement_role("fast", roles) == "search_only"
    assert confirmation.resolve_measurement_role("mid", roles) == "comparable"
    assert confirmation.resolve_measurement_role("cold", roles) == "final"
    assert confirmation.resolve_measurement_role("other", roles) == "comparable"
    assert confirmation.resolve_measurement_role("any", None) == "comparable"

    assert confirmation.role_allows_purpose("search_only", "trial") is True
    assert confirmation.role_allows_purpose("search_only", "milestone") is False
    assert confirmation.role_allows_purpose("comparable", "trial") is True
    assert confirmation.role_allows_purpose("comparable", "milestone") is True
    assert confirmation.role_allows_purpose("final", "trial") is False
    assert confirmation.role_allows_purpose("final", "milestone") is True

    assert confirmation.role_is_comparable("search_only") is False
    assert confirmation.role_is_comparable("comparable") is True
    assert confirmation.role_is_comparable("final") is True

    assert confirmation.role_allows_milestone_reuse("search_only") is False
    assert confirmation.role_allows_milestone_reuse("comparable") is True
    assert confirmation.role_allows_milestone_reuse("comparable", requested_role="final") is False
    assert confirmation.role_allows_milestone_reuse("comparable", remeasurement_due=True) is False
    assert confirmation.role_allows_milestone_reuse("final") is False

    base_ok = {
        "role": "final",
        "status": "measured",
        "quality_passed": True,
        "cleanup_confirmed": True,
        "profiled": False,
        "verified_gain": True,
        "reused_attempt": None,
        "prior_op_ids": ("measurement:run:1:1",),
        "op_id": "measurement:run:1:2",
        "selection_op_id": "measurement:run:1:1",
        "selection_role": "comparable",
        "selection_sequence": (1, 1),
        "final_sequence": (1, 2),
        "candidate_commit": "b" * 40,
        "expected_candidate": "b" * 40,
        "comparator_commit": "c" * 40,
        "expected_comparator": "c" * 40,
        "contract_sha256": "d" * 64,
        "expected_contract_sha256": "d" * 64,
        "policy_digest": "e" * 64,
        "expected_policy_digest": "e" * 64,
    }
    verdict = confirmation.evaluate_confirmation(**base_ok)
    assert verdict == confirmation.ConfirmationVerdict(
        status="eligible",
        reason="cold_final_verified",
        reconciliation_required=False,
        cold_rerun_verified=True,
    )

    # Every negative boundary fails closed with bounded reason & cold_rerun_verified=False.
    cases = [
        ({"cleanup_confirmed": False}, "inconclusive", "cleanup_unconfirmed", True),
        ({"reconciliation_required": True}, "inconclusive", "cleanup_unconfirmed", True),
        ({"role": "search_only"}, "failed", "role_search_only_cannot_qualify_final", False),
        ({"role": "comparable"}, "failed", "role_comparable_cannot_qualify_final", False),
        ({"reused_attempt": "attempt-1"}, "failed", "reused_attempt_disallowed_for_final", False),
        ({"op_id": "measurement:run:1:1"}, "failed", "duplicate_operation_disallowed_for_final", False),
        ({"selection_op_id": None}, "failed", "missing_prior_selection", False),
        ({"selection_role": "search_only"}, "failed", "invalid_selection_role", False),
        ({"selection_op_id": "measurement:run:1:2"}, "failed", "single_shot_cannot_select_and_confirm", False),
        ({"selection_sequence": (1, 2), "final_sequence": (1, 2)}, "failed", "final_not_after_selection", False),
        ({"selection_sequence": (2, 1), "final_sequence": (1, 2)}, "failed", "final_not_after_selection", False),
        ({"candidate_commit": "f" * 40}, "failed", "candidate_selection_mismatch", False),
        ({"comparator_commit": "f" * 40}, "failed", "comparator_mismatch", False),
        (
            {"candidate_commit": "b" * 40, "expected_candidate": "b" * 40, "comparator_commit": "b" * 40, "expected_comparator": "b" * 40},
            "failed",
            "self_comparison_disallowed",
            False,
        ),
        ({"contract_sha256": "0" * 64}, "failed", "contract_revision_mismatch", False),
        ({"policy_digest": "0" * 64}, "failed", "comparison_policy_mismatch", False),
        ({"status": "timed_out"}, "inconclusive", "measurement_timed_out", False),
        ({"status": "oom"}, "failed", "measurement_oom", False),
        ({"profiled": True}, "failed", "profiled_measurement_disallowed", False),
        ({"quality_passed": False}, "failed", "quality_oracle_failed", False),
        ({"verified_gain": False}, "failed", "no_verified_gain", False),
    ]
    for overrides, exp_status, exp_reason, exp_reconcile in cases:
        res = confirmation.evaluate_confirmation(**{**base_ok, **overrides})
        assert res.status == exp_status, overrides
        assert res.reason == exp_reason, overrides
        assert res.reconciliation_required is exp_reconcile, overrides
        assert res.cold_rerun_verified is False, overrides


def test_trial_custody_excludes_search_only_and_requires_mixed_role_stagnation_bindings():
    verifier_sha = "e" * 64
    grant = trial_custody.frozen_contract(_base_contract(), verifier_sha)

    # Unknown config in measurement_roles or require_cold_final without final config rejected at admission.
    with pytest.raises(ValueError, match="unknown configuration_ref"):
        trial_custody.validate_measurement_contract(
            _base_contract(measurement_roles={"nonexistent": "search_only"}),
        )
    with pytest.raises(ValueError, match="requires a configuration with role 'final'"):
        trial_custody.validate_measurement_contract(
            _base_contract(measurement_roles={"screen": "search_only", "full": "comparable"}, require_cold_final=True),
        )
    # require_cold_final=True without any 'comparable' configuration MUST ALSO fail closed at admission (B3).
    with pytest.raises(ValueError, match="requires a configuration with role 'comparable'"):
        trial_custody.validate_measurement_contract(
            _base_contract(
                configurations={"screen": {"kind": "warm"}, "final_cold": {"kind": "cold"}},
                measurement_roles={"screen": "search_only", "final_cold": "final"},
                require_cold_final=True,
            ),
        )

    run_id = "a" * 32
    cand, comp = "b" * 40, "c" * 40

    # Purpose-vs-role enforcement on reservation.
    bad_screen_intent = trial_custody.validate_measure_request(
        {"candidate_commit": cand, "configuration_ref": "screen", "purpose": "milestone"},
        run_id=run_id, round=1, ordinal=1, configuration_sha256=grant["configurations"]["screen"],
    )
    with pytest.raises(ValueError, match="incompatible with host-frozen role 'search_only'"):
        trial_custody.reserved_contract(grant, bad_screen_intent, comp)

    bad_final_intent = trial_custody.validate_measure_request(
        {"candidate_commit": cand, "configuration_ref": "cold_final", "purpose": "trial"},
        run_id=run_id, round=1, ordinal=1, configuration_sha256=grant["configurations"]["cold_final"],
    )
    with pytest.raises(ValueError, match="incompatible with host-frozen role 'final'"):
        trial_custody.reserved_contract(grant, bad_final_intent, comp)

    # P1-1: reserved_contract rejects a final reservation lacking a prior durable selection.
    single_final_intent = trial_custody.validate_measure_request(
        {"candidate_commit": cand, "configuration_ref": "cold_final", "purpose": "milestone"},
        run_id=run_id, round=1, ordinal=1, configuration_sha256=grant["configurations"]["cold_final"],
    )
    with pytest.raises(ValueError, match="prior durable comparable selection"):
        trial_custody.reserved_contract(grant, single_final_intent, comp)

    # Clean search_only screen: complete (not evidence_incomplete), but comparable_gain=None & not promotion-eligible.
    screen_intent = trial_custody.validate_measure_request(
        {"candidate_commit": cand, "configuration_ref": "screen", "purpose": "trial"},
        run_id=run_id, round=1, ordinal=1, configuration_sha256=grant["configurations"]["screen"],
    )
    screen_contract = trial_custody.reserved_contract(grant, screen_intent, comp)
    assert screen_contract["measurement_role"] == "search_only"
    screen_receipt = _make_receipt(
        run_id=run_id, ordinal=1, candidate=cand, comparator=comp, contract=screen_contract,
        paired_samples=[[10.0, 20.0], [10.0, 21.0]],
    )
    screen_ref = trial_custody.canonical_receipt_digest(screen_receipt)
    screen_bound = {**screen_contract, "authenticated_receipts": {screen_contract["op_id"]: screen_ref}}
    assert trial_custody.comparable_gain(screen_receipt, screen_bound) is None
    assert trial_custody.is_promotion_eligible_measurement(screen_receipt, admitted_contract=screen_bound) is False
    assert trial_custody.measurement_exclusions(screen_receipt, admitted_contract=screen_bound) == {}

    # search_only cannot be regraded via contract amendment either.
    screen_num_fail = _make_receipt(
        run_id=run_id, ordinal=1, candidate=cand, comparator=comp, contract=screen_contract,
        status="numerical_rejected", quality_passed=False,
        failed_comparison={"subject": "parity", "absolute_error": 5e-4, "other_checks_passed": True},
        controls=[{"subject": "parity", "left_sha256": "4" * 64, "right_sha256": "4" * 64, "absolute_error": 5e-4}],
    )
    screen_fail_ref = trial_custody.canonical_receipt_digest(screen_num_fail)
    screen_fail_bound = {**screen_contract, "authenticated_receipts": {screen_contract["op_id"]: screen_fail_ref}}
    amended = trial_custody.amended_contract(grant, "parity")
    with pytest.raises(ValueError, match="Cannot regrade a search_only measurement"):
        trial_custody.regrade(screen_num_fail, screen_fail_bound, amended, "parity")

    # Stagnation excludes search_only non-improvements and OOM streaks while counting comparable ones.
    screen_oom_1 = _make_receipt(
        run_id=run_id, ordinal=1, candidate=cand, comparator=comp, contract=screen_contract,
        status="oom", quality_passed=False,
    )
    screen_intent_2 = trial_custody.validate_measure_request(
        {"candidate_commit": cand, "configuration_ref": "screen", "purpose": "trial"},
        run_id=run_id, round=1, ordinal=2, configuration_sha256=grant["configurations"]["screen"],
    )
    screen_contract_2 = trial_custody.reserved_contract(grant, screen_intent_2, comp)
    screen_loss = _make_receipt(
        run_id=run_id, ordinal=2, candidate=cand, comparator=comp, contract=screen_contract_2,
        paired_samples=[[20.0, 15.0]],
    )
    comp_intent = trial_custody.validate_measure_request(
        {"candidate_commit": cand, "configuration_ref": "full", "purpose": "trial"},
        run_id=run_id, round=1, ordinal=3, configuration_sha256=grant["configurations"]["full"],
    )
    comp_contract = trial_custody.reserved_contract(grant, comp_intent, comp)
    comp_loss = _make_receipt(
        run_id=run_id, ordinal=3, candidate=cand, comparator=comp, contract=comp_contract,
        paired_samples=[[20.0, 19.0]],
    )
    auth = {
        screen_oom_1["op_id"]: trial_custody.canonical_receipt_digest(screen_oom_1),
        screen_loss["op_id"]: trial_custody.canonical_receipt_digest(screen_loss),
        comp_loss["op_id"]: trial_custody.canonical_receipt_digest(comp_loss),
    }
    role_by_op = {
        screen_oom_1["op_id"]: "search_only",
        screen_loss["op_id"]: "search_only",
        comp_loss["op_id"]: "comparable",
    }
    # P2-5: Omitting or passing empty role_by_op for a mixed-role contract fails closed instead of false stagnation.
    for missing_roles in (None, {}, {comp_loss["op_id"]: "comparable"}):
        with pytest.raises(ValueError, match="Mixed-role stagnation evaluation requires an explicit measurement role"):
            trial_custody.evaluate_measurement_stagnation(
                [screen_loss, comp_loss],
                admitted_contract={**comp_contract, "authenticated_receipts": auth},
                threshold=2,
                role_by_op=missing_roles,
            )

    stats = trial_custody.evaluate_measurement_stagnation(
        [screen_oom_1, screen_loss, comp_loss],
        admitted_contract={**comp_contract, "authenticated_receipts": auth},
        threshold=2,
        role_by_op=role_by_op,
    )
    assert stats["oom_streak"] == 0
    assert stats["comparable_non_improvements"] == 1
    assert stats["stagnation_advisory"] is None

    # Legacy contract without measurement_roles/require_cold_final preserves default comparable stagnation behavior.
    legacy_raw = _base_contract()
    legacy_raw.pop("measurement_roles")
    legacy_raw.pop("require_cold_final")
    legacy_grant = trial_custody.frozen_contract(legacy_raw, verifier_sha)
    l1_intent = trial_custody.validate_measure_request(
        {"candidate_commit": cand, "configuration_ref": "full", "purpose": "trial"},
        run_id=run_id, round=1, ordinal=1, configuration_sha256=legacy_grant["configurations"]["full"],
    )
    l2_intent = trial_custody.validate_measure_request(
        {"candidate_commit": cand, "configuration_ref": "full", "purpose": "trial"},
        run_id=run_id, round=1, ordinal=2, configuration_sha256=legacy_grant["configurations"]["full"],
    )
    l1_c = trial_custody.reserved_contract(legacy_grant, l1_intent, comp)
    l2_c = trial_custody.reserved_contract(legacy_grant, l2_intent, comp)
    l1_r = _make_receipt(run_id=run_id, ordinal=1, candidate=cand, comparator=comp, contract=l1_c, paired_samples=[[20.0, 18.0]])
    l2_r = _make_receipt(run_id=run_id, ordinal=2, candidate=cand, comparator=comp, contract=l2_c, paired_samples=[[20.0, 19.0]])
    legacy_auth = {
        l1_r["op_id"]: trial_custody.canonical_receipt_digest(l1_r),
        l2_r["op_id"]: trial_custody.canonical_receipt_digest(l2_r),
    }
    legacy_stats = trial_custody.evaluate_measurement_stagnation(
        [l1_r, l2_r],
        admitted_contract={**l2_c, "authenticated_receipts": legacy_auth},
        threshold=2,
    )
    assert legacy_stats["comparable_non_improvements"] == 2
    assert legacy_stats["stagnation_advisory"] is not None


def test_trial_opening_exposes_roles_allowed_purposes_and_require_cold_final():
    """P2-6: Writer ledger exposes measurement roles, allowed purposes, and require_cold_final when configured."""
    verifier_sha = "e" * 64
    grant = trial_custody.frozen_contract(_base_contract(), verifier_sha)
    run = {"admission": {"measurement_contract": grant}, "shots_spent": 0}
    opening = _rounds.trial_opening(run)
    assert opening["measurement_roles"] == {
        "cold_final": "final",
        "full": "comparable",
        "screen": "search_only",
    }
    assert opening["allowed_purposes"] == {
        "cold_final": ["milestone"],
        "full": ["trial", "milestone"],
        "screen": ["trial"],
    }
    assert opening["require_cold_final"] is True

    # Legacy contract without roles/require_cold_final keeps opening keys unchanged.
    legacy_raw = _base_contract()
    legacy_raw.pop("measurement_roles")
    legacy_raw.pop("require_cold_final")
    legacy_grant = trial_custody.frozen_contract(legacy_raw, verifier_sha)
    legacy_opening = _rounds.trial_opening({"admission": {"measurement_contract": legacy_grant}, "shots_spent": 0})
    assert "measurement_roles" not in legacy_opening
    assert "allowed_purposes" not in legacy_opening
    assert "require_cold_final" not in legacy_opening


def test_referenced_check_single_shot_rejection_and_post_advancement_cold_final(tmp_path):
    """Covers search_only/comparable/final reuse, P1-1 single-shot rejection, and P1-2 unchanged incumbent B vs A."""
    state, repo = make_project(tmp_path)
    baseline = init_git_repo(repo, {"app.py": "VALUE = 1\n", "README.md": "demo\n", "notes.md": "notes\n"})
    candidate = commit_files(repo, "candidate", {"app.py": "VALUE = 2\n"})

    run_id = "d" * 32
    run_dir = _store.run_dir(state, run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    verifier_sha = "e" * 64
    raw_contract = _base_contract()
    grant = trial_custody.frozen_contract(raw_contract, verifier_sha)
    grant_sha = canonical_sha256(grant)

    def _seal_shot(
        *,
        round_num: int,
        ordinal: int,
        config_ref: str,
        purpose: str,
        attempt_id: str,
        round_start_head: str,
        comparator: str,
        paired_samples: list[list[float]],
        selection_op_id: str | None = None,
        selection_sequence: tuple[int, int] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
        intent = trial_custody.validate_measure_request(
            {"candidate_commit": candidate, "configuration_ref": config_ref, "purpose": purpose},
            run_id=run_id, round=round_num, ordinal=ordinal, configuration_sha256=grant["configurations"][config_ref],
        )
        contract = trial_custody.reserved_contract(
            grant, intent, comparator, selection_op_id=selection_op_id, selection_sequence=selection_sequence,
        )
        rollback.trial_pin(repo, contract["candidate_ref"], candidate, create=True)
        receipt = _make_receipt(
            run_id=run_id, round_num=round_num, ordinal=ordinal, candidate=candidate, comparator=comparator,
            contract=contract, paired_samples=paired_samples, peak_hbm_gib=12.5 if config_ref == "screen" else 18.0,
        )
        ref = blobs.put_blob(state, canonical_json_bytes(receipt), "application/json")
        contract_ref = blobs.put_blob(state, canonical_json_bytes(contract), "application/json")
        bound = {**contract, "authenticated_receipts": {contract["op_id"]: ref}}
        ws_acceptance.seal_verifier_inputs(run_dir, admitted_contract=contract)
        obs = ws_acceptance.verifier_observations(
            canonical_json_bytes(receipt), candidate, comparator,
            admitted_contract=bound, verifier_sha256=verifier_sha,
        )
        # Publish the sealed measurement bytes so verify_measurement_evidence can cold-recompute.
        meas_dir = run_dir / "artifacts" / "measurements"
        meas_dir.mkdir(parents=True, exist_ok=True)
        meas_path = meas_dir / f"{ref}.json"
        if not meas_path.exists():
            meas_path.write_bytes(canonical_json_bytes(receipt))
            meas_path.chmod(0o400)
        check = {
            "passed": True,
            "verifier_sha256": verifier_sha,
            "verifier_inputs": {"contract": contract_ref, "receipt": None},
            "stdout_sha256": "9" * 64,
            "stdout_truncated": False,
            **obs,
        }
        artifact_sha = "7" * 64
        ws_receipt = {
            "round": round_num,
            "agent_run_id": attempt_id,
            "baseline_head": baseline,
            "round_start_head": round_start_head,
            "round_end_head": candidate,
            "artifact_sha256": artifact_sha,
            "acceptance_check": check,
        }
        pending = {
            "op_id": contract["op_id"],
            "provider": grant["provider"],
            "request_sha256": contract["request_sha256"],
            "attempt_id": attempt_id,
            "contract_ref": contract_ref,
        }
        shot = _measurement_history.index_entry(contract, pending, receipt, bound, artifact_sha, "8" * 64)
        return shot, ws_receipt, check, contract

    shot_screen, ws_screen, _, _ = _seal_shot(
        round_num=1, ordinal=1, config_ref="screen", purpose="trial", attempt_id="1" * 32,
        round_start_head=baseline, comparator=baseline, paired_samples=[[10.0, 25.0]],
    )
    shot_comp, ws_comp, _, _ = _seal_shot(
        round_num=1, ordinal=2, config_ref="full", purpose="trial", attempt_id="2" * 32,
        round_start_head=baseline, comparator=baseline, paired_samples=[[10.0, 15.0]],
    )
    shot_final, ws_final, _, _ = _seal_shot(
        round_num=1, ordinal=3, config_ref="cold_final", purpose="milestone", attempt_id="3" * 32,
        round_start_head=baseline, comparator=baseline, paired_samples=[[10.0, 14.0]],
        selection_op_id=shot_comp["op_id"], selection_sequence=(1, 2),
    )

    assert shot_screen["measurement_role"] == "search_only"
    assert shot_screen["verified_gain"] is None
    assert shot_comp["measurement_role"] == "comparable"
    assert shot_comp["verified_gain"] is True
    assert shot_final["measurement_role"] == "final"
    assert shot_final["verified_gain"] is True
    assert shot_final["selection_op_id"] == shot_comp["op_id"]
    assert shot_final["selection_sequence"] == [1, 2]

    # Inventory excludes search_only from best_verified_head and memory_headroom_anchor while keeping it visible.
    run_doc: dict[str, Any] = {
        "run_id": run_id,
        "round": 1,
        "project": "demo",
        "status": "running",
        "working_incumbent_head": baseline,
        "sprint_budget": {"active_limit_ms": 300_000, "active_spent_ms": 0},
        "shots_spent": 2,
        "config": {"workspace_dir": str(repo)},
        "initial_context": {
            "workspace_baseline_head": baseline,
            "workspace_identity": ws_identity.workspace_identity(repo),
            "workspace_branch": rollback.workspace_branch(repo),
        },
        "admission": {
            "measurement_contract": grant,
            "trial_roles": {"writer": "root/execute", "reviewer": "root/review"},
            "acceptance_command": {"argv": ["python"], "isolation": "detached-worktree", "timeout_seconds": 30, "verifier_sha256": verifier_sha},
        },
        "leaves": [
            {
                "path": "root/execute",
                "role": "implementer",
                "ref": {"id": "exec"},
                "readonly_safe": False,
                "permissions": {"read": ["workspace"], "write": ["workspace"], "shell": True, "network": []},
            },
            {
                "path": "root/review",
                "role": "reviewer",
                "ref": {"id": "rev"},
                "review_requirement": "required",
                "depends_on": ["root/execute"],
                "readonly_safe": True,
                "permissions": {"read": ["workspace"], "write": [], "shell": False, "network": []},
            },
        ],
        "node_states": {
            "root/execute": {"status": "dispatched", "last_run_id": "3" * 32, "last_input_digest": "a" * 64},
            "root/review": {"status": "pending", "last_run_id": None},
        },
        "in_flight_leaves": [{"node": "root/execute", "agent_run_id": "3" * 32, "input_digest": "a" * 64}],
        "trial_measurements": [shot_screen, shot_comp],
        "round_history": [],
    }
    opening = {"count": 2, "shots_remaining": 4, "contract_sha256": grant_sha, "configurations": grant["configurations"]}
    inv = _measurement_history.inventory(run_doc, 1, opening, baseline)
    assert inv["reference_anchors"]["memory_headroom_anchor"]["peak_hbm_gib"] == 18.0
    assert inv["reference_anchors"]["best_verified_head"] == candidate
    assert [row["measurement_role"] for row in inv["trial_measurements"]] == ["search_only", "comparable"]

    ctx = ExecContext(state=state, run_dir=run_dir)
    ticket = DispatchTicket(
        leaf={"path": "root/execute", "role": "implementer"},
        agent_run_id="3" * 32,
        input_dir=run_dir,
        input_digest="a" * 64,
        task_text="",
        timeout=60,
        hard_timeout_seconds=60.0,
        inactivity_timeout=30,
        mode="workspace",
        routing={},
        round_num=1,
        project="demo",
        run_id=run_id,
        round_start_head=baseline,
        measurement_enabled=True,
    )

    # P1-1: Reservation rejects a single-shot final milestone when no prior comparable selection exists!
    no_selection_run = {**run_doc, "trial_measurements": [shot_screen], "shots_spent": 1}
    with pytest.raises(ValueError, match="prior durable comparable selection"):
        _measurements._reservation(
            no_selection_run, ticket,
            {"candidate_commit": candidate, "configuration_ref": "cold_final", "purpose": "milestone"},
            grant,
        )

    # With prior comparable selection present, reservation binds selection_op_id & selection_sequence cleanly.
    _, reserved_final = _measurements._reservation(
        run_doc, ticket,
        {"candidate_commit": candidate, "configuration_ref": "cold_final", "purpose": "milestone"},
        grant,
    )
    assert reserved_final["measurement_role"] == "final"
    assert reserved_final["selection_op_id"] == shot_comp["op_id"]
    assert reserved_final["selection_sequence"] == [1, 2]
    assert reserved_final["comparator_commit"] == baseline

    # Patch _store.load_run_state and seal.load_verified_round_capture to test referenced_check directly.
    orig_load = _store.load_run_state
    orig_capture = ws_seal.load_verified_round_capture
    try:
        _store.load_run_state = lambda _state, _rid: (run_dir, run_doc)  # type: ignore[assignment]
        ws_seal.load_verified_round_capture = lambda *_a, **kw: (  # type: ignore[assignment]
            ws_screen if kw["agent_run_id"] == "1" * 32 else ws_comp, {},
        )

        # 1. search_only NEVER supplies milestone reuse.
        assert _measurements.referenced_check(
            ctx, ticket, {"measure_request": {"candidate_commit": candidate, "configuration_ref": "screen", "purpose": "milestone"}},
        ) is None

        # 2. comparable supplies ordinary matched milestone reuse when remeasurement_due is absent.
        reused = _measurements.referenced_check(
            ctx, ticket, {"measure_request": {"candidate_commit": candidate, "configuration_ref": "full", "purpose": "milestone"}},
        )
        assert reused is not None
        assert reused["reused_attempt"] == "2" * 32
        assert reused["measurement_ref"] == shot_comp["measurement_ref"]

        # 3. final bypasses referenced_check() unconditionally even when a matching comparable shot exists on the same commit.
        assert _measurements.referenced_check(
            ctx, ticket, {"measure_request": {"candidate_commit": candidate, "configuration_ref": "cold_final", "purpose": "milestone"}},
        ) is None

        # 4. remeasurement_due bypasses referenced_check() even for comparable.
        run_doc["remeasurement_due"] = {"candidate_commit": candidate, "configuration_ref": "full"}
        assert _measurements.referenced_check(
            ctx, ticket, {"measure_request": {"candidate_commit": candidate, "configuration_ref": "full", "purpose": "milestone"}},
        ) is None
        run_doc.pop("remeasurement_due")
    finally:
        _store.load_run_state = orig_load  # type: ignore[assignment]
        ws_seal.load_verified_round_capture = orig_capture  # type: ignore[assignment]

    # 5. _verify_cold_final_confirmation enforces prior selection + distinct op + role on replay/settlement.
    settled_adv = {
        "round": 1,
        "candidate_disposition": "advance_incumbent",
        "comparator_commit": baseline,
        "measured_candidate": candidate,
        "working_incumbent_head": candidate,
    }
    # Comparable shot CANNOT satisfy require_cold_final=True.
    with pytest.raises(ValueError, match="role_comparable_cannot_qualify_final"):
        _completion._verify_cold_final_confirmation(run_doc, ws_comp, settled_adv)

    # P1-1: Single final shot without any prior comparable shot in history FAILS replay confirmation!
    solo_final_run = {**run_doc, "trial_measurements": [shot_final]}
    with pytest.raises(ValueError, match="missing_prior_selection"):
        _completion._verify_cold_final_confirmation(solo_final_run, ws_final, settled_adv)

    # Reused final attempt CANNOT satisfy require_cold_final=True.
    run_doc["trial_measurements"].append(shot_final)
    reused_final_receipt = {
        **ws_final,
        "acceptance_check": {**ws_final["acceptance_check"], "reused_attempt": "2" * 32},
    }
    with pytest.raises(ValueError, match="reused_attempt_disallowed_for_final"):
        _completion._verify_cold_final_confirmation(run_doc, reused_final_receipt, settled_adv)

    # Fresh post-selection final shot with prior comparable selection passes pre-advancement confirmation!
    assert _completion._verify_cold_final_confirmation(run_doc, ws_final, settled_adv) is True

    # 6. P1-2: Post-advancement unchanged incumbent confirmation (Round 1 advanced A -> B; Round 2 confirms B vs A).
    shot_r2_final, ws_r2_final, check_r2_final, _ = _seal_shot(
        round_num=2, ordinal=1, config_ref="cold_final", purpose="milestone", attempt_id="4" * 32,
        round_start_head=candidate, comparator=baseline, paired_samples=[[10.0, 14.5]],
        selection_op_id=shot_comp["op_id"], selection_sequence=(1, 2),
    )
    r2_run = {
        **run_doc,
        "round": 2,
        "working_incumbent_head": candidate,
        "shots_spent": 2,
        "node_states": {
            "root/execute": {"status": "dispatched", "last_run_id": "4" * 32, "last_input_digest": "a" * 64},
            "root/review": {"status": "pending", "last_run_id": None},
        },
        "in_flight_leaves": [{"node": "root/execute", "agent_run_id": "4" * 32, "input_digest": "a" * 64}],
        "round_history": [{
            "round": 1,
            "trial_measurements": [shot_screen, shot_comp],
            "node_states": run_doc["node_states"],
        }],
        "trial_measurements": [],
    }
    r2_ticket = DispatchTicket(
        leaf={"path": "root/execute", "role": "implementer"},
        agent_run_id="4" * 32,
        input_dir=run_dir,
        input_digest="a" * 64,
        task_text="",
        timeout=60,
        hard_timeout_seconds=60.0,
        inactivity_timeout=30,
        mode="workspace",
        routing={},
        round_num=2,
        project="demo",
        run_id=run_id,
        round_start_head=candidate,
        measurement_enabled=True,
    )
    # Reserving cold_final for unchanged incumbent B resolves comparator to original baseline A (not B vs B!).
    _, r2_reserved = _measurements._reservation(
        r2_run, r2_ticket,
        {"candidate_commit": candidate, "configuration_ref": "cold_final", "purpose": "milestone"},
        grant,
    )
    assert r2_reserved["candidate_commit"] == candidate
    assert r2_reserved["comparator_commit"] == baseline
    assert r2_reserved["selection_op_id"] == shot_comp["op_id"]
    assert r2_reserved["selection_sequence"] == [1, 2]

    # Cold verifier evidence recomputation, journaled_shot, and _verify_cold_final_confirmation ALL pass for B vs A!
    r2_run["trial_measurements"] = [shot_r2_final]
    ws_acceptance.verify_measurement_evidence(run_dir, ws_r2_final)
    assert _rounds.journaled_shot(r2_run, ws_r2_final, check_r2_final)["op_id"] == shot_r2_final["op_id"]
    settled_unchanged = {
        "round": 2,
        "candidate_disposition": "diagnostic_only",
        "comparator_commit": candidate,
        "measured_candidate": candidate,
        "working_incumbent_head": candidate,
    }
    assert _completion._verify_cold_final_confirmation(r2_run, ws_r2_final, settled_unchanged) is True

    # Self-comparison B vs B (when baseline == candidate) is rejected at reservation!
    self_run = {
        **r2_run,
        "initial_context": {**r2_run["initial_context"], "workspace_baseline_head": candidate},
        "trial_measurements": [],
    }
    with pytest.raises(ValueError, match="cannot compare a candidate against itself"):
        _measurements._reservation(
            self_run, r2_ticket,
            {"candidate_commit": candidate, "configuration_ref": "cold_final", "purpose": "milestone"},
            grant,
        )

    # Full verify_settled_incumbent (automatic=True and automatic=False) for post-advancement unchanged B vs A!
    r2_review_sha = "5" * 64
    r2_art_sha = ws_r2_final["artifact_sha256"]
    r2_trial = {
        "candidate_disposition": "diagnostic_only",
        "measured_candidate": candidate,
        "comparator_commit": candidate,
        "measurement_ref": shot_r2_final["measurement_ref"],
        "falsified_constraints": [],
        "measured_delta_summary": "cold final confirmed +45%",
    }
    r2_settled = {
        "round": 2,
        "candidate_disposition": "diagnostic_only",
        "comparator_commit": candidate,
        "measured_candidate": candidate,
        "working_incumbent_head": candidate,
        "working_incumbent_view": {"commit": candidate},
        "review_sha256": r2_review_sha,
        "verdict": "approve",
        "artifact_sha256": r2_art_sha,
        "measurement_ref": shot_r2_final["measurement_ref"],
    }
    r2_verified_run = {
        **r2_run,
        "working_incumbent_head": candidate,
        "working_incumbent_view": {"commit": candidate},
        "settlement": r2_settled,
        "round_history": [{
            "round": 1,
            "trial_measurements": [shot_screen, shot_comp],
            "node_states": {
                "root/execute": {
                    "status": "completed",
                    "last_run_id": "2" * 32,
                    "workspace_artifact": {"sha256": ws_comp["artifact_sha256"]},
                    "workspace_receipt": {
                        **ws_comp,
                        "git_observations_ok": True,
                        "working_tree_dirty": False,
                        "workspace_repo_view": {"commit": candidate},
                        "post_acceptance_status_ok": True,
                    },
                },
                "root/review": {"status": "completed", "last_run_id": "r1", "output_sha256": "6" * 64},
            },
            "settlement": {
                "round": 1,
                "candidate_disposition": "advance_incumbent",
                "comparator_commit": baseline,
                "measured_candidate": candidate,
                "working_incumbent_head": candidate,
                "working_incumbent_view": {"commit": candidate},
                "artifact_sha256": ws_comp["artifact_sha256"],
                "review_sha256": "6" * 64,
                "verdict": "approve",
                "measurement_ref": shot_comp["measurement_ref"],
                "measurement_sha256": shot_comp["measurement_ref"],
            },
        }],
        "node_states": {
            "root/execute": {
                "status": "completed",
                "last_run_id": "4" * 32,
                "workspace_artifact": {"sha256": r2_art_sha},
                "workspace_receipt": ws_r2_final,
            },
            "root/review": {"status": "completed", "last_run_id": "r2", "output_sha256": r2_review_sha},
        },
        "admission": {
            **r2_run["admission"],
            "acceptance_command": None,
        },
    }
    # Use a minimal round_history rollback/incumbent path by keeping round 1 settlement verifiable or mocking incumbent_at.
    r2_report = {
        "candidate_disposition": "diagnostic_only",
        "working_incumbent_head": candidate,
        "leaf_results": [
            {"node": "root/execute", "status": "completed"},
            {"node": "root/review", "output_sha256": r2_review_sha, "verdict": "approve", "trial": r2_trial},
        ],
    }
    orig_incumbent_at = _rounds.incumbent_at
    try:
        _rounds.incumbent_at = lambda _r, _n, _s: (candidate, 1)  # type: ignore[assignment]
        _completion.verify_settled_incumbent(r2_verified_run, r2_report, automatic=False)
        _completion.verify_settled_incumbent(r2_verified_run, r2_report, automatic=True)
    finally:
        _rounds.incumbent_at = orig_incumbent_at  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# A2: Exact nonparametric paired order-statistic 95% CI (incl. P2-8 overflow)
# ---------------------------------------------------------------------------


def test_paired_median_ratio_ci_exact_sign_test_bounds_and_overflow_safety():
    # n = 5 -> insufficient_pairs (2 * C(5, 0) / 32 = 0.0625 > 0.05)
    five = [(10.0, 12.0), (10.0, 11.0), (10.0, 13.0), (10.0, 12.5), (10.0, 11.5)]
    res5 = paired.paired_median_ratio_ci(five, direction="maximize")
    assert res5["status"] == "insufficient_pairs"
    assert res5["report_only"] is True
    assert res5["pair_count"] == 5
    assert res5["achieved_confidence"] is None
    assert res5["order_statistic_rank"] is None
    assert res5["lower_ratio"] is None
    assert res5["upper_ratio"] is None
    assert res5["median_ratio"] == pytest.approx(1.2)

    # n = 6 -> exact k = 1, achieved confidence = 1 - 2/64 = 0.96875 (96.875%)
    six = [(10.0, 11.0), (10.0, 12.0), (10.0, 13.0), (10.0, 14.0), (10.0, 15.0), (10.0, 16.0)]
    res6 = paired.paired_median_ratio_ci(six, direction="maximize")
    assert res6["status"] == "ok"
    assert res6["report_only"] is True
    assert res6["pair_count"] == 6
    assert res6["order_statistic_rank"] == 1
    assert res6["achieved_confidence"] == pytest.approx(0.96875)
    assert res6["lower_ratio"] == pytest.approx(1.1)
    assert res6["upper_ratio"] == pytest.approx(1.6)
    assert res6["median_ratio"] == pytest.approx(1.35)

    # P2-8: Large finite ratios (1e308) must NOT overflow even-sample median to inf and must canonicalize cleanly!
    huge = [(1e-308, 1.0)] * 6
    res_huge = paired.paired_median_ratio_ci(huge, direction="maximize")
    assert res_huge["status"] == "ok"
    assert math.isfinite(res_huge["median_ratio"])
    assert math.isfinite(res_huge["lower_ratio"])
    assert math.isfinite(res_huge["upper_ratio"])
    assert res_huge["median_ratio"] == pytest.approx(1e308)
    canonical_json_bytes(res_huge)  # allow_nan=False verifies zero inf/nan values

    # direction="minimize" inverts ratios (baseline / candidate) so > 1.0 means faster.
    latencies = [(20.0, 10.0), (20.0, 12.5), (20.0, 16.0), (20.0, 10.0), (20.0, 8.0), (20.0, 10.0)]
    res_min = paired.paired_median_ratio_ci(latencies, direction="minimize")
    assert res_min["status"] == "ok"
    assert res_min["direction"] == "minimize"
    assert res_min["achieved_confidence"] == pytest.approx(0.96875)
    assert res_min["lower_ratio"] == pytest.approx(1.25)
    assert res_min["upper_ratio"] == pytest.approx(2.5)

    # n = 9 -> k = 2 (2 * (C(9,0)+C(9,1)) / 512 = 20/512 = 0.0390625 <= 0.05)
    nine = [(10.0, float(10 + i)) for i in range(1, 10)]
    res9 = paired.paired_median_ratio_ci(nine, direction="maximize")
    assert res9["order_statistic_rank"] == 2
    assert res9["achieved_confidence"] == pytest.approx(1.0 - 20 / 512)
    assert res9["lower_ratio"] == pytest.approx(1.2)
    assert res9["upper_ratio"] == pytest.approx(1.8)

    # Zero, negative, NaN, inf, bool, wrong shape, and bad direction are rejected.
    for bad_pairs in (
        [(0.0, 1.0)],
        [(1.0, 0.0)],
        [(-1.0, 2.0)],
        [(1.0, -2.0)],
        [(math.nan, 1.0)],
        [(1.0, math.inf)],
        [(True, 1.0)],
        [(1.0,)],
    ):
        with pytest.raises(ValueError, match="Paired|paired|positive|two"):
            paired.paired_median_ratio_ci(bad_pairs)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="direction"):
        paired.paired_median_ratio_ci(six, direction="at_least")


# ---------------------------------------------------------------------------
# A2: drops.py fail-closed GPU release custody (incl. P2-7 device index 0)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "intent,receipt,expected_unresolved",
    [
        # Identifiable GPU submission missing gpu_release_confirmed -> fail closed (unresolved=True).
        ({"job_id": "gpu-1", "gpu_count": 8}, {"job_id": "gpu-1", "state": "completed"}, True),
        # P2-7: Integer 0 and string "0" are valid GPU device indices and must fail closed when release flags are missing!
        ({"job_id": "gpu-0a", "gpu_id": 0}, {"job_id": "gpu-0a", "state": "completed"}, True),
        ({"job_id": "gpu-0b", "cuda_device": 0}, {"job_id": "gpu-0b", "state": "completed"}, True),
        ({"job_id": "gpu-0c", "gpu_id": "0"}, {"job_id": "gpu-0c", "state": "completed"}, True),
        ({"job_id": "gpu-0d", "cuda_device": "0"}, {"job_id": "gpu-0d", "state": "completed"}, True),
        # Non-GPU count=0 / flag=False remain resolved when terminal state matches.
        ({"job_id": "cpu-0a", "gpu_count": 0}, {"job_id": "cpu-0a", "state": "completed"}, False),
        ({"job_id": "cpu-0b", "gpu": False}, {"job_id": "cpu-0b", "state": "completed"}, False),
        # Identifiable GPU submission with gpu_release_confirmed=True but missing reconciliation_required -> fail closed.
        (
            {"job_id": "gpu-2", "gpu_count": 8},
            {"job_id": "gpu-2", "state": "completed", "gpu_release_confirmed": True},
            True,
        ),
        # Identifiable GPU submission with gpu_release_confirmed=False -> fail closed.
        (
            {"job_id": "gpu-3", "allocator": "slurm"},
            {"job_id": "gpu-3", "state": "completed", "gpu_release_confirmed": False, "reconciliation_required": False},
            True,
        ),
        # Identifiable GPU submission with reconciliation_required=True -> fail closed.
        (
            {"job_id": "gpu-4", "kind": "gpu_job"},
            {"job_id": "gpu-4", "state": "completed", "gpu_release_confirmed": True, "reconciliation_required": True},
            True,
        ),
        # Identifiable GPU submission with explicit cleanup_confirmed=False -> fail closed.
        (
            {"job_id": "gpu-5", "gpu_ids": [0, 1]},
            {
                "job_id": "gpu-5",
                "state": "completed",
                "gpu_release_confirmed": True,
                "reconciliation_required": False,
                "cleanup_confirmed": False,
            },
            True,
        ),
        # Identifiable GPU submission affirmatively confirmed -> resolved (False).
        (
            {"job_id": "gpu-6", "gpu_id": 0, "allocator": "k8s"},
            {
                "job_id": "gpu-6",
                "state": "completed",
                "gpu_release_confirmed": True,
                "reconciliation_required": False,
                "cleanup_confirmed": True,
            },
            False,
        ),
    ],
)
def test_drops_gpu_submission_fails_closed_when_release_flags_missing_or_unconfirmed(
    tmp_path, intent, receipt, expected_unresolved,
):
    attempt = "a" * 32
    drop = ws_drops.round_evidence_dir(tmp_path, 1, attempt)
    (drop / "submit_intent.json").write_text(json.dumps(intent), encoding="utf-8")
    (drop / "watchdog_receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    assert ws_drops.unresolved_submission(tmp_path, 1, attempt) is expected_unresolved


# ---------------------------------------------------------------------------
# A2: Reference external MeasurementProvider contract (incl. P1-3 & P1-4)
# ---------------------------------------------------------------------------


def test_remote_measurement_provider_reference_contract_attestation_and_restart(tmp_path):
    mod = _load_remote_provider_module()
    backend = mod.InMemoryMeasurementBackend()
    provider = mod.RemoteMeasurementProvider({"provider": "remote_reference"}, backend=backend)

    run_id = "f" * 32
    op_key = f"measurement:{run_id}:1:1"
    contract = {"run_id": run_id, "request_sha256": "1" * 64}

    assert provider.lookup(op_key) is None
    handle = provider.submit(op_key, contract, b'{"steps": 100}')
    assert isinstance(handle, JobHandle)
    assert handle.runner == "remote_reference"
    assert handle.uid
    handle_dict = asdict(handle)

    # Idempotent submit and lookup return the exact original handle without duplicating jobs.
    assert provider.submit(op_key, contract, b'{"steps": 100}') == handle
    assert provider.lookup(op_key) == handle

    # Conflicting request_sha256 for the same operation_key is rejected.
    with pytest.raises(ValueError, match="Conflicting request_sha256"):
        provider.submit(op_key, {"run_id": run_id, "request_sha256": "2" * 64}, b"{}")

    # Pending / draining job returns None.
    assert provider.collect(handle, stop_requested=lambda: False) is None

    # P1-3: Conflicting or missing backend attestation on collect() is rejected, NEVER overwritten!
    backend.set_observation(op_key, {
        "operation_key": f"measurement:{run_id}:1:99",
        "handle": handle_dict,
        "receipt": {"op_id": op_key, "status": "measured", "cleanup_confirmed": True},
        "gpu_release_confirmed": True,
        "reconciliation_required": False,
    })
    with pytest.raises(ValueError, match="observation operation_key differs"):
        provider.collect(handle, stop_requested=lambda: False)

    backend.set_observation(op_key, {
        "operation_key": op_key,
        "handle": {**handle_dict, "uid": "other-uid"},
        "receipt": {"op_id": op_key, "status": "measured", "cleanup_confirmed": True},
        "gpu_release_confirmed": True,
        "reconciliation_required": False,
    })
    with pytest.raises(ValueError, match="observation handle differs"):
        provider.collect(handle, stop_requested=lambda: False)

    # Terminal observation missing gpu_release_confirmed forces cleanup_confirmed=False (fail closed).
    backend.set_observation(op_key, {
        "operation_key": op_key,
        "handle": handle_dict,
        "receipt": {"op_id": op_key, "status": "measured", "cleanup_confirmed": True},
        "reconciliation_required": False,
    })
    unconfirmed = provider.collect(handle, stop_requested=lambda: False)
    assert unconfirmed is not None
    assert unconfirmed["receipt"]["cleanup_confirmed"] is False
    assert unconfirmed["gpu_release_confirmed"] is False

    # Terminal observation with reconciliation_required=True also forces cleanup_confirmed=False.
    backend.set_observation(op_key, {
        "operation_key": op_key,
        "handle": handle_dict,
        "receipt": {"op_id": op_key, "status": "measured", "cleanup_confirmed": True},
        "gpu_release_confirmed": True,
        "reconciliation_required": True,
    })
    reconcile_obs = provider.collect(handle, stop_requested=lambda: False)
    assert reconcile_obs is not None
    assert reconcile_obs["receipt"]["cleanup_confirmed"] is False
    assert reconcile_obs["reconciliation_required"] is True

    # Affirmative gpu_release_confirmed=True and reconciliation_required=False yields confirmed cleanup.
    backend.set_observation(op_key, {
        "operation_key": op_key,
        "handle": handle_dict,
        "receipt": {"op_id": op_key, "status": "measured", "cleanup_confirmed": True},
        "gpu_release_confirmed": True,
        "reconciliation_required": False,
        "host_summary_markdown": "Cold run complete.",
    })
    confirmed = provider.collect(handle, stop_requested=lambda: False)
    assert confirmed is not None
    assert confirmed["handle"] == handle_dict
    assert confirmed["operation_key"] == op_key
    assert confirmed["receipt"]["cleanup_confirmed"] is True
    assert confirmed["gpu_release_confirmed"] is True
    assert confirmed["reconciliation_required"] is False
    assert confirmed["host_summary_markdown"] == "Cold run complete."

    # P1-3: STOP/cancel rejects conflicting backend operation_key or UID — never accepts another job's release!
    backend.set_cancellation(op_key, {
        "operation_key": f"measurement:{run_id}:1:99",
        "handle": handle_dict,
        "state": "cancelled",
        "gpu_release_confirmed": True,
        "reconciliation_required": False,
    })
    with pytest.raises(ValueError, match="cancellation operation_key differs"):
        provider.cancel(handle)

    backend.set_cancellation(op_key, {
        "operation_key": op_key,
        "handle": {**handle_dict, "uid": "other-uid"},
        "state": "cancelled",
        "gpu_release_confirmed": True,
        "reconciliation_required": False,
    })
    with pytest.raises(ValueError, match="cancellation handle differs"):
        provider.cancel(handle)

    # Cancel withholds confirmation unless gpu_release_confirmed=True and reconciliation_required=False.
    backend.set_cancellation(op_key, {
        "operation_key": op_key,
        "handle": handle_dict,
        "state": "cancelled",
        "reconciliation_required": False,
    })
    assert provider.cancel(handle) is None
    backend.set_cancellation(op_key, {
        "operation_key": op_key,
        "handle": handle_dict,
        "state": "cancelled",
        "gpu_release_confirmed": True,
        "reconciliation_required": True,
    })
    assert provider.cancel(handle) is None
    backend.set_cancellation(op_key, {
        "operation_key": op_key,
        "handle": handle_dict,
        "state": "cancelled",
        "gpu_release_confirmed": True,
        "reconciliation_required": False,
    })
    cancelled = provider.cancel(handle)
    assert cancelled == {
        "handle": handle_dict,
        "operation_key": op_key,
        "state": "cancelled",
        "cleanup_confirmed": True,
        "gpu_release_confirmed": True,
        "reconciliation_required": False,
    }

    # P1-4: Restart recovery — a fresh provider instance over the same populated backend recovers collect() and cancel()!
    restarted_provider = mod.RemoteMeasurementProvider({"provider": "remote_reference"}, backend=backend)
    recovered_collect = restarted_provider.collect(handle, stop_requested=lambda: False)
    assert recovered_collect is not None
    assert recovered_collect["operation_key"] == op_key
    assert recovered_collect["handle"] == handle_dict
    assert recovered_collect["receipt"]["cleanup_confirmed"] is True

    restarted_provider_2 = mod.RemoteMeasurementProvider({"provider": "remote_reference"}, backend=backend)
    recovered_cancel = restarted_provider_2.cancel(handle)
    assert recovered_cancel == cancelled

    # Foreign / forged UID is still rejected on both original and restarted providers.
    forged = JobHandle(runner="remote_reference", run_id=run_id, job_id=handle.job_id, uid="forged-uid")
    with pytest.raises(ValueError, match="Unknown measurement handle UID"):
        restarted_provider.collect(forged, stop_requested=lambda: False)
    with pytest.raises(ValueError, match="Unknown measurement handle UID"):
        restarted_provider.cancel(forged)

    # Also verify loadability via interfaces/terminal/measurement_provider.load outside workspace_dir.
    workspace = tmp_path / "ws"
    workspace.mkdir()
    loaded = provider_loader.load(
        f"{_REMOTE_PROVIDER_PATH.resolve()}:RemoteMeasurementProvider",
        json.dumps({"provider": "remote_reference"}),
        {
            "workspace_dir": str(workspace.resolve()),
            "measurement_contract": {"provider": "remote_reference"},
        },
    )
    assert loaded.provider == "remote_reference"


@pytest.mark.skipif(sys.platform != "linux", reason="Pinned offline verifier sandbox requires Linux")
def test_amending_rejected_final_allows_fresh_comparable_then_separate_final_within_budget(
    tmp_path, supported_headless_preflight,
):
    """R2 regression: comparable win -> numerically rejected unpaired final -> amend_contract -> comparable -> final."""
    del supported_headless_preflight
    state, repo = make_project(tmp_path)
    base = init_git_repo(repo, {"model.py": "VALUE = 0\n", "README.md": "demo\n", "notes.md": "notes\n"})

    verifier = tmp_path / "verifier.py"
    verifier.write_text(
        """import json, os, pathlib
contract = json.loads(pathlib.Path(os.environ["ERGORA_MEASUREMENT_CONTRACT"]).read_text())
label = contract["configuration_ref"]
amended = bool(contract.get("comparison_rules"))
shot = {
    **{k: contract[k] for k in (
        "run_id", "round", "ordinal", "op_id", "request_sha256", "producer_kind",
        "candidate_commit", "comparator_commit", "package_sha256", "candidate_ref",
        "workload_digest", "contract_sha256", "evaluator_digest", "hardware_class",
        "scoring_window_digest", "comparison_policy_digest", "metric", "unit", "direction",
    )},
    "status": "measured",
    "quality_passed": True,
    "cleanup_confirmed": True,
    "profiled": False,
    "paired_samples": [[20, 18], [21, 19]],
}
if label == "final_unpaired" and not amended:
    shot.update(
        status="numerical_rejected",
        quality_passed=False,
        controls=[{"subject": "parity", "left_sha256": "1" * 64, "right_sha256": "1" * 64, "absolute_error": 0.03}],
        failed_comparison={"subject": "parity", "absolute_error": 0.03, "other_checks_passed": True},
    )
    shot.pop("paired_samples")
print(json.dumps(shot))
""",
        encoding="utf-8",
    )

    config = {
        "project": "demo-proj",
        "workflow": "training-optimization-loop",
        "goal": "Reduce latency",
        "workspace_dir": str(repo),
        "budget": {"max_rounds": 2},
        "auto_accept": True,
        "routing": {
            "backend": "antigravity-cli",
            "model": "gemini-4-neon-xhigh",
            "effort": "xhigh",
            "allow_provider_switch": True,
            "backend_reason": "Local CLI fixture",
        },
        "measurement_contract": measurement_contract(
            shots=5,
            amendable_rules={"parity": {"kind": "parity_tolerance", "tolerance": 0.01, "replacement": 0.05}},
            configurations={"comparable": {"batch": 1}, "final_unpaired": {"batch": 2}},
            measurement_roles={"comparable": "comparable", "final_unpaired": "final"},
            require_cold_final=True,
        ),
        "acceptance_command": {"argv": [sys.executable, "-I", "-B", str(verifier)], "timeout_seconds": 15},
    }

    calls: list[str] = []
    candidate_heads: list[str] = []
    ledgers: list[dict[str, Any]] = []

    def _extract_ledger(req: dict[str, Any]) -> dict[str, Any]:
        return json.loads(req["task_text"].split("Experiment Ledger (host-settled):\n", 1)[1].splitlines()[0])

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        short = req["leaf"]["short_path"]
        calls.append(short)
        if short == "review":
            task = req["task_text"]
            if len([c for c in calls if c == "review"]) == 1:
                controls_match = re.search(r"Contract ([a-f0-9]{64}) control_refs=([^\n]+)", task)
                meas_match = re.search(r"measurement_sha256=([a-f0-9]{64})", task)
                assert controls_match and meas_match
                contract_sha, refs_raw = controls_match.groups()
                refs = json.loads(refs_raw)
                return {
                    "status": "succeeded",
                    "verdict": "request-changes",
                    "result": trial_review(
                        "discard_to_incumbent",
                        prompt=task,
                        assumption_challenge={
                            "subject": "parity",
                            "contract_sha256": contract_sha,
                            "claim": "Identical controls disagree.",
                            "evidence_refs": list(refs),
                            "requested_change": "Apply the calibrated comparison to the original observations.",
                        },
                        salvageable_candidate={"measurement_ref": meas_match[1]},
                    ),
                }
            return {
                "status": "succeeded",
                "verdict": "approve",
                "result": trial_review("advance_incumbent", prompt=task),
            }

        ledger = _extract_ledger(req)
        ledgers.append(ledger)
        exec_turn = len(ledgers)
        if exec_turn == 1:
            tip = commit_files(repo, "Candidate change", {"model.py": "VALUE = 10\n"})
            candidate_heads.append(tip)
            return {"status": "succeeded", "result": measure_request(tip, "trial", configuration="comparable")}
        if exec_turn == 2:
            return {"status": "succeeded", "result": measure_request(candidate_heads[0], "milestone", configuration="final_unpaired")}
        if exec_turn == 3:
            # Post-amendment Step 1: ledger signals comparable trial is required before final.
            assert ledger["remeasurement_due"] == {
                "candidate_commit": candidate_heads[0],
                "configuration_ref": "final_unpaired",
                "requires_comparable_trial": True,
            }
            return {"status": "succeeded", "result": measure_request(candidate_heads[0], "trial", configuration="comparable")}
        assert exec_turn == 4
        # Post-amendment Step 2: comparable win under amended contract settled; now run held final milestone.
        assert ledger["remeasurement_due"] == {
            "candidate_commit": candidate_heads[0],
            "configuration_ref": "final_unpaired",
            "requires_comparable_trial": False,
        }
        return {"status": "succeeded", "result": measure_request(candidate_heads[0], "milestone", configuration="final_unpaired")}

    held = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert held["status"] == "awaiting_decision", held.get("stop_reason")
    pending = held["pending_decision"]
    assert pending["decision_card"]["kind"] == "assumption_challenge"
    assert held["shots_spent"] == 2
    assert held["working_incumbent_head"] == base

    # Amend contract without auto-advancing first to verify direct final without amended comparable is still blocked.
    amended = engine.decide_run(
        state,
        held["run_id"],
        action="amend_contract",
        options=engine.DecisionOptions(
            expected_decision_id=pending["decision_id"], auto_advance=False, leaf_runner=runner,
        ),
    )
    assert amended["status"] == "running"
    assert amended["remeasurement_due"] == {
        "candidate_commit": candidate_heads[0],
        "configuration_ref": "final_unpaired",
    }
    amended_grant = amended["revised_contract"]
    stub_ticket = DispatchTicket(
        leaf=amended["leaves"][0],
        agent_run_id="9" * 32,
        input_dir=_store.run_dir(state, amended["run_id"]),
        input_digest="a" * 64,
        task_text="",
        timeout=60,
        hard_timeout_seconds=60.0,
        inactivity_timeout=30,
        mode="workspace",
        routing={},
        round_num=1,
        project="demo-proj",
        run_id=amended["run_id"],
        round_start_head=base,
        measurement_enabled=True,
    )
    probe_run = {
        **amended,
        "node_states": {
            **amended["node_states"],
            "root/execute": {"status": "dispatched", "last_run_id": "9" * 32, "last_input_digest": "a" * 64},
        },
        "in_flight_leaves": [{"node": "root/execute", "agent_run_id": "9" * 32, "input_digest": "a" * 64}],
    }
    with pytest.raises(ValueError, match="requires a fresh comparable trial"):
        _measurements._reservation(
            probe_run,
            stub_ticket,
            {"candidate_commit": candidate_heads[0], "configuration_ref": "final_unpaired", "purpose": "milestone"},
            amended_grant,
        )

    # Advance through Step 1 (comparable trial under amended contract) -> Step 2 (separate final) -> review -> completed!
    done = engine.advance_run(state, held["run_id"], leaf_runner=runner)
    assert done["status"] == "completed", done.get("stop_reason")
    assert done["working_incumbent_head"] == candidate_heads[0]
    assert done["shots_spent"] == 4
    assert "remeasurement_due" not in done
    assert calls == ["execute", "execute", "review", "execute", "execute", "review"]
    assert [row["measurement_role"] for row in done["trial_measurements"]] == [
        "comparable", "final", "comparable", "final",
    ]
    assert done["trial_measurements"][3]["selection_op_id"] == done["trial_measurements"][2]["op_id"]
    assert done["trial_measurements"][3]["contract_sha256"] == done["trial_measurements"][2]["contract_sha256"]

    # Cold reload from SQLite verifies the entire journal, selection chain, and cold final settlement cleanly.
    _, cold = _store.load_run_state(State(state.root), done["run_id"])
    assert cold["status"] == "completed"
    assert cold["working_incumbent_head"] == candidate_heads[0]
    _completion.verify_settled_incumbent(cold, cold["acceptance_report"], automatic=True)


def test_b4_out_of_order_final_request_fails_cleanly_without_needs_reconciliation(monkeypatch, tmp_path):
    """Out-of-order cold final request before comparable selection must NOT trap in needs_reconciliation."""
    from ergora.autopilot.dispatch import _invocation
    from ergora.autopilot.policy._types import DispatchTicket, ExecContext, LeafOutcome

    def fake_submit(_ctx, _ticket, _req, _stop, **_kwargs):
        raise _measurements.MeasurementRequestRejected(
            "Cold final confirmation requires a prior durable comparable selection"
        )

    monkeypatch.setattr(_measurements, "submit", fake_submit)
    monkeypatch.setattr(_measurements, "referenced_check", lambda *_a, **_kw: None)

    ticket = DispatchTicket(
        leaf={"path": "root/execute", "role": "implementer"},
        agent_run_id="a" * 32,
        input_dir=tmp_path,
        input_digest="b" * 64,
        task_text="",
        timeout=60,
        hard_timeout_seconds=60.0,
        inactivity_timeout=30,
        mode="workspace",
        routing={},
        round_num=1,
        project="demo",
        run_id="c" * 16,
        round_start_head="1" * 40,
        workspace_dir=tmp_path,
        acceptance_command={"argv": ["python3", "-c", "pass"]},
        measurement_enabled=True,
    )
    ctx = ExecContext(state=State(tmp_path / "state"), run_dir=tmp_path / "run")
    outcome = LeafOutcome(
        status="succeeded",
        summary="done",
        verdict=None,
        output_sha256="d" * 64,
        response_excerpt="ok",
        trial_fields={
            "measure_request": {
                "candidate_commit": "2" * 40,
                "configuration_ref": "final_cold",
                "purpose": "milestone",
            }
        },
    )
    import time

    captured = _invocation._capture_workspace_outcome(ctx, ticket, outcome, started=time.monotonic(), stop_fn=lambda: False)
    assert captured.status == "failed"
    assert captured.needs_reconciliation is False
    assert captured.failure_kind == "response_contract_invalid"
    assert "prior durable comparable selection" in captured.summary

