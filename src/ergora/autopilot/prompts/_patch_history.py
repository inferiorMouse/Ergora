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
    if not rows:
        return None
    shown = ", ".join(rows[:3])
    more = f" and {len(rows) - 3} more" if len(rows) > 3 else ""
    return f"Patch history — {shown}{more} had net additions and appeared in revision feedback each round."
