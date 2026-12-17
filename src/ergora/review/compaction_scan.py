"""Source-only compaction observations and ordered reduction of untouched modules."""

import ast
import hashlib
from collections import ChainMap, defaultdict
from collections.abc import Iterable, Iterator, Mapping
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from ergora.review import compaction_signals as signals
from ergora.review import hygiene, topology
from ergora.storage.assets import canonical_json_bytes
from ergora.storage.git import classify_change_path

_Function = ast.FunctionDef | ast.AsyncFunctionDef
_Definition = _Function | ast.ClassDef
_DYNAMIC_CALLS = ("getattr", "hasattr", "setattr", "delattr", "import_module", "entry_points")


def package(path: str) -> str:
    root, separator, _ = path.removeprefix("src/").partition("/")
    return root if separator else ""


def _normalized(node: _Function) -> bytearray:
    """Encode normalized AST pairs and lists without recursing in traversal or JSON encoding."""
    output = bytearray()
    stack: list[Any] = [node]
    while stack:
        value = stack.pop()
        if isinstance(value, bytes):
            output.extend(value)
        elif isinstance(value, ast.Constant):
            output.extend(b'["Constant"]')
        elif isinstance(value, ast.AST):
            stack.append((type(value).__name__, list(ast.iter_fields(value))))
        elif isinstance(value, tuple):
            key, field = value
            output.extend(f'["{key}",'.encode())
            stack.extend((b"]", field))
        elif isinstance(value, list):
            output.extend(b"[")
            stack.append(b"]")
            for index in reversed(range(len(value))):
                stack.append(value[index])
                if index:
                    stack.append(b",")
        else:
            output.extend(b'"_"' if isinstance(value, str) else canonical_json_bytes(value))
    return output


def clone_shape(node: _Function) -> tuple:
    """Necessary for equal normalized encodings, including any leading docstring."""
    args = node.args
    return (type(node).__name__, len(node.decorator_list), node.returns is not None,
            len(args.posonlyargs), len(args.args), len(args.kwonlyargs), len(args.defaults), len(args.kw_defaults),
            args.vararg is not None, args.kwarg is not None, tuple(type(stmt).__name__ for stmt in node.body))


def clone(node: _Function) -> tuple[str, int] | None:
    if (node.end_lineno or node.lineno) - node.lineno < 5:
        return None
    statements = sum(isinstance(child, ast.stmt) for child in ast.walk(node)) - 1
    if statements < 8:
        return None
    return hashlib.sha256(_normalized(node)).hexdigest(), statements


def references(node: ast.AST) -> Iterator[tuple[str, int]]:
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
        yield node.id, node.lineno
    elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
        yield node.attr, node.lineno
    elif isinstance(node, ast.ImportFrom):
        yield from ((alias.name, node.lineno) for alias in node.names)


def _literals(value: ast.expr) -> list[str]:
    if isinstance(value, ast.Dict):
        values = value.values
    elif isinstance(value, ast.Tuple | ast.List | ast.Set):
        values = value.elts
    else:
        values = [value]
    return [v.value for v in values if isinstance(v, ast.Constant) and isinstance(v.value, str)]


_Comprehension = ast.ListComp | ast.DictComp | ast.SetComp | ast.GeneratorExp


def _targets(value: ast.expr, lookups: ChainMap[str, list[str]]) -> list[str]:
    if isinstance(value, ast.Subscript):
        value = value.value
    elif isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute) and value.func.attr == "get":
        value = value.func.value
    key = hygiene.dotted_name(value)
    return lookups.get(key, []) if key else _literals(value)[:128]


def _dynamic(call: ast.Call, lookups: ChainMap[str, list[str]]) -> Iterator[tuple[str, str]]:
    name = hygiene.dotted_name(call.func).removeprefix("builtins.")
    if name in {"getattr", "hasattr", "setattr", "delattr"}:
        for value in call.args[1:2]:
            for target in _targets(value, lookups):
                yield target, "getattr"
    elif (name := name.rsplit(".", 1)[-1]) in {"import_module", "entry_points"}:
        values = call.args[:1] + [kw.value for kw in call.keywords if kw.arg in {"name", "group"}]
        for value in values:
            for target in _targets(value, lookups):
                yield target.rsplit(".", 1)[-1], name


_TORCH_BASES = {
    "torch.nn.Module": "torch.nn.Module",
    "torch.nn.modules.Module": "torch.nn.Module",
    "torch.nn.modules.module.Module": "torch.nn.Module",
    "torch.autograd.Function": "torch.autograd.Function",
    "torch.autograd.function.Function": "torch.autograd.Function",
}
_TORCH_NAMES = {"nn": "torch.nn", "autograd": "torch.autograd",
                "Module": "torch.nn.Module", "Function": "torch.autograd.Function"}


def _resolve_base(expr: ast.expr, aliases: Mapping[str, str]) -> str:
    name = hygiene.dotted_name(expr.value if isinstance(expr, ast.Subscript) else expr)
    root, dot, rest = name.partition(".")
    return aliases.get(root, _TORCH_NAMES.get(root, root)) + dot + rest


def _alias(stmt: ast.stmt, aliases: dict[str, str], module: str) -> None:
    if isinstance(stmt, ast.Import | ast.ImportFrom):
        aliases.update(signals.import_bindings(stmt))
    elif isinstance(stmt, _Definition):
        aliases[stmt.name] = f"{module}.{stmt.name}" if module else stmt.name
    elif isinstance(stmt, ast.Assign | ast.AnnAssign) and stmt.value:
        source = _resolve_base(stmt.value, aliases)
        # Only a known import can make a single identifier a module re-export.
        if isinstance(stmt.value, ast.Name) and stmt.value.id not in aliases and "." not in source:
            source = ""
        for target in stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]:
            if isinstance(target, ast.Name):
                aliases[target.id] = source or (f"{module}.{target.id}" if module else target.id)


def qualified_name(path: str, qualname: str) -> str:
    module = topology.module_name(path.removeprefix("src/"))
    return f"{module}.{qualname}" if module else qualname


def resolve_import(name: str, path: str) -> str:
    if name in _TORCH_BASES:
        return _TORCH_BASES[name]
    try:
        return topology.resolve_module(name, path.removeprefix("src/")).removeprefix("src.")
    except ImportError:
        return name


def resolve_reexport(name: str, reexports: dict[str, str]) -> str:
    """Follow the most specific exported class or module, retaining the qualified suffix."""
    followed = set()
    while True:
        prefix = name
        while prefix and prefix not in reexports:
            prefix = prefix.rpartition(".")[0]
        # Track the binding itself because a cycle can grow the suffix at each step.
        if not prefix or prefix in followed:
            return _TORCH_BASES.get(name, name)
        followed.add(prefix)
        name = reexports[prefix] + name[len(prefix):]


class ClassInfo(NamedTuple):
    qualname: str
    bases: list[str]


def inheritance(tree: ast.Module, items: Iterable[tuple[str, _Definition]], path: str) -> tuple[dict[ast.ClassDef, ClassInfo], dict[str, str]]:
    """Use header-time bindings for bases and final module bindings for re-exports."""
    aliases: dict[str, str] = {}
    module = topology.module_name(path.removeprefix("src/"))
    statements = iter(tree.body)
    statement = next(statements, None)
    result = {}
    siblings: dict[str, dict[str, str]] = defaultdict(dict)
    for qualname, node in items:
        if not isinstance(node, ast.ClassDef):
            continue
        while statement is not None and statement.lineno < node.lineno:
            _alias(statement, aliases, module)
            statement = next(statements, None)
        scope = qualname.rpartition(".")[0]
        bindings = ChainMap(siblings[scope], aliases) if scope else aliases
        result[node] = ClassInfo(qualname, [resolve_import(_resolve_base(base, bindings), path) for base in node.bases])
        if scope:
            siblings[scope][node.name] = f"{module}.{qualname}" if module else qualname
    while statement is not None:
        _alias(statement, aliases, module)
        statement = next(statements, None)
    exported = {}
    if module:
        for name, target in aliases.items():
            key = f"{module}.{name}"
            if target != key and (resolved := resolve_import(target, path)) != key:
                exported[key] = resolved
    return result, exported


def _bindings(node: ast.AST, lookups: ChainMap[str, list[str]]) -> None:
    if isinstance(node, ast.Assign) and len(node.targets) == 1:
        lookups[hygiene.dotted_name(node.targets[0])] = _targets(node.value, lookups)
    elif isinstance(node, ast.AnnAssign) and node.value:
        lookups[hygiene.dotted_name(node.target)] = _targets(node.value, lookups)
    elif isinstance(node, ast.For):
        lookups[hygiene.dotted_name(node.target)] = _targets(node.iter, lookups)
    elif isinstance(node, _Comprehension):
        for gen in node.generators:
            lookups[hygiene.dotted_name(gen.target)] = _targets(gen.iter, lookups)
    elif isinstance(node, _Function):
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            lookups[arg.arg] = []


def scan_dynamic(nodes: list[ast.AST], dynamic: dict[str, set[str]]) -> None:
    lookups: ChainMap[str, list[str]] = ChainMap()
    ends: list[tuple[int, int]] = []
    relevant = (n for n in nodes if isinstance(n, ast.stmt | ast.Call | _Comprehension))
    for node in sorted(relevant, key=lambda n: (n.lineno, n.col_offset)):
        while ends and ends[-1] <= (node.lineno, node.col_offset):
            ends.pop()
            lookups = lookups.parents
        if isinstance(node, _Definition | _Comprehension):
            ends.append((node.end_lineno or node.lineno, node.end_col_offset or 0))
            lookups = lookups.new_child()
        if isinstance(node, ast.Call):
            for name, reason in _dynamic(node, lookups):
                dynamic[name].add(reason)
        else:
            _bindings(node, lookups)


@dataclass(frozen=True)
class ScanTargets:
    local_typing: bool
    packages: frozenset[str]
    caller_names: frozenset[str]
    flag_names: frozenset[str]
    clone_digests: frozenset[str]
    clone_shapes: frozenset[tuple]
    need_inheritance: bool


@dataclass
class FileDelta:
    path: str
    test: bool = False
    error: tuple[str, str] | None = None
    refs: set[str] = field(default_factory=set)
    definitions: set[str] = field(default_factory=set)
    dynamic: dict[str, set[str]] = field(default_factory=dict)
    parents: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    methods: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    reexports: dict[str, str] = field(default_factory=dict)
    flag_refs: dict[str, dict[str, int]] = field(default_factory=dict)
    settings: dict[signals.Setting, set[str | None]] = field(default_factory=dict)
    clones: list[tuple[str, dict]] = field(default_factory=list)


def _clones(items: Iterable[tuple[str, _Definition]], targets: ScanTargets, delta: FileDelta) -> None:
    for qualname, node in items:
        if not isinstance(node, _Function) or clone_shape(node) not in targets.clone_shapes:
            continue
        if (match := clone(node)) and match[0] in targets.clone_digests:
            delta.clones.append((match[0], dict(path=delta.path, qualname=qualname, lineno=node.lineno,
                                               end_lineno=node.end_lineno or node.lineno, slice_id=None,
                                               statement_count=match[1])))


def _observe(tree: ast.Module, nodes: list[ast.AST], targets: ScanTargets, delta: FileDelta) -> None:
    classes = []
    for node in nodes:
        if isinstance(node, _Definition) and node.name in targets.caller_names:
            delta.definitions.add(node.name)
        if targets.need_inheritance and isinstance(node, ast.ClassDef):
            classes.append(node)
        for name, _ in references(node):
            if name in targets.caller_names:
                delta.refs.add(name)
    # Only materialize definitions when a second consumer may need the traversal.
    clones = targets.clone_shapes and package(delta.path) in targets.packages
    lexical = hygiene.definitions(tree)
    items = list(lexical) if classes or clones else lexical
    if clones:
        _clones(items, targets, delta)
    # A class-free module can still re-export a parent or a configuration class.
    if targets.need_inheritance or targets.flag_names:
        identities, delta.reexports = inheritance(tree, items if classes else (), delta.path)
        for cls in classes:
            name, bases = identities[cls]
            delta.parents[name].update(bases)
            delta.methods[name].update(n.name for n in cls.body
                                       if isinstance(n, _Function) and n.name in targets.caller_names)
    if targets.flag_names:
        flags = signals.ConfigFlags(resolve_import)
        definitions = ((node, qualified_name(delta.path, name)) for name, node in items)
        flags.observe(delta.path, delta.test, nodes, definitions, targets.flag_names)
        delta.flag_refs = {kind: dict(counts) for kind, counts in flags.refs.items()}
        delta.settings = dict(flags.settings)


def _scan(item: topology.Source, targets: ScanTargets) -> FileDelta:
    path, blob = item
    if isinstance(blob, str):
        return FileDelta(path, error=(blob, "unavailable-source"))
    try:
        text = hygiene.normalize_newlines(blob.decode("utf-8-sig"))
        tree = hygiene.parse_python(text, path)
        # A guard or alias requires the decoded TYPE_CHECKING identifier. Non-ASCII
        # identifiers may normalize to it (and to dynamic callees) during parsing.
        ascii_only = text.isascii()
        if targets.local_typing or (ascii_only and "TYPE_CHECKING" not in text):
            nodes = list(ast.walk(tree))
        else:
            nodes = [n for n, _ in topology.runtime_nodes(tree, local_typing=False)]
        delta = FileDelta(path, test=classify_change_path(path) == "test")
        _observe(tree, nodes, targets, delta)
        if not ascii_only or any(word in text for word in _DYNAMIC_CALLS):
            dynamic: dict[str, set[str]] = defaultdict(set)
            scan_dynamic(nodes, dynamic)
            delta.dynamic = {k: v for k, v in dynamic.items() if k in targets.caller_names}
        return delta
    except (SyntaxError, ValueError, RecursionError, OverflowError, MemoryError) as error:
        return FileDelta(path, error=(type(error).__name__, hygiene.parse_error(error)))


# Each child receives one immutable snapshot at startup, never an AST or the Git reader.
_worker_targets: ScanTargets


def _initialize(targets: ScanTargets) -> None:
    global _worker_targets
    _worker_targets = targets
    topology.prepare_worker()


def _worker(item: topology.Source) -> FileDelta:
    return _scan(item, _worker_targets)


def untouched(batches: Iterator[list[topology.Source]], targets: ScanTargets, count: int) -> Iterator[FileDelta]:
    workers = topology.worker_count(count)
    if workers == 1:
        for batch in batches:
            for item in batch:
                yield _scan(item, targets)
        return
    with ProcessPoolExecutor(max_workers=workers, mp_context=topology.worker_context(),
                             initializer=_initialize, initargs=(targets,)) as pool:
        yield from topology.ordered_results(pool, batches, _worker)
