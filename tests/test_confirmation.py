"""Tests for narrow reopen helpers, ChecklistScope, cold final confirmation, paired CI, GPU drops custody, and remote provider."""

from __future__ import annotations

import importlib.util
import json
import math
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest
from fixtures.autopilot_support import make_project
from fixtures.git_support import commit_files, init_git_repo

from ergora.autopilot.attempts import _completion, _receipts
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
# A2: Measurement roles & confirmation truth table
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


def test_trial_custody_excludes_search_only_from_gain_stagnation_regrade_and_challenge():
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
    stats = trial_custody.evaluate_measurement_stagnation(
        [screen_oom_1, screen_loss, comp_loss],
        admitted_contract={**comp_contract, "authenticated_receipts": auth},
        threshold=2,
        role_by_op=role_by_op,
    )
    assert stats["oom_streak"] == 0
    assert stats["comparable_non_improvements"] == 1
    assert stats["stagnation_advisory"] is None


def test_referenced_check_and_cold_final_enforcement_end_to_end(tmp_path):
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
        ordinal: int,
        config_ref: str,
        purpose: str,
        attempt_id: str,
        paired_samples: list[list[float]],
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        intent = trial_custody.validate_measure_request(
            {"candidate_commit": candidate, "configuration_ref": config_ref, "purpose": purpose},
            run_id=run_id, round=1, ordinal=ordinal, configuration_sha256=grant["configurations"][config_ref],
        )
        contract = trial_custody.reserved_contract(grant, intent, baseline)
        rollback.trial_pin(repo, contract["candidate_ref"], candidate, create=True)
        receipt = _make_receipt(
            run_id=run_id, round_num=1, ordinal=ordinal, candidate=candidate, comparator=baseline,
            contract=contract, paired_samples=paired_samples, peak_hbm_gib=12.5 if config_ref == "screen" else 18.0,
        )
        ref = blobs.put_blob(state, canonical_json_bytes(receipt), "application/json")
        contract_ref = blobs.put_blob(state, canonical_json_bytes(contract), "application/json")
        bound = {**contract, "authenticated_receipts": {contract["op_id"]: ref}}
        obs = ws_acceptance.verifier_observations(
            canonical_json_bytes(receipt), candidate, baseline,
            admitted_contract=bound, verifier_sha256=verifier_sha,
        )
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
            "round": 1,
            "agent_run_id": attempt_id,
            "round_start_head": baseline,
            "round_end_head": candidate,
            "artifact_sha256": artifact_sha,
            "acceptance_check": check,
        }
        # Persist a minimal verified capture artifact so referenced_check can load it if allowed.
        capture_dir = run_dir / "artifacts" / "workspace"
        capture_dir.mkdir(parents=True, exist_ok=True)
        pending = {
            "op_id": contract["op_id"],
            "provider": grant["provider"],
            "request_sha256": contract["request_sha256"],
            "attempt_id": attempt_id,
            "contract_ref": contract_ref,
        }
        shot = _measurement_history.index_entry(contract, pending, receipt, bound, artifact_sha, "8" * 64)
        return shot, ws_receipt, check

    shot_screen, ws_screen, _ = _seal_shot(
        ordinal=1, config_ref="screen", purpose="trial", attempt_id="1" * 32,
        paired_samples=[[10.0, 25.0]],
    )
    shot_comp, ws_comp, _ = _seal_shot(
        ordinal=2, config_ref="full", purpose="trial", attempt_id="2" * 32,
        paired_samples=[[10.0, 15.0]],
    )
    shot_final, ws_final, _ = _seal_shot(
        ordinal=3, config_ref="cold_final", purpose="milestone", attempt_id="3" * 32,
        paired_samples=[[10.0, 14.0]],
    )

    assert shot_screen["measurement_role"] == "search_only"
    assert shot_screen["verified_gain"] is None
    assert shot_comp["measurement_role"] == "comparable"
    assert shot_comp["verified_gain"] is True
    assert shot_final["measurement_role"] == "final"
    assert shot_final["verified_gain"] is True

    # Inventory excludes search_only from best_verified_head and memory_headroom_anchor while keeping it visible.
    run_doc: dict[str, Any] = {
        "run_id": run_id,
        "round": 1,
        "project": "demo",
        "status": "running",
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
            {"path": "root/execute", "role": "implementer"},
            {"path": "root/review", "role": "reviewer", "depends_on": ["root/execute"]},
        ],
        "trial_measurements": [shot_screen, shot_comp],
        "round_history": [],
    }
    opening = {"count": 2, "shots_remaining": 4, "contract_sha256": grant_sha, "configurations": grant["configurations"]}
    inv = _measurement_history.inventory(run_doc, 1, opening, baseline)
    # Screen had lower peak_hbm_gib (12.5) than comp (18.0), yet memory_headroom_anchor must pick comp (18.0), NOT screen!
    assert inv["reference_anchors"]["memory_headroom_anchor"]["peak_hbm_gib"] == 18.0
    assert inv["reference_anchors"]["best_verified_head"] == candidate
    assert [row["measurement_role"] for row in inv["trial_measurements"]] == ["search_only", "comparable"]

    # Patch _store.load_run_state and seal.load_verified_round_capture to test referenced_check directly.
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

    # 5. _verify_cold_final_confirmation enforces cold final on replay/settlement.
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

    # Reused final attempt CANNOT satisfy require_cold_final=True.
    run_doc["trial_measurements"].append(shot_final)
    reused_final_receipt = {
        **ws_final,
        "acceptance_check": {**ws_final["acceptance_check"], "reused_attempt": "2" * 32},
    }
    with pytest.raises(ValueError, match="reused_attempt_disallowed_for_final"):
        _completion._verify_cold_final_confirmation(run_doc, reused_final_receipt, settled_adv)

    # Fresh post-selection final shot with distinct op_id passes cold final verification.
    _completion._verify_cold_final_confirmation(run_doc, ws_final, settled_adv)

    # Non-advanced self-comparison fails even if shot_final exists on a mismatched comparator.
    settled_same = {
        "round": 1,
        "candidate_disposition": "discard_to_incumbent",
        "comparator_commit": candidate,
        "measured_candidate": candidate,
        "working_incumbent_head": baseline,
    }
    with pytest.raises(ValueError, match="candidate_selection_mismatch"):
        _completion._verify_cold_final_confirmation(run_doc, ws_final, settled_same)


# ---------------------------------------------------------------------------
# A2: Exact nonparametric paired order-statistic 95% CI
# ---------------------------------------------------------------------------


def test_paired_median_ratio_ci_exact_sign_test_bounds_and_validation():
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
# A2: drops.py fail-closed GPU release custody
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "intent,receipt,expected_unresolved",
    [
        # Identifiable GPU submission missing gpu_release_confirmed -> fail closed (unresolved=True).
        ({"job_id": "gpu-1", "gpu_count": 8}, {"job_id": "gpu-1", "state": "completed"}, True),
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
            {"job_id": "gpu-6", "gpu_count": 8, "allocator": "k8s"},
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
# A2: Reference external MeasurementProvider contract test
# ---------------------------------------------------------------------------


def test_remote_measurement_provider_reference_contract(tmp_path):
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

    # Idempotent submit and lookup return the exact original handle without duplicating jobs.
    assert provider.submit(op_key, contract, b'{"steps": 100}') == handle
    assert provider.lookup(op_key) == handle

    # Conflicting request_sha256 for the same operation_key is rejected.
    with pytest.raises(ValueError, match="Conflicting request_sha256"):
        provider.submit(op_key, {"run_id": run_id, "request_sha256": "2" * 64}, b"{}")

    # Pending / draining job returns None.
    assert provider.collect(handle, stop_requested=lambda: False) is None

    # Terminal observation missing gpu_release_confirmed forces cleanup_confirmed=False (fail closed).
    backend.set_observation(op_key, {
        "receipt": {"op_id": op_key, "status": "measured", "cleanup_confirmed": True},
        "reconciliation_required": False,
    })
    unconfirmed = provider.collect(handle, stop_requested=lambda: False)
    assert unconfirmed is not None
    assert unconfirmed["receipt"]["cleanup_confirmed"] is False
    assert unconfirmed["gpu_release_confirmed"] is False

    # Terminal observation with reconciliation_required=True also forces cleanup_confirmed=False.
    backend.set_observation(op_key, {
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
        "receipt": {"op_id": op_key, "status": "measured", "cleanup_confirmed": True},
        "gpu_release_confirmed": True,
        "reconciliation_required": False,
        "host_summary_markdown": "Cold run complete.",
    })
    confirmed = provider.collect(handle, stop_requested=lambda: False)
    assert confirmed is not None
    assert confirmed["handle"] == asdict(handle)
    assert confirmed["operation_key"] == op_key
    assert confirmed["receipt"]["cleanup_confirmed"] is True
    assert confirmed["gpu_release_confirmed"] is True
    assert confirmed["reconciliation_required"] is False
    assert confirmed["host_summary_markdown"] == "Cold run complete."

    # Cancel withholds confirmation unless gpu_release_confirmed=True and reconciliation_required=False.
    backend.set_cancellation(op_key, {"state": "cancelled", "reconciliation_required": False})
    assert provider.cancel(handle) is None
    backend.set_cancellation(op_key, {"state": "cancelled", "gpu_release_confirmed": True, "reconciliation_required": True})
    assert provider.cancel(handle) is None
    backend.set_cancellation(op_key, {"state": "cancelled", "gpu_release_confirmed": True, "reconciliation_required": False})
    cancelled = provider.cancel(handle)
    assert cancelled == {
        "handle": asdict(handle),
        "operation_key": op_key,
        "state": "cancelled",
        "cleanup_confirmed": True,
        "gpu_release_confirmed": True,
        "reconciliation_required": False,
    }

    # Foreign / forged UID is rejected.
    forged = JobHandle(runner="remote_reference", run_id=run_id, job_id=handle.job_id, uid="forged-uid")
    with pytest.raises(ValueError, match="Unknown measurement handle UID"):
        provider.collect(forged, stop_requested=lambda: False)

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
