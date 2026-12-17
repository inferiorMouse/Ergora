"""Bounded source-only change signals for the compaction index."""

import ast
import hashlib
import keyword
import re
import tokenize
import warnings
from array import array
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass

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
    """Use the planner's exact Git hunks, including deletion boundaries in head coordinates."""
    changed: set[int] = set()
    removed: set[int] = set()
    line = None
    for raw in patch.split(b"\n"):
        if raw.startswith(b"diff --git "):
            line = None
        elif raw.startswith(b"@@ "):
            line = int(raw.split(b" ", 3)[2].split(b",")[0])
        elif line is not None:
            if raw.startswith(b"-"):
                removed.add(line - 1)
            elif not raw or raw.startswith((b"+", b" ")):
                if raw.startswith(b"+") and raw[1:].strip() and not raw[1:].lstrip().startswith(b"#"):
                    changed.add(line)
                line += 1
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


class ConfigFlags:
    """Count bare-name references separately from evidence of non-default settings."""

    def __init__(self) -> None:
        self.flags: list[dict] = []
        self.refs: dict[str, Counter[str]] = defaultdict(Counter)
        self.settings: dict[str, set[str | None]] = defaultdict(set)

    def register(self, path: str, cls: ast.ClassDef, old: set[str]) -> None:
        if ("Config" in cls.name or "Options" in cls.name or any(_name(b) == "TypedDict" for b in cls.bases)
                or any(_name(d) == "dataclass" for d in cls.decorator_list)):
            for name, node, value in fields(cls):
                if name not in old and not name.startswith("__"):
                    self.flags.append(dict(path=path, line=node.lineno, class_name=cls.name, field_name=name,
                                           default=_default(value)))

    def observe(self, path: str, test: bool, nodes: list[ast.AST]) -> None:
        config = not test and any(word in path.lower() for word in ("config", "recipe"))
        refs = self.refs["test" if test else "config" if config else "src"]
        declarations = {stmt for cls in nodes if isinstance(cls, ast.ClassDef) for _, stmt, _ in fields(cls)}
        targets = {target for stmt in declarations for target in ast.iter_child_nodes(stmt)
                   if isinstance(target, ast.Name) and isinstance(target.ctx, ast.Store)}
        for node in nodes:
            if isinstance(node, ast.Name | ast.Attribute) and node not in targets:
                refs[_name(node)] += 1
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.isidentifier():
                refs[node.value] += 1
            elif isinstance(node, ast.keyword) and node.arg:
                refs[node.arg] += 1
        if config:
            self._settings(nodes, declarations)

    def _settings(self, nodes: list[ast.AST], declarations: set[ast.stmt]) -> None:
        for node in nodes:
            if node in declarations:
                continue
            for name, value in _assignments(node):
                if isinstance(value, ast.Name | ast.Attribute) and _name(value) == name:
                    continue
                if isinstance(value, ast.Subscript) and isinstance(value.slice, ast.Constant) and value.slice.value == name:
                    continue
                self.settings[name].add(_default(value))

    def report(self) -> list[dict]:
        results = []
        for flag in self.flags:
            name = flag["field_name"]
            settings = self.settings[name]
            default = flag["default"]
            inactive = not settings or (default != "<expression>" and settings == {default})
            results.append(flag | dict(default=default[:120] if default is not None else None,
                                       src_refs=self.refs["src"][name], test_refs=self.refs["test"][name],
                                       config_refs=self.refs["config"][name], zero_config_activation=inactive))
        results.sort(key=lambda item: (not item["zero_config_activation"], item["path"], item["line"]))
        return results[:1024]
