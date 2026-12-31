"""Authenticate Git objects and materialize an isolated acceptance tree."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Sequence
from pathlib import Path, PurePosixPath

from ergora.autopilot.workspace.git import identity as ws_identity

_MAX_MATERIALIZED_FILES = 20_000
_WIN_RESERVED_NAMES = frozenset({
    "con", "prn", "aux", "nul", "conin$", "conout$",
    *(f"com{i}" for i in range(0, 10)),
    *(f"lpt{i}" for i in range(0, 10)),
    *(f"com{sup}" for sup in ("\u00b9", "\u00b2", "\u00b3")),
    *(f"lpt{sup}" for sup in ("\u00b9", "\u00b2", "\u00b3")),
})
_WIN_FORBIDDEN_CHARS = frozenset('<>:"/\\|?*')


def _validate_tree_relpath(raw: str) -> PurePosixPath:
    rel = PurePosixPath(raw)
    if (
        not raw or "\0" in raw or "\\" in raw or ":" in raw or rel.is_absolute() or rel.as_posix() != raw
        or not rel.parts or any(part in ("", ".", "..", ".git") for part in rel.parts)
    ):
        raise ValueError(f"Unsafe commit tree path: {raw!r}")
    for part in rel.parts:
        if (
            part.endswith((" ", "."))
            or any((ord(ch) < 32 or ord(ch) == 127 or ch in _WIN_FORBIDDEN_CHARS) for ch in part)
            or part.split(".", 1)[0].rstrip(" ").lower() in _WIN_RESERVED_NAMES
        ):
            raise ValueError(f"Unsafe cross-platform commit tree path component: {raw!r}")
    return rel


def _git_object_digest(kind: str, expected_oid: str, payload: bytes) -> str | None:
    header = f"{kind} {len(payload)}\0".encode("ascii")
    if len(expected_oid) == 40:
        h = hashlib.sha1(usedforsecurity=False)
        h.update(header)
        h.update(payload)
        return h.hexdigest()
    if len(expected_oid) == 64:
        h = hashlib.sha256()
        h.update(header)
        h.update(payload)
        return h.hexdigest()
    return None


Controls = tuple[float | None, Callable[[], bool] | None]


def _fetch_verified_git_objects(
    repo: Path,
    oids: list[str],
    expected_kind: str,
    *,
    max_bytes: int,
    controls: Controls,
) -> tuple[bool, dict[str, bytes], str]:
    """Fetch Git objects via cat-file --batch and cryptographically verify each raw object against its OID."""
    requests = ("\n".join(oids) + "\n").encode("ascii")
    ok, raw, err = ws_identity.run_git_bytes(
        repo,
        ["cat-file", "--batch"],
        input_bytes=requests,
        max_bytes=max_bytes,
        controls=controls,
    )
    if not ok:
        return False, {}, err
    result: dict[str, bytes] = {}
    cursor = 0
    for expected_oid in oids:
        nl = raw.find(b"\n", cursor)
        if nl < 0:
            return False, {}, f"Truncated git cat-file header for {expected_oid}"
        hdr = raw[cursor:nl].decode("ascii", errors="replace").split(" ")
        if len(hdr) != 3 or hdr[0] != expected_oid or hdr[1] != expected_kind or not hdr[2].isdigit():
            return False, {}, f"Unexpected git {expected_kind} object for {expected_oid}"
        size = int(hdr[2])
        start = nl + 1
        end = start + size
        if end >= len(raw) or raw[end : end + 1] != b"\n":
            return False, {}, f"Truncated git {expected_kind} payload for {expected_oid}"
        payload = raw[start:end]
        if _git_object_digest(expected_kind, expected_oid, payload) != expected_oid:
            return False, {}, f"Git {expected_kind} object digest verification failed for {expected_oid}"
        result[expected_oid] = payload
        cursor = end + 1
    return True, result, ""


def _parse_git_tree_object(raw_tree: bytes, *, hash_bytes: int) -> list[tuple[str, str, bytes]]:
    """Parse raw binary Git tree object bytes into [(mode, oid_hex, name_bytes), ...]."""
    out: list[tuple[str, str, bytes]] = []
    pos = 0
    total = len(raw_tree)
    while pos < total:
        sp = raw_tree.find(b" ", pos)
        if sp <= pos:
            raise ValueError("Malformed git tree entry mode")
        mode = raw_tree[pos:sp].decode("ascii", errors="strict")
        nul = raw_tree.find(b"\0", sp + 1)
        if nul <= sp + 1:
            raise ValueError("Malformed git tree entry name")
        name_b = raw_tree[sp + 1 : nul]
        oid_end = nul + 1 + hash_bytes
        if oid_end > total:
            raise ValueError("Truncated git tree entry OID")
        oid_hex = raw_tree[nul + 1 : oid_end].hex()
        out.append((mode, oid_hex, name_b))
        pos = oid_end
    return out


def _list_commit_tree_entries(
    repo: Path, commit: str, *, deadline: float | None, stop_requested: Callable[[], bool] | None,
) -> tuple[bool, list[tuple[str, str, str]], str]:
    """Authenticate commit -> root tree -> every intermediate tree cryptographically back to commit OID."""
    controls = deadline, stop_requested
    try:
        return True, _tree_entries(repo, _root_tree(repo, commit, controls), controls), ""
    except ValueError as error:
        return False, [], str(error)


def _root_tree(repo: Path, commit: str, controls: Controls) -> str:
    if ws_identity._HEX_HASH_RE.fullmatch(commit) is None:
        raise ValueError(f"Invalid commit OID: {commit!r}")
    ok, commits, err = _fetch_verified_git_objects(repo, [commit], "commit", max_bytes=262_144, controls=controls)
    if not ok:
        raise ValueError(err)
    for line in commits[commit].split(b"\n\n", 1)[0].splitlines():
        if line.startswith(b"tree "):
            candidate = line[5:].decode("ascii", errors="replace").strip()
            if len(candidate) == len(commit) and ws_identity._HEX_HASH_RE.fullmatch(candidate):
                return candidate
            break
    raise ValueError("Verified commit object is missing a valid tree reference")


def _tree_children(repo: Path, frontier: list[tuple[str, str]], controls: Controls):
    oids = list(dict.fromkeys(oid for _, oid in frontier))
    ok, trees, err = _fetch_verified_git_objects(repo, oids, "tree", max_bytes=16 << 20, controls=controls)
    if not ok:
        raise ValueError(err)
    for prefix, oid in frontier:
        ws_identity._check_capture_controls(*controls)
        for idx, (mode, child_oid, raw) in enumerate(_parse_git_tree_object(trees[oid], hash_bytes=len(oid) // 2)):
            if idx % 256 == 0:
                ws_identity._check_capture_controls(*controls)
            try:
                name = raw.decode()
            except UnicodeDecodeError as error:
                raise ValueError("Commit tree contains non-UTF-8 filename") from error
            rel = f"{prefix}/{name}" if prefix else name
            _validate_tree_relpath(rel)
            yield mode, child_oid, rel


def _tree_entries(repo: Path, root_tree_oid: str, controls: Controls) -> list[tuple[str, str, str]]:
    entries: list[tuple[str, str, str]] = []
    seen_paths: set[str] = set()
    seen_dirs: set[str] = set()
    frontier: list[tuple[str, str]] = [("", root_tree_oid)]
    expanded_dirs = 1
    max_trees = _MAX_MATERIALIZED_FILES
    while frontier:
        next_frontier = []
        for mode, child_oid, rel_str in _tree_children(repo, frontier, controls):
            if mode in ("40000", "040000"):
                if rel_str in seen_dirs or rel_str in seen_paths:
                    raise ValueError(f"Duplicate or colliding commit tree path: {rel_str}")
                seen_dirs.add(rel_str)
                expanded_dirs += 1
                if expanded_dirs > max_trees:
                    raise ValueError("Commit tree exceeds materialized directory limit")
                next_frontier.append((rel_str, child_oid))
                continue
            if mode not in ("100644", "100755", "120000"):
                raise ValueError(f"Unsupported git tree entry mode {mode!r} at {rel_str!r}")
            if rel_str in seen_paths or rel_str in seen_dirs:
                raise ValueError(f"Duplicate or colliding commit tree path: {rel_str}")
            seen_paths.add(rel_str)
            entries.append((mode, child_oid, rel_str))
            if len(entries) > _MAX_MATERIALIZED_FILES:
                raise ValueError("Commit tree exceeds materialized file limit")
        frontier = next_frontier
    return sorted(entries, key=lambda row: row[2])


def _blob_sizes(repo: Path, unique_oids: list[str], controls: Controls, *,
                allow_missing: bool = False) -> tuple[bool, dict[str, int], str]:
    requests = ("\n".join(unique_oids) + "\n").encode("ascii")
    ok, sizes_raw, err = ws_identity.run_git_bytes(
        repo, ["cat-file", "--batch-check"],
        input_bytes=requests,
        max_bytes=len(unique_oids) * 128 + 4096,
        controls=controls,
    )
    if not ok:
        return False, {}, err
    size_lines = sizes_raw.splitlines()
    if len(size_lines) != len(unique_oids):
        return False, {}, "Incomplete git cat-file --batch-check response"
    size_by_oid: dict[str, int] = {}
    for expected_oid, line in zip(unique_oids, size_lines, strict=True):
        fields = line.decode("ascii", errors="replace").split(" ")
        if allow_missing and fields == [expected_oid, "missing"]:
            continue
        if len(fields) != 3 or fields[0] != expected_oid or fields[1] != "blob" or not fields[2].isdigit():
            return False, {}, f"Unexpected git object for {expected_oid}"
        size_by_oid[expected_oid] = int(fields[2])
    return True, size_by_oid, ""


def _read_commit_blobs(
    repo: Path, entries: list[tuple[str, str, str]], *, deadline: float | None, stop_requested: Callable[[], bool] | None,
) -> tuple[bool, dict[str, bytes], str]:
    unique_oids = list(dict.fromkeys(oid for _, oid, _ in entries))
    if not unique_oids:
        return True, {}, ""
    ok, size_by_oid, err = _blob_sizes(repo, unique_oids, (deadline, stop_requested))
    if not ok:
        return False, {}, err
    unique_total = sum(size_by_oid.values())
    # Enforce the materialized byte cap against EXPANDED per-path disk usage, not deduplicated unique blobs.
    expanded_total = sum(size_by_oid[oid] for _, oid, _ in entries)
    if unique_total > ws_identity._MAX_MATERIALIZED_BYTES or expanded_total > ws_identity._MAX_MATERIALIZED_BYTES:
        return False, {}, "Commit tree exceeds materialized byte limit"
    ok, blobs, err = _fetch_verified_git_objects(
        repo, unique_oids, "blob", max_bytes=unique_total + len(unique_oids) * 96 + 4096,
        controls=(deadline, stop_requested),
    )
    if ok and any(len(blobs[oid]) != size for oid, size in size_by_oid.items()):
        ok, blobs, err = False, {}, "Git blob size changed"
    return ok, blobs, err


def _validate_symlink_target_text(raw_target: bytes) -> str:
    text = raw_target.decode("utf-8", errors="strict")
    if not text or "\0" in text or Path(text).is_absolute():
        raise ValueError(f"Refusing unsafe symlink target in commit tree: {text!r}")
    return text


def _verify_materialized_symlink(root_resolved: Path, link_path: Path, link_target: str) -> None:
    # Explicitly walk symlink hops with cycle detection so Python 3.13+ resolve(strict=False) never masks loops.
    cur = root_resolved
    pending = list(link_path.relative_to(root_resolved).parts)
    seen_links: set[Path] = set()
    hops = 0
    while pending:
        part = pending.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            if cur == root_resolved:
                raise ValueError(f"Symlink target escapes materialized tree: {link_target!r}")
            cur = cur.parent
            continue
        nxt = cur / part
        if nxt != root_resolved and not nxt.is_relative_to(root_resolved):
            raise ValueError(f"Symlink target escapes materialized tree: {link_target!r}")
        if nxt.is_symlink():
            if nxt in seen_links or hops >= 40:
                raise ValueError(f"Symlink loop in commit tree: {link_target!r}")
            seen_links.add(nxt)
            hops += 1
            target_str = os.readlink(nxt)
            if not target_str or "\0" in target_str or Path(target_str).is_absolute():
                raise ValueError(f"Refusing unsafe symlink target in commit tree: {target_str!r}")
            pending = list(PurePosixPath(target_str).parts) + pending
            continue
        cur = nxt
    try:
        resolved = link_path.resolve(strict=False)
    except RuntimeError as error:
        raise ValueError(f"Symlink loop in commit tree: {link_target!r}") from error
    if resolved != root_resolved and not resolved.is_relative_to(root_resolved):
        raise ValueError(f"Symlink target escapes materialized tree: {link_target!r}")


def _safe_symlink_target(target_dir: Path, link_path: Path, raw_target: bytes) -> str:
    text = _validate_symlink_target_text(raw_target)
    root = target_dir.resolve()
    try:
        resolved = (link_path.parent / text).resolve(strict=False)
    except RuntimeError as error:
        raise ValueError(f"Symlink loop in commit tree: {text!r}") from error
    if resolved != root and not resolved.is_relative_to(root):
        raise ValueError(f"Symlink target escapes materialized tree: {text!r}")
    return text


def _materialized_destination(root_resolved: Path, rel_str: str, dirs: set[Path]) -> Path:
    parts = PurePosixPath(rel_str).parts
    dest = root_resolved.joinpath(*parts)
    if dest.anchor != root_resolved.anchor or not dest.parent.resolve().is_relative_to(root_resolved):
        raise ValueError(f"Materialized path escapes target root: {rel_str!r}")
    # Ensure no ancestor component beneath root_resolved is a symlink.
    cur_check = root_resolved
    for part in parts[:-1]:
        cur_check = cur_check / part
        if cur_check.is_symlink():
            raise ValueError(f"Materialized parent collides with symlink: {rel_str!r}")
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    resolved_parent = dest.parent.resolve()
    if resolved_parent != root_resolved and not resolved_parent.is_relative_to(root_resolved):
        raise ValueError(f"Materialized parent escapes target root: {rel_str!r}")
    cur = resolved_parent
    while cur != root_resolved and cur.is_relative_to(root_resolved):
        dirs.add(cur)
        cur = cur.parent
    return dest


def _matches_path_prefix(rel_path: str, prefixes: Sequence[str]) -> bool:
    return any(rel_path == prefix or rel_path.startswith(prefix + "/") for prefix in prefixes)


def _diff_commit_tree_prefixes(
    repo: Path,
    baseline_commit: str,
    candidate_commit: str,
    prefixes: Sequence[str],
    *,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
) -> tuple[bool, list[str], str]:
    """Return sorted paths under ``prefixes`` whose existence, mode, or blob OID changed."""
    if not prefixes or baseline_commit == candidate_commit:
        return True, [], ""
    ok, base_entries, err = _list_commit_tree_entries(
        repo, baseline_commit, deadline=deadline, stop_requested=stop_requested,
    )
    if not ok:
        return False, [], err
    ok, cand_entries, err = _list_commit_tree_entries(
        repo, candidate_commit, deadline=deadline, stop_requested=stop_requested,
    )
    if not ok:
        return False, [], err
    base_map = {rel: (mode, oid) for mode, oid, rel in base_entries if _matches_path_prefix(rel, prefixes)}
    cand_map = {rel: (mode, oid) for mode, oid, rel in cand_entries if _matches_path_prefix(rel, prefixes)}
    violating = sorted(
        path for path in base_map.keys() | cand_map.keys() if base_map.get(path) != cand_map.get(path)
    )
    return True, violating, ""


def _merge_baseline_overlay_entries(
    repo: Path,
    candidate_entries: list[tuple[str, str, str]],
    overlay_commit: str,
    overlay_paths: Sequence[str],
    *,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
) -> tuple[bool, list[tuple[str, str, str]], str]:
    """Apply complete-prefix replacement from ``overlay_commit`` for each prefix in ``overlay_paths``.

    Complete-prefix semantics discard EVERY candidate entry under a configured prefix — including
    modifications AND newly added files (e.g., an injected ``conftest.py`` or ``__init__.py`` inside
    a locked test directory) — and replace that entire prefix with the exact verified file set from
    frozen ``overlay_commit`` (restoring any deleted baseline files). Candidate entries outside
    ``overlay_paths`` (such as new tests in sibling paths) are preserved.
    """
    ok, base_entries, err = _list_commit_tree_entries(
        repo, overlay_commit, deadline=deadline, stop_requested=stop_requested,
    )
    if not ok:
        return False, [], err
    matched_base = [(mode, oid, rel) for mode, oid, rel in base_entries if _matches_path_prefix(rel, overlay_paths)]
    for mode, _, rel in matched_base:
        if mode == "120000":
            return False, [], f"Refusing symlink in overlay_from_baseline: {rel!r}"
    missing_prefixes = [
        prefix for prefix in overlay_paths if not any(_matches_path_prefix(rel, (prefix,)) for _, _, rel in matched_base)
    ]
    if missing_prefixes:
        return False, [], f"overlay_from_baseline prefix not found in baseline: {missing_prefixes[0]!r}"
    kept_candidate = [entry for entry in candidate_entries if not _matches_path_prefix(entry[2], overlay_paths)]
    merged = sorted([*kept_candidate, *matched_base], key=lambda row: row[2])
    if len(merged) > _MAX_MATERIALIZED_FILES:
        return False, [], "Merged overlay tree exceeds materialized file limit"
    all_paths = {rel for _, _, rel in merged}
    for _, _, rel in merged:
        parent = rel.rpartition("/")[0]
        while parent:
            if parent in all_paths:
                return False, [], f"Overlay path collides with file/directory boundary: {parent!r}"
            parent = parent.rpartition("/")[0]
    return True, merged, ""


def _materialize_commit_readonly(
    repo: Path,
    commit: str,
    target_dir: Path,
    *,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
    overlay_commit: str | None = None,
    overlay_paths: Sequence[str] = (),
) -> tuple[bool, dict[str, tuple[str, str]], str]:
    """Materialize a Git commit directly from verified blobs into a read-only directory with no .git metadata."""
    ok, entries, err = _list_commit_tree_entries(repo, commit, deadline=deadline, stop_requested=stop_requested)
    if not ok:
        return False, {}, err
    if overlay_paths:
        if not overlay_commit:
            return False, {}, "overlay_from_baseline requires a frozen baseline commit"
        ok, entries, err = _merge_baseline_overlay_entries(
            repo, entries, overlay_commit, overlay_paths, deadline=deadline, stop_requested=stop_requested,
        )
        if not ok:
            return False, {}, err
    ok, blobs, err = _read_commit_blobs(repo, entries, deadline=deadline, stop_requested=stop_requested)
    if not ok:
        return False, {}, err
    target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    root_resolved = target_dir.resolve()
    manifest: dict[str, tuple[str, str]] = {}
    dirs: set[Path] = set()
    regular_entries = [(mode, oid, rel_str) for mode, oid, rel_str in entries if mode != "120000"]
    symlink_entries = [(mode, oid, rel_str) for mode, oid, rel_str in entries if mode == "120000"]
    created_symlinks: list[tuple[Path, str]] = []
    try:
        # Pass 1: materialize all regular files and directories first so no symlink exists during creation.
        for mode, oid, rel_str in regular_entries:
            ws_identity._check_capture_controls(deadline, stop_requested)
            data = blobs[oid]
            dest = _materialized_destination(root_resolved, rel_str, dirs)
            if os.path.lexists(dest):
                raise ValueError(f"Materialized path collision: {rel_str!r}")
            dest.write_bytes(data)
            os.chmod(dest, 0o555 if mode == "100755" else 0o444)
            manifest[rel_str] = (mode, hashlib.sha256(data).hexdigest())
        # Pass 2: materialize all symlinks after verifying no target-path/dir collision.
        for mode, oid, rel_str in symlink_entries:
            ws_identity._check_capture_controls(deadline, stop_requested)
            data = blobs[oid]
            link_target = _validate_symlink_target_text(data)
            dest = _materialized_destination(root_resolved, rel_str, dirs)
            if os.path.lexists(dest):
                raise ValueError(f"Materialized symlink collides with existing path: {rel_str!r}")
            os.symlink(link_target, dest)
            created_symlinks.append((dest, link_target))
            manifest[rel_str] = (mode, hashlib.sha256(data).hexdigest())
        # Pass 3: post-materialization verification across the complete symlink graph (blocks multi-hop escapes and loops).
        for dest, link_target in created_symlinks:
            ws_identity._check_capture_controls(deadline, stop_requested)
            _verify_materialized_symlink(root_resolved, dest, link_target)
        if os.name == "posix":
            for directory in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
                os.chmod(directory, 0o555)
            os.chmod(root_resolved, 0o555)
    except (OSError, ValueError) as error:
        return False, {}, str(error)
    return True, manifest, ""
