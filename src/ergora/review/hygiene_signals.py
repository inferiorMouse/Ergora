"""Pure AST checks for the changed scopes in a Python test file."""

import ast
import bisect
from collections import ChainMap, Counter, defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from itertools import chain
from typing import NamedTuple

from ergora.storage.git import classify_change_path

_Function = ast.FunctionDef | ast.AsyncFunctionDef
_Scope = ast.Module | ast.ClassDef | _Function
_ScopeInfo = tuple[_Scope, tuple[str, ...], list[ast.AST]]
_BROAD = {"ValueError", "TypeError", "RuntimeError", "OSError", "Exception", "BaseException"}
_CATCH_ALL = {"", ".*", ".+", "^.*$", "^.+$"}


class Previous(NamedTuple):
    start: int
    end: int
    exact: bool


@dataclass
class Signals:
    counts: Counter[str] = field(default_factory=Counter)
    lines: dict[str, list[int]] = field(default_factory=dict)

    def hit(self, key: str, line: int) -> None:
        self.counts[key] += 1
        pointers = self.lines.setdefault(key, [])
        if len(pointers) < 3 and line not in pointers:
            pointers.append(line)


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


def _single_use(scopes: list[_ScopeInfo], old: dict[ast.AST, Previous]) -> dict[str, int]:
    uses = Counter(node.id for _, _, nodes in scopes for node in nodes
                   if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load))
    return {fn.name: _span(fn) for fn, key, _ in scopes if isinstance(fn, _Function) and len(key) == 1
            and not fn.name.startswith("test_") and fn not in old and uses[fn.name] == 1}


def _fixture_name(fn: _Function, bindings: Mapping[str, str]) -> str | None:
    for dec in fn.decorator_list:
        name = dotted_name(dec.func if isinstance(dec, ast.Call) else dec)
        if (_resolve(name, bindings) or name) == "pytest.fixture":
            if isinstance(dec, ast.Call):
                return _literal(_argument(dec, 0, "name")) or fn.name
            return fn.name
    return None


def _parameter_names(expr: ast.expr | None) -> set[str]:
    if isinstance(expr, ast.List | ast.Tuple):
        return {_literal(item) for item in expr.elts}
    return {name.strip() for name in _literal(expr).split(",")}


def _fixture_arguments(fn: _Function, method: bool, class_marks: list[ast.expr]) -> set[str]:
    args = fn.args
    required = args.args[:max(0, len(args.args) - len(args.defaults))]
    if method and not args.posonlyargs and not any(dotted_name(d) == "staticmethod" for d in fn.decorator_list):
        required = required[1:]
    names = {p.arg for p in required}
    names.update(p.arg for p, default in zip(args.kwonlyargs, args.kw_defaults, strict=True) if default is None)
    for dec in chain(fn.decorator_list, class_marks):
        if isinstance(dec, ast.Call) and dotted_name(dec.func).endswith(".parametrize"):
            indirect = _argument(dec, 2, "indirect")
            if not (isinstance(indirect, ast.Constant) and indirect.value is True):
                names -= _parameter_names(_argument(dec, 0, "argnames")) - _parameter_names(indirect)
    return names


def _body(fn: _Function) -> Iterator[ast.AST]:
    """Expressions executed by a call, excluding definitions of unused callbacks."""
    stack: list[ast.AST] = list(fn.body)
    while stack:
        node = stack.pop()
        if isinstance(node, _Function | ast.ClassDef | ast.Lambda):
            continue
        yield node
        stack.extend(ast.iter_child_nodes(node))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Lambda):
            stack.append(node.func.body)


def _assignments(nodes: list[ast.AST]) -> dict[str, ast.expr | None]:
    """Keep direct aliases and constructors only when the local has one write."""
    writes = Counter(n.id for n in nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store | ast.Del))
    bound: dict[str, ast.expr | None] = dict.fromkeys(writes)
    for node in nodes:
        if not isinstance(node, ast.Assign | ast.AnnAssign):
            continue
        for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
            if isinstance(target, ast.Name) and writes[target.id] == 1:
                bound[target.id] = node.value
    return bound


def _callee(expr: ast.expr) -> str:
    if (isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Call)
            and isinstance(expr.value.func, ast.Name)):
        return f"{expr.value.func.id}.{expr.attr}"
    return dotted_name(expr)


class _Parameter(NamedTuple):
    owner: _Function
    name: str


_Target = _Function | _Parameter | str


class _Checks:
    """Resolve calls in their lexical scope before applying external assertion conventions."""

    def __init__(self, scopes: list[_ScopeInfo]) -> None:
        self.module = scopes[0][0]
        self.parents: dict[_Scope, _Scope] = {}
        self.local_defined: dict[_Scope, dict[str, _Function]] = {}
        self.classes: dict[_Scope, dict[str, ast.ClassDef]] = {}
        self.bindings: dict[_Scope, dict[str, str]] = {}
        self.assignments: dict[_Scope, dict[str, ast.expr | None]] = {}
        self.aliases: dict[ast.expr, tuple[_Scope, str]] = {}
        self.fixtures: dict[tuple[_Scope, str], _Function] = {}
        self.injectable: dict[_Function, set[str]] = {}
        self.supplied: dict[_Parameter, list[tuple[_Function, ast.expr]]] = defaultdict(list)
        self.functions: list[_Function] = []
        for owner, _, nodes in scopes:
            self.bindings[owner] = _bindings(nodes)
            self.assignments[owner] = _assignments(nodes)
            self.local_defined[owner] = {n.name: n for n in reversed(nodes) if isinstance(n, _Function)}
            self.classes[owner] = {n.name: n for n in reversed(nodes) if isinstance(n, ast.ClassDef)}
            for node in nodes:
                if isinstance(node, _Function | ast.ClassDef):
                    self.parents[node] = owner
            if isinstance(owner, _Function):
                self.functions.append(owner)
                self._register_fixtures(owner)

    def _register_fixtures(self, fn: _Function) -> None:
        parent = self.parents[fn]
        class_marks = []
        if alias := _fixture_name(fn, self.bindings[self.module]):
            self.fixtures[parent, alias] = fn
        elif fn.name.startswith("test_"):
            while isinstance(parent, ast.ClassDef) and parent.name.startswith("Test"):
                class_marks.extend(parent.decorator_list)
                parent = self.parents[parent]
            if parent is not self.module:
                return
        else:
            return
        self.injectable[fn] = _fixture_arguments(fn, isinstance(self.parents[fn], ast.ClassDef), class_marks)

    def _method(self, fn: _Function, receiver: str, name: str) -> _Function | None:
        owner = self.parents[fn]
        while isinstance(owner, _Function):
            if receiver in self.bindings[fn]:
                return None
            fn, owner = owner, self.parents[owner]
        if not isinstance(owner, ast.ClassDef):
            return None
        args = fn.args.posonlyargs + fn.args.args
        bound = args and receiver == args[0].arg and receiver not in self.assignments[fn]
        if receiver == owner.name or (bound and not any(dotted_name(d) == "staticmethod" for d in fn.decorator_list)):
            return self.local_defined[owner].get(name)
        return None

    def _local(self, scope: _Scope, root: str, member: str) -> _Function | None:
        if not member:
            return self.local_defined[scope].get(root)
        if cls := self.classes[scope].get(root):
            return self.local_defined[cls].get(member)
        return None

    def _lexical(self, scope: _Scope) -> Iterator[_Scope]:
        yield scope
        while scope is not self.module:
            scope = self.parents[scope]
            if not isinstance(scope, ast.ClassDef):
                yield scope

    def _instance(self, scope: _Scope, receiver: str, member: str) -> _Function | None:
        value = self.assignments[scope][receiver]
        if member and isinstance(value, ast.Call) and isinstance(value.func, ast.Name):
            for current in self._lexical(scope):
                if value.func.id in self.bindings[current]:
                    return self._local(current, value.func.id, member)
        return None

    def _follow(self, scope: _Scope, name: str) -> tuple[_Scope, str]:
        # Each single-write expression belongs to one lexical scope. Compress
        # the whole chain, including cycles, for later calls through any alias.
        seen = set()
        while name and "." not in name:
            owner = next((s for s in self._lexical(scope) if name in self.bindings[s]), None)
            if owner is None or name not in self.assignments[owner]:
                break
            value = self.assignments[owner][name]
            if not isinstance(value, ast.Name | ast.Attribute) or value in seen:
                scope, name = owner, ""
                break
            if value in self.aliases:
                scope, name = self.aliases[value]
                break
            seen.add(value)
            scope, name = owner, _callee(value)
        for alias in seen:
            self.aliases[alias] = (scope, name)
        return scope, name

    def _target(self, fn: _Function, expr: ast.expr) -> _Target:
        owner, name = self._follow(fn, _callee(expr) or getattr(expr, "attr", ""))
        root, dot, rest = name.partition(".")
        if dot and isinstance(owner, _Function) and (method := self._method(owner, root, rest)):
            return method
        for scope in self._lexical(owner):
            if root in self.assignments[scope]:
                return self._instance(scope, root, rest) or (name if dot else "")
            if local := self._local(scope, root, rest):
                return local
            if root in self.bindings[scope]:
                return self._binding(scope, name)
        return name

    def _binding(self, scope: _Scope, name: str) -> _Target:
        if isinstance(scope, _Function) and any(isinstance(p, ast.arg) and p.arg == name
                                               for p in ast.iter_child_nodes(scope.args)):
            if name in self.injectable.get(scope, ()):
                parent = self.parents[scope]
                if fixture := self.fixtures.get((parent, name)) or self.fixtures.get((self.module, name)):
                    return fixture
            return _Parameter(scope, name)
        return _resolve(name, self.bindings[scope]) or name

    def _callback(self, fn: _Function, value: ast.expr | None) -> _Target:
        if isinstance(value, ast.Lambda) and isinstance(value.body, ast.Call):
            return self._target(fn, value.body.func)
        if isinstance(value, ast.Name | ast.Attribute):
            return self._target(fn, value)
        return ""

    def _call(self, fn: _Function, call: ast.Call) -> _Target:
        target = self._target(fn, call.func)
        if isinstance(target, _Function):
            args = chain(target.args.posonlyargs, target.args.args)
            parent = self.parents[target]
            if isinstance(parent, ast.ClassDef):
                decorators = {dotted_name(d) for d in target.decorator_list}
                unbound = isinstance(call.func, ast.Attribute) and dotted_name(call.func.value) == parent.name
                if "classmethod" in decorators or ("staticmethod" not in decorators and not unbound):
                    next(args, None)
            for param, value in zip(args, call.args, strict=False):
                if isinstance(value, ast.Starred):
                    break
                self.supplied[_Parameter(target, param.arg)].append((fn, value))
            for keyword in call.keywords:
                if keyword.arg:
                    self.supplied[_Parameter(target, keyword.arg)].append((fn, keyword.value))
        return target

    def _evidence(self, fn: _Function, fixture: bool) -> Iterator[_Target]:
        for node in _body(fn):
            if fixture:
                if isinstance(node, ast.Return | ast.Yield):
                    yield self._callback(fn, node.value)
            elif isinstance(node, ast.Assert):
                yield "assert"
            elif isinstance(node, ast.Call):
                yield self._call(fn, node)

    def _targets(self, fixtures: set[_Function]) -> dict[_Function, set[_Function | str]]:
        # A call through a parameter can certify the caller supplying a real check,
        # never the helper itself or another caller. Follow forwarding chains once.
        pending = [(fn, target) for fn in self.functions for target in self._evidence(fn, fn in fixtures)]
        targets: dict[_Function, set[_Function | str]] = defaultdict(set)
        while pending:
            fn, target = pending.pop()
            if not isinstance(target, _Parameter):
                targets[fn].add(target)
            elif fn in fixtures:
                targets[fn].add("")
            elif target.owner is fn:
                for caller, value in self.supplied.pop(target, []):
                    pending.append((caller, self._callback(caller, value)))
        return targets

    def verified(self) -> set[_Function]:
        # Least fixed point. Ordinary helpers need any verified call. A fixture must
        # return verified callbacks on every explicit return/yield, regardless of setup.
        fixtures = set(self.fixtures.values())
        evidence = self._targets(fixtures)
        required: Counter[_Function] = Counter()
        callers: dict[_Function, set[_Function]] = defaultdict(set)
        verified: set[_Function] = set()
        for fn in self.functions:
            fixture = fn in fixtures
            targets = evidence[fn]
            local = {t for t in targets if isinstance(t, _Function)}
            external = [_external_check(t) for t in targets if isinstance(t, str)]
            if fixture and (not targets or not all(external)):
                continue
            if (fixture and not local) or (not fixture and any(external)):
                verified.add(fn)
                continue
            required[fn] = len(local) if fixture else 1
            for target in local:
                callers[target].add(fn)
        ready = list(verified)
        while ready:
            for caller in callers[ready.pop()]:
                required[caller] -= 1
                if not required[caller]:
                    verified.add(caller)
                    ready.append(caller)
        return verified


def _external_check(name: str) -> bool:
    last = name.rsplit(".", 1)[-1]
    return last.startswith("assert") or last in {"raises", "fail"}


def _test_body(fn: _Function, nodes: list[ast.AST], helpers: dict[str, int], verified: set[_Function], signals: Signals) -> None:
    span = _span(fn) + sum(helpers.get(dotted_name(n.func), 0) for n in nodes if isinstance(n, ast.Call))
    if span >= 100:
        signals.hit("mega_test_defs", fn.lineno)
    if fn not in verified:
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


def test_signals(tree: ast.Module, old: dict[ast.AST, Previous], changed: set[int], removed: set[int]) -> Signals:
    signals = Signals()
    scopes = list(_scopes(tree))
    helpers = _single_use(scopes, old)
    verified = _Checks(scopes).verified()
    lines, deleted = sorted(changed), sorted(removed)
    _scan_sites(scopes, lines, signals)
    nested: set[ast.AST] = set()
    for owner, _, nodes in scopes:
        if isinstance(owner, _Function) or owner in nested:
            nested.update(n for n in nodes if isinstance(n, _Function | ast.ClassDef))
        if owner in nested or not isinstance(owner, _Function) or not owner.name.startswith("test_"):
            continue
        prior = old.get(owner)
        lost = prior and not prior.exact and bisect.bisect_left(deleted, prior.start) < bisect.bisect_right(deleted, prior.end)
        if not (lost or _touches(lines, owner) or any(_touches(lines, d) for d in owner.decorator_list)):
            continue
        if prior is None:
            signals.hit("new_defs", owner.lineno)
        _params(owner, lines, signals)
        _test_body(owner, nodes, helpers, verified, signals)
    return signals
