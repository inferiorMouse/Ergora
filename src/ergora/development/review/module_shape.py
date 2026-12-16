"""Structural Python observations shared with the diff-scoped compaction index."""

import ast
import io
import re
import tokenize
from collections import ChainMap, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field

from ergora.development.review import hotspots, hygiene

_Function = ast.FunctionDef | ast.AsyncFunctionDef


def _forwards(args: ast.arguments, call: ast.Call) -> bool:
    positional = [a.arg for a in (*args.posonlyargs, *args.args)]
    if positional[:1] in (["self"], ["cls"]):
        positional.pop(0)
    values = list(call.args)
    if args.vararg:
        if not values or not isinstance(values[-1], ast.Starred) or hygiene.dotted(values[-1].value) != args.vararg.arg:
            return False
        values.pop()
    if [hygiene.dotted(value) for value in values] != positional[:len(values)]:
        return False
    remaining = positional[len(values):] + [a.arg for a in args.kwonlyargs]
    expected: dict[str | None, str] = {name: name for name in remaining}
    if args.kwarg:
        expected[None] = args.kwarg.arg
    return len(call.keywords) == len(expected) and all(
        expected.get(kw.arg) == hygiene.dotted(kw.value) for kw in call.keywords)


def wrapper(node: _Function) -> str | None:
    body = node.body[1:] if ast.get_docstring(node, clean=False) is not None else node.body
    if len(body) == 1 and isinstance(body[0], ast.Return) and isinstance(body[0].value, ast.Call):
        call = body[0].value
        target = hygiene.dotted(call.func)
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
    return hygiene.dotted(node).endswith(("executable", "python", "interpreter"))


def _fixed_length(annotation: ast.expr | None) -> int:
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        try:
            body = hygiene.parse_python(annotation.value, "<annotation>").body
        except (SyntaxError, ValueError, RecursionError, OverflowError):
            return 0
        annotation = body[0].value if len(body) == 1 and isinstance(body[0], ast.Expr) else None
    if (isinstance(annotation, ast.Subscript) and isinstance(annotation.slice, ast.Tuple)
            and hygiene.dotted(annotation.value) in {"tuple", "Tuple", "typing.Tuple"}):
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
        annotation = hygiene.dotted(param.annotation) if param.annotation else ""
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
            root, dot, rest = hygiene.dotted(node.func).partition(".")
            bound = bool(enclosing_class and root in {"self", "cls"} and dot and "." not in rest)
            call = (enclosing_class if bound else aliases.get(root, root)) + dot + rest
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
    tokens = tokenize.generate_tokens(io.StringIO(source).readline)
    comments = {t.start[0] for t in tokens if t.type == tokenize.COMMENT and not t.line[:t.start[1]].strip()}
    return sum(bool(line.strip()) and i not in comments for i, line in enumerate(source.split("\n"), 1))


def measure(tree: ast.Module, text: str, bindings: dict[ast.AST, dict[str, str]], *, module: str, churn: bool) -> Shape:
    sloc = _sloc(text)
    shape = Shape(sloc, _forwarding(tree))
    named = {cls.name for cls in tree.body if isinstance(cls, ast.ClassDef)
             and any(hygiene.dotted(base).split(".")[-1] == "NamedTuple" for base in cls.bases)}
    classes = set()
    enclosing: dict[ast.AST, ChainMap[str, str]] = {}
    for owner, scope, nodes in hygiene.scopes_in(tree):
        if isinstance(owner, ast.ClassDef):
            classes.add(scope)
        enclosing_class = ".".join((module, *scope[:-1])) if scope[:-1] in classes else ""
        if isinstance(owner, _Function):
            shape.bundles.extend(_bundles(owner, ".".join(scope), named))
            if churn or sloc > 600:
                branches = hotspots.score_function_iterative(owner, set()).branch_count
                shape.max_branch_count = max(shape.max_branch_count, branches)
        parent = enclosing.pop(owner, ChainMap())
        aliases = parent.new_child()
        # scopes_in uses a LIFO walk. Apply each runtime import in statement order.
        for node in reversed(nodes):
            if node in bindings:
                aliases.update(bindings[node])
            elif isinstance(node, _Function | ast.ClassDef):
                enclosing[node] = parent if isinstance(owner, ast.ClassDef) else aliases
            elif isinstance(node, ast.Call | ast.Constant | ast.List | ast.Tuple):
                shape.observe(node, aliases, enclosing_class)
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
