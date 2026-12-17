"""Structural Python observations shared with the diff-scoped compaction index."""

import ast
import io
import re
import tokenize
import warnings
from collections import ChainMap, defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field

from ergora.review import hotspots, hygiene

_Function = ast.FunctionDef | ast.AsyncFunctionDef


def _forwards(args: ast.arguments, call: ast.Call) -> bool:
    positional = [a.arg for a in (*args.posonlyargs, *args.args)]
    if positional[:1] in (["self"], ["cls"]):
        positional.pop(0)
    values = list(call.args)
    if args.vararg:
        if not values or not isinstance(values[-1], ast.Starred) or hygiene.dotted_name(values[-1].value) != args.vararg.arg:
            return False
        values.pop()
    if [hygiene.dotted_name(value) for value in values] != positional[:len(values)]:
        return False
    remaining = positional[len(values):] + [a.arg for a in args.kwonlyargs]
    expected: dict[str | None, str] = {name: name for name in remaining}
    if args.kwarg:
        expected[None] = args.kwarg.arg
    return len(call.keywords) == len(expected) and all(
        expected.get(kw.arg) == hygiene.dotted_name(kw.value) for kw in call.keywords)


def wrapper(node: _Function) -> str | None:
    body = node.body[1:] if ast.get_docstring(node, clean=False) is not None else node.body
    if len(body) == 1 and isinstance(body[0], ast.Return) and isinstance(body[0].value, ast.Call):
        call = body[0].value
        target = hygiene.dotted_name(call.func)
        if target and target not in {node.name, f"self.{node.name}", f"cls.{node.name}"} and _forwards(node.args, call):
            return target
    return None


PRIMITIVES = ("http_outbound", "python_isolated_subprocess", "ast_parse", "sql_glob_query")
_HTTP = re.compile(r"(?:urllib\.request\.(?:urlopen|build_opener)|http\.client\.HTTPS?Connection|"
                   r"(?:requests|httpx)\.(?:request|get|put|post|delete|patch|head|options|Session|AsyncClient|Client))")
_SQL = re.compile(r"\b(?:SELECT|WHERE|UPDATE|DELETE|INSERT)\b", re.I)
_GLOB = re.compile(r"\bGLOB\b", re.I)


def _primitive(node: ast.AST, call: str) -> str | None:
    if call == "ast.parse":
        return "ast_parse"
    if _HTTP.fullmatch(call):
        return "http_outbound"
    if (isinstance(node, ast.Constant) and isinstance(node.value, str) and "glob" in node.value.lower()
            and (sql := _SQL.search(node.value)) and _GLOB.search(node.value, sql.end())):
        return "sql_glob_query"
    if isinstance(node, ast.List | ast.Tuple):
        for previous, arg in zip(node.elts, node.elts[1:], strict=False):
            if isinstance(arg, ast.Constant) and arg.value == "-I" and _python(previous):
                return "python_isolated_subprocess"
    return None


def _python(node: ast.expr) -> bool:
    if isinstance(node, ast.Constant):
        return bool(re.search(r"(?i)(?:^|/)python[\d.]*$", str(node.value)))
    return hygiene.dotted_name(node).endswith(("executable", "python", "interpreter"))


def _fixed_length(annotation: ast.expr | None) -> int:
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        try:
            body = hygiene.parse_python(annotation.value, "<annotation>").body
        except (SyntaxError, ValueError, RecursionError, OverflowError):
            return 0
        annotation = body[0].value if len(body) == 1 and isinstance(body[0], ast.Expr) else None
    if (isinstance(annotation, ast.Subscript) and isinstance(annotation.slice, ast.Tuple)
            and hygiene.dotted_name(annotation.value) in {"tuple", "Tuple", "typing.Tuple"}):
        elements = annotation.slice.elts
        if not any(isinstance(e, ast.Starred) or (isinstance(e, ast.Constant) and e.value is ...) for e in elements):
            return len(elements)
    return 0


def _unpacks(fn: _Function) -> dict[str, int]:
    body = fn.body[1:] if ast.get_docstring(fn, clean=False) is not None else fn.body
    result = {}
    for stmt in body[:5]:
        match stmt:
            case ast.Assign(targets=[ast.Tuple(elts=items) | ast.List(elts=items)], value=ast.Name(id=name)):
                if len(items) >= 3 and all(isinstance(item, ast.Name) for item in items):
                    result.setdefault(name, stmt.lineno)
    return result


def _bundles(fn: _Function, qualname: str, named: set[str]) -> list[dict]:
    unpacks = _unpacks(fn)
    args = fn.args
    positional = [*args.posonlyargs, *args.args]
    rows = []
    for i, param in enumerate([*positional, *args.kwonlyargs]):
        length = _fixed_length(param.annotation)
        if length < 3 and param.arg not in unpacks:
            continue
        annotation = hygiene.dotted_name(param.annotation) if param.annotation else ""
        rows.append(dict(qualified_symbol=qualname, param=param.arg, line=param.lineno,
                         position=i if i < len(positional) else None, tuple_length=length or None,
                         unpack_line=unpacks.get(param.arg), named_tuple=annotation if annotation in named else None))
    return rows


def _forwarding(tree: ast.Module) -> bool:
    body = tree.body[1:] if ast.get_docstring(tree, clean=False) is not None else tree.body
    definitions = [stmt for stmt in body if not isinstance(stmt, ast.Import | ast.ImportFrom)]
    return bool(definitions) and all(isinstance(fn, _Function) and wrapper(fn) for fn in definitions)


@dataclass
class Shape:
    sloc: int
    forwarding_only: bool
    max_branch_count: int = 0
    bundles: list[dict] = field(default_factory=list)
    packs: list[tuple[str, str | int, int]] = field(default_factory=list)
    sites: dict[str, list[int]] = field(default_factory=lambda: defaultdict(list))

    def observe(self, node: ast.expr, aliases: Mapping[str, str], enclosing_class: str) -> None:
        call = ""
        if isinstance(node, ast.Call):
            root, dot, rest = hygiene.dotted_name(node.func).partition(".")
            bound = bool(enclosing_class and root in {"self", "cls"} and dot and "." not in rest)
            target = enclosing_class if bound else aliases.get(root, root)
            if not target:
                return
            call = target + dot + rest
            for index, value in enumerate(node.args, start=int(bound)):
                if isinstance(value, ast.Tuple) and len(value.elts) >= 3:
                    self.packs.append((call, index, node.lineno))
            for kw in node.keywords:
                if kw.arg and isinstance(kw.value, ast.Tuple) and len(kw.value.elts) >= 3:
                    self.packs.append((call, kw.arg, node.lineno))
        if kind := _primitive(node, call):
            self.sites[kind].append(node.lineno)


def _sloc(text: str) -> int:
    source = text.replace("\r\n", "\n").replace("\r", "\n")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        warnings.simplefilter("ignore", DeprecationWarning)
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        comments = {t.start[0] for t in tokens if t.type == tokenize.COMMENT and not t.line[:t.start[1]].strip()}
    return sum(bool(line.strip()) and i not in comments for i, line in enumerate(source.split("\n"), 1))


_Comprehension = ast.ListComp | ast.DictComp | ast.SetComp | ast.GeneratorExp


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


_Definition = _Function | ast.ClassDef | ast.Lambda


def _header(node: _Definition) -> Iterator[ast.AST]:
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


def _escaping_targets(expr: _Comprehension) -> Iterator[ast.expr]:
    """Only assignment expressions bind outside the comprehension, even when nested."""
    stack: list[ast.AST] = [expr]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.NamedExpr):
            yield node.target
        stack.extend(_header(node) if isinstance(node, _Definition) else ast.iter_child_nodes(node))


def _scope_bindings(owner: _Function | ast.Lambda) -> set[str]:
    """Collect local names without entering child scopes."""
    names = {arg.arg for arg in ast.iter_child_nodes(owner.args) if isinstance(arg, ast.arg)}
    stack: list[ast.AST] = [owner.body] if isinstance(owner, ast.Lambda) else list(owner.body)
    while stack:
        node = stack.pop()
        names.update(bound_names(node))
        if isinstance(node, _Comprehension):
            stack.extend(_escaping_targets(node))
        else:
            stack.extend(_header(node) if isinstance(node, _Definition) else ast.iter_child_nodes(node))
    return names


def _ordered_children(node: ast.AST) -> list[ast.AST]:
    # A store takes effect after the value is evaluated.
    if isinstance(node, ast.Assign):
        return [node.value, *node.targets]
    if isinstance(node, ast.AnnAssign) and node.value:
        return [node.value, node.target, node.annotation]
    if isinstance(node, ast.NamedExpr):
        return [node.value, node.target]
    children = list(ast.iter_child_nodes(node))
    if isinstance(node, ast.comprehension):
        children[:2] = [node.iter, node.target]
    return children


_Aliases = ChainMap[str, str]
_Observation = tuple[ast.AST, _Aliases]


_Loop = ast.For | ast.AsyncFor | ast.While
_Branch = ast.If | _Loop | ast.Try | ast.TryStar | ast.Match


@dataclass
class Bindings:
    imports: dict[ast.AST, dict[str, str]] = field(default_factory=lambda: defaultdict(dict))
    type_only: dict[ast.If, list[ast.expr]] = field(default_factory=dict)

    def _join(self, arms: Iterable[Iterable[ast.AST]] | ast.Try | ast.TryStar,
              aliases: _Aliases, closure: _Aliases | None) -> Iterator[_Observation]:
        exits = []
        entry = aliases
        sequential = isinstance(arms, ast.TryStar)
        if isinstance(arms, ast.Try | ast.TryStar):
            success = aliases.new_child()
            yield from self.scope_nodes(arms.body, success, closure)
            # Any body store could precede the exception. The else suite cannot.
            entry = aliases.new_child(dict.fromkeys(success.maps[0], ""))
            yield from self.scope_nodes(arms.orelse, success, closure)
            exits.append(success)
            arms = [[handler] for handler in arms.handlers]
        # Only later except* handlers see earlier writes. Keep the original entry for the exit join.
        start = entry.new_child() if sequential else entry
        for arm in arms:
            branch = start.new_child()
            yield from self.scope_nodes(arm, branch, closure)
            exits.append(branch)
            if sequential:
                start.update(dict.fromkeys(branch.maps[0], ""))
        if sequential:
            start.clear()
        for name in {key for branch in exits for key in branch.maps[0]}:
            targets = {branch.get(name, name) for branch in exits}
            aliases[name] = targets.pop() if len(targets) == 1 else ""
        # A lambda can outlive its arm. Its free names still refer to the enclosing namespace.
        for branch in exits:
            branch.clear()
        if entry is not aliases:
            entry.clear()

    def _branches(self, node: _Branch, aliases: _Aliases, closure: _Aliases | None) -> Iterator[_Observation]:
        if isinstance(node, ast.If):
            if node in self.type_only:
                yield from self.scope_nodes([*self.type_only[node], *node.orelse], aliases, closure)
                return
            yield from self.scope_nodes([node.test], aliases, closure)
            yield from self._join([node.body, node.orelse], aliases, closure)
        elif isinstance(node, _Loop):
            test = node.test if isinstance(node, ast.While) else node.iter
            body = node.body if isinstance(node, ast.While) else [node.target, *node.body]
            yield from self.scope_nodes([test], aliases, closure)
            yield from self._join([[], body], aliases, closure)
            if node.orelse:
                yield from self._join([[], node.orelse], aliases, closure)
        elif isinstance(node, ast.Match):
            yield from self.scope_nodes([node.subject], aliases, closure)
            cases = [[case] for case in node.cases]
            last = node.cases[-1]
            if last.guard or not (isinstance(last.pattern, ast.MatchAs) and last.pattern.pattern is None):
                cases.append([])
            yield from self._join(cases, aliases, closure)
        else:
            yield from self._join(node, aliases, closure)
            yield from self.scope_nodes(node.finalbody, aliases, closure)

    def _comprehension(self, node: _Comprehension, aliases: _Aliases, closure: _Aliases | None) -> Iterator[_Observation]:
        first, *rest = node.generators
        yield from self.scope_nodes([first.iter], aliases, closure)
        local = (closure if closure is not None else aliases).new_child()
        result = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
        yield from self.scope_nodes([first.target, *first.ifs, *rest, *result], local, None)
        for target in _escaping_targets(node):
            yield target, aliases

    def scope_nodes(self, body: Iterable[ast.AST], aliases: _Aliases, class_closure: _Aliases | None) -> Iterator[_Observation]:
        stack = list(body)
        stack.reverse()
        while stack:
            node = stack.pop()
            if isinstance(node, _Branch):
                yield from self._branches(node, aliases, class_closure)
            elif isinstance(node, _Definition):
                yield from self.scope_nodes(_header(node), aliases, class_closure)
                yield node, class_closure if isinstance(node, ast.Lambda) and class_closure is not None else aliases
            elif isinstance(node, _Comprehension):
                yield from self._comprehension(node, aliases, class_closure)
            else:
                yield node, aliases
                stack.extend(reversed(_ordered_children(node)))


@dataclass
class _Scope:
    owner: ast.Module | _Definition
    path: tuple[str, ...]
    parent: ChainMap[str, str]
    snapshot: dict[str, str] | None = None
    enclosing_class: str = ""

    def observe(self, shape: Shape, bindings: Bindings, module: str) -> Iterator["_Scope"]:
        # Classes execute immediately. Their methods close over the live, non-class namespace.
        base = ChainMap(self.snapshot) if self.snapshot is not None else self.parent
        aliases = base.new_child()
        if isinstance(self.owner, _Function | ast.Lambda):
            aliases.update(dict.fromkeys(_scope_bindings(self.owner), ""))
        closure = self.parent if self.snapshot is not None else aliases
        cls = ".".join((module, *self.path)) if self.snapshot is not None else ""
        body = [self.owner.body] if isinstance(self.owner, ast.Lambda) else self.owner.body
        for node, current in bindings.scope_nodes(body, aliases, closure if cls else None):
            if isinstance(node, ast.Lambda):
                yield _Scope(node, self.path, current, enclosing_class=self.enclosing_class)
            elif isinstance(node, _Function | ast.ClassDef):
                path = (*self.path, node.name)
                if isinstance(node, ast.ClassDef):
                    snapshot = dict(base if cls else current)
                    nested = _Scope(node, path, closure, snapshot)
                    yield from nested.observe(shape, bindings, module)
                else:
                    yield _Scope(node, path, closure, enclosing_class=cls)
                current[node.name] = ".".join((module, *path))
            elif isinstance(node, ast.Import | ast.ImportFrom):
                current.update(bindings.imports.get(node, {}))
            elif isinstance(node, ast.Call | ast.Constant | ast.List | ast.Tuple):
                shape.observe(node, current, self.enclosing_class)
            else:
                for name in bound_names(node):
                    current[name] = ""


def measure(tree: ast.Module, text: str, bindings: Bindings, *, module: str, churn: bool) -> Shape:
    sloc = _sloc(text)
    shape = Shape(sloc, _forwarding(tree))
    named = {cls.name for cls in tree.body if isinstance(cls, ast.ClassDef)
             and any(hygiene.dotted_name(base).split(".")[-1] == "NamedTuple" for base in cls.bases)}
    pending = [_Scope(tree, (), ChainMap())]
    while pending:
        scope = pending.pop()
        owner = scope.owner
        if isinstance(owner, _Function):
            shape.bundles.extend(_bundles(owner, ".".join(scope.path), named))
            if churn or sloc > 600:
                branches = hotspots.score_function_iterative(owner, set()).branch_count
                shape.max_branch_count = max(shape.max_branch_count, branches)
        pending.extend(scope.observe(shape, bindings, module))
    return shape


def parameter_bundles(shapes: dict[str, Shape], modules: dict[str, str]) -> list[dict]:
    packed = {}
    for path, shape in shapes.items():
        for call, slot, line in shape.packs:
            name = call if "." in call else f"{modules[path]}.{call}"
            packed.setdefault((name, slot), f"{path}:{line}")
    rows = {}
    for path, shape in shapes.items():
        for row in shape.bundles:
            symbol, param = row["qualified_symbol"], row["param"]
            name = f"{modules[path]}.{symbol}"
            caller = packed.get((name, param)) or packed.get((name, row["position"]))
            key = path, symbol, param
            previous = rows.get(key, {})
            rows[key] = dict(row, path=path, caller_pack=caller or previous.get("caller_pack"),
                             unpack_line=row["unpack_line"] or previous.get("unpack_line"),
                             tuple_length=row["tuple_length"] or previous.get("tuple_length"))
    return sorted(rows.values(), key=lambda r: (not (r["caller_pack"] and r["unpack_line"]),
                                                r["path"], r["line"], r["param"]))


def primitive_scatter(shapes: dict[str, Shape]) -> dict:
    result = {}
    for kind in PRIMITIVES:
        files = {path: sorted(shape.sites[kind]) for path, shape in shapes.items() if kind in shape.sites}
        sites = [f"{path}:{lines[0]}" for path, lines in files.items()]
        result[kind] = dict(distinct_files=len(files), occurrences=sum(map(len, files.values())),
                            sites=sites[:12], truncated=len(sites) > 12)
    return result
