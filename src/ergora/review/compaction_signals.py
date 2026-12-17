"""Bounded source-only change signals for the compaction index."""

import ast
import hashlib
import keyword
import re
import tokenize
import warnings
from array import array
from collections import ChainMap, Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import NamedTuple

from ergora.review import hygiene

_WINDOW = 80
_MAX_TOKENS = 2_000_000
_MAX_GROUPS = 256
_MAX_OCCURRENCES = 32
_KEYWORDS = {name: i for i, name in enumerate(keyword.kwlist, 128)}
_SKIP = {tokenize.NL, tokenize.NEWLINE, tokenize.COMMENT, tokenize.ENDMARKER, tokenize.INDENT, tokenize.DEDENT}


def _tokens(source: str, remaining: int = _MAX_TOKENS) -> list[tuple[int, int, int]]:
    tokens = []
    lines = iter(re.findall(r"[^\n]*\n|[^\n]+\Z", source))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        warnings.simplefilter("ignore", DeprecationWarning)
        for token in tokenize.generate_tokens(lines.__next__):
            if token.type not in _SKIP:
                # Token kinds collapse literals and identifiers, retaining operators and keywords.
                code = _KEYWORDS.get(token.string, token.type) if token.type == tokenize.NAME else token.exact_type
                tokens.append((code, token.start[0], token.end[0]))
                if len(tokens) > remaining:
                    break
    return tokens


@dataclass
class _Stream:
    path: str
    slice_id: str
    tokens: bytes
    starts: array
    ends: array
    definitions: list[tuple[int, int, str]]

    def occurrence(self, offset: int, length: int) -> dict:
        start, end = self.starts[offset], self.ends[offset + length - 1]
        symbol = next((name for first, last, name in reversed(self.definitions)
                       if first <= start and end <= last), "<module>")
        return dict(path=self.path, slice_id=self.slice_id, start_line=start, end_line=end, symbol=symbol)


class NearClones:
    """Hash exact byte windows. Keep one anchor per shingle, extending matches without pairwise scans."""

    def __init__(self) -> None:
        self.streams: list[_Stream] = []
        self.remaining = _MAX_TOKENS
        self.truncated = False

    def add(self, path: str, owner: str, source: str, definitions: list[tuple[int, int, str]]) -> None:
        codes, starts, ends = bytearray(), array("I"), array("I")
        for code, start, end in _tokens(source, self.remaining):
            if not self.remaining:
                self.truncated = True
                break
            codes.append(code)
            starts.append(start)
            ends.append(end)
            self.remaining -= 1
        if len(codes) >= _WINDOW:
            self.streams.append(_Stream(path, owner, bytes(codes), starts, ends, sorted(definitions)))

    def _matches(self) -> Iterator[tuple[int, int, int, int, int]]:
        anchors: dict[bytes, tuple[int, int]] = {}
        for i, stream in enumerate(self.streams):
            tokens = stream.tokens
            resume = 0
            for pos in range(len(tokens) - _WINDOW + 1):
                key = tokens[pos:pos + _WINDOW]
                origin, start = anchors.setdefault(key, (i, pos))
                if pos < resume or (origin == i and pos - start < _WINDOW):
                    continue
                other = self.streams[origin].tokens
                limit = min(len(tokens) - pos, (pos if origin == i else len(other)) - start)
                length = _WINDOW
                while length < limit and other[start + length] == tokens[pos + length]:
                    length += 1
                resume = pos + length
                yield origin, start, length, i, pos

    def clusters(self, tests: set[str]) -> list[dict]:
        groups: dict[tuple[int, int, int], list[tuple[int, int]]] = {}
        for origin, start, length, i, pos in self._matches():
            locations = groups.setdefault((origin, start, length), [(origin, start)])
            locations.append((i, pos))
        ranked = sorted(groups.items(), key=lambda item: -item[0][2])
        covered = [bytearray(len(stream.tokens)) for stream in self.streams]
        result = []
        for (_, _, length), locations in ranked:
            if all(covered[i].find(b"\0", start, start + length) < 0 for i, start in locations):
                continue
            if len(result) == _MAX_GROUPS:
                self.truncated = True
                break
            for i, start in locations:
                covered[i][start:start + length] = b"\1" * length
            self.truncated |= len(locations) > _MAX_OCCURRENCES
            occurrences = [self.streams[i].occurrence(offset, length) for i, offset in locations[:_MAX_OCCURRENCES]]
            kind = scope((self.streams[i].path for i, _ in locations), tests)
            result.append(dict(scope=kind, token_count=length, occurrences=occurrences))
        return result


def scope(paths: Iterator[str], tests: set[str]) -> str:
    kinds = {"test_only" if path in tests else "prod" for path in paths}
    return "mixed" if len(kinds) > 1 else kinds.pop()


def edits(patch: bytes) -> tuple[set[int], set[int]]:
    """Return one-based added head lines and deleted base lines from exact Git hunks."""
    changed: set[int] = set()
    removed: set[int] = set()
    line = None
    old = 0
    for raw in patch.split(b"\n"):
        if raw.startswith(b"diff --git "):
            line = None
        elif raw.startswith(b"@@ "):
            _, before, after, _ = raw.split(b" ", 3)
            old = int(before[1:].split(b",")[0])
            line = int(after[1:].split(b",")[0])
        elif line is not None:
            if raw.startswith(b"-"):
                removed.add(old)
                old += 1
            elif raw.startswith(b"+"):
                if raw[1:].strip() and not raw[1:].lstrip().startswith(b"#"):
                    changed.add(line)
                line += 1
            elif not raw or raw.startswith(b" "):
                line += 1
                old += 1
    return changed, removed


class TestFakes:
    def __init__(self) -> None:
        self.groups: dict[str, list[dict]] = defaultdict(list)

    def add(self, path: str, owner: str, tree: ast.Module) -> None:
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and not node.name.startswith("Test"):
                end = node.end_lineno or node.lineno
                self.groups[node.name].append(dict(path=path, line=node.lineno, loc=end - node.lineno + 1,
                                                   slice_id=owner))

    def duplicates(self) -> list[dict]:
        shared = ((name, items) for name, items in self.groups.items() if len({item["path"] for item in items}) >= 2)
        ranked = sorted(shared, key=lambda item: (-len(item[1]), item[0]))
        return [dict(name=name, count=len(items), total_loc=sum(item["loc"] for item in items),
                     occurrences=sorted(items, key=lambda item: (item["path"], item["line"]))[:_MAX_OCCURRENCES])
                for name, items in ranked[:_MAX_GROUPS]]


def _name(expr: ast.expr) -> str:
    if isinstance(expr, ast.Call):
        expr = expr.func
    if isinstance(expr, ast.Subscript):
        expr = expr.value
    return expr.attr if isinstance(expr, ast.Attribute) else expr.id if isinstance(expr, ast.Name) else ""


def fields(cls: ast.ClassDef) -> Iterator[tuple[str, ast.stmt, ast.expr | None]]:
    for node in cls.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            yield node.target.id, node, node.value
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    yield target.id, node, node.value


def _constant(value: object) -> str:
    if hygiene.large_integer(value):
        digest = hashlib.sha256(hex(value).encode("ascii")).hexdigest()
        return f"int<{value.bit_length()}b>:{digest}"
    return repr(value)


def _default(value: ast.expr | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, ast.Call) and _name(value) == "field":
        value = next((kw.value for kw in value.keywords if kw.arg == "default"), value)
    if isinstance(value, ast.Constant):
        return _constant(value.value)
    if (isinstance(value, ast.UnaryOp) and isinstance(value.op, ast.USub | ast.UAdd)
            and isinstance(value.operand, ast.Constant)):
        return ("-" if isinstance(value.op, ast.USub) else "") + _constant(value.operand.value)
    return hygiene.dotted_name(value) or "<expression>"


def _assignments(node: ast.AST) -> Iterator[tuple[str, ast.expr]]:
    if isinstance(node, ast.keyword) and node.arg:
        yield node.arg, node.value
    elif isinstance(node, ast.Dict):
        for key, value in zip(node.keys, node.values, strict=True):
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                yield key.value, value
    elif isinstance(node, ast.Assign | ast.AnnAssign) and node.value:
        for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
            if isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant):
                if isinstance(target.slice.value, str):
                    yield target.slice.value, node.value
            elif isinstance(target, ast.Name | ast.Attribute):
                yield _name(target), node.value


_Scope = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Lambda
_Comprehension = ast.ListComp | ast.DictComp | ast.SetComp | ast.GeneratorExp
_Aliases = ChainMap[str, str]


def _constructor_nodes(nodes: list[ast.AST]) -> Iterator[tuple[ast.AST, _Aliases]]:
    """Visit runtime nodes in evaluation order, including RHS calls before their stores."""
    runtime = set(nodes)
    root: _Aliases = ChainMap()
    stack: list[tuple[ast.AST, _Aliases, _Aliases | None]] = [(nodes[0], root, root)]
    while stack:
        node, aliases, closure = stack.pop()
        # runtime_nodes can keep only the evaluated prefix of an "and TYPE_CHECKING" guard.
        if node not in runtime and not isinstance(node, ast.BoolOp):
            continue
        if closure is None:
            # Bind the definition after evaluating its header and before entering its body.
            yield node, aliases
        elif isinstance(node, _Scope):
            local = closure.new_child()
            if not isinstance(node, ast.ClassDef):
                local.update({arg.arg: arg.arg for arg in ast.iter_child_nodes(node.args) if isinstance(arg, ast.arg)})
            body = [node.body] if isinstance(node, ast.Lambda) else node.body
            # Method bodies close over the surrounding function or module, skipping the class.
            outer = closure if isinstance(node, ast.ClassDef) else local
            stack.extend((child, local, outer) for child in reversed(body))
            stack.append((node, aliases, None))
            stack.extend((child, aliases, closure) for child in reversed(list(hygiene.definition_header(node))))
        elif isinstance(node, _Comprehension):
            first, *rest = node.generators
            result = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
            local = closure.new_child()
            stack.extend((child, local, local) for child in reversed([first.target, *first.ifs, *rest, *result]))
            stack.append((first.iter, aliases, closure))
        else:
            yield node, aliases
            stack.extend((child, aliases, closure) for child in reversed(hygiene.ordered_children(node)))


def import_bindings(node: ast.Import | ast.ImportFrom) -> Iterator[tuple[str, str]]:
    """Keep relative imports relative to the source module until its path is known."""
    if isinstance(node, ast.ImportFrom):
        prefix = "." * node.level + (node.module + "." if node.module else "")
        for item in node.names:
            yield item.asname or item.name, prefix + item.name
    else:
        for item in node.names:
            root = item.name.partition(".")[0]
            yield item.asname or root, item.name if item.asname else root


def _constructor_name(expr: ast.expr, aliases: _Aliases) -> str:
    if isinstance(expr, ast.Subscript):
        expr = expr.value
    name = hygiene.dotted_name(expr)
    if not name:
        return expr.attr if isinstance(expr, ast.Attribute) else ""
    root, dot, rest = name.partition(".")
    return aliases.get(root, root) + dot + rest


def _constructors(nodes: list[ast.AST], definitions: dict[ast.AST, str]) -> dict[ast.AST, str]:
    """Attribute constructor keywords to the class visible at each call site."""
    writes: dict[ast.expr, str] = {}
    result = {}
    for node, aliases in _constructor_nodes(nodes):
        if isinstance(node, ast.Assign | ast.AnnAssign | ast.NamedExpr) and node.value:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            writes.update(dict.fromkeys(targets, _constructor_name(node.value, aliases)))
        elif isinstance(node, ast.Import | ast.ImportFrom):
            aliases.update(import_bindings(node))
        elif isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            aliases[node.name] = definitions[node]
        elif isinstance(node, ast.Call):
            cls = _constructor_name(node.func, aliases)
            if cls.rpartition(".")[2][:1].isupper() or _name(node.func)[:1].isupper():
                result.update(dict.fromkeys(node.keywords, cls))
        else:
            for name in hygiene.bound_names(node):
                aliases[name] = (writes.get(node) if isinstance(node, ast.Name) else None) or name
    return result


class Setting(NamedTuple):
    target: str
    field: str
    follow_exports: bool


class ConfigFlags:
    """Count bare-name references separately from evidence of non-default settings."""

    def __init__(self, resolve_import: Callable[[str, str], str]) -> None:
        self.resolve_import = resolve_import
        self.flags: list[tuple[str, dict]] = []
        self.refs: dict[str, Counter[str]] = defaultdict(Counter)
        self.settings: dict[Setting, set[str | None]] = defaultdict(set)

    def register(self, path: str, identity: str, cls: ast.ClassDef, old: set[str]) -> None:
        if ("Config" in cls.name or "Options" in cls.name or any(_name(b) == "TypedDict" for b in cls.bases)
                or any(_name(d) == "dataclass" for d in cls.decorator_list)):
            for name, node, value in fields(cls):
                if name not in old and not name.startswith("__"):
                    flag = dict(path=path, line=node.lineno, class_name=cls.name, field_name=name, default=_default(value))
                    self.flags.append((identity, flag))

    def observe(self, path: str, test: bool, nodes: list[ast.AST], definitions: Iterable[tuple[ast.AST, str]],
                names: frozenset[str] | None = None) -> None:
        config = not test and any(word in path.lower() for word in ("config", "recipe"))
        refs = self.refs["test" if test else "config" if config else "src"]
        declarations = {stmt for cls in nodes if isinstance(cls, ast.ClassDef) for _, stmt, _ in fields(cls)}
        targets = {target for stmt in declarations for target in ast.iter_child_nodes(stmt)
                   if isinstance(target, ast.Name) and isinstance(target.ctx, ast.Store)}
        for node in nodes:
            if isinstance(node, ast.Name | ast.Attribute) and node not in targets:
                name = _name(node)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.isidentifier():
                name = node.value
            elif isinstance(node, ast.keyword) and node.arg:
                name = node.arg
            else:
                continue
            if names is None or name in names:
                refs[name] += 1
        if config:
            self._settings(path, nodes, declarations, names, dict(definitions))

    def _settings(self, path: str, nodes: list[ast.AST], declarations: set[ast.stmt], names: frozenset[str] | None,
                  definitions: dict[ast.AST, str]) -> None:
        constructors = _constructors(nodes, definitions)
        local = set(definitions.values())
        for node in nodes:
            if node in declarations:
                continue
            for name, value in _assignments(node):
                if names is not None and name not in names:
                    continue
                if isinstance(value, ast.Name | ast.Attribute) and _name(value) == name:
                    continue
                if isinstance(value, ast.Subscript) and isinstance(value.slice, ast.Constant) and value.slice.value == name:
                    continue
                # A later re-export cannot redirect a call already bound to a local definition.
                target = constructors.get(node, "")
                follow = "." in target and target not in local
                if follow:
                    target = self.resolve_import(target, path)
                self.settings[Setting(target, name, follow)].add(_default(value))

    def report(self, resolve: Callable[[str], str]) -> list[dict]:
        if not self.flags:
            return []
        # An untouched module scanned after a recipe may supply its final re-export.
        resolved: dict[tuple[str, str], set[str | None]] = defaultdict(set)
        for setting, values in self.settings.items():
            target = resolve(setting.target) if setting.follow_exports else setting.target
            resolved[target, setting.field].update(values)
        results = []
        for identity, flag in self.flags:
            name = flag["field_name"]
            settings = resolved["", name] | resolved[flag["class_name"], name] | resolved[identity, name]
            default = flag["default"]
            inactive = not settings or (default != "<expression>" and settings == {default})
            results.append(flag | dict(default=default[:120] if default is not None else None,
                                       src_refs=self.refs["src"][name], test_refs=self.refs["test"][name],
                                       config_refs=self.refs["config"][name], zero_config_activation=inactive))
        results.sort(key=lambda item: (not item["zero_config_activation"], item["path"], item["line"]))
        return results[:1024]
