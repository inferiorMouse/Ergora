"""Plan advisory review slices from immutable local Git objects."""

import ast
import heapq
import json
import os
import re
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass
from graphlib import TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path, PurePosixPath

from ergora._paths import DATA_ROOT
from ergora.configuration.validation import validate
from ergora.identity import canonical_json_bytes, canonical_sha256, sha256_bytes
from ergora.storage.assets import publish_directory
from ergora.storage.git import GitMaterials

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


def _identity(reader, selection: ReviewRange):
    base, head, comparison = selection.base, selection.head, selection.comparison
    if not selection.repository_id.strip():
        raise ValueError("Review plan requires a repository identity")
    fmt = reader.read("rev-parse", "--show-object-format").decode("ascii").strip()
    length = {"sha1": 40, "sha256": 64}.get(fmt)
    for oid in (base, head):
        if not length or not re.fullmatch(f"[0-9a-f]{{{length}}}", oid):
            raise ValueError("Review requires full lowercase commit IDs")
        if reader.read("cat-file", "-t", oid).strip() != b"commit":
            raise ValueError("Review requires local commit objects")
    diff_base = base
    if comparison == "merge-base":
        bases = reader.read("merge-base", "--all", base, head).decode("ascii").splitlines()
        if len(bases) != 1:
            raise ValueError("Review requires a unique merge-base")
        diff_base = bases[0]
    elif comparison != "base":
        raise ValueError("Unknown comparison")
    return dict(schema_version=1, repository_id=selection.repository_id, object_format=fmt, base=base,
                diff_base=diff_base, head=head, comparison=comparison, classification_policy=1)


def _test_stem(path):
    stem = path.stem
    return stem.removeprefix("test_").removesuffix("_test")


def _category(path, pure_rename, binary):
    if pure_rename:
        return "rename_only"
    if binary:
        return "binary"
    name = path.name.lower()
    if ("generated" in path.parts or ".generated." in name or name.endswith((".lock", ".min.js", "_pb2.py"))
            or name in {"package-lock.json", "pnpm-lock.yaml", "go.sum", "npm-shrinkwrap.json"}):
        return "generated_or_lock"
    if _test_stem(path) != path.stem or {"test", "tests"} & set(path.parts) or name == "conftest.py":
        return "test"
    if (path.name in _SHARED or "docs" in path.parts or name.startswith(("readme", "license", "dockerfile"))
            or name.endswith((".md", ".rst", ".txt", ".json", ".yaml", ".yml", ".ini", ".toml", ".cfg", ".xml"))
            or name in {"makefile", ".gitignore", ".gitattributes"}):
        return "docs_config"
    return "prod_code"


def _inventory(reader, identity, limitations):
    # One diff queue keeps rename choices and patch order identical for all three formats.
    raw = reader.read("--attr-source=" + identity["head"], "-c", "core.quotePath=true",
                      "diff", "--raw", "--numstat", "-z", "-M50%", "-l2000", "--no-abbrev", "--full-index",
                      "--patch", "--binary", "--no-ext-diff", "--no-textconv", "--no-color", "--no-relative",
                      "--src-prefix=a/", "--dst-prefix=b/", "--submodule=short", "--ignore-submodules=none",
                      "--diff-algorithm=myers", "--no-indent-heuristic", "--unified=3", "--inter-hunk-context=0",
                      "-O", os.devnull, identity["diff_base"], identity["head"], "--", reject_stderr=True)
    if not raw:
        return {}, {}
    records, _, patch = raw.partition(b"\0\0")
    return _patches(_records(records), patch, limitations)


def _records(records):
    fields = iter(records.split(b"\0"))
    metadata = []
    for field in fields:
        if not field.startswith(b":"):
            stats = field
            break
        before, after, old, new, status = field[1:].decode("ascii").split()
        first = next(fields)
        last = next(fields) if status.startswith("R") else first
        metadata.append((before, after, old, new, status[0], first, last))
        if len(metadata) > 20000:
            raise ValueError("Review plan exceeds 20000 changes")
    else:
        raise ValueError("Missing Git numstat inventory")
    for i, (before, after, old, new, status, first, last) in enumerate(metadata):
        added, deleted, name = (next(fields) if i else stats).split(b"\t", 2)
        paths = (name, name) if name else (next(fields), next(fields))
        if paths != (first, last):
            raise ValueError("Git raw and numstat paths disagree")
        yield before, after, old, new, status, first, last, added, deleted
    if next(fields, None) is not None:
        raise ValueError("Unexpected trailing Git numstat records")


def _patches(records, patch, limitations):
    starts = [m.start() for m in re.finditer(rb"(?m)^diff --git ", patch)] + [len(patch)]
    changes, patches = {}, {}
    cursor = 0
    for before, after, old, new, status, first, last, added, deleted in records:
        # Type changes have separate deletion and creation sections.
        end = cursor + (2 if status == "T" else 1)
        if end >= len(starts):
            raise ValueError("Missing Git patch section")
        part = patch[starts[cursor]:starts[end]]
        cursor = end
        path = last.decode("utf-8")
        if path in changes:
            raise ValueError("Duplicate Git change")
        binary = added == b"-"
        pure = status == "R" and before == after and old == new
        for condition, reason in ((binary, "binary"), ("160000" in (before, after), "submodule"),
                                  ("120000" in (before, after), "symlink"), (old == new and before != after, "mode-only")):
            if condition:
                limitations.append(f"{path}: {reason}")
        changes[path] = dict(old_path=None if status == "A" else first.decode("utf-8"),
                             new_path=None if status == "D" else path, status=status,
                             category=_category(PurePosixPath(path), pure, binary),
                             before_oid=None if status == "A" else old, after_oid=None if status == "D" else new,
                             before_mode=before, after_mode=after, added=None if binary else int(added),
                             deleted=None if binary else int(deleted), patch_bytes=len(part))
        patches[path] = part
    if cursor != len(starts) - 1 or starts[0]:
        raise ValueError("Git inventory and patch coverage differ")
    for i, path in enumerate(sorted(changes), 1):
        changes[path]["change_id"] = f"c{i:05d}"
    return changes, patches


def _python_blobs(reader, changes, limitations):
    selected = {p: c["after_oid"] for p, c in sorted(changes.items())
                if p.endswith(".py") and c["after_mode"] in {"100644", "100755"} and c["category"] != "binary"}
    if not selected:
        return
    query = "".join(oid + "\n" for oid in selected.values()).encode("ascii")
    sizes = reader.read("cat-file", "--batch-check=%(objectsize)", input_data=query).splitlines()
    eligible = {}
    remaining = 32 * 1024 * 1024
    for path, size in zip(selected, sizes, strict=True):
        if int(size) > min(_AST_BYTES, remaining):
            limitations.append(f"{path}: AST byte limit")
        else:
            eligible[path] = selected[path]
            remaining -= int(size)
    query = "".join(oid + "\n" for oid in eligible.values()).encode("ascii")
    blobs = reader.read("cat-file", "--batch", input_data=query)
    pos = 0
    for path, oid in eligible.items():
        end = blobs.index(b"\n", pos)
        actual, kind, size = blobs[pos:end].decode("ascii").split()
        if actual != oid or kind != "blob":
            raise ValueError("Git source identity mismatch")
        pos = end + 2 + int(size)
        yield path, blobs[end + 1:pos - 1]


def _module(path):
    parts = PurePosixPath(path).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _imports(tree, path):
    package = _module(path) if path.endswith("/__init__.py") else _module(path).rpartition(".")[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, ""
        elif isinstance(node, ast.ImportFrom):
            source = "." * node.level + (node.module or "")
            try:
                module = resolve_name(source, package)
            except ImportError:
                yield source, ""
                continue
            for alias in node.names:
                yield module, alias.name


def _declarations(tree, path):
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            signature = f"{node.name}({ast.unparse(node.args)})"
            if node.returns:
                signature += " -> " + ast.unparse(node.returns)
        elif isinstance(node, ast.ClassDef):
            signature = f"{node.name}({', '.join(map(ast.unparse, node.bases))})"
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


def _shared_config(path, changes):
    file = PurePosixPath(path)
    if file.name not in _SHARED:
        for parent in file.parents:
            for config in sorted(_SHARED):
                target = str(parent / config)
                if target in changes:
                    yield target


def _dependencies(reader, changes, limitations):
    deps = {path: set() for path in changes}
    names = defaultdict(set)
    modules, declarations, unresolved, edges = [], [], [], []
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
            tree = ast.parse(blob.decode("utf-8-sig"))
            declarations.extend(_declarations(tree, path))
        except (ValueError, SyntaxError, RecursionError, MemoryError):
            limitations.append(f"{path}: unsupported Python syntax or encoding")
            continue
        for name, member in sorted(set(_imports(tree, path))):
            targets = names.get(f"{name}.{member}") or names.get(name)
            if not targets or len(targets) != 1:
                unresolved.append(dict(source=path, module=name, member=member,
                                       reason="ambiguous" if targets else "outside changed modules"))
            else:
                target = next(iter(targets))
                if target != path and target not in deps[path]:
                    deps[path].add(target)
                    edges.append(dict(source=path, target=target, kind="import"))
    return deps, edges, unresolved, modules, declarations


def _finish_order(deps):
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


def _components(deps):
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
    return groups, graph


def _totals(items):
    counts = Counter(files=0, loc=0, diff_bytes=0)
    for item in items:
        counts.update(files=1, loc=(item["added"] or 0) + (item["deleted"] or 0), diff_bytes=item["patch_bytes"])
    return counts


def _exceeded(totals, limits):
    return [f"max_{key}" for key in ("files", "loc", "diff_bytes") if totals[key] > limits[f"max_{key}"]]


def _preferred(queues, keys, done):
    # Entries in multiple affinity queues are removed lazily once assigned.
    candidates = []
    for key in keys:
        queue = queues[key]
        while queue and queue[0] in done:
            heapq.heappop(queue)
        if queue:
            candidates.append(queue[0])
    return min(candidates, default=None)


def _pack(changes, deps, limits):
    groups, graph = _components(deps)
    sorter = TopologicalSorter(graph)
    sorter.prepare()
    queues, done = defaultdict(list), set()
    current, dirs, pairs, totals = [], set(), set(), Counter()
    affinity = {}
    for path in changes:
        file = PurePosixPath(path)
        stem = _test_stem(file)
        affinity[path] = (str(file.parent), stem, stem != file.stem)

    while sorter.is_active():
        for key in sorter.get_ready():
            heapq.heappush(queues[None], key)
            for path in groups[key]:
                directory, stem, test = affinity[path]
                heapq.heappush(queues[directory], key)
                heapq.heappush(queues[stem, test], key)
        key = (_preferred(queues, pairs, done) or _preferred(queues, dirs, done)
               or _preferred(queues, [None], done))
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


def _slices(changes, patches, deps, limits, output):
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


def plan(repository: Path, selection: ReviewRange, *, destination: Path,
         emit_slices: bool = False, **options: int) -> dict:
    """Publish plan metadata and optional exact patches together, without replacing prior output."""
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
    digest = canonical_sha256({**identity, "changes": records})
    deps, edges, unresolved, modules, declarations = _dependencies(reader, changes, limitations)
    binding = {**identity, "inventory_sha256": digest}
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        stage = Path(tmp) / "plan"
        stage.mkdir()
        slices = _slices(changes, patches, deps, limits, stage / "slices" if emit_slices else None)
        limitations.extend(f"{group['id']}: patch exceeds inline evidence limits or is not NUL-free UTF-8"
                           for group in slices if not group["evidence_attachable"])
        categories = {key: dict(_totals(c for c in records if c["category"] == key)) for key in _CATEGORIES}
        result = dict(**binding, limits=limits, changes=records, slices=slices, totals_by_category=categories,
                      interface_edges=edges, unresolved_edges=unresolved, unassigned_changes=[],
                      duplicate_primary_changes=[], limitations=limitations)
        validate(result, json.loads((DATA_ROOT / "schemas/review-plan.json").read_bytes()), "Review plan")
        paths = sorted({c[key] for c in records for key in ("old_path", "new_path") if c[key]})
        index = dict(**binding, changed_paths=paths, modules=modules, declarations=declarations, limitations=limitations)
        (stage / "plan.json").write_bytes(canonical_json_bytes(result))
        (stage / "interface_index.json").write_bytes(canonical_json_bytes(index))
        if emit_slices:
            for group in slices:
                (stage / "slices" / f"{group['id']}.json").write_bytes(canonical_json_bytes({**binding, **group}))
        publish_directory(stage, destination)
    return dict(**binding, changes=len(records), slices=len(slices))
