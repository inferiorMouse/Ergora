"""Bounded, source-only Python change analysis and advisory test hygiene."""

from __future__ import annotations

import ast
import bisect
import hashlib
import json
import re
import warnings
from collections import Counter, defaultdict, deque
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, NamedTuple, TypeGuard

from ergora.review.hygiene_signals import Previous, Signals, dotted_name, test_signals
from ergora.storage.git import classify_change_path, is_non_python_test

MAX_TEST_NODES = 80_000
MAX_TEST_PATHS = 64
MAX_TOTAL_BYTES = 2 * 1024 * 1024
MAX_OUTPUT_BYTES = 2048
MAX_FILE_BYTES = 524_288
MAX_FILE_LINES = 20_000
MAX_MYERS_EDIT_DISTANCE = 600
MAX_AST_NODES = 50_000
MAX_AST_DEPTH = 256
MAX_PATH_CHARS = 240
INVALID_SOURCE_REASONS = frozenset({"syntax-error", "invalid-source", "nul-byte", "binary"})
_UNSAFE_PATH_CHARS_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u061c\u200b-\u200f\u2028-\u202e\u2060\u2066-\u2069\ud800-\udfff\ufeff]+"
)
_PARSE_ERROR_REASONS: tuple[tuple[type[BaseException], str], ...] = (
    (SyntaxError, "syntax-error"),
    (RecursionError, "ast-depth-limit"),
    (MemoryError, "memory-limit"),
)


def sanitize_path(raw: str) -> str:
    cleaned = _UNSAFE_PATH_CHARS_RE.sub("?", raw).strip()
    if len(cleaned) <= MAX_PATH_CHARS:
        return cleaned
    return "..." + cleaned[-(MAX_PATH_CHARS - 3) :]


def _is_code_line(line: str) -> bool:
    stripped = line.lstrip()
    return bool(stripped) and not stripped.startswith("#")


def normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _split_physical_lines(text: str) -> list[str]:
    """Split physical lines matching Python AST line numbering (never splitting on \\x0c/\\u2028)."""
    lines = normalize_newlines(text).split("\n")
    return lines[:-1] if lines[-1] == "" else lines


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
            deletions.add(prev_x)
        x, y = prev_x, prev_y
    return inserted


def _myers_inserted_indices(before: list[str], after: list[str], deletions: set[int]) -> set[int] | None:
    """Return 0-based indices inserted/replaced in ``after``, or ``None`` if edit distance exceeds cap."""
    n, m = len(before), len(after)
    if n == 0:
        return set(range(m))
    if m == 0:
        deletions.update(range(n))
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
    removed.update(prefix + offset + 1 for offset in deletions)
    if local_indices is None:
        return None, "diff-edit-limit"
    changed = {prefix + idx + 1 for idx in local_indices if _is_code_line(after_lines[prefix + idx])}
    return changed, None


def changed_after_lines(before_text: str | None, after_text: str, removed: set[int]) -> tuple[set[int] | None, str | None]:
    """Return 1-based non-blank/non-comment line numbers added or modified in ``after_text``."""
    after_lines = _bounded_physical_lines(after_text)
    if after_lines is None:
        return None, "file-too-large"
    if before_text is None:
        return {idx for idx, line in enumerate(after_lines, start=1) if _is_code_line(line)}, None
    before_lines = _bounded_physical_lines(before_text)
    if before_lines is None:
        return None, "file-too-large"
    return _diff_modified_lines(before_lines, after_lines, removed)


def parse_python(source_text: str, path: str) -> ast.Module:
    """Keep target-source compiler warnings out of the reviewer's diagnostics."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        warnings.simplefilter("ignore", DeprecationWarning)
        return ast.parse(source_text.removeprefix("\ufeff"), filename=path)


def parse_error(error: BaseException) -> str:
    return next((label for kind, label in _PARSE_ERROR_REASONS if isinstance(error, kind)), "invalid-source")


_Function = ast.FunctionDef | ast.AsyncFunctionDef
_FIELDS = ("literal_private_patches", "imported_private_calls", "bare_raises", "uncaptured_raises", "mega_test_defs",
           "nested_helpers", "nested_helper_loc", "multi_statement_raises", "not_hasattr", "missing_visible_assert", "new_defs", "param_rows")


def bounded_tree(text: str, limit: int, path: str) -> tuple[ast.Module | None, str | None]:
    if "\x00" in text:
        return None, "nul-byte"
    try:
        tree = parse_python(text, path)
    except (SyntaxError, RecursionError, ValueError, OverflowError, MemoryError) as error:
        return None, parse_error(error)
    stack: list[tuple[ast.AST, int]] = [(tree, 0)]
    while stack:
        node, depth = stack.pop()
        limit -= 1
        if limit < 0:
            return None, "ast-node-limit"
        if depth > MAX_AST_DEPTH:
            return None, "ast-depth-limit"
        stack.extend((child, depth + 1) for child in ast.iter_child_nodes(node))
    return tree, None


def large_integer(value: object) -> TypeGuard[int]:
    # 2048 bits fit in 617 decimal digits, below Python's minimum configurable limit of 640.
    return isinstance(value, int) and value.bit_length() > 2048


_Definition = _Function | ast.ClassDef


def bound_names(node: ast.AST) -> tuple[str, ...]:
    """Names invalidating an import binding in the current namespace."""
    match node:
        case ast.Name(id=name, ctx=ast.Store() | ast.Del()) | ast.arg(arg=name):
            return (name,)
        case ast.FunctionDef(name=name) | ast.AsyncFunctionDef(name=name) | ast.ClassDef(name=name):
            return (name,)
        case (ast.ExceptHandler(name=str(name)) | ast.MatchAs(name=str(name))
              | ast.MatchStar(name=str(name)) | ast.MatchMapping(rest=str(name))):
            return (name,)
        case ast.Global(names=names) | ast.Nonlocal(names=names):
            return tuple(names)
        case ast.Import() | ast.ImportFrom():
            return tuple(a.asname or a.name.partition(".")[0] for a in node.names)
    return ()


def definition_header(node: _Definition | ast.Lambda) -> Iterator[ast.AST]:
    """Expressions evaluated by the defining scope, excluding parameter bindings."""
    if not isinstance(node, ast.Lambda):
        yield from node.decorator_list
    if isinstance(node, ast.ClassDef):
        yield from node.bases
        yield from node.keywords
        return
    yield from node.args.defaults
    yield from (value for value in node.args.kw_defaults if value is not None)
    for arg in ast.iter_child_nodes(node.args):
        if isinstance(arg, ast.arg) and arg.annotation:
            yield arg.annotation
    if isinstance(node, _Function) and node.returns:
        yield node.returns


def ordered_children(node: ast.AST) -> list[ast.AST]:
    # A store takes effect after the value is evaluated.
    if isinstance(node, ast.Assign):
        return [node.value, *node.targets]
    if isinstance(node, ast.AnnAssign) and node.value:
        return [node.value, node.target, node.annotation]
    if isinstance(node, ast.NamedExpr | ast.AugAssign):
        return [node.value, node.target]
    children = list(ast.iter_child_nodes(node))
    if isinstance(node, ast.comprehension):
        children[:2] = [node.iter, node.target]
    return children


def definitions(tree: ast.Module) -> Iterator[tuple[str, _Definition]]:
    stack: list[tuple[str, ast.AST]] = [("", tree)]
    while stack:
        prefix, node = stack.pop()
        if isinstance(node, _Definition):
            yield prefix + node.name, node
            prefix += node.name + "."
            if isinstance(node, _Function):
                prefix += "<locals>."
        stack.extend((prefix, child) for child in reversed(list(ast.iter_child_nodes(node))))


def _role(node: _Definition) -> str:
    if isinstance(node, ast.ClassDef):
        return "class"
    for dec in node.decorator_list:
        role = dotted_name(dec.func if isinstance(dec, ast.Call) else dec).rsplit(".", 1)[-1]
        if role in {"property", "getter"}:
            return "getter"
        if role in {"overload", "setter", "deleter"}:
            return role
    return "function"


class _Span(NamedTuple):
    start: int
    end: int
    digest: bytes
    role: str


def _span(lines: list[str], node: _Definition) -> _Span:
    first = node.decorator_list[0].lineno if node.decorator_list else node.lineno
    end = node.end_lineno or node.lineno
    digest = hashlib.sha256("\n".join(lines[first - 1:end]).encode()).digest()
    return _Span(first, end, digest, _role(node))


def _exact_copies(spans: list[_Span], available: Counter[bytes], edits: list[int]) -> set[_Span]:
    """Prefer unchanged copies when there are fewer exact matches on the other endpoint."""
    if edits and len(spans) > 1:
        spans = sorted(spans, key=lambda s: bisect.bisect_left(edits, s.start) < bisect.bisect_right(edits, s.end))
    selected = set()
    for span in spans:
        if available[span.digest]:
            selected.add(span)
            available[span.digest] -= 1
    return selected


class DefinitionHistory:
    """One path's ordered occurrences. Reserve all exact matches before pairing residual roles."""

    def __init__(self, items: Iterable[tuple[str, _Definition]], text: str) -> None:
        lines = text.split("\n")
        self.spans: dict[str, Counter[bytes]] = defaultdict(Counter)
        self.occurrences: dict[str, list[_Span]] = defaultdict(list)
        for name, node in items:
            span = _span(lines, node)
            self.spans[name][span.digest] += 1
            self.occurrences[name].append(span)

    def match(self, items: Iterable[tuple[str, _Definition]], text: str, *,
              added: set[int] | None = None, removed: set[int] | None = None) -> dict[ast.AST, Previous]:
        lines = text.split("\n")
        heads: dict[str, list[tuple[_Span, _Definition]]] = defaultdict(list)
        for name, node in items:
            if name in self.spans:
                heads[name].append((_span(lines, node), node))
        inserted, deleted = sorted(added or ()), sorted(removed or ())
        result: dict[ast.AST, Previous] = {}
        for name, group in heads.items():
            base = self.occurrences[name]
            head = [span for span, _ in group]
            old = _exact_copies(base, Counter(s.digest for s in head), deleted)
            new = _exact_copies(head, self.spans[name].copy(), inserted)
            exact: dict[bytes, deque[_Span]] = defaultdict(deque)
            residual: dict[str, deque[_Span]] = defaultdict(deque)
            for span in base:
                if span in old:
                    exact[span.digest].append(span)
                else:
                    residual[span.role].append(span)
            for span, node in group:
                queue = exact[span.digest] if span in new else residual[span.role]
                if queue:
                    prior = queue.popleft()
                    result[node] = Previous(prior.start, prior.end, span in new)
        return result


Analysis = tuple[ast.Module, set[int], Signals]


def analyze_file(before: str | None, after: str, *, path: str, is_test: bool) -> tuple[Analysis | None, str | None]:
    """Share the bounded diff and validated head AST with the branch scorer."""
    removed: set[int] = set()
    changed, error = changed_after_lines(before, after, removed)
    if changed is None or (not is_test and not changed):
        return None, error
    tree, error = bounded_tree(after, MAX_TEST_NODES if is_test else MAX_AST_NODES, path)
    if tree is None:
        return None, error
    if not is_test:
        return (tree, changed, Signals()), None
    base = None
    if before is not None:
        base, error = bounded_tree(before, MAX_TEST_NODES, path)
        if base is None:
            return None, error
    if not changed and not removed:
        return None, None
    old = {}
    if base is not None and before is not None:
        history = DefinitionHistory(definitions(base), normalize_newlines(before))
        old = history.match(definitions(tree), normalize_newlines(after), added=changed, removed=removed)
    return (tree, changed, test_signals(tree, old, changed, removed)), None


def _size(data: dict) -> int:
    # Reviewer prompts and workspace Markdown use the standard JSON separators.
    return len(json.dumps(data, ensure_ascii=False).encode())


def _fit_omissions(result: dict, omissions: dict[str, list[str]], limit: int) -> None:
    selected: dict[str, list[str]] = {}
    for index in range(5):
        for reason, paths in omissions.items():
            if index < len(paths):
                trial = selected | {reason: paths[:index + 1]}
                if _size({**result, "omitted_examples": trial}) <= limit:
                    selected = trial
    if selected:
        result["omitted_examples"] = selected


def coverage_reservation(report: dict) -> dict:
    """Reserve status and coverage counts before ranking production hotspots."""
    result = {key: report[key] for key in ("authority_effect", "status", "analyzed_paths", "omitted_paths")}
    result["truncated"] = True
    return result


def _compact_counts(report: dict, limit: int) -> dict:
    result = coverage_reservation(report)
    if _size(result) > limit:
        result.pop("analyzed_paths")
        result.pop("omitted_paths")
        if _size(result) >= limit:
            return result
    for key in ("omitted_paths", "analyzed_paths", "language_scope", "non_python_code_paths", "eligible_paths",
                "unsupported_paths", "skipped_non_python_test_paths", "limitations", "skip_counts", *_FIELDS):
        if report.get(key) and _size({**result, key: report[key]}) <= limit:
            result[key] = report[key]
    return result


def compact(report: dict, limit: int) -> dict:
    """Keep coverage and counts ahead of examples. Never imply omitted signals were zero."""
    if _size(report) <= limit:
        return report
    result = {**report, "truncated": True}
    pointers = result.pop("pointers", {})
    omissions = result.pop("omitted_examples", {})
    if _size(result) > limit:
        reduced = _compact_counts(report, limit)
        if omissions and _size(reduced) < limit:
            _fit_omissions(reduced, omissions, limit)
        return reduced
    _fit_omissions(result, omissions, limit)
    selected: dict[str, list[str]] = {}
    for index in range(3):
        for key in _FIELDS:
            examples = pointers.get(key, [])
            if index < len(examples):
                trial = {**selected, key: examples[:index + 1]}
                if _size({**result, "pointers": trial}) <= limit:
                    selected = trial
    return {**result, "pointers": selected} if selected else result


COVERAGE_STATES = ("ok", "not-applicable", "partial", "unavailable", "error")


def coverage_status(analyzed: int, omitted: bool, invalid: bool) -> str:
    if analyzed:
        return "partial" if omitted else "ok"
    if invalid:
        return "error"
    return "unavailable" if omitted else "not-applicable"


def build_coverage(analyzed: int, skipped: Mapping[str, str], unsupported: int, *,
                   limitations: Iterable[str] = ()) -> dict[str, Any]:
    """Count a path once, even if several endpoint failures limit its analysis."""
    reasons = Counter(skipped.values())
    notes = sorted(set(reasons).union(limitations))
    examples: dict[str, list[str]] = defaultdict(list)
    for path in sorted(skipped):
        group = examples[skipped[path]]
        if len(group) < 5:
            group.append(sanitize_path(path))
    return dict(status=coverage_status(analyzed, bool(notes), not INVALID_SOURCE_REASONS.isdisjoint(notes)),
                language_scope="python-only", eligible_paths=analyzed + len(skipped),
                analyzed_paths=analyzed, omitted_paths=len(skipped), unsupported_paths=unsupported,
                skip_counts=dict(sorted(reasons.items())), omitted_examples=dict(examples), limitations=notes)


class Change(NamedTuple):
    path: str
    before: str | None
    after: str
    churn: int = 0


_RUST_TEST = re.compile(
    r"^[ \t]*#[ \t]*\[[ \t]*(?:cfg[ \t]*\([ \t]*test[ \t]*\)|"
    r"(?:\w+[ \t]*::[ \t]*)*test(?:[ \t]*\([^\]\r\n]*\))?)[ \t]*\]", re.MULTILINE,
)


@dataclass
class Summary:
    """Aggregate path coverage independently of findings and branch rankings."""

    analyzed: int = 0
    skipped: dict[str, str] = field(default_factory=dict)
    non_python: set[str] = field(default_factory=set)
    non_python_code: set[str] = field(default_factory=set)
    limitations: set[str] = field(default_factory=set)
    counts: Counter[str] = field(default_factory=Counter)
    pointers: dict[str, list[str]] = field(default_factory=dict)

    def note_non_python(self, paths: Iterable[str]) -> None:
        for path in paths:
            if not path.endswith(".py") and classify_change_path(path) in ("prod_code", "test"):
                self.non_python_code.add(path)
            if is_non_python_test(path):
                self.non_python.add(path)
                self.skip("non-python-test-files", path)

    def note_rust(self, path: str, text: str) -> None:
        if path not in self.non_python and _RUST_TEST.search(text.removeprefix("\ufeff")):
            self.non_python.add(path)
            self.skip("non-python-test-files", path)

    def skip(self, error: str, path: str | None = None) -> None:
        if path is not None:
            self.skipped.setdefault(path, error)
        self.limitations.add(error)

    def record(self, path: str, signals: Signals, error: str | None) -> None:
        if error:
            self.skip(error, path)
            return
        self.analyzed += 1
        self.counts.update(signals.counts)
        for key, lines in signals.lines.items():
            items = self.pointers.setdefault(key, [])
            items.extend(f"{sanitize_path(path)}:{line}" for line in sorted(lines)[:3 - len(items)])

    def analyze(self, change: Change, blobs: Mapping[str, str]) -> None:
        if change.path.endswith(".rs"):
            self.note_rust(change.path, blobs.get(change.after, ""))
            return
        if change.after not in blobs or (change.before is not None and change.before not in blobs):
            self.skip("blob-unavailable", change.path)
            return
        before = blobs[change.before] if change.before is not None else None
        analysis, error = analyze_file(before, blobs[change.after], path=change.path, is_test=True)
        self.record(change.path, analysis[2] if analysis else Signals(), error)

    def totals(self) -> dict[str, Any]:
        data = build_coverage(self.analyzed, self.skipped, len(self.non_python), limitations=self.limitations)
        data.update(authority_effect="none", skipped_non_python_test_paths=len(self.non_python),
                    non_python_code_paths=len(self.non_python_code), truncated=False, pointers=self.pointers)
        if self.analyzed:
            data.update({key: self.counts[key] for key in _FIELDS})
        return data

    def report(self, max_output_bytes: int = MAX_OUTPUT_BYTES) -> dict[str, Any]:
        if type(max_output_bytes) is not int or max_output_bytes < 256:
            raise ValueError("max_output_bytes must be an integer >= 256")
        return compact(self.totals(), min(MAX_OUTPUT_BYTES, max_output_bytes))


def select_paths(changes: list[Change], summary: Summary) -> list[Change]:
    """Identify source candidates. Only validated Python endpoints can spend a test slot."""
    summary.note_non_python(c.path for c in changes)
    candidates: dict[str, Change] = {}
    for c in changes:
        if c.path.endswith(".py") and classify_change_path(c.path) == "test":
            candidates.setdefault(c.path, c)
        elif c.path.endswith(".rs") and c.path not in summary.non_python:
            candidates.setdefault(c.path, Change(c.path, None, c.after))
    return list(candidates.values())


def _ranked(changes: list[Change], sizes: Mapping[str, int]) -> Iterator[Change]:
    for mode_only in (False, True):
        groups: dict[str, list[Change]] = defaultdict(list)
        for change in changes:
            if (change.before == change.after) == mode_only:
                groups[change.path.rpartition("/")[0]].append(change)
        queue = deque()
        for directory in sorted(groups):
            group = sorted(groups[directory], key=lambda c: (-c.churn, c.before is not None, -sizes[c.after], c.path))
            queue.append(deque(group))
        while queue:
            paths = queue.popleft()
            yield paths.popleft()
            if paths:
                queue.append(paths)


def select_blobs(changes: list[Change], sizes: Mapping[str, int], summary: Summary) -> list[Change]:
    """Charge both endpoints per path before payload reads. Rust probes use only residual bytes."""
    eligible, rust = [], []
    for change in changes:
        lengths = [sizes.get(oid, -1) for oid in (change.before, change.after) if oid is not None]
        if change.path.endswith(".rs"):
            rust.append(change)
        elif min(lengths) < 0:
            summary.skip("blob-unavailable", change.path)
        elif max(lengths) > MAX_FILE_BYTES:
            summary.skip("file-too-large", change.path)
        else:
            eligible.append(change)
    remaining = MAX_TOTAL_BYTES
    selected = []
    for change in _ranked(eligible, sizes):
        cost = sizes[change.after] + (sizes[change.before] if change.before else 0)
        if len(selected) >= MAX_TEST_PATHS:
            summary.skip("test-path-limit", change.path)
        elif cost > remaining:
            summary.skip("total-byte-limit", change.path)
        else:
            remaining -= cost
            selected.append(change)
    for change in sorted(rust):
        if 0 <= sizes.get(change.after, -1) <= min(remaining, MAX_FILE_BYTES):
            remaining -= sizes[change.after]
            selected.append(change)
    return selected


def _packet_changes(rows: list, summary: Summary) -> Iterator[Change]:
    for row in rows:
        if not isinstance(row, Mapping) or not isinstance(path := row.get("path"), str):
            summary.skip("packet-metadata-unavailable")
            continue
        if row.get("status") == "D":
            continue
        before, after = row.get("before"), row.get("after")
        old = before.get("git_object") if isinstance(before, Mapping) else None
        new = after.get("git_object") if isinstance(after, Mapping) else None
        if not isinstance(new, str) or (path.endswith(".py") and row.get("status") == "M" and not isinstance(old, str)):
            if path.endswith(".py") and classify_change_path(path) == "test":
                summary.skip("packet-metadata-unavailable", path)
            else:
                summary.note_non_python([path])
            continue
        yield Change(path, old if isinstance(old, str) else None, new)


def _patch_churn(diff: str) -> dict[str, int]:
    """Use the packet's Git hunk lines, including moves and header-like edits."""
    churn: Counter[str] = Counter()
    path, in_hunk = "", False
    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            path, in_hunk = "", False
        elif line.startswith("@@ "):
            in_hunk = True
        elif in_hunk:
            if path and line.startswith(("+", "-")):
                churn[path] += 1
        elif line.startswith("+++ "):
            target = line[4:].rstrip("\t")
            if target.startswith('"b/') and target.endswith('"'):
                # Portable packet paths can contain Git-quoted UTF-8 octets.
                raw = re.sub(rb"\\([0-3][0-7]{2})", lambda m: bytes([int(m[1], 8)]), target[1:-1].encode())
                target = raw.decode("utf-8", "replace")
            path = target[2:] if target.startswith("b/") else ""
    return churn


def _packet_churn(change: Change, texts: Mapping[str, str], sizes: Mapping[str, int]) -> int:
    # For missing hunks, estimate churn without running Myers on unselected paths.
    if change.before == change.after or sizes.get(change.after, 0) > MAX_FILE_BYTES:
        return 0
    after = texts.get(change.after, "")
    if not change.before:
        return after.count("\n") + int(bool(after) and not after.endswith("\n"))
    if sizes.get(change.before, 0) > MAX_FILE_BYTES:
        return 0
    counts = Counter(after.split("\n"))
    counts.subtract(texts.get(change.before, "").split("\n"))
    return sum(map(abs, counts.values()))


def select_packet(packet: Mapping[str, Any], summary: Summary) -> tuple[list[Change], dict[str, str]]:
    """Apply the same path and byte budgets before either packet analyzer parses tests."""
    source, rows = packet.get("source"), packet.get("changes")
    if not isinstance(source, Mapping) or not isinstance(rows, list) or not isinstance(blobs := source.get("blobs"), Mapping):
        summary.skip("packet-metadata-unavailable")
        return [], {}
    changes = select_paths(list(_packet_changes(rows, summary)), summary)
    texts = {oid: blob["text"] for change in changes for oid in (change.before, change.after)
             if oid and isinstance(blob := blobs.get(oid), Mapping) and isinstance(blob.get("text"), str)}
    sizes = {oid: len(text.encode("utf-8", errors="surrogatepass")) for oid, text in texts.items()}
    diff = source.get("diff")
    churn = _patch_churn(diff) if isinstance(diff, str) and any(c.before and c.before != c.after for c in changes) else {}
    fallback = {}
    ranked = []
    for c in changes:
        if c.path.endswith(".rs"):
            ranked.append(c)
        elif c.path in churn:
            ranked.append(c._replace(churn=churn[c.path]))
        else:
            pair = c.before, c.after
            if pair not in fallback:
                fallback[pair] = _packet_churn(c, texts, sizes)
            ranked.append(c._replace(churn=fallback[pair]))
    tests = []
    for change in select_blobs(ranked, sizes, summary):
        if change.path.endswith(".rs"):
            summary.note_rust(change.path, texts[change.after])
        else:
            tests.append(change)
    return tests, texts


def analyze_packet(packet: Mapping[str, Any], *, max_output_bytes: int = MAX_OUTPUT_BYTES) -> dict:
    """Summarize verified candidate test sources without modifying the packet."""
    summary = Summary()
    changes, texts = select_packet(packet, summary)
    for change in changes:
        summary.analyze(change, texts)
    return summary.report(max_output_bytes)
