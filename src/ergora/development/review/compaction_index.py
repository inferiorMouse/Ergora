"""Advisory, whole-head Python reachability and structural clones for a frozen review plan."""

import ast
import hashlib
import json
import re
import tempfile
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ergora.development.review import partitions
from ergora.storage.assets import canonical_json_bytes, publish_directory
from ergora.storage.git import GitMaterials, classify_change_path

_Function = ast.FunctionDef | ast.AsyncFunctionDef
_Definition = _Function | ast.ClassDef
_MIB = 1024 * 1024


def _python_files(reader: GitMaterials, head: str) -> dict[str, str]:
    tree = reader.read("ls-tree", "-r", "-z", "--full-tree", head, limit=32 * _MIB, reject_stderr=True)
    files = {}
    for entry in re.finditer(rb"[^\0]+", tree):
        if entry[0].endswith(b".py"):
            header, name = entry[0].split(b"\t", 1)
            mode, kind, oid = header.decode("ascii").split()
            if kind == "blob" and mode in {"100644", "100755"}:
                files[name.decode("utf-8")] = oid
    return files


def _sources(reader: GitMaterials, files: dict[str, str], owners: dict) -> Iterator[tuple[str, bytes]]:
    # Register every target before filtering references in the untouched part of the tree.
    paths = sorted(files, key=lambda path: (path not in owners, path))
    query = "".join(files[p] + "\n" for p in paths).encode("ascii")
    sizes = reader.read("cat-file", "--batch-check=%(objectsize)", input_data=query).splitlines()
    remaining = 128 * _MIB
    batch: dict[str, int] = {}
    pending: list[str] = []
    total = 0
    for path, raw in zip(paths, sizes, strict=True):
        size = int(raw)
        if size > min(_MIB, remaining):
            raise ValueError(f"{path}: compaction index requires at most 1 MiB per Python file and 128 MiB total")
        batch[files[path]] = size
        pending.append(path)
        total += size
        remaining -= size
        if total >= 8 * _MIB or path == paths[-1]:
            blobs = reader.read_blobs(batch)
            for item in pending:
                yield item, blobs[files[item]]
            batch, pending, total = {}, [], 0


def _package(path: str) -> str:
    root, separator, _ = path.removeprefix("src/").partition("/")
    return root if separator else ""


def _definitions(tree: ast.Module) -> Iterator[tuple[str, _Definition]]:
    stack: list[tuple[str, ast.AST]] = [("", tree)]
    while stack:
        prefix, node = stack.pop()
        if isinstance(node, _Definition):
            yield prefix + node.name, node
            prefix += node.name + "."
            if isinstance(node, _Function):
                prefix += "<locals>."
        stack.extend((prefix, child) for child in reversed(list(ast.iter_child_nodes(node))))


def _normalized(value):
    if isinstance(value, ast.Constant):
        return ("Constant",)
    if isinstance(value, ast.AST):
        return type(value).__name__, [(key, _normalized(field)) for key, field in ast.iter_fields(value)]
    if isinstance(value, list):
        return [_normalized(item) for item in value]
    return "_" if isinstance(value, str) else value


def _clone(node: _Function) -> tuple[str, int] | None:
    if (node.end_lineno or node.lineno) - node.lineno < 5:
        return None
    statements = sum(isinstance(child, ast.stmt) for child in ast.walk(node)) - 1
    if statements < 8:
        return None
    return hashlib.sha256(canonical_json_bytes(_normalized(node))).hexdigest(), statements


def _dotted(expr: ast.expr) -> str:
    parts = []
    while isinstance(expr, ast.Attribute):
        parts.append(expr.attr)
        expr = expr.value
    return ".".join([expr.id, *reversed(parts)]) if isinstance(expr, ast.Name) else ""


def _forwards(args: ast.arguments, call: ast.Call) -> bool:
    positional = [a.arg for a in (*args.posonlyargs, *args.args)]
    if positional[:1] in (["self"], ["cls"]):
        positional.pop(0)
    values = list(call.args)
    if args.vararg:
        if not values or not isinstance(values[-1], ast.Starred) or _dotted(values[-1].value) != args.vararg.arg:
            return False
        values.pop()
    if [_dotted(value) for value in values] != positional[:len(values)]:
        return False
    remaining = positional[len(values):] + [a.arg for a in args.kwonlyargs]
    expected: dict[str | None, str] = {name: name for name in remaining}
    if args.kwarg:
        expected[None] = args.kwarg.arg
    return len(call.keywords) == len(expected) and all(
        expected.get(kw.arg) == _dotted(kw.value) for kw in call.keywords)


def _wrapper(node: _Function) -> str | None:
    body = node.body[1:] if ast.get_docstring(node, clean=False) is not None else node.body
    if len(body) == 1 and isinstance(body[0], ast.Return) and isinstance(body[0].value, ast.Call):
        call = body[0].value
        target = _dotted(call.func)
        if target and target not in {node.name, f"self.{node.name}", f"cls.{node.name}"} and _forwards(node.args, call):
            return target
    return None


def _exports(node: ast.AST) -> Iterator[str]:
    match node:
        case ast.Assign(targets=targets, value=value) if any(_dotted(t) == "__all__" for t in targets):
            pass
        case ast.AnnAssign(target=ast.Name(id="__all__"), value=value) | ast.AugAssign(target=ast.Name(id="__all__"), value=value):
            pass
        case ast.Call(func=ast.Attribute(value=ast.Name(id="__all__"), attr="append" | "extend")):
            value = node
        case _:
            return
    if value:
        yield from (n.value for n in ast.walk(value) if isinstance(n, ast.Constant) and isinstance(n.value, str))


def _references(node: ast.AST) -> Iterator[tuple[str, int]]:
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
        yield node.id, node.lineno
    elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
        yield node.attr, node.lineno
    elif isinstance(node, ast.ImportFrom):
        yield from ((alias.name, node.lineno) for alias in node.names)


def _dynamic(call: ast.Call) -> tuple[str, list[str]]:
    name = _dotted(call.func).split(".")[-1]
    if name not in {"getattr", "import_module", "entry_points"}:
        return "", []
    values = call.args[1:2] if name == "getattr" else call.args[:1]
    values.extend(kw.value for kw in call.keywords if kw.arg in {"name", "group"})
    return name, [v.value.rsplit(".", 1)[-1] for v in values if isinstance(v, ast.Constant) and isinstance(v.value, str)]


def _reasons(node: _Definition, exports: set[str], dynamic: list[tuple[int, str]]) -> set[str]:
    reasons = {reason for line, reason in dynamic if node.lineno <= line <= (node.end_lineno or node.lineno)}
    if node.decorator_list:
        reasons.add("decorator")
    if node.name in exports:
        reasons.add("__all__")
    if node.name.startswith("__") and node.name.endswith("__"):
        reasons.add("dunder")
    return reasons


@dataclass
class _Symbol:
    location: dict
    name: str
    local: bool
    reasons: set[str]
    target: str | None
    candidate: bool


class _Index:
    def __init__(self, owners: dict[str, str]):
        self.owners = owners
        self.packages = {_package(path) for path in owners if path.endswith(".py")}
        self.symbols: list[_Symbol] = []
        self.callers: dict[str, set[str]] = defaultdict(set)
        self.dynamic: dict[str, set[str]] = defaultdict(set)
        self.clones: dict[str, list[dict]] = defaultdict(list)
        self.tests: set[str] = set()

    def scan(self, path: str, tree: ast.Module) -> None:
        if classify_change_path(path) == "test":
            self.tests.add(path)
        refs: dict[str, list[int]] = defaultdict(list)
        exports: set[str] = set()
        dynamic: list[tuple[int, str]] = []
        for node in ast.walk(tree):
            exports.update(_exports(node))
            for name, line in _references(node):
                refs[name].append(line)
            if isinstance(node, ast.Call):
                reason, names = _dynamic(node)
                if reason:
                    dynamic.append((node.lineno, reason))
                    for name in names:
                        self.dynamic[name].add(reason)
        for name in refs:
            if path in self.owners or name in self.callers:
                self.callers[name].add(path)
        if _package(path) in self.packages:
            self._record(path, tree, refs, (exports, dynamic))

    def _record(self, path: str, tree: ast.Module, refs: dict[str, list[int]],
                flags: tuple[set[str], list[tuple[int, str]]]) -> None:
        exports, dynamic = flags
        owner = self.owners.get(path)
        functions: list[tuple[_Function, dict]] = []
        for qualname, node in _definitions(tree):
            start, end = node.lineno, node.end_lineno or node.lineno
            location = dict(path=path, qualname=qualname, lineno=start, end_lineno=end, slice_id=owner)
            target = None
            if isinstance(node, _Function):
                functions.append((node, location))
                if owner:
                    target = _wrapper(node)
            candidate = path not in self.tests and "<locals>" not in qualname
            if owner and (candidate or target):
                self.callers.setdefault(node.name, set())
                local = any(line < start or line > end for line in refs[node.name])
                self.symbols.append(_Symbol(location, node.name, local, _reasons(node, exports, dynamic), target, candidate))
        for function, location in functions:
            if clone := _clone(function):
                digest, count = clone
                self.clones[digest].append(dict(**location, statement_count=count))

    def _classify(self, symbol: _Symbol) -> dict:
        paths = self.callers[symbol.name].copy()
        if not symbol.local:
            paths.discard(symbol.location["path"])
        reasons = sorted(symbol.reasons | self.dynamic[symbol.name])
        callers, tests = sorted(paths - self.tests), sorted(paths & self.tests)
        if any(self.owners.get(p) != symbol.location["slice_id"] for p in callers):
            status = "live_external"
        elif callers:
            status = "live_internal"
        elif tests:
            status = "test_only_callers"
        else:
            status = "dynamic_entrypoint" if reasons else "dead_candidate"
        return dict(**symbol.location, name=symbol.name, classification=status, callers=callers,
                    test_callers=tests, dynamic_reasons=reasons)

    def report(self, plan: dict, files: int) -> dict:
        symbols, external, wrappers = [], [], []
        for item in self.symbols:
            symbol = self._classify(item)
            paths = symbol["callers"] + symbol["test_callers"]
            if item.target:
                wrappers.append(dict(**item.location, wrapper=symbol["qualname"], target=item.target, caller_count=len(paths)))
            if not item.candidate:
                continue
            symbols.append(symbol)
            outside = sorted(p for p in paths if self.owners.get(p) != symbol["slice_id"])
            if outside:
                external.append(dict(**symbol, caller_files=outside))
        clusters: list[dict] = [
            dict(sha256=key, occurrences=group, redundant_statements=(len(group) - 1) * group[0]["statement_count"])
            for key, group in self.clones.items() if len(group) > 1 and any(g["slice_id"] for g in group)
        ]
        for cluster in clusters:
            group = cluster["occurrences"]
            tests = sum(item["path"] in self.tests for item in group)
            cluster["scope"] = "test_only" if tests == len(group) else "mixed" if tests else "prod"
        clusters.sort(key=lambda c: (-c["redundant_statements"], c["sha256"]))
        dead = [s for s in symbols if s["classification"] == "dead_candidate"]
        warnings = [s for s in symbols if s["dynamic_reasons"]]
        return dict(symbols=symbols, dead_candidates=dead, cross_slice_callers=external,
                    dynamic_entrypoint_warnings=warnings, clone_clusters=clusters, shallow_wrappers=wrappers,
                    slices=_slices(plan, dead, clusters, wrappers),
                    stats=dict(python_files=files, test_files=len(self.tests), symbols=len(symbols),
                               classifications=dict(Counter(s["classification"] for s in symbols))))


def _slices(plan: dict, dead: list, clusters: list, wrappers: list) -> list[dict]:
    paths = {c["change_id"]: c["new_path"] or c["old_path"] for c in plan["changes"]}
    deaths = Counter(s["slice_id"] for s in dead)
    clones = Counter(owner for c in clusters for owner in {s["slice_id"] for s in c["occurrences"]})
    forwarding = Counter(w["slice_id"] for w in wrappers)
    return [dict(id=g["id"], depends_on=g["depends_on"], paths=[paths[i] for i in g["primary_change_ids"]],
                 dead_count=deaths[g["id"]], clone_count=clones[g["id"]], wrapper_count=forwarding[g["id"]])
            for g in plan["slices"]]


def _analyze(repo: Path, raw: bytes) -> dict:
    plan = json.loads(raw)
    owners = {i: g["id"] for g in plan["slices"] for i in g["primary_change_ids"]}
    index = _Index({c["new_path"]: owners[c["change_id"]] for c in plan["changes"] if c["new_path"]})
    reader = GitMaterials(repo, max_bytes=16 * _MIB)
    files = _python_files(reader, plan["head"])
    for path, blob in _sources(reader, files, index.owners):
        try:
            index.scan(path, ast.parse(blob.decode("utf-8-sig"), filename=path))
        except (SyntaxError, ValueError, RecursionError, MemoryError) as error:
            raise ValueError(f"Cannot index complete Python head at {path}: {error}") from error
    return dict(schema_version=1, base=plan["base"], head=plan["head"], plan_sha256=hashlib.sha256(raw).hexdigest(),
                slice_count=len(plan["slices"]), **index.report(plan, len(files)))


def build_compaction_index(repo: Path, base: str, head: str, *, out_dir: Path | None = None,
                           limits: dict | None = None) -> dict[str, Any]:
    """Count distinct caller files by simple name. A dead candidate still needs manual verification."""
    repo = repo.expanduser().absolute()
    if out_dir is not None:
        out_dir = out_dir.expanduser().absolute()
        if out_dir.exists() or out_dir.is_symlink():
            raise ValueError("Compaction index directory already exists")
        out_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out_dir.parent if out_dir else None) as temporary:
        stage = Path(temporary) / "plan"
        partitions.plan(repo, partitions.ReviewRange("local", base, head), destination=stage,
                        emit_slices=out_dir is not None, **(limits or {}))
        result = _analyze(repo, (stage / "plan.json").read_bytes())
        if out_dir is not None:
            (stage / "compaction-index.json").write_bytes(canonical_json_bytes(result))
            publish_directory(stage, out_dir)
        return result
