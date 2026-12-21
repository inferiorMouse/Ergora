"""Standalone external serving verifier for Ergora inference-optimization-loop.

Enforces frozen serving SLO bucket floors, modality-specific quality oracles,
warm ``search_only`` screen vs cold fresh-process ``final`` separation, and
owned service/GPU teardown verification without importing Ergora internals.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

VALID_ROLES = frozenset({"search_only", "comparable", "final"})
SUPPORTED_MODALITIES = frozenset({"text", "vlm", "asr", "diffusion"})


def _is_finite_number(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(float(value))


def _is_nonneg_number(value: object) -> bool:
    return _is_finite_number(value) and float(value) >= 0.0  # type: ignore[arg-type]


def _is_positive_number(value: object) -> bool:
    return _is_finite_number(value) and float(value) > 0.0  # type: ignore[arg-type]


def compute_ttft_ms(submit_ms: float, first_token_ms: float) -> float:
    """Compute time-to-first-token from client submission including queueing."""
    if not (_is_finite_number(submit_ms) and _is_finite_number(first_token_ms)):
        raise ValueError("TTFT timestamps must be finite numbers")
    delta = float(first_token_ms) - float(submit_ms)
    if delta < 0.0:
        raise ValueError("first_token_ms cannot precede submit_ms")
    return delta


def compute_tpot_ms(first_token_ms: float, last_token_ms: float, output_tokens: int) -> float | None:
    """Compute time-per-output-token; undefined (None) for singleton or empty outputs."""
    if type(output_tokens) is not int or output_tokens < 0:
        raise ValueError("output_tokens must be a non-negative integer")
    if output_tokens <= 1:
        return None
    if not (_is_finite_number(first_token_ms) and _is_finite_number(last_token_ms)):
        raise ValueError("TPOT timestamps must be finite numbers")
    span = float(last_token_ms) - float(first_token_ms)
    if span < 0.0:
        raise ValueError("last_token_ms cannot precede first_token_ms")
    return span / float(output_tokens - 1)


def percentile(values: Sequence[float], q: float) -> float:
    """Deterministic nearest-rank percentile over non-empty finite values."""
    if not values:
        raise ValueError("Cannot compute percentile of an empty sequence")
    if not _is_finite_number(q) or not (0.0 < float(q) <= 100.0):
        raise ValueError("Percentile q must satisfy 0 < q <= 100")
    cleaned = sorted(float(v) for v in values)
    if not all(math.isfinite(v) for v in cleaned):
        raise ValueError("Percentile inputs must be finite")
    rank = max(1, math.ceil((float(q) / 100.0) * len(cleaned)))
    return cleaned[min(rank, len(cleaned)) - 1]


def exact_paired_median_ci(
    paired_samples: Sequence[Sequence[float]],
    *,
    direction: str = "at_least",
) -> dict[str, Any] | None:
    """Report-only exact nonparametric paired order-statistic 95% CI (N >= 6 only)."""
    if direction not in ("at_least", "at_most"):
        raise ValueError("direction must be 'at_least' or 'at_most'")
    n = len(paired_samples)
    if n < 6:
        return None
    ratios: list[float] = []
    for pair in paired_samples:
        if len(pair) != 2 or not (_is_positive_number(pair[0]) and _is_positive_number(pair[1])):
            return None
        base, cand = float(pair[0]), float(pair[1])
        ratios.append(cand / base if direction == "at_least" else base / cand)
    ratios.sort()
    denom = float(1 << n)
    best_k = 0
    best_alpha = 0.0
    for k in range(1, (n // 2) + 1):
        tail = 2.0 * sum(math.comb(n, j) for j in range(k)) / denom
        if tail <= 0.05:
            best_k = k
            best_alpha = tail
        else:
            break
    if best_k == 0:
        return None
    return {
        "n_pairs": n,
        "order_index": best_k,
        "median_ratio": statistics.median(ratios),
        "ci_low": ratios[best_k - 1],
        "ci_high": ratios[n - best_k],
        "coverage": 1.0 - best_alpha,
        "report_only": True,
    }


def summarize_bucket_requests(
    requests: Sequence[Mapping[str, Any]],
    *,
    window_seconds: float,
    slo_limits: Mapping[str, Any],
) -> dict[str, Any]:
    """Summarize raw request-level serving records into bucket SLA metrics."""
    if not _is_positive_number(window_seconds):
        raise ValueError("window_seconds must be positive")
    total = len(requests)
    if total == 0:
        raise ValueError("Bucket requires at least one request record")

    completed = 0
    failed = 0
    good = 0
    singleton_count = 0
    total_output_tokens = 0
    ttfts: list[float] = []
    tpots: list[float] = []
    itls: list[float] = []

    req_max_ttft = slo_limits.get("max_ttft_p99_ms")
    req_max_tpot = slo_limits.get("max_tpot_p95_ms")
    req_max_itl = slo_limits.get("max_itl_p99_ms")

    for rec in requests:
        status = rec.get("status", "ok")
        if status != "ok" or rec.get("timed_out") is True or rec.get("error"):
            failed += 1
            continue
        output_tokens = rec.get("output_tokens", 0)
        if type(output_tokens) is not int or output_tokens < 1:
            failed += 1
            continue
        ttft = compute_ttft_ms(rec["submit_ms"], rec["first_token_ms"])
        tpot = compute_tpot_ms(rec["first_token_ms"], rec["last_token_ms"], output_tokens)
        completed += 1
        total_output_tokens += output_tokens
        ttfts.append(ttft)
        if tpot is None:
            singleton_count += 1
        else:
            tpots.append(tpot)
        req_itls = rec.get("itl_ms", ())
        req_worst_itl = 0.0
        if req_itls:
            if not isinstance(req_itls, list) or not all(_is_nonneg_number(v) for v in req_itls):
                raise ValueError("itl_ms must be a list of non-negative finite numbers")
            itls.extend(float(v) for v in req_itls)
            req_worst_itl = max(float(v) for v in req_itls)

        meets_ttft = req_max_ttft is None or ttft <= float(req_max_ttft)
        meets_tpot = req_max_tpot is None or tpot is None or tpot <= float(req_max_tpot)
        meets_itl = req_max_itl is None or not req_itls or req_worst_itl <= float(req_max_itl)
        if meets_ttft and meets_tpot and meets_itl:
            good += 1

    return {
        "total_requests": total,
        "completed_requests": completed,
        "failed_or_timed_out": failed,
        "error_timeout_rate": failed / float(total),
        "good_requests": good,
        "goodput_rps": good / float(window_seconds),
        "ttft_p50_ms": percentile(ttfts, 50) if ttfts else None,
        "ttft_p95_ms": percentile(ttfts, 95) if ttfts else None,
        "ttft_p99_ms": percentile(ttfts, 99) if ttfts else None,
        "tpot_p50_ms": percentile(tpots, 50) if tpots else None,
        "tpot_p95_ms": percentile(tpots, 95) if tpots else None,
        "tpot_p99_ms": percentile(tpots, 99) if tpots else None,
        "tpot_defined_count": len(tpots),
        "singleton_output_count": singleton_count,
        "itl_p95_ms": percentile(itls, 95) if itls else None,
        "itl_p99_ms": percentile(itls, 99) if itls else None,
        "total_output_tokens": total_output_tokens,
        "total_tokens_per_s": total_output_tokens / float(window_seconds),
    }


def evaluate_bucket_slo(
    bucket_name: str,
    observed: Mapping[str, Any],
    limits: Mapping[str, Any],
) -> dict[str, Any]:
    """Evaluate one serving bucket against hard per-bucket SLA floors."""
    metrics = dict(observed)
    if "requests" in observed:
        summary = summarize_bucket_requests(
            observed["requests"],
            window_seconds=observed["window_seconds"],
            slo_limits=limits,
        )
        metrics = {**summary, **{k: v for k, v in observed.items() if k != "requests"}}

    failures: list[str] = []
    min_samples = limits.get("min_samples", 1)
    total_requests = metrics.get("total_requests")
    if type(total_requests) is not int or total_requests < min_samples:
        failures.append(f"insufficient_samples:{total_requests}<{min_samples}")

    goodput = metrics.get("goodput_rps")
    if not _is_finite_number(goodput) or float(goodput) <= 0.0:
        failures.append("zero_goodput_bucket")
    elif _is_finite_number(limits.get("min_goodput_rps")) and float(goodput) < float(limits["min_goodput_rps"]):
        failures.append(f"goodput_rps:{goodput}<{limits['min_goodput_rps']}")

    for metric_key, limit_key in (
        ("ttft_p50_ms", "max_ttft_p50_ms"),
        ("ttft_p95_ms", "max_ttft_p95_ms"),
        ("ttft_p99_ms", "max_ttft_p99_ms"),
        ("error_timeout_rate", "max_error_timeout_rate"),
        ("peak_hbm_gib", "max_peak_hbm_gib"),
    ):
        limit = limits.get(limit_key)
        if limit is None:
            continue
        val = metrics.get(metric_key)
        if not _is_nonneg_number(val):
            failures.append(f"missing_{metric_key}")
        elif float(val) > float(limit):
            failures.append(f"{metric_key}:{val}>{limit}")

    singletons = metrics.get("singleton_output_count", 0)
    defined_count = metrics.get("tpot_defined_count")
    all_singletons = type(singletons) is int and singletons > 0 and defined_count in (0, None)

    tpot_limit = limits.get("max_tpot_p95_ms")
    tpot_status = "evaluated"
    if tpot_limit is not None:
        tpot_val = metrics.get("tpot_p95_ms")
        if tpot_val is None and all_singletons:
            tpot_status = "undefined_singleton_outputs"
        elif not _is_nonneg_number(tpot_val):
            failures.append("missing_tpot_p95_ms")
        elif float(tpot_val) > float(tpot_limit):
            failures.append(f"tpot_p95_ms:{tpot_val}>{tpot_limit}")

    itl_limit = limits.get("max_itl_p99_ms")
    itl_status = "evaluated"
    if itl_limit is not None:
        itl_val = metrics.get("itl_p99_ms")
        if itl_val is None and all_singletons:
            itl_status = "undefined_singleton_outputs"
        elif not _is_nonneg_number(itl_val):
            failures.append("missing_itl_p99_ms")
        elif float(itl_val) > float(itl_limit):
            failures.append(f"itl_p99_ms:{itl_val}>{itl_limit}")

    min_tok_s = limits.get("min_total_tokens_per_s")
    if min_tok_s is not None:
        tok_s = metrics.get("total_tokens_per_s")
        if not _is_nonneg_number(tok_s):
            failures.append("missing_total_tokens_per_s")
        elif float(tok_s) < float(min_tok_s):
            failures.append(f"total_tokens_per_s:{tok_s}<{min_tok_s}")

    return {
        "bucket": bucket_name,
        "modality": limits.get("modality"),
        "passed": not failures,
        "failures": failures,
        "tpot_status": tpot_status,
        "itl_status": itl_status,
        "metrics": metrics,
    }


def evaluate_modality_oracles(
    required_modalities: Iterable[str],
    oracle_results: Mapping[str, Any] | None,
    policy_oracles: Mapping[str, Any],
) -> dict[str, Any]:
    """Verify independent quality oracles for every admitted modality."""
    required = sorted(set(required_modalities))
    results = oracle_results if isinstance(oracle_results, Mapping) else {}
    missing: list[str] = []
    failed: list[str] = []
    details: dict[str, dict[str, Any]] = {}

    for modality in required:
        if modality not in SUPPORTED_MODALITIES:
            missing.append(f"{modality}:unsupported_modality")
            details[modality] = {"status": "inconclusive", "reason": "unsupported_modality"}
            continue
        policy = policy_oracles.get(modality)
        observed = results.get(modality)
        if not isinstance(policy, Mapping) or not isinstance(observed, Mapping):
            missing.append(modality)
            details[modality] = {"status": "inconclusive", "reason": "missing_modality_oracle"}
            continue

        reasons: list[str] = []
        incomplete = False
        if modality == "text":
            parity = observed.get("deterministic_parity")
            kl = observed.get("logit_kl")
            heldout = observed.get("heldout_score")
            if parity is None and kl is None:
                incomplete = True
                reasons.append("missing_text_parity_or_logit_kl")
            elif parity is not True:
                if not _is_nonneg_number(kl):
                    incomplete = True
                    reasons.append("missing_logit_kl")
                elif float(kl) > float(policy["max_logit_kl"]):
                    reasons.append(f"logit_kl:{kl}>{policy['max_logit_kl']}")
            if not _is_nonneg_number(heldout):
                incomplete = True
                reasons.append("missing_heldout_score")
            elif float(heldout) < float(policy["min_heldout_score"]):
                reasons.append(f"heldout_score:{heldout}<{policy['min_heldout_score']}")
        elif modality == "vlm":
            acc = observed.get("grounded_accuracy")
            if not _is_nonneg_number(acc):
                incomplete = True
                reasons.append("missing_grounded_accuracy")
            elif float(acc) < float(policy["min_grounded_accuracy"]):
                reasons.append(f"grounded_accuracy:{acc}<{policy['min_grounded_accuracy']}")
        elif modality == "asr":
            wer = observed.get("wer")
            if not _is_nonneg_number(wer):
                incomplete = True
                reasons.append("missing_wer")
            elif float(wer) > float(policy["max_wer"]):
                reasons.append(f"wer:{wer}>{policy['max_wer']}")
        elif modality == "diffusion":
            samples = observed.get("matched_seed_samples")
            drift = observed.get("perceptual_drift")
            min_samples = policy.get("min_matched_seed_samples", 1)
            if type(samples) is not int or samples < min_samples:
                incomplete = True
                reasons.append(f"insufficient_matched_seed_samples:{samples}<{min_samples}")
            if not _is_nonneg_number(drift):
                incomplete = True
                reasons.append("missing_perceptual_drift")
            elif float(drift) > float(policy["max_perceptual_drift"]):
                reasons.append(f"perceptual_drift:{drift}>{policy['max_perceptual_drift']}")

        if incomplete:
            missing.append(modality)
            details[modality] = {"status": "inconclusive", "reasons": reasons}
        elif reasons:
            failed.append(modality)
            details[modality] = {"status": "failed", "reasons": reasons}
        else:
            details[modality] = {"status": "passed", "reasons": []}

    if missing:
        status = "inconclusive"
    elif failed:
        status = "failed"
    else:
        status = "passed"
    return {
        "passed": status == "passed",
        "status": status,
        "missing_oracles": missing,
        "failed_oracles": failed,
        "details": details,
    }


def evaluate_cleanup(teardown: Mapping[str, Any] | None) -> dict[str, Any]:
    """Require positive proof of owned process-group, port, and GPU-context release."""
    if not isinstance(teardown, Mapping):
        return {
            "cleanup_confirmed": False,
            "recovery_required": True,
            "reasons": ["missing_teardown_evidence"],
        }
    reasons: list[str] = []
    uid = teardown.get("owned_service_uid")
    if not isinstance(uid, str) or not uid.strip():
        reasons.append("missing_owned_service_uid")
    if teardown.get("process_group_reaped") is not True:
        reasons.append("process_group_not_reaped")
    if teardown.get("listener_port_released") is not True:
        reasons.append("listener_port_not_released")
    if teardown.get("gpu_contexts_released") is not True:
        reasons.append("gpu_contexts_not_released")
    if teardown.get("foreign_process_touched") is not False:
        reasons.append("foreign_process_touched_or_unknown")
    confirmed = not reasons
    return {
        "cleanup_confirmed": confirmed,
        "recovery_required": not confirmed,
        "reasons": reasons,
    }


def _evaluate_execution_discipline(
    requested_role: str,
    evidence: Mapping[str, Any],
    policy: Mapping[str, Any],
) -> tuple[bool, list[str], list[list[float]]]:
    """Check screen vs cold-final discipline and extract unique independent paired blocks."""
    reasons: list[str] = []
    observed_role = evidence.get("measurement_role")
    if observed_role not in VALID_ROLES:
        reasons.append(f"invalid_measurement_role:{observed_role}")

    if requested_role in ("comparable", "final"):
        if observed_role == "search_only" or evidence.get("reused_screen") is True:
            reasons.append("warm_screen_cannot_qualify_final")
        if policy.get("allow_warm_service") is False and evidence.get("warm_service_reused") is True:
            reasons.append("warm_service_reused_for_cold_final")
        if policy.get("require_fresh_processes") and evidence.get("fresh_arm_processes") is not True:
            reasons.append("missing_fresh_arm_processes")
        if policy.get("require_cache_and_graph_reset") and evidence.get("cache_and_graph_reset") is not True:
            reasons.append("missing_cache_and_graph_reset")
        if policy.get("require_cold_start_separated") and (
            evidence.get("cold_start_separated") is not True or not _is_nonneg_number(evidence.get("cold_start_ms"))
        ):
            reasons.append("cold_start_not_separated")
        if policy.get("require_no_profiler_in_timed_window") and evidence.get("profiler_enabled_in_timed_window") is not False:
            reasons.append("profiler_enabled_or_unknown_in_timed_window")
    elif policy.get("require_cache_isolation") and evidence.get("cache_isolated") is not True:
        reasons.append("screen_cache_not_isolated")

    raw_blocks = evidence.get("paired_blocks")
    min_blocks = int(policy.get("min_independent_blocks", 1))
    paired_samples: list[list[float]] = []
    if not isinstance(raw_blocks, list) or len(raw_blocks) < min_blocks:
        reasons.append(f"insufficient_independent_blocks:{0 if not isinstance(raw_blocks, list) else len(raw_blocks)}<{min_blocks}")
    else:
        seen_ids: set[str] = set()
        for idx, block in enumerate(raw_blocks):
            if not isinstance(block, Mapping):
                reasons.append(f"invalid_paired_block:{idx}")
                continue
            bid = block.get("block_id")
            if not isinstance(bid, str) or not bid.strip():
                reasons.append(f"missing_block_id:{idx}")
            elif bid in seen_ids:
                reasons.append(f"duplicate_block_id:{bid}")
            else:
                seen_ids.add(bid)
            base_val = block.get("baseline")
            cand_val = block.get("candidate")
            if not (_is_nonneg_number(base_val) and _is_nonneg_number(cand_val)):
                reasons.append(f"invalid_block_values:{idx}")
            else:
                paired_samples.append([float(base_val), float(cand_val)])

    return not reasons, reasons, paired_samples


def evaluate_serving_run(
    contract: Mapping[str, Any],
    evidence: Mapping[str, Any],
    *,
    requested_role: str = "final",
) -> dict[str, Any]:
    """Evaluate a serving optimization arm against frozen SLO, quality, cold-final, and cleanup gates."""
    if requested_role not in VALID_ROLES:
        raise ValueError(f"requested_role must be one of {sorted(VALID_ROLES)}")

    primary = contract["primary_metric"]
    direction = primary["direction"]
    if direction not in ("at_least", "at_most"):
        raise ValueError("primary_metric.direction must be 'at_least' or 'at_most'")

    role_policy = contract.get("execution_policy", {}).get(requested_role, {})
    cleanup = evaluate_cleanup(evidence.get("teardown"))
    exec_ok, exec_reasons, paired_samples = _evaluate_execution_discipline(requested_role, evidence, role_policy)

    required_buckets = contract.get("buckets", {})
    observed_buckets = evidence.get("buckets") if isinstance(evidence.get("buckets"), Mapping) else {}
    bucket_results: dict[str, dict[str, Any]] = {}
    missing_buckets: list[str] = []
    failed_buckets: list[str] = []
    peak_hbms: list[float] = []
    required_modalities: set[str] = set(contract.get("required_modalities", ()))

    for name, limits in required_buckets.items():
        if modality := limits.get("modality"):
            required_modalities.add(modality)
        if name not in observed_buckets or not isinstance(observed_buckets[name], Mapping):
            missing_buckets.append(name)
            bucket_results[name] = {"bucket": name, "passed": False, "failures": ["missing_bucket_evidence"]}
            continue
        evaluated = evaluate_bucket_slo(name, observed_buckets[name], limits)
        bucket_results[name] = evaluated
        if not evaluated["passed"]:
            failed_buckets.append(name)
        hbm = evaluated["metrics"].get("peak_hbm_gib")
        if _is_nonneg_number(hbm):
            peak_hbms.append(float(hbm))

    sla_passed = not missing_buckets and not failed_buckets
    oracles = evaluate_modality_oracles(
        required_modalities,
        evidence.get("modality_oracles"),
        contract.get("modality_oracles", {}),
    )
    quality_passed = oracles["passed"]

    baseline_mean: float | None = None
    candidate_mean: float | None = None
    improved = False
    has_zero_primary = False
    if paired_samples:
        baseline_mean = statistics.mean(pair[0] for pair in paired_samples)
        candidate_mean = statistics.mean(pair[1] for pair in paired_samples)
        has_zero_primary = any(pair[1] <= 0.0 for pair in paired_samples)
        if not has_zero_primary and all(pair[0] > 0.0 for pair in paired_samples):
            improved = candidate_mean > baseline_mean if direction == "at_least" else candidate_mean < baseline_mean

    median_ci = exact_paired_median_ci(paired_samples, direction=direction) if not has_zero_primary else None

    reasons: list[str] = []
    reasons.extend(cleanup["reasons"])
    reasons.extend(exec_reasons)
    if missing_buckets:
        reasons.extend(f"missing_bucket:{name}" for name in sorted(missing_buckets))
    for name in sorted(failed_buckets):
        reasons.extend(f"bucket_sla_failed:{name}:{reason}" for reason in bucket_results[name]["failures"])
    if oracles["missing_oracles"]:
        reasons.extend(f"missing_modality_oracle:{item}" for item in oracles["missing_oracles"])
    if oracles["failed_oracles"]:
        reasons.extend(f"failed_modality_oracle:{item}" for item in oracles["failed_oracles"])
    if has_zero_primary:
        reasons.append("zero_primary_goodput")
    elif paired_samples and not improved:
        reasons.append("primary_metric_not_improved")

    # Precedence: unconfirmed cleanup requires recovery; missing required buckets/oracles are inconclusive;
    # any SLA/quality/execution/zero-goodput failure rejects even when aggregate mean improved.
    if cleanup["recovery_required"]:
        verdict = "recovery_required"
        qualified = False
    elif missing_buckets or oracles["status"] == "inconclusive":
        verdict = "inconclusive"
        qualified = False
    elif not exec_ok or not sla_passed or not quality_passed or has_zero_primary or not improved:
        verdict = "rejected"
        qualified = False
    elif requested_role == "search_only":
        verdict = "screen_passed"
        qualified = False
    else:
        verdict = "qualified"
        qualified = True

    return {
        "schema_version": 1,
        "policy_id": contract.get("policy_id", "inference-serving-slo"),
        "requested_role": requested_role,
        "observed_role": evidence.get("measurement_role"),
        "verdict": verdict,
        "qualified": qualified,
        "recovery_required": cleanup["recovery_required"],
        "cleanup_confirmed": cleanup["cleanup_confirmed"],
        "sla_passed": sla_passed,
        "quality_passed": quality_passed,
        "improved": improved,
        "primary_metric": {
            "name": primary["name"],
            "unit": primary["unit"],
            "direction": direction,
            "baseline_mean": baseline_mean,
            "candidate_mean": candidate_mean,
            "paired_samples": paired_samples,
            "median_ci_95": median_ci,
        },
        "bucket_results": bucket_results,
        "missing_buckets": sorted(missing_buckets),
        "failed_buckets": sorted(failed_buckets),
        "oracle_results": oracles["details"],
        "missing_oracles": oracles["missing_oracles"],
        "failed_oracles": oracles["failed_oracles"],
        "cold_start_ms": evidence.get("cold_start_ms"),
        "peak_hbm_gib": max(peak_hbms) if peak_hbms else evidence.get("peak_hbm_gib"),
        "reasons": reasons,
    }


def build_ergora_receipt(admitted_contract: Mapping[str, Any], verdict: Mapping[str, Any]) -> dict[str, Any]:
    """Build an Ergora trial_custody-compatible measurement receipt from a serving verdict.

    A disqualified arm (failed SLA bucket, zero goodput, missing/failed modality oracle,
    reused warm screen, or unconfirmed cleanup) can never produce a promotion-eligible receipt.
    """
    status = "incomplete" if verdict["verdict"] in ("inconclusive", "recovery_required") else "measured"
    if verdict["verdict"] == "rejected" and verdict.get("failed_oracles"):
        status = "numerical_rejected"

    receipt: dict[str, Any] = {
        "run_id": admitted_contract["run_id"],
        "round": admitted_contract["round"],
        "ordinal": admitted_contract["ordinal"],
        "op_id": admitted_contract["op_id"],
        "request_sha256": admitted_contract["request_sha256"],
        "producer_kind": admitted_contract.get("producer_kind", "pinned_local_verifier"),
        "candidate_commit": admitted_contract["candidate_commit"],
        "comparator_commit": admitted_contract["comparator_commit"],
        "package_sha256": admitted_contract["package_sha256"],
        "candidate_ref": admitted_contract["candidate_ref"],
        "workload_digest": admitted_contract["workload_digest"],
        "contract_sha256": admitted_contract["contract_sha256"],
        "evaluator_digest": admitted_contract["evaluator_digest"],
        "hardware_class": admitted_contract["hardware_class"],
        "scoring_window_digest": admitted_contract["scoring_window_digest"],
        "comparison_policy_digest": admitted_contract["comparison_policy_digest"],
        "metric": admitted_contract["metric"],
        "unit": admitted_contract["unit"],
        "direction": admitted_contract["direction"],
        "status": status,
        "quality_passed": bool(verdict["qualified"] and verdict["sla_passed"] and verdict["quality_passed"]),
        "cleanup_confirmed": bool(verdict["cleanup_confirmed"]),
        "profiled": False,
        "warning_signatures": list(verdict.get("reasons", ())),
    }
    if _is_nonneg_number(verdict.get("peak_hbm_gib")):
        receipt["peak_hbm_gib"] = float(verdict["peak_hbm_gib"])
    pairs = verdict.get("primary_metric", {}).get("paired_samples") or []
    if pairs and all(len(p) == 2 and _is_positive_number(p[0]) and _is_positive_number(p[1]) for p in pairs):
        receipt["paired_samples"] = [[float(p[0]), float(p[1])] for p in pairs]
    return receipt


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify inference serving evidence against a frozen SLO contract.")
    parser.add_argument("--contract", default=os.environ.get("ERGORA_MEASUREMENT_CONTRACT"),
                        help="Path to frozen inference contract JSON (or ERGORA_MEASUREMENT_CONTRACT).")
    parser.add_argument("--evidence", required=True, help="Path to serving measurement evidence JSON.")
    parser.add_argument("--role", choices=sorted(VALID_ROLES), default="final",
                        help="Requested evidentiary role (default: final).")
    args = parser.parse_args(argv)
    if not args.contract:
        parser.error("--contract or ERGORA_MEASUREMENT_CONTRACT is required")
    contract = json.loads(Path(args.contract).read_text(encoding="utf-8"))
    evidence = json.loads(Path(args.evidence).read_text(encoding="utf-8"))
    verdict = evaluate_serving_run(contract, evidence, requested_role=args.role)
    print(json.dumps(verdict, indent=2, sort_keys=True, allow_nan=False))
    return 0 if verdict["verdict"] in ("qualified", "screen_passed") else 1


if __name__ == "__main__":
    sys.exit(main())
