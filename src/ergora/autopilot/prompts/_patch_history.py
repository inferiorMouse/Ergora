"""Factual patch history from frozen review candidates and archived workspace rounds."""

import json
import re
from pathlib import Path

from ergora.review.topology import history_touches
from ergora.storage.git import GitMaterials

_STAT = re.compile(r" *(.+?) +\| +(\d{1,9}) +([+-]+) *")
_SUMMARY = re.compile(r" *(\d+) files? changed, (\d{1,9}) insertions?\(\+\)(?:, (\d{1,9}) deletions?\(-\))? *")


def review_churn(repo: Path, packet: dict) -> dict | None:
    """Freeze only the most frequently touched changed paths at the packet head."""
    coverage: dict = {"limitations": []}
    touches = history_touches(GitMaterials(repo), packet["repository"]["head"], 30, coverage)
    if coverage["churn"]["status"] != "ok":
        return None
    paths = sorted((p for p in packet["changed_paths"] if touches[p] >= 5), key=lambda p: (-touches[p], p))
    return {p: touches[p] for p in paths[:3]} or None


def _growth(stat: str):
    lines = stat.splitlines()
    summary = _SUMMARY.fullmatch(lines[-1]) if lines else None
    for line in lines:
        match = _STAT.fullmatch(line)
        if not match:
            continue
        path, total, graph = match.groups()
        # Git shortens long paths, rewrites renames and scales the graph to fit.
        if path.startswith(("...", '"')) or "=>" in path or not path.isprintable():
            continue
        if summary and summary[1] == "1" and len(lines) == 2:
            added, deleted = int(summary[2]), int(summary[3] or 0)
        elif summary and not summary[3] and "-" not in graph:
            added, deleted = int(total), 0
        elif len(graph) == int(total):
            added, deleted = graph.count("+"), graph.count("-")
        else:
            continue
        if added + deleted == int(total) and added > deleted:
            yield path, added, deleted


def _feedback(snapshot: dict, writer: str):
    number = snapshot["round"]
    for path, node in snapshot["node_states"].items():
        if path != writer and node.get("verdict") == "request-changes" and node.get("completed_round") == number:
            yield node.get("summary")
            yield node.get("response_excerpt")
    for item in snapshot.get("advisory_blocker_handoffs", ()):
        if item.get("source") == "current_round" and item.get("round") == number and item.get("producer_leaf") != writer:
            yield item.get("blocker")
            yield item.get("evidence_ref")
    feedback = snapshot.get("loop_feedback") or {}
    if feedback.get("round") == number:
        for item in feedback.get("falsified_constraints", ()):
            yield item.get("stop_reason")
    settlement = snapshot.get("settlement") or {}
    if settlement.get("round") == number:
        for item in settlement.get("falsified_constraints", ()):
            if isinstance(item, str):
                yield item
            elif isinstance(item, dict):
                for value in item.values():
                    if isinstance(value, str):
                        yield value


def _cited_growth(snapshot: dict, writer: str) -> dict[str, tuple[int, int]]:
    node = snapshot.get("node_states", {}).get(writer, {})
    receipt = node.get("workspace_receipt") or {}
    number = snapshot["round"]
    if node.get("completed_round") != number or receipt.get("round") != number:
        return {}  # Partial revisions can preserve a previous writer's capture.
    paths = receipt.get("diff_paths")
    feedback = "\n".join(text for text in _feedback(snapshot, writer) if isinstance(text, str))
    return {
        path: (added, deleted)
        for path, added, deleted in _growth(receipt.get("round_diff_stat") or "")
        if (paths is None or path in paths)
        and re.search(r"(?<![\w./-])(?:\./)?" + re.escape(path) + r"(?![\w/-]|\.[\w.-])", feedback)
    }


def _non_advancing_diff_paths(snapshot: dict, writer: str) -> tuple[bool, set[str]]:
    """Return (is_trial_non_advance, touched_paths) for an unadvanced archived round."""
    node = snapshot.get("node_states", {}).get(writer, {})
    receipt = node.get("workspace_receipt") or {}
    number = snapshot["round"]
    if node.get("completed_round") != number or receipt.get("round") != number:
        return False, set()
    raw_paths = receipt.get("diff_paths")
    if not isinstance(raw_paths, list):
        return False, set()
    paths = {p for p in raw_paths if isinstance(p, str) and p and p.isprintable()}
    if not paths:
        return False, set()
    settlement = snapshot.get("settlement") or {}
    if settlement.get("round") == number:
        if settlement.get("candidate_disposition") == "advance_incumbent":
            return False, set()
        if (settlement.get("candidate_disposition") == "discard_to_incumbent"
                or settlement.get("verdict") == "request-changes"):
            return True, paths
        return False, set()
    has_request_changes = any(
        p != writer and st.get("verdict") == "request-changes" and st.get("completed_round") == number
        for p, st in snapshot.get("node_states", {}).items()
    )
    return (False, paths) if has_request_changes else (False, set())


def _narrow_churn_notice(history: list[dict], writer: str, dispatch_round: int) -> str | None:
    """Catch consecutive in-place narrow-file churn without advance (including +N/-N edits)."""
    last = dispatch_round - 1
    expected = last
    union_paths: set[str] = set()
    common_paths: set[str] | None = None
    first = last + 1
    streak = 0
    trial_streak = True
    for snapshot in reversed(history):
        number = snapshot["round"]
        if number > last:
            continue
        if number != expected:
            break
        is_trial, paths = _non_advancing_diff_paths(snapshot, writer)
        if not paths:
            break
        candidate_union = union_paths | paths
        candidate_common = paths if common_paths is None else (common_paths & paths)
        max_paths = 3 if (trial_streak and is_trial) else 2
        if not candidate_common or len(candidate_union) > max_paths:
            break
        union_paths = candidate_union
        common_paths = candidate_common
        trial_streak = trial_streak and is_trial
        first = number
        streak += 1
        expected -= 1
    min_streak = 2 if trial_streak else 3
    if streak < min_streak or not common_paths:
        return None
    shown = ", ".join(json.dumps(p) for p in sorted(union_paths))
    return (
        f"Patch history — narrow-file churn across rounds {first}-{last} without advance on {shown}."
    )


def patch_history_notice(history: list[dict], writer: str, dispatch_round: int) -> str | None:
    """Only the suffix immediately preceding this dispatch can inform its prompt."""
    if dispatch_round < 3:
        return None
    last = dispatch_round - 1
    expected = last
    totals = {}
    for snapshot in reversed(history):
        number = snapshot["round"]
        if number > last:
            continue
        if number != expected:
            break
        growth = _cited_growth(snapshot, writer)
        if number != last:
            growth = {p: counts for p, counts in growth.items() if p in totals and totals[p][0] == number + 1}
        if not growth:
            break
        for path, (added, deleted) in growth.items():
            _, plus, minus = totals.get(path, (number, 0, 0))
            totals[path] = (number, plus + added, minus + deleted)
        expected -= 1
    rows = [f"{json.dumps(path)} (rounds {first}-{last}, +{plus}/-{minus})"
            for path, (first, plus, minus) in sorted(totals.items()) if first < last]
    if rows:
        shown = ", ".join(rows[:3])
        more = f" and {len(rows) - 3} more" if len(rows) > 3 else ""
        return f"Patch history — {shown}{more} had net additions and appeared in revision feedback each round."
    return _narrow_churn_notice(history, writer, dispatch_round)
