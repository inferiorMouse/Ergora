"""Shared numeric and identity checks for paired benchmark and workspace scoring."""

from __future__ import annotations

import math
import re
import statistics
from collections.abc import Sequence
from typing import Any

from ergora.evidence.workspace import evidence_exclusion

_DIGEST = re.compile(r"[a-f0-9]{64}")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/%-]{0,63}")


def _digest(value):
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def _name(value):
    return isinstance(value, str) and _NAME.fullmatch(value) is not None


def _positive(value):
    return type(value) in (float, int) and 0 < value <= 2**53 - 1


def _paired_score(trial):
    pairs = trial.get("paired_samples")
    if (not isinstance(pairs, list) or not 1 <= len(pairs) <= 128 or not _digest(trial.get("window_sha256"))
            or any(not isinstance(pair, list) or len(pair) != 2 or not all(_positive(v) for v in pair) for pair in pairs)):
        raise ValueError("Benchmark requires positive paired baseline and candidate scoring samples")
    return statistics.mean(pair[1] for pair in pairs)


def comparator_score(trial):
    """Mean of the baseline column of validated paired samples."""
    return statistics.mean(pair[0] for pair in trial["paired_samples"])


def measured_workspace_gain(trial: dict, candidate: str, comparator: str | None) -> bool:
    """Apply the same numerical and identity checks to both authorized measurement sources."""
    if not comparator or candidate == comparator:
        return False
    try:
        comparison = trial.get("comparison")
        if (trial.get("measured_candidate") != candidate or trial.get("comparator_commit") != comparator
                or not _name(trial.get("metric")) or not _name(trial.get("unit"))
                or comparison not in ("at_least", "at_most") or trial.get("quality_passed") is not True
                or trial.get("profiled") is not False or evidence_exclusion(trial)):
            return False
        score = _paired_score(trial)
        reference = comparator_score(trial)
        return score > reference if comparison == "at_least" else score < reference
    except (ValueError, RecursionError):
        return False


def _sorted_median(sorted_values: Sequence[float]) -> float:
    """Compute the overflow-safe median of a non-empty sorted sequence of finite floats."""
    n = len(sorted_values)
    mid = n // 2
    if n % 2 == 1:
        return float(sorted_values[mid])
    lo, hi = sorted_values[mid - 1], sorted_values[mid]
    return float(lo + (hi - lo) / 2.0)


def paired_median_ratio_ci(
    pairs: Sequence[Sequence[float | int]],
    *,
    direction: str = "maximize",
) -> dict[str, Any]:
    """Compute a report-only exact nonparametric 95% sign-test CI for paired speed ratios.

    In both directions ratios are oriented so values > 1.0 favor the candidate:
    - ``maximize``: ``candidate / baseline``
    - ``minimize``: ``baseline / candidate``

    Requires independent finite positive pairs. With fewer than 6 pairs no two-sided
    95% sign-test interval exists (2 * C(5, 0) / 2^5 = 0.0625 > 0.05) and the function
    returns ``status="insufficient_pairs"``.
    """
    if direction not in ("maximize", "minimize"):
        raise ValueError("direction must be 'maximize' or 'minimize'")
    if isinstance(pairs, str | bytes) or not isinstance(pairs, Sequence):
        raise ValueError("pairs must be a sequence of positive [baseline, candidate] pairs")
    ratios: list[float] = []
    for pair in pairs:
        if isinstance(pair, str | bytes) or not isinstance(pair, Sequence) or len(pair) != 2:
            raise ValueError("Each paired sample must contain exactly two finite positive numbers")
        baseline, candidate = pair[0], pair[1]
        if (
            type(baseline) not in (int, float)
            or type(candidate) not in (int, float)
            or not math.isfinite(baseline)
            or not math.isfinite(candidate)
            or baseline <= 0
            or candidate <= 0
        ):
            raise ValueError("Paired ratio CI requires finite strictly positive baseline and candidate values")
        ratio = float(candidate) / float(baseline) if direction == "maximize" else float(baseline) / float(candidate)
        if not math.isfinite(ratio) or ratio <= 0:
            raise ValueError("Paired ratio CI produced a non-finite ratio")
        ratios.append(ratio)

    n = len(ratios)
    ratios.sort()
    median_ratio = _sorted_median(ratios) if n else None
    if median_ratio is not None and not math.isfinite(median_ratio):
        raise ValueError("Paired ratio CI produced a non-finite median")
    if n < 6:
        return {
            "method": "paired_sign_order_statistic_95_v1",
            "status": "insufficient_pairs",
            "report_only": True,
            "direction": direction,
            "pair_count": n,
            "achieved_confidence": None,
            "order_statistic_rank": None,
            "lower_ratio": None,
            "upper_ratio": None,
            "median_ratio": median_ratio,
        }

    denom = 1 << n
    cum_comb = 0
    best_k = 0
    best_tail = 0
    for k in range(1, (n // 2) + 1):
        cum_comb += math.comb(n, k - 1)
        # Exact test for 2 * cum_comb / 2^n <= 0.05 without floating-point rounding drift.
        if 2 * cum_comb * 20 <= denom:
            best_k = k
            best_tail = cum_comb
        else:
            break

    achieved_confidence = 1.0 - (2 * best_tail) / denom
    lower_ratio = ratios[best_k - 1]
    upper_ratio = ratios[n - best_k]
    if not (math.isfinite(lower_ratio) and math.isfinite(upper_ratio)):
        raise ValueError("Paired ratio CI produced non-finite interval bounds")
    return {
        "method": "paired_sign_order_statistic_95_v1",
        "status": "ok",
        "report_only": True,
        "direction": direction,
        "pair_count": n,
        "achieved_confidence": achieved_confidence,
        "order_statistic_rank": best_k,
        "lower_ratio": lower_ratio,
        "upper_ratio": upper_ratio,
        "median_ratio": median_ratio,
    }
