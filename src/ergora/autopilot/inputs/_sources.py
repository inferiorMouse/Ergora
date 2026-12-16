"""Freeze source excerpts and probe repository case sensitivity for projection rules."""

from __future__ import annotations

import os
import re
import sys
import unicodedata
from collections.abc import Iterable
from contextlib import suppress
from pathlib import Path, PurePosixPath
from typing import Any

from ergora.agents.repository import repo_views
from ergora.autopilot.policy._types import MAX_CONTEXT_FILE_BYTES, MAX_TOTAL_CONTEXT_BYTES
from ergora.autopilot.state import _projections
from ergora.storage.assets import (
    canonical_sha256,
    check_input_path,
    decode_record,
    is_link,
    read_regular_bytes,
    relative_input_path,
    write_immutable_record,
)
from ergora.storage.git import GitMaterials, GitMaterialSizeError

_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")


def _resolve_git_commit(materials: GitMaterials, ref: str, *, label: str) -> str:
    try:
        raw = materials.read("rev-parse", "--verify", f"{ref}^{{commit}}", limit=128)
    except (OSError, ValueError) as error:
        raise ValueError(f"{label} failed to resolve Git commit {ref!r}: {error}") from error
    commit = raw.decode("ascii", errors="replace").strip().lower()
    if _COMMIT_SHA_RE.fullmatch(commit) is None:
        raise ValueError(f"{label} requires a valid Git commit SHA for {ref!r}")
    if ref != "HEAD" and not commit.startswith(ref.lower()):
        raise ValueError(f"{label} commit {ref!r} did not resolve to matching commit SHA {commit[:12]}")
    return commit


def _read_committed_blob(
    materials: GitMaterials,
    commit: str,
    rel: str,
) -> tuple[str, str]:
    size_error = (f"inputs.source_excerpts[{rel}] exceeds the {MAX_CONTEXT_FILE_BYTES:,} B full-blob cap. "
                  "Requesting fewer lines still checks the complete blob. Use --evidence-file with Task MCP.")
    try:
        loaded = materials.repository_sources({"target": commit}, [rel], authorize=lambda path: path == rel)
    except GitMaterialSizeError as error:
        raise ValueError(f"{size_error} {error}") from error
    except UnicodeDecodeError as error:
        raise ValueError(f"inputs.source_excerpts[{rel}] must be UTF-8 text") from error
    except ValueError as error:
        raise ValueError(f"inputs.source_excerpts[{rel}] at commit {commit[:12]}: {error}") from error
    files = loaded["target"]["files"]
    if rel not in files:
        raise ValueError(f"inputs.source_excerpts[{rel}] does not exist as an ordinary file at commit {commit[:12]}")
    blob = loaded["blobs"][files[rel]["git_object"]]
    full_text = str(blob["text"])
    if (size := len(full_text.encode("utf-8"))) > MAX_CONTEXT_FILE_BYTES:
        raise ValueError(f"{size_error} Full blob is {size} bytes.")
    return full_text, str(blob["sha256"])


def _snapshot_source_excerpt(
    entry: dict[str, Any],
    materials: GitMaterials,
    head_commit: str | None,
) -> tuple[dict[str, Any], int]:
    rel = relative_input_path(entry["path"])
    explicit_commit = entry.get("source_commit")
    if explicit_commit is not None:
        pinned_commit = _resolve_git_commit(materials, str(explicit_commit), label=f"inputs.source_excerpts[{rel}]")
    else:
        if head_commit is None:
            raise RuntimeError("Source excerpt without explicit commit requires a repository head commit")
        pinned_commit = head_commit
    start_line = entry.get("start_line")
    end_line = entry.get("end_line")
    if type(start_line) is not int or type(end_line) is not int or start_line < 1 or end_line < start_line:
        raise ValueError(f"inputs.source_excerpts[{rel}] requires integer 1 <= start_line <= end_line")
    full_text, file_sha256 = _read_committed_blob(materials, pinned_commit, rel)
    # Git source line numbers are based on physical LF (including CRLF) boundaries.
    *terminated, final = full_text.split("\n")
    all_lines = [line.removesuffix("\r") for line in terminated]
    if final:
        all_lines.append(final)
    if end_line > len(all_lines):
        raise ValueError(
            f"inputs.source_excerpts[{rel}] line range L{start_line}-L{end_line} exceeds file line count ({len(all_lines)})"
        )
    selected = all_lines[start_line - 1 : end_line]
    excerpt_text = "\n".join(selected)
    numbered_bytes = sum(
        len(f"{lineno}| {line}\n".encode())
        for lineno, line in enumerate(selected, start=start_line)
    )
    snapshot = {
        "path": rel,
        "source_commit": pinned_commit,
        "file_sha256": file_sha256,
        "start_line": start_line,
        "end_line": end_line,
        "text": excerpt_text,
    }
    return snapshot, numbered_bytes


def _snapshot_source_excerpts(
    entries: list[dict[str, Any]],
    repo: Path,
    total_bytes: int,
) -> tuple[list[dict[str, Any]], int]:
    if not entries:
        return [], total_bytes
    materials = GitMaterials(repo, max_bytes=MAX_CONTEXT_FILE_BYTES + 256)
    head_commit = (
        _resolve_git_commit(materials, "HEAD", label="inputs.source_excerpts")
        if any(entry.get("source_commit") is None for entry in entries)
        else None
    )
    snapshots: list[dict[str, Any]] = []
    for entry in entries:
        snapshot, size = _snapshot_source_excerpt(entry, materials, head_commit)
        total_bytes += size
        if total_bytes > MAX_TOTAL_CONTEXT_BYTES:
            raise ValueError(
                f"Combined task_file, context_files, source_excerpts and --evidence-file exceed {MAX_TOTAL_CONTEXT_BYTES} byte limit "
                f"({total_bytes} bytes through {snapshot['path']}). Use --evidence-file with Task MCP."
            )
        snapshots.append(snapshot)
    return snapshots, total_bytes


def read_repo_text(
    path_text: str, project_repo: Path, label: str, *, preserve_bom: bool = False,
) -> tuple[str, str, int]:
    rel = relative_input_path(path_text)
    candidate = project_repo / rel
    check_input_path(candidate, project_repo)
    if (size := candidate.stat().st_size) > MAX_CONTEXT_FILE_BYTES:
        raise ValueError(f"{label} {rel} exceeds {MAX_CONTEXT_FILE_BYTES} byte limit ({size} bytes). "
                         "Move context to --evidence-file with Task MCP.")
    raw = read_regular_bytes(candidate, max_bytes=MAX_CONTEXT_FILE_BYTES)
    text = raw.decode("utf-8" if preserve_bom else "utf-8-sig")
    if "\x00" in text:
        raise ValueError(f"{label} must be UTF-8 text without NUL bytes: {rel}")
    return rel, text, len(raw)


def _is_case_insensitive_dir(directory: Path) -> bool:
    if sys.platform == "win32":
        return True
    try:
        resolved = directory.resolve(strict=True)
        for entry in resolved.iterdir():
            swapped = entry.name.swapcase()
            if swapped == entry.name:
                continue
            try:
                entry_stat = os.lstat(entry)
            except OSError:
                continue
            alt = resolved / swapped
            try:
                alt_stat = os.lstat(alt)
            except OSError:
                return False
            return os.path.samestat(entry_stat, alt_stat)
    except OSError:
        return False
    return False


def _dir_case_insensitive_for(parent: Path, name: str) -> bool:
    if sys.platform == "win32":
        return True
    swapped = name.swapcase()
    if swapped != name:
        with suppress(OSError):
            alt = parent / swapped
            return alt.exists() and os.path.samefile(parent / name, alt)
        return False
    return _is_case_insensitive_dir(parent)


def _actual_entry_name(parent: Path, part: str, *, case_insensitive: bool) -> str:
    target = parent / part
    part_nfc = unicodedata.normalize("NFC", part)
    part_fold = part_nfc.casefold()
    check_equiv = case_insensitive or sys.platform == "darwin"
    try:
        with os.scandir(parent) as it:
            exact: str | None = None
            same: str | None = None
            for entry in it:
                if entry.name == part:
                    exact = entry.name
                    if not check_equiv:
                        break
                elif check_equiv:
                    ent_nfc = unicodedata.normalize("NFC", entry.name)
                    if (case_insensitive and ent_nfc.casefold() == part_fold) or ent_nfc == part_nfc:
                        with suppress(OSError):
                            if os.path.samefile(entry.path, target):
                                same = entry.name
            return same or exact or part
    except OSError:
        return part


def _repo_canonical_rel_and_ci_dirs(candidate: Path, project_repo: Path) -> tuple[str | None, bool, list[str]]:
    try:
        resolved_repo = project_repo.resolve(strict=True)
        resolved_file = candidate.resolve(strict=True)
        rel = resolved_file.relative_to(resolved_repo)
    except (OSError, ValueError):
        return None, False, []
    root_ci = _is_case_insensitive_dir(resolved_repo)
    if rel == Path("."):
        return ".", root_ci, []
    cur = resolved_repo
    actual_parts: list[str] = []
    ci_dirs: list[str] = []
    for idx, part in enumerate(rel.parts):
        part_ci = root_ci or _dir_case_insensitive_for(cur, part)
        if not root_ci and part_ci and idx > 0:
            ci_dirs.append(PurePosixPath(*actual_parts).as_posix())
        actual = _actual_entry_name(cur, part, case_insensitive=part_ci)
        actual_parts.append(actual)
        cur = cur / actual
    return PurePosixPath(*actual_parts).as_posix(), root_ci or bool(ci_dirs), ci_dirs


def _repo_canonical_rel_and_ci(candidate: Path, project_repo: Path) -> tuple[str | None, bool]:
    rel, saw_ci, _ = _repo_canonical_rel_and_ci_dirs(candidate, project_repo)
    return rel, saw_ci


def _repo_canonical_rel(candidate: Path, project_repo: Path) -> str | None:
    rel, _, _ = _repo_canonical_rel_and_ci_dirs(candidate, project_repo)
    return rel


def _contained_real_dir(resolved_base: Path, cur: Path) -> Path | None:
    try:
        if is_link(cur) or not cur.is_dir():
            return None
        resolved_cur = cur.resolve(strict=True)
    except (OSError, ValueError):
        return None
    return resolved_cur if resolved_cur.is_relative_to(resolved_base) else None


def _probe_single_rel_path_ci_dirs(
    resolved_base: Path,
    rel_str: str,
    checked: set[str],
    blocked: set[str],
    found: set[str],
) -> None:
    built: list[str] = []
    cur = resolved_base
    for part in PurePosixPath(rel_str).parent.parts:
        if part in ("", ".", "..", "/"):
            break
        built.append(part)
        key = "/".join(built)
        if key in blocked:
            break
        cur = cur / part
        if key in checked:
            continue
        checked.add(key)
        resolved_cur = _contained_real_dir(resolved_base, cur)
        if resolved_cur is None:
            blocked.add(key)
            break
        if _is_case_insensitive_dir(resolved_cur):
            found.add(key)


def _probe_rel_paths_ci_dirs(base_dir: Path, rel_paths: Iterable[str]) -> set[str]:
    resolved_base = base_dir.resolve()
    checked: set[str] = set()
    blocked: set[str] = set()
    found: set[str] = set()
    for rel_str in rel_paths:
        if isinstance(rel_str, str) and "/" in rel_str and not rel_str.startswith("/"):
            _probe_single_rel_path_ci_dirs(resolved_base, rel_str, checked, blocked, found)
    return found


def _probe_policy_rule_ci_dirs(repo: Path, extra: Any) -> list[str]:
    if not isinstance(extra, dict):
        return []
    raw_rules: list[str] = []
    if isinstance(extra.get("author_narrative_attachments"), list):
        raw_rules.extend(x for x in extra["author_narrative_attachments"] if isinstance(x, str))
    if isinstance(extra.get("attachment_scopes"), dict):
        raw_rules.extend(k for k in extra["attachment_scopes"] if isinstance(k, str))
    canon_rules: list[str] = []
    for raw in raw_rules:
        with suppress(ValueError):
            canon_rules.append(_projections.canonical_attachment_path(raw))
    return sorted(_probe_rel_paths_ci_dirs(repo, canon_rules))


def _resolve_existing_dir(raw: str | Path | None) -> Path | None:
    if raw is None or (isinstance(raw, str) and not raw):
        return None
    with suppress(OSError):
        resolved = Path(raw).resolve()
        if resolved.is_dir():
            return resolved
    return None


def _run_with_probed_ci_dirs(
    run: dict[str, Any],
    roots: Iterable[str | Path | None],
    rel_paths: Iterable[str],
) -> dict[str, Any]:
    context = run.get("initial_context") or {}
    if context.get("case_insensitive_fs"):
        return run
    existing = set(context.get("case_insensitive_dirs") or ())
    found: set[str] = set()
    seen_roots: set[Path] = set()
    path_list = [p for p in rel_paths if isinstance(p, str)]
    for raw_root in roots:
        resolved = _resolve_existing_dir(raw_root)
        if resolved is None or resolved in seen_roots:
            continue
        seen_roots.add(resolved)
        if _is_case_insensitive_dir(resolved):
            return {**run, "initial_context": {**context, "case_insensitive_fs": True}}
        found.update(_probe_rel_paths_ci_dirs(resolved, path_list))
    if not (found - existing):
        return run
    return {**run, "initial_context": {**context, "case_insensitive_dirs": sorted(existing | found)}}


def _detect_fs_sensitivity(
    repo: Path,
    inputs: dict[str, Any],
    evidence_files: tuple[Path, ...],
    *,
    workspace_dir: Path | None = None,
) -> tuple[bool, list[str], bool]:
    root_ci = _is_case_insensitive_dir(repo)
    ws_dir = _resolve_existing_dir(workspace_dir)
    if ws_dir is not None and ws_dir == repo.resolve():
        ws_dir = None
    if root_ci or (ws_dir is not None and _is_case_insensitive_dir(ws_dir)):
        return True, [], True
    unicode_norm = sys.platform == "darwin"
    candidates: list[Path] = []
    if inputs.get("task_file"):
        candidates.append(repo / str(inputs["task_file"]))
    candidates.extend(repo / str(src) for src in inputs.get("context_files") or ())
    for spec in inputs.get("source_excerpts") or ():
        if isinstance(spec, dict) and isinstance(spec.get("path"), str):
            candidates.append(repo / spec["path"])
    candidates.extend(p.expanduser() for p in evidence_files)
    ci_dirs: set[str] = set(_probe_policy_rule_ci_dirs(repo, inputs.get("extra")))
    if ws_dir is not None:
        ci_dirs.update(_probe_policy_rule_ci_dirs(ws_dir, inputs.get("extra")))
    for cand in candidates:
        _, _, dirs = _repo_canonical_rel_and_ci_dirs(cand, repo)
        ci_dirs.update(dirs)
    return False, sorted(ci_dirs), unicode_norm


def _repo_view_rel_paths(repo_view: dict[str, Any] | Path) -> list[str]:
    if isinstance(repo_view, Path):
        if not repo_view.is_file():
            return []
        view = decode_record(read_regular_bytes(repo_view, max_bytes=2 << 20, reject_symlink_ancestors=True))
    elif isinstance(repo_view, dict):
        view = repo_view
    else:
        return []
    return repo_views.repo_view_inventory_paths(view) if isinstance(view, dict) else []


def record_repo_view_ci_dirs(context: dict[str, Any], repo: Path, repo_view: dict[str, Any] | Path) -> None:
    """Record any individually casefolded subdirectories exposed through a pinned repo_view."""
    if context.get("case_insensitive_fs"):
        return
    found: set[str] = set(context.get("case_insensitive_dirs") or ())
    found.update(_probe_rel_paths_ci_dirs(repo, _repo_view_rel_paths(repo_view)))
    if found:
        context["case_insensitive_dirs"] = sorted(found)


def _repo_identity(repo: Path, commit: str) -> str:
    roots = sorted(
        line for line in GitMaterials(repo).read("rev-list", "--max-parents=0", commit).decode("ascii").splitlines() if line
    )
    if not roots:
        raise ValueError("Missing Git root commits for repository identity")
    return "git-roots-sha256:" + canonical_sha256(roots)


def lesson_scope(project: dict, root: dict, benchmark: dict, commit: str) -> dict:
    facts = {"workflow": f"{root['id']}@{root['version']}", **{k: benchmark[k] for k in ("workload", "oracle") if k in benchmark}}
    return {"project": project["id"], "repo_identity": _repo_identity(Path(project["repo"]), commit),
            "commit": commit, "applicability": facts}


def admission_repo_scope(project: dict, config: dict, context: dict, root: dict, routes: list) -> dict:
    packet = context.get("review_packet", {}).get("repository", {})
    revisions = {row["source_commit"] for row in context.get("source_excerpts", [])}
    revisions.update(v for v in (context.get("workspace_baseline_head"), packet.get("head"),
                                 config["inputs"].get("repo_view", {}).get("commit")) if v)
    if len(revisions) > 1:
        return {}
    try:
        commit = _resolve_git_commit(GitMaterials(Path(project["repo"])), next(iter(revisions), "HEAD"), label="Lesson")
        scope = lesson_scope(project, root, config.get("loop", {}).get("benchmark", {}), commit)
    except ValueError:
        # Unborn repositories and packets from another repository cannot supply a local lesson scope.
        return {}
    backends = {route["tool"] for route in routes}
    if len(backends) == 1:
        scope["applicability"]["backend"] = backends.pop()
    return scope


def freeze_repo_view(directory: Path, repo: Path, request: dict) -> dict:
    artifacts = directory / "artifacts"
    artifacts.mkdir(mode=0o700, exist_ok=True)
    if os.name == "posix":
        artifacts.chmod(0o700)
    try:
        view = repo_views.materialize_repo_view(repo, request["commit"], artifacts / "repo", paths=request.get("paths"))
    except ValueError as error:
        raise ValueError(f"Cannot freeze repo_view at {request['commit']} in the project repository: {error}") from error
    write_immutable_record(artifacts / "repo-view.json", view)
    return {"commit": view["commit"], "sha256": canonical_sha256(view)}


def _apply_fs_sensitivity(
    context: dict[str, Any],
    repo: Path,
    inputs: dict[str, Any],
    evidence_files: tuple[Path, ...],
    *,
    workspace_dir: Path | None = None,
) -> None:
    root_ci, ci_dirs, unicode_norm = _detect_fs_sensitivity(
        repo, inputs, evidence_files, workspace_dir=workspace_dir,
    )
    if root_ci:
        context["case_insensitive_fs"] = True
    if ci_dirs:
        context["case_insensitive_dirs"] = ci_dirs
    if unicode_norm and not root_ci:
        context["unicode_normalization_insensitive"] = True
