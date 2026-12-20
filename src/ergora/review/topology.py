"""Immutable whole-revision inventory, Python dependency projections and advisory health metrics."""

import ast
import codecs
import gc
import multiprocessing as mp
import os
import re
import subprocess
import tempfile
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from graphlib import TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path, PurePosixPath
from typing import NamedTuple, TypeVar

from ergora.identity import canonical_json_bytes, sha256_bytes
from ergora.review import hygiene, module_shape
from ergora.storage.assets import publish_directory
from ergora.storage.git import GitMaterials, GitMaterialSizeError, classify_change_path

_MIB = 1024 * 1024
MAX_PYTHON_BYTES = 128 * _MIB
_AST_NODES = 250_000
Source = tuple[str, bytes | str]
_Result = TypeVar("_Result")


def git_path(raw: bytes) -> str:
    # Escape literal backslashes before rendering invalid UTF-8 bytes as backslash escapes.
    return raw.replace(b"\\", b"\\\\").decode("utf-8", "backslashreplace")


def git_path_bytes(path: str) -> bytes:
    """Restore the Git sort key for a git_path label, including paths from a serialized plan."""
    raw = path.encode("utf-8")
    return codecs.escape_decode(raw)[0] if b"\\" in raw else raw


def _sizes(reader: GitMaterials, files: dict[str, str], owners: dict) -> Iterator[tuple[str, int | str]]:
    paths = sorted(files, key=lambda path: (path not in owners, git_path_bytes(path)))
    remaining = MAX_PYTHON_BYTES
    for start in range(0, len(paths), 4096):
        page = paths[start:start + 4096]
        query = "".join(files[p] + "\n" for p in page).encode("ascii")
        sizes = reader.read("cat-file", "--batch-check=%(objectsize)", input_data=query).splitlines()
        for path, raw in zip(page, sizes, strict=True):
            if raw == files[path].encode("ascii") + b" missing":
                yield path, "missing-blob"
                continue
            size = int(raw)
            if size > min(_MIB, remaining):
                yield path, "1 MiB file limit" if size > _MIB else "128 MiB total limit"
            else:
                remaining -= size
                yield path, size


def source_batches(reader: GitMaterials, files: dict[str, str], owners: dict) -> Iterator[list[Source]]:
    """Bound both the Git read and the dispatch unit. Charge even duplicate blobs per path."""
    pending: list[tuple[str, int | str]] = []
    total = 0

    def read_batch() -> list[Source]:
        blobs = reader.read_blobs({files[p]: n for p, n in pending if isinstance(n, int)})
        return [(p, n if isinstance(n, str) else blobs[files[p]]) for p, n in pending]

    for path, size in _sizes(reader, files, owners):
        cost = size if isinstance(size, int) else 0
        if len(pending) == 128 or total + cost > 8 * _MIB:
            yield read_batch()
            pending.clear()
            total = 0
        pending.append((path, size))
        total += cost
    if pending:
        yield read_batch()


def sources(reader: GitMaterials, files: dict[str, str], owners: dict) -> Iterator[Source]:
    """Yield all owned paths first, including omissions, in exact path order."""
    for batch in source_batches(reader, files, owners):
        yield from batch


def _finish_order(deps: dict[str, set[str]]) -> Iterator[str]:
    seen, order = set(), []
    for root in sorted(deps):
        stack = [(root, False)]
        while stack:
            node, done = stack.pop()
            if done:
                order.append(node)
            elif node not in seen:
                seen.add(node)
                stack.append((node, True))
                stack.extend((child, False) for child in sorted(deps[node]))
    return reversed(order)


def strongly_connected_components(deps: dict[str, set[str]]) -> tuple[dict[str, list[str]], TopologicalSorter[str]]:
    """Iterative Kosaraju passes so long dependency chains need no recursion."""
    reverse = {path: set() for path in deps}
    for path, targets in deps.items():
        for target in targets:
            reverse[target].add(path)
    owners, groups = {}, {}
    for root in _finish_order(deps):
        if root in owners:
            continue
        group, pending = set(), [root]
        while pending:
            node = pending.pop()
            if node not in owners and node not in group:
                group.add(node)
                pending.extend(reverse[node])
        key = min(group)
        groups[key] = sorted(group)
        owners.update(dict.fromkeys(group, key))
    graph = {key: {owners[t] for p in group for t in deps[p] if owners[t] != key}
             for key, group in groups.items()}
    return groups, TopologicalSorter(graph)


def module_name(path: str) -> str:
    parts = PurePosixPath(path).with_suffix("").parts
    if not all(part.isidentifier() for part in parts):
        return ""
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


_Function = ast.FunctionDef | ast.AsyncFunctionDef
_CANONICAL = {"TYPE_CHECKING": "TYPE_CHECKING", "typing": "typing"}
_LOCAL_TYPING_PATHS = frozenset(("typing.py", "typing/__init__.py", "src/typing.py", "src/typing/__init__.py"))
_TypeOnly = dict[ast.If, list[ast.expr]]


def _class_private(name: str) -> bool:
    return name.startswith("__") and not name.endswith("__")


def _conflicting_bindings(node: ast.AST, guards: dict[str, str]) -> Iterator[str]:
    names = hygiene.bound_names(node)
    if isinstance(node, ast.Import):
        expected = "typing"
    elif isinstance(node, ast.ImportFrom) and not node.level and node.module == "typing":
        expected = "TYPE_CHECKING"
    else:
        yield from names
        return
    for alias, name in zip(node.names, names, strict=True):
        if name.startswith("__") or alias.name != expected or guards.setdefault(name, expected) != expected:
            yield name


def _spellings(names: Iterable[str], prefix: str) -> Iterator[str]:
    for name in names:
        yield name
        if prefix and _class_private(name):
            yield prefix + name


def _safe_guards(tree: ast.AST, local_typing: bool) -> dict[str, str]:
    """Check lexical bindings, direct TYPE_CHECKING attribute writes and first-party typing shadowing.

    Dynamic reflection and monkeypatching (setattr, vars, sys.modules, exec) are outside this static AST analysis.
    """
    if local_typing:
        return {}
    guards: dict[str, str] = {}
    poisoned: set[str] = set()
    stack = [(tree, "")]
    while stack:
        node, prefix = stack.pop()
        if isinstance(node, ast.Attribute) and node.attr == "TYPE_CHECKING" and isinstance(node.ctx, ast.Store | ast.Del):
            return {}
        poisoned.update(_spellings(_conflicting_bindings(node, guards), prefix))
        params = getattr(node, "type_params", ())
        if isinstance(node, ast.ClassDef):
            stack.extend((child, prefix) for child in (*node.decorator_list, *node.bases, *node.keywords))
            prefix = module_shape.mangle_prefix(node.name)
            stack.extend((child, prefix) for child in (*params, *node.body))
        else:
            stack.extend((child, prefix) for child in ast.iter_child_nodes(node))
        if params:
            poisoned.update(_spellings((param.name for param in params), prefix))
    if "*" in poisoned:
        return {}
    return {k: v for k, v in (_CANONICAL | guards).items() if k not in poisoned}


def _runtime_prefix(test: ast.expr, guards: dict[str, str]) -> list[ast.expr] | None:
    terms = test.values if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And) else [test]
    for index, term in enumerate(terms):
        root, dot, member = hygiene.dotted_name(term).partition(".")
        if (guards.get(root), dot + member) in {("typing", ".TYPE_CHECKING"), ("TYPE_CHECKING", "")}:
            return terms[:index]
    return None


def _scoped_nodes(tree: ast.AST, *, local_typing: bool, type_only: _TypeOnly | None) -> Iterator[tuple[ast.AST, str]]:
    safe = _safe_guards(tree, local_typing)
    stack = [(tree, "top_level", dict(_CANONICAL.items() & safe.items()), False)]
    while stack:
        node, scope, active, direct = stack.pop()
        yield node, scope
        # Siblings share the growing map. Only direct module/function imports can add to it.
        if direct and isinstance(node, ast.Import | ast.ImportFrom):
            active.update((name, safe[name]) for name in hygiene.bound_names(node) if name in safe)
        if isinstance(node, ast.If) and (prefix := _runtime_prefix(node.test, active)) is not None:
            stack.extend((child, scope, active, False) for child in reversed([*prefix, *node.orelse]))
            if type_only is not None:
                type_only[node] = prefix
                stack.extend((child, "type_checking", active, False) for child in reversed(node.body))
            continue
        if isinstance(node, _Function):
            active = active.copy()
            scope = "lazy" if scope == "top_level" else scope
        sequential = isinstance(node, ast.Module | _Function)
        stack.extend((child, scope, active, sequential) for child in reversed(list(ast.iter_child_nodes(node))))


def runtime_nodes(tree: ast.AST, *, local_typing: bool) -> Iterator[tuple[ast.AST, bool]]:
    for node, scope in _scoped_nodes(tree, local_typing=local_typing, type_only=None):
        yield node, scope == "lazy"


class Import(NamedTuple):
    module: str
    member: str
    scope: str
    line: int
    alias: str | None


def resolve_module(source: str, path: str) -> str:
    if not source.startswith("."):
        return source
    module = module_name(path)
    return resolve_name(source, module if path.endswith("/__init__.py") else module.rpartition(".")[0])


def _import_nodes(tree: ast.Module, path: str, type_only: _TypeOnly, local_typing: bool) -> Iterator[tuple[ast.AST, Import]]:
    for node, scope in _scoped_nodes(tree, local_typing=local_typing, type_only=type_only):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node, Import(alias.name, "", scope, node.lineno, alias.asname)
        elif isinstance(node, ast.ImportFrom):
            source = "." * node.level + (node.module or "")
            try:
                module = resolve_module(source, path)
            except ImportError:
                yield node, Import(source, "", scope, node.lineno, None)
                continue
            for alias in node.names:
                yield node, Import(module, alias.name, scope, node.lineno, alias.asname)


def extract_imports(tree: ast.Module, path: str, *, local_typing: bool = False) -> Iterator[Import]:
    for _, item in _import_nodes(tree, path, {}, local_typing):
        yield item


def _module_imports(tree: ast.Module, path: str, local_typing: bool) -> tuple[list[Import], module_shape.Bindings]:
    imports = []
    bindings = module_shape.Bindings()
    for node, item in _import_nodes(tree, path, bindings.type_only, local_typing):
        imports.append(item)
        if item.scope == "type_checking":
            continue
        module = item.module.removeprefix("src.")
        if item.member:
            bindings.imports[node][item.alias or item.member] = f"{module}.{item.member}"
        else:
            root = item.module.partition(".")[0]
            bindings.imports[node][item.alias or root] = module if item.alias else root
    return imports, bindings


def module_index(paths: Iterable[str]) -> dict[str, set[str]]:
    names = defaultdict(set)
    for path in paths:
        for candidate in (path, path.removeprefix("src/")):
            if name := module_name(candidate):
                names[name].add(path)
    return names


def has_local_typing(reader: GitMaterials, revision: str) -> bool:
    """Probe both import roots when a diff omits unchanged modules."""
    kinds = reader.read("ls-tree", "--full-tree", "--format=%(objecttype)", revision, "--",
                        *sorted(_LOCAL_TYPING_PATHS), reject_stderr=True)
    return b"blob" in kinds.splitlines()


def import_targets(names: dict[str, set[str]], module: str, member: str) -> set[str]:
    return names.get(f"{module}.{member}") or names.get(module, set())


def _edges(modules: dict[str, list[Import]], names: dict[str, set[str]]) -> list[dict]:
    edges = []
    for source, imports in modules.items():
        seen = set()
        for item in imports:
            targets = import_targets(names, item.module, item.member)
            if len(targets) == 1:
                target = next(iter(targets))
                key = target, item.line, item.scope
                if target != source and key not in seen:
                    seen.add(key)
                    edges.append(dict(source=source, target=target, line=item.line, scope=item.scope))
    return sorted(edges, key=lambda e: (e["source"], e["line"], e["target"]))


class _Projection:
    def __init__(self, nodes: dict[str, str], edges: list[dict]):
        self.outgoing: dict[str, set[str]] = {node: set() for node in nodes.values()}
        self.incoming: dict[str, set[str]] = {node: set() for node in nodes.values()}
        self.witnesses = []
        for edge in edges:
            source, target = nodes[edge["source"]], nodes[edge["target"]]
            if source != target and edge["scope"] != "type_checking":
                self.outgoing[source].add(target)
                self.incoming[target].add(source)
                self.witnesses.append((source, target, edge))

    def components(self) -> list[dict]:
        groups, _ = strongly_connected_components(self.outgoing)
        rows: dict[str, dict] = {
            key: dict(members=group, edge_count=0, witness_edges=[])
            for key, group in sorted(groups.items()) if len(group) > 1
        }
        owners = {p: key for key, row in rows.items() for p in row["members"]}
        seen = set()
        for source, target, edge in self.witnesses:
            if source in owners and owners[source] == owners.get(target):
                row = rows[owners[source]]
                row["edge_count"] += 1
                if len(row["witness_edges"]) < 12 and (source, target) not in seen:
                    row["witness_edges"].append(edge)
                    seen.add((source, target))
        return list(rows.values())

    def fan(self, node: str) -> dict:
        return dict(fan_in=len(self.incoming.get(node, ())), fan_out=len(self.outgoing.get(node, ())))


def _parent(path: str) -> str:
    return path.rpartition("/")[0] or "."


def _package(path: str) -> str:
    return path.removeprefix("src/").split("/", 1)[0]


def _directories(paths: dict, shapes: dict[str, module_shape.Shape], graph: _Projection) -> list[dict]:
    rows: dict[str, Counter] = defaultdict(Counter)
    for path in paths:
        directory = _parent(path)
        rows[directory]["direct_files"] += 1
        rows[directory]["direct_python_modules"] += int(path.endswith(".py"))
        if path in shapes:
            rows[directory]["python_sloc"] += shapes[path].sloc
        for parent in PurePosixPath(path).parents:
            rows[str(parent)]["recursive_files"] += 1
    return [dict(path=p, direct_files=r["direct_files"], recursive_files=r["recursive_files"],
                 direct_python_modules=r["direct_python_modules"], python_sloc=r["python_sloc"], **graph.fan(p))
            for p, r in sorted(rows.items(), key=lambda pair: (-pair[1]["direct_files"], pair[0]))]


def _tables(files: dict, imports: dict, shapes: dict[str, module_shape.Shape], index: dict[str, set[str]]) -> dict:
    paths = [p for p in files if p.endswith(".py")]
    edges = _edges(imports, index)
    modules = _Projection({p: p for p in paths}, edges)
    packages = _Projection({p: _package(p) for p in paths}, edges)
    # Package launchers depend on peers which can themselves import root foundations.
    directories = _Projection({p: p if p.split("/")[-1] == "__main__.py" else _parent(p) for p in paths}, edges)
    micro, large = [], []
    for path, shape in shapes.items():
        facts = dict(path=path, sloc=shape.sloc, **modules.fan(path),
                     imported_dirs=sorted({_parent(p) for p in modules.outgoing[path]}))
        if shape.sloc < 35 and path.split("/")[-1] != "__init__.py":
            micro.append(dict(**facts, forwarding_only=shape.forwarding_only,
                              importer_dirs=sorted({_parent(p) for p in modules.incoming[path]})))
        if shape.sloc > 600:
            large.append(dict(**facts, max_branch_count=shape.max_branch_count))
    names = {p: module_name(p.removeprefix("src/")) for p in shapes}
    return dict(directories=_directories(files, shapes, directories), dependency_edges=edges,
                dependency_components=dict(module=modules.components(), package=packages.components(),
                                           directory=directories.components()),
                micro_modules=sorted(micro, key=lambda r: (-r["fan_in"], r["path"])),
                large_modules=sorted(large, key=lambda r: (-r["sloc"], r["path"])),
                parameter_bundles=module_shape.parameter_bundles(shapes, names),
                primitive_scatter=module_shape.primitive_scatter(shapes))


class _File(NamedTuple):
    oid: str
    mode: str
    size: int | None


def _inventory(reader: GitMaterials, revision: str) -> tuple[dict[str, _File], str]:
    raw = reader.read("ls-tree", "-rlz", "--full-tree", revision, limit=32 * _MIB, reject_stderr=True)
    files = {}
    for entry in raw.split(b"\0"):
        if entry:
            header, name = entry.split(b"\t", 1)
            mode, _, oid, size = header.decode("ascii").split()
            files[git_path(name)] = _File(oid, mode, None if size == "-" else int(size))
    return files, sha256_bytes(raw)


def _measure(item: Source, churn: bool, local_typing: bool) -> tuple[str, list[Import], module_shape.Shape | str]:
    path, blob = item
    if isinstance(blob, str):
        return path, [], blob
    if b"\0" in blob:
        return path, [], "binary"
    try:
        text = blob.decode("utf-8-sig")
        tree, error = hygiene.bounded_tree(text, _AST_NODES, path)
        if tree is None:
            return path, [], error or "invalid-source"
        imports, bindings = _module_imports(tree, path, local_typing)
        name = module_name(path.removeprefix("src/"))
        return path, imports, module_shape.measure(tree, text, bindings, module=name, churn=churn)
    except (SyntaxError, ValueError, RecursionError, OverflowError, MemoryError) as exc:
        return path, [], hygiene.parse_error(exc)


def _scan(reader: GitMaterials, files: dict[str, _File], churn: bool, local_typing: bool) -> tuple[dict, dict, dict]:
    eligible = {p: f for p, f in files.items() if p.endswith(".py")}
    selected = {p: f.oid for p, f in eligible.items() if f.mode in ("100644", "100755")}
    skipped = {p: "non-regular" for p in eligible if p not in selected}
    shapes, imports = {}, {}
    batches = source_batches(reader, selected, {})
    for path, items, shape in _measure_all(batches, len(selected), churn, local_typing):
        if isinstance(shape, str):
            skipped[path] = shape
        else:
            shapes[path] = shape
            imports[path] = items
    coverage = hygiene.build_coverage(len(shapes), skipped, len(files) - len(eligible))
    return coverage, shapes, imports


def prepare_worker() -> None:
    # ASTs are short-lived. Avoid repeatedly scanning the parent heap and partial syntax trees.
    gc.freeze()
    gc.set_threshold(100_000)


def worker_count(count: int) -> int:
    return 1 if count < 100 else min(8, os.cpu_count() or 1)


def worker_context():
    return mp.get_context("forkserver" if "forkserver" in mp.get_all_start_methods() else "spawn")


def ordered_results(pool: ProcessPoolExecutor, batches: Iterator[list[Source]],
                    worker: Callable[[Source], _Result]) -> Iterator[_Result]:
    """Submit and reduce each bounded batch in Git order regardless of completion order."""
    for batch in batches:
        pending = [pool.submit(worker, item) for item in batch]
        for future in pending:
            yield future.result()


def _measure_all(batches: Iterator[list[Source]], count: int, churn: bool, local_typing: bool):
    workers = worker_count(count)
    measure = partial(_measure, churn=churn, local_typing=local_typing)
    if workers == 1:
        for batch in batches:
            yield from map(measure, batch)
        return
    with ProcessPoolExecutor(max_workers=workers, initializer=prepare_worker, mp_context=worker_context()) as pool:
        yield from ordered_results(pool, batches, measure)


_COMMITS = 4096
_LOG_BYTES = 16 * _MIB


def history_touches(reader: GitMaterials, revision: str, days: int, coverage: dict) -> Counter[str]:
    limitations = coverage["limitations"]
    limitations.append("History follows current paths only, without rename tracking. Merges use first-parent diffs.")
    history: dict = dict(days=days, status="ok", commits=0)
    coverage["churn"] = history
    touches: Counter[str] = Counter()
    try:
        shallow = reader.read("rev-parse", "--is-shallow-repository").strip() == b"true"
        if shallow:
            limitations.append("Shallow history may omit changes and count boundary trees as additions.")
            history["status"] = "partial"
        raw = reader.read("log", "--format=%x00%x00%H %ct", "-z", "--name-only", "--no-renames",
                          "--no-ext-diff", "--no-textconv", "--no-color", "--diff-merges=first-parent",
                          "--no-notes", "--no-show-signature", "--no-decorate", "--root", "--no-relative",
                          f"--max-count={_COMMITS + 1}", revision, "--",
                          limit=_LOG_BYTES, reject_stderr=True)
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        history["status"] = "unavailable" if isinstance(exc, GitMaterialSizeError | subprocess.TimeoutExpired) else "error"
        limitations.append(f"History traversal failed or exceeded byte/time limit ({type(exc).__name__}).")
        return touches
    commits = list(re.finditer(rb"\x00\x00([a-f0-9]{40,64}) (\d+)\x00", raw))
    if not commits or commits[0][1].decode() != revision:
        history["status"] = "error"
        limitations.append("History traversal did not start at the requested commit.")
        return touches
    anchor = history["anchor_timestamp"] = int(commits[0][2])
    cutoff = anchor - days * 86400
    if len(commits) > _COMMITS and int(commits[_COMMITS][2]) >= cutoff:
        history["status"] = "partial"
        limitations.append("History traversal reached commit limit.")
    for i, match in enumerate(commits[:_COMMITS]):
        if cutoff <= int(match[2]) <= anchor:
            end = commits[i + 1].start() if i + 1 < len(commits) else len(raw)
            names = raw[match.end():end].removeprefix(b"\n").split(b"\0")
            touches.update({git_path(p) for p in names if p})
            history["commits"] += 1
    return touches


def _hotspots(touches: Counter[str], files: dict[str, _File], shapes: dict[str, module_shape.Shape]) -> list[dict]:
    rows = []
    for path, file in files.items():
        if touches[path]:
            row = dict(path=path, touches=touches[path], bytes=file.size)
            if path in shapes:
                complexity = 1 + shapes[path].max_branch_count
                row.update(complexity=complexity, priority=touches[path] * complexity, sloc=shapes[path].sloc)
            rows.append(row)
    return sorted(rows, key=lambda r: (-r.get("priority", r["touches"]), r["path"]))


_SUMMARY = 64 * 1024
_DETAILS = 32 * _MIB


def _bounded(report: dict, limit: int) -> dict:
    """Keep complete rows, including exact SCC membership. Reduce examples only."""
    if len(canonical_json_bytes(report)) <= limit:
        return report
    result: dict = dict(report, truncated=True)
    groups = result["dependency_components"] = dict(report["dependency_components"])
    scatter = result["primitive_scatter"] = {k: dict(v) for k, v in report["primitive_scatter"].items()}
    # Shrink the largest table first. A single large component must not erase unrelated observations.
    tables = [(result, key) for key, value in result.items() if isinstance(value, list)]
    tables.extend((groups, key) for key in groups)
    tables.extend((row, "sites") for row in scatter.values())
    if limit == _SUMMARY:
        for table, key in tables:
            table[key] = table[key][:64]
    sizes = [len(canonical_json_bytes(table[key])) for table, key in tables]
    size = len(canonical_json_bytes(result))
    while size > limit:
        index = sizes.index(max(sizes))
        table, key = tables[index]
        if not table[key]:
            raise ValueError("Repository health metadata exceeds output budget")
        table[key] = table[key][:len(table[key]) // 2]
        size -= sizes[index]
        sizes[index] = len(canonical_json_bytes(table[key]))
        size += sizes[index]
    for row in scatter.values():
        row["truncated"] = len(row["sites"]) < row["distinct_files"]
    return result


def _publish(report: dict, destination: Path | None) -> dict:
    summary = _bounded(report, _SUMMARY)
    if destination is None:
        return summary
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
        stage = Path(temporary) / "health"
        stage.mkdir()
        if summary is not report:
            details = canonical_json_bytes(_bounded(report, _DETAILS))
            (stage / "details.json").write_bytes(details)
            reference = dict(path="details.json", bytes=len(details), sha256=sha256_bytes(details))
            summary = _bounded(dict(summary, details=reference), _SUMMARY)
        (stage / "repo-health.json").write_bytes(canonical_json_bytes(summary))
        publish_directory(stage, destination)
    return summary


def _breakdown(files: dict[str, _File]) -> list[dict]:
    languages: dict[str, Counter] = defaultdict(Counter)
    for path, file in files.items():
        extension = PurePosixPath(path).suffix.lower()
        group = languages[extension]
        group["files"] += 1
        group["bytes"] += file.size or 0
        category = classify_change_path(path)
        if category == "docs_config":
            name = path.rsplit("/", 1)[-1].lower()
            prose = extension in {".md", ".rst", ".txt"} or name.startswith(("readme", "license", "copying"))
            category = "docs" if prose else "config"
        group[category] += 1
    return [dict(extension=key, **row) for key, row in sorted(languages.items(), key=lambda x: (-x[1]["files"], x[0]))]


def resolve_revision(reader: GitMaterials, value: str) -> str:
    if not value.strip():
        raise ValueError("Expected a local commit reference")
    raw = reader.read("-c", "core.warnAmbiguousRefs=true", "rev-parse", "--verify", "--end-of-options",
                      value + "^{commit}", reject_stderr=True)
    if not re.fullmatch(rb"[a-f0-9]{40}([a-f0-9]{24})?\n", raw):
        raise ValueError("Expected one full local commit ID")
    revision = raw.decode("ascii").strip()
    if re.fullmatch(r"[a-fA-F0-9]{4,64}", value) and not revision.startswith(value.lower()):
        raise ValueError("Git resolved a different object than the supplied commit prefix")
    return revision


def repo_health(repo: Path, rev: str = "HEAD", *, churn_days: int | None = None, out_dir: Path | None = None) -> dict:
    """Read only immutable Git objects and optionally publish a new advisory directory."""
    if churn_days is not None and (type(churn_days) is not int or churn_days <= 0):
        raise ValueError("--churn-days must be a positive integer")
    if out_dir is not None:
        out_dir = out_dir.expanduser().absolute()
        if out_dir.exists() or out_dir.is_symlink():
            raise ValueError("Repository health directory already exists")
    reader = GitMaterials(repo.expanduser().absolute(), max_bytes=32 * _MIB)
    revision = resolve_revision(reader, rev)
    files, digest = _inventory(reader, revision)
    index = module_index(p for p in files if p.endswith(".py"))
    coverage, shapes, imports = _scan(reader, files, churn_days is not None, not _LOCAL_TYPING_PATHS.isdisjoint(files))
    tables = _tables(files, imports, shapes, index)
    tables["language_breakdown"] = _breakdown(files)
    limits = dict(summary_bytes=_SUMMARY, details_bytes=_DETAILS, inventory_bytes=32 * _MIB,
                  python_file_bytes=_MIB, python_total_bytes=MAX_PYTHON_BYTES,
                  ast_nodes=_AST_NODES, ast_depth=hygiene.MAX_AST_DEPTH)
    if churn_days is not None:
        limits.update(history_commits=_COMMITS, history_bytes=_LOG_BYTES, history_timeout_seconds=60)
        touches = history_touches(reader, revision, churn_days, coverage)
        tables["churn_hotspots"] = _hotspots(touches, files, shapes)
    counts: dict = {key: len(rows) for key, rows in tables.items() if isinstance(rows, list)}
    counts.update(files=len(files), dependency_components={k: len(v) for k, v in tables["dependency_components"].items()})
    report = dict(schema_version=1, authority_effect="none", scope="whole-repo", analyzer="ergora.repo-health",
                  revision=revision, inventory_sha256=digest, coverage=coverage, limits=limits, counts=counts,
                  truncated=False, **tables)
    return _publish(report, out_dir)
