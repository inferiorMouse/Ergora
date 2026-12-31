"""One logical sprint can produce several immutable shots before blind review."""

import itertools
import json
from typing import TypedDict

import pytest
from fixtures.autopilot_support import seed_run

from ergora.autopilot.policy import trial_custody as custody
from ergora.autopilot.state import external_ops
from ergora.identity import canonical_json_bytes, canonical_sha256
from ergora.runtime.jobs import JobHandle
from ergora.storage import blobs
from ergora.storage.state import State

_RUN = "a" * 32
_REQUEST = {"candidate_commit": "c" * 40, "configuration_ref": "workloads/train.yaml", "purpose": "trial"}
_CONTRACT = {
    "run_id": _RUN, "candidate_commit": _REQUEST["candidate_commit"], "comparator_commit": "b" * 40,
    "contract_sha256": "1" * 64, "workload_digest": "2" * 64, "evaluator_digest": "3" * 64,
    "hardware_class": "H100-SXM", "scoring_window_digest": "4" * 64, "comparison_policy_digest": "5" * 64,
    "metric": "latency", "unit": "ms", "direction": "at_most",
}


def _shot(ordinal=1, *, number=1, candidate=_REQUEST["candidate_commit"], status="measured", **changes):
    intent = custody.validate_measure_request({**_REQUEST, "candidate_commit": candidate},
                                              configuration_sha256="f" * 64, run_id=_RUN, round=number, ordinal=ordinal)
    result = {**_CONTRACT, "candidate_commit": candidate, "round": number, "ordinal": ordinal,
              "op_id": intent["operation_key"], "candidate_ref": intent["candidate_ref"],
              "request_sha256": intent["request_sha256"], "package_sha256": "6" * 64,
              "producer_kind": "host_collector_verified", "status": status, "peak_hbm_gib": 74.2,
              "quality_passed": status == "measured", "cleanup_confirmed": True, "warning_signatures": []}
    if status == "measured":
        result.update(paired_samples=[[20, 18], [21, 19]], profiled=False)
    return {**result, **changes}


def _admission(*shots, **pins):
    bindings = {s["op_id"]: canonical_sha256(s) for s in shots}
    reserved = {key: shots[-1].get(key) for key in ("op_id", "request_sha256", "package_sha256", "producer_kind")} if shots else {}
    return {**_CONTRACT, "authenticated_receipts": bindings, "operation_key": reserved.get("op_id"), **reserved, **pins}


def _challenge(*refs, **changes):
    return {"assumption_challenge": {"subject": "parity_tolerance", "contract_sha256": _CONTRACT["contract_sha256"],
                                     "claim": "Two byte-identical controls disagree.", "evidence_refs": list(refs),
                                     "requested_change": "Regrade against a calibrated tolerance.", **changes}}


_RULE = {"kind": "parity_tolerance", "tolerance": 0.01, "replacement": 0.03}


def _rejected(ordinal=1, **changes):
    return _shot(ordinal, **{"status": "numerical_rejected", "failed_comparison": {
        "subject": "parity_tolerance", "absolute_error": 0.02, "other_checks_passed": True,
    }, "controls": [{"subject": "parity_tolerance", "left_sha256": digest * 64, "right_sha256": digest * 64,
                     "absolute_error": 0.015} for digest in ("a", "b")], **changes})


class _ChallengeInputs(TypedDict):
    observed: dict
    admitted_contract: dict


def _challenger(shot) -> tuple[dict, _ChallengeInputs]:
    contract = _admission(shot, candidate_commit=shot["candidate_commit"], amendable_rules={"parity_tolerance": _RULE})
    refs = list(custody.contradictory_controls(shot, contract))
    response = {**_challenge(*refs), "salvageable_candidate": {"measurement_ref": canonical_sha256(shot)}}
    return response, {"observed": shot, "admitted_contract": contract}


def test_three_shot_sprint_seals_oom_holds_rejected_candidate_then_finds_winner(tmp_path):
    state = State(tmp_path / "home")
    shots = [_shot(1, candidate="1" * 40, status="oom", warning_signatures=["OutOfMemoryError"]),
             _rejected(2, candidate="2" * 40), _shot(3)]
    saved = []
    for ordinal, shot in enumerate(shots, 1):
        assert shot["candidate_ref"] == f"refs/ergora/trials/{_RUN}/r1/m{ordinal}"
        digest = blobs.put_blob(state, canonical_json_bytes(shot), "application/json")
        assert custody.canonical_receipt_digest(shot) == digest
        saved.append(json.loads(blobs.get_blob(state, digest)))
    assert saved == shots
    admission = _admission(*saved)
    first_only = custody.evaluate_measurement_stagnation(saved[:1], admitted_contract=admission)
    assert first_only["oom_streak"] == 1 and first_only["stagnation_advisory"] is None
    rejected = custody.evaluate_measurement_stagnation(saved[:2], admitted_contract=admission)
    assert rejected["numerical_rejection_streak"] == 1
    assert rejected["stagnation_advisory"] is not None
    assert rejected["stagnation_advisory"]["recommended_action"] == "ergora-training-optimization-fork"
    assert rejected["stagnation_advisory"]["triggering_receipt_sha256"] == canonical_sha256(saved[1])
    ref = custody.canonical_receipt_digest(saved[1])
    response, params = _challenger(saved[1])
    card = custody.build_challenge_decision_card(response, **params)
    assert card and card["kind"] == "assumption_challenge"
    assert card["salvageable_candidate"] == {"measurement_ref": ref}
    assert "candidate_disposition" not in card
    assert [custody.is_promotion_eligible_measurement(s, admitted_contract={**admission, "candidate_commit": s["candidate_commit"]})
            for s in saved] == [False, False, True]
    after_win = custody.evaluate_measurement_stagnation(saved, admitted_contract=admission)
    assert after_win["numerical_rejection_streak"] == 0 and after_win["stagnation_advisory"] is None


def test_request_replay_uses_original_operation_and_conflicts_before_a_second_send(tmp_path):
    state = State(tmp_path / "home")
    seed_run(state.root / "autopilot" / "runs" / _RUN)
    sent = []

    def submit(key):
        sent.append(key)
        return JobHandle("local", "b" * 32, "train", "original")

    def send(payload):
        intent = custody.validate_measure_request(payload, configuration_sha256="f" * 64, run_id=_RUN, round=2, ordinal=3)
        assert intent["request_sha256"] == canonical_sha256({**payload, "configuration_sha256": "f" * 64})
        return external_ops.job_submit(state, run_id=_RUN, leaf_path="root/execute", attempt_id="b" * 32,
                                       operation_key=intent["operation_key"], request_digest=intent["request_sha256"],
                                       provider="local", fencing_epoch=1, submit=submit)

    first = send(_REQUEST)
    assert send(dict(reversed(_REQUEST.items())))["op_id"] == first["op_id"]
    for change in ({"purpose": "milestone"}, {"configuration_ref": "other"}, {"candidate_commit": "d" * 40}):
        with pytest.raises(ValueError, match="different request digest"):
            send({**_REQUEST, **change})
    assert sent == [f"measurement:{_RUN}:2:3"]


@pytest.mark.parametrize("change", [{"candidate_commit": "main"}, {"configuration_ref": "  "}, {"purpose": "approve"},
                                    {"configuration_ref": "x\nx"}, {"operation_key": "writer-selected"}])
def test_writer_cannot_choose_slot_or_submit_unpinned_candidate(change):
    with pytest.raises(ValueError, match="measure_request"):
        custody.validate_measure_request({**_REQUEST, **change}, configuration_sha256="f" * 64, run_id=_RUN, round=1, ordinal=1)


@pytest.mark.parametrize("change", [{"run_id": "../run"}, {"round": 0}, {"round": True}, {"ordinal": 1.0}, {"ordinal": -1}])
def test_invalid_host_slot(change):
    with pytest.raises(ValueError, match="run ID|round and ordinal"):
        custody.validate_measure_request(_REQUEST, configuration_sha256="f" * 64, **{"run_id": _RUN, "round": 1, "ordinal": 1, **change})


def test_receipt_digest_detaches_nested_values_and_rejects_tampering():
    original = _shot(warning_signatures=["fallback"])
    sealed = custody.validate_measurement_receipt(original)
    digest = custody.canonical_receipt_digest(dict(reversed(original.items())))
    original["paired_samples"][0][1] = 1
    original["warning_signatures"].clear()
    assert sealed["paired_samples"] == [[20, 18], [21, 19]] and sealed["warning_signatures"] == ["fallback"]
    assert digest == canonical_sha256(sealed) != custody.canonical_receipt_digest(original)
    assert not custody.is_promotion_eligible_measurement(original, admitted_contract=_admission(sealed))


@pytest.mark.parametrize(("field", "bad"), [
    ("op_id", "different"), ("candidate_ref", f"refs/ergora/trials/{_RUN}/r1/m2"), ("candidate_commit", "HEAD"),
    ("comparator_commit", "b" * 39), ("request_sha256", "bad"), ("package_sha256", "F" * 64),
    ("contract_sha256", ""), ("workload_digest", None), ("hardware_class", ""), ("status", "running"),
    ("scoring_window_digest", 123), ("producer_kind", "writer"), ("warning_signatures", "one"),
    ("peak_hbm_gib", float("inf")), ("cleanup_confirmed", 1), ("quality_passed", 1),
    ("metric", "not a metric"), ("unit", "a" * 65),
    ("direction", "wrong"), ("paired_samples", [[10, True]]), ("paired_samples", [[float("nan"), 3]]),
    ("paired_samples", [[0, 1]]), ("paired_samples", [[1]]), ("paired_samples", []), ("measured_gain", True),
])
def test_malformed_terminal_cannot_be_sealed_or_promoted(field, bad):
    shot = _shot(**{field: bad})
    with pytest.raises(ValueError, match="measurement|Measurement|paired_samples"):
        custody.canonical_receipt_digest(shot)
    assert not custody.is_promotion_eligible_measurement(shot, admitted_contract=_CONTRACT)


@pytest.mark.parametrize("producer", ["unverified_observation", "reviewer", "independent_reviewer", "reviewer_measurement"])
def test_reviewer_or_unverified_origin_cannot_authorize_promotion_even_with_a_digest(producer):
    shot = _shot(producer_kind=producer)
    assert not custody.is_promotion_eligible_measurement(shot, admitted_contract=_admission(shot))


@pytest.mark.parametrize("producer", ["pinned_local_verifier", "host_collector_verified"])
def test_gain_needs_an_authenticated_exact_receipt_and_is_recomputed_from_pairs(producer):
    shot = _shot(producer_kind=producer, direction="at_least", paired_samples=[[1, 2], [3, 2.5]])
    contract = _admission(shot, direction="at_least")
    assert custody.is_promotion_eligible_measurement(shot, admitted_contract=contract)
    assert not custody.is_promotion_eligible_measurement(shot, admitted_contract={**contract, "authenticated_receipts": {}})
    unsigned = _shot(producer_kind=producer)
    assert not custody.is_promotion_eligible_measurement(unsigned, admitted_contract=_CONTRACT)


@pytest.mark.parametrize("field", [*_CONTRACT, "request_sha256", "package_sha256", "op_id", "producer_kind"])
def test_every_frozen_identity_or_scoring_mismatch_blocks_gain(field):
    shot = _shot()
    assert not custody.is_promotion_eligible_measurement(shot, admitted_contract=_admission(shot, **{field: "f" * 64}))


@pytest.mark.parametrize("field", ["op_id", "operation_key", "request_sha256", "package_sha256", "producer_kind"])
def test_missing_shot_pin_never_authenticates_a_receipt(field):
    win = _shot()
    contract = _admission(win)
    del contract[field]
    assert not custody.is_promotion_eligible_measurement(win, admitted_contract=contract)


def test_earlier_gain_on_the_same_commit_cannot_satisfy_a_later_shot():
    win = _shot()
    loss = _shot(2, number=2, paired_samples=[[18, 21]])
    pins = {field: loss[field] for field in ("round", "ordinal", "candidate_ref")}
    contract = _admission(win, loss, **pins)
    assert not custody.is_promotion_eligible_measurement(win, admitted_contract=contract)
    assert not custody.is_promotion_eligible_measurement(loss, admitted_contract=contract)
    for field, value in (*pins.items(), ("round", True), ("ordinal", 1.0)):
        assert not custody.is_promotion_eligible_measurement(win, admitted_contract=_admission(win, **{field: value}))
    request = custody.validate_measure_request(_REQUEST, configuration_sha256="f" * 64, run_id=_RUN, round=2, ordinal=2)
    assert win["request_sha256"] == loss["request_sha256"] == request["request_sha256"]
    selected = _admission(win, loss, operation_key=request["operation_key"], request_sha256=request["request_sha256"])
    assert not custody.is_promotion_eligible_measurement(win, admitted_contract=selected)
    assert custody.is_promotion_eligible_measurement(win, admitted_contract={**selected, "operation_key": win["op_id"], "op_id": win["op_id"]})


@pytest.mark.parametrize("change", [
    {"status": "oom"}, {"status": "numerical_rejected"}, {"status": "infra_failed"}, {"status": "timed_out"},
    {"status": "incomplete"}, {"quality_passed": False}, {"cleanup_confirmed": False}, {"profiled": True},
    {"paired_samples": [[21, 21]]}, {"paired_samples": [[20, 21]]},
])
def test_only_complete_verified_improvement_is_eligible(change):
    shot = {**_shot(), **change}
    assert not custody.is_promotion_eligible_measurement(shot, admitted_contract=_admission(shot))


@pytest.mark.parametrize("missing", ["metric", "unit", "direction", "paired_samples", "profiled", "quality_passed",
                                      "cleanup_confirmed"])
def test_missing_proof_cannot_be_inferred_from_a_success_status(missing):
    shot = _shot()
    del shot[missing]
    contract = _admission(shot)
    assert not custody.is_promotion_eligible_measurement(shot, admitted_contract=contract)
    exclusions = custody.measurement_exclusions(shot, admitted_contract=contract)
    assert exclusions["evidence_incomplete"] and bool(exclusions.get("needs_reconciliation")) == (missing == "cleanup_confirmed")
    replay = custody.evaluate_measurement_stagnation([shot], admitted_contract=contract)
    assert replay["comparable_non_improvements"] == 0


def test_cohort_replay_separates_scientific_streaks_and_deduplicates_operations():
    first = _shot(1, candidate="d" * 40, paired_samples=[[20, 20]])
    second = _shot(2, paired_samples=[[20, 22]])
    wall = [_shot(i, status="oom") for i in (3, 4)]
    rejected = [_shot(i, status="numerical_rejected") for i in (5, 6)]
    failures = [_shot(i, status=status) for i, status in enumerate(("infra_failed", "timed_out", "incomplete"), 7)]
    winner = _shot(1, number=2)
    admission = _admission(first, second, *wall, *rejected, *failures, winner)
    replay = [first, first, second, *wall, *failures]
    stats = custody.evaluate_measurement_stagnation(replay, admitted_contract=admission)
    assert stats["comparable_non_improvements"] == 2 and stats["oom_streak"] == 2
    assert stats["numerical_rejection_streak"] == 0 and stats["excluded_infra_count"] == 3
    advisory = stats["stagnation_advisory"]
    assert advisory["advisory_only"] and advisory["recommended_action"] == "ergora-training-optimization-fork"
    assert advisory["triggering_receipt_sha256"] == canonical_sha256(second)
    assert advisory["key"] == canonical_sha256([stats["cohort_id"], canonical_sha256(second)])
    assert custody.evaluate_measurement_stagnation([first, second], admitted_contract=admission)["stagnation_advisory"] == advisory
    third = _shot(10, paired_samples=[[20, 24]])
    stats = custody.evaluate_measurement_stagnation([first, second, third], admitted_contract=_admission(first, second, third))
    assert stats["comparable_non_improvements"] == 3 and stats["stagnation_advisory"] == advisory
    # replay has 4 non-advancing comparable shots (2 misses + 2 OOMs): threshold=3 triggers on wall[0], threshold=5 stays None.
    assert custody.evaluate_measurement_stagnation(replay, admitted_contract=admission, threshold=3)["stagnation_advisory"]["triggering_receipt_sha256"] == canonical_sha256(wall[0])
    assert custody.evaluate_measurement_stagnation(replay, admitted_contract=admission, threshold=5)["stagnation_advisory"] is None
    stats = custody.evaluate_measurement_stagnation([*replay, *rejected], admitted_contract=admission)
    assert stats["oom_streak"] == 0 and stats["numerical_rejection_streak"] == 2
    stats = custody.evaluate_measurement_stagnation([*replay, winner], admitted_contract=admission)
    assert stats["comparable_non_improvements"] == 0 and stats["stagnation_advisory"] is None
    with pytest.raises(ValueError, match="Conflicting terminal"):
        custody.evaluate_measurement_stagnation([first, {**first, "status": "oom"}], admitted_contract=admission)
    with pytest.raises(ValueError, match="threshold"):
        custody.evaluate_measurement_stagnation([], admitted_contract=admission, threshold=False)


@pytest.mark.parametrize("field", ["comparator_commit", "workload_digest", "evaluator_digest", "comparison_policy_digest",
                                   "hardware_class", "scoring_window_digest"])
def test_returning_to_a_prior_cohort_does_not_revive_its_streak(field):
    first = _shot(1, paired_samples=[[20, 20]])
    change = {**_shot(2), field: "f" * 64}
    last = _shot(3, paired_samples=[[20, 23]])
    stats = custody.evaluate_measurement_stagnation([first, change, last], admitted_contract=_admission(first, change, last))
    assert stats["comparable_non_improvements"] == 1 and stats["stagnation_advisory"] is None


def test_unverified_or_incomplete_measurement_is_neither_a_gain_nor_a_regression():
    bad = [_shot(1, producer_kind="unverified_observation"), _shot(2, cleanup_confirmed=False),
           _shot(3, quality_passed=False), _shot(4, profiled=True), _shot(5, candidate=_CONTRACT["comparator_commit"])]
    unknown = _shot(6)
    no_pairs = _shot(7)
    del no_pairs["paired_samples"]
    bad.append(no_pairs)
    stats = custody.evaluate_measurement_stagnation([*bad, unknown], admitted_contract=_admission(*bad))
    assert stats["comparable_non_improvements"] == 0 and stats["stagnation_advisory"] is None


def test_challenge_dedup_uses_only_authenticated_canonical_controls_and_one_hold_per_sprint():
    response, params = _challenger(_rejected())
    refs = response["assumption_challenge"]["evidence_refs"]
    first = custody.build_challenge_decision_card(response, **params)
    assert first and first["evidence_refs"] == sorted(refs)
    response.update(_challenge(*reversed(refs), *refs, "unresolved", claim="Null comparison failed."))
    second = custody.build_challenge_decision_card(response, **params)
    assert second and first["dedup_key"] == second["dedup_key"]
    assert first["challenge_sha256"] != second["challenge_sha256"]
    assert custody.build_challenge_decision_card(response, **params, seen_keys=[first["dedup_key"]]) is None
    assert custody.build_challenge_decision_card(response, **params, sprint_challenge_used=True) is None


@pytest.mark.parametrize("reason", ["no_evidence", "no_candidate", "wrong_candidate", "different_contract", "fabricated",
                                    "wrong_role", "unrelated_rule", "unmatched_controls", "passing_control", "safety"])
def test_prose_or_unrelated_evidence_never_holds(reason):
    shot = _rejected()
    if reason == "unmatched_controls":
        for row in shot["controls"]:
            row["right_sha256"] = "f" * 64
    if reason == "passing_control":
        for row in shot["controls"]:
            row["absolute_error"] = 0.005
    if reason == "safety":
        shot["failed_comparison"]["other_checks_passed"] = False
    response, params = _challenger(shot)
    if reason == "no_evidence":
        response.update(_challenge())
    if reason == "no_candidate":
        response.pop("salvageable_candidate")
    if reason == "wrong_candidate":
        response["salvageable_candidate"]["measurement_ref"] = "e" * 64
    if reason == "different_contract":
        response["assumption_challenge"]["contract_sha256"] = "d" * 64
    if reason == "fabricated":
        response.update(_challenge("writer-assertion"))
    if reason == "wrong_role":
        response.update(_challenge(canonical_sha256(shot)))
    if reason == "unrelated_rule":
        response["assumption_challenge"]["subject"] = "other"
        params["admitted_contract"]["amendable_rules"]["other"] = _RULE
    challenge = custody.validate_assumption_challenge(response, **params)
    assert challenge and challenge["advisory_only"]
    assert custody.build_challenge_decision_card(response, **params) is None


@pytest.mark.parametrize("subject", ["nan_inf", "dirty_tree", "commit_mismatch", "oom_safety", "NaN/Inf", "OOM-safety",
                                     "waive identity", "never_check_nonfinite", "skip_physics"])
def test_safety_conditions_are_never_negotiable(subject):
    response, params = _challenger(_rejected())
    response["assumption_challenge"]["subject"] = subject
    with pytest.raises(ValueError, match="admitted amendable comparison"):
        custody.build_challenge_decision_card(response, **params)
    params["admitted_contract"]["amendable_rules"][subject] = {**_RULE, "kind": "safety"}
    with pytest.raises(ValueError, match="admitted amendable comparison"):
        custody.build_challenge_decision_card(response, **params)


@pytest.mark.parametrize("purpose", ["trial", "milestone", ""])
def test_review_bypass_truth_table(purpose):
    head = _CONTRACT["comparator_commit"]
    for admitted, same, held, final, pending, clean in itertools.product((False, True), repeat=6):
        skip = custody.should_skip_milestone_review(
            purpose=purpose, admitted_optimization_sprint=admitted, round_end_head=head if same else _REQUEST["candidate_commit"],
            incumbent_commit=head, has_held_challenge=held, is_final_delivery=final, needs_reconciliation=pending,
            workspace_clean=clean,
        )
        assert skip is (purpose == "trial" and (admitted, same, held, final, pending, clean) == (True, True, False, False, False, True))
    assert not custody.should_skip_milestone_review(
        purpose=purpose, admitted_optimization_sprint=True, round_end_head=None, incumbent_commit=None, has_held_challenge=False,
        is_final_delivery=False, needs_reconciliation=False, workspace_clean=True,
    )


def test_stagnation_triggers_across_oom_numerical_rejected_and_mixed_streaks():
    oom1 = _shot(1, status="oom", warning_signatures=["OutOfMemoryError"])
    oom2 = _shot(2, status="oom", warning_signatures=["OutOfMemoryError"])
    rej1 = _shot(3, status="numerical_rejected", warning_signatures=["max_err=0.05"])
    rej2 = _shot(4, status="numerical_rejected", warning_signatures=["max_err=0.06"])
    miss = _shot(5, paired_samples=[[20, 22]])

    oom_stats = custody.evaluate_measurement_stagnation([oom1, oom2], admitted_contract=_admission(oom1, oom2))
    assert oom_stats["oom_streak"] == 2 and oom_stats["comparable_non_improvements"] == 0
    assert oom_stats["recent_misses"] == ["r1/m1", "r1/m2"]
    assert oom_stats["same_nonempty_warnings"] is True
    assert oom_stats["stagnation_advisory"]["recommended_action"] == "ergora-training-optimization-fork"
    assert oom_stats["stagnation_advisory"]["triggering_receipt_sha256"] == canonical_sha256(oom2)

    rej_stats = custody.evaluate_measurement_stagnation([rej1, rej2], admitted_contract=_admission(rej1, rej2))
    assert rej_stats["numerical_rejection_streak"] == 2
    assert rej_stats["stagnation_advisory"]["triggering_receipt_sha256"] == canonical_sha256(rej2)

    mixed_a = custody.evaluate_measurement_stagnation([oom1, miss], admitted_contract=_admission(oom1, miss))
    assert mixed_a["stagnation_advisory"]["triggering_receipt_sha256"] == canonical_sha256(miss)

    mixed_b = custody.evaluate_measurement_stagnation([miss, oom1], admitted_contract=_admission(miss, oom1))
    assert mixed_b["stagnation_advisory"]["triggering_receipt_sha256"] == canonical_sha256(oom1)


def test_profile_summary_validation_and_detachment():
    summary = {
        "bottleneck_class": "memory_bound",
        "top_kernels": ["flash_attn_bwd (41.2%)", {"name": "rmsnorm_fwd", "pct": 12.5}],
        "gpu_busy_pct": 88.5,
        "host_gap_pct": 11.5,
        "sol_compute_pct": 34.0,
        "sol_mem_pct": 79.2,
    }
    shot = _shot(profile_summary=summary)
    sealed = custody.validate_measurement_receipt(shot)
    assert sealed["profile_summary"] == summary
    summary["top_kernels"].append("mutated")
    summary["top_kernels"][1]["pct"] = 99.0
    assert len(sealed["profile_summary"]["top_kernels"]) == 2
    assert sealed["profile_summary"]["top_kernels"][1]["pct"] == 12.5

    for bad in (
        {},
        {"unknown_key": 1},
        {"gpu_busy_pct": 101.0},
        {"gpu_busy_pct": -1.0},
        {"gpu_busy_pct": True},
        {"sol_mem_pct": float("nan")},
        {"bottleneck_class": "   "},
        {"top_kernels": [f"k{i}" for i in range(9)]},
        {"top_kernels": [{"a": 1, "b": 2, "c": 3, "d": 4, "e": 5}]},
        {"top_kernels": [{"name": "k", "pct": float("inf")}]},
    ):
        with pytest.raises(ValueError, match="profile_summary"):
            custody.validate_measurement_receipt(_shot(profile_summary=bad))


@pytest.mark.parametrize("direction", ["at_most", "at_least"])
def test_comparable_gain_paired_ci_gate_blocks_noisy_phantom_incumbents(direction):
    if direction == "at_most":
        clean_win = [[100.0, 90.0]] * 6       # ratio = 1.111
        small_win = [[100.0, 98.0]] * 6       # ratio = 1.0204
        noisy_win = [[100.0, 90.0]] * 5 + [[100.0, 102.0]]  # mean=92 < 100, lower_ratio=0.9804 <= 1.0
        five_pairs = [[100.0, 85.0]] * 5
    else:
        clean_win = [[100.0, 112.0]] * 6      # ratio = 1.12
        small_win = [[100.0, 102.0]] * 6      # ratio = 1.02
        noisy_win = [[100.0, 112.0]] * 5 + [[100.0, 98.0]]  # mean=109.7 > 100, lower_ratio=0.98 <= 1.0
        five_pairs = [[100.0, 120.0]] * 5

    # Default ungated (require_paired_ci=False, min_relative_improvement=0.0): backwards compatible.
    s_noisy = _shot(direction=direction, paired_samples=noisy_win)
    c_default = _admission(s_noisy, direction=direction)
    assert custody.comparable_gain(s_noisy, c_default) is True
    ci_report = custody.paired_ci_summary(s_noisy, c_default)
    assert ci_report is not None and ci_report["enforced"] is False and ci_report["cleared"] is False

    # require_paired_ci=True blocks noisy phantom incumbent and underpowered n=5 shots, while passing clean n=6 win.
    c_ci = _admission(s_noisy, direction=direction, require_paired_ci=True)
    assert custody.comparable_gain(s_noisy, c_ci) is False
    assert custody.is_promotion_eligible_measurement(s_noisy, admitted_contract=c_ci) is False
    ci_blocked = custody.paired_ci_summary(s_noisy, c_ci)
    assert ci_blocked is not None and ci_blocked["enforced"] is True and ci_blocked["cleared"] is False

    s_five = _shot(2, direction=direction, paired_samples=five_pairs)
    c_five = _admission(s_five, direction=direction, require_paired_ci=True)
    assert custody.comparable_gain(s_five, c_five) is False
    ci_five = custody.paired_ci_summary(s_five, c_five)
    assert ci_five is not None and ci_five["status"] == "insufficient_pairs" and ci_five["cleared"] is False

    s_clean = _shot(3, direction=direction, paired_samples=clean_win)
    c_clean = _admission(s_clean, direction=direction, require_paired_ci=True, min_relative_improvement=0.05)
    assert custody.comparable_gain(s_clean, c_clean) is True
    assert custody.is_promotion_eligible_measurement(s_clean, admitted_contract=c_clean) is True
    ci_ok = custody.paired_ci_summary(s_clean, c_clean)
    assert ci_ok is not None and ci_ok["status"] == "ok" and ci_ok["cleared"] is True

    # min_relative_improvement > 0 with n >= 6 enforces CI against 1.0 + min_relative_improvement even if require_paired_ci=False.
    s_small = _shot(4, direction=direction, paired_samples=small_win)
    c_min_rel = _admission(s_small, direction=direction, min_relative_improvement=0.05)
    assert custody.comparable_gain(s_small, c_min_rel) is False
    assert custody.comparable_gain(s_clean, _admission(s_clean, direction=direction, min_relative_improvement=0.05)) is True

    # Contract validation rejects invalid gate fields.
    base_grant = {
        "shot_limit": 3, "configurations": {"matched": {"batch": 1}},
        "workload_digest": "2" * 64, "hardware_class": "H200",
        "scoring_window_digest": "4" * 64, "comparison_policy_digest": "5" * 64,
        "metric": "step_time", "unit": "ms", "direction": direction,
    }
    valid_grant = custody.validate_measurement_contract({
        **base_grant, "min_relative_improvement": 0.02, "require_paired_ci": True,
    })
    assert valid_grant["min_relative_improvement"] == 0.02 and valid_grant["require_paired_ci"] is True
    for bad_cfg in (
        {"min_relative_improvement": -0.01},
        {"min_relative_improvement": float("nan")},
        {"min_relative_improvement": True},
        {"require_paired_ci": 1},
        *([{"min_relative_improvement": 1.0}, {"min_relative_improvement": 1.5}] if direction == "at_most" else []),
    ):
        with pytest.raises(ValueError, match="min_relative_improvement|require_paired_ci"):
            custody.validate_measurement_contract({**base_grant, **bad_cfg})


def test_paired_ci_gate_asymmetric_baseline_relative_bounds_and_monotonic_strengthening():
    from ergora.autopilot.policy import paired

    # P1 #1: direction="at_most" uses exact baseline-relative ratio 1 / (1 - min_rel) = 1 / 0.9 = 1.1111...
    # (100, 90.5) is a 9.5% reduction (ratio 1.105 > 1.10 but < 1.1111...) and MUST FAIL both mean and CI gates.
    for n in (2, 6):
        s_under = _shot(1, direction="at_most", paired_samples=[[100.0, 90.5]] * n)
        s_exact = _shot(2, direction="at_most", paired_samples=[[100.0, 90.0]] * n)
        s_over = _shot(3, direction="at_most", paired_samples=[[100.0, 89.5]] * n)
        assert custody.comparable_gain(s_under, _admission(s_under, direction="at_most", min_relative_improvement=0.10)) is False
        assert custody.comparable_gain(s_exact, _admission(s_exact, direction="at_most", min_relative_improvement=0.10)) is False
        assert custody.comparable_gain(s_over, _admission(s_over, direction="at_most", min_relative_improvement=0.10)) is True

        # direction="at_least" uses 1 + min_rel = 1.10: (100, 109.5) fails, (100, 110.5) passes.
        s_up_under = _shot(4, direction="at_least", paired_samples=[[100.0, 109.5]] * n)
        s_up_over = _shot(5, direction="at_least", paired_samples=[[100.0, 110.5]] * n)
        assert custody.comparable_gain(s_up_under, _admission(s_up_under, direction="at_least", min_relative_improvement=0.10)) is False
        assert custody.comparable_gain(s_up_over, _admission(s_up_over, direction="at_least", min_relative_improvement=0.10)) is True

    # at_most rejects min_relative_improvement >= 1.0 in paired_ci_gate and fails closed in comparable_gain.
    with pytest.raises(ValueError, match="at_most"):
        paired.paired_ci_gate([[100.0, 50.0]] * 6, direction="at_most", min_relative_improvement=1.0)
    s_bad = _shot(6, direction="at_most", paired_samples=[[100.0, 50.0]] * 6)
    assert custody.comparable_gain(s_bad, _admission(s_bad, direction="at_most", min_relative_improvement=1.0)) is None

    # P2 #4: Caller overrides can only strengthen, never weaken an admitted contract.
    noisy_win = [[100.0, 90.0]] * 5 + [[100.0, 102.0]]
    s_noisy = _shot(7, direction="at_most", paired_samples=noisy_win)
    c_strict_ci = _admission(s_noisy, direction="at_most", require_paired_ci=True)
    assert custody.comparable_gain(s_noisy, c_strict_ci, require_paired_ci=False) is False
    ci_still_enforced = custody.paired_ci_summary(s_noisy, c_strict_ci, require_paired_ci=False)
    assert ci_still_enforced is not None and ci_still_enforced["enforced"] is True

    s_9pct = _shot(8, direction="at_most", paired_samples=[[100.0, 91.0]] * 6)
    c_strict_rel = _admission(s_9pct, direction="at_most", min_relative_improvement=0.10)
    assert custody.comparable_gain(s_9pct, c_strict_rel, min_relative_improvement=0.0) is False
    assert custody.comparable_gain(s_9pct, c_strict_rel, min_relative_improvement=0.02) is False
    # Strengthening a loose contract via caller override works monotonically.
    c_loose = _admission(s_9pct, direction="at_most")
    assert custody.comparable_gain(s_9pct, c_loose) is True
    assert custody.comparable_gain(s_9pct, c_loose, min_relative_improvement=0.10) is False
    assert custody.comparable_gain(s_noisy, _admission(s_noisy, direction="at_most"), require_paired_ci=True) is False


def test_milestone_deterministic_non_advancing_skip_truth_table():
    head = _CONTRACT["comparator_commit"]
    cand = _REQUEST["candidate_commit"]
    base = dict(
        purpose="milestone",
        admitted_optimization_sprint=True,
        round_end_head=cand,
        incumbent_commit=head,
        has_held_challenge=False,
        is_final_delivery=False,
        needs_reconciliation=False,
        workspace_clean=True,
        custody_verified=True,
        has_contradictory_controls=False,
        has_optimization_risk_flags=False,
        is_cold_final=False,
    )
    # Deterministic non-advancing outcomes allow fast-settle skip.
    assert custody.should_skip_milestone_review(**base, measurement_status="oom", verified_gain=None) is True
    assert custody.should_skip_milestone_review(**base, measurement_status="numerical_rejected", verified_gain=None) is True
    assert custody.should_skip_milestone_review(**base, measurement_status="measured", verified_gain=False) is True

    # Promotions, inconclusive, risk flags, controls, final delivery, cold final, unverified custody NEVER skip.
    for overrides in (
        {"measurement_status": "measured", "verified_gain": True},
        {"measurement_status": "measured", "verified_gain": None},
        {"measurement_status": "infra_failed", "verified_gain": None},
        {"measurement_status": "timed_out", "verified_gain": None},
        {"measurement_status": "incomplete", "verified_gain": None},
        {"measurement_status": "oom", "custody_verified": False},
        {"measurement_status": "numerical_rejected", "has_contradictory_controls": True},
        {"measurement_status": "measured", "verified_gain": False, "has_optimization_risk_flags": True},
        {"measurement_status": "measured", "verified_gain": False, "is_cold_final": True},
        {"measurement_status": "oom", "is_final_delivery": True},
        {"measurement_status": "oom", "has_held_challenge": True},
        {"measurement_status": "oom", "needs_reconciliation": True},
        {"measurement_status": "oom", "workspace_clean": False},
        {"measurement_status": "oom", "round_end_head": head},
    ):
        assert custody.should_skip_milestone_review(**{**base, **overrides}) is False, overrides


@pytest.mark.parametrize("producer", ["pinned_local_verifier", "host_collector_verified"])
def test_verifier_binds_a_host_receipt_or_a_matching_local_pin(producer):
    from ergora.autopilot.workspace.receipts import acceptance

    original = _shot(producer_kind=producer)
    ref = custody.canonical_receipt_digest(original)
    pin = "e" * 64
    contract = _admission(original, producer_kind=producer, verifier_sha256=pin)
    remote = producer == "host_collector_verified"
    if not remote:
        contract.pop("authenticated_receipts")
    raw = canonical_json_bytes({"measurement_ref": ref} if remote else original)
    options = {"admitted_contract": contract, "host_receipt": original if remote else None, "verifier_sha256": pin}

    def observe(data=raw, **changes):
        return acceptance.verifier_observations(data, original["candidate_commit"], original["comparator_commit"],
                                                **{**options, **changes})

    verified = observe()
    assert verified["producer_kind"] == producer
    assert verified["measurement_ref"] == ref and verified["measured_gain"]
    assert verified["is_promotion_eligible_measurement"] is True
    assert verified["measurement_status"] == "measured"
    assert observe(admitted_contract=None)["producer_kind"] == "unverified_observation"
    assert observe(verifier_sha256="0" * 64)["producer_kind"] == "unverified_observation"
    prebound = _admission(original, producer_kind=producer)
    assert observe(admitted_contract=prebound, verifier_sha256=None)["producer_kind"] == "unverified_observation"
    assert observe(admitted_contract=prebound)["producer_kind"] == "unverified_observation"
    assert observe(b'{"producer_kind":"pinned_local_verifier"}')["producer_kind"] == "unverified_observation"
    assert not observe(admitted_contract={**contract, "authenticated_receipts": {original["op_id"]: "0" * 64}}).get("measured_gain")
    for key in ("op_id", "request_sha256", "package_sha256", "workload_digest", "contract_sha256", "candidate_commit",
                "comparator_commit", "hardware_class", "direction", "metric", "unit", "scoring_window_digest",
                "evaluator_digest", "comparison_policy_digest"):
        result = observe(admitted_contract={**contract, key: "f" * 64})
        assert not result["is_promotion_eligible_measurement"] and "measured_gain" not in result, key
    if remote:
        assert observe(host_receipt=None)["producer_kind"] == "unverified_observation"
        assert observe(canonical_json_bytes(original), host_receipt=None)["producer_kind"] == "unverified_observation"
        assert observe(canonical_json_bytes({"measurement_ref": "0" * 64}))["producer_kind"] == "unverified_observation"
        assert observe(admitted_contract={**contract, "authenticated_receipts": {}})["producer_kind"] == "unverified_observation"


@pytest.mark.parametrize("change", [
    {"quality_passed": False}, {"profiled": True}, {"cleanup_confirmed": False}, {"paired_samples": [[1, 2]]},
    {"paired_samples": [[2, 2]]}, {"status": "oom"}, {"status": "numerical_rejected"}, {"status": "infra_failed"},
    {"status": "timed_out"}, {"status": "incomplete"},
])
def test_verifier_preserves_authenticated_non_winners_without_conferring_gain(change):
    from ergora.autopilot.workspace.receipts import acceptance

    shot = _shot(**change)
    observed = acceptance.verifier_observations(
        canonical_json_bytes({"measurement_ref": canonical_sha256(shot)}), shot["candidate_commit"], shot["comparator_commit"],
        admitted_contract=_admission(shot, verifier_sha256="e" * 64), host_receipt=shot, verifier_sha256="e" * 64,
    )
    assert observed["producer_kind"] == "host_collector_verified" and observed["measurement_status"] == shot["status"]
    assert not observed["is_promotion_eligible_measurement"] and "measured_gain" not in observed
    from ergora.autopilot.state import _rounds

    incomplete = (shot["status"] in {"infra_failed", "timed_out", "incomplete"} or not shot["cleanup_confirmed"]
                  or (shot["status"] == "measured" and (shot["profiled"] or not shot["quality_passed"])))
    assert bool(observed.get("evidence_incomplete")) == incomplete
    assert bool(observed.get("needs_reconciliation")) == (not shot["cleanup_confirmed"])
    assert bool(_rounds.trial_exclusion({}, {}, {"acceptance_check": {"passed": True, **observed}})) == incomplete


@pytest.mark.parametrize("cleanup_confirmed", [True, False])
def test_host_receipt_sandbox_is_read_only_and_reopened_with_original_contract(tmp_path, monkeypatch, cleanup_confirmed):
    import sys

    from fixtures.git_support import commit_files, init_git_repo

    from ergora.autopilot.workspace.execution import sandbox
    from ergora.autopilot.workspace.git import identity
    from ergora.autopilot.workspace.receipts import acceptance, capture, report, seal
    from ergora.runtime import landlock

    if sys.platform != "linux" or not landlock.probe_landlock().supported:
        pytest.skip("Requires Linux Landlock")
    directory, repo = tmp_path / _RUN, tmp_path / "checkout"
    directory.mkdir()
    base = init_git_repo(repo, {"model.py": "VALUE = 0\n"})
    commit_files(repo, "Candidate", {"model.py": "VALUE = 1\n"})
    candidate = identity.git_head(repo)
    assert candidate is not None
    verifier = tmp_path / "verify.py"
    verifier.write_text("""
import hashlib, json, os, pathlib
paths = [pathlib.Path(os.environ["ERGORA_MEASUREMENT_" + name]) for name in ("CONTRACT", "RECEIPT")]
contract, receipt = (json.loads(p.read_bytes()) for p in paths)
digest = hashlib.sha256(paths[1].read_bytes()).hexdigest()
assert digest == contract["authenticated_receipts"][receipt["op_id"]]
assert receipt["candidate_commit"] == os.environ["ERGORA_MEASURED_CANDIDATE"]
assert receipt["comparator_commit"] == os.environ["ERGORA_COMPARATOR_COMMIT"]
for path in paths:
    assert path.stat().st_mode & 0o777 == 0o400
    try:
        with path.open("ab") as f:
            f.write(b"invalid")
    except PermissionError:
        pass
    else:
        raise AssertionError("mutated a sealed host input")
print(json.dumps({"measurement_ref": digest}))
""")
    argv = [sys.executable, "-I", "-B", str(verifier)]
    pin = sandbox.host_script_digest(argv, repo)
    shot = _shot(candidate=candidate, comparator_commit=base, cleanup_confirmed=cleanup_confirmed)
    contract = _admission(shot, round=1, comparator_commit=base, candidate_commit=candidate, verifier_sha256=pin)
    refs = acceptance.seal_verifier_inputs(directory, admitted_contract=contract, host_receipt=shot)
    assert refs == {"receipt": canonical_sha256(shot), "contract": canonical_sha256(contract)}
    spec = {"argv": argv, "verifier_sha256": pin, "timeout_seconds": 15, "verifier_inputs": refs}
    request = identity.CaptureRequest("root/execute", "b" * 32, 1, base, base, None, acceptance_command=spec)
    policy_builder = landlock.build_acceptance_policy
    grants = []

    def record_policy(*args, **kwargs):
        grants.append(kwargs)
        return policy_builder(*args, **kwargs)

    monkeypatch.setattr(landlock, "build_acceptance_policy", record_policy)
    receipt, artifact = capture.capture_round_evidence(directory, repo, request)
    check = receipt["acceptance_check"]
    assert check["sandboxed"] and check["passed"] is cleanup_confirmed, check
    assert check["is_promotion_eligible_measurement"] is cleanup_confirmed
    assert bool(check.get("needs_reconciliation")) is not cleanup_confirmed
    if not cleanup_confirmed:
        assert check["reason"] == "measurement_cleanup_unconfirmed" and check["evidence_incomplete"]
    assert check["producer_kind"] == "host_collector_verified"
    assert check["measurement_ref"] == refs["receipt"] != check["stdout_sha256"]
    markdown = (directory / "artifacts" / artifact["uri"]).read_text()
    for text in (markdown, "\n".join(report.workspace_summary(receipt))):
        assert "producer_kind=host_collector_verified" in text and "measurement_status=measured" in text
        assert f"measurement_sha256={refs['receipt']}" in text
        assert f"paired_gain_verified={str(cleanup_confirmed).lower()}" in text
        assert ("needs_reconciliation=true" in text) is not cleanup_confirmed
    abi = 4 if (landlock.probe_landlock().abi_version or 0) >= 4 else 1
    assert check["requested_isolation"] == "pinned_offline_verifier"
    assert check["effective_isolation"] == f"landlock_v{abi}_seccomp"
    assert grants[-1]["restrict_tcp_network"] is (abi == 4) and grants[-1]["read_only"]
    paths = grants[-1]["extra_readonly_paths"]
    assert {p.name for p in paths} >= {"contract.json", "receipt.json", "verifier.py"}
    assert directory not in paths and directory / "artifacts/measurements" not in paths
    assert not any(p.exists() for p in paths if p.name in ("contract.json", "receipt.json", "verifier.py"))
    assert seal.load_verified_round_capture(directory, instance=request.instance, agent_run_id=request.agent_run_id) == (receipt, artifact)
    private = directory / "artifacts/measurements"
    staging = tmp_path / "staging"
    staging.mkdir()
    with pytest.raises(ValueError, match="candidate"):
        acceptance._stage_verifier_inputs(directory, staging, spec, request, "9" * 40)
    target = private / (refs["receipt"] + ".json")
    target.chmod(0o600)
    with pytest.raises(ValueError, match="read-only"):
        seal.load_verified_round_capture(directory, instance=request.instance, agent_run_id=request.agent_run_id)
    target.write_bytes(canonical_json_bytes({**shot, "paired_samples": [[10, 1]]}))
    target.chmod(0o400)
    with pytest.raises(ValueError, match="digest mismatch"):
        seal.load_verified_round_capture(directory, instance=request.instance, agent_run_id=request.agent_run_id)
    target.unlink()
    target.symlink_to(private / (refs["contract"] + ".json"))
    with pytest.raises((ValueError, OSError)):
        seal.load_verified_round_capture(directory, instance=request.instance, agent_run_id=request.agent_run_id)
