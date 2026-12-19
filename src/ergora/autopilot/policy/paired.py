"""Shared numeric and identity checks for paired benchmark and workspace scoring."""

import re
import statistics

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
