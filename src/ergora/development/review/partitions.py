"""Plan advisory review slices from immutable local Git objects."""

import ast
import heapq
import json
import os
import re
import tempfile
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from graphlib import TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path, PurePosixPath

from ergora._paths import DATA_ROOT
from ergora.configuration.validation import validate
from ergora.development.review import hygiene
from ergora.development.review.packets import resolve_commits
from ergora.identity import canonical_json_bytes, canonical_sha256, sha256_bytes
from ergora.storage.assets import publish_directory
from ergora.storage.git import GitChange, GitMaterials, classify_change_path, parse_diff

DEFAULT_LIMITS = {"target_loc": 1500, "max_loc": 2500, "max_diff_bytes": 150000, "max_files": 20}
_SHARED = {"pyproject.toml", "setup.cfg", "package.json", "tsconfig.json", "Cargo.toml", "go.mod",
           "pytest.ini", "conftest.py", "requirements.txt", "AGENTS.md"}
_CATEGORIES = ("prod_code", "test", "docs_config", "generated_or_lock", "binary", "rename_only")
_AST_BYTES = 256 * 1024


@dataclass(frozen=True)
class ReviewRange:
    repository_id: str
    base: str
    head: str
    comparison: str = "merge-base"


def _identity(reader: GitMaterials, selection: ReviewRange) -> dict:
    base, head = resolve_commits(reader, selection.base, selection.head)
    comparison = selection.comparison
    if not selection.repository_id.strip():
        raise ValueError("Review plan requires a repository identity")
    fmt, diff_base = reader.resolve_commit_range(base, head, comparison)
    return dict(schema_version=1, repository_id=selection.repository_id, object_format=fmt, base=base,
                diff_base=diff_base, head=head, comparison=comparison, classification_policy=1)


def _test_stem(path: PurePosixPath) -> str:
    stem = path.stem
    return stem.removeprefix("test_").removesuffix("_test")


def _inventory(reader: GitMaterials, identity: dict, limitations: list[str]) -> tuple[dict, dict[str, bytes]]:
    # One diff queue keeps rename choices and patch order identical for all three formats.
    raw = reader.read("--attr-source=" + identity["head"], "-c", "core.quotePath=true",
                      "diff", "--raw", "--numstat", "-z", "-M50%", "--no-abbrev", "--full-index",
                      "--patch", "--binary", "--no-ext-diff", "--no-textconv", "--no-color", "--no-relative",
                      "--src-prefix=a/", "--dst-prefix=b/", "--submodule=short", "--ignore-submodules=none",
                      "--diff-algorithm=myers", "--no-indent-heuristic", "--unified=3", "--inter-hunk-context=0",
                      "-O", os.devnull, identity["diff_base"], identity["head"], "--", diff_limitations=limitations)
    records, _, patch = parse_diff(raw)
    if len(records) > 20000:
        raise ValueError("Review plan exceeds 20000 changes")
    return _patches(records, patch, limitations)


def _patches(records: list[GitChange], patch: bytes, limitations: list[str]) -> tuple[dict, dict[str, bytes]]:
    starts = [m.start() for m in re.finditer(rb"(?m)^diff --git ", patch)] + [len(patch)]
    changes, patches = {}, {}
    cursor = 0
    for record in records:
        before, after, status = record.before, record.after, record.status
        # Type changes have separate deletion and creation sections.
        end = cursor + (2 if status == "T" else 1)
        if end >= len(starts):
            raise ValueError("Missing Git patch section")
        part = patch[starts[cursor]:starts[end]]
        cursor = end
        path = record.last.decode("utf-8")
        if path in changes:
            raise ValueError("Duplicate Git change")
        for condition, reason in ((record.added is None, "binary"), ("160000" in (before, after), "submodule"),
                                  ("120000" in (before, after), "symlink"), (record.old == record.new and before != after, "mode-only")):
            if condition:
                limitations.append(f"{path}: {reason}")
        changes[path] = dict(old_path=None if status == "A" else record.first.decode("utf-8"),
                             new_path=None if status == "D" else path, status=status,
                             category=record.category,
                             before_oid=None if status == "A" else record.old, after_oid=None if status == "D" else record.new,
                             before_mode=before, after_mode=after, added=record.added,
                             deleted=record.deleted, patch_bytes=len(part))
        patches[path] = part
    if cursor != len(starts) - 1 or starts[0]:
        raise ValueError("Git inventory and patch coverage differ")
    for i, path in enumerate(sorted(changes), 1):
        changes[path]["change_id"] = f"c{i:05d}"
    return changes, patches


def _python_blobs(reader: GitMaterials, changes: dict, limitations: list[str]) -> Iterator[tuple[str, bytes]]:
    selected = {p: c["after_oid"] for p, c in sorted(changes.items())
                if p.endswith(".py") and c["after_mode"] in {"100644", "100755"} and c["category"] != "binary"}
    if not selected:
        return
    query = "".join(oid + "\n" for oid in selected.values()).encode("ascii")
    sizes = reader.read("cat-file", "--batch-check=%(objectsize)", input_data=query).splitlines()
    eligible = {}
    paths = {}
    remaining = 32 * 1024 * 1024
    for path, size in zip(selected, sizes, strict=True):
        if int(size) > min(_AST_BYTES, remaining):
            limitations.append(f"{path}: AST byte limit")
        else:
            paths[path] = selected[path]
            eligible[selected[path]] = int(size)
            remaining -= int(size)
    blobs = reader.read_blobs(eligible)
    for path, oid in paths.items():
        yield path, blobs[oid]


def _module(path: str) -> str:
    parts = PurePosixPath(path).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _runtime_prefix(test: ast.expr) -> list[ast.expr] | None:
    terms = test.values if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And) else [test]
    for index, term in enumerate(terms):
        match term:
            case ast.Name(id="TYPE_CHECKING") | ast.Attribute(value=ast.Name(id="typing"), attr="TYPE_CHECKING"):
                return terms[:index]
    return None


def runtime_nodes(tree: ast.AST) -> Iterator[tuple[ast.AST, bool]]:
    """Share runtime reachability and function nesting across import and caller scans."""
    stack = [(tree, False)]
    while stack:
        node, lazy = stack.pop()
        yield node, lazy
        if isinstance(node, ast.If) and (prefix := _runtime_prefix(node.test)) is not None:
            children = iter([*prefix, *node.orelse])
        else:
            children = ast.iter_child_nodes(node)
        nested = lazy or isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        stack.extend((child, nested) for child in children)


def _imports(tree: ast.Module, path: str) -> Iterator[tuple[str, str, str]]:
    package = _module(path) if path.endswith("/__init__.py") else _module(path).rpartition(".")[0]
    for node, lazy in runtime_nodes(tree):
        scope = "lazy" if lazy else "top_level"
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, "", scope
        elif isinstance(node, ast.ImportFrom):
            source = "." * node.level + (node.module or "")
            try:
                module = resolve_name(source, package)
            except ImportError:
                yield source, "", scope
                continue
            for alias in node.names:
                yield module, alias.name, scope


def _signature_part(node: ast.AST) -> str:
    if any(isinstance(n, ast.Constant) and hygiene.large_integer(n.value) for n in ast.walk(node)):
        return "<omitted: large integer>"
    return ast.unparse(node)


def _declarations(tree: ast.Module, path: str) -> Iterator[dict]:
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            signature = f"{node.name}({_signature_part(node.args)})"
            if node.returns:
                signature += " -> " + _signature_part(node.returns)
        elif isinstance(node, ast.ClassDef):
            signature = f"{node.name}({', '.join(map(_signature_part, node.bases))})"
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and not target.id.startswith("_"):
                    yield dict(path=path, name=target.id, kind="variable", signature=target.id)
            continue
        else:
            continue
        if not node.name.startswith("_"):
            yield dict(path=path, name=node.name, kind=type(node).__name__, signature=signature)


def _shared_config(path: str, changes: dict) -> Iterator[str]:
    file = PurePosixPath(path)
    if file.name not in _SHARED:
        for parent in file.parents:
            for config in sorted(_SHARED):
                target = str(parent / config)
                if target in changes:
                    yield target


@dataclass(frozen=True)
class _Dependencies:
    graph: dict[str, set[str]]
    edges: list[dict]
    unresolved: list[dict]
    modules: list[dict]
    declarations: list[dict]


def _dependencies(reader: GitMaterials, changes: dict, limitations: list[str]) -> _Dependencies:
    deps = {path: set() for path in changes}
    names = defaultdict(set)
    modules, declarations, edges = [], [], []
    unresolved = {}
    for path in sorted(changes):
        if path.endswith(".py") and changes[path]["new_path"]:
            name = _module(path)
            names[name].add(path)
            names[name.removeprefix("src.")].add(path)
            modules.append(dict(path=path, name=name))
        for target in _shared_config(path, changes):
            deps[path].add(target)
            edges.append(dict(source=path, target=target, kind="shared_config"))
    for path, blob in _python_blobs(reader, changes, limitations):
        try:
            tree = hygiene.parse_python(blob.decode("utf-8-sig"), path)
            declared = list(_declarations(tree, path))
        except (ValueError, SyntaxError, RecursionError, OverflowError, MemoryError):
            limitations.append(f"{path}: unsupported Python syntax or encoding")
            continue
        declarations.extend(declared)
        imports: set[tuple[str, str]] = set()
        for name, member, scope in sorted(set(_imports(tree, path))):
            targets = names.get(f"{name}.{member}") or names.get(name)
            if not targets or len(targets) != 1:
                unresolved[path, name, member] = dict(source=path, module=name, member=member,
                                                      reason="ambiguous" if targets else "outside changed modules")
            else:
                target = next(iter(targets))
                if target != path:
                    imports.add((target, scope))
        for target, scope in sorted(imports):
            deps[path].add(target)
            edges.append(dict(source=path, target=target, kind="import", scope=scope))
    return _Dependencies(deps, edges, list(unresolved.values()), modules, declarations)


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


def _components(deps: dict[str, set[str]]) -> tuple[dict[str, list[str]], TopologicalSorter[str]]:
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


def _totals(items: Iterable[dict]) -> Counter[str]:
    counts = Counter(files=0, loc=0, diff_bytes=0)
    for item in items:
        counts.update(files=1, loc=(item["added"] or 0) + (item["deleted"] or 0), diff_bytes=item["patch_bytes"])
    return counts


def _exceeded(totals: Counter[str], limits: dict[str, int]) -> list[str]:
    return [f"max_{key}" for key in ("files", "loc", "diff_bytes") if totals[key] > limits[f"max_{key}"]]


def _preferred(queues: dict, keys: Iterable, done: set[str]) -> str | None:
    # Entries in multiple affinity queues are removed lazily once assigned.
    candidates = []
    for key in keys:
        queue = queues[key]
        while queue and queue[0] in done:
            heapq.heappop(queue)
        if queue:
            candidates.append(queue[0])
    return min(candidates, default=None)


def _affinity(file: PurePosixPath) -> tuple[str, str, bool]:
    stem = _test_stem(file)
    return str(file.parent), stem, stem != file.stem


def _pack(changes: dict, deps: dict[str, set[str]], limits: dict[str, int]) -> Iterator[list[str]]:
    groups, sorter = _components(deps)
    sorter.prepare()
    queues, done = defaultdict(list), set()
    current, dirs, pairs, totals = [], set(), set(), Counter()
    affinity = {path: _affinity(PurePosixPath(path)) for path in changes}

    while sorter.is_active():
        for key in sorter.get_ready():
            heapq.heappush(queues[None], key)
            for path in groups[key]:
                directory, stem, test = affinity[path]
                heapq.heappush(queues[directory], key)
                heapq.heappush(queues[stem, test], key)
        key = (_preferred(queues, pairs, done) or _preferred(queues, dirs, done)
               or _preferred(queues, [None], done))
        if key is None:
            raise ValueError("No ready change group in dependency graph")
        group = groups[key]
        size = _totals(changes[p] for p in group)
        if current and (totals["loc"] >= limits["target_loc"] or _exceeded(totals + size, limits)):
            yield sorted(current)
            current, dirs, pairs, totals = [], set(), set(), Counter()
            continue
        current.extend(group)
        totals.update(size)
        for path in group:
            directory, stem, test = affinity[path]
            dirs.add(directory)
            pairs.add((stem, not test))
        done.add(key)
        sorter.done(key)
    if current:
        yield sorted(current)


def _slices(changes: dict, patches: dict[str, bytes], deps: dict[str, set[str]], limits: dict[str, int],
            output: Path | None) -> list[dict]:
    owners, slices = {}, []
    if output:
        output.mkdir()
    for i, paths in enumerate(_pack(changes, deps, limits), 1):
        label = f"s{i:04d}"
        context = sorted({target for p in paths for target in deps[p]} - set(paths))
        patch = b"".join(patches[p] for p in paths)
        totals = _totals(changes[p] for p in paths)
        exceeded = _exceeded(totals, limits)
        attachable = len(patch) <= 4 * 1024 * 1024 and b"\0" not in patch
        try:
            patch.decode("utf-8")
        except UnicodeDecodeError:
            attachable = False
        slices.append(dict(id=label, primary_change_ids=[changes[p]["change_id"] for p in paths],
                           context_paths=context, depends_on=sorted({owners[p] for p in context}),
                           totals=dict(totals), oversize_indivisible=bool(exceeded), exceeded_limits=exceeded,
                           patch_sha256=sha256_bytes(patch), evidence_attachable=attachable))
        owners.update(dict.fromkeys(paths, label))
        if output:
            (output / f"{label}.patch").write_bytes(patch)
    primary = Counter(cid for group in slices for cid in group["primary_change_ids"])
    if primary != Counter(item["change_id"] for item in changes.values()):
        raise ValueError("Review plan requires exactly one primary slice per change")
    return slices


def _cycle_edges(slices: list[dict], changes: dict, edges: list[dict]) -> None:
    oversized = {cid: group for group in slices if group["oversize_indivisible"]
                 and group["totals"]["files"] > 1 for cid in group["primary_change_ids"]}
    for edge in sorted(edges, key=lambda e: (e["source"], e["target"], e.get("scope", ""))):
        source, target = edge["source"], edge["target"]
        group = oversized.get(changes[source]["change_id"])
        if group and group is oversized.get(changes[target]["change_id"]) and edge["kind"] == "import":
            cycle = group.setdefault("cycle_edges", [])
            if len(cycle) < 100:
                cycle.append({"from": source, "to": target, "kind": edge["scope"]})


def _write_plan(stage: Path, binding: dict, result: dict, deps: _Dependencies, emit_slices: bool) -> None:
    validate(result, json.loads((DATA_ROOT / "schemas/review-plan.json").read_bytes()), "Review plan")
    paths = sorted({c[key] for c in result["changes"] for key in ("old_path", "new_path") if c[key]})
    index = dict(**binding, changed_paths=paths, modules=deps.modules, declarations=deps.declarations,
                 limitations=result["limitations"])
    (stage / "plan.json").write_bytes(canonical_json_bytes(result))
    (stage / "interface_index.json").write_bytes(canonical_json_bytes(index))
    if emit_slices:
        for group in result["slices"]:
            (stage / "slices" / f"{group['id']}.json").write_bytes(canonical_json_bytes({**binding, **group}))


def plan(repository: Path, selection: ReviewRange, *, destination: Path,
         emit_slices: bool = False, **options: int) -> dict:
    """Publish plan metadata and optional exact patches together, without replacing prior output."""
    receipt, _ = plan_with_test_patches(repository, selection, destination=destination, emit_slices=emit_slices, **options)
    return receipt


def plan_with_test_patches(repository: Path, selection: ReviewRange, *, destination: Path,
                           emit_slices: bool, **options: int) -> tuple[dict, dict[str, bytes]]:
    """Return the receipt and text test patches from the same published inventory."""
    limits = DEFAULT_LIMITS | options
    if (limits.keys() != DEFAULT_LIMITS.keys() or any(type(v) is not int or v <= 0 for v in limits.values())
            or limits["target_loc"] > limits["max_loc"]):
        raise ValueError("Require positive integer limits and target_loc <= max_loc")
    destination = destination.expanduser().absolute()
    if destination.exists() or destination.is_symlink():
        raise ValueError("Review plan directory already exists")
    reader = GitMaterials(repository.expanduser().absolute(), max_bytes=128 * 1024 * 1024)
    identity = _identity(reader, selection)
    limitations = ["Static analysis covers changed Python head modules and selected ancestor configuration only.",
                   "Verify each proposed slice independently before stacking."]
    changes, patches = _inventory(reader, identity, limitations)
    records = [changes[p] for p in sorted(changes)]
    binding = {**identity, "inventory_sha256": canonical_sha256({**identity, "changes": records})}
    deps = _dependencies(reader, changes, limitations)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        stage = Path(tmp) / "plan"
        stage.mkdir()
        slices = _slices(changes, patches, deps.graph, limits, stage / "slices" if emit_slices else None)
        _cycle_edges(slices, changes, deps.edges)
        limitations.extend(f"{group['id']}: patch exceeds inline evidence limits or is not NUL-free UTF-8"
                           for group in slices if not group["evidence_attachable"])
        categories = {key: dict(_totals(c for c in records if c["category"] == key)) for key in _CATEGORIES}
        result = dict(**binding, limits=limits, changes=records, slices=slices, totals_by_category=categories,
                      interface_edges=deps.edges, unresolved_edges=deps.unresolved, unassigned_changes=[],
                      duplicate_primary_changes=[], limitations=limitations)
        _write_plan(stage, binding, result, deps, emit_slices)
        publish_directory(stage, destination)
    tests = {p: patches[p] for p, change in changes.items() if p.endswith(".py") and change["new_path"]
             and change["category"] != "binary" and classify_change_path(p) == "test"}
    return dict(**binding, changes=len(records), slices=len(slices)), tests
