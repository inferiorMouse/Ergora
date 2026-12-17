"""Advisory, whole-head Python reachability and structural clones for a frozen review plan."""

import ast
import hashlib
import json
import re
import tempfile
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from itertools import chain, islice
from pathlib import Path
from typing import Any

from ergora.review import compaction_scan as scan
from ergora.review import compaction_signals as signals
from ergora.review import hygiene, module_shape, partitions, topology
from ergora.storage.assets import canonical_json_bytes, publish_directory
from ergora.storage.git import GitMaterials, classify_change_path

_Function = ast.FunctionDef | ast.AsyncFunctionDef
_Definition = _Function | ast.ClassDef
_Edits = tuple[set[int] | None, set[int], str | None]
_MIB = 1024 * 1024
_CALLER_SAMPLE = 3
_REGULAR_MODES = {"100644", "100755"}


def _python_files(reader: GitMaterials, head: str) -> tuple[dict[str, str], dict[str, str], int]:
    tree = reader.read("ls-tree", "-r", "-z", "--full-tree", head, limit=32 * _MIB, reject_stderr=True)
    files, irregular, unsupported = {}, {}, 0
    for entry in re.finditer(rb"[^\0]+", tree):
        if not entry[0].endswith(b".py"):
            unsupported += 1
            continue
        header, name = entry[0].split(b"\t", 1)
        mode, kind, oid = header.decode("ascii").split()
        path = topology.git_path(name)
        if kind == "blob" and mode in _REGULAR_MODES:
            files[path] = oid
        else:
            irregular[path] = mode
    return files, irregular, unsupported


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


_GENERIC = {
    "__init__", "shape", "dtype", "device", "cfg", "config", "forward", "close", "reset", "clear", "update",
    "get", "set", "items", "keys", "values", "copy", "item", "tensor", "resolve", "run", "name", "path", "id",
    "state", "status", "data", "value", "type",
}
_FRAMEWORK_HOOKS = {
    "torch.nn.Module": {"get_extra_state", "set_extra_state", "extra_repr"},
    "torch.autograd.Function": {"setup_context"},
}
_HOOKS = {
    "forward", "backward", "setup", "teardown", "setUp", "tearDown", "setUpClass", "tearDownClass",
    "asyncSetUp", "asyncTearDown", "setup_method", "teardown_method", "setup_class", "teardown_class",
    "generic_visit", "runTest",
}


def _reasons(node: _Definition, exports: set[str]) -> set[str]:
    reasons: set[str] = set()
    if node.decorator_list:
        reasons.add("decorator")
    if node.name in exports:
        reasons.add("__all__")
    if node.name.startswith("__") and node.name.endswith("__"):
        reasons.add("dunder")
    return reasons


def _reference_bounds(nodes: Iterable[ast.AST]) -> dict[str, tuple[int, int]]:
    """Only the two extremes can establish a reference outside a definition."""
    bounds = {}
    for node in nodes:
        for name, line in scan.references(node):
            first, last = bounds.get(name, (line, line))
            bounds[name] = min(first, line), max(last, line)
    return bounds


def _outside(bounds: tuple[int, int] | None, node: _Definition) -> bool:
    return bool(bounds and (bounds[0] < node.lineno or bounds[1] > (node.end_lineno or node.lineno)))


class _Before:
    def __init__(self) -> None:
        self.unknown: dict[str, str] = {}
        self.histories: dict[str, hygiene.DefinitionHistory] = {}
        self.fields: dict[tuple[str, int], set[str]] = {}
        self.blobs: dict[str, tuple[str, int]] = {}
        self.callers: set[str] = set()

    def add(self, old_path: str, path: str, text: str, *, local_typing: bool) -> None:
        tree = hygiene.parse_python(text, old_path)
        items = list(hygiene.definitions(tree))
        self.histories[path] = hygiene.DefinitionHistory(items, text)
        refs = {}
        if classify_change_path(old_path) != "test":
            refs = _reference_bounds(n for n, _ in topology.runtime_nodes(tree, local_typing=local_typing))
        for _, node in items:
            if isinstance(node, ast.ClassDef):
                first = node.decorator_list[0].lineno if node.decorator_list else node.lineno
                self.fields[path, first] = {name for name, _, _ in signals.fields(node)}
            if not _outside(refs.get(node.name), node):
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


@dataclass
class _ModuleFacts:
    refs: dict[str, tuple[int, int]]
    exports: set[str]
    super_calls: set[ast.Attribute]
    previous: dict[ast.AST, hygiene.Previous]
    classes: dict[ast.ClassDef, scan.ClassInfo]


def _override(node: _Function, bases: list[str], calls: set[ast.Attribute]) -> bool:
    if node.name.startswith("pytest_"):
        return True
    if not bases:
        return False
    if node.name in _HOOKS or node.name.startswith("visit_"):
        return True
    return any(isinstance(child, ast.Attribute) and child.attr == node.name and child in calls
               for child in ast.walk(node))


class _CallerFiles:
    """Share sorted samples and per-slice counts across all definitions of one name."""

    def __init__(self, paths: set[str], tests: set[str], owners: dict[str, str]) -> None:
        ordered = sorted(paths, key=topology.git_path_bytes)
        self.prod = [p for p in ordered if p not in tests]
        self.tests = [p for p in ordered if p in tests]
        self.by_slice = Counter(owners.get(p) for p in ordered)
        self.prod_by_slice = Counter(owners.get(p) for p in self.prod)
        self.first = ordered[:_CALLER_SAMPLE]
        # Only owners in the first sample can change it when excluding their own slice.
        self.external = {owner: list(islice((p for p in ordered if owners.get(p) != owner), _CALLER_SAMPLE))
                         for owner in {owners[p] for p in self.first if p in owners}}

    @staticmethod
    def sample(paths: list[str], exclude: str | None, limit: int) -> list[str]:
        return [p for p in paths[:limit + 1] if p != exclude][:limit]


class _Index:
    def __init__(self, owners: dict[str, str], patches: dict[str, bytes], reader: GitMaterials):
        self.reader = reader
        self.bare_cr: set[str] = set()
        self.owners = owners
        self.patches = patches
        self.packages = {scan.package(path) for path in owners if path.endswith(".py")}
        self.symbols: list[_Symbol] = []
        self.callers: dict[str, set[str]] = defaultdict(set)
        self.dynamic: dict[str, set[str]] = defaultdict(set)
        self.clones: dict[str, list[dict]] = defaultdict(list)
        self.clone_shapes: set[tuple] = set()
        self.tests: set[str] = set()
        self.before = _Before()
        self.methods: dict[str, set[str]] = defaultdict(set)
        self.parents: dict[str, set[str]] = defaultdict(set)
        self.reexports: dict[str, str] = {}
        self.definitions: Counter[str] = Counter()
        self.near = signals.NearClones()
        self.fakes = signals.TestFakes()
        self.flags = signals.ConfigFlags(scan.resolve_import)
        self.hints = hygiene.Summary()
        self.hints.note_non_python(owners)
        self.skipped: Counter[str] = Counter()
        self.head_skips: dict[str, str] = {}
        self.base_skips: dict[str, str] = {}
        self.base_paths = 0
        self.non_python = 0
        self.examples: dict[str, list[str]] = defaultdict(list)
        self.offenders: dict[str, list[tuple[int, str]]] = defaultdict(list)

    def skip_source(self, path: str, reason: str, omission: str, *, base_path: str | None = None) -> None:
        if base_path is not None:
            self.before.unknown[path] = omission
            self.base_skips[base_path] = omission
        else:
            self.head_skips[path] = omission
            if path in self.owners and classify_change_path(path) == "test":
                self.hints.skip(omission, path)
                if path in self.before.unknown:
                    self.hints.skip(self.before.unknown[path], path)
        label = ("base" if base_path is not None else "head") + " " + reason
        self.skipped[label] += 1
        if len(self.examples[label]) < 3:
            self.examples[label].append(hygiene.sanitize_path(base_path or path))

    def _edits(self, path: str, text: str, head_bytes: int) -> _Edits:
        if path in self.before.unknown:
            return None, set(), self.before.unknown[path]
        if not (patch := self.patches.get(path)):
            return None, set(), "missing-text-hunks"
        if path not in self.bare_cr:
            changed, deleted = signals.edits(patch)
            return changed, deleted, None
        prior = self.before.blobs.get(path)
        if head_bytes > hygiene.MAX_FILE_BYTES or (prior and prior[1] > hygiene.MAX_FILE_BYTES):
            return None, set(), "file-too-large"
        before = None
        if prior:
            oid, size = prior
            before = self.reader.read_blobs({oid: size})[oid].decode("utf-8-sig")
        removed: set[int] = set()
        physical, error = hygiene.changed_after_lines(before, text, removed)
        return physical, removed, error

    def _test(self, path: str, tree: ast.Module, edits: _Edits, old: dict[ast.AST, hygiene.Previous]) -> None:
        self.fakes.add(path, self.owners[path], tree)
        changed, removed, error = edits
        if changed is None:
            self.hints.skip(error or "unavailable-source", path)
            return
        hints = hygiene.test_signals(tree, old, changed, removed)
        self.hints.record(path, hints, None)
        for key, lines in hints.lines.items():
            self.offenders[key].append((-hints.counts[key], f"{hygiene.sanitize_path(path)}:{min(lines)}"))

    def _register_class(self, path: str, name: str, bases: Iterable[str], methods: Iterable[str]) -> None:
        # Unqualified references can reach every namesake. Explicit imports must
        # reach only their module, especially when a child reuses its parent's name.
        key = scan.qualified_name(path, name)
        if key != name and "." not in name:
            self.parents[name].add(key)
        self.parents[key].update(bases)
        self.methods[key].update(methods)

    def add_owned(self, path: str, text: str, *, head_bytes: int, local_typing: bool) -> None:
        tree = hygiene.parse_python(text, path)
        items = list(hygiene.definitions(tree))
        history = self.before.histories.pop(path, None)
        test = classify_change_path(path) == "test"
        edits: _Edits = self._edits(path, text, head_bytes) if test else (None, set(), None)
        old = history.match(items, text, added=edits[0], removed=edits[1]) if history else {}
        if test:
            self.tests.add(path)
            self._test(path, tree, edits, old)
        nodes = [n for n, _ in topology.runtime_nodes(tree, local_typing=local_typing)]
        refs = _reference_bounds(nodes)
        definitions = ((node, scan.qualified_name(path, name)) for name, node in items)
        self.flags.observe(path, test, nodes, definitions)
        exports = {name for node in nodes for name in _exports(node)}
        scan.scan_dynamic(nodes, self.dynamic)
        classes, reexports = scan.inheritance(tree, items, path)
        self.reexports.update(reexports)
        self.definitions.update({n.name for n in nodes if isinstance(n, _Definition)})
        for node in nodes:
            if isinstance(node, ast.ClassDef):
                name, bases = classes[node]
                self._register_class(path, name, bases, (n.name for n in node.body if isinstance(n, _Function)))
        for name in refs:
            self.callers[name].add(path)
        calls = {n.func for n in nodes if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                 and isinstance(n.func.value, ast.Call) and hygiene.dotted_name(n.func.value.func) == "super"}
        self._record(path, items, text, _ModuleFacts(refs, exports, calls, old, classes))

    def targets(self, local_typing: bool) -> scan.ScanTargets:
        return scan.ScanTargets(local_typing, frozenset(self.packages),
                                frozenset(s.name for s in self.symbols),
                                frozenset(f["field_name"] for _, f in self.flags.flags),
                                frozenset(self.clones), frozenset(self.clone_shapes),
                                any(s.bases for s in self.symbols))

    def merge(self, delta: scan.FileDelta) -> None:
        if delta.error:
            self.skip_source(delta.path, *delta.error)
            return
        if delta.test:
            self.tests.add(delta.path)
        self.definitions.update(delta.definitions)
        for name in delta.refs:
            self.callers[name].add(delta.path)
        for name, values in delta.dynamic.items():
            self.dynamic[name].update(values)
        self.reexports.update(delta.reexports)
        for name, bases in delta.parents.items():
            self._register_class(delta.path, name, bases, delta.methods[name])
        for setting, values in delta.settings.items():
            self.flags.settings[setting].update(values)
        for kind, counts in delta.flag_refs.items():
            self.flags.refs[kind].update(counts)
        for digest, occurrence in delta.clones:
            self.clones[digest].append(occurrence)

    def _record(self, path: str, items: list[tuple[str, _Definition]], text: str, facts: _ModuleFacts) -> None:
        owner = self.owners[path]
        definitions = []
        bases: dict[str, list[str]] = {}
        for qualname, node in items:
            start, end = node.lineno, node.end_lineno or node.lineno
            location = dict(path=path, qualname=qualname, lineno=start, end_lineno=end, slice_id=owner)
            if isinstance(node, _Function) and (clone := scan.clone(node)):
                digest, count = clone
                self.clone_shapes.add(scan.clone_shape(node))
                self.clones[digest].append(dict(**location, statement_count=count))
            definitions.append((start, end, qualname))
            prior = facts.previous.get(node)
            if isinstance(node, ast.ClassDef):
                bases[qualname] = facts.classes[node].bases
                if path not in self.tests and path not in self.before.unknown:
                    old = self.before.fields[path, prior.start] if prior else set()
                    self.flags.register(path, scan.qualified_name(path, qualname), node, old)
            location["diff_provenance"] = ("unknown_base" if path in self.before.unknown else
                                           "added_in_diff" if prior is None else
                                           "preexisting_base" if prior.exact else "modified_in_diff")
            self._symbol(node, location, bases.get(qualname.rpartition(".")[0], []), facts)
        self.near.add(path, owner, text, definitions)

    def _symbol(self, node: _Definition, location: dict, bases: list[str], facts: _ModuleFacts) -> None:
        target = module_shape.wrapper(node) if isinstance(node, _Function) else None
        candidate = location["path"] not in self.tests and "<locals>" not in location["qualname"]
        if candidate or target:
            self.callers.setdefault(node.name, set())
            reasons = _reasons(node, facts.exports)
            if isinstance(node, _Function) and _override(node, bases, facts.super_calls):
                reasons.add("override")
            local = _outside(facts.refs.get(node.name), node)
            self.symbols.append(_Symbol(location, node.name, local, reasons, target, candidate, bases))

    def _inherited(self, symbol: _Symbol) -> bool:
        pending, seen = list(symbol.bases), set()
        while pending:
            base = scan.resolve_reexport(pending.pop(), self.reexports)
            if base and base not in seen:
                if symbol.name in self.methods.get(base, ()) or symbol.name in _FRAMEWORK_HOOKS.get(base, ()):
                    return True
                seen.add(base)
                pending.extend(self.parents.get(base, ()))
        return False

    def _classify(self, symbol: _Symbol, files: _CallerFiles) -> tuple[dict, list[str]]:
        location = symbol.location.copy()
        owner, path = location["slice_id"], location["path"]
        paths = self.callers[symbol.name]
        exclude = path if not symbol.local and path in paths else None
        count = len(paths) - (exclude is not None)
        test_count = len(files.tests) - (exclude in self.tests)
        external = len(paths) - files.by_slice[owner]
        reasons = symbol.reasons | self.dynamic[symbol.name]
        if self._inherited(symbol):
            reasons.add("override")
        if (count == test_count and location["diff_provenance"] in {"preexisting_base", "modified_in_diff"}
                and symbol.name in self.before.callers):
            location["diff_provenance"] = "orphaned_by_diff"
        if len(files.prod) > files.prod_by_slice[owner]:
            status = "live_external"
        elif count > test_count:
            status = "live_internal"
        elif test_count:
            status = "dynamic_test_only" if reasons else "test_only_callers"
        else:
            status = "dynamic_entrypoint" if reasons else "dead_candidate"
        sample = files.sample(files.prod, exclude, _CALLER_SAMPLE - bool(test_count))
        tests = files.sample(files.tests, exclude, _CALLER_SAMPLE - len(sample))
        result = dict(**location, name=symbol.name, classification=status, caller_count=count,
                      external_caller_count=external, test_caller_count=test_count,
                      callers=sample, test_callers=tests, callers_truncated=count > _CALLER_SAMPLE,
                      dynamic_reasons=sorted(reasons), override_candidate="override" in reasons,
                      generic_name_collision=symbol.name in _GENERIC or self.definitions[symbol.name] > 50)
        return result, files.external.get(owner, files.first)

    def _callers(self) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
        symbols, external, wrappers, warnings = [], [], [], []
        files: dict[str, _CallerFiles] = {}
        for item in self.symbols:
            if item.name not in files:
                files[item.name] = _CallerFiles(self.callers[item.name], self.tests, self.owners)
            symbol, outside = self._classify(item, files[item.name])
            if item.target:
                wrappers.append(dict(**(item.location | {"diff_provenance": symbol["diff_provenance"]}),
                                     generic_name_collision=symbol["generic_name_collision"],
                                     wrapper=symbol["qualname"], target=item.target, caller_count=symbol["caller_count"]))
            if not item.candidate:
                continue
            symbols.append(symbol)
            ref = len(symbols) - 1
            if count := symbol["external_caller_count"]:
                external.append(dict(symbol_index=ref, external_caller_count=count,
                                     caller_files=outside, callers_truncated=count > _CALLER_SAMPLE))
            if symbol["dynamic_reasons"]:
                warnings.append(dict(symbol_index=ref, dynamic_reasons=symbol["dynamic_reasons"]))
        return symbols, external, wrappers, warnings

    def coverage(self, files: int) -> dict:
        head = hygiene.build_coverage(files - len(self.head_skips), self.head_skips, self.non_python)
        head["base"] = hygiene.build_coverage(self.base_paths - len(self.base_skips), self.base_skips, 0)
        if self.base_skips and head["status"] in {"ok", "not-applicable"}:
            head["status"] = "partial" if head["status"] == "ok" else head["base"]["status"]
            head["limitations"].append("base-omissions")
        return head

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
        flags = self.flags.report(lambda target: scan.resolve_reexport(target, self.reexports))
        return dict(coverage=self.coverage(files), test_hygiene=hints,
                    duplicate_test_fakes=self.fakes.duplicates(), new_config_flags=flags,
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


def _owned_source(index: _Index, path: str, blob: bytes | str, local_typing: bool, base: dict | None) -> None:
    if isinstance(blob, bytes):
        try:
            target = (base[path]["new_path"] or path) if base is not None else path
            if b"\r" in blob and b"\r" in blob.replace(b"\r\n", b""):
                index.bare_cr.add(target)
            text = hygiene.normalize_newlines(blob.decode("utf-8-sig"))
            if base is None:
                index.add_owned(path, text, head_bytes=len(blob), local_typing=local_typing)
            else:
                index.before.add(path, target, text, local_typing=local_typing)
                index.before.blobs[target] = (base[path]["before_oid"], len(blob))
            return
        except (SyntaxError, ValueError, RecursionError, OverflowError, MemoryError) as error:
            reason = type(error).__name__
            omission = hygiene.parse_error(error)
    else:
        reason = blob
        omission = "unknown-base" if base is not None else "unavailable-source"
    if base is None:
        index.skip_source(path, reason, omission)
    else:
        index.skip_source(base[path]["new_path"] or path, reason, omission, base_path=path)


def _head(index: _Index, reader: GitMaterials, files: dict[str, str], head: str) -> None:
    local_typing = bool(files) and topology.has_local_typing(reader, head)
    batches = topology.source_batches(reader, files, index.owners)
    owned = len(files.keys() & index.owners.keys())
    remaining = owned
    for batch in batches:
        for path, blob in batch[:remaining]:
            _owned_source(index, path, blob, local_typing, None)
        if remaining < len(batch):
            tail = chain([batch[remaining:]], batches)
            for delta in scan.untouched(tail, index.targets(local_typing), len(files) - owned):
                index.merge(delta)
            break
        remaining -= len(batch)


def _scan_changes(index: _Index, reader: GitMaterials, changes: list[dict], diff_base: str, head: str) -> int:
    before = {}
    for change in changes:
        old, new = change["old_path"], change["new_path"]
        if old and old.endswith(".py"):
            mode = change["before_mode"]
            if mode in _REGULAR_MODES:
                before[old] = change
            else:
                index.skip_source(new or old, f"non-regular mode {mode}", "non-regular", base_path=old)
        elif old and new and new.endswith(".py"):
            index.skip_source(new, "non-Python source", "non-python-base", base_path=old)
    index.base_paths = len(before) + len(index.base_skips)
    local_typing = bool(before) and topology.has_local_typing(reader, diff_base)
    for path, blob in topology.sources(reader, {p: c["before_oid"] for p, c in before.items()}, index.owners):
        _owned_source(index, path, blob, local_typing, before)
    files, irregular, index.non_python = _python_files(reader, head)
    for path, mode in irregular.items():
        index.skip_source(path, f"non-regular mode {mode}", "non-regular")
    _head(index, reader, files, head)
    return len(files) + len(irregular)


def _inline_rust(index: _Index, changes: list[dict]) -> None:
    paths = {p: c["after_oid"] for c in changes if (p := c["new_path"]) and p.endswith(".rs")
             and p not in index.hints.non_python and c["after_mode"] in _REGULAR_MODES}
    if not paths:
        return
    query = "".join(oid + "\n" for oid in paths.values()).encode("ascii")
    raw = index.reader.read("cat-file", "--batch-check=%(objectsize)", input_data=query)
    sizes = {oid: int(size) for oid, size in zip(paths.values(), raw.splitlines(), strict=True) if size.isdigit()}
    probes = [hygiene.Change(path, None, oid) for path, oid in paths.items()]
    selected = hygiene.select_blobs(probes, sizes, index.hints)
    blobs = index.reader.read_blobs({c.after: sizes[c.after] for c in selected})
    for change in selected:
        index.hints.note_rust(change.path, blobs[change.after].decode("utf-8-sig", "replace"))


def _analyze(repo: Path, raw: bytes, patches: dict[str, bytes]) -> dict:
    plan = json.loads(raw)
    changes = plan["changes"]
    owners = {i: g["id"] for g in plan["slices"] for i in g["primary_change_ids"]}
    reader = GitMaterials(repo, max_bytes=16 * _MIB)
    index = _Index({c["new_path"]: owners[c["change_id"]] for c in changes if c["new_path"]}, patches, reader)
    _inline_rust(index, changes)
    changed = sum(any((c[key] or "").endswith(".py") for key in ("old_path", "new_path")) for c in changes)
    files = 0
    if changed:
        files = _scan_changes(index, reader, changes, plan["diff_base"], plan["head"])
        limitations = [f"Skipped {count} Python files ({reason}), examples: {', '.join(index.examples[reason])}"
                       for reason, count in sorted(index.skipped.items())]
    else:
        index.non_python = len(changes)
        limitations = ["No changed Python files in diff; Python-only compaction index skipped repository scan."]
    return dict(schema_version=1, base=plan["base"], head=plan["head"], plan_sha256=hashlib.sha256(raw).hexdigest(),
                language_scope="python-only", changed_python_files=changed, non_python_changed_files=len(changes) - changed,
                limitations=limitations, slice_count=len(plan["slices"]), **index.report(plan, files))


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
