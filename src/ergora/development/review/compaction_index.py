"""Advisory, whole-head Python reachability and structural clones for a frozen review plan."""

import ast
import hashlib
import json
import re
import tempfile
from collections import ChainMap, Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ergora.development.review import compaction_signals as signals
from ergora.development.review import hygiene, partitions
from ergora.storage.assets import canonical_json_bytes, publish_directory
from ergora.storage.git import GitMaterials, classify_change_path

_Function = ast.FunctionDef | ast.AsyncFunctionDef
_Definition = _Function | ast.ClassDef
_MIB = 1024 * 1024
_CALLER_SAMPLE = 3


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


def _sources(reader: GitMaterials, files: dict[str, str], owners: dict) -> Iterator[tuple[str, bytes | str]]:
    """Yield source bytes or a budget reason for each path, charging even duplicate blobs."""
    if not files:
        return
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
            yield path, "1 MiB file limit" if size > _MIB else "128 MiB total limit"
        else:
            batch[files[path]] = size
            pending.append(path)
            total += size
            remaining -= size
        if pending and (total >= 8 * _MIB or path == paths[-1]):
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


def _clone(node: _Function) -> tuple[str, int] | None:
    if (node.end_lineno or node.lineno) - node.lineno < 5:
        return None
    statements = sum(isinstance(child, ast.stmt) for child in ast.walk(node)) - 1
    if statements < 8:
        return None
    return hashlib.sha256(_normalized(node)).hexdigest(), statements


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


def _wrapper(node: _Function) -> str | None:
    body = node.body[1:] if ast.get_docstring(node, clean=False) is not None else node.body
    if len(body) == 1 and isinstance(body[0], ast.Return) and isinstance(body[0].value, ast.Call):
        call = body[0].value
        target = hygiene.dotted_name(call.func)
        if target and target not in {node.name, f"self.{node.name}", f"cls.{node.name}"} and _forwards(node.args, call):
            return target
    return None


def _exports(node: ast.AST) -> Iterator[str]:
    match node:
        case ast.Assign(targets=targets, value=value) if any(hygiene.dotted_name(t) == "__all__" for t in targets):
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


_GENERIC = {
    "__init__", "shape", "dtype", "device", "cfg", "config", "forward", "close", "reset", "clear", "update",
    "get", "set", "items", "keys", "values", "copy", "item", "tensor", "resolve", "run", "name", "path", "id",
    "state", "status", "data", "value", "type",
}
_HOOKS = {
    "forward", "backward", "setup", "teardown", "setUp", "tearDown", "setUpClass", "tearDownClass",
    "asyncSetUp", "asyncTearDown", "setup_method", "teardown_method", "setup_class", "teardown_class",
    "generic_visit", "runTest",
}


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


def _reasons(node: _Definition, exports: set[str]) -> set[str]:
    reasons: set[str] = set()
    if node.decorator_list:
        reasons.add("decorator")
    if node.name in exports:
        reasons.add("__all__")
    if node.name.startswith("__") and node.name.endswith("__"):
        reasons.add("dunder")
    return reasons


def _span(lines: list[str], node: _Definition) -> bytes:
    start = node.decorator_list[0].lineno if node.decorator_list else node.lineno
    return hashlib.sha256("\n".join(lines[start - 1:node.end_lineno]).encode()).digest()


def _outside(lines: list[int], node: _Definition) -> bool:
    return any(line < node.lineno or line > (node.end_lineno or node.lineno) for line in lines)


class _Before:
    def __init__(self) -> None:
        self.unknown: set[str] = set()
        self.spans: dict[tuple[str, str], bytes] = {}
        self.fields: dict[tuple[str, str], set[str]] = {}
        self.functions: dict[str, set[tuple[str, ...]]] = defaultdict(set)
        self.callers: set[str] = set()

    def add(self, old_path: str, path: str, text: str, tree: ast.Module) -> None:
        lines = text.split("\n")
        refs: dict[str, list[int]] = defaultdict(list)
        if classify_change_path(old_path) != "test":
            for child, _ in partitions.runtime_nodes(tree):
                for name, line in _references(child):
                    refs[name].append(line)
        for qualname, node in _definitions(tree):
            self.spans[path, qualname] = _span(lines, node)
            if isinstance(node, ast.ClassDef):
                self.fields[path, qualname] = {name for name, _, _ in signals.fields(node)}
            else:
                self.functions[path].add(tuple(qualname.replace(".<locals>", "").split(".")))
            if not _outside(refs.get(node.name, []), node):
                refs.pop(node.name, None)
        self.callers.update(refs)


@dataclass
class _Symbol:
    location: dict
    name: str
    local: bool
    reasons: set[str]
    target: str | None
    candidate: bool
    bases: list[str]


def _bases(node: ast.ClassDef) -> list[str]:
    return [hygiene.dotted_name(b.value if isinstance(b, ast.Subscript) else b).split(".")[-1] for b in node.bases]


def _override(node: _Function, bases: list[str]) -> bool:
    if node.name.startswith("pytest_"):
        return True
    if not bases:
        return False
    if node.name in _HOOKS or node.name.startswith("visit_"):
        return True
    return any(isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
               and child.func.attr == node.name and isinstance(child.func.value, ast.Call)
               and hygiene.dotted_name(child.func.value.func) == "super" for child, _ in partitions.runtime_nodes(node))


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


def _scan_dynamic(nodes: list[ast.AST], dynamic: dict[str, set[str]]) -> set[str]:
    exports: set[str] = set()
    lookups: ChainMap[str, list[str]] = ChainMap()
    ends: list[tuple[int, int]] = []
    relevant = (n for n in nodes if isinstance(n, ast.stmt | ast.Call | _Comprehension))
    for node in sorted(relevant, key=lambda n: (n.lineno, n.col_offset)):
        while ends and ends[-1] <= (node.lineno, node.col_offset):
            ends.pop()
            lookups = lookups.parents
        exports.update(_exports(node))
        if isinstance(node, _Definition | _Comprehension):
            ends.append((node.end_lineno or node.lineno, node.end_col_offset or 0))
            lookups = lookups.new_child()
        if isinstance(node, ast.Call):
            for name, reason in _dynamic(node, lookups):
                dynamic[name].add(reason)
        else:
            _bindings(node, lookups)
    return exports


class _Index:
    def __init__(self, owners: dict[str, str], patches: dict[str, bytes]):
        self.owners = owners
        self.patches = patches
        self.packages = {_package(path) for path in owners if path.endswith(".py")}
        self.symbols: list[_Symbol] = []
        self.callers: dict[str, set[str]] = defaultdict(set)
        self.dynamic: dict[str, set[str]] = defaultdict(set)
        self.clones: dict[str, list[dict]] = defaultdict(list)
        self.tests: set[str] = set()
        self.before = _Before()
        self.methods: dict[str, set[str]] = defaultdict(set)
        self.parents: dict[str, set[str]] = defaultdict(set)
        self.definitions: Counter[str] = Counter()
        self.near = signals.NearClones()
        self.fakes = signals.TestFakes()
        self.flags = signals.ConfigFlags()
        self.hints = hygiene.Summary()
        self.hints.note_non_python(owners)
        self.skipped: Counter[str] = Counter()
        self.examples: dict[str, list[str]] = defaultdict(list)
        self.offenders: dict[str, list[tuple[int, str]]] = defaultdict(list)

    def _test(self, path: str, tree: ast.Module) -> None:
        self.fakes.add(path, self.owners[path], tree)
        if not (patch := self.patches.get(path)):
            self.hints.skip("missing-text-hunks")
            return
        if path in self.before.unknown:
            self.hints.skip("unknown-base")
            return
        changed, removed = signals.edits(patch)
        hints = hygiene.test_signals(tree, self.before.functions[path], changed, removed)
        self.hints.record(path, hints, None)
        for key, lines in hints.lines.items():
            self.offenders[key].append((-hints.counts[key], f"{hygiene.sanitize_path(path)}:{min(lines)}"))

    def scan(self, path: str, text: str, tree: ast.Module) -> None:
        test = classify_change_path(path) == "test"
        if test:
            self.tests.add(path)
            if path in self.owners:
                self._test(path, tree)
        nodes = [n for n, _ in partitions.runtime_nodes(tree)]
        refs: dict[str, list[int]] = defaultdict(list)
        self.flags.observe(path, test, nodes)
        exports = _scan_dynamic(nodes, self.dynamic)
        self.definitions.update({n.name for n in nodes if isinstance(n, _Definition)})
        for node in nodes:
            if isinstance(node, ast.ClassDef):
                self.parents[node.name].update(_bases(node))
                self.methods[node.name].update(n.name for n in node.body if isinstance(n, _Function))
            for name, line in _references(node):
                refs[name].append(line)
        for name in refs:
            if path in self.owners or name in self.callers:
                self.callers[name].add(path)
        if _package(path) in self.packages:
            self._record(path, tree, text, (refs, exports))

    def _record(self, path: str, tree: ast.Module, text: str, facts: tuple[dict, set[str]]) -> None:
        refs, exports = facts
        owner = self.owners.get(path)
        lines = text.split("\n")
        definitions = []
        bases: dict[str, list[str]] = {}
        for qualname, node in _definitions(tree):
            start, end = node.lineno, node.end_lineno or node.lineno
            location = dict(path=path, qualname=qualname, lineno=start, end_lineno=end, slice_id=owner)
            if isinstance(node, _Function) and (clone := _clone(node)):
                digest, count = clone
                self.clones[digest].append(dict(**location, statement_count=count))
            if not owner:
                continue
            definitions.append((start, end, qualname))
            if isinstance(node, ast.ClassDef):
                bases[qualname] = _bases(node)
                if path not in self.tests and path not in self.before.unknown:
                    self.flags.register(path, node, self.before.fields.get((path, qualname), set()))
            prior = self.before.spans.get((path, qualname))
            location["diff_provenance"] = ("unknown_base" if path in self.before.unknown else
                                           "added_in_diff" if prior is None else
                                           "preexisting_base" if prior == _span(lines, node) else "modified_in_diff")
            self._symbol(node, location, bases.get(qualname.rpartition(".")[0], []), (refs, exports))
        if owner:
            self.near.add(path, owner, text, definitions)

    def _symbol(self, node: _Definition, location: dict, bases: list[str], facts: tuple[dict, set[str]]) -> None:
        refs, exports = facts
        target = _wrapper(node) if isinstance(node, _Function) else None
        candidate = location["path"] not in self.tests and "<locals>" not in location["qualname"]
        if candidate or target:
            self.callers.setdefault(node.name, set())
            reasons = _reasons(node, exports)
            if isinstance(node, _Function) and _override(node, bases):
                reasons.add("override")
            local = _outside(refs[node.name], node)
            self.symbols.append(_Symbol(location, node.name, local, reasons, target, candidate, bases))

    def _inherited(self, symbol: _Symbol) -> bool:
        pending, seen = list(symbol.bases), set()
        while pending:
            base = pending.pop()
            if base and base not in seen:
                if symbol.name in self.methods[base]:
                    return True
                seen.add(base)
                pending.extend(self.parents[base] - seen)
        return False

    def _classify(self, symbol: _Symbol) -> tuple[dict, list[str]]:
        paths = self.callers[symbol.name].copy()
        if not symbol.local:
            paths.discard(symbol.location["path"])
        reasons = symbol.reasons | self.dynamic[symbol.name]
        if self._inherited(symbol):
            reasons.add("override")
        callers, tests = sorted(paths - self.tests), sorted(paths & self.tests)
        location = symbol.location.copy()
        if not callers and location["diff_provenance"] in {"preexisting_base", "modified_in_diff"} and symbol.name in self.before.callers:
            location["diff_provenance"] = "orphaned_by_diff"
        if any(self.owners.get(p) != location["slice_id"] for p in callers):
            status = "live_external"
        elif callers:
            status = "live_internal"
        elif tests:
            status = "dynamic_test_only" if reasons else "test_only_callers"
        else:
            status = "dynamic_entrypoint" if reasons else "dead_candidate"
        outside = sorted(p for p in paths if self.owners.get(p) != location["slice_id"])
        sample = callers[:_CALLER_SAMPLE - bool(tests)]
        return dict(**location, name=symbol.name, classification=status, caller_count=len(paths),
                    external_caller_count=len(outside), test_caller_count=len(tests),
                    callers=sample, test_callers=tests[:_CALLER_SAMPLE - len(sample)],
                    callers_truncated=len(paths) > _CALLER_SAMPLE,
                    dynamic_reasons=sorted(reasons), override_candidate="override" in reasons,
                    generic_name_collision=symbol.name in _GENERIC or self.definitions[symbol.name] > 50), outside

    def _callers(self) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
        symbols, external, wrappers, warnings = [], [], [], []
        for item in self.symbols:
            symbol, outside = self._classify(item)
            if item.target:
                wrappers.append(dict(**(item.location | {"diff_provenance": symbol["diff_provenance"]}),
                                     generic_name_collision=symbol["generic_name_collision"],
                                     wrapper=symbol["qualname"], target=item.target, caller_count=symbol["caller_count"]))
            if not item.candidate:
                continue
            symbols.append(symbol)
            ref = len(symbols) - 1
            if outside:
                external.append(dict(symbol_index=ref, external_caller_count=len(outside),
                                     caller_files=outside[:_CALLER_SAMPLE], callers_truncated=len(outside) > _CALLER_SAMPLE))
            if symbol["dynamic_reasons"]:
                warnings.append(dict(symbol_index=ref, dynamic_reasons=symbol["dynamic_reasons"]))
        return symbols, external, wrappers, warnings

    def report(self, plan: dict, files: int) -> dict:
        symbols, external, wrappers, warnings = self._callers()
        clusters: list[dict] = [
            dict(sha256=key, occurrences=group, redundant_statements=(len(group) - 1) * group[0]["statement_count"])
            for key, group in self.clones.items() if len(group) > 1 and any(g["slice_id"] for g in group)
        ]
        for cluster in clusters:
            group = cluster["occurrences"]
            cluster["scope"] = signals.scope((item["path"] for item in group), self.tests)
        clusters.sort(key=lambda c: (-c["redundant_statements"], c["sha256"]))
        dead = [s for s in symbols if s["classification"] == "dead_candidate"]
        hints = self.hints.totals()
        hints["pointers"] = {k: [p for _, p in sorted(items)[:3]] for k, items in self.offenders.items()}
        return dict(test_hygiene=hints, duplicate_test_fakes=self.fakes.duplicates(), new_config_flags=self.flags.report(),
                    near_clone_clusters=self.near.clusters(self.tests), near_clones_truncated=self.near.truncated,
                    symbols=symbols, dead_candidates=dead, cross_slice_callers=external,
                    dynamic_entrypoint_warnings=warnings, clone_clusters=clusters, shallow_wrappers=wrappers,
                    slices=_slices(plan, dead, clusters, wrappers),
                    stats=dict(python_files=files, skipped_python_files=self.skipped.total(),
                               test_files=len(self.tests), symbols=len(symbols),
                               classifications=dict(Counter(s["classification"] for s in symbols))))


def _slices(plan: dict, dead: list, clusters: list, wrappers: list) -> list[dict]:
    paths = {c["change_id"]: c["new_path"] or c["old_path"] for c in plan["changes"]}
    deaths = Counter(s["slice_id"] for s in dead)
    clones = Counter(owner for c in clusters for owner in {s["slice_id"] for s in c["occurrences"]})
    forwarding = Counter(w["slice_id"] for w in wrappers)
    return [dict(id=g["id"], oversize_indivisible=g["oversize_indivisible"], cycle_edges=g.get("cycle_edges", []),
                 depends_on=g["depends_on"], paths=[paths[i] for i in g["primary_change_ids"]],
                 dead_count=deaths[g["id"]], clone_count=clones[g["id"]], wrapper_count=forwarding[g["id"]])
            for g in plan["slices"]]


def _scan_sources(index: _Index, reader: GitMaterials, files: dict[str, str], *, base: dict | None = None) -> None:
    for path, blob in _sources(reader, files, index.owners):
        if isinstance(blob, bytes):
            try:
                text = hygiene.normalize_newlines(blob.decode("utf-8-sig"))
                tree = hygiene.parse_python(text, path)
            except (SyntaxError, ValueError, RecursionError, OverflowError, MemoryError) as error:
                reason = type(error).__name__
            else:
                if base is None:
                    index.scan(path, text, tree)
                else:
                    index.before.add(path, base[path]["new_path"] or path, text, tree)
                continue
        else:
            reason = blob
        if base is not None:
            index.before.unknown.add(base[path]["new_path"] or path)
        elif path in index.owners and classify_change_path(path) == "test":
            index.hints.skip("unavailable-source")
        label = ("base" if base is not None else "head") + " " + reason
        index.skipped[label] += 1
        if len(index.examples[label]) < 3:
            index.examples[label].append(hygiene.sanitize_path(path))


def _analyze(repo: Path, raw: bytes, patches: dict[str, bytes]) -> dict:
    plan = json.loads(raw)
    changes = plan["changes"]
    owners = {i: g["id"] for g in plan["slices"] for i in g["primary_change_ids"]}
    index = _Index({c["new_path"]: owners[c["change_id"]] for c in changes if c["new_path"]}, patches)
    changed = sum(any((c[key] or "").endswith(".py") for key in ("old_path", "new_path")) for c in changes)
    files = {}
    if changed:
        for change in changes:
            path = change["new_path"]
            if (path and path.endswith(".py") and change["after_mode"] not in {"100644", "100755"}
                    and classify_change_path(path) == "test"):
                index.hints.skip("non-regular-test-file")
        reader = GitMaterials(repo, max_bytes=16 * _MIB)
        before = {c["old_path"]: c for c in changes if (c["old_path"] or "").endswith(".py")
                  and c["before_mode"] in {"100644", "100755"}}
        _scan_sources(index, reader, {p: c["before_oid"] for p, c in before.items()}, base=before)
        files = _python_files(reader, plan["head"])
        _scan_sources(index, reader, files)
        limitations = [f"Skipped {count} Python files ({reason}), examples: {', '.join(index.examples[reason])}"
                       for reason, count in sorted(index.skipped.items())]
    else:
        limitations = ["No changed Python files in diff; Python-only compaction index skipped repository scan."]
    return dict(schema_version=1, base=plan["base"], head=plan["head"], plan_sha256=hashlib.sha256(raw).hexdigest(),
                language_scope="python-only", changed_python_files=changed, non_python_changed_files=len(changes) - changed,
                limitations=limitations, slice_count=len(plan["slices"]), **index.report(plan, len(files)))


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
        _, patches = partitions.plan_with_test_patches(
            repo, partitions.ReviewRange("local", base, head), destination=stage,
            emit_slices=out_dir is not None, **(limits or {}))
        result = _analyze(repo, (stage / "plan.json").read_bytes(), patches)
        if out_dir is not None:
            (stage / "compaction-index.json").write_bytes(canonical_json_bytes(result))
            publish_directory(stage, out_dir)
        return result
