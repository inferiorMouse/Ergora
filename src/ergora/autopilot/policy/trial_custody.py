"""Pure contracts for a sprint's expensive shots, reviews and candidate holds.

The host reserves the request and Git ref before sending. After independent
verification it records the canonical receipt bytes in artifact_blobs. For
replay, admitted_contract pairs the frozen comparison fields with the host's
authenticated_receipts mapping (operation ID to verified blob SHA-256).
Neither a writer nor a reviewer supplies that mapping.
"""

import math
import re
from collections.abc import Iterable, Mapping

from ergora.autopilot.policy import confirmation, paired
from ergora.autopilot.policy._types import RUN_ID_RE
from ergora.evidence import experiments
from ergora.identity import canonical_sha256, git_oid, nonblank_text, sha256

_INDEPENDENT = ("pinned_local_verifier", "host_collector_verified")
_INFRA = ("infra_failed", "timed_out", "incomplete")
_SCIENCE = ("workload_digest", "contract_sha256", "evaluator_digest", "hardware_class", "scoring_window_digest")
_SCORE = ("metric", "unit", "direction")
_PARITY_CONTRACT_FIELDS = (
    "require_unified_step_parity",
    "min_parity_steps",
    "max_weight_delta_err",
    "max_loss_trajectory_err",
)
_PAIRED_GATE_CONTRACT_FIELDS = (
    "min_relative_improvement",
    "require_paired_ci",
)
_PARITY_ATTESTATION_KEYS = frozenset({
    "entrypoint_id",
    "timed_path_matches_parity_path",
    "step_count",
    "weight_delta_max_err",
    "loss_trajectory_max_err",
    "grad_norm_finite",
})
_PROFILE_SUMMARY_KEYS = frozenset({
    "bottleneck_class",
    "top_kernels",
    "gpu_busy_pct",
    "host_gap_pct",
    "sol_compute_pct",
    "sol_mem_pct",
})
_PROFILE_PCT_KEYS = frozenset({
    "gpu_busy_pct",
    "host_gap_pct",
    "sol_compute_pct",
    "sol_mem_pct",
})
_DEFAULT_MIN_PARITY_STEPS = 5
_REQUIRED = {
    "run_id", "round", "ordinal", "op_id", "request_sha256", "producer_kind",
    "candidate_commit", "comparator_commit", "package_sha256", "candidate_ref", *_SCIENCE, "status",
}
_OPTIONAL = {
    *_SCORE, "paired_samples", "quality_passed", "peak_hbm_gib", "warning_signatures", "cleanup_confirmed",
    "comparison_policy_digest", "profiled", "controls", "failed_comparison", "parity_attestation",
    "profile_summary",
}
_SHOT_PINS = ("candidate_commit", "comparator_commit", "op_id", "producer_kind", "request_sha256", "package_sha256")


def _line(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip() and value.isprintable()


def _slot(run_id: str, round: int, ordinal: int) -> tuple[str, str]:
    if not isinstance(run_id, str) or RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("Invalid Autopilot run ID for measurement")
    if type(round) is not int or round < 1 or type(ordinal) is not int or ordinal < 1:
        raise ValueError("Measurement round and ordinal must be positive integers")
    return f"measurement:{run_id}:{round}:{ordinal}", f"refs/ergora/trials/{run_id}/r{round}/m{ordinal}"


def validate_measurement_contract(raw: dict) -> dict:
    """Normalize the operator's scientific grant. Configuration names have no path semantics."""
    required = {"shot_limit", "configurations", "workload_digest", "hardware_class", "scoring_window_digest",
                "comparison_policy_digest", *_SCORE}
    optional = {
        "provider", "amendable_rules", "measurement_roles", "require_cold_final",
        *_PARITY_CONTRACT_FIELDS, *_PAIRED_GATE_CONTRACT_FIELDS,
    }
    if (not isinstance(raw, dict) or not required <= raw.keys() <= required | optional
            or type(raw["shot_limit"]) is not int or raw["shot_limit"] < 1
            or not _line(raw["hardware_class"]) or not _line(raw.get("provider", "pinned_local_verifier"))
            or not all(sha256(raw[key]) for key in ("workload_digest", "scoring_window_digest", "comparison_policy_digest"))
            or not paired._name(raw["metric"]) or not paired._name(raw["unit"])
            or raw["direction"] not in ("at_least", "at_most")):
        raise ValueError("Invalid measurement_contract science, provider or shot limit")
    configs = raw["configurations"]
    if (not isinstance(configs, dict) or not configs or
            any(not _line(key) or not isinstance(value, dict) or not value for key, value in configs.items())):
        raise ValueError("measurement_contract.configurations requires named frozen JSON objects")
    rules = raw.get("amendable_rules", {})
    if not isinstance(rules, dict):
        raise ValueError("Invalid amendable comparison rules")
    for key, rule in rules.items():
        if (not _line(key) or not isinstance(rule, dict) or rule.keys() != {"kind", "tolerance", "replacement"}
                or rule["kind"] not in ("comparison_noise", "parity_tolerance")
                or not all(type(rule[k]) in (float, int) and 0 <= rule[k] < float("inf") for k in ("tolerance", "replacement"))
                or rule["tolerance"] == rule["replacement"]):
            raise ValueError("Only admitted finite comparison tolerances can be amended")
    validated_roles: dict[str, confirmation.MeasurementRole] | None = None
    if "measurement_roles" in raw:
        validated_roles = confirmation.validate_measurement_roles(raw["measurement_roles"], configs.keys())
    if "require_cold_final" in raw:
        if type(raw["require_cold_final"]) is not bool:
            raise ValueError("measurement_contract.require_cold_final must be a boolean")
        if raw["require_cold_final"] is True:
            if not (validated_roles and "final" in validated_roles.values()):
                raise ValueError("measurement_contract.require_cold_final requires a configuration with role 'final'")
            if "comparable" not in validated_roles.values():
                raise ValueError(
                    "measurement_contract.require_cold_final requires a configuration with role 'comparable'"
                )
    if "require_unified_step_parity" in raw and type(raw["require_unified_step_parity"]) is not bool:
        raise ValueError("measurement_contract.require_unified_step_parity must be a boolean")
    parity_required = raw.get("require_unified_step_parity") is True
    for parity_key in ("min_parity_steps", "max_weight_delta_err", "max_loss_trajectory_err"):
        if parity_key in raw and not parity_required:
            raise ValueError(
                f"measurement_contract.{parity_key} requires measurement_contract.require_unified_step_parity=True"
            )
    if "min_parity_steps" in raw and (type(raw["min_parity_steps"]) is not int or raw["min_parity_steps"] < 1):
        raise ValueError("measurement_contract.min_parity_steps must be an integer >= 1")
    for tol_key in ("max_weight_delta_err", "max_loss_trajectory_err"):
        if tol_key in raw and not _finite_error(raw[tol_key]):
            raise ValueError(f"measurement_contract.{tol_key} must be a finite number >= 0")
    if "min_relative_improvement" in raw and (
        not _finite_error(raw["min_relative_improvement"])
        or (raw["direction"] == "at_most" and raw["min_relative_improvement"] >= 1.0)
    ):
        raise ValueError("measurement_contract.min_relative_improvement must be a finite number >= 0 (and < 1 for at_most)")
    if "require_paired_ci" in raw and type(raw["require_paired_ci"]) is not bool:
        raise ValueError("measurement_contract.require_paired_ci must be a boolean")
    result = {"provider": "pinned_local_verifier", "amendable_rules": rules, **raw}
    if result.get("require_unified_step_parity") is True and "min_parity_steps" not in result:
        result["min_parity_steps"] = _DEFAULT_MIN_PARITY_STEPS
    if validated_roles is not None:
        result["measurement_roles"] = validated_roles
    canonical_sha256(result)
    return result


def frozen_contract(raw: dict, verifier_sha256: str) -> dict:
    """Bind an immutable grant to the evaluator and the actual configuration bytes."""
    grant = validate_measurement_contract(raw)
    return {**grant, "evaluator_digest": verifier_sha256,
            "configurations": {key: canonical_sha256(value) for key, value in grant["configurations"].items()}}


def validate_measure_request(request: dict, *, run_id: str, round: int, ordinal: int, configuration_sha256: str) -> dict:
    """Bind a writer action to a host-assigned slot. Reusing the key requires the same request digest."""
    if (not sha256(configuration_sha256) or not isinstance(request, dict) or request.keys() != {"candidate_commit", "configuration_ref", "purpose"}
            or not git_oid(request["candidate_commit"]) or not _line(request["configuration_ref"])
            or request["purpose"] not in ("trial", "milestone")):
        raise ValueError("Invalid measure_request candidate_commit, configuration_ref or purpose")
    key, ref = _slot(run_id, round, ordinal)
    bound = {**request, "configuration_sha256": configuration_sha256}
    return {**bound, "run_id": run_id, "round": round, "ordinal": ordinal, "operation_key": key,
            "candidate_ref": ref, "request_sha256": canonical_sha256(bound)}


def contract_measurement_role(contract: dict) -> confirmation.MeasurementRole:
    """Resolve the host-frozen measurement role for a reserved or admitted contract."""
    role = contract.get("measurement_role")
    if role is not None:
        return confirmation.resolve_measurement_role("_bound", {"_bound": role})
    config_ref = contract.get("configuration_ref")
    role_map = contract.get("measurement_roles")
    if isinstance(config_ref, str) and config_ref:
        return confirmation.resolve_measurement_role(config_ref, role_map)
    return "comparable"


def reserved_contract(
    grant: dict,
    intent: dict,
    comparator: str,
    *,
    selection_op_id: str | None = None,
    selection_sequence: tuple[int, int] | None = None,
) -> dict:
    """Derive the same immutable scientific contract at reservation and on journal replay."""
    key = intent["operation_key"]
    configuration = intent["configuration_sha256"]
    provider = grant["provider"]
    role_fields: dict = {}
    if "measurement_roles" in grant or "require_cold_final" in grant:
        role = confirmation.resolve_measurement_role(intent["configuration_ref"], grant.get("measurement_roles"))
        if not confirmation.role_allows_purpose(role, intent["purpose"]):
            raise ValueError(
                f"Measurement purpose {intent['purpose']!r} is incompatible with host-frozen role {role!r}"
            )
        role_fields["measurement_role"] = role
        if "measurement_roles" in grant:
            role_fields["measurement_roles"] = dict(grant["measurement_roles"])
        if "require_cold_final" in grant:
            role_fields["require_cold_final"] = grant["require_cold_final"]
        if role == "final":
            if (
                not isinstance(selection_op_id, str)
                or not selection_op_id.strip()
                or selection_op_id == key
                or selection_sequence is None
                or len(selection_sequence) != 2
                or not all(type(v) is int and v >= 1 for v in selection_sequence)
                or not (tuple(selection_sequence) < (intent["round"], intent["ordinal"]))
            ):
                raise ValueError(
                    "Cold final confirmation requires a prior durable comparable selection before reservation"
                )
            role_fields["selection_op_id"] = selection_op_id
            role_fields["selection_sequence"] = [selection_sequence[0], selection_sequence[1]]
    parity_fields = {k: grant[k] for k in _PARITY_CONTRACT_FIELDS if k in grant}
    paired_gate_fields = {k: grant[k] for k in _PAIRED_GATE_CONTRACT_FIELDS if k in grant}
    package = {"candidate_commit": intent["candidate_commit"], "configuration_sha256": configuration,
               "workload_digest": grant["workload_digest"]}
    return {
        **{k: grant[k] for k in ("metric", "unit", "direction", "evaluator_digest", "hardware_class",
                                 "workload_digest", "scoring_window_digest", "comparison_policy_digest", "amendable_rules")},
        **({"comparison_rules": grant["comparison_rules"]} if "comparison_rules" in grant else {}),
        **role_fields,
        **parity_fields,
        **paired_gate_fields,
        **intent, "op_id": key, "verifier_sha256": grant["evaluator_digest"], "contract_sha256": canonical_sha256(grant),
        "comparator_commit": comparator, "package_sha256": canonical_sha256(package),
        "producer_kind": "pinned_local_verifier" if provider == "pinned_local_verifier" else "host_collector_verified",
    }


def _validate_parity_attestation(att: object) -> dict:
    if (
        not isinstance(att, dict)
        or att.keys() != _PARITY_ATTESTATION_KEYS
        or not _line(att["entrypoint_id"])
        or type(att["timed_path_matches_parity_path"]) is not bool
        or type(att["step_count"]) is not int
        or att["step_count"] < 0
        or not _finite_error(att["weight_delta_max_err"])
        or not _finite_error(att["loss_trajectory_max_err"])
        or type(att["grad_norm_finite"]) is not bool
    ):
        raise ValueError("Invalid measurement parity_attestation")
    return dict(att)


def _validate_profile_summary(raw: object) -> dict:
    if not isinstance(raw, dict) or not raw or not raw.keys() <= _PROFILE_SUMMARY_KEYS:
        raise ValueError("Invalid measurement profile_summary")
    cleaned: dict = {}
    if "bottleneck_class" in raw:
        cls = raw["bottleneck_class"]
        if not _line(cls) or len(cls) > 64:
            raise ValueError("Invalid measurement profile_summary.bottleneck_class")
        cleaned["bottleneck_class"] = cls
    for key in _PROFILE_PCT_KEYS:
        if key in raw:
            val = raw[key]
            if isinstance(val, bool) or not isinstance(val, int | float) or not math.isfinite(val) or not 0.0 <= val <= 100.0:
                raise ValueError(f"Invalid measurement profile_summary.{key}")
            cleaned[key] = val
    if "top_kernels" in raw:
        kernels = raw["top_kernels"]
        if not isinstance(kernels, list) or len(kernels) > 8:
            raise ValueError("Invalid measurement profile_summary.top_kernels")
        detached_kernels: list = []
        for item in kernels:
            if isinstance(item, str):
                if not _line(item) or len(item) > 160:
                    raise ValueError("Invalid measurement profile_summary.top_kernels entry")
                detached_kernels.append(item)
            elif isinstance(item, dict) and 1 <= len(item) <= 4:
                detached_item: dict = {}
                for k, v in item.items():
                    if not _line(k) or len(k) > 48:
                        raise ValueError("Invalid measurement profile_summary.top_kernels key")
                    if isinstance(v, str):
                        if not _line(v) or len(v) > 160:
                            raise ValueError("Invalid measurement profile_summary.top_kernels value")
                    elif isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v):
                        raise ValueError("Invalid measurement profile_summary.top_kernels value")
                    detached_item[k] = v
                detached_kernels.append(detached_item)
            else:
                raise ValueError("Invalid measurement profile_summary.top_kernels entry")
        cleaned["top_kernels"] = detached_kernels
    return cleaned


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
    controls = receipt.get("controls", [])
    if (not isinstance(controls, list) or any(not isinstance(c, dict)
            or c.keys() != {"subject", "left_sha256", "right_sha256", "absolute_error"}
            or not _line(c["subject"]) or not sha256(c["left_sha256"]) or not sha256(c["right_sha256"])
            or not _finite_error(c["absolute_error"]) for c in controls)):
        raise ValueError("Invalid paired control observations")
    if "failed_comparison" in receipt:
        failure = receipt["failed_comparison"]
        if (not isinstance(failure, dict) or failure.keys() != {"subject", "absolute_error", "other_checks_passed"}
                or receipt["status"] != "numerical_rejected" or not _line(failure["subject"])
                or type(failure["other_checks_passed"]) is not bool or not _finite_error(failure["absolute_error"])):
            raise ValueError("Invalid comparison failure")
    if "parity_attestation" in receipt:
        _validate_parity_attestation(receipt["parity_attestation"])
    if "profile_summary" in receipt:
        _validate_profile_summary(receipt["profile_summary"])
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
    if "controls" in receipt:
        result["controls"] = [dict(c) for c in receipt["controls"]]
    if "failed_comparison" in receipt:
        result["failed_comparison"] = dict(receipt["failed_comparison"])
    if "parity_attestation" in receipt:
        result["parity_attestation"] = dict(receipt["parity_attestation"])
    if "profile_summary" in receipt:
        result["profile_summary"] = _validate_profile_summary(receipt["profile_summary"])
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


def _parity_attestation_satisfied(receipt: dict, contract: dict) -> bool:
    require_parity = contract.get("require_unified_step_parity", False)
    if type(require_parity) is not bool:
        return False
    if not require_parity and any(
        key in contract for key in ("min_parity_steps", "max_weight_delta_err", "max_loss_trajectory_err")
    ):
        return False
    att = receipt.get("parity_attestation")
    if att is None:
        return not require_parity
    try:
        valid = _validate_parity_attestation(att)
    except ValueError:
        return False
    if valid["timed_path_matches_parity_path"] is not True or valid["grad_norm_finite"] is not True:
        return False
    if require_parity:
        min_steps = contract.get("min_parity_steps", _DEFAULT_MIN_PARITY_STEPS)
        if type(min_steps) is not int or min_steps < 1 or valid["step_count"] < min_steps:
            return False
    if "max_weight_delta_err" in contract:
        tol = contract["max_weight_delta_err"]
        if not _finite_error(tol) or valid["weight_delta_max_err"] > tol:
            return False
    if "max_loss_trajectory_err" in contract:
        tol = contract["max_loss_trajectory_err"]
        if not _finite_error(tol) or valid["loss_trajectory_max_err"] > tol:
            return False
    return True


def _resolve_paired_gate(
    contract: dict,
    *,
    min_relative_improvement: float | None = None,
    require_paired_ci: bool | None = None,
) -> tuple[float, bool] | None:
    contract_min = contract.get("min_relative_improvement", 0.0)
    contract_ci = contract.get("require_paired_ci", False)
    if not _finite_error(contract_min) or type(contract_ci) is not bool:
        return None
    override_min = 0.0 if min_relative_improvement is None else min_relative_improvement
    override_ci = False if require_paired_ci is None else require_paired_ci
    if not _finite_error(override_min) or type(override_ci) is not bool:
        return None
    effective_min = max(float(contract_min), float(override_min))
    effective_ci = bool(contract_ci) or bool(override_ci)
    if contract.get("direction") == "at_most" and effective_min >= 1.0:
        return None
    return effective_min, effective_ci


def _evaluate_comparable_gain(
    receipt: dict,
    contract: dict,
    *,
    min_relative_improvement: float | None = None,
    require_paired_ci: bool | None = None,
) -> tuple[bool | None, dict | None]:
    if not confirmation.role_is_comparable(contract_measurement_role(contract)):
        return None, None
    gate = _resolve_paired_gate(
        contract,
        min_relative_improvement=min_relative_improvement,
        require_paired_ci=require_paired_ci,
    )
    if gate is None:
        return None, None
    if (receipt["status"] != "measured" or receipt.get("quality_passed") is not True
            or receipt.get("cleanup_confirmed") is not True or receipt.get("profiled") is not False
            or receipt["candidate_commit"] == receipt["comparator_commit"] or not receipt.get("paired_samples")
            or any(key not in receipt or receipt[key] != contract.get(key)
                   for key in ("comparator_commit", *_SCIENCE, *_SCORE))
            or _policy_digest(receipt) != _policy_digest(contract)
            or not _parity_attestation_satisfied(receipt, contract)):
        return None, None
    trial = {**receipt, "measured_candidate": receipt["candidate_commit"], "comparison": receipt["direction"],
             "window_sha256": receipt["scoring_window_digest"]}
    base_gain = paired.measured_workspace_gain(trial, receipt["candidate_commit"], receipt["comparator_commit"])
    min_rel, require_ci = gate
    if not require_ci and min_rel == 0.0 and len(receipt["paired_samples"]) < 6:
        return base_gain, None
    try:
        gated, ci_summary = paired.paired_ci_gate(
            receipt["paired_samples"],
            direction=receipt["direction"],
            min_relative_improvement=min_rel,
            require_paired_ci=require_ci,
        )
    except ValueError:
        return None, None
    return bool(base_gain and gated), ci_summary


def comparable_gain(
    receipt: dict,
    contract: dict,
    *,
    min_relative_improvement: float | None = None,
    require_paired_ci: bool | None = None,
) -> bool | None:
    """Return a verified gain, verified non-improvement, or None for incomparable evidence."""
    gain, _ = _evaluate_comparable_gain(
        receipt,
        contract,
        min_relative_improvement=min_relative_improvement,
        require_paired_ci=require_paired_ci,
    )
    return gain


def paired_ci_summary(
    receipt: dict,
    contract: dict,
    *,
    min_relative_improvement: float | None = None,
    require_paired_ci: bool | None = None,
) -> dict | None:
    """Return the paired ratio CI summary when computed for a comparable receipt."""
    gain, ci_summary = _evaluate_comparable_gain(
        receipt,
        contract,
        min_relative_improvement=min_relative_improvement,
        require_paired_ci=require_paired_ci,
    )
    return ci_summary if gain is not None else None


def authenticated_measurement(receipt: dict, *, admitted_contract: dict) -> bool:
    """Match the actual reserved operation, request and package, in addition to the receipt blob."""
    if not isinstance(admitted_contract, dict):
        return False
    try:
        observed = validate_measurement_receipt(receipt)
    except ValueError:
        return False
    return (_authenticated(observed, canonical_sha256(observed), admitted_contract)
            and all(observed[key] == admitted_contract.get(key) for key in (*_SHOT_PINS, *_SCIENCE))
            and _policy_digest(observed) == _policy_digest(admitted_contract)
            and all(observed[key] == admitted_contract.get(key) for key in _SCORE if key in observed)
            and admitted_contract.get("operation_key") == observed["op_id"]
            and all(type(observed[key]) is type(admitted_contract[key]) and observed[key] == admitted_contract[key]
                    for key in ("round", "ordinal", "candidate_ref") if key in admitted_contract))


def measurement_exclusions(observed: dict, *, admitted_contract: dict) -> dict:
    """Keep infrastructure failures and missing proof out of scientific comparisons."""
    if observed.get("cleanup_confirmed") is not True:
        return {"evidence_incomplete": True, "needs_reconciliation": True}
    if observed["status"] in _INFRA or (observed["status"] == "measured"
            and observed["candidate_commit"] != observed["comparator_commit"]
            and confirmation.role_is_comparable(contract_measurement_role(admitted_contract))
            and comparable_gain(observed, admitted_contract) is None):
        return {"evidence_incomplete": True}
    return {}


def is_promotion_eligible_measurement(receipt: dict, *, admitted_contract: dict) -> bool:
    """Require an authenticated producer and recompute gain from the frozen pair."""
    return (authenticated_measurement(receipt, admitted_contract=admitted_contract)
            and comparable_gain(receipt, admitted_contract) is True)


def promotion_reference(check: dict, *, run_id: str, round: int, revision: dict | None = None) -> str | None:
    """Require the complete host binding on the verified capture, including during in-memory settlement."""
    try:
        op_id, _ = _slot(run_id, round, check.get("ordinal", 0))
    except ValueError:
        return None
    refs = check.get("verifier_inputs")
    remote = check.get("producer_kind") == "host_collector_verified"
    if revision is not None:
        grade = revision.get("grade") or {}
        authorized = (check.get("measurement_status") == "numerical_rejected"
                      and revision.get("action") == "amend_contract" and revision.get("round") == round
                      and revision.get("parent_contract_sha256") == check.get("contract_sha256")
                      and revision.get("measurement_ref") == check.get("measurement_ref") == grade.get("measurement_ref")
                      and revision.get("replacement_sha256") == grade.get("contract_sha256")
                      and grade.get("quality_passed") is True and grade.get("needs_remeasurement") is False
                      and grade.get("verified_gain") is True
                      and canonical_sha256({k: v for k, v in revision.items() if k != "revision_sha256"}) == revision.get("revision_sha256"))
    else:
        authorized = (check.get("measurement_status") == "measured" and check.get("measured_gain") is True
                      and check.get("is_promotion_eligible_measurement") is True)
    if (check.get("producer_kind") not in _INDEPENDENT or not authorized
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


def evaluate_measurement_stagnation(
    receipts: Iterable[dict],
    *,
    admitted_contract: dict,
    threshold: int = 2,
    role_by_op: Mapping[str, str] | None = None,
) -> dict:
    """Replay a run's ordered terminal shots. Only the active cohort's suffix contributes.

    Each old candidate is authenticated by its original blob binding. The
    current promotion candidate need not be the candidate of a previous shot.
    ``search_only`` shots are excluded from comparable stagnation and streaks.
    """
    if type(threshold) is not int or threshold < 1:
        raise ValueError("Stagnation threshold must be a positive integer")
    has_role_policy = bool(admitted_contract.get("measurement_roles")) or "measurement_role" in admitted_contract
    active = _cohort(admitted_contract)
    seen: dict[str, str] = {}
    count = oom = rejected = non_advancing = excluded = search_only = 0
    triggering = None
    recent_misses: list[str] = []
    recent_warning_sets: list[tuple[str, ...]] = []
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
        if has_role_policy:
            if role_by_op is not None and op in role_by_op:
                op_role = confirmation.resolve_measurement_role(op, {op: role_by_op[op]})
            elif (
                not admitted_contract.get("measurement_roles")
                and op == admitted_contract.get("op_id")
                and "measurement_role" in admitted_contract
            ):
                op_role = contract_measurement_role(admitted_contract)
            else:
                raise ValueError(f"Mixed-role stagnation evaluation requires an explicit measurement role for {op}")
        elif role_by_op is not None and op in role_by_op:
            op_role = confirmation.resolve_measurement_role(op, {op: role_by_op[op]})
        else:
            op_role = contract_measurement_role(admitted_contract)
        if not confirmation.role_is_comparable(op_role):
            if (
                _cohort(observed) == active
                and observed["status"] not in _INFRA
                and observed.get("cleanup_confirmed") is True
            ):
                search_only += 1
            continue
        if _cohort(observed) != active:
            count = oom = rejected = non_advancing = excluded = search_only = 0
            triggering = None
            recent_misses.clear()
            recent_warning_sets.clear()
            continue
        status = observed["status"]
        if status in _INFRA:
            excluded += 1
        elif observed.get("cleanup_confirmed") is True:
            if status == "oom":
                oom, rejected = oom + 1, 0
                non_advancing += 1
                recent_misses.append(experiments.experiment_location(observed))
                recent_misses = recent_misses[-2:]
                warnings = tuple(sorted(set(observed.get("warning_signatures") or ())))
                recent_warning_sets.append(warnings)
                recent_warning_sets = recent_warning_sets[-2:]
                if triggering is None and non_advancing >= threshold:
                    triggering = digest
            elif status == "numerical_rejected":
                oom, rejected = 0, rejected + 1
                non_advancing += 1
                recent_misses.append(experiments.experiment_location(observed))
                recent_misses = recent_misses[-2:]
                warnings = tuple(sorted(set(observed.get("warning_signatures") or ())))
                recent_warning_sets.append(warnings)
                recent_warning_sets = recent_warning_sets[-2:]
                if triggering is None and non_advancing >= threshold:
                    triggering = digest
            elif (improved := comparable_gain(observed, {**admitted_contract, "measurement_role": op_role})) is not None:
                oom = rejected = 0
                if improved:
                    count = 0
                    non_advancing = 0
                    search_only = 0
                    triggering = None
                    recent_misses.clear()
                    recent_warning_sets.clear()
                else:
                    count += 1
                    non_advancing += 1
                    recent_misses.append(experiments.experiment_location(observed))
                    recent_misses = recent_misses[-2:]
                    warnings = tuple(sorted(set(observed.get("warning_signatures") or ())))
                    recent_warning_sets.append(warnings)
                    recent_warning_sets = recent_warning_sets[-2:]
                    if triggering is None and non_advancing >= threshold:
                        triggering = digest
    advisory = None
    if triggering is not None:
        advisory = {"cohort_id": active, "triggering_receipt_sha256": triggering,
                    "key": canonical_sha256([active, triggering]), "advisory_only": True,
                    "recommended_action": "ergora-training-optimization-fork"}
    same_nonempty_warnings = bool(
        len(recent_warning_sets) == 2
        and recent_warning_sets[0]
        and recent_warning_sets[0] == recent_warning_sets[1]
    )
    return {"cohort_id": active, "comparable_non_improvements": count, "oom_streak": oom,
            "numerical_rejection_streak": rejected, "excluded_infra_count": excluded,
            "non_advancing_search_only_shots": search_only,
            "recent_misses": recent_misses, "same_nonempty_warnings": same_nonempty_warnings,
            "stagnation_advisory": advisory}


def _finite_error(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and 0 <= value < float("inf")


def contradictory_controls(observed: dict, contract: dict) -> dict[str, dict]:
    """Only matched, byte-identical inputs that fail the named admitted comparison are counterexamples."""
    result = {}
    if not authenticated_measurement(observed, admitted_contract=contract) or observed.get("cleanup_confirmed") is not True:
        return result
    for control in observed.get("controls", ()):
        rule = contract.get("amendable_rules", {}).get(control["subject"])
        if (not rule or control["left_sha256"] != control["right_sha256"]
                or control["absolute_error"] <= rule["tolerance"]):
            continue
        witness = {**control, "contract_sha256": observed["contract_sha256"], "op_id": observed["op_id"],
                   "candidate_commit": observed["candidate_commit"], "measurement_ref": canonical_sha256(observed)}
        result[canonical_sha256(witness)] = witness
    return result


def challenge_dedup_key(contract_sha256: str, subject: str, evidence_refs: Iterable[str]) -> str:
    """Ignore prose, ordering and duplicate mentions of one control."""
    if not sha256(contract_sha256) or not _line(subject) or isinstance(evidence_refs, str):
        raise ValueError("Invalid challenge identity")
    refs = list(evidence_refs)
    if not all(sha256(ref) for ref in refs):
        raise ValueError("Invalid challenge evidence_refs")
    return canonical_sha256([contract_sha256, subject, sorted(set(refs))])


def validate_assumption_challenge(response: dict, *, admitted_contract: dict, observed: dict) -> dict | None:
    """Prose and unrelated observations remain advisory, even if they name a real rule."""
    if "assumption_challenge" not in response:
        return None
    raw = response["assumption_challenge"]
    if (not isinstance(raw, dict) or raw.keys() != {"subject", "contract_sha256", "claim", "evidence_refs", "requested_change"}
            or not _line(raw["subject"]) or not sha256(raw["contract_sha256"])
            or not all(nonblank_text(raw[key]) for key in ("claim", "requested_change"))
            or not isinstance(raw["evidence_refs"], list) or not all(_line(ref) for ref in raw["evidence_refs"])):
        raise ValueError("Invalid assumption_challenge fields")
    subject = raw["subject"]
    rules = admitted_contract.get("amendable_rules", {})
    rule = rules.get(subject)
    # The only mutable quantity is the tolerance in a typed comparison. No rule can change safety predicates.
    if not rule or rule.get("kind") not in ("comparison_noise", "parity_tolerance"):
        raise ValueError("Challenge subject is not an admitted amendable comparison")
    candidate = response.get("salvageable_candidate")
    controls = contradictory_controls(observed, admitted_contract)
    refs = sorted({ref for ref in raw["evidence_refs"] if ref in controls and controls[ref]["subject"] == subject})
    failure = observed.get("failed_comparison") or {}
    supported = bool(
        refs and candidate == {"measurement_ref": canonical_sha256(observed)}
        and confirmation.role_is_comparable(contract_measurement_role(admitted_contract))
        and raw["contract_sha256"] == admitted_contract["contract_sha256"]
        and observed["status"] == "numerical_rejected" and observed["candidate_commit"] != observed["comparator_commit"]
        and failure.get("subject") == subject and failure["absolute_error"] > rule["tolerance"]
        and failure["other_checks_passed"] is True
    )
    key = challenge_dedup_key(raw["contract_sha256"], subject, refs)
    return {**raw, "evidence_refs": refs, "advisory_only": not supported, "dedup_key": key,
            **({"salvageable_candidate": {"measurement_ref": canonical_sha256(observed)}} if supported else {})}


def build_challenge_decision_card(response: dict, *, admitted_contract: dict, observed: dict,
                                  seen_keys: Iterable[str] = (), sprint_challenge_used: bool = False) -> dict | None:
    challenge = validate_assumption_challenge(response, admitted_contract=admitted_contract, observed=observed)
    if (not challenge or challenge["advisory_only"] or sprint_challenge_used is not False
            or challenge["dedup_key"] in seen_keys):
        return None
    return {"kind": "assumption_challenge", **challenge, "challenge_sha256": canonical_sha256(challenge)}


def amended_contract(grant: dict, subject: str) -> dict:
    """Change only the predeclared comparison tolerance, leaving all other checks and limits intact."""
    original = grant["amendable_rules"][subject]
    rules = {key: value for key, value in grant["amendable_rules"].items() if key != subject}
    applied = {**grant.get("comparison_rules", {}), subject: {"kind": original["kind"], "tolerance": original["replacement"]}}
    return {**grant, "amendable_rules": rules, "comparison_rules": applied,
            "comparison_policy_digest": canonical_sha256([grant["comparison_policy_digest"], applied])}


def regrade(observed: dict, bound: dict, replacement: dict, subject: str) -> dict:
    """Re-evaluate the single failed finite comparison, retaining the original sealed observation."""
    if not confirmation.role_is_comparable(contract_measurement_role(bound)):
        raise ValueError("Cannot regrade a search_only measurement")
    failure = observed["failed_comparison"]
    if (not authenticated_measurement(observed, admitted_contract=bound) or failure["subject"] != subject
            or observed["status"] != "numerical_rejected" or failure["other_checks_passed"] is not True
            or observed.get("cleanup_confirmed") is not True):
        raise ValueError("Cannot regrade a safety failure or unrelated measurement")
    passed = failure["absolute_error"] <= replacement["comparison_rules"][subject]["tolerance"]
    result = {"measurement_ref": canonical_sha256(observed), "contract_sha256": canonical_sha256(replacement),
              "subject": subject, "quality_passed": passed,
              "needs_remeasurement": passed and (
                  not observed.get("paired_samples")
                  or observed.get("profiled") is not False
                  or confirmation.role_is_final(contract_measurement_role(bound))
              )}
    if passed and not result["needs_remeasurement"]:
        # Score the immutable samples under the approved policy. This is a grade, never a second terminal shot.
        graded = {**observed, "status": "measured", "quality_passed": True,
                  "contract_sha256": result["contract_sha256"], "comparison_policy_digest": replacement["comparison_policy_digest"]}
        graded.pop("failed_comparison")
        grading = {**bound, "contract_sha256": result["contract_sha256"],
                   "comparison_policy_digest": replacement["comparison_policy_digest"],
                   "authenticated_receipts": {observed["op_id"]: canonical_sha256(graded)}}
        result["verified_gain"] = is_promotion_eligible_measurement(graded, admitted_contract=grading)
    return result


def should_skip_milestone_review(
    *,
    purpose: str,
    admitted_optimization_sprint: bool,
    round_end_head: str | None,
    incumbent_commit: str | None,
    has_held_challenge: bool,
    is_final_delivery: bool,
    needs_reconciliation: bool,
    workspace_clean: bool,
    measurement_status: str | None = None,
    verified_gain: bool | None = None,
    has_contradictory_controls: bool = False,
    has_optimization_risk_flags: bool = False,
    custody_verified: bool = False,
    is_cold_final: bool = False,
) -> bool:
    """Bypass LLM review only for clean zero-diff trials or deterministic non-advancing milestones."""
    common = (
        admitted_optimization_sprint is True
        and git_oid(incumbent_commit)
        and git_oid(round_end_head)
        and has_held_challenge is False
        and is_final_delivery is False
        and needs_reconciliation is False
        and workspace_clean is True
    )
    if not common:
        return False
    if purpose == "trial":
        return round_end_head == incumbent_commit
    if purpose == "milestone":
        deterministic_non_advance = (
            measurement_status in ("oom", "numerical_rejected")
            or (measurement_status == "measured" and verified_gain is False)
        )
        return (
            custody_verified is True
            and round_end_head != incumbent_commit
            and deterministic_non_advance
            and has_contradictory_controls is False
            and has_optimization_risk_flags is False
            and is_cold_final is False
        )
    return False


_MAX_RISK_FLAGS = 20
_PRIVATE_ATEN_RE = re.compile(
    r"\b(?:torch\.ops\.aten\._\w+|torch\._C\._\w+|_scaled_dot_product_(?:flash|efficient|cudnn|math)_attention(?:_backward)?)\b"
)
_DYNAMIC_SCALER_RE = re.compile(
    r"\b(?:GradScaler|DynamicLossScaler|grad_scaler|unscale_|found_inf|check_overflow|is_overflow|isfinite)\b"
)
_NAMED_FIXED_SCALE_RE = re.compile(
    r"\b(?:loss_scale|grad_scale|backward_scale)\s*=\s*([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)\b",
    re.IGNORECASE,
)
_GENERIC_FIXED_SCALE_RE = re.compile(
    r"\bscale\s*=\s*([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)\b",
    re.IGNORECASE,
)
_INLINE_LOSS_SCALE_BWD_RE = re.compile(
    r"\bloss\s*(?:\*|\.mul\s*\()\s*([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)\s*\)?\s*\.\s*backward\s*\(",
    re.IGNORECASE,
)
_EVAL_DEF_RE = re.compile(r"\bdef\s+(?:forward_eval|eval_forward)\s*\(")
_MODE_BRANCH_RE = re.compile(r"\bif\s+(?:not\s+)?(?:self\.training|eval_mode|is_eval|in_eval|training_mode)\b")
_PATH_SWITCH_CUE_RE = re.compile(
    r"\b(?:run_train_step|train_step|forward_eval|eval_forward|dtype|float32|float16|bfloat16|fp32|fp16|bf16|fp8|autocast|kernel|triton|flash|sdpa|aten)\b"
    r"|\.(?:float|half|bfloat16)\s*\(",
    re.IGNORECASE,
)


def _has_fixed_loss_scale(code: str, *, has_backward: bool) -> bool:
    for pattern, floor in ((_NAMED_FIXED_SCALE_RE, 2.0), (_INLINE_LOSS_SCALE_BWD_RE, 2.0)):
        if (m := pattern.search(code)) and float(m.group(1)) >= floor:
            return True
    if m := _GENERIC_FIXED_SCALE_RE.search(code):
        val = float(m.group(1))
        return val >= 16.0 or (has_backward and val >= 2.0)
    return False


def _diff_added_lines_by_file(diff_text: str) -> list[list[str]]:
    groups: list[list[str]] = []
    current: list[str] | None = None
    for raw in diff_text.splitlines():
        if raw.startswith("diff --git "):
            current = []
            groups.append(current)
            continue
        if raw.startswith("+++ "):
            if current is None or current:
                current = []
                groups.append(current)
            continue
        if not raw.startswith("+"):
            continue
        code = re.sub(r"\s+#.*$", "", raw[1:].strip())
        if code and not code.startswith(("#", "//", "/*", "*")):
            if current is None:
                current = []
                groups.append(current)
            current.append(code)
    return [lines for lines in groups if lines]


def scan_optimization_risk_flags(diff_text: str) -> list[dict[str, str]]:
    """Deterministically flag high-risk optimization patterns on added diff lines per file (advisory only)."""
    if not isinstance(diff_text, str) or not diff_text:
        return []
    flags: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _emit(code_id: str, line: str, summary: str) -> None:
        snippet = line[:200]
        if len(flags) < _MAX_RISK_FLAGS and (code_id, snippet) not in seen:
            seen.add((code_id, snippet))
            flags.append({"code": code_id, "line": snippet, "summary": summary})

    for added in _diff_added_lines_by_file(diff_text):
        joined = "\n".join(added)
        has_dynamic_scaler = bool(_DYNAMIC_SCALER_RE.search(joined))
        has_path_cue = bool(_PATH_SWITCH_CUE_RE.search(joined))
        has_backward = "backward" in joined
        for line in added:
            if _PRIVATE_ATEN_RE.search(line):
                _emit("private_aten_internal_op", line,
                      "Private ATen/C++ internal op call; justify ABI/numerical stability and parity coverage.")
            if not has_dynamic_scaler and _has_fixed_loss_scale(line, has_backward=has_backward):
                _emit("unguarded_fixed_loss_scale", line,
                      "Fixed loss/grad scale without GradScaler or overflow guard; verify grad finiteness and multi-step stability.")
            if _EVAL_DEF_RE.search(line) or (has_path_cue and _MODE_BRANCH_RE.search(line)):
                _emit("train_eval_path_divergence", line,
                      "Train-vs-eval path/precision fork; verify timed training step matches parity-checked path.")
    return flags
