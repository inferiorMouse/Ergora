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
import sys
from collections.abc import Iterable, Mapping, Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any

VALID_ROLES = frozenset({"search_only", "comparable", "final"})
SUPPORTED_MODALITIES = frozenset({"text", "vlm", "asr", "diffusion"})
MAX_PAIRED_SAMPLES = 128
MAX_SAFE_SAMPLE_INT = (1 << 53) - 1
MAX_SAFE_SAMPLE_FLOAT = float(MAX_SAFE_SAMPLE_INT)


def _as_nonempty_str(value: object) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _sanitize_reason(text: str, *, max_len: int = 200) -> str:
    cleaned = " ".join(ch if ch.isprintable() else " " for ch in str(text))
    collapsed = " ".join(cleaned.split())
    return (collapsed[:max_len].strip()) or "unspecified_reason"


def _safe_float(value: object) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        converted = float(value)
    except OverflowError:
        return None
    return converted if math.isfinite(converted) else None


def _is_finite_number(value: object) -> bool:
    return _safe_float(value) is not None


def _is_nonneg_number(value: object) -> bool:
    converted = _safe_float(value)
    return converted is not None and converted >= 0.0


def _is_positive_number(value: object) -> bool:
    converted = _safe_float(value)
    return converted is not None and converted > 0.0


def _is_safe_nonneg_sample(value: object) -> bool:
    if type(value) is int:
        return 0 <= value <= MAX_SAFE_SAMPLE_INT
    if type(value) is float:
        return math.isfinite(value) and 0.0 <= value <= MAX_SAFE_SAMPLE_FLOAT
    return False


def _is_safe_positive_sample(value: object) -> bool:
    if type(value) is int:
        return 0 < value <= MAX_SAFE_SAMPLE_INT
    if type(value) is float:
        return math.isfinite(value) and 0.0 < value <= MAX_SAFE_SAMPLE_FLOAT
    return False


def _safe_mean(values: Sequence[float]) -> float | None:
    if not values:
        return None
    try:
        total = math.fsum(values)
        mean = total / float(len(values))
    except OverflowError:
        return None
    return mean if math.isfinite(mean) else None


def compute_ttft_ms(submit_ms: float, first_token_ms: float) -> float:
    """Compute time-to-first-token from client submission including queueing."""
    sub = _safe_float(submit_ms)
    first = _safe_float(first_token_ms)
    if sub is None or first is None:
        raise ValueError("TTFT timestamps must be finite numbers")
    delta = first - sub
    if not math.isfinite(delta) or delta < 0.0:
        raise ValueError("first_token_ms cannot precede submit_ms")
    return delta


def compute_tpot_ms(first_token_ms: float, last_token_ms: float, output_tokens: int) -> float | None:
    """Compute time-per-output-token; undefined (None) for singleton or empty outputs."""
    if type(output_tokens) is not int or output_tokens < 0:
        raise ValueError("output_tokens must be a non-negative integer")
    first = _safe_float(first_token_ms)
    last = _safe_float(last_token_ms)
    if first is None or last is None:
        raise ValueError("TPOT timestamps must be finite numbers")
    span = last - first
    if not math.isfinite(span) or span < 0.0:
        raise ValueError("last_token_ms cannot precede first_token_ms")
    if output_tokens <= 1:
        return None
    rate = span / float(output_tokens - 1)
    if not math.isfinite(rate):
        raise ValueError("TPOT overflow")
    return rate


def percentile(values: Sequence[float], q: float) -> float:
    """Deterministic nearest-rank percentile over non-empty finite values."""
    if not values:
        raise ValueError("Cannot compute percentile of an empty sequence")
    qf = _safe_float(q)
    if qf is None or not (0.0 < qf <= 100.0):
        raise ValueError("Percentile q must satisfy 0 < q <= 100")
    cleaned: list[float] = []
    for raw in values:
        val = _safe_float(raw)
        if val is None:
            raise ValueError("Percentile inputs must be finite")
        cleaned.append(val)
    cleaned.sort()
    rank = max(1, math.ceil((qf / 100.0) * len(cleaned)))
    return cleaned[min(rank, len(cleaned)) - 1]


def exact_paired_median_ci(
    paired_samples: Sequence[Sequence[float]],
    *,
    direction: str = "at_least",
) -> dict[str, Any] | None:
    """Report-only exact nonparametric paired order-statistic 95% CI (N >= 6 only).

    Uses exact integer binomial tail comparisons and guarded floating-point
    conversions so extreme ratios or large N never raise OverflowError or emit inf.
    """
    if direction not in ("at_least", "at_most"):
        raise ValueError("direction must be 'at_least' or 'at_most'")
    n = len(paired_samples)
    if n < 6:
        return None
    ratios: list[float] = []
    for pair in paired_samples:
        if len(pair) != 2:
            return None
        base = _safe_float(pair[0])
        cand = _safe_float(pair[1])
        if base is None or cand is None or base <= 0.0 or cand <= 0.0:
            return None
        try:
            ratio = cand / base if direction == "at_least" else base / cand
        except OverflowError:
            return None
        if not math.isfinite(ratio) or ratio <= 0.0:
            return None
        ratios.append(ratio)
    ratios.sort()

    # Exact integer test: 2 * tail_sum / 2**n <= 0.05  <=>  40 * tail_sum <= 2**n.
    limit = 1 << n
    tail_sum = 0
    best_k = 0
    best_tail_sum = 0
    for k in range(1, (n // 2) + 1):
        tail_sum += math.comb(n, k - 1)
        if tail_sum * 40 <= limit:
            best_k = k
            best_tail_sum = tail_sum
        else:
            break
    if best_k == 0:
        return None

    mid = n // 2
    if n % 2 == 1:
        median_ratio = ratios[mid]
    else:
        lo, hi = ratios[mid - 1], ratios[mid]
        median_ratio = lo + (hi - lo) / 2.0

    ci_low = ratios[best_k - 1]
    ci_high = ratios[n - best_k]
    alpha = float(Fraction(2 * best_tail_sum, limit))
    coverage = 1.0 - alpha
    if not all(math.isfinite(v) for v in (median_ratio, ci_low, ci_high, coverage)):
        return None
    return {
        "n_pairs": n,
        "order_index": best_k,
        "median_ratio": median_ratio,
        "ci_low": ci_low,
        "ci_high": ci_high,
        "coverage": coverage,
        "report_only": True,
    }


def summarize_bucket_requests(
    requests: Sequence[Mapping[str, Any]],
    *,
    window_seconds: float,
    slo_limits: Mapping[str, Any],
    request_timeout_s: float | None = None,
) -> dict[str, Any]:
    """Summarize raw request-level serving records into authoritative bucket SLA metrics."""
    win = _safe_float(window_seconds)
    if win is None or win <= 0.0:
        raise ValueError("window_seconds must be positive")
    timeout_ms: float | None = None
    if request_timeout_s is not None:
        timeout_val = _safe_float(request_timeout_s)
        if timeout_val is None or timeout_val <= 0.0:
            raise ValueError("request_timeout_s must be positive when specified")
        timeout_ms = timeout_val * 1000.0
        if not math.isfinite(timeout_ms):
            raise ValueError("request_timeout_s overflow")

    if not isinstance(requests, Sequence) or isinstance(requests, str | bytes):
        raise ValueError("requests must be a sequence of request records")
    total = len(requests)
    if total == 0:
        raise ValueError("Bucket requires at least one request record")

    completed = 0
    failed = 0
    deadline_exceeded = 0
    good = 0
    singleton_count = 0
    itl_missing_count = 0
    itl_inconsistent_count = 0
    total_output_tokens = 0
    ttfts: list[float] = []
    tpots: list[float] = []
    itls: list[float] = []

    req_max_ttft = _safe_float(slo_limits.get("max_ttft_p99_ms"))
    req_max_tpot = _safe_float(slo_limits.get("max_tpot_p95_ms"))
    req_max_itl = _safe_float(slo_limits.get("max_itl_p99_ms"))

    for rec in requests:
        if not isinstance(rec, Mapping):
            raise ValueError("Each request record must be a mapping")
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
        elapsed_ms = float(rec["last_token_ms"]) - float(rec["submit_ms"])
        if not math.isfinite(elapsed_ms) or elapsed_ms < 0.0:
            raise ValueError("last_token_ms cannot precede submit_ms")
        if timeout_ms is not None and elapsed_ms > timeout_ms:
            failed += 1
            deadline_exceeded += 1
            continue

        completed += 1
        total_output_tokens += output_tokens
        ttfts.append(ttft)
        if tpot is None:
            singleton_count += 1
        else:
            tpots.append(tpot)

        raw_itls = rec.get("itl_ms")
        req_worst_itl = 0.0
        has_complete_itl = True
        if output_tokens >= 2:
            decode_span_ms = float(rec["last_token_ms"]) - float(rec["first_token_ms"])
            if (
                raw_itls is None
                or not isinstance(raw_itls, list)
                or len(raw_itls) != output_tokens - 1
                or not all(_is_nonneg_number(v) for v in raw_itls)
            ):
                has_complete_itl = False
                itl_missing_count += 1
            else:
                parsed_itls = [float(v) for v in raw_itls]
                itl_sum_ms = math.fsum(parsed_itls)
                if output_tokens == 2:
                    # For a 2-token completion, the single ITL interval IS decode_span_ms.
                    span_tol = 1e-9 * max(1.0, decode_span_ms)
                    if not math.isfinite(itl_sum_ms) or abs(parsed_itls[0] - decode_span_ms) > span_tol:
                        has_complete_itl = False
                        itl_inconsistent_count += 1
                    else:
                        itls.append(decode_span_ms)
                        req_worst_itl = decode_span_ms
                else:
                    span_tol = max(1e-3, 1e-3 * decode_span_ms)
                    if not math.isfinite(itl_sum_ms) or abs(itl_sum_ms - decode_span_ms) > span_tol:
                        has_complete_itl = False
                        itl_inconsistent_count += 1
                    else:
                        gap = decode_span_ms - itl_sum_ms
                        effective_itls = list(parsed_itls)
                        if gap > 0.0:
                            max_idx = max(range(len(effective_itls)), key=effective_itls.__getitem__)
                            effective_itls[max_idx] += gap
                        itls.extend(effective_itls)
                        req_worst_itl = max(effective_itls)
        elif raw_itls not in (None, []):
            raise ValueError("Singleton output cannot have inter-token latencies")

        meets_ttft = req_max_ttft is None or ttft <= req_max_ttft
        meets_tpot = req_max_tpot is None or tpot is None or tpot <= req_max_tpot
        meets_itl = req_max_itl is None or output_tokens == 1 or (has_complete_itl and req_worst_itl <= req_max_itl)
        if meets_ttft and meets_tpot and meets_itl:
            good += 1

    return {
        "total_requests": total,
        "completed_requests": completed,
        "failed_or_timed_out": failed,
        "deadline_exceeded_count": deadline_exceeded,
        "error_timeout_rate": failed / float(total),
        "good_requests": good,
        "goodput_rps": good / win,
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
        "itl_missing_count": itl_missing_count,
        "itl_inconsistent_count": itl_inconsistent_count,
        "total_output_tokens": total_output_tokens,
        "total_tokens_per_s": total_output_tokens / win,
    }


def _values_conflict(supplied: Any, computed: Any) -> bool:
    if supplied is None or computed is None:
        return supplied is not computed
    s_num = _safe_float(supplied)
    c_num = _safe_float(computed)
    if s_num is not None and c_num is not None:
        return not math.isclose(s_num, c_num, rel_tol=1e-9, abs_tol=1e-9)
    return supplied != computed


def evaluate_bucket_slo(
    bucket_name: str,
    observed: Mapping[str, Any],
    limits: Mapping[str, Any],
    *,
    request_timeout_s: float | None = None,
) -> dict[str, Any]:
    """Evaluate one serving bucket against hard per-bucket SLA floors."""
    for key, val in observed.items():
        if isinstance(val, float) and not math.isfinite(val):
            raise ValueError(f"Non-finite float in bucket field {key}")

    failures: list[str] = []
    if "requests" in observed:
        if "window_seconds" not in observed:
            raise ValueError("Raw bucket requests require window_seconds")
        effective_timeout = limits.get("request_timeout_s", request_timeout_s)
        summary = summarize_bucket_requests(
            observed["requests"],
            window_seconds=observed["window_seconds"],
            slo_limits=limits,
            request_timeout_s=effective_timeout,
        )
        # Raw computed metrics are strictly authoritative; reject conflicting supplied summaries.
        for key, computed_val in summary.items():
            if key in observed and _values_conflict(observed[key], computed_val):
                failures.append(f"conflicting_summary:{key}")
        metrics = {
            **{k: v for k, v in observed.items() if k != "requests" and k not in summary},
            **summary,
        }
    else:
        metrics = dict(observed)

    min_samples = limits.get("min_samples", 1)
    total_requests = metrics.get("total_requests")
    completed = metrics.get("completed_requests")
    failed_count = metrics.get("failed_or_timed_out")
    singletons = metrics.get("singleton_output_count")
    defined_count = metrics.get("tpot_defined_count")

    if type(total_requests) is not int or total_requests < min_samples:
        failures.append(f"insufficient_samples:{total_requests}<{min_samples}")

    request_counts_ok = False
    error_rate_consistent = True
    if (
        type(total_requests) is int
        and total_requests > 0
        and type(completed) is int
        and completed >= 0
        and type(failed_count) is int
        and failed_count >= 0
    ):
        if completed + failed_count != total_requests:
            failures.append("inconsistent_request_counts")
        else:
            request_counts_ok = True
            derived_error_rate = failed_count / float(total_requests)
            if "error_timeout_rate" in metrics:
                supplied_rate = _safe_float(metrics["error_timeout_rate"])
                if supplied_rate is None or not math.isclose(supplied_rate, derived_error_rate, rel_tol=1e-9, abs_tol=1e-9):
                    failures.append("conflicting_error_timeout_rate")
                    error_rate_consistent = False
            metrics["error_timeout_rate"] = derived_error_rate
    else:
        failures.append("missing_or_invalid_request_counts")

    goodput = _safe_float(metrics.get("goodput_rps"))
    min_goodput = _safe_float(limits.get("min_goodput_rps"))
    if goodput is None or goodput <= 0.0:
        failures.append("zero_goodput_bucket")
    elif min_goodput is not None and goodput < min_goodput:
        failures.append(f"goodput_rps:{goodput}<{min_goodput}")

    error_rate_ok = error_rate_consistent
    for metric_key, limit_key in (
        ("ttft_p50_ms", "max_ttft_p50_ms"),
        ("ttft_p95_ms", "max_ttft_p95_ms"),
        ("ttft_p99_ms", "max_ttft_p99_ms"),
        ("error_timeout_rate", "max_error_timeout_rate"),
        ("peak_hbm_gib", "max_peak_hbm_gib"),
    ):
        raw_limit = limits.get(limit_key)
        if raw_limit is None:
            continue
        limit = _safe_float(raw_limit)
        if limit is None:
            failures.append(f"invalid_limit:{limit_key}")
            if metric_key == "error_timeout_rate":
                error_rate_ok = False
            continue
        val = _safe_float(metrics.get(metric_key))
        if val is None or val < 0.0:
            failures.append(f"missing_{metric_key}")
            if metric_key == "error_timeout_rate":
                error_rate_ok = False
        elif val > limit:
            failures.append(f"{metric_key}:{val}>{limit}")
            if metric_key == "error_timeout_rate":
                error_rate_ok = False

    counts_reconciled = False
    if (
        request_counts_ok
        and error_rate_ok
        and type(completed) is int
        and completed > 0
        and type(singletons) is int
        and singletons >= 0
        and type(defined_count) is int
        and defined_count >= 0
    ):
        if singletons + defined_count != completed:
            failures.append("inconsistent_output_token_counts")
        else:
            counts_reconciled = True
    elif (
        type(completed) is int
        and type(singletons) is int
        and type(defined_count) is int
        and singletons + defined_count != completed
    ):
        failures.append("inconsistent_output_token_counts")
    all_singletons = counts_reconciled and defined_count == 0 and singletons == completed

    tpot_limit = _safe_float(limits.get("max_tpot_p95_ms"))
    tpot_status = "evaluated"
    if limits.get("max_tpot_p95_ms") is not None:
        tpot_val = _safe_float(metrics.get("tpot_p95_ms"))
        if tpot_limit is None:
            failures.append("invalid_limit:max_tpot_p95_ms")
        elif metrics.get("tpot_p95_ms") is None and all_singletons:
            tpot_status = "undefined_singleton_outputs"
        elif tpot_val is None or tpot_val < 0.0:
            failures.append("missing_tpot_p95_ms")
        elif tpot_val > tpot_limit:
            failures.append(f"tpot_p95_ms:{tpot_val}>{tpot_limit}")

    itl_inconsistent = metrics.get("itl_inconsistent_count", 0)
    if type(itl_inconsistent) is int and itl_inconsistent > 0:
        failures.append(f"inconsistent_itl_span:{itl_inconsistent}")

    itl_limit = _safe_float(limits.get("max_itl_p99_ms"))
    itl_status = "evaluated"
    if limits.get("max_itl_p99_ms") is not None:
        itl_missing = metrics.get("itl_missing_count", 0)
        itl_val = _safe_float(metrics.get("itl_p99_ms"))
        if itl_limit is None:
            failures.append("invalid_limit:max_itl_p99_ms")
        elif type(itl_missing) is int and itl_missing > 0:
            failures.append(f"incomplete_itl_evidence:{itl_missing}")
        elif type(itl_inconsistent) is int and itl_inconsistent > 0:
            itl_status = "inconsistent"
        elif metrics.get("itl_p99_ms") is None and all_singletons:
            itl_status = "undefined_singleton_outputs"
        elif itl_val is None or itl_val < 0.0:
            failures.append("missing_itl_p99_ms")
        elif itl_val > itl_limit:
            failures.append(f"itl_p99_ms:{itl_val}>{itl_limit}")

    if limits.get("min_total_tokens_per_s") is not None:
        min_tok_s = _safe_float(limits.get("min_total_tokens_per_s"))
        tok_s = _safe_float(metrics.get("total_tokens_per_s"))
        if min_tok_s is None:
            failures.append("invalid_limit:min_total_tokens_per_s")
        elif tok_s is None or tok_s < 0.0:
            failures.append("missing_total_tokens_per_s")
        elif tok_s < min_tok_s:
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
            kl = _safe_float(observed.get("logit_kl"))
            heldout = _safe_float(observed.get("heldout_score"))
            max_kl = _safe_float(policy.get("max_logit_kl"))
            min_heldout = _safe_float(policy.get("min_heldout_score"))
            if parity is None and observed.get("logit_kl") is None:
                incomplete = True
                reasons.append("missing_text_parity_or_logit_kl")
            elif parity is not True:
                if kl is None or kl < 0.0 or max_kl is None:
                    incomplete = True
                    reasons.append("missing_logit_kl")
                elif kl > max_kl:
                    reasons.append(f"logit_kl:{kl}>{max_kl}")
            if heldout is None or heldout < 0.0 or min_heldout is None:
                incomplete = True
                reasons.append("missing_heldout_score")
            elif heldout < min_heldout:
                reasons.append(f"heldout_score:{heldout}<{min_heldout}")
        elif modality == "vlm":
            acc = _safe_float(observed.get("grounded_accuracy"))
            min_acc = _safe_float(policy.get("min_grounded_accuracy"))
            if acc is None or acc < 0.0 or min_acc is None:
                incomplete = True
                reasons.append("missing_grounded_accuracy")
            elif acc < min_acc:
                reasons.append(f"grounded_accuracy:{acc}<{min_acc}")
        elif modality == "asr":
            wer = _safe_float(observed.get("wer"))
            max_wer = _safe_float(policy.get("max_wer"))
            if wer is None or wer < 0.0 or max_wer is None:
                incomplete = True
                reasons.append("missing_wer")
            elif wer > max_wer:
                reasons.append(f"wer:{wer}>{max_wer}")
        elif modality == "diffusion":
            samples = observed.get("matched_seed_samples")
            drift = _safe_float(observed.get("perceptual_drift"))
            max_drift = _safe_float(policy.get("max_perceptual_drift"))
            min_samples = policy.get("min_matched_seed_samples", 1)
            if type(samples) is not int or type(min_samples) is not int or samples < min_samples:
                incomplete = True
                reasons.append(f"insufficient_matched_seed_samples:{samples}<{min_samples}")
            if drift is None or drift < 0.0 or max_drift is None:
                incomplete = True
                reasons.append("missing_perceptual_drift")
            elif drift > max_drift:
                reasons.append(f"perceptual_drift:{drift}>{max_drift}")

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
    policy: Mapping[str, Any] | None,
) -> tuple[bool, list[str], list[list[float]]]:
    """Check screen vs cold-final discipline and extract bounded unique paired blocks."""
    reasons: list[str] = []
    observed_role = evidence.get("measurement_role")
    if not isinstance(observed_role, str) or observed_role not in VALID_ROLES:
        label = _sanitize_reason(observed_role) if isinstance(observed_role, str) else type(observed_role).__name__
        reasons.append(f"invalid_measurement_role:{label}")

    if not isinstance(policy, Mapping):
        reasons.append(f"missing_execution_policy:{requested_role}")
        policy = {}

    if requested_role in ("comparable", "final"):
        cold_policy_ok = (
            policy.get("allow_warm_service") is False
            and policy.get("require_fresh_processes") is True
            and policy.get("require_cache_and_graph_reset") is True
            and policy.get("require_cold_start_separated") is True
            and policy.get("require_no_profiler_in_timed_window") is True
            and type(policy.get("min_independent_blocks")) is int
            and policy["min_independent_blocks"] >= 2
        )
        if not cold_policy_ok:
            reasons.append("incomplete_cold_execution_policy")

        if observed_role == "search_only" or (requested_role == "final" and observed_role != "final"):
            reasons.append("warm_screen_cannot_qualify_final")
        if evidence.get("reused_screen") is not False:
            reasons.append("warm_screen_cannot_qualify_final")
        if evidence.get("warm_service_reused") is not False:
            reasons.append("warm_service_reused_for_cold_final")
        if evidence.get("fresh_arm_processes") is not True:
            reasons.append("missing_fresh_arm_processes")
        if evidence.get("cache_and_graph_reset") is not True:
            reasons.append("missing_cache_and_graph_reset")
        if evidence.get("cold_start_separated") is not True or not _is_nonneg_number(evidence.get("cold_start_ms")):
            reasons.append("cold_start_not_separated")
        if evidence.get("profiler_enabled_in_timed_window") is not False:
            reasons.append("profiler_enabled_or_unknown_in_timed_window")
    else:
        screen_policy_ok = (
            policy.get("require_cache_isolation") is True
            and type(policy.get("min_independent_blocks")) is int
            and policy["min_independent_blocks"] >= 1
        )
        if not screen_policy_ok:
            reasons.append("incomplete_screen_execution_policy")
        if evidence.get("cache_isolated") is not True:
            reasons.append("screen_cache_not_isolated")

    raw_blocks = evidence.get("paired_blocks")
    raw_min = policy.get("min_independent_blocks")
    min_blocks = raw_min if type(raw_min) is int and raw_min >= 1 else (2 if requested_role in ("comparable", "final") else 1)
    paired_samples: list[list[float]] = []
    if not isinstance(raw_blocks, list) or len(raw_blocks) < min_blocks:
        reasons.append(f"insufficient_independent_blocks:{0 if not isinstance(raw_blocks, list) else len(raw_blocks)}<{min_blocks}")
    else:
        if len(raw_blocks) > MAX_PAIRED_SAMPLES:
            reasons.append(f"too_many_independent_blocks:{len(raw_blocks)}>{MAX_PAIRED_SAMPLES}")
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
                continue
            if not (_is_safe_nonneg_sample(base_val) and _is_safe_nonneg_sample(cand_val)):
                reasons.append(f"sample_exceeds_safe_bound:{idx}")
                continue
            paired_samples.append([float(base_val), float(cand_val)])

    # Deduplicate reasons while preserving order.
    deduped = list(dict.fromkeys(reasons))
    return not deduped, deduped, paired_samples


def evaluate_serving_run(
    contract: Mapping[str, Any],
    evidence: Mapping[str, Any],
    *,
    requested_role: str = "final",
) -> dict[str, Any]:
    """Evaluate a serving optimization arm against frozen SLO, quality, cold-final, and cleanup gates."""
    if requested_role not in VALID_ROLES:
        raise ValueError(f"requested_role must be one of {sorted(VALID_ROLES)}")

    # Evaluate teardown first so unconfirmed cleanup is never lost behind malformed evidence.
    ev: Mapping[str, Any] = evidence if isinstance(evidence, Mapping) else {}
    cleanup = evaluate_cleanup(ev.get("teardown"))

    primary = contract["primary_metric"]
    direction = primary["direction"]
    if direction not in ("at_least", "at_most"):
        raise ValueError("primary_metric.direction must be 'at_least' or 'at_most'")

    exec_policies = contract.get("execution_policy")
    role_policy = exec_policies.get(requested_role) if isinstance(exec_policies, Mapping) else None
    exec_ok, exec_reasons, paired_samples = _evaluate_execution_discipline(requested_role, ev, role_policy)
    if not isinstance(evidence, Mapping):
        exec_ok = False
        exec_reasons = ["malformed_evidence_not_mapping", *exec_reasons]

    frozen_env = contract.get("frozen_environment") if isinstance(contract.get("frozen_environment"), Mapping) else {}
    default_timeout_s = frozen_env.get("request_timeout_s")

    required_buckets = contract.get("buckets", {})
    observed_buckets = ev.get("buckets") if isinstance(ev.get("buckets"), Mapping) else {}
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
        try:
            evaluated = evaluate_bucket_slo(
                name, observed_buckets[name], limits, request_timeout_s=default_timeout_s,
            )
        except (ValueError, KeyError, TypeError, OverflowError) as error:
            evaluated = {
                "bucket": name,
                "modality": limits.get("modality"),
                "passed": False,
                "failures": [f"malformed_bucket_evidence:{error}"],
                "tpot_status": "error",
                "itl_status": "error",
                "metrics": {},
            }
        bucket_results[name] = evaluated
        if not evaluated["passed"]:
            failed_buckets.append(name)
        hbm = _safe_float(evaluated["metrics"].get("peak_hbm_gib"))
        if hbm is not None and hbm >= 0.0:
            peak_hbms.append(hbm)

    sla_passed = bool(required_buckets) and not missing_buckets and not failed_buckets
    oracles = evaluate_modality_oracles(
        required_modalities,
        ev.get("modality_oracles"),
        contract.get("modality_oracles", {}),
    )
    quality_passed = oracles["passed"]

    baseline_mean: float | None = None
    candidate_mean: float | None = None
    improved = False
    has_zero_primary = False
    has_nonpositive_baseline = False
    if paired_samples:
        baseline_mean = _safe_mean([pair[0] for pair in paired_samples])
        candidate_mean = _safe_mean([pair[1] for pair in paired_samples])
        has_zero_primary = any(pair[1] <= 0.0 for pair in paired_samples)
        has_nonpositive_baseline = any(pair[0] <= 0.0 for pair in paired_samples)
        if (
            not has_zero_primary
            and not has_nonpositive_baseline
            and baseline_mean is not None
            and candidate_mean is not None
        ):
            improved = candidate_mean > baseline_mean if direction == "at_least" else candidate_mean < baseline_mean

    median_ci = (
        exact_paired_median_ci(paired_samples, direction=direction)
        if (not has_zero_primary and not has_nonpositive_baseline)
        else None
    )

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
    if has_nonpositive_baseline:
        reasons.append("nonpositive_baseline_sample")
    if paired_samples and not has_zero_primary and not has_nonpositive_baseline and not improved:
        reasons.append("primary_metric_not_improved")

    comparable_valid = (
        requested_role in ("comparable", "final")
        and cleanup["cleanup_confirmed"]
        and exec_ok
        and sla_passed
        and quality_passed
        and bool(paired_samples)
        and not has_zero_primary
        and not has_nonpositive_baseline
    )

    # Precedence: unconfirmed cleanup requires recovery; missing required buckets/oracles are inconclusive;
    # any SLA/quality/execution/zero-goodput failure rejects even when aggregate mean improved.
    if cleanup["recovery_required"]:
        verdict = "recovery_required"
        qualified = False
    elif missing_buckets or oracles["status"] == "inconclusive":
        verdict = "inconclusive"
        qualified = False
    elif not exec_ok or not sla_passed or not quality_passed or has_zero_primary or has_nonpositive_baseline or not improved:
        verdict = "rejected"
        qualified = False
    elif requested_role == "search_only":
        verdict = "screen_passed"
        qualified = False
    else:
        verdict = "qualified"
        qualified = True

    cold_start_ms = _safe_float(ev.get("cold_start_ms"))
    fallback_hbm = _safe_float(ev.get("peak_hbm_gib"))
    observed_role = ev.get("measurement_role") if isinstance(ev.get("measurement_role"), str) else None
    binding = {
        "op_id": _as_nonempty_str(ev.get("op_id")),
        "request_sha256": _as_nonempty_str(ev.get("request_sha256")),
        "package_sha256": _as_nonempty_str(ev.get("package_sha256")),
        "candidate_commit": _as_nonempty_str(ev.get("candidate_commit")),
        "comparator_commit": _as_nonempty_str(ev.get("comparator_commit")),
        "workload_digest": _as_nonempty_str(ev.get("workload_digest")),
        "comparison_policy_digest": _as_nonempty_str(ev.get("comparison_policy_digest")),
        "scoring_window_digest": _as_nonempty_str(ev.get("scoring_window_digest")),
    }

    return {
        "schema_version": 1,
        "policy_id": contract.get("policy_id", "inference-serving-slo"),
        "requested_role": requested_role,
        "observed_role": observed_role,
        "verdict": verdict,
        "qualified": qualified,
        "comparable_valid": comparable_valid,
        "recovery_required": cleanup["recovery_required"],
        "cleanup_confirmed": cleanup["cleanup_confirmed"],
        "sla_passed": sla_passed,
        "quality_passed": quality_passed,
        "improved": improved,
        "binding": binding,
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
        "cold_start_ms": cold_start_ms,
        "peak_hbm_gib": max(peak_hbms) if peak_hbms else fallback_hbm,
        "reasons": reasons,
    }


def build_ergora_receipt(admitted_contract: Mapping[str, Any], verdict: Mapping[str, Any]) -> dict[str, Any]:
    """Build an Ergora trial_custody-compatible measurement receipt from a serving verdict.

    Verifies that candidate, comparator, workload, comparison policy, metric, unit,
    and direction in the verdict match the reserved operation before issuing a receipt.
    Comparability (``quality_passed``) reflects execution, SLA, oracle, and cleanup
    validity independently of whether the candidate improved over the baseline.
    """
    primary = verdict.get("primary_metric")
    if not isinstance(primary, Mapping):
        raise ValueError("Verdict missing primary_metric")
    for verdict_key, contract_key in (("name", "metric"), ("unit", "unit"), ("direction", "direction")):
        if primary.get(verdict_key) != admitted_contract.get(contract_key):
            raise ValueError(f"Verdict {verdict_key} ({primary.get(verdict_key)!r}) does not match reserved {contract_key} ({admitted_contract.get(contract_key)!r})")

    binding = verdict.get("binding")
    if not isinstance(binding, Mapping):
        raise ValueError("Verdict missing operation binding metadata")
    for field in (
        "op_id",
        "request_sha256",
        "package_sha256",
        "candidate_commit",
        "comparator_commit",
        "workload_digest",
        "comparison_policy_digest",
        "scoring_window_digest",
    ):
        if not binding.get(field) or binding.get(field) != admitted_contract.get(field):
            raise ValueError(f"Verdict binding {field} does not match reserved operation")

    pairs = primary.get("paired_samples") or []
    valid_pairs = (
        isinstance(pairs, list)
        and 1 <= len(pairs) <= MAX_PAIRED_SAMPLES
        and all(
            isinstance(p, list) and len(p) == 2 and _is_safe_positive_sample(p[0]) and _is_safe_positive_sample(p[1])
            for p in pairs
        )
    )
    if verdict.get("qualified") and not valid_pairs:
        raise ValueError("Qualified verdict paired_samples violate Ergora receipt bounds")

    status = "incomplete" if verdict["verdict"] in ("inconclusive", "recovery_required") else "measured"
    if verdict["verdict"] == "rejected" and verdict.get("failed_oracles"):
        status = "numerical_rejected"

    comparable = bool(verdict.get("comparable_valid") and valid_pairs)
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
        "quality_passed": comparable,
        "cleanup_confirmed": bool(verdict["cleanup_confirmed"]),
        "profiled": False,
        "warning_signatures": [_sanitize_reason(item) for item in verdict.get("reasons", ())],
    }
    peak_hbm = _safe_float(verdict.get("peak_hbm_gib"))
    if peak_hbm is not None and peak_hbm >= 0.0:
        receipt["peak_hbm_gib"] = peak_hbm
    if valid_pairs:
        receipt["paired_samples"] = [[float(p[0]), float(p[1])] for p in pairs]
    return receipt


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify inference serving evidence against a frozen SLO policy.")
    parser.add_argument("--contract", required=True, help="Path to frozen serving policy contract JSON.")
    parser.add_argument("--evidence", required=True, help="Path to serving measurement evidence JSON.")
    parser.add_argument("--role", choices=sorted(VALID_ROLES), default="final",
                        help="Requested evidentiary role (default: final).")
    parser.add_argument("--reservation", default=os.environ.get("ERGORA_MEASUREMENT_CONTRACT"),
                        help="Optional path to Ergora host reservation JSON (emits a validated receipt).")
    args = parser.parse_args(argv)
    contract = json.loads(Path(args.contract).read_text(encoding="utf-8"))
    evidence = json.loads(Path(args.evidence).read_text(encoding="utf-8"))
    verdict = evaluate_serving_run(contract, evidence, requested_role=args.role)
    if args.reservation:
        reservation = json.loads(Path(args.reservation).read_text(encoding="utf-8"))
        try:
            receipt = build_ergora_receipt(reservation, verdict)
        except ValueError as error:
            print(f"inference_verifier: {error}", file=sys.stderr)
            return 2
        print(json.dumps(receipt, indent=2, sort_keys=True, allow_nan=False))
        return 0
    print(json.dumps(verdict, indent=2, sort_keys=True, allow_nan=False))
    return 0 if verdict["verdict"] in ("qualified", "screen_passed") else 1


if __name__ == "__main__":
    sys.exit(main())
