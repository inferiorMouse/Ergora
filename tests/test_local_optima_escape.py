"""Regression tests for Ergora local-optima escape invariants (Council v1 slice)."""

from __future__ import annotations

import pytest

from ergora.autopilot.policy import trial_custody as custody
from ergora.autopilot.prompts._patch_history import patch_history_notice
from ergora.autopilot.state import _measurement_history, _rounds
from ergora.identity import canonical_sha256

_WRITER = "root/execute"
_REVIEW = "root/review"

_BASE_CONTRACT = {
    "run_id": "a" * 32,
    "comparator_commit": "b" * 40,
    "workload_digest": "1" * 64,
    "contract_sha256": "2" * 64,
    "evaluator_digest": "3" * 64,
    "comparison_policy_digest": "4" * 64,
    "hardware_class": "h100-8gpu",
    "scoring_window_digest": "5" * 64,
    "metric": "step_time",
    "unit": "ms",
    "direction": "at_most",
}


def _shot(
    ordinal: int,
    *,
    number: int = 1,
    candidate: str = "c" * 40,
    paired_samples: list[list[float]] | None = None,
    status: str = "measured",
    warning_signatures: list[str] | None = None,
    **overrides,
) -> dict:
    doc = {
        **_BASE_CONTRACT,
        "round": number,
        "ordinal": ordinal,
        "op_id": f"measurement:{_BASE_CONTRACT['run_id']}:{number}:{ordinal}",
        "request_sha256": canonical_sha256({"round": number, "ordinal": ordinal}),
        "producer_kind": "host_collector_verified",
        "candidate_commit": candidate,
        "package_sha256": "6" * 64,
        "candidate_ref": f"refs/ergora/trials/{_BASE_CONTRACT['run_id']}/r{number}/m{ordinal}",
        "status": status,
        "cleanup_confirmed": True,
        "quality_passed": status == "measured",
        "profiled": False,
        "paired_samples": paired_samples if paired_samples is not None else [[20.0, 22.0]],
        **overrides,
    }
    if warning_signatures is not None:
        doc["warning_signatures"] = warning_signatures
    return doc


def _admit(*shots: dict, **extra) -> dict:
    return {
        **_BASE_CONTRACT,
        "authenticated_receipts": {s["op_id"]: canonical_sha256(s) for s in shots},
        **extra,
    }


def test_stagnation_tracks_recent_misses_warnings_and_search_only_without_mutating_advisory_key():
    m1 = _shot(1, paired_samples=[[20.0, 21.0]], warning_signatures=["fallback_b", "fallback_a"])
    s_only = _shot(2, paired_samples=[[20.0, 25.0]])
    s_unconfirmed = _shot(20, paired_samples=[[20.0, 25.0]], cleanup_confirmed=False)
    m3 = _shot(3, paired_samples=[[20.0, 22.0]], warning_signatures=["fallback_a", "fallback_b", "fallback_a"])
    m4 = _shot(4, paired_samples=[[20.0, 23.0]], warning_signatures=["different_warn"])
    win = _shot(5, paired_samples=[[20.0, 17.0]])

    roles = {m1["op_id"]: "comparable", s_only["op_id"]: "search_only", s_unconfirmed["op_id"]: "search_only",
             m3["op_id"]: "comparable", m4["op_id"]: "comparable", win["op_id"]: "comparable"}
    admission = _admit(m1, s_only, s_unconfirmed, m3, m4, win)

    stats2 = custody.evaluate_measurement_stagnation([m1, s_only, s_unconfirmed, m3], admitted_contract=admission, role_by_op=roles)
    assert stats2["comparable_non_improvements"] == 2
    assert stats2["non_advancing_search_only_shots"] == 1
    assert stats2["recent_misses"] == ["r1/m1", "r1/m3"]
    assert stats2["same_nonempty_warnings"] is True
    advisory = stats2["stagnation_advisory"]
    assert advisory is not None and advisory["triggering_receipt_sha256"] == canonical_sha256(m3)

    # Third miss rolls recent_misses and clears same_nonempty_warnings, while keeping durable advisory unchanged.
    stats3 = custody.evaluate_measurement_stagnation([m1, s_only, m3, m4], admitted_contract=admission, role_by_op=roles)
    assert stats3["comparable_non_improvements"] == 3
    assert stats3["recent_misses"] == ["r1/m3", "r1/m4"]
    assert stats3["same_nonempty_warnings"] is False
    assert stats3["stagnation_advisory"] == advisory

    # Empty warning signatures never trigger same_nonempty_warnings.
    e1 = _shot(11, paired_samples=[[20.0, 21.0]], warning_signatures=[])
    e2 = _shot(12, paired_samples=[[20.0, 22.0]], warning_signatures=[])
    empty_stats = custody.evaluate_measurement_stagnation([e1, e2], admitted_contract=_admit(e1, e2))
    assert empty_stats["recent_misses"] == ["r1/m11", "r1/m12"]
    assert empty_stats["same_nonempty_warnings"] is False

    # Verified gain resets recent_misses, warnings, search_only counter, and advisory.
    after_win = custody.evaluate_measurement_stagnation([m1, s_only, m3, win], admitted_contract=admission, role_by_op=roles)
    assert after_win["comparable_non_improvements"] == 0
    assert after_win["non_advancing_search_only_shots"] == 0
    assert after_win["recent_misses"] == []
    assert after_win["same_nonempty_warnings"] is False
    assert after_win["stagnation_advisory"] is None


def test_trial_opening_projects_compact_factual_stagnation_advisory():
    grant = {
        "shot_limit": 6,
        "configurations": {"matched": {"batch": 1}},
        "amendable_rules": {},
        "direction": "at_most",
    }
    cohort_id = "f" * 64
    key = "e" * 64
    run = {
        "shots_spent": 2,
        "admission": {"measurement_contract": grant},
        "stagnation_advisory": {
            "cohort_id": cohort_id,
            "triggering_receipt_sha256": "d" * 64,
            "key": key,
            "advisory_only": True,
            "recommended_action": "ergora-training-optimization-fork",
        },
        "measurement_cohort": {
            "cohort_id": cohort_id,
            "comparable_non_improvements": 2,
            "oom_streak": 1,
            "numerical_rejection_streak": 0,
            "recent_misses": ["r1/m1", "r1/m3"],
            "same_nonempty_warnings": True,
        },
    }
    opening = _rounds.trial_opening(run)
    proj = opening["stagnation_advisory"]
    assert proj == {
        "key": key,
        "advisory_only": True,
        "recommended_action": "ergora-training-optimization-fork",
        "comparable_non_improvements": 2,
        "oom_streak": 1,
        "numerical_rejection_streak": 0,
        "direction": "at_most",
        "recent_misses": ["r1/m1", "r1/m3"],
        "same_nonempty_warnings": True,
    }
    assert "cohort_id" not in proj and "triggering_receipt_sha256" not in proj

    # Empty recent_misses is omitted rather than emitting a contradictory empty list.
    run["measurement_cohort"]["recent_misses"] = []
    run["measurement_cohort"]["same_nonempty_warnings"] = False
    proj_no_misses = _rounds.trial_opening(run)["stagnation_advisory"]
    assert "recent_misses" not in proj_no_misses and "same_nonempty_warnings" not in proj_no_misses

    # Mismatched or missing measurement_cohort fails closed to None (never leaks stale raw advisory).
    run["measurement_cohort"]["cohort_id"] = "0" * 64
    assert _rounds.trial_opening(run)["stagnation_advisory"] is None
    del run["measurement_cohort"]
    assert _rounds.trial_opening(run)["stagnation_advisory"] is None


@pytest.mark.parametrize("direction,better_score,worse_score", [
    ("at_most", 101.0, 120.0),
    ("at_least", 220.0, 180.0),
])
def test_memory_headroom_anchor_retains_candidate_ref_across_incumbent_advance_and_breaks_ties(
    direction, better_score, worse_score,
):
    contract_sha = "a" * 64
    h0 = "0" * 40
    h1 = "1" * 40
    h_old_super_win = "4" * 40
    s_worse = "2" * 40
    s_better = "3" * 40
    rows = [
        {
            "op_id": "op0",
            "measurement_ref": "m0" * 32,
            "candidate_commit": h_old_super_win,
            "candidate_ref": "refs/ergora/trials/run/r1/m0",
            "comparator_commit": h0,
            "configuration_ref": "matched",
            "contract_sha256": contract_sha,
            "status": "measured",
            "score": 10.0 if direction == "at_most" else 900.0,
            "comparator_score": 100.0,
            "delta_score": -90.0 if direction == "at_most" else 800.0,
            "peak_hbm_gib": 48.0,
            "verified_gain": True,
        },
        {
            "op_id": "op1",
            "measurement_ref": "m1" * 32,
            "candidate_commit": s_worse,
            "candidate_ref": "refs/ergora/trials/run/r1/m1",
            "comparator_commit": h0,
            "configuration_ref": "matched",
            "contract_sha256": contract_sha,
            "status": "measured",
            "score": worse_score,
            "comparator_score": 100.0,
            "delta_score": worse_score - 100.0,
            "peak_hbm_gib": 12.0,
            "verified_gain": False,
        },
        {
            "op_id": "op2",
            "measurement_ref": "m2" * 32,
            "candidate_commit": s_better,
            "candidate_ref": "refs/ergora/trials/run/r1/m2",
            "comparator_commit": h0,
            "configuration_ref": "matched",
            "contract_sha256": contract_sha,
            "status": "measured",
            "score": better_score,
            "comparator_score": 100.0,
            "delta_score": better_score - 100.0,
            "peak_hbm_gib": 12.0,
            "verified_gain": False,
        },
        {
            "op_id": "op3",
            "measurement_ref": "m3" * 32,
            "candidate_commit": h1,
            "candidate_ref": "refs/ergora/trials/run/r1/m3",
            "comparator_commit": h0,
            "configuration_ref": "matched",
            "contract_sha256": contract_sha,
            "status": "measured",
            "score": 80.0 if direction == "at_most" else 300.0,
            "comparator_score": 100.0,
            "delta_score": -20.0 if direction == "at_most" else 200.0,
            "peak_hbm_gib": 36.0,
            "verified_gain": True,
        },
    ]
    run = {
        "round": 2,
        "admission": {"measurement_contract": {"direction": direction}},
        "round_history": [{"round": 1, "trial_measurements": rows}],
        "trial_measurements": [],
    }
    opening = {"count": 4, "contract_sha256": contract_sha}

    # On Round 2 after incumbent advanced to h1, s_better (12 GiB, better primary score) is STILL retained!
    inv = _measurement_history.inventory(run, 2, opening, h1)
    anchor = inv["reference_anchors"]["memory_headroom_anchor"]
    assert anchor == {
        "candidate_commit": s_better,
        "candidate_ref": "refs/ergora/trials/run/r1/m2",
        "measurement_ref": "m2" * 32,
        "peak_hbm_gib": 12.0,
        "comparator_commit": h0,
        "comparator_matches_head": False,
    }
    # best_verified_head remains strictly scoped to comparator_commit == h1 (ignores h_old_super_win from h0).
    assert inv["reference_anchors"]["best_verified_head"] == h1


def test_patch_history_detects_trial_settlement_constraints_and_inplace_narrow_churn():
    # 1. Trial optimization loop: 2 consecutive discarded rounds editing same 2 files with +N/-N (net zero).
    def _trial_round(num: int, paths: list[str], *, disp: str = "discard_to_incumbent",
                     stat: str = "solver.py | 4 ++--", constraints: list | None = None) -> dict:
        return {
            "round": num,
            "node_states": {
                _WRITER: {
                    "completed_round": num,
                    "workspace_receipt": {"round": num, "round_diff_stat": stat, "diff_paths": paths},
                },
                _REVIEW: {"completed_round": num, "verdict": "request-changes", "response_excerpt": "No speedup"},
            },
            "settlement": {
                "round": num,
                "candidate_disposition": disp,
                "verdict": "request-changes" if disp != "advance_incumbent" else "approve",
                "falsified_constraints": constraints or [],
            },
        }

    h_churn = [_trial_round(1, ["solver.py"]), _trial_round(2, ["solver.py", "helper.py"])]
    notice = patch_history_notice(h_churn, _WRITER, 3)
    assert notice == 'Patch history — narrow-file churn across rounds 1-2 without advance on "helper.py", "solver.py".'

    # Disjoint single-file pivots across rounds have zero repeated files and must NOT fire narrow-file churn.
    h_disjoint = [_trial_round(1, ["data_loader.py"]), _trial_round(2, ["attention_kernel.py"])]
    assert patch_history_notice(h_disjoint, _WRITER, 3) is None
    h_disjoint_3 = [
        _trial_round(1, ["data_loader.py"]),
        _trial_round(2, ["attention_kernel.py"]),
        _trial_round(3, ["optimizer.py"]),
    ]
    assert patch_history_notice(h_disjoint_3, _WRITER, 4) is None

    # Advancing incumbent breaks the churn streak.
    h_adv = [_trial_round(1, ["solver.py"], disp="advance_incumbent"), _trial_round(2, ["solver.py"])]
    assert patch_history_notice(h_adv, _WRITER, 3) is None

    # Settlement falsified_constraints is read for net-growth feedback citations in trial loops.
    h_fc = [
        _trial_round(1, ["solver.py"], stat="solver.py | 4 +++-", constraints=["solver.py exceeded noise"]),
        _trial_round(2, ["solver.py"], stat="solver.py | 4 +++-", constraints=[{"observation": "solver.py still stalled"}]),
    ]
    fc_notice = patch_history_notice(h_fc, _WRITER, 3)
    assert fc_notice and '"solver.py" (rounds 1-2, +6/-2)' in fc_notice

    # 2. Workspace-loop (no settlement): 2 net-zero rounds do NOT fire; 3 consecutive narrow rounds DO fire.
    def _ws_round(num: int, paths: list[str]) -> dict:
        return {
            "round": num,
            "node_states": {
                _WRITER: {
                    "completed_round": num,
                    "workspace_receipt": {"round": num, "round_diff_stat": "app.py | 4 ++--", "diff_paths": paths},
                },
                _REVIEW: {"completed_round": num, "verdict": "request-changes", "response_excerpt": "still failing"},
            },
        }

    assert patch_history_notice([_ws_round(1, ["app.py"]), _ws_round(2, ["app.py"])], _WRITER, 3) is None
    ws_notice = patch_history_notice([_ws_round(1, ["app.py"]), _ws_round(2, ["app.py"]), _ws_round(3, ["app.py"])], _WRITER, 4)
    assert ws_notice == 'Patch history — narrow-file churn across rounds 1-3 without advance on "app.py".'


def test_index_entry_and_inventory_preserve_near_miss_and_profile_telemetry():
    contract_sha = _BASE_CONTRACT["contract_sha256"]
    h0 = _BASE_CONTRACT["comparator_commit"]
    c_fast_rej = "1" * 40
    c_slow_rej = "2" * 40
    c_low_hbm_oom = "3" * 40
    c_screen = "4" * 40

    prof = {
        "bottleneck_class": "compute_bound",
        "top_kernels": ["fused_gemm (55%)"],
        "gpu_busy_pct": 94.0,
        "sol_compute_pct": 81.0,
    }
    failed_cmp = {"subject": "parity", "absolute_error": 0.015, "other_checks_passed": True}

    def _build_entry(ordinal: int, candidate: str, *, status: str, role: str = "comparable", **overrides) -> dict:
        shot = _shot(ordinal, candidate=candidate, status=status, **overrides)
        contract = {
            **shot,
            "configuration_ref": "screen" if role == "search_only" else "matched",
            "purpose": "trial",
            "measurement_role": role,
            "authenticated_receipts": {shot["op_id"]: canonical_sha256(shot)},
        }
        pending = {
            "op_id": shot["op_id"],
            "attempt_id": f"{ordinal:032x}",
            "contract_ref": "c" * 64,
            "request_sha256": shot["request_sha256"],
            "provider": "pinned_local_verifier",
        }
        return _measurement_history.index_entry(
            contract, pending, shot, contract, "a" * 64, "b" * 64,
        )

    # Fast numerical_rejected near-miss (beats baseline 100ms -> 82ms, plus profiler summary & failed_comparison).
    row_fast_rej = _build_entry(
        1, c_fast_rej, status="numerical_rejected",
        paired_samples=[[100.0, 82.0], [100.0, 82.0]],
        peak_hbm_gib=44.0,
        failed_comparison=failed_cmp,
        profile_summary=prof,
    )
    assert row_fast_rej["verified_gain"] is None
    assert not row_fast_rej.keys() & {"score", "comparator_score", "delta_score"}
    assert row_fast_rej["raw_score"] == 82.0 and row_fast_rej["raw_comparator_score"] == 100.0
    assert row_fast_rej["failed_comparison"] == failed_cmp
    assert row_fast_rej["profile_summary"] == prof
    assert row_fast_rej["candidate_ref"].endswith("/r1/m1")

    # Slower numerical_rejected (worse than baseline, higher HBM) must NOT appear in repairable_near_miss.
    row_slow_rej = _build_entry(
        2, c_slow_rej, status="numerical_rejected",
        paired_samples=[[100.0, 125.0], [100.0, 125.0]],
        peak_hbm_gib=78.0,
        failed_comparison=failed_cmp,
    )
    # Search-only screen preserves raw_score without entering repairable_near_miss.
    row_screen = _build_entry(
        3, c_screen, status="measured", role="search_only",
        paired_samples=[[100.0, 75.0]], peak_hbm_gib=30.0,
    )
    assert row_screen["verified_gain"] is None and row_screen["raw_score"] == 75.0

    # Incumbent baseline measured shot establishing incumbent HBM=60 GiB, plus an OOM with lower peak HBM (40 GiB).
    row_inc = _build_entry(4, h0, status="measured", paired_samples=[[100.0, 100.0]], peak_hbm_gib=60.0)
    # For incumbent peak_hbm_gib anchor, include a comparable shot whose candidate_commit == h0 via earlier advance.
    row_inc_comp = {**row_inc, "verified_gain": True, "score": 100.0, "comparator_score": 105.0, "delta_score": -5.0}
    row_low_hbm_oom = _build_entry(
        5, c_low_hbm_oom, status="oom", paired_samples=None, peak_hbm_gib=40.0,
    )
    row_low_hbm_oom.pop("raw_score", None)
    row_low_hbm_oom.pop("raw_comparator_score", None)

    run = {
        "round": 2,
        "admission": {
            "measurement_contract": {
                "direction": "at_most",
                "measurement_roles": {"matched": "comparable", "screen": "search_only"},
            },
        },
        "round_history": [{"round": 1, "trial_measurements": [row_fast_rej, row_slow_rej, row_screen, row_inc_comp, row_low_hbm_oom]}],
        "trial_measurements": [],
    }
    inv = _measurement_history.inventory(run, 2, {"count": 5, "contract_sha256": contract_sha}, h0)
    near_misses = inv["repairable_near_miss"]
    assert len(near_misses) == 2
    assert near_misses[0]["candidate_commit"] == c_fast_rej
    assert near_misses[0]["candidate_ref"].endswith("/r1/m1")
    assert near_misses[0]["raw_score"] == 82.0
    assert near_misses[0]["peak_hbm_gib"] == 44.0
    assert near_misses[0]["failed_comparison"] == failed_cmp
    assert near_misses[1]["candidate_commit"] == c_low_hbm_oom
    assert near_misses[1]["peak_hbm_gib"] == 40.0
    # Ledger trial_measurements also exposes profile_summary, raw_score, candidate_ref, failed_comparison.
    tm0 = inv["trial_measurements"][0]
    assert tm0["profile_summary"] == prof and tm0["raw_score"] == 82.0 and tm0["failed_comparison"] == failed_cmp
    assert tm0["candidate_ref"].endswith("/r1/m1")


def test_index_entry_attaches_ci_summary_when_paired_ci_computed():
    shot = _shot(1, candidate="9" * 40, status="measured", paired_samples=[[100.0, 90.0]] * 6)
    contract = {
        **shot,
        "configuration_ref": "matched",
        "purpose": "milestone",
        "require_paired_ci": True,
        "min_relative_improvement": 0.05,
        "authenticated_receipts": {shot["op_id"]: canonical_sha256(shot)},
    }
    pending = {
        "op_id": shot["op_id"],
        "attempt_id": "1" * 32,
        "contract_ref": "c" * 64,
        "request_sha256": shot["request_sha256"],
        "provider": "pinned_local_verifier",
    }
    row = _measurement_history.index_entry(contract, pending, shot, contract, "a" * 64, "b" * 64)
    assert row["verified_gain"] is True
    assert row["ci_summary"]["status"] == "ok"
    assert row["ci_summary"]["enforced"] is True
    assert row["ci_summary"]["cleared"] is True
    assert row["ci_summary"]["pair_count"] == 6
