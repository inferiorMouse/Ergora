"""Bounded, source-only Python change analysis and advisory test hygiene."""

from __future__ import annotations

import ast
import bisect
import json
import re
import warnings
from collections import ChainMap, Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, NamedTuple, TypeGuard

from ergora.storage.git import classify_change_path, is_non_python_test

MAX_TEST_NODES = 80_000
MAX_TEST_PATHS = 20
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
_Scope = ast.Module | ast.ClassDef | _Function
_ScopeInfo = tuple[_Scope, tuple[str, ...], list[ast.AST]]
_BROAD = {"ValueError", "TypeError", "RuntimeError", "OSError", "Exception", "BaseException"}
_CATCH_ALL = {"", ".*", ".+", "^.*$", "^.+$"}
_FIELDS = ("literal_private_patches", "imported_private_calls", "bare_raises", "uncaptured_raises", "mega_test_defs",
           "nested_helpers", "nested_helper_loc", "multi_statement_raises", "not_hasattr", "missing_visible_assert", "new_defs", "param_rows")


@dataclass
class Signals:
    counts: Counter[str] = field(default_factory=Counter)
    lines: dict[str, list[int]] = field(default_factory=dict)

    def hit(self, key: str, line: int) -> None:
        self.counts[key] += 1
        pointers = self.lines.setdefault(key, [])
        if len(pointers) < 3 and line not in pointers:
            pointers.append(line)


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


def _scopes(tree: ast.Module) -> Iterator[_ScopeInfo]:
    """Visit each node in just one lexical scope, including helpers beneath control flow."""
    pending: list[tuple[_Scope, tuple[str, ...]]] = [(tree, ())]
    while pending:
        owner, prefix = pending.pop()
        nodes: list[ast.AST] = []
        stack = list(ast.iter_child_nodes(owner))
        while stack:
            node = stack.pop()
            nodes.append(node)
            if isinstance(node, _Function | ast.ClassDef):
                pending.append((node, (*prefix, node.name)))
            else:
                stack.extend(ast.iter_child_nodes(node))
        yield owner, prefix, nodes


def large_integer(value: object) -> TypeGuard[int]:
    # 2048 bits fit in 617 decimal digits, below Python's minimum configurable limit of 640.
    return isinstance(value, int) and value.bit_length() > 2048


def dotted_name(expr: ast.expr) -> str:
    parts = []
    while isinstance(expr, ast.Attribute):
        parts.append(expr.attr)
        expr = expr.value
    return ".".join([expr.id, *reversed(parts)]) if isinstance(expr, ast.Name) else ""


def _literal(node: ast.expr | None) -> str:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""


def _private(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _production(target: str) -> bool:
    module, _, name = target.rpartition(".")
    if not module or not _private(name):
        return False
    parts = module.split(".")
    if {"__main__", "__name__"}.intersection(parts):
        return False
    return (classify_change_path(module.replace(".", "/") + "/__init__.py") == "prod_code"
            and all(classify_change_path(part + ".py") == "prod_code" for part in parts))


def _bindings(nodes: list[ast.AST]) -> dict[str, str]:
    bindings: dict[str, str] = {}
    for node in reversed(nodes):
        if isinstance(node, ast.Import | ast.ImportFrom):
            for alias in node.names:
                if isinstance(node, ast.ImportFrom):
                    bindings[alias.asname or alias.name] = f"{node.module or ''}.{alias.name}"
                else:
                    root = alias.name.split(".")[0]
                    bindings[alias.asname or root] = alias.name if alias.asname else root
        elif isinstance(node, ast.arg):
            bindings[node.arg] = ""
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bindings[node.id] = ""
        elif isinstance(node, _Function | ast.ClassDef):
            bindings[node.name] = ""
    return bindings


def _resolve(name: str, bindings: Mapping[str, str]) -> str:
    root, dot, rest = name.partition(".")
    target = bindings.get(root, "")
    return target + dot + rest if target else ""


def _argument(call: ast.Call, index: int, key: str) -> ast.expr | None:
    if len(call.args) > index:
        return call.args[index]
    return next((kw.value for kw in call.keywords if kw.arg == key), None)


def _patch(call: ast.Call, name: str, bindings: Mapping[str, str], aliases: set[str]) -> bool:
    first = _argument(call, 0, "target")
    if name in {"patch", "mock.patch", "unittest.mock.patch"}:
        return _production(_literal(first))
    owner, _, method = name.rpartition(".")
    setter = owner in aliases and method == "setattr"
    if setter and _literal(first):
        return _production(_literal(first))
    if not setter and name not in {"patch.object", "mock.patch.object", "unittest.mock.patch.object"}:
        return False
    target = dotted_name(first) if first else ""
    root = target.partition(".")[0]
    if not root or root in {"self", "cls"} or bindings.get(root) == "":
        return False
    attr = _literal(_argument(call, 1, "name" if setter else "attribute"))
    return _production(f"{_resolve(target, bindings) or target}.{attr}")


def _captures(nodes: list[ast.AST]) -> tuple[set[str], set[ast.expr]]:
    aliases = {"monkeypatch"}
    captured = set()
    uses: dict[str, list[tuple[int, bool]]] = defaultdict(list)
    for node in nodes:
        if isinstance(node, ast.Name):
            uses[node.id].append((node.lineno, isinstance(node.ctx, ast.Load)))
    for refs in uses.values():
        refs.sort()
    for item in nodes:
        if not isinstance(item, ast.withitem) or not isinstance(item.optional_vars, ast.Name):
            continue
        call, var = item.context_expr, item.optional_vars.id
        if isinstance(call, ast.Call) and dotted_name(call.func) == "monkeypatch.context":
            aliases.add(var)
        refs = uses[var]
        idx = bisect.bisect_right(refs, (item.optional_vars.lineno, False))
        if idx < len(refs) and refs[idx][1]:
            captured.add(call)
    return aliases, captured


def _bare(call: ast.Call, captured: set[ast.expr]) -> bool:
    pattern = next((kw.value for kw in call.keywords if kw.arg == "match"), None)
    if isinstance(pattern, ast.Constant) and isinstance(pattern.value, str):
        return pattern.value in _CATCH_ALL
    if pattern is not None or call in captured or len(call.args) > 1 or any(kw.arg == "check" for kw in call.keywords):
        return False
    arg = _argument(call, 0, "expected_exception")
    if arg is None:
        return False
    classes = arg.elts if isinstance(arg, ast.Tuple) else [arg]
    return any(dotted_name(cls).removeprefix("builtins.") in _BROAD for cls in classes)


def _touches(lines: list[int], node: ast.expr | ast.stmt) -> bool:
    return bisect.bisect_left(lines, node.lineno) < bisect.bisect_right(lines, node.end_lineno or node.lineno)


def _hazards(node: ast.AST, bindings: Mapping[str, str], lines: list[int], signals: Signals) -> None:
    if isinstance(node, ast.With) and len(node.body) >= 3 and _touches(lines, node):
        for item in node.items:
            if isinstance(item.context_expr, ast.Call):
                name = dotted_name(item.context_expr.func)
                if (_resolve(name, bindings) or name) == "pytest.raises":
                    signals.hit("multi_statement_raises", node.lineno)
                    break
    if (isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not)
            and isinstance(node.operand, ast.Call) and dotted_name(node.operand.func) in {"hasattr", "builtins.hasattr"}
            and _touches(lines, node)):
        signals.hit("not_hasattr", node.lineno)


def _sites(nodes: list[ast.AST], bindings: Mapping[str, str], lines: list[int], signals: Signals) -> None:
    aliases, captured = _captures(nodes)
    for node in nodes:
        _hazards(node, bindings, lines, signals)
        if not isinstance(node, ast.Call) or not _touches(lines, node):
            continue
        name = dotted_name(node.func)
        resolved = _resolve(name, bindings)
        if _patch(node, resolved or name, bindings, aliases):
            signals.hit("literal_private_patches", node.lineno)
        if _production(resolved):
            signals.hit("imported_private_calls", node.lineno)
        if (resolved or name) == "pytest.raises":
            if _bare(node, captured):
                signals.hit("bare_raises", node.lineno)
            if (node not in captured and len(node.args) <= 1 and _argument(node, 0, "expected_exception")
                    and not any(kw.arg in {"match", "check"} for kw in node.keywords)):
                signals.hit("uncaptured_raises", node.lineno)


def _span(node: _Function) -> int:
    return (node.end_lineno or node.lineno) - node.lineno + 1


def _single_use(scopes: list[_ScopeInfo], old: set[tuple[str, ...]]) -> dict[str, int]:
    uses = Counter(node.id for _, _, nodes in scopes for node in nodes
                   if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load))
    return {fn.name: _span(fn) for fn, key, _ in scopes if isinstance(fn, _Function) and len(key) == 1
            and not fn.name.startswith("test_") and key not in old and uses[fn.name] == 1}


def _fixture_name(fn: _Function, bindings: Mapping[str, str]) -> str | None:
    for dec in fn.decorator_list:
        name = dotted_name(dec.func if isinstance(dec, ast.Call) else dec)
        if (_resolve(name, bindings) or name) == "pytest.fixture":
            if isinstance(dec, ast.Call):
                return _literal(_argument(dec, 0, "name")) or fn.name
            return fn.name
    return None


@dataclass
class _Checks:
    helpers: set[str] = field(default_factory=set)
    fixtures: dict[tuple[str, ...], set[str]] = field(default_factory=lambda: defaultdict(set))
    methods: set[tuple[str, ...]] = field(default_factory=set)
    direct: set[_Function] = field(default_factory=set)

    def called_names(self, fn: _Function, scope: tuple[str, ...], nodes: list[ast.AST]) -> set[str]:
        params = {n.arg for n in nodes if isinstance(n, ast.arg)}
        nested = {n.name for n in nodes if isinstance(n, _Function) and n in self.direct}
        rebound = {n.id for n in nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
        called = {n.func.id for n in nodes if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
        module = (called & self.helpers) - _bindings(nodes).keys()
        fixtures = (params & self.fixtures[()]) | (params & self.fixtures[scope])
        verified = module | ((fixtures | nested) - rebound)
        args = fn.args.posonlyargs + fn.args.args
        if scope and args and args[0].arg in {"self", "cls"} - rebound:
            verified.update(f"{args[0].arg}.{n.attr}" for n in nodes if isinstance(n, ast.Attribute)
                            and (*scope, n.attr) in self.methods)
        return verified

    def fixture_checks(self, nodes: list[ast.AST], module: Mapping[str, str]) -> bool:
        returned = [n.value for n in nodes if isinstance(n, ast.Return | ast.Yield)]
        inner = {n.name for n in nodes if isinstance(n, _Function) and n in self.direct}
        return bool(returned) and all(
            (isinstance(value, ast.Name) and value.id in inner)
            or (isinstance(value, ast.Lambda) and _assertion(value.body, module)) for value in returned)


def _assertion(node: ast.AST, module: Mapping[str, str]) -> bool:
    if isinstance(node, ast.Call):
        name = dotted_name(node.func)
        return (_resolve(name, module) or name) in {"pytest.raises", "pytest.fail"}
    return isinstance(node, ast.Assert)


def _assertion_helpers(scopes: list[_ScopeInfo]) -> _Checks:
    checks = _Checks()
    module = _bindings(scopes[0][2])
    classes = {key for owner, key, _ in scopes if isinstance(owner, ast.ClassDef)}
    for fn, key, nodes in reversed(scopes):
        if not isinstance(fn, _Function):
            continue
        if any(_assertion(n, module) for n in nodes):
            checks.direct.add(fn)
        scope = key[:-1]
        if scope and scope not in classes:
            continue
        if fixture := _fixture_name(fn, module):
            if checks.fixture_checks(nodes, module):
                checks.fixtures[scope].add(fixture)
        elif fn in checks.direct:
            if scope:
                checks.methods.add(key)
            else:
                checks.helpers.add(fn.name)
    return checks


def _test_body(fn: _Function, nodes: list[ast.AST], helpers: dict[str, int], verified: set[str], signals: Signals) -> None:
    visible = False
    span = _span(fn)
    for node in nodes:
        if isinstance(node, ast.Assert):
            visible = True
        elif isinstance(node, ast.Call):
            name = dotted_name(node.func)
            span += helpers.get(name, 0)
            last = getattr(node.func, "attr", name)
            visible |= name in verified or last.startswith("assert") or last in {"raises", "fail"}
    if span >= 100:
        signals.hit("mega_test_defs", fn.lineno)
    if not visible:
        signals.hit("missing_visible_assert", fn.lineno)


def _params(fn: _Function, changed: list[int], signals: Signals) -> None:
    for dec in fn.decorator_list:
        if not isinstance(dec, ast.Call) or not dotted_name(dec.func).endswith(".parametrize"):
            continue
        rows = _argument(dec, 1, "argvalues")
        if isinstance(rows, ast.List | ast.Tuple):
            for row in rows.elts:
                if _touches(changed, row):
                    signals.hit("param_rows", row.lineno)


def _scan_sites(scopes: list[_ScopeInfo], lines: list[int], signals: Signals) -> None:
    # A method closes over the enclosing function or module, not the class namespace.
    enclosing: dict[ast.AST, ChainMap[str, str]] = {}
    for owner, _, nodes in scopes:
        parent = enclosing.pop(owner, ChainMap())
        bindings = parent.new_child(_bindings(nodes))
        _sites(nodes, bindings, lines, signals)
        for node in nodes:
            if isinstance(owner, _Function) and isinstance(node, _Function) and _touches(lines, node):
                signals.hit("nested_helpers", node.lineno)
                signals.counts["nested_helper_loc"] += _span(node)
            if isinstance(node, _Function | ast.ClassDef):
                enclosing[node] = parent if isinstance(owner, ast.ClassDef) else bindings


def test_signals(tree: ast.Module, old: set[tuple[str, ...]], changed: set[int], removed: set[int]) -> Signals:
    signals = Signals()
    scopes = list(_scopes(tree))
    helpers = _single_use(scopes, old)
    checks = _assertion_helpers(scopes)
    lines, touched = sorted(changed), sorted(changed | removed)
    _scan_sites(scopes, lines, signals)
    nested: set[ast.AST] = set()
    for owner, key, nodes in scopes:
        if isinstance(owner, _Function) or owner in nested:
            nested.update(n for n in nodes if isinstance(n, _Function | ast.ClassDef))
        if owner in nested or not isinstance(owner, _Function) or not owner.name.startswith("test_"):
            continue
        if not (_touches(touched, owner) or any(_touches(touched, d) for d in owner.decorator_list)):
            continue
        if key not in old:
            signals.hit("new_defs", owner.lineno)
        _params(owner, lines, signals)
        _test_body(owner, nodes, helpers, checks.called_names(owner, key[:-1], nodes), signals)
    return signals


Analysis = tuple[ast.Module, set[int], Signals]


def analyze_file(before: str | None, after: str, *, path: str, is_test: bool) -> tuple[Analysis | None, str | None]:
    """Share the bounded diff and validated head AST with the branch scorer."""
    removed: set[int] = set()
    changed, error = _changed_after_lines(before, after, removed)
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
    old = {key for fn, key, _ in _scopes(base) if isinstance(fn, _Function)} if base else set()
    return (tree, changed, test_signals(tree, old, changed, removed)), None


def _size(data: dict) -> int:
    # Reviewer prompts and workspace Markdown use the standard JSON separators.
    return len(json.dumps(data, ensure_ascii=False).encode())


def compact(report: dict, limit: int) -> dict:
    """Keep coverage and counts ahead of examples. Never imply omitted signals were zero."""
    if _size(report) <= limit:
        return report
    result = {**report, "truncated": True}
    pointers = result.pop("pointers", {})
    if _size(result) > limit:
        result = {key: result[key] for key in ("authority_effect", "status", "analyzed_paths", "omitted_paths", "truncated")}
        if _size(result) > limit:
            result.pop("analyzed_paths")
            result.pop("omitted_paths")
        for key in ("omitted_paths", "analyzed_paths", "language_scope", "non_python_code_paths", "eligible_paths", "skipped_non_python_test_paths", "limitations", *_FIELDS):
            if report.get(key) and _size({**result, key: report[key]}) <= limit:
                result[key] = report[key]
        return result
    selected: dict[str, list[str]] = {}
    for index in range(3):
        for key in _FIELDS:
            examples = pointers.get(key, [])
            if index < len(examples):
                trial = {**selected, key: examples[:index + 1]}
                if _size({**result, "pointers": trial}) <= limit:
                    selected = trial
    return {**result, "pointers": selected} if selected else result


def coverage_status(analyzed: int, omitted: bool, invalid: bool) -> str:
    if analyzed:
        return "partial" if omitted else "ok"
    if invalid:
        return "error"
    return "unavailable" if omitted else "not-applicable"


class Change(NamedTuple):
    path: str
    before: str | None
    after: str


@dataclass
class Summary:
    """Aggregate path coverage independently of findings and branch rankings."""

    analyzed: int = 0
    omitted: int = 0
    non_python: int = 0
    non_python_code: int = 0
    limitations: set[str] = field(default_factory=set)
    counts: Counter[str] = field(default_factory=Counter)
    pointers: dict[str, list[str]] = field(default_factory=dict)

    def note_non_python(self, paths: Iterable[str]) -> None:
        for path in paths:
            if not path.endswith(".py") and classify_change_path(path) in ("prod_code", "test"):
                self.non_python_code += 1
            if is_non_python_test(path):
                self.non_python += 1
                self.skip("non-python-test-files")

    def skip(self, error: str, count: int = 1) -> None:
        self.omitted += count
        self.limitations.add(error)

    def record(self, path: str, signals: Signals, error: str | None) -> None:
        if error:
            self.skip(error)
            return
        self.analyzed += 1
        self.counts.update(signals.counts)
        for key, lines in signals.lines.items():
            items = self.pointers.setdefault(key, [])
            items.extend(f"{sanitize_path(path)}:{line}" for line in sorted(lines)[:3 - len(items)])

    def analyze(self, change: Change, blobs: Mapping[str, str]) -> None:
        if change.after not in blobs or (change.before is not None and change.before not in blobs):
            self.skip("blob-unavailable")
            return
        before = blobs[change.before] if change.before is not None else None
        analysis, error = analyze_file(before, blobs[change.after], path=change.path, is_test=True)
        self.record(change.path, analysis[2] if analysis else Signals(), error)

    def totals(self) -> dict[str, Any]:
        invalid = not self.limitations.isdisjoint(INVALID_SOURCE_REASONS)
        status = coverage_status(self.analyzed, bool(self.limitations), invalid)
        data = dict(authority_effect="none", status=status, analyzed_paths=self.analyzed,
                    language_scope="python-only", skipped_non_python_test_paths=self.non_python,
                    eligible_paths=self.analyzed + self.omitted, non_python_code_paths=self.non_python_code,
                    omitted_paths=self.omitted, limitations=sorted(self.limitations),
                    truncated=False, pointers=self.pointers)
        if self.analyzed:
            data.update({key: self.counts[key] for key in _FIELDS})
        return data

    def report(self, max_output_bytes: int = MAX_OUTPUT_BYTES) -> dict[str, Any]:
        if type(max_output_bytes) is not int or max_output_bytes < 256:
            raise ValueError("max_output_bytes must be an integer >= 256")
        return compact(self.totals(), min(MAX_OUTPUT_BYTES, max_output_bytes))


def select_paths(changes: list[Change], summary: Summary) -> list[Change]:
    summary.note_non_python(c.path for c in changes)
    tests = sorted((c for c in changes if c.path.endswith(".py") and classify_change_path(c.path) == "test"),
                   key=lambda c: c.path)
    if len(tests) > MAX_TEST_PATHS:
        summary.skip("test-path-limit", len(tests) - MAX_TEST_PATHS)
    return tests[:MAX_TEST_PATHS]


def select_blobs(changes: list[Change], sizes: Mapping[str, int], summary: Summary) -> list[Change]:
    """Charge both endpoints per path, including repeated object IDs, before reading any Git payload."""
    remaining = MAX_TOTAL_BYTES
    selected = []
    for change in changes:
        lengths = [sizes.get(oid, -1) for oid in (change.before, change.after) if oid is not None]
        if min(lengths) < 0:
            summary.skip("blob-unavailable")
        elif max(lengths) > MAX_FILE_BYTES:
            summary.skip("file-too-large")
        elif sum(lengths) > remaining:
            summary.skip("total-byte-limit")
        else:
            remaining -= sum(lengths)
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
        if not isinstance(new, str) or (row.get("status") == "M" and not isinstance(old, str)):
            summary.skip("packet-metadata-unavailable")
            continue
        yield Change(path, old if isinstance(old, str) else None, new)


def select_packet(packet: Mapping[str, Any], summary: Summary) -> tuple[list[Change], dict[str, str]]:
    """Apply the same path and byte budgets before either packet analyzer parses tests."""
    source, rows = packet.get("source"), packet.get("changes")
    blobs = source.get("blobs") if isinstance(source, Mapping) else None
    if not isinstance(rows, list) or not isinstance(blobs, Mapping):
        summary.skip("packet-metadata-unavailable", 0)
        return [], {}
    changes = select_paths(list(_packet_changes(rows, summary)), summary)
    texts = {oid: blob["text"] for change in changes for oid in (change.before, change.after)
             if oid and isinstance(blob := blobs.get(oid), Mapping) and isinstance(blob.get("text"), str)}
    sizes = {oid: len(text.encode("utf-8", errors="surrogatepass")) for oid, text in texts.items()}
    return select_blobs(changes, sizes, summary), texts


def analyze_packet(packet: Mapping[str, Any], *, max_output_bytes: int = MAX_OUTPUT_BYTES) -> dict:
    """Summarize verified candidate test sources without modifying the packet."""
    summary = Summary()
    changes, texts = select_packet(packet, summary)
    for change in changes:
        summary.analyze(change, texts)
    return summary.report(max_output_bytes)
