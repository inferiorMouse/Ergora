"""Offline pure-stdlib Python diff-hunk AST branch-hotspot analysis for review packets.

Consumes a verified review packet without reading files or accessing the network.
Bounded Myers diffs and an iterative AST walk emit only structural metadata
within the configured UTF-8 JSON budget.
"""

from __future__ import annotations

import ast
import bisect
import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ergora.review import hygiene
from ergora.storage.git import classify_change_path

SCHEMA_VERSION = 1
AUTHORITY_EFFECT = "none"
LANGUAGE_SCOPE = "python-only"

DEFAULT_MAX_HOTSPOTS = 10
DEFAULT_MAX_OUTPUT_BYTES = hygiene.MAX_OUTPUT_BYTES
MIN_OUTPUT_BYTES = 256
MAX_PYTHON_FILES = 200
MIN_DELTA_LOC = 3
MAX_QUALNAME_CHARS = 80
MAX_SKIPPED_LIST = 25
_MIN_HOTSPOT_JSON_BYTES = 96

_QUALNAME_ALLOWED_RE = re.compile(r"[^A-Za-z0-9_.<>]+")

_NESTING_NODE_TYPES = (
    ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.TryStar, ast.With, ast.AsyncWith,
    ast.Match, ast.IfExp, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp,
)
_SINGLE_BRANCH_TYPES = (ast.If, ast.IfExp, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler)
_SCOPE_BOUNDARY_TYPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


@dataclass(frozen=True)
class _FunctionAnchor:
    node: ast.FunctionDef | ast.AsyncFunctionDef
    qualname: str
    excluded_spans: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class _Metrics:
    branch_count: int
    delta_branch_count: int
    max_nesting: int
    delta_max_nesting: int


@dataclass(frozen=True)
class _ChangeSource:
    before_text: str | None
    after_text: str
    cache_key: tuple[str, tuple[str, Any] | None, tuple[str, Any] | None]


def _require_positive_int(value: Any, label: str, *, minimum: int = 1) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{label} must be an integer >= {minimum}")


def _sanitize_qualname(parts: tuple[str, ...]) -> str:
    joined = ".".join(parts)
    cleaned = _QUALNAME_ALLOWED_RE.sub("_", joined).strip(".")
    if not cleaned:
        cleaned = "<anonymous>"
    return cleaned[:MAX_QUALNAME_CHARS]


def _node_span(node: ast.AST) -> tuple[int, int]:
    start = int(getattr(node, "lineno", 1))
    raw_end = getattr(node, "end_lineno", None)
    end = int(raw_end) if isinstance(raw_end, int) and raw_end >= start else start
    return start, end


def _collect_functions_iterative(tree: ast.Module) -> list[_FunctionAnchor]:
    """Collect all function definitions and direct child scope spans within node and depth caps."""
    collected: list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, str, list[tuple[int, int]]]] = []
    stack: list[tuple[ast.AST, tuple[str, ...], int | None]] = [(tree, (), None)]
    while stack:
        node, scope, enclosing_func_idx = stack.pop()
        next_scope = scope
        next_enclosing = enclosing_func_idx
        if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            if enclosing_func_idx is not None:
                collected[enclosing_func_idx][2].append(_node_span(node))
            next_scope = (*scope, node.name)
            if isinstance(node, ast.ClassDef):
                next_enclosing = None
            else:
                next_enclosing = len(collected)
                collected.append((node, _sanitize_qualname(next_scope), []))
        children = list(ast.iter_child_nodes(node))
        for child in reversed(children):
            stack.append((child, next_scope, next_enclosing))
    anchors = [
        _FunctionAnchor(node=fn, qualname=qualname, excluded_spans=tuple(spans)) for fn, qualname, spans in collected
    ]
    return anchors


def _lineno_in_changed(node: ast.AST | None, changed_lines: set[int]) -> bool:
    if node is None:
        return False
    lineno = getattr(node, "lineno", None)
    return isinstance(lineno, int) and lineno in changed_lines


def _node_branch_weights(node: ast.AST, changed_lines: set[int]) -> tuple[int, int]:
    """Return ``(total_branch_weight, delta_branch_weight)`` for one AST node."""
    if isinstance(node, _SINGLE_BRANCH_TYPES):
        return 1, int(_lineno_in_changed(node, changed_lines))
    if isinstance(node, ast.match_case):
        is_changed = _lineno_in_changed(node.pattern, changed_lines) or _lineno_in_changed(node.guard, changed_lines)
        return 1, int(is_changed)
    if isinstance(node, ast.BoolOp):
        total = max(0, len(node.values) - 1)
        changed_ops = sum(1 for val in node.values if _lineno_in_changed(val, changed_lines))
        return total, min(total, changed_ops)
    if isinstance(node, ast.comprehension):
        loop_changed = int(
            _lineno_in_changed(node.target, changed_lines) or _lineno_in_changed(node.iter, changed_lines)
        )
        if_changed = sum(1 for cond in node.ifs if _lineno_in_changed(cond, changed_lines))
        return 1 + len(node.ifs), loop_changed + if_changed
    return 0, 0


def _child_nesting_depth(parent: ast.AST, child: ast.AST, depth: int, next_depth: int) -> int:
    is_elif = (
        isinstance(parent, ast.If)
        and len(parent.orelse) == 1
        and child is parent.orelse[0]
        and isinstance(child, ast.If)
        and getattr(child, "col_offset", -1) == getattr(parent, "col_offset", -2)
    )
    return depth if is_elif else next_depth


def score_function_iterative(func: ast.FunctionDef | ast.AsyncFunctionDef, changed_lines: set[int]) -> _Metrics:
    """Measure decision points and nesting depth iteratively without descending into nested defs."""
    branch_count = 0
    delta_branch_count = 0
    max_nesting = 0
    delta_max_nesting = 0
    stack: list[tuple[ast.AST, int]] = [(stmt, 0) for stmt in reversed(func.body)]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, _SCOPE_BOUNDARY_TYPES):
            continue
        is_changed = _lineno_in_changed(node, changed_lines)
        next_depth = depth + 1 if isinstance(node, _NESTING_NODE_TYPES) else depth
        if next_depth > max_nesting:
            max_nesting = next_depth
        if is_changed and next_depth > delta_max_nesting:
            delta_max_nesting = next_depth
        total_w, delta_w = _node_branch_weights(node, changed_lines)
        branch_count += total_w
        delta_branch_count += delta_w
        for child in reversed(list(ast.iter_child_nodes(node))):
            stack.append((child, _child_nesting_depth(node, child, depth, next_depth)))
    return _Metrics(branch_count, delta_branch_count, max_nesting, delta_max_nesting)


def _merge_clamped_spans(
    spans: tuple[tuple[int, int], ...],
    start: int,
    end: int,
) -> list[tuple[int, int]]:
    clamped = [(max(start, low), min(end, high)) for low, high in spans if low <= high and low <= end and high >= start]
    if not clamped:
        return []
    clamped.sort()
    merged: list[tuple[int, int]] = [clamped[0]]
    for low, high in clamped[1:]:
        prev_low, prev_high = merged[-1]
        if low <= prev_high + 1:
            if high > prev_high:
                merged[-1] = (prev_low, high)
        else:
            merged.append((low, high))
    return merged


def _count_lines_in_range(sorted_lines: list[int], low: int, high: int) -> int:
    if low > high:
        return 0
    return bisect.bisect_right(sorted_lines, high) - bisect.bisect_left(sorted_lines, low)


def _count_delta_loc(
    sorted_changed: list[int],
    start: int,
    end: int,
    excluded_spans: tuple[tuple[int, int], ...],
) -> int:
    total = _count_lines_in_range(sorted_changed, start, end)
    if total == 0 or not excluded_spans:
        return total
    excluded = sum(
        _count_lines_in_range(sorted_changed, ex_low, ex_high)
        for ex_low, ex_high in _merge_clamped_spans(excluded_spans, start, end)
    )
    return total - excluded


def _relabel_hotspots(entries: list[dict[str, Any]], safe_path: str) -> list[dict[str, Any]]:
    return [{"path": safe_path, **entry} for entry in entries]


_Score = tuple[list[dict[str, Any]], str | None, hygiene.Signals]


def _score_python_content(before_text: str | None, after_text: str, is_test: bool, path: str) -> _Score:
    analysis, error = hygiene.analyze_file(before_text, after_text, path=path, is_test=is_test)
    if analysis is None:
        return [], error, hygiene.Signals()
    tree, changed_lines, signals = analysis
    anchors = _collect_functions_iterative(tree)
    sorted_changed = sorted(changed_lines)
    entries: list[dict[str, Any]] = []
    for anchor in anchors:
        start, end = _node_span(anchor.node)
        delta_loc = _count_delta_loc(sorted_changed, start, end, anchor.excluded_spans)
        if delta_loc < MIN_DELTA_LOC:
            continue
        metrics = score_function_iterative(anchor.node, changed_lines)
        total_score = metrics.branch_count + metrics.max_nesting
        delta_score = metrics.delta_branch_count + metrics.delta_max_nesting
        risk = delta_score + (total_score // 2)
        if risk <= 0:
            continue
        entries.append(
            {
                "lineno": start,
                "end_lineno": end,
                "qualname": anchor.qualname,
                "delta_loc": delta_loc,
                "branch_count": metrics.branch_count,
                "delta_branch_count": metrics.delta_branch_count,
                "max_nesting": metrics.max_nesting,
                "total_score": total_score,
                "delta_score": delta_score,
                "risk": risk,
            }
        )
    entries.sort(key=_content_hotspot_sort_key)
    return entries, None, signals


def _content_cache_key(oid: str | None, text: str | None) -> tuple[str, Any] | None:
    if text is None:
        return None
    if oid:
        return ("oid", oid)
    encoded = text.encode("utf-8", errors="surrogatepass")
    return ("sha256", (len(encoded), hashlib.sha256(encoded).hexdigest()))


def _extract_blob_source(blobs: Mapping[str, Any], side: Any) -> tuple[str | None, str | None, str | None]:
    if side is None:
        return None, None, None
    if not isinstance(side, Mapping):
        return None, None, "malformed-change-ref"
    oid = side.get("git_object")
    if not isinstance(oid, str) or not oid:
        return None, None, "missing-blob-oid"
    blob = blobs.get(oid)
    if not isinstance(blob, Mapping) or not isinstance(blob.get("text"), str):
        return None, None, "missing-blob-text"
    return blob["text"], oid, None


def _extract_change_sources(
    change: Mapping[str, Any],
    blobs: Mapping[str, Any],
) -> tuple[_ChangeSource | None, str | None]:
    status = str(change.get("status", ""))
    before_side = change.get("before")
    after_side = change.get("after")
    if status == "M" and before_side is None:
        return None, "missing-before-ref"
    if status == "A" and before_side is not None:
        return None, "unexpected-before-ref"
    after_text, after_oid, after_err = _extract_blob_source(blobs, after_side)
    if after_err is not None or after_text is None:
        return None, after_err or "missing-blob-text"
    before_text, before_oid, before_err = _extract_blob_source(blobs, before_side)
    if before_err is not None:
        return None, before_err
    cache_key = (
        status,
        _content_cache_key(before_oid, before_text),
        _content_cache_key(after_oid, after_text),
    )
    return _ChangeSource(before_text=before_text, after_text=after_text, cache_key=cache_key), None


def _validate_packet_structure(packet: Mapping[str, Any]) -> tuple[list[Any], Mapping[str, Any]]:
    if not isinstance(packet, Mapping):
        raise ValueError("Review packet must be a mapping")
    changes = packet.get("changes")
    source = packet.get("source")
    blobs = source.get("blobs") if isinstance(source, Mapping) else None
    if not isinstance(changes, list) or not isinstance(blobs, Mapping):
        raise ValueError("Review packet must provide 'changes' list and 'source.blobs' mapping")
    return changes, blobs


def _content_hotspot_sort_key(item: Mapping[str, Any]) -> tuple[int, int, int, int, int, str]:
    return (
        -int(item["risk"]),
        -int(item["delta_score"]),
        -int(item["branch_count"]),
        -int(item["max_nesting"]),
        int(item["lineno"]),
        str(item["qualname"]),
    )


def _hotspot_sort_key(item: Mapping[str, Any]) -> tuple[int, int, int, int, str, int, str]:
    return (
        -int(item["risk"]),
        -int(item["delta_score"]),
        -int(item["branch_count"]),
        -int(item["max_nesting"]),
        str(item["path"]),
        int(item["lineno"]),
        str(item["qualname"]),
    )


def format_hotspots_json(report: Mapping[str, Any]) -> str:
    """Serialize a hotspot report into deterministic compact UTF-8 JSON."""
    return json.dumps(report, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


def _encoded_size(report: Mapping[str, Any]) -> int:
    return len(format_hotspots_json(report).encode("utf-8"))


def _binary_trim_list(report: dict[str, Any], field: str, max_output_bytes: int) -> None:
    items: list[Any] = report[field]
    if not items or _encoded_size(report) <= max_output_bytes:
        return
    low, high = 0, len(items)
    best = 0
    while low <= high:
        mid = (low + high) // 2
        report[field] = items[:mid]
        if _encoded_size(report) <= max_output_bytes:
            best = mid
            low = mid + 1
        else:
            high = mid - 1
    report[field] = items[:best]


def _enforce_byte_budget(report: dict[str, Any], max_output_bytes: int) -> dict[str, Any]:
    if _encoded_size(report) <= max_output_bytes:
        return report
    # Reserve the original flag width so changing false to true alone cannot claim a truncation.
    limit = max_output_bytes - int(not report["truncated"])
    report["truncated"] = True
    hints = report["test_hygiene"]
    reserved = report["test_hygiene"] = hygiene.coverage_reservation(hints)
    skipped = report["skipped_python_files"]
    report["skipped_python_files"] = []
    _binary_trim_list(report, "hotspots", limit)
    if hints:
        room = limit - _encoded_size({**report, "test_hygiene": {}}) + 2
        advisory = hygiene.compact(hints, room)
        # The standalone advisory budgets spaces that compact JSON omits.
        if not {"analyzed_paths", "omitted_paths"} <= advisory.keys() and _encoded_size(reserved) <= room:
            advisory = reserved
        if _encoded_size(advisory) <= room:
            report["test_hygiene"] = advisory
        elif not report["hotspots"]:
            # Tiny reports retain analysis status and explicitly mark omitted details.
            small = {key: report[key] for key in ("schema_version", "authority_effect", "truncated",
                     "analyzed_python_files", "skipped_python_count")}
            small.update(hotspots=[], test_hygiene={})
            small["test_hygiene"] = hygiene.compact(hints, max_output_bytes - _encoded_size(small) + 2)
            return small
    report["skipped_python_files"] = skipped
    _binary_trim_list(report, "skipped_python_files", limit)
    return report


def _extract_python_candidates(changes: list[Any]) -> tuple[list[Mapping[str, Any]], list[dict[str, str]], int]:
    candidates: list[Mapping[str, Any]] = []
    duplicate_skips: list[dict[str, str]] = []
    seen_paths: set[str] = set()
    skipped_non_python = 0
    for item in changes:
        if not isinstance(item, Mapping):
            continue
        status = item.get("status")
        path = item.get("path")
        if status not in ("A", "M") or not isinstance(path, str):
            continue
        if not path.endswith(".py"):
            skipped_non_python += 1
            continue
        if path in seen_paths:
            duplicate_skips.append({"path": hygiene.sanitize_path(path), "reason": "duplicate-path"})
            continue
        seen_paths.add(path)
        candidates.append(item)
    candidates.sort(key=lambda entry: str(entry["path"]))
    return candidates, duplicate_skips, skipped_non_python


def _select_candidates(candidates: list[Mapping[str, Any]], tests: set[str],
                       skipped: list[dict[str, str]]) -> list[Mapping[str, Any]]:
    # Reserve capacity for the same tests that the standalone packet advisory will analyze.
    remaining = MAX_PYTHON_FILES - len(tests)
    selected = []
    for item in candidates:
        path = item["path"]
        if path in tests:
            selected.append(item)
        elif classify_change_path(path) == "test":
            skipped.append({"path": hygiene.sanitize_path(path), "reason": "test-hygiene-limit"})
        elif remaining:
            selected.append(item)
            remaining -= 1
        else:
            skipped.append({"path": hygiene.sanitize_path(path), "reason": "python-file-limit"})
    return selected


def _score_change(change: Mapping[str, Any], blobs: Mapping[str, Any], cache: dict[tuple, _Score], is_test: bool) -> _Score:
    source, error = _extract_change_sources(change, blobs)
    if source is None:
        return [], error or "missing-blob-text", hygiene.Signals()
    key = (is_test, *source.cache_key)
    if key not in cache:
        cache[key] = _score_python_content(source.before_text, source.after_text, is_test, change["path"])
    return cache[key]


def _rank_candidates(selected: list[Mapping[str, Any]], blobs: Mapping[str, Any], tests: set[str],
                     summary: hygiene.Summary, limit: int) -> tuple[list[dict], list[dict], bool]:
    skipped_python = []
    truncated = False
    all_hotspots: list[dict[str, Any]] = []
    analysis_cache: dict[tuple, _Score] = {}
    for change in selected:
        rel_path = str(change["path"])
        safe_path = hygiene.sanitize_path(rel_path)
        is_test = rel_path in tests
        entries, file_err, signals = _score_change(change, blobs, analysis_cache, is_test)
        if is_test:
            summary.record(rel_path, signals, file_err)
        if file_err is not None:
            skipped_python.append({"path": safe_path, "reason": file_err})
            continue
        if len(entries) > limit:
            truncated = True
        all_hotspots.extend(_relabel_hotspots(entries[:limit], safe_path))

    all_hotspots.sort(key=_hotspot_sort_key)
    return all_hotspots[:limit], skipped_python, truncated or len(all_hotspots) > limit


def analyze_review_packet(
    packet: Mapping[str, Any],
    *,
    max_hotspots: int = DEFAULT_MAX_HOTSPOTS,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
) -> dict[str, Any]:
    """Compute bounded read-only Python diff-hunk AST branch hotspots from a verified packet."""
    _require_positive_int(max_hotspots, "max_hotspots", minimum=1)
    _require_positive_int(max_output_bytes, "max_output_bytes", minimum=MIN_OUTPUT_BYTES)

    changes, blobs = _validate_packet_structure(packet)
    candidates, skipped_python, skipped_non_python = _extract_python_candidates(changes)
    summary = hygiene.Summary()
    selected_tests, _ = hygiene.select_packet(packet, summary)
    test_paths = {change.path for change in selected_tests}
    selected = _select_candidates(candidates, test_paths, skipped_python)
    order = {c.path: i for i, c in enumerate(selected_tests)}
    selected.sort(key=lambda item: order.get(item["path"], len(order)))
    limit = min(max_hotspots, max(1, max_output_bytes // _MIN_HOTSPOT_JSON_BYTES))
    ranked, errors, trimmed = _rank_candidates(selected, blobs, test_paths, summary, limit)
    skipped_python.extend(errors)
    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "authority_effect": AUTHORITY_EFFECT,
        "language_scope": LANGUAGE_SCOPE,
        "analyzed_python_files": len(selected) - len(errors),
        "skipped_non_python_files": skipped_non_python,
        "skipped_python_count": len(skipped_python),
        "skipped_python_files": skipped_python[:MAX_SKIPPED_LIST],
        "truncated": trimmed or len(candidates) > len(selected) or len(skipped_python) > MAX_SKIPPED_LIST,
        "hotspots": ranked,
    }
    report["test_hygiene"] = summary.report()
    return _enforce_byte_budget(report, max_output_bytes)
