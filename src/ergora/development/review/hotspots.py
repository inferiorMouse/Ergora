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
import warnings
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ergora.storage.git import classify_change_path

SCHEMA_VERSION = 1
AUTHORITY_EFFECT = "none"
LANGUAGE_SCOPE = "python-only"

DEFAULT_MAX_HOTSPOTS = 10
DEFAULT_MAX_OUTPUT_BYTES = 2_048
MIN_OUTPUT_BYTES = 256
MAX_PYTHON_FILES = 200
MAX_FILE_BYTES = 524_288
MAX_FILE_LINES = 20_000
MAX_MYERS_EDIT_DISTANCE = 600
MAX_AST_NODES = 50_000
MAX_AST_DEPTH = 256
MIN_DELTA_LOC = 3
MAX_QUALNAME_CHARS = 80
MAX_PATH_CHARS = 240
MAX_SKIPPED_LIST = 25
_MIN_HOTSPOT_JSON_BYTES = 96

_UNSAFE_PATH_CHARS_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u061c\u200b-\u200f\u2028-\u202e\u2060\u2066-\u2069\ud800-\udfff\ufeff]+"
)
_QUALNAME_ALLOWED_RE = re.compile(r"[^A-Za-z0-9_.<>]+")

_NESTING_NODE_TYPES = (
    ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.TryStar, ast.With, ast.AsyncWith,
    ast.Match, ast.IfExp, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp,
)
_SINGLE_BRANCH_TYPES = (ast.If, ast.IfExp, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler)
_SCOPE_BOUNDARY_TYPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)

_PARSE_ERROR_REASONS: tuple[tuple[type[BaseException], str], ...] = (
    (SyntaxError, "syntax-error"),
    (RecursionError, "ast-depth-limit"),
    (ValueError, "invalid-source"),
    (MemoryError, "memory-limit"),
)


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


def _require_positive_int(value: Any, label: str, *, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{label} must be an integer >= {minimum}")
    return value


def _sanitize_path(raw: str) -> str:
    cleaned = _UNSAFE_PATH_CHARS_RE.sub("?", raw).strip()
    if len(cleaned) <= MAX_PATH_CHARS:
        return cleaned
    return "..." + cleaned[-(MAX_PATH_CHARS - 3) :]


def _sanitize_qualname(parts: tuple[str, ...]) -> str:
    joined = ".".join(parts)
    cleaned = _QUALNAME_ALLOWED_RE.sub("_", joined).strip(".")
    if not cleaned:
        cleaned = "<anonymous>"
    return cleaned[:MAX_QUALNAME_CHARS]


def _is_code_line(line: str) -> bool:
    stripped = line.lstrip()
    return bool(stripped) and not stripped.startswith("#")


def _split_physical_lines(text: str) -> list[str]:
    """Split physical lines matching Python AST line numbering (never splitting on \\x0c/\\u2028)."""
    if not text:
        return []
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _bounded_physical_lines(text: str) -> list[str] | None:
    if len(text.encode("utf-8", errors="surrogatepass")) > MAX_FILE_BYTES:
        return None
    if text.count("\n") + text.count("\r") > MAX_FILE_LINES * 2:
        return None
    lines = _split_physical_lines(text)
    return lines if len(lines) <= MAX_FILE_LINES else None


def _trim_common_edges(before: list[str], after: list[str]) -> tuple[int, int]:
    limit = min(len(before), len(after))
    prefix = 0
    while prefix < limit and before[prefix] == after[prefix]:
        prefix += 1
    suffix = 0
    max_suffix = limit - prefix
    while suffix < max_suffix and before[len(before) - 1 - suffix] == after[len(after) - 1 - suffix]:
        suffix += 1
    return prefix, suffix


def _backtrack_myers_inserts(trace: list[dict[int, int]], n: int, m: int, deletions: set[int]) -> set[int]:
    inserted: set[int] = set()
    x, y = n, m
    for d in range(len(trace) - 1, 0, -1):
        prev_v = trace[d]
        k = x - y
        moved_down = k == -d or (k != d and prev_v.get(k - 1, -1) < prev_v.get(k + 1, -1))
        prev_k = k + 1 if moved_down else k - 1
        prev_x = prev_v[prev_k]
        prev_y = prev_x - prev_k
        if moved_down:
            inserted.add(prev_y)
        else:
            deletions.add(prev_y)
        x, y = prev_x, prev_y
    return inserted


def _myers_inserted_indices(before: list[str], after: list[str], deletions: set[int]) -> set[int] | None:
    """Return 0-based indices inserted/replaced in ``after``, or ``None`` if edit distance exceeds cap."""
    n, m = len(before), len(after)
    if n == 0:
        return set(range(m))
    if m == 0:
        deletions.add(0)
        return set()
    if abs(n - m) > MAX_MYERS_EDIT_DISTANCE:
        return None
    v: dict[int, int] = {1: 0}
    trace: list[dict[int, int]] = []
    max_d = min(MAX_MYERS_EDIT_DISTANCE, n + m)
    for d in range(max_d + 1):
        trace.append(dict(v))
        for k in range(-d, d + 1, 2):
            moved_down = k == -d or (k != d and v.get(k - 1, -1) < v.get(k + 1, -1))
            x = v[k + 1] if moved_down else v[k - 1] + 1
            y = x - k
            while x < n and y < m and before[x] == after[y]:
                x += 1
                y += 1
            v[k] = x
            if x >= n and y >= m:
                return _backtrack_myers_inserts(trace, n, m, deletions)
    return None


def _diff_modified_lines(before_lines: list[str], after_lines: list[str], removed: set[int]) -> tuple[set[int] | None, str | None]:
    if before_lines == after_lines:
        return set(), None
    prefix, suffix = _trim_common_edges(before_lines, after_lines)
    mid_before = before_lines[prefix : len(before_lines) - suffix]
    mid_after = after_lines[prefix : len(after_lines) - suffix]
    deletions: set[int] = set()
    local_indices = _myers_inserted_indices(mid_before, mid_after, deletions)
    removed.update(prefix + offset for offset in deletions)
    if local_indices is None:
        return None, "diff-edit-limit"
    changed = {prefix + idx + 1 for idx in local_indices if _is_code_line(after_lines[prefix + idx])}
    return changed, None


def _changed_after_lines(before_text: str | None, after_text: str, removed: set[int]) -> tuple[set[int] | None, str | None]:
    """Return 1-based non-blank/non-comment line numbers added or modified in ``after_text``."""
    after_lines = _bounded_physical_lines(after_text)
    if after_lines is None:
        return None, "file-too-large"
    if not after_lines:
        return set(), None
    if before_text is None:
        return {idx for idx, line in enumerate(after_lines, start=1) if _is_code_line(line)}, None
    before_lines = _bounded_physical_lines(before_text)
    if before_lines is None:
        return None, "file-too-large"
    return _diff_modified_lines(before_lines, after_lines, removed)


def _parse_python_module(source_text: str) -> tuple[ast.Module | None, str | None]:
    if "\x00" in source_text:
        return None, "nul-byte"
    cleaned = source_text.removeprefix("\ufeff")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            warnings.simplefilter("ignore", DeprecationWarning)
            return ast.parse(cleaned), None
    except (SyntaxError, RecursionError, ValueError, MemoryError) as error:
        reason = next(
            (label for exc_type, label in _PARSE_ERROR_REASONS if isinstance(error, exc_type)), "invalid-source"
        )
        return None, reason


def _node_span(node: ast.AST) -> tuple[int, int]:
    start = int(getattr(node, "lineno", 1))
    raw_end = getattr(node, "end_lineno", None)
    end = int(raw_end) if isinstance(raw_end, int) and raw_end >= start else start
    return start, end


def _collect_functions_iterative(tree: ast.Module) -> tuple[list[_FunctionAnchor] | None, str | None]:
    """Collect all function definitions and direct child scope spans within node and depth caps."""
    collected: list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, str, list[tuple[int, int]]]] = []
    stack: list[tuple[ast.AST, tuple[str, ...], int, int | None]] = [(tree, (), 0, None)]
    visited = 0
    while stack:
        node, scope, depth, enclosing_func_idx = stack.pop()
        visited += 1
        if visited > MAX_AST_NODES:
            return None, "ast-node-limit"
        if depth > MAX_AST_DEPTH:
            return None, "ast-depth-limit"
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
            stack.append((child, next_scope, depth + 1, next_enclosing))
    anchors = [
        _FunctionAnchor(node=fn, qualname=qualname, excluded_spans=tuple(spans)) for fn, qualname, spans in collected
    ]
    return anchors, None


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


def _score_function_iterative(func: ast.FunctionDef | ast.AsyncFunctionDef, changed_lines: set[int]) -> _Metrics:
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


def _private_site(node: ast.Call) -> bool:
    name = getattr(node.func, "attr", getattr(node.func, "id", ""))
    return name.startswith("_") or (name in {"patch", "setattr", "object"} and any(
        isinstance(arg, ast.Constant) and isinstance(arg.value, str)
        and arg.value.split(".")[-1].startswith("_") for arg in node.args[:2]))


def _test_hygiene(tree: ast.Module, anchors: list[_FunctionAnchor], changed: set[int], lines: list[int]) -> Counter[str]:
    """Triage only. Count changed test scopes even below the branch hotspot threshold."""
    counts: Counter[str] = Counter(mega_test_defs=0, nested_helper_loc=0, private_patch_or_call_sites=0,
                                   param_rows=0, new_defs=0, missing_visible_assert=0)
    counts["private_patch_or_call_sites"] = sum(_private_site(n) for n in ast.walk(tree)
                                                if isinstance(n, ast.Call) and n.lineno in changed)
    for anchor in anchors:
        fn = anchor.node
        start, end = _node_span(fn)
        first = min((d.lineno for d in fn.decorator_list), default=start)
        if not fn.name.startswith("test_") or not _count_lines_in_range(lines, first, end):
            continue
        counts["mega_test_defs"] += int(end - start + 1 >= 100)
        counts["new_defs"] += int(start in changed)
        for dec in fn.decorator_list:
            if (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and dec.func.attr == "parametrize"
                    and len(dec.args) >= 2 and isinstance(dec.args[1], ast.List | ast.Tuple)):
                counts["param_rows"] += len(dec.args[1].elts)
        visible = False
        stack: list[ast.AST] = list(fn.body)
        while stack:
            node = stack.pop()
            if isinstance(node, _SCOPE_BOUNDARY_TYPES):
                low, high = _node_span(node)
                counts["nested_helper_loc"] += high - low + 1
                continue
            stack.extend(ast.iter_child_nodes(node))
            visible |= isinstance(node, ast.Assert)
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", getattr(node.func, "id", ""))
                visible |= name.startswith("assert") or name in {"raises", "fail"}
        counts["missing_visible_assert"] += int(not visible)
    return counts


_Score = tuple[list[dict[str, Any]], str | None, Counter[str]]


def _score_python_content(before_text: str | None, after_text: str, is_test: bool) -> _Score:
    removed: set[int] = set()
    changed_lines, diff_error = _changed_after_lines(before_text, after_text, removed)
    if diff_error is not None or changed_lines is None:
        return [], diff_error or "file-too-large", Counter()
    if not changed_lines and not (is_test and removed):
        return [], None, Counter()
    tree, parse_error = _parse_python_module(after_text)
    if parse_error is not None or tree is None:
        return [], parse_error or "invalid-source", Counter()
    anchors, walk_error = _collect_functions_iterative(tree)
    if walk_error is not None or anchors is None:
        return [], walk_error or "ast-walk-error", Counter()

    sorted_changed = sorted(changed_lines)
    entries: list[dict[str, Any]] = []
    for anchor in anchors:
        start, end = _node_span(anchor.node)
        delta_loc = _count_delta_loc(sorted_changed, start, end, anchor.excluded_spans)
        if delta_loc < MIN_DELTA_LOC:
            continue
        metrics = _score_function_iterative(anchor.node, changed_lines)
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
    return entries, None, _test_hygiene(tree, anchors, changed_lines, sorted(changed_lines | removed)) if is_test else Counter()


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
    if "test_hygiene" in report and _encoded_size({**report, "hotspots": [], "skipped_python_files": []}) > max_output_bytes:
        del report["test_hygiene"]
        report["truncated"] = True
    orig_skipped = len(report["skipped_python_files"])
    orig_hotspots = len(report["hotspots"])
    was_truncated = bool(report["truncated"])
    report["truncated"] = True
    _binary_trim_list(report, "skipped_python_files", max_output_bytes)
    _binary_trim_list(report, "hotspots", max_output_bytes)
    dropped = len(report["skipped_python_files"]) < orig_skipped or len(report["hotspots"]) < orig_hotspots
    if not dropped and not was_truncated:
        # Budget was crossed by 1 byte only when truncated was False ("false" -> "true"); trim 1 item cleanly.
        if report["skipped_python_files"]:
            report["skipped_python_files"].pop()
        elif report["hotspots"]:
            report["hotspots"].pop()
        else:
            raise ValueError(f"max_output_bytes={max_output_bytes} is too small for the hotspot report envelope")
    if _encoded_size(report) > max_output_bytes:
        raise ValueError(f"max_output_bytes={max_output_bytes} is too small for the hotspot report envelope")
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
            duplicate_skips.append({"path": _sanitize_path(path), "reason": "duplicate-path"})
            continue
        seen_paths.add(path)
        candidates.append(item)
    candidates.sort(key=lambda entry: str(entry["path"]))
    return candidates, duplicate_skips, skipped_non_python


def analyze_review_packet(
    packet: Mapping[str, Any],
    *,
    max_hotspots: int = DEFAULT_MAX_HOTSPOTS,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
) -> dict[str, Any]:
    """Compute bounded read-only Python diff-hunk AST branch hotspots from a verified packet."""
    capped_hotspots = _require_positive_int(max_hotspots, "max_hotspots", minimum=1)
    capped_bytes = _require_positive_int(max_output_bytes, "max_output_bytes", minimum=MIN_OUTPUT_BYTES)
    changes, blobs = _validate_packet_structure(packet)

    candidates, skipped_python, skipped_non_python = _extract_python_candidates(changes)
    truncated = len(candidates) > MAX_PYTHON_FILES
    selected = candidates[:MAX_PYTHON_FILES]
    budget_cap = max(1, capped_bytes // _MIN_HOTSPOT_JSON_BYTES)
    effective_hotspot_limit = min(capped_hotspots, budget_cap)

    all_hotspots: list[dict[str, Any]] = []
    analyzed_count = 0
    analysis_cache: dict[tuple, _Score] = {}
    hygiene: Counter[str] = Counter()

    for change in selected:
        rel_path = str(change["path"])
        safe_path = _sanitize_path(rel_path)
        source, source_err = _extract_change_sources(change, blobs)
        if source_err is not None or source is None:
            skipped_python.append({"path": safe_path, "reason": source_err or "missing-blob-text"})
            continue
        is_test = classify_change_path(rel_path) == "test"
        key = (is_test, *source.cache_key)
        if key not in analysis_cache:
            analysis_cache[key] = _score_python_content(source.before_text, source.after_text, is_test)
        entries, file_err, signals = analysis_cache[key]
        hygiene.update(signals)
        if file_err is not None:
            skipped_python.append({"path": safe_path, "reason": file_err})
            continue
        analyzed_count += 1
        if len(entries) > effective_hotspot_limit:
            truncated = True
        all_hotspots.extend(_relabel_hotspots(entries[:effective_hotspot_limit], safe_path))

    all_hotspots.sort(key=_hotspot_sort_key)
    if len(all_hotspots) > effective_hotspot_limit:
        truncated = True
    skipped_count = len(skipped_python)
    if skipped_count > MAX_SKIPPED_LIST:
        truncated = True

    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "authority_effect": AUTHORITY_EFFECT,
        "language_scope": LANGUAGE_SCOPE,
        "analyzed_python_files": analyzed_count,
        "skipped_non_python_files": skipped_non_python,
        "skipped_python_count": skipped_count,
        "skipped_python_files": skipped_python[:MAX_SKIPPED_LIST],
        "truncated": truncated,
        "hotspots": all_hotspots[:effective_hotspot_limit],
    }
    if hygiene:
        ratio = {"param_rows": hygiene.pop("param_rows"), "new_defs": hygiene.pop("new_defs")}
        report["test_hygiene"] = {**hygiene, "param_rows_vs_new_defs": ratio}
    return _enforce_byte_budget(report, capped_bytes)
