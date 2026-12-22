"""Verify branch, index and ignored paths and protect abandoned commits through rollback."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.storage import git
from ergora.storage.assets import canonical_json_bytes, parse_json, read_regular_bytes, write_atomic_bytes
from ergora.storage.git import offline_git_command
from ergora.storage.git_repository import verify_ref_namespace_no_links, verify_worktree_git_dirs

_IN_PROGRESS_GIT_MARKERS: tuple[str, ...] = (
    "MERGE_HEAD",
    "REBASE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "BISECT_LOG",
    "rebase-merge",
    "rebase-apply",
)


@dataclass(frozen=True)
class WorkspaceRollbackRequest:
    """Parameters for an atomic, non-destructive host Git workspace rollback."""

    target_head: str
    run_id: str
    from_round: int
    decision_id: str
    expected_identity: dict[str, Any] | None = None
    to_round: int | None = None
    intent_dir: Path | None = None
    expected_abandoned_head: str | None = None
    expected_branch: str | None = None


@dataclass(frozen=True)
class RollbackGitResult:
    """Verified outcome of resetting a workspace to a historical commit."""

    target_head: str
    abandoned_ref: str
    abandoned_head: str


_FALSE_GIT_BOOLS = frozenset({"false", "0", "no", "off"})
_MAX_ROLLBACK_CONFIG_BYTES = 256 * 1024


def rollback_intent_path(run_dir: Path, decision_id: str) -> Path:
    """Return the host-owned pre-reset rollback intent file path for a decision."""
    return run_dir / f"rollback-intent-{decision_id}.json"


def has_pending_rollback_intent(run_dir: Path, decision_id: str) -> bool:
    """Return True if an uncommitted pre-reset rollback intent file exists for decision_id."""
    return bool(ws_identity._RUN_ID_RE.fullmatch(decision_id)) and os.path.lexists(rollback_intent_path(run_dir, decision_id))


def clear_rollback_intent(run_dir: Path, decision_id: str) -> None:
    """Best-effort cleanup of a committed or aborted rollback intent receipt."""
    if not ws_identity._RUN_ID_RE.fullmatch(decision_id):
        return
    with suppress(OSError):
        rollback_intent_path(run_dir, decision_id).unlink(missing_ok=True)


def _run_real_git(
    workspace: Path,
    git_dirs: tuple[Path, Path, Path],
    args: list[str],
    *,
    max_bytes: int = 4096,
    pin_worktree_flags: bool = True,
) -> tuple[bool, str, bool, str]:
    """Run a hardened offline Git command pinned to verified GIT_DIR and GIT_WORK_TREE."""
    worktree_root, real_git_dir, _ = git_dirs
    try:
        command, env = offline_git_command(workspace, *args, sanitized_env=True)
        if pin_worktree_flags:
            command = [
                command[0],
                "-c", "core.bare=false",
                "-c", "core.sparseCheckout=false",
                "-c", "core.logAllRefUpdates=false",
                *command[1:],
            ]
        env["GIT_DIR"] = str(real_git_dir)
        env["GIT_WORK_TREE"] = str(worktree_root)
        return git.run_bounded(command, env, git.GitLimits(max_bytes)).text(lossless=True)
    except subprocess.TimeoutExpired:
        return False, "", False, f"git {args[0]}: git command timed out"
    except (OSError, ValueError) as error:
        return False, "", False, str(error)


def _validate_rollback_config_entry(scope: str, entry: str, purpose: str) -> None:
    if scope == "command":
        return
    key, sep, val = entry.partition("\n")
    norm_key = key.strip().lower()
    if norm_key == "core.worktree":
        raise ValueError(f"Refusing {purpose}: repository/worktree config sets core.worktree")
    if norm_key in ("core.bare", "core.sparsecheckout") and (not sep or val.strip().lower() not in _FALSE_GIT_BOOLS):
        raise ValueError(f"Refusing {purpose}: repository/worktree config enables {norm_key}")
    if norm_key.startswith("filter.") and norm_key.rsplit(".", 1)[-1] in ("clean", "smudge", "process"):
        raise ValueError(f"Refusing {purpose}: repository/worktree config defines Git filter {key!r}")


def _check_rollback_git_config(workspace: Path, git_dirs: tuple[Path, Path, Path], purpose: str) -> None:
    ok, out, truncated, err = _run_real_git(
        workspace,
        git_dirs,
        ["config", "--show-scope", "--includes", "--null", "--list"],
        max_bytes=_MAX_ROLLBACK_CONFIG_BYTES,
        pin_worktree_flags=False,
    )
    if truncated:
        raise ValueError("Workspace Git config inspection exceeded safety bound")
    if not ok:
        raise ValueError(f"Could not inspect workspace Git config: {err or 'git config failed'}")
    tokens = out[:-1].split("\0") if out.endswith("\0") else (out.split("\0") if out else [])
    if len(tokens) % 2 != 0:
        raise ValueError("Malformed workspace Git config inspection output")
    for idx in range(0, len(tokens), 2):
        _validate_rollback_config_entry(tokens[idx], tokens[idx + 1], purpose)


def _check_index_flags_clean(workspace: Path, git_dirs: tuple[Path, Path, Path], purpose: str) -> None:
    ok, out, truncated, err = _run_real_git(
        workspace,
        git_dirs,
        ["ls-files", "-v", "-z"],
        max_bytes=8 * 1024 * 1024,
    )
    if not ok or truncated:
        raise ValueError(f"Could not inspect workspace Git index flags: {err or 'output exceeded safety limit'}")
    for entry in out.split("\0"):
        if not entry:
            continue
        if len(entry) < 2 or entry[1] != " " or entry[0] != "H":
            raise ValueError(
                f"Refusing {purpose}: workspace Git index contains assume-unchanged, skip-worktree, or non-standard entries"
            )


def _path_parent_prefixes(paths: set[str]) -> set[str]:
    prefixes: set[str] = set()
    for rel in paths:
        parts = rel.split("/")
        for depth in range(1, len(parts)):
            prefixes.add("/".join(parts[:depth]))
    return prefixes


def _scan_scoped_ignored_dir(
    workspace: Path,
    git_dirs: tuple[Path, Path, Path],
    raw_dir: str,
    tracked_sets: tuple[set[str], set[str]],
    norm: Callable[[str], str],
) -> set[str]:
    norm_tracked, tracked_parents = tracked_sets
    if os.path.lexists(workspace / raw_dir / ".git"):
        return {norm(raw_dir)}
    ok, out, truncated, err = _run_real_git(
        workspace,
        git_dirs,
        ["ls-files", "--others", "--ignored", "--exclude-standard", "-z", "--", raw_dir],
        max_bytes=8 * 1024 * 1024,
    )
    if not ok or truncated:
        raise ValueError(f"Could not inspect ignored files under {raw_dir!r}: {err or 'output exceeded safety limit'}")
    hits: set[str] = set()
    for item in out.split("\0"):
        if not item:
            continue
        rel = norm(item.rstrip("/"))
        if rel in norm_tracked or rel in tracked_parents or (_path_parent_prefixes({rel}) & norm_tracked):
            hits.add(rel)
    return hits


def _check_ignored_target_collisions(
    workspace: Path,
    git_dirs: tuple[Path, Path, Path],
    target_head: str,
) -> None:
    tree_ok, tree_out, tree_trunc, tree_err = _run_real_git(
        workspace,
        git_dirs,
        ["ls-tree", "-r", "--name-only", "-z", target_head],
        max_bytes=8 * 1024 * 1024,
    )
    if not tree_ok or tree_trunc:
        raise ValueError(f"Could not inspect target commit tree {target_head[:12]}: {tree_err or 'output exceeded limit'}")
    tracked = {item for item in tree_out.split("\0") if item}
    if not tracked:
        return
    ok, ignored_out, ignored_trunc, err = _run_real_git(
        workspace,
        git_dirs,
        ["ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z"],
        max_bytes=8 * 1024 * 1024,
    )
    if not ok or ignored_trunc:
        raise ValueError(f"Could not inspect ignored workspace files: {err or 'output exceeded safety limit'}")
    raw_ignored = [item for item in ignored_out.split("\0") if item]
    if not raw_ignored:
        return
    norm = (lambda p: p.lower()) if sys.platform in ("win32", "darwin") else (lambda p: p)
    norm_tracked = {norm(p) for p in tracked}
    tracked_parents = _path_parent_prefixes(norm_tracked)
    norm_files = {norm(item) for item in raw_ignored if not item.endswith("/")}
    collisions = (
        (norm_files & norm_tracked)
        | (norm_files & tracked_parents)
        | (_path_parent_prefixes(norm_files) & norm_tracked)
    )
    for item in raw_ignored:
        if not item.endswith("/"):
            continue
        raw_dir = item.rstrip("/")
        norm_dir = norm(raw_dir)
        if norm_dir in norm_tracked or (_path_parent_prefixes({norm_dir}) & norm_tracked):
            collisions.add(norm_dir)
        elif norm_dir in tracked_parents:
            collisions.update(
                _scan_scoped_ignored_dir(workspace, git_dirs, raw_dir, (norm_tracked, tracked_parents), norm)
            )
    if collisions:
        sample = ", ".join(sorted(collisions)[:5])
        raise ValueError(
            f"Refusing rollback: ignored untracked file(s) would be overwritten by target commit {target_head[:12]}: {sample}"
        )


def _check_workspace_clean(
    workspace: Path,
    git_dirs: tuple[Path, Path, Path],
    *,
    target_head: str | None = None,
    check_untracked: bool = True,
    purpose: str = "rollback",
) -> None:
    _, real_git_dir, _ = git_dirs
    for marker in _IN_PROGRESS_GIT_MARKERS:
        if os.path.lexists(real_git_dir / marker):
            raise ValueError(f"Refusing {purpose} while Git operation is in progress ({marker} present)")
    _check_rollback_git_config(workspace, git_dirs, purpose)
    untracked_flag = "--untracked-files=all" if check_untracked else "--untracked-files=no"
    ok, out, truncated, err = ws_identity._run_git(
        workspace,
        ["status", "--porcelain", untracked_flag],
        max_bytes=65_536,
    )
    if not ok:
        raise ValueError(f"Could not inspect workspace git status: {err or 'git status failed'}")
    if truncated or out.strip():
        raise ValueError(
            f"Refusing {purpose} on dirty workspace working tree; commit, stash, or remove uncommitted and untracked changes first"
        )
    _check_index_flags_clean(workspace, git_dirs, purpose)
    if target_head is not None:
        _check_ignored_target_collisions(workspace, git_dirs, target_head)


def verify_workspace_clean_for_admission(workspace: Path) -> None:
    """Verify via sanitized Git status that a workspace-authorized tree is clean before dispatching any leaf."""
    git_dirs = verify_worktree_git_dirs(workspace)
    _check_workspace_clean(
        workspace,
        git_dirs,
        check_untracked=True,
        purpose="workspace admission",
    )


def verify_commit_exists(workspace: Path, oid: str | None, *, label: str) -> str:
    if not isinstance(oid, str) or not ws_identity._HEX_HASH_RE.fullmatch(oid):
        raise ValueError(f"{label} must be a valid lowercase hex commit OID, got {oid!r}")
    ok, out, truncated, err = ws_identity._run_git(
        workspace,
        ["rev-parse", "--verify", f"{oid}^{{commit}}"],
        max_bytes=256,
    )
    if not ok or truncated or out.strip() != oid:
        raise ValueError(f"{label} commit {oid!r} does not exist in workspace repository: {err or 'not a commit'}")
    return oid


def workspace_branch(workspace: Path) -> str:
    return _verify_rollback_head_ref(verify_worktree_git_dirs(workspace))


def verify_trial_workspace(workspace: Path, context: dict, expected_head: str) -> dict:
    """Check the admitted branch and clean commit while the caller holds workspace_lock."""
    identity = ws_identity.verify_workspace_identity(workspace, context["workspace_identity"], check_git_root=True)
    dirs = verify_worktree_git_dirs(workspace)
    if _verify_rollback_head_ref(dirs) != context["workspace_branch"]:
        raise ValueError("Workspace branch changed since admission")
    actual_head = _verified_real_git_head(workspace, dirs, label="Workspace HEAD")
    if actual_head != expected_head:
        raise ValueError(
            f"Workspace HEAD differs from the expected trial commit (expected {expected_head}, observed {actual_head})"
        )
    _check_workspace_clean(workspace, dirs, purpose="trial verification")
    return identity


def _verify_rollback_head_ref(git_dirs: tuple[Path, Path, Path]) -> str:
    _, real_git_dir, _ = git_dirs
    raw_head = read_regular_bytes(real_git_dir / "HEAD", max_bytes=4096).decode("utf-8", errors="strict").strip()
    if raw_head.startswith("ref:"):
        ref_name = raw_head[4:].strip()
        if not ref_name.startswith("refs/heads/"):
            raise ValueError(
                f"Refusing rollback: symbolic HEAD must point to refs/heads/* or be detached, got {ref_name!r}"
            )
    elif not ws_identity._HEX_HASH_RE.fullmatch(raw_head):
        raise ValueError(f"Refusing rollback: malformed workspace HEAD {raw_head!r}")
    return raw_head if raw_head.startswith("ref:") else "detached"


def _verified_real_git_head(workspace: Path, git_dirs: tuple[Path, Path, Path], *, label: str) -> str:
    ok, out, truncated, err = _run_real_git(
        workspace, git_dirs, ["rev-parse", "--verify", "HEAD^{commit}"], max_bytes=256,
    )
    real_oid = out.strip()
    if not ok or truncated or not ws_identity._HEX_HASH_RE.fullmatch(real_oid):
        raise ValueError(f"{label} could not be resolved by Git: {err or real_oid!r}")
    pure_oid = ws_identity.git_head(workspace)
    if pure_oid != real_oid:
        raise ValueError(f"{label} mismatch between Git ({real_oid[:12]}) and pure-Python HEAD ({pure_oid!r})")
    return real_oid


def _inspect_existing_ref(
    workspace: Path,
    git_dirs: tuple[Path, Path, Path],
    ref: str,
) -> tuple[bool, str | None]:
    ok, out, truncated, err = _run_real_git(
        workspace,
        git_dirs,
        ["for-each-ref", "--format=%(objectname)\t%(objecttype)\t%(symref)\t%(refname)", "--", ref],
        max_bytes=8192,
    )
    if not ok:
        raise ValueError(f"Could not inspect existing Git ref {ref}: {err or 'for-each-ref failed'}")
    if truncated:
        return True, None
    lines = [line for line in out.splitlines() if line]
    if not lines:
        return False, None
    if len(lines) == 1:
        parts = lines[0].split("\t")
        if len(parts) == 4:
            oid, obj_type, symref, name = parts
            if not symref and obj_type == "commit" and name == ref and ws_identity._HEX_HASH_RE.fullmatch(oid):
                return True, oid
    return True, None


def _verify_direct_commit_ref(
    workspace: Path,
    git_dirs: tuple[Path, Path, Path],
    abandoned_ref: str,
    tip_sha: str,
) -> None:
    occupied, direct_oid = _inspect_existing_ref(workspace, git_dirs, abandoned_ref)
    if not occupied or direct_oid != tip_sha:
        raise ValueError(f"Abandoned ref {abandoned_ref} is not a direct commit ref matching {tip_sha[:12]}")
    ver_ok, ver_out, ver_trunc, ver_err = _run_real_git(
        workspace,
        git_dirs,
        ["rev-parse", "--verify", f"{abandoned_ref}^{{commit}}"],
        max_bytes=256,
    )
    if not ver_ok or ver_trunc or ver_out.strip() != tip_sha:
        raise ValueError(f"Abandoned ref {abandoned_ref} failed verification: {ver_err or ver_out.strip()!r}")


def _verify_ref_no_links(git_dirs: tuple[Path, Path, Path], abandoned_ref: str) -> None:
    _, real_git_dir, common_git_dir = git_dirs
    verify_ref_namespace_no_links(common_git_dir, abandoned_ref)
    if real_git_dir != common_git_dir:
        verify_ref_namespace_no_links(real_git_dir, abandoned_ref)


def _load_rollback_intent(request: WorkspaceRollbackRequest) -> dict[str, Any] | None:
    if request.intent_dir is None:
        return None
    path = rollback_intent_path(request.intent_dir, request.decision_id)
    if not os.path.lexists(path):
        return None
    raw = read_regular_bytes(path, max_bytes=8192)
    doc = parse_json(raw.decode("utf-8"), f"rollback intent {request.decision_id}", finite=True, bounded=True)
    if not isinstance(doc, dict):
        raise ValueError("Corrupted rollback intent receipt")
    ref = doc.get("abandoned_ref")
    abandoned_head = doc.get("abandoned_head")
    if (
        doc.get("schema_version") != 1
        or doc.get("run_id") != request.run_id
        or doc.get("decision_id") != request.decision_id
        or doc.get("from_round") != request.from_round
        or doc.get("to_round") != request.to_round
        or doc.get("target_head") != request.target_head
        or not isinstance(ref, str)
        or not ref.startswith(f"refs/ergora/abandoned/{request.run_id}/")
        or (request.expected_abandoned_head is not None and request.expected_abandoned_head != abandoned_head)
        or not isinstance(abandoned_head, str)
        or not ws_identity._HEX_HASH_RE.fullmatch(abandoned_head)
    ):
        raise ValueError(f"Pending rollback intent for decision {request.decision_id!r} conflicts with requested target")
    return doc


def _write_rollback_intent(request: WorkspaceRollbackRequest, abandoned_ref: str, abandoned_head: str) -> None:
    if request.intent_dir is None:
        return
    payload = {
        "schema_version": 1,
        "run_id": request.run_id,
        "decision_id": request.decision_id,
        "from_round": request.from_round,
        "to_round": request.to_round,
        "target_head": request.target_head,
        "abandoned_ref": abandoned_ref,
        "abandoned_head": abandoned_head,
    }
    write_atomic_bytes(
        rollback_intent_path(request.intent_dir, request.decision_id),
        canonical_json_bytes(payload) + b"\n",
        mode=0o600,
    )


def _recover_from_rollback_intent(
    workspace: Path,
    git_dirs: tuple[Path, Path, Path],
    intent: dict[str, Any],
    tip_sha: str,
    target_head: str,
) -> RollbackGitResult | None:
    ref = str(intent["abandoned_ref"])
    abandoned_head = str(intent["abandoned_head"])
    _verify_ref_no_links(git_dirs, ref)
    occupied, existing_oid = _inspect_existing_ref(workspace, git_dirs, ref)
    if tip_sha == target_head:
        if occupied and existing_oid == abandoned_head:
            _verify_direct_commit_ref(workspace, git_dirs, ref, abandoned_head)
            return RollbackGitResult(target_head=target_head, abandoned_ref=ref, abandoned_head=abandoned_head)
        if not occupied and tip_sha == abandoned_head:
            return None
        raise ValueError(f"Pending rollback intent ref {ref} is missing or disagrees with recorded abandoned_head")
    if tip_sha != abandoned_head:
        raise ValueError("Workspace HEAD diverged from pending rollback intent")
    return None


def _select_abandoned_ref(
    workspace: Path,
    git_dirs: tuple[Path, Path, Path],
    request: WorkspaceRollbackRequest,
    heads: tuple[str, str],
    preferred_ref: str | None = None,
) -> tuple[str, bool]:
    tip_sha, target_head = heads
    if preferred_ref is not None:
        occupied, existing_oid = _inspect_existing_ref(workspace, git_dirs, preferred_ref)
        if occupied and existing_oid == tip_sha:
            _verify_direct_commit_ref(workspace, git_dirs, preferred_ref, tip_sha)
            return preferred_ref, False
        if occupied:
            raise ValueError(f"Immutable abandoned ref already exists with different commit: {preferred_ref}")
        return preferred_ref, True
    primary = f"refs/ergora/abandoned/{request.run_id}/r{request.from_round}"
    occupied, existing_oid = _inspect_existing_ref(workspace, git_dirs, primary)
    if occupied and existing_oid == tip_sha:
        _verify_direct_commit_ref(workspace, git_dirs, primary, tip_sha)
        return primary, False
    if not occupied:
        return primary, True
    if tip_sha == target_head:
        raise ValueError(
            f"Refusing ambiguous rollback: {primary} already exists while workspace HEAD is already at target "
            f"{target_head[:12]} without a matching rollback intent receipt"
        )
    candidate = f"{primary}-{request.decision_id[:8]}"
    cand_occupied, cand_oid = _inspect_existing_ref(workspace, git_dirs, candidate)
    if cand_occupied and cand_oid == tip_sha:
        _verify_direct_commit_ref(workspace, git_dirs, candidate, tip_sha)
        return candidate, False
    if cand_occupied:
        raise ValueError(f"Immutable abandoned ref already exists: {candidate}")
    return candidate, True


def _create_commit_ref_atomic(
    workspace: Path,
    git_dirs: tuple[Path, Path, Path],
    abandoned_ref: str,
    tip_sha: str,
) -> None:
    _verify_ref_no_links(git_dirs, abandoned_ref)
    zero_oid = "0" * len(tip_sha)
    ok, _, _, err = _run_real_git(
        workspace,
        git_dirs,
        ["update-ref", "--no-deref", abandoned_ref, tip_sha, zero_oid],
        max_bytes=512,
    )
    if not ok:
        raise ValueError(f"Could not create immutable abandoned ref {abandoned_ref}: {err or 'update-ref failed'}")
    _verify_direct_commit_ref(workspace, git_dirs, abandoned_ref, tip_sha)


def trial_pin(workspace: Path, ref: str, commit: str, *, create: bool = False) -> None:
    """An orphan pin may be reused only at its original direct commit. Never overwrite refs."""
    if (not ref.startswith("refs/ergora/trials/") or not ws_identity._HEX_HASH_RE.fullmatch(commit)
            or any(part in ("", ".", "..") for part in ref.split("/"))):
        raise ValueError("Invalid trial pin identity")
    dirs = verify_worktree_git_dirs(workspace)
    _verify_ref_no_links(dirs, ref)
    occupied, oid = _inspect_existing_ref(workspace, dirs, ref)
    if not occupied and create:
        _create_commit_ref_atomic(workspace, dirs, ref, commit)
    elif oid != commit:
        raise ValueError(f"Missing or conflicting trial pin {ref}")
    else:
        _verify_direct_commit_ref(workspace, dirs, ref, commit)


def _ensure_abandoned_ref_with_intent(
    workspace: Path,
    git_dirs: tuple[Path, Path, Path],
    request: WorkspaceRollbackRequest,
    heads: tuple[str, str],
) -> str | RollbackGitResult:
    tip_sha, target_head = heads
    intent = _load_rollback_intent(request)
    preferred_ref: str | None = None
    if intent is not None:
        _check_workspace_clean(workspace, git_dirs, check_untracked=request.expected_abandoned_head is not None)
        recovered = _recover_from_rollback_intent(workspace, git_dirs, intent, tip_sha, target_head)
        if recovered is not None:
            return recovered
        preferred_ref = str(intent["abandoned_ref"])
    if request.expected_abandoned_head is not None and request.expected_abandoned_head != tip_sha:
        raise ValueError("Workspace HEAD differs from the expected abandoned commit")
    _check_workspace_clean(workspace, git_dirs, target_head=target_head, check_untracked=True)
    abandoned_ref, needs_create = _select_abandoned_ref(
        workspace, git_dirs, request, heads, preferred_ref=preferred_ref,
    )
    _verify_ref_no_links(git_dirs, abandoned_ref)
    if intent is None:
        _write_rollback_intent(request, abandoned_ref, tip_sha)
    if needs_create:
        try:
            _create_commit_ref_atomic(workspace, git_dirs, abandoned_ref, tip_sha)
        except Exception:
            if intent is None and request.intent_dir is not None:
                clear_rollback_intent(request.intent_dir, request.decision_id)
            raise
    return abandoned_ref


def rollback_workspace_to_commit(
    workspace: Path,
    request: WorkspaceRollbackRequest,
) -> RollbackGitResult:
    """Fail-closed host Git rollback: verify worktree + clean tree + commit, save immutable abandoned ref, then reset."""
    if not ws_identity._RUN_ID_RE.fullmatch(request.run_id) or not ws_identity._RUN_ID_RE.fullmatch(request.decision_id) or len(request.decision_id) < 8:
        raise ValueError("Invalid run_id or decision_id for rollback ref naming")
    if type(request.from_round) is not int or request.from_round < 1:
        raise ValueError(f"Invalid rollback source round: {request.from_round!r}")
    with ws_identity.workspace_lock(workspace):
        ws_identity.verify_workspace_identity(workspace, expected=request.expected_identity, check_git_root=True)
        git_dirs = verify_worktree_git_dirs(workspace)
        branch = _verify_rollback_head_ref(git_dirs)
        if request.expected_branch is not None and request.expected_branch != branch:
            raise ValueError("Workspace branch changed since admission")
        tip_sha = _verified_real_git_head(workspace, git_dirs, label="Current workspace HEAD")
        target_head = verify_commit_exists(workspace, request.target_head, label="Verified rollback round_end_head")
        ref_or_result = _ensure_abandoned_ref_with_intent(workspace, git_dirs, request, (tip_sha, target_head))
        if isinstance(ref_or_result, RollbackGitResult):
            return ref_or_result
        abandoned_ref = ref_or_result
        if request.expected_abandoned_head is not None:
            if (_verify_rollback_head_ref(git_dirs) != branch
                    or _verified_real_git_head(workspace, git_dirs, label="Pre-reset HEAD") != tip_sha):
                raise ValueError("Workspace HEAD changed before restoration")
            _check_workspace_clean(workspace, git_dirs, target_head=target_head)
        ok, _, _, err = _run_real_git(workspace, git_dirs, ["reset", "--hard", target_head], max_bytes=4096)
        if not ok:
            raise ValueError(f"Workspace git reset --hard {target_head} failed: {err or 'reset failed'}")
        post_head = _verified_real_git_head(workspace, git_dirs, label="Post-rollback workspace HEAD")
        if post_head != target_head:
            raise ValueError(f"Post-rollback workspace HEAD {post_head!r} differs from target {target_head!r}")
        _verify_direct_commit_ref(workspace, git_dirs, abandoned_ref, tip_sha)
        _check_workspace_clean(workspace, git_dirs, check_untracked=request.expected_abandoned_head is not None)
        return RollbackGitResult(target_head=target_head, abandoned_ref=abandoned_ref, abandoned_head=tip_sha)
