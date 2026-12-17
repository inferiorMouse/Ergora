"""Pure contracts for a sprint's expensive shots, reviews and candidate holds.

The host reserves the request and Git ref before sending. After independent
verification it records the canonical receipt bytes in artifact_blobs. For
replay, admitted_contract pairs the frozen comparison fields with the host's
authenticated_receipts mapping (operation ID to verified blob SHA-256).
Neither a writer nor a reviewer supplies that mapping.
"""

import re
import unicodedata
from collections.abc import Iterable, Mapping
from typing import Literal

from ergora.autopilot.policy import paired
from ergora.autopilot.policy._types import RUN_ID_RE
from ergora.graph.acceptance_contracts import git_oid, nonblank_text, sha256
from ergora.identity import canonical_sha256

_INDEPENDENT = ("pinned_local_verifier", "host_collector_verified")
_INFRA = ("infra_failed", "timed_out", "incomplete")
_SCIENCE = ("workload_digest", "contract_sha256", "evaluator_digest", "hardware_class", "scoring_window_digest")
_SCORE = ("metric", "unit", "direction")
_REQUIRED = {
    "run_id", "round", "ordinal", "op_id", "request_sha256", "producer_kind",
    "candidate_commit", "comparator_commit", "package_sha256", "candidate_ref", *_SCIENCE, "status",
}
_OPTIONAL = {
    *_SCORE, "paired_samples", "quality_passed", "peak_hbm_gib", "warning_signatures", "cleanup_confirmed",
    "comparison_policy_digest", "profiled",
}
_IMMUTABLE_SUBJECTS = {"nan_inf", "dirty_tree", "commit_mismatch", "oom_safety"}
_SHOT_PINS = ("round", "ordinal", "candidate_ref", "op_id", "producer_kind", "request_sha256", "package_sha256")
ChallengeRefs = Mapping[str, Literal["control", "measurement"]]


def _line(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip() and value.isprintable()


def _slot(run_id: str, round: int, ordinal: int) -> tuple[str, str]:
    if not isinstance(run_id, str) or RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("Invalid Autopilot run ID for measurement")
    if type(round) is not int or round < 1 or type(ordinal) is not int or ordinal < 1:
        raise ValueError("Measurement round and ordinal must be positive integers")
    return f"measurement:{run_id}:{round}:{ordinal}", f"refs/ergora/trials/{run_id}/r{round}/m{ordinal}"


def validate_measure_request(request: dict, *, run_id: str, round: int, ordinal: int) -> dict:
    """Bind a writer action to a host-assigned slot. Reusing the key requires the same request digest."""
    if (not isinstance(request, dict) or request.keys() != {"candidate_commit", "configuration_ref", "purpose"}
            or not git_oid(request["candidate_commit"]) or not _line(request["configuration_ref"])
            or request["purpose"] not in ("trial", "milestone")):
        raise ValueError("Invalid measure_request candidate_commit, configuration_ref or purpose")
    key, ref = _slot(run_id, round, ordinal)
    return {**request, "run_id": run_id, "round": round, "ordinal": ordinal, "operation_key": key,
            "candidate_ref": ref, "request_sha256": canonical_sha256(request)}


def _validate_result(receipt: dict) -> None:
    if receipt["status"] not in ("measured", "oom", "numerical_rejected", *_INFRA):
        raise ValueError("Invalid terminal measurement status")
    for flag in ("quality_passed", "cleanup_confirmed", "profiled"):
        if flag in receipt and type(receipt[flag]) is not bool:
            raise ValueError(f"Measurement {flag} requires a boolean")
    if "peak_hbm_gib" in receipt:
        peak = receipt["peak_hbm_gib"]
        if type(peak) not in (float, int) or not 0 <= peak < float("inf"):
            raise ValueError("Invalid measurement peak_hbm_gib")
    warnings = receipt.get("warning_signatures", [])
    if not isinstance(warnings, list) or not all(_line(item) for item in warnings):
        raise ValueError("Invalid measurement warning_signatures")
    if any(k in receipt and not paired._name(receipt[k]) for k in ("metric", "unit")):
        raise ValueError("Invalid measurement metric or unit")
    if "direction" in receipt and receipt["direction"] not in ("at_least", "at_most"):
        raise ValueError("Invalid measurement direction")
    if "paired_samples" in receipt:
        # The policy's paired scorer owns the numeric domain and sample bounds.
        try:
            paired._paired_score({"paired_samples": receipt["paired_samples"],
                                     "window_sha256": receipt["scoring_window_digest"]})
        except ValueError as error:
            raise ValueError("Invalid measurement paired_samples") from error


def validate_measurement_receipt(receipt: dict) -> dict:
    """Validate a terminal observation and detach its nested values before sealing."""
    if not isinstance(receipt, dict) or not _REQUIRED <= receipt.keys() <= _REQUIRED | _OPTIONAL:
        raise ValueError("Invalid measurement receipt fields")
    key, ref = _slot(receipt["run_id"], receipt["round"], receipt["ordinal"])
    if receipt["op_id"] != key or receipt["candidate_ref"] != ref:
        raise ValueError("Measurement op_id or candidate_ref differs from its reserved slot")
    if not git_oid(receipt["candidate_commit"]) or not git_oid(receipt["comparator_commit"]):
        raise ValueError("Measurement requires exact candidate and comparator commits")
    if receipt["producer_kind"] not in (*_INDEPENDENT, "unverified_observation"):
        raise ValueError("Unknown measurement producer_kind")
    for field in ("request_sha256", "package_sha256", "contract_sha256", "workload_digest",
                  "evaluator_digest", "scoring_window_digest", "comparison_policy_digest"):
        if field in receipt and not sha256(receipt[field]):
            raise ValueError(f"Invalid measurement {field}")
    if not _line(receipt["hardware_class"]):
        raise ValueError("Invalid measurement hardware_class")
    _validate_result(receipt)
    result = dict(receipt)
    if "warning_signatures" in receipt:
        result["warning_signatures"] = list(receipt["warning_signatures"])
    if "paired_samples" in receipt:
        result["paired_samples"] = [list(pair) for pair in receipt["paired_samples"]]
    return result


def canonical_receipt_digest(receipt: dict) -> str:
    """The blob ID of the exact canonical JSON bytes, without a trailing newline."""
    return canonical_sha256(validate_measurement_receipt(receipt))


def _authenticated(receipt: dict, digest: str, contract: dict) -> bool:
    bindings = contract.get("authenticated_receipts")
    return (receipt["producer_kind"] in _INDEPENDENT and isinstance(bindings, dict)
            and bindings.get(receipt["op_id"]) == digest and contract.get("run_id") == receipt["run_id"])


def _policy_digest(fields: dict) -> str:
    # A contract may pin a separate comparison policy shared across candidate configurations.
    return fields.get("comparison_policy_digest", fields["contract_sha256"])


def _comparison(receipt: dict, contract: dict) -> bool | None:
    """Return a verified gain, verified non-improvement, or None for incomparable evidence."""
    if (receipt["status"] != "measured" or receipt.get("quality_passed") is not True
            or receipt.get("cleanup_confirmed") is not True or receipt.get("profiled") is not False
            or receipt["candidate_commit"] == receipt["comparator_commit"] or not receipt.get("paired_samples")
            or any(key not in receipt or receipt[key] != contract.get(key)
                   for key in ("comparator_commit", *_SCIENCE, *_SCORE))
            or _policy_digest(receipt) != _policy_digest(contract)):
        return None
    trial = {**receipt, "measured_candidate": receipt["candidate_commit"], "comparison": receipt["direction"],
             "window_sha256": receipt["scoring_window_digest"]}
    return paired.measured_workspace_gain(trial, receipt["candidate_commit"], receipt["comparator_commit"])


def authenticated_measurement(receipt: dict, *, admitted_contract: dict) -> bool:
    """Match the actual reserved operation, request and package, in addition to the receipt blob."""
    if not isinstance(admitted_contract, dict):
        return False
    try:
        observed = validate_measurement_receipt(receipt)
    except ValueError:
        return False
    return (_authenticated(observed, canonical_sha256(observed), admitted_contract)
            and observed["candidate_commit"] == admitted_contract.get("candidate_commit")
            and observed["comparator_commit"] == admitted_contract.get("comparator_commit")
            and observed["op_id"] == admitted_contract.get("op_id")
            and observed["request_sha256"] == admitted_contract.get("request_sha256")
            and observed["package_sha256"] == admitted_contract.get("package_sha256")
            and all(observed[key] == admitted_contract.get(key) for key in _SCIENCE)
            and _policy_digest(observed) == _policy_digest(admitted_contract)
            and all(observed[key] == admitted_contract.get(key) for key in _SCORE if key in observed)
            and admitted_contract.get("operation_key", observed["op_id"]) == observed["op_id"]
            and all(type(observed[key]) is type(admitted_contract[key]) and observed[key] == admitted_contract[key]
                    for key in _SHOT_PINS if key in admitted_contract))


def measurement_exclusions(observed: dict, *, admitted_contract: dict) -> dict:
    """Keep infrastructure failures and missing proof out of scientific comparisons."""
    if observed.get("cleanup_confirmed") is not True:
        return {"evidence_incomplete": True, "needs_reconciliation": True}
    if observed["status"] in _INFRA or (observed["status"] == "measured" and _comparison(observed, admitted_contract) is None):
        return {"evidence_incomplete": True}
    return {}


def is_promotion_eligible_measurement(receipt: dict, *, admitted_contract: dict) -> bool:
    """Require an authenticated producer and recompute gain from the frozen pair."""
    return (authenticated_measurement(receipt, admitted_contract=admitted_contract)
            and _comparison(receipt, admitted_contract) is True)


def promotion_reference(check: dict, *, run_id: str, round: int) -> str | None:
    """Require the complete host binding on the verified capture, including during in-memory settlement."""
    try:
        op_id, _ = _slot(run_id, round, check.get("ordinal", 0))
    except ValueError:
        return None
    refs = check.get("verifier_inputs")
    remote = check.get("producer_kind") == "host_collector_verified"
    if (check.get("producer_kind") not in _INDEPENDENT or check.get("measurement_status") != "measured"
            or check.get("is_promotion_eligible_measurement") is not True or check.get("measured_gain") is not True
            or check.get("op_id") != op_id or check.get("stdout_truncated") is not False
            or not all(sha256(check.get(key)) for key in ("contract_sha256", "measurement_ref", "request_sha256",
                                                         "package_sha256", "verifier_sha256", "stdout_sha256"))
            or not isinstance(refs, dict) or not sha256(refs.get("contract"))
            or refs.get("receipt") != (check["measurement_ref"] if remote else None)):
        return None
    return check["measurement_ref"]


def comparison_cohort_id(incumbent_commit: str, workload_digest: str, evaluator_digest: str,
                         comparison_policy_digest: str, hardware_class: str, scoring_window_digest: str) -> str:
    if (not git_oid(incumbent_commit) or not _line(hardware_class)
            or not all(sha256(d) for d in (workload_digest, evaluator_digest, comparison_policy_digest, scoring_window_digest))):
        raise ValueError("Invalid comparison cohort identity")
    return canonical_sha256([incumbent_commit, workload_digest, evaluator_digest, comparison_policy_digest,
                             hardware_class, scoring_window_digest])


def _cohort(fields: dict) -> str:
    return comparison_cohort_id(fields["comparator_commit"], fields["workload_digest"], fields["evaluator_digest"],
                                _policy_digest(fields), fields["hardware_class"], fields["scoring_window_digest"])


def evaluate_measurement_stagnation(receipts: Iterable[dict], *, admitted_contract: dict, threshold: int = 2) -> dict:
    """Replay a run's ordered terminal shots. Only the active cohort's suffix contributes.

    Each old candidate is authenticated by its original blob binding. The
    current promotion candidate need not be the candidate of a previous shot.
    """
    if type(threshold) is not int or threshold < 1:
        raise ValueError("Stagnation threshold must be a positive integer")
    active = _cohort(admitted_contract)
    seen: dict[str, str] = {}
    count = oom = rejected = excluded = 0
    triggering = None
    for item in receipts:
        observed = validate_measurement_receipt(item)
        digest = canonical_sha256(observed)
        op = observed["op_id"]
        if op in seen:
            if seen[op] != digest:
                raise ValueError("Conflicting terminal receipts for one measurement operation")
            continue
        seen[op] = digest
        if not _authenticated(observed, digest, admitted_contract):
            continue
        if _cohort(observed) != active:
            count = oom = rejected = excluded = 0
            triggering = None
            continue
        status = observed["status"]
        if status in _INFRA:
            excluded += 1
        elif observed.get("cleanup_confirmed") is True:
            if status == "oom":
                oom, rejected = oom + 1, 0
            elif status == "numerical_rejected":
                oom, rejected = 0, rejected + 1
            elif (improved := _comparison(observed, admitted_contract)) is not None:
                oom = rejected = 0
                count = 0 if improved else count + 1
                triggering = digest if count >= threshold else None
    advisory = None
    if triggering is not None:
        advisory = {"cohort_id": active, "triggering_receipt_sha256": triggering,
                    "key": canonical_sha256([active, triggering]), "advisory_only": True,
                    "recommended_action": "ergora-design-council"}
    return {"cohort_id": active, "comparable_non_improvements": count, "oom_streak": oom,
            "numerical_rejection_streak": rejected, "excluded_infra_count": excluded,
            "stagnation_advisory": advisory}


def _subject_key(subject: str) -> str:
    if not _line(subject):
        raise ValueError("Invalid challenge subject")
    key = re.sub(r"[\s_/-]+", "_", unicodedata.normalize("NFKC", subject).casefold())
    if key in _IMMUTABLE_SUBJECTS:
        raise ValueError("An immutable safety subject cannot be challenged")
    return key


def challenge_dedup_key(contract_sha256: str, subject: str, evidence_refs: Iterable[str]) -> str:
    """Ignore prose, ordering and duplicate mentions of the same control."""
    if not sha256(contract_sha256) or isinstance(evidence_refs, str):
        raise ValueError("Invalid challenge identity")
    refs = list(evidence_refs)
    if not all(_line(ref) for ref in refs):
        raise ValueError("Invalid challenge evidence_refs")
    return canonical_sha256([contract_sha256, _subject_key(subject), sorted(set(refs))])


def validate_assumption_challenge(response: dict, *, authenticated_refs: ChallengeRefs) -> dict | None:
    """Read a parsed artifacts.response against the host's inventory for this sprint and contract.

    The host labels contradictory controls as "control" and candidate receipts
    eligible for a hold as "measurement". Neither role implies the other.
    """
    if not isinstance(response, dict) or not isinstance(authenticated_refs, Mapping):
        raise ValueError("Expected a response object and a typed inventory of authenticated refs")
    if "assumption_challenge" not in response:
        if "salvageable_candidate" in response:
            raise ValueError("A salvageable_candidate requires an assumption_challenge")
        return None
    raw = response["assumption_challenge"]
    if (not isinstance(raw, dict) or raw.keys() != {"subject", "contract_sha256", "claim", "evidence_refs", "requested_change"}
            or not all(nonblank_text(raw[key]) for key in ("claim", "requested_change"))
            or not isinstance(raw["evidence_refs"], list) or not all(_line(ref) for ref in raw["evidence_refs"])):
        raise ValueError("Invalid assumption_challenge fields")
    refs = sorted({ref for ref in raw["evidence_refs"] if authenticated_refs.get(ref) == "control"})
    key = challenge_dedup_key(raw["contract_sha256"], raw["subject"], refs)
    result = {**raw, "evidence_refs": refs, "advisory_only": not refs, "dedup_key": key}
    if "salvageable_candidate" in response:
        candidate = response["salvageable_candidate"]
        if (not isinstance(candidate, dict) or candidate.keys() != {"measurement_ref"}
                or not _line(candidate["measurement_ref"]) or authenticated_refs.get(candidate["measurement_ref"]) != "measurement"):
            raise ValueError("A salvageable_candidate requires an authenticated measurement_ref")
        result["salvageable_candidate"] = dict(candidate)
    return result


def build_challenge_decision_card(response: dict, *, authenticated_refs: ChallengeRefs, contract_sha256: str,
                                  seen_keys: Iterable[str] = (), sprint_challenge_used: bool = False) -> dict | None:
    """Build pending_decision.decision_card only for the first new, supported challenge."""
    challenge = validate_assumption_challenge(response, authenticated_refs=authenticated_refs)
    if (not challenge or challenge["advisory_only"] or challenge["contract_sha256"] != contract_sha256
            or sprint_challenge_used is not False or challenge["dedup_key"] in seen_keys):
        return None
    return {"kind": "assumption_challenge", **challenge, "challenge_sha256": canonical_sha256(challenge)}


def should_skip_milestone_review(*, admitted_optimization_sprint: bool, round_end_head: str | None,
                                 incumbent_commit: str | None, has_held_challenge: bool, is_final_delivery: bool,
                                 needs_reconciliation: bool, workspace_clean: bool) -> bool:
    """Only a verified zero-diff exploration sprint can bypass milestone review."""
    return (admitted_optimization_sprint is True and git_oid(incumbent_commit) and round_end_head == incumbent_commit
            and has_held_challenge is False and is_final_delivery is False and needs_reconciliation is False
            and workspace_clean is True)
