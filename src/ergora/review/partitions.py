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
from pathlib import Path, PurePosixPath

from ergora._paths import DATA_ROOT
from ergora.configuration.validation import validate
from ergora.identity import canonical_json_bytes, canonical_sha256, sha256_bytes
from ergora.review import hygiene, packets, preflight, topology
from ergora.storage.assets import parse_json, publish_directory, read_regular_bytes
from ergora.storage.git import GitChange, GitMaterials, classify_change_path, parse_diff, resolve_numstat

DEFAULT_LIMITS = {"target_loc": 1500, "max_loc": 2500, "max_diff_bytes": 150000, "max_files": 20}
_SHARED = {"pyproject.toml", "setup.cfg", "package.json", "tsconfig.json", "Cargo.toml", "go.mod",
           "pytest.ini", "conftest.py", "requirements.txt", "AGENTS.md"}
_CATEGORIES = ("prod_code", "test", "docs_config", "generated_or_lock", "binary", "rename_only")
_AST_BYTES = 256 * 1024
_PLAN_BYTES = 128 * 1024 * 1024
_SCHEMA = json.loads((DATA_ROOT / "schemas/review-plan.json").read_bytes())
_IDENTITY = ("schema_version", "repository_id", "object_format", "base", "diff_base", "head", "comparison", "classification_policy")


@dataclass(frozen=True)
class ReviewRange:
    repository_id: str
    base: str
    head: str
    comparison: str = "merge-base"


def _identity(reader: GitMaterials, selection: ReviewRange) -> dict:
    base, head = packets.resolve_commits(reader, selection.base, selection.head)
    comparison = selection.comparison
    if not selection.repository_id.strip():
        raise ValueError("Review plan requires a repository identity")
    fmt, diff_base = reader.resolve_commit_range(base, head, comparison)
    return dict(schema_version=1, repository_id=selection.repository_id, object_format=fmt, base=base,
                diff_base=diff_base, head=head, comparison=comparison, classification_policy=1)


def _test_stem(path: PurePosixPath) -> str:
    stem = path.stem
    if path.suffix == ".rs":
        stem = stem.removesuffix("_tests")
    return stem.removeprefix("test_").removesuffix("_test")


def _inventory(reader: GitMaterials, identity: dict, limitations: list[str], *, text: bool = False) -> tuple[dict, dict[str, bytes]]:
    # One diff queue keeps rename choices and patch order identical for all three formats.
    raw = reader.read("--attr-source=" + identity["head"], "-c", "core.quotePath=true",
                      "diff", "--raw", "--numstat", "-z", "-M50%", "--no-abbrev", "--full-index",
                      "--patch", "--text" if text else "--binary", "--no-ext-diff", "--no-textconv", "--no-color", "--no-relative",
                      "--src-prefix=a/", "--dst-prefix=b/", "--submodule=short", "--ignore-submodules=none",
                      "--diff-algorithm=myers", "--no-indent-heuristic", "--unified=3", "--inter-hunk-context=0",
                      "-O", os.devnull, identity["diff_base"], identity["head"], "--", diff_limitations=limitations)
    records, _, patch = parse_diff(raw)
    if len(records) > 20000:
        raise ValueError("Review plan exceeds 20000 changes")
    return _patches(resolve_numstat(records, reader.read), patch, limitations)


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
        path = topology.git_path(record.last)
        if path in changes:
            raise ValueError("Duplicate Git change")
        for condition, reason in ((record.added is None, "binary"), ("160000" in (before, after), "submodule"),
                                  ("120000" in (before, after), "symlink"), (record.old == record.new and before != after, "mode-only")):
            if condition:
                limitations.append(f"{path}: {reason}")
        changes[path] = dict(old_path=None if status == "A" else topology.git_path(record.first),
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


def _python_blobs(reader: GitMaterials, changes: dict, skipped: dict[str, str], *, before: bool = False) -> Iterator[tuple[str, bytes]]:
    selected = {}
    side, key = ("before", "old_path") if before else ("after", "new_path")
    for change in sorted(changes.values(), key=lambda row: topology.git_path_bytes(row[key] or "")):
        path = change[key]
        if not path or not path.endswith(".py") or path in skipped:
            continue
        if change[side + "_mode"] not in {"100644", "100755"}:
            skipped[path] = "non-regular"
        elif change["category"] == "binary":
            skipped[path] = "binary"
        else:
            selected[path] = change[side + "_oid"]
    if not selected:
        return
    query = "".join(oid + "\n" for oid in selected.values()).encode("ascii")
    sizes = reader.read("cat-file", "--batch-check=%(objectsize)", input_data=query).splitlines()
    eligible = {}
    paths = {}
    remaining = 32 * 1024 * 1024
    for path, size in zip(selected, sizes, strict=True):
        if size == selected[path].encode("ascii") + b" missing":
            skipped[path] = "missing-blob"
        elif int(size) > min(_AST_BYTES, remaining):
            skipped[path] = "AST byte limit"
        else:
            paths[path] = selected[path]
            eligible[selected[path]] = int(size)
            remaining -= int(size)
    blobs = reader.read_blobs(eligible)
    for path, oid in paths.items():
        yield path, blobs[oid]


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


def _api_changes(reader: GitMaterials, changes: dict, declarations: list[dict], skipped: dict[str, str]) -> list[dict]:
    """Compare public signatures at diff_base and head. Never infer removals from failed parses."""
    before = []
    for path, blob in _python_blobs(reader, changes, skipped, before=True):
        try:
            tree = hygiene.parse_python(blob.decode("utf-8-sig"), path)
            before.extend(list(_declarations(tree, path)))
        except (ValueError, SyntaxError, RecursionError, OverflowError, MemoryError) as error:
            skipped[path] = hygiene.parse_error(error)
    old, new = (Counter(tuple(row.items()) for row in rows if row["path"] not in skipped)
                for rows in (before, declarations))
    return [dict(row, change=action) for action, delta in (("removed", old - new), ("added", new - old))
            for row in delta.elements()]


@dataclass(frozen=True)
class _Dependencies:
    graph: dict[str, set[str]]
    edges: list[dict]
    unresolved: list[dict]
    modules: list[dict]
    declarations: list[dict]
    coverage: dict
    api_changes: list[dict]
    api_skipped: dict


def _dependencies(reader: GitMaterials, changes: dict, limitations: list[str], head: str) -> _Dependencies:
    deps = {path: set() for path in changes}
    names = topology.module_index(path for path in changes if path.endswith(".py") and changes[path]["new_path"])
    local_typing = bool(names) and topology.has_local_typing(reader, head)
    modules, declarations, edges = [], [], []
    unresolved = {}
    for path in sorted(changes):
        if path.endswith(".py") and changes[path]["new_path"]:
            modules.append(dict(path=path, name=topology.module_name(path)))
        for target in _shared_config(path, changes):
            deps[path].add(target)
            edges.append(dict(source=path, target=target, kind="shared_config"))
    skipped: dict[str, str] = {}
    for path, blob in _python_blobs(reader, changes, skipped):
        try:
            tree = hygiene.parse_python(blob.decode("utf-8-sig"), path)
            declared = list(_declarations(tree, path))
        except (ValueError, SyntaxError, RecursionError, OverflowError, MemoryError) as error:
            skipped[path] = hygiene.parse_error(error)
            continue
        declarations.extend(declared)
        imports: set[tuple[str, str]] = set()
        items = topology.extract_imports(tree, path, local_typing=local_typing)
        for name, member, scope in sorted({(i.module, i.member, i.scope) for i in items if i.scope != "type_checking"}):
            targets = topology.import_targets(names, name, member)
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
    unsupported = sum(bool(c["new_path"]) and not p.endswith(".py") for p, c in changes.items())
    coverage = hygiene.build_coverage(len(modules) - len(skipped), skipped, unsupported)
    limitations.extend(f"{hygiene.sanitize_path(path)}: {reason}" for path, reason in sorted(skipped.items()))
    api_changes = _api_changes(reader, changes, declarations, skipped)
    return _Dependencies(deps, edges, list(unresolved.values()), modules, declarations, coverage, api_changes, skipped)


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
    groups, sorter = topology.strongly_connected_components(deps)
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


def _slice_record(binding: dict, result: dict, digest: str, group: dict) -> dict:
    return {**binding, **group, "plan_sha256": digest, "preflight": result["preflight"]}


def _binding(identity: dict, records: list[dict]) -> dict:
    return {**identity, "inventory_sha256": canonical_sha256({**identity, "changes": records})}


def _build(reader: GitMaterials, selection: ReviewRange, limits: dict,
           output: Path | None = None) -> tuple[dict, bytes, dict[str, bytes]]:
    if (limits.keys() != DEFAULT_LIMITS.keys() or any(type(v) is not int or v <= 0 for v in limits.values())
            or limits["target_loc"] > limits["max_loc"]):
        raise ValueError("Require positive integer limits and target_loc <= max_loc")
    identity = _identity(reader, selection)
    limitations = ["Static analysis covers changed Python modules and selected ancestor configuration only.",
                   "Verify each proposed slice independently before stacking."]
    changes, patches = _inventory(reader, identity, limitations)
    records = [changes[p] for p in sorted(changes)]
    binding = _binding(identity, records)
    deps = _dependencies(reader, changes, limitations, identity["head"])
    slices = _slices(changes, patches, deps.graph, limits, output)
    _cycle_edges(slices, changes, deps.edges)
    limitations.extend(f"{group['id']}: patch exceeds inline evidence limits or is not NUL-free UTF-8"
                       for group in slices if not group["evidence_attachable"])
    paths = sorted({c[key] for c in records for key in ("old_path", "new_path") if c[key]})
    index = canonical_json_bytes(dict(**binding, changed_paths=paths, modules=deps.modules, declarations=deps.declarations,
                                     api_changes=deps.api_changes, api_skipped=deps.api_skipped, limitations=limitations))
    categories = {key: dict(_totals(c for c in records if c["category"] == key)) for key in _CATEGORIES}
    result = dict(**binding, limits=limits, changes=records, slices=slices, totals_by_category=categories,
                  coverage=deps.coverage, interface_index_sha256=sha256_bytes(index),
                  interface_edges=deps.edges, unresolved_edges=deps.unresolved, unassigned_changes=[],
                  duplicate_primary_changes=[], limitations=limitations)
    result["preflight"] = {"aggregate": preflight.aggregate(result), "authority_effect": "none"}
    return result, index, patches


def plan(repository: Path, selection: ReviewRange, *, destination: Path,
         emit_slices: bool = False, **options: int) -> dict:
    """Publish plan metadata and optional exact patches together, without replacing prior output."""
    receipt, _ = plan_with_test_patches(repository, selection, destination=destination, emit_slices=emit_slices, **options)
    return receipt


def plan_with_test_patches(repository: Path, selection: ReviewRange, *, destination: Path,
                           emit_slices: bool, **options: int) -> tuple[dict, dict[str, bytes]]:
    """Return the receipt and text test patches from the same published inventory."""
    destination = destination.expanduser().absolute()
    if destination.exists() or destination.is_symlink():
        raise ValueError("Review plan directory already exists")
    reader = GitMaterials(repository.expanduser().absolute(), max_bytes=_PLAN_BYTES)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        stage = Path(tmp) / "plan"
        stage.mkdir()
        result, index, patches = _build(reader, selection, DEFAULT_LIMITS | options,
                                        stage / "slices" if emit_slices else None)
        validate(result, _SCHEMA, "Review plan")
        binding = {k: result[k] for k in (*_IDENTITY, "inventory_sha256")}
        raw = canonical_json_bytes(result)
        if max(len(raw), len(index)) > _PLAN_BYTES:
            raise ValueError("Review plan or interface index exceeds the 128 MiB metadata limit")
        digest = sha256_bytes(raw)
        (stage / "plan.json").write_bytes(raw)
        (stage / "plan.sha256").write_text(digest, encoding="ascii")
        (stage / "interface_index.json").write_bytes(index)
        if emit_slices:
            for group in result["slices"]:
                record = _slice_record(binding, result, digest, group)
                (stage / "slices" / f"{group['id']}.json").write_bytes(canonical_json_bytes(record))
        publish_directory(stage, destination)
    tests = {p: patches[p] for change in result["changes"] if (p := change["new_path"]) and p.endswith(".py")
             and change["category"] != "binary" and classify_change_path(p) == "test"
             and b"\nGIT binary patch\n" not in patches[p]}
    return dict(**binding, plan_sha256=digest, changes=len(result["changes"]), slices=len(result["slices"]),
                coverage=result["coverage"], preflight=result["preflight"]), tests


def _sample(rows: Iterable[dict]) -> dict:
    items, omitted, remaining = [], 0, preflight.SUMMARY_BYTES
    for row in rows:
        size = len(canonical_json_bytes(row)) + 1
        if size > remaining:
            omitted += 1
        else:
            items.append(row)
            remaining -= size
    return {"items": items, "omitted": omitted}


def _shared_map(result: dict, index: dict, digest: str) -> dict:
    changes = {c["change_id"]: c for c in result["changes"]}
    slices = {}
    owners = {}
    for group in result["slices"]:
        paths = sorted({changes[cid][key] for cid in group["primary_change_ids"]
                        for key in ("old_path", "new_path") if changes[cid][key]})
        slices[group["id"]] = paths
        owners.update(dict.fromkeys(paths, group["id"]))
    edges = (dict(edge, source_slice=owners[edge["source"]], target_slice=owners[edge["target"]])
             for edge in result["interface_edges"] if owners[edge["source"]] != owners[edge["target"]])
    return {"plan_sha256": digest, "inventory_sha256": result["inventory_sha256"], "slices": slices,
            "preflight": result["preflight"], "authority_effect": "none",
            "interface_index": {"sha256": result["interface_index_sha256"], "edges": _sample(edges),
                                "api_changes": _sample(dict(row, slice_id=owners[row["path"]]) for row in index["api_changes"]),
                                "api_skipped": len(index["api_skipped"])}}


def read_plan(directory: Path, *, sha256: str | None = None) -> tuple[dict, dict]:
    """Check the published inventory, interface index and optional slice files before using any of them."""
    directory = directory.expanduser().absolute()

    def read(name: str, limit: int = _PLAN_BYTES) -> bytes:
        return read_regular_bytes(directory / name, max_bytes=limit, reject_symlink_ancestors=True)

    raw = read("plan.json")
    digest = sha256_bytes(raw)
    if read("plan.sha256", 64) != digest.encode() or (sha256 is not None and sha256 != digest):
        raise ValueError("Review plan digest mismatch")
    result = parse_json(raw.decode(), "Review plan", finite=True)
    validate(result, _SCHEMA, "Review plan")
    identity = {k: result[k] for k in _IDENTITY}
    binding = _binding(identity, result["changes"])
    if result["inventory_sha256"] != binding["inventory_sha256"] or result["preflight"]["aggregate"] != preflight.aggregate(result):
        raise ValueError("Review plan inventory or preflight mismatch")
    raw = read("interface_index.json")
    if sha256_bytes(raw) != result["interface_index_sha256"]:
        raise ValueError("Review interface index digest mismatch")
    index = parse_json(raw.decode(), "Review interface index", finite=True)
    if not isinstance(index, dict) or any(index.get(k) != v for k, v in binding.items()):
        raise ValueError("Review interface index identity mismatch")
    primary = Counter(cid for group in result["slices"] for cid in group["primary_change_ids"])
    if (primary != Counter(c["change_id"] for c in result["changes"]) or len(primary) != len(result["changes"])
            or len({s["id"] for s in result["slices"]}) != len(result["slices"])):
        raise ValueError("Invalid review slice partition")
    if (directory / "slices").exists() or (directory / "slices").is_symlink():
        for group in result["slices"]:
            prefix = "slices/" + group["id"]
            expected = canonical_json_bytes(_slice_record(binding, result, digest, group))
            if read(prefix + ".json", len(expected)) != expected or sha256_bytes(read(prefix + ".patch")) != group["patch_sha256"]:
                raise ValueError(f"Review slice mismatch for {group['id']}")
    try:
        return result, _shared_map(result, index, digest)
    except (KeyError, TypeError) as error:
        raise ValueError("Invalid review interface or slice metadata") from error


def prepare_slice(repository: Path, directory: Path, slice_id: str, *, material: packets.Material,
                  repository_id: str | None = None, base: str | None = None, head: str | None = None,
                  comparison: str | None = None, plan_sha256: str | None = None) -> dict:
    if material["destination"].expanduser().resolve().is_relative_to(directory.expanduser().resolve()):
        raise ValueError("Write the review packet outside the review plan")
    result, shared = read_plan(directory, sha256=plan_sha256)
    group = next((g for g in result["slices"] if g["id"] == slice_id), None)
    if group is None:
        raise ValueError(f"Unknown review slice {slice_id!r}")
    selection = ReviewRange(result["repository_id"] if repository_id is None else repository_id,
                            result["base"] if base is None else base, result["head"] if head is None else head,
                            result["comparison"] if comparison is None else comparison)
    reader = GitMaterials(repository.expanduser().absolute(), max_bytes=_PLAN_BYTES)
    # An independently retained receipt pins the analysis. Always reproduce Git's rename queue.
    if plan_sha256 is None:
        rebuilt, _, patches = _build(reader, selection, result["limits"])
        matches = canonical_sha256(rebuilt) == shared["plan_sha256"]
    else:
        identity = _identity(reader, selection)
        changes, patches = _inventory(reader, identity, [])
        records = [changes[p] for p in sorted(changes)]
        matches = _binding(identity, records)["inventory_sha256"] == shared["inventory_sha256"]
    if not matches:
        raise ValueError("Review plan differs from the selected repository, commits or partition")
    paths = {c["change_id"]: c["new_path"] or c["old_path"] for c in result["changes"]}
    primary = [paths[cid] for cid in group["primary_change_ids"]]
    patch = b"".join(patches[path] for path in primary)
    if sha256_bytes(patch) != group["patch_sha256"]:
        raise ValueError("Review slice patch differs from Git")
    metadata = dict(**shared, id=slice_id, patch_sha256=group["patch_sha256"])
    if b"\nGIT binary patch\n" in patch:
        # Attributes can suppress ordinary UTF-8 hunks. Keep the plan binding and expose the readable diff.
        text_changes, text_patches = _inventory(reader, result, [], text=True)
        if any(path not in text_changes for path in primary):
            raise ValueError("Text diff differs from the planned change inventory")
        patch = b"".join(text_patches[path] for path in primary)
        metadata["text_diff_sha256"] = sha256_bytes(patch)
    return packets.prepare(repository, repository_id=result["repository_id"], base=result["base"], head=result["head"],
                           comparison=result["comparison"], planned=packets.PlannedSlice(metadata, patch), **material)
