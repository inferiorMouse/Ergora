"""Offline, bounded Git objects shared by formal and advisory source readers."""

import hashlib
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import BinaryIO, NamedTuple

_SANITIZED_GIT_ENV_KEYS = (
    "PATH", "LANG", "LC_ALL", "TZ", "TMPDIR", "TEMP", "TMP",
    "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT",
)
_MAX_LOCAL_CONFIG_BYTES = 256 * 1024
_MAX_LOCAL_CONFIG_STDERR_BYTES = 16 * 1024
_COMMIT_OID_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_REF_FORBIDDEN_CHARS = frozenset(" ~^:?*[\\")
_DEFAULT_TRUSTED_POSIX_PATHS = (
    "/usr/bin", "/bin", "/usr/local/bin", "/opt/homebrew/bin", "/opt/local/bin", "/run/current-system/sw/bin",
)
_HELPER_FALSE_KEYS = frozenset({
    "core.fsmonitor", "core.untrackedcache", "diff.cachetextconv", "status.submodulesummary", "submodule.recurse",
})
_HELPER_CORE_OVERRIDES = {
    "hookspath": os.devnull, "attributesfile": os.devnull, "excludesfile": os.devnull, "pager": "cat",
    "editor": "false", "sshcommand": "false", "askpass": "false", "gitproxy": "", "alternaterefscommand": "",
    "protectntfs": "true", "protecthfs": "true",
}
_PER_WORKTREE_REF_PREFIXES = ("refs/bisect/", "refs/worktree/", "refs/rewritten/")


def _is_valid_git_ref_name(ref_name: str) -> bool:
    """Validate Git symbolic ref syntax (git check-ref-format rules) while allowing UTF-8 ref names."""
    if not ref_name.startswith("refs/") or len(ref_name) <= len("refs/"):
        return False
    if ref_name.endswith(("/", ".")) or ".." in ref_name or "@{" in ref_name or "//" in ref_name:
        return False
    for ch in ref_name:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or ch in _REF_FORBIDDEN_CHARS:
            return False
    components = ref_name.split("/")
    for comp in components[1:]:
        if not comp or comp.startswith(".") or comp.endswith(".lock") or comp == "@":
            return False
    return True


def _trusted_system_git_dirs() -> tuple[str, ...]:
    if os.name == "nt":
        candidates: list[str] = []
        for env_key, rel in (
            ("ProgramFiles", ("Git", "cmd")),
            ("ProgramFiles", ("Git", "bin")),
            ("ProgramFiles(x86)", ("Git", "cmd")),
            ("ProgramFiles(x86)", ("Git", "bin")),
            ("LocalAppData", ("Programs", "Git", "cmd")),
            ("LocalAppData", ("Programs", "Git", "bin")),
            ("SYSTEMROOT", ("System32",)),
            ("WINDIR", ("System32",)),
        ):
            root = os.environ.get(env_key, "")
            if root and os.path.isabs(root):
                candidate = os.path.join(root, *rel)
                if candidate not in candidates and os.path.isdir(candidate):
                    candidates.append(candidate)
        return tuple(candidates)
    return tuple(entry for entry in _DEFAULT_TRUSTED_POSIX_PATHS if os.path.isdir(entry))


def _normalize_excluded_roots(excluded_roots: tuple[Path, ...]) -> tuple[Path, ...]:
    resolved: list[Path] = []
    for root in excluded_roots:
        try:
            item = root.resolve()
        except OSError:
            item = root.absolute()
        if item not in resolved:
            resolved.append(item)
    return tuple(resolved)


def _path_overlaps_excluded(candidate: Path, excluded_roots: tuple[Path, ...]) -> bool:
    forms = {candidate.absolute()}
    with suppress(OSError):
        forms.add(candidate.resolve())
    return any(form.is_relative_to(ex) or ex.is_relative_to(form) for form in forms for ex in excluded_roots)


def _dir_is_safe_executable_parent(directory: str, excluded_roots: tuple[Path, ...]) -> bool:
    if not directory or not os.path.isabs(directory) or not os.path.isdir(directory):
        return False
    dir_path = Path(directory)
    if _path_overlaps_excluded(dir_path, excluded_roots):
        return False
    if os.name != "nt":
        try:
            st = os.stat(directory)
        except OSError:
            return False
        if st.st_mode & stat.S_IWOTH:
            return False
    return True


def _discover_trusted_git(
    *,
    excluded_roots: tuple[Path, ...] = (),
    fallback_path: str | None = None,
    name: str = "git",
) -> str | None:
    """Resolve git from independently trusted system directories before considering sanitized PATH."""
    excluded = _normalize_excluded_roots(excluded_roots)
    trusted_dirs = [d for d in _trusted_system_git_dirs() if _dir_is_safe_executable_parent(d, excluded)]
    extra_dirs = [entry for entry in (fallback_path or "").split(os.pathsep)
                  if entry not in trusted_dirs and _dir_is_safe_executable_parent(entry, excluded)]
    search_groups = (trusted_dirs, extra_dirs)
    for group in search_groups:
        if not group:
            continue
        located = shutil.which(name, path=os.pathsep.join(group))
        if not located or not os.path.isabs(located):
            continue
        loc_path = Path(located)
        if _path_overlaps_excluded(loc_path, excluded):
            continue
        if os.name != "nt":
            try:
                st = os.stat(loc_path)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or (st.st_mode & stat.S_IWOTH):
                continue
        return located
    return None


# Pin the trusted system Git installation once at module import, before any workspace writer runs.
_PINNED_SYSTEM_GIT: str | None = _discover_trusted_git(fallback_path=os.environ.get("PATH", ""))


def _sanitize_path_var(
    raw_path: str,
    *,
    excluded_roots: tuple[Path, ...] = (),
    system_only: bool = False,
) -> str:
    """Drop empty, relative, or workspace-overlapping PATH entries; never emit empty PATH."""
    excluded = _normalize_excluded_roots(excluded_roots)
    trusted_sys = [d for d in _trusted_system_git_dirs() if _dir_is_safe_executable_parent(d, excluded)]
    parts: list[str] = list(trusted_sys)
    if not system_only or not parts:
        for entry in raw_path.split(os.pathsep):
            if entry and entry not in parts and _dir_is_safe_executable_parent(entry, excluded):
                parts.append(entry)
    if not parts:
        raise ValueError("No trusted absolute PATH directories available for git execution")
    return os.pathsep.join(parts)


def _sanitized_git_env(*, sanitized_env: bool, excluded_roots: tuple[Path, ...] = ()) -> dict[str, str]:
    if sanitized_env:
        env = {key: value for key in _SANITIZED_GIT_ENV_KEYS if (value := os.environ.get(key))}
        env["PATH"] = _sanitize_path_var(env.get("PATH", ""), excluded_roots=excluded_roots, system_only=True)
        env["HOME"] = os.devnull
        return env
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    if "PATH" in env:
        env["PATH"] = _sanitize_path_var(env["PATH"], excluded_roots=excluded_roots, system_only=False)
    return env


def _resolve_git_executable(
    git: str,
    env: dict[str, str],
    *,
    excluded_roots: tuple[Path, ...] = (),
) -> str:
    """Pin git to an independently trusted absolute executable outside candidate-writable roots."""
    if not isinstance(git, str) or not git.strip():
        raise ValueError("Git executable must be a non-empty string")
    excluded = _normalize_excluded_roots(excluded_roots)
    if os.path.isabs(git):
        if _path_overlaps_excluded(Path(git), excluded):
            raise ValueError(f"Refusing git executable overlapping excluded repository root: {git!r}")
        return git
    if Path(git).name != git:
        raise ValueError(f"Refusing relative git executable path: {git!r}")
    if git.lower() in ("git", "git.exe") and _PINNED_SYSTEM_GIT:
        pinned_path = Path(_PINNED_SYSTEM_GIT)
        if _path_overlaps_excluded(pinned_path, excluded):
            raise ValueError(f"Pinned git executable overlaps excluded repository root: {_PINNED_SYSTEM_GIT!r}")
        if pinned_path.is_file():
            return _PINNED_SYSTEM_GIT
    resolved = _discover_trusted_git(excluded_roots=excluded, fallback_path=env.get("PATH") or "", name=git)
    if not resolved or not os.path.isabs(resolved):
        raise ValueError(f"Unable to locate trusted git executable {git!r} outside excluded roots")
    return resolved


def _drain_bounded_pipe(pipe: BinaryIO, limit: int, out_buf: list[bytes], overflow: list[bool]) -> None:
    with pipe, suppress(OSError):
        while chunk := pipe.read(8192):
            limit -= len(chunk)
            if limit < 0:
                overflow[0] = True
                break
            out_buf.append(chunk)


def _neutralize_value_for_key(key: str) -> str | None:
    dot1 = key.find(".")
    if dot1 <= 0:
        return None
    dot_last = key.rfind(".")
    section = key[:dot1].lower()
    variable = key[dot_last + 1 :].lower()
    full_lower = key.lower()
    if full_lower in _HELPER_FALSE_KEYS or (section == "diff" and variable == "cachetextconv"):
        return "false"
    if section == "core" and variable in _HELPER_CORE_OVERRIDES:
        return _HELPER_CORE_OVERRIDES[variable]
    if (
        (section == "filter" and variable in ("clean", "smudge", "process"))
        or (section == "diff" and variable in ("external", "command", "textconv"))
        or (section == "merge" and variable == "driver")
        or (section == "credential" and variable in ("helper", "askpass"))
        or (section == "uploadpack" and variable == "packobjectshook")
        or (section == "gpg" and variable == "program")
        or (section == "sequence" and variable == "editor")
        or (section in ("difftool", "mergetool", "browser") and variable == "cmd")
        or section in ("alias", "sendemail")
    ):
        return ""
    return None


def _apply_git_config_env(env: dict[str, str], entries: Sequence[tuple[str, str]]) -> None:
    if not entries:
        return
    raw_count = env.get("GIT_CONFIG_COUNT")
    idx = int(raw_count) if raw_count is not None and raw_count.isdigit() else 0
    for key, value in entries:
        env[f"GIT_CONFIG_KEY_{idx}"] = key
        env[f"GIT_CONFIG_VALUE_{idx}"] = value
        idx += 1
    env["GIT_CONFIG_COUNT"] = str(idx)


def _local_helper_overrides(
    repository: Path | str,
    *,
    git: str,
    env: dict[str, str],
    deadline: float | None = None,
    stop_check: Callable[[], bool] | None = None,
) -> list[tuple[str, str]]:
    """Read repo-local/worktree Git config with bounded streaming and neutralize every external helper key."""
    repo_path = Path(repository)
    if not repo_path.exists():
        return []
    probe_cmd = [git, "--no-pager", "--no-replace-objects", "-C", str(repo_path), "config", "--includes", "--list", "--null"]
    try:
        proc = subprocess.Popen(probe_cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as exc:
        raise ValueError(f"Failed to start safe git configuration probe: {exc}") from exc
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    out_over = [False]
    err_over = [False]
    t_out = threading.Thread(target=_drain_bounded_pipe, args=(proc.stdout, _MAX_LOCAL_CONFIG_BYTES, out_chunks, out_over), daemon=True)
    t_err = threading.Thread(target=_drain_bounded_pipe, args=(proc.stderr, _MAX_LOCAL_CONFIG_STDERR_BYTES, err_chunks, err_over), daemon=True)
    t_out.start()
    t_err.start()
    limit_time = min(time.monotonic() + 5.0, deadline) if deadline is not None else time.monotonic() + 5.0
    aborted_reason: str | None = None
    while proc.poll() is None:
        if out_over[0] or err_over[0]:
            aborted_reason = "Local git configuration exceeds safe inspection limit"
            break
        if stop_check is not None and stop_check():
            aborted_reason = "Git configuration probe stopped by operator"
            break
        if time.monotonic() >= limit_time:
            aborted_reason = "Timed out inspecting local git configuration safely"
            break
        time.sleep(0.01)
    if aborted_reason is not None:
        with suppress(OSError):
            proc.kill()
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=1.0)
        except OSError:
            pass
    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)
    if aborted_reason is not None:
        raise ValueError(aborted_reason)
    if out_over[0] or err_over[0]:
        raise ValueError("Local git configuration exceeds safe inspection limit")
    out = b"".join(out_chunks)
    err = b"".join(err_chunks)
    if proc.returncode != 0:
        err_text = err.decode("utf-8", errors="replace").lower()
        if proc.returncode == 128 and "not a git repository" in err_text and not os.path.lexists(repo_path / ".git"):
            return []
        raise ValueError(f"Failed to inspect local git configuration safely: {err_text.strip()[:160]}")
    overrides: list[tuple[str, str]] = []
    seen: set[str] = set()
    for entry in out.split(b"\0"):
        if not entry:
            continue
        key = entry.split(b"\n", 1)[0].decode("utf-8", errors="surrogateescape")
        if key in seen:
            continue
        replacement = _neutralize_value_for_key(key)
        if replacement is not None:
            seen.add(key)
            overrides.append((key, replacement))
    return overrides


def _is_link(path: Path) -> bool:
    """Return True for POSIX symlinks and Windows NTFS reparse points / junctions."""
    details = path.lstat()
    return stat.S_ISLNK(details.st_mode) or bool(
        getattr(details, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def _read_bounded_regular(path: Path, max_bytes: int) -> bytes:
    if os.path.lexists(path) and _is_link(path):
        raise ValueError(f"Refusing symlink inside git metadata: {path.name}")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0)
    )
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            raise ValueError(f"Git metadata file invalid or exceeds limit: {path.name}")
        chunks: list[bytes] = []
        total = 0
        while True:
            piece = os.read(fd, 8192)
            if not piece:
                break
            total += len(piece)
            if total > max_bytes:
                raise ValueError(f"Git metadata file exceeds limit: {path.name}")
            chunks.append(piece)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _locate_git_dirs_pure_python(repository: Path) -> tuple[Path, Path, Path] | None:
    """Resolve (worktree_root, real_git_dir, common_git_dir) without spawning git on repo config."""
    resolved = repository.resolve()
    current = resolved
    worktree_root: Path | None = None
    while True:
        dot_git = current / ".git"
        if os.path.lexists(dot_git):
            if _is_link(dot_git):
                raise ValueError("Refusing symlink .git metadata in candidate repository")
            worktree_root = current
            break
        if current.parent == current:
            return None
        current = current.parent
    dot_git = worktree_root / ".git"
    dot_git_st = os.lstat(dot_git)
    if stat.S_ISDIR(dot_git_st.st_mode):
        real_git_dir = dot_git.resolve()
    elif stat.S_ISREG(dot_git_st.st_mode):
        raw = _read_bounded_regular(dot_git, 4096).decode("utf-8", errors="strict").strip()
        if not raw.startswith("gitdir:"):
            raise ValueError("Malformed .git file pointer")
        target = raw[len("gitdir:"):].strip()
        if not target:
            raise ValueError("Empty gitdir pointer")
        git_path = Path(target)
        real_git_dir = (git_path if git_path.is_absolute() else (worktree_root / git_path)).resolve()
    else:
        raise ValueError("Unsupported .git entry type")
    commondir_file = real_git_dir / "commondir"
    if os.path.lexists(commondir_file):
        rel = _read_bounded_regular(commondir_file, 4096).decode("utf-8", errors="strict").strip()
        common_path = Path(rel)
        common_git_dir = (common_path if common_path.is_absolute() else (real_git_dir / common_path)).resolve()
    else:
        common_git_dir = real_git_dir
    return worktree_root, real_git_dir, common_git_dir


def _assert_path_has_no_links(
    base_dir: Path,
    raw_target: Path,
    *,
    label: str,
    allowed_ancestors: frozenset[Path] = frozenset(),
) -> Path:
    if raw_target.is_absolute():
        parts = raw_target.parts
        cur = Path(parts[0])
        rest = parts[1:]
    else:
        cur = base_dir
        rest = raw_target.parts
    for part in rest:
        if part == ".":
            continue
        cur = cur.parent if part == ".." else (cur / part)
        if cur not in allowed_ancestors and os.path.lexists(cur) and _is_link(cur):
            raise ValueError(f"Refusing link component in {label}")
    return cur.resolve()


def _resolve_git_pointer_file(
    base_dir: Path,
    pointer_path: Path,
    label: str,
    *,
    allowed_ancestors: frozenset[Path],
) -> Path:
    if not os.path.lexists(pointer_path):
        raise ValueError(f"Missing required {label} in linked Git worktree")
    raw = _read_bounded_regular(pointer_path, 4096).decode("utf-8", errors="strict").strip()
    if not raw:
        raise ValueError(f"Empty {label} in linked Git worktree")
    return _assert_path_has_no_links(base_dir, Path(raw), label=label, allowed_ancestors=allowed_ancestors)


def _verify_relpath_no_links(base_dir: Path, parts: Sequence[str], label: str) -> None:
    cur = base_dir
    for part in parts:
        cur = cur / part
        if os.path.lexists(cur) and _is_link(cur):
            raise ValueError(f"Refusing link inside Git {label}")


def verify_ref_namespace_no_links(git_dir: Path, ref_name: str) -> None:
    """Reject any symlink or junction along existing path components of a Git ref and its reflog."""
    if not _is_valid_git_ref_name(ref_name):
        raise ValueError(f"Invalid Git ref name: {ref_name!r}")
    parts = ref_name.split("/")
    _verify_relpath_no_links(git_dir, parts, f"ref path: {ref_name!r}")
    _verify_relpath_no_links(git_dir, ("logs", *parts), f"reflog path: {ref_name!r}")


def _verify_loose_oid_file(path: Path, label: str) -> None:
    if not os.path.lexists(path):
        return
    raw = _read_bounded_regular(path, 4096).decode("utf-8", errors="strict").strip()
    if not _COMMIT_OID_RE.fullmatch(raw):
        raise ValueError(f"Refusing symbolic or malformed Git {label}")


def _verify_head_symref_no_links(real_git_dir: Path, common_git_dir: Path) -> None:
    head_path = real_git_dir / "HEAD"
    if not os.path.lexists(head_path):
        return
    raw_head = _read_bounded_regular(head_path, 4096).decode("utf-8", errors="strict").strip()
    if not raw_head.startswith("ref:"):
        if not _COMMIT_OID_RE.fullmatch(raw_head):
            raise ValueError("Malformed HEAD in repository")
        return
    ref_name = raw_head[4:].strip()
    verify_ref_namespace_no_links(common_git_dir, ref_name)
    _verify_loose_oid_file(common_git_dir.joinpath(*ref_name.split("/")), f"HEAD target ref {ref_name!r}")
    if real_git_dir != common_git_dir:
        verify_ref_namespace_no_links(real_git_dir, ref_name)
        _verify_loose_oid_file(real_git_dir.joinpath(*ref_name.split("/")), f"worktree HEAD target ref {ref_name!r}")


def _verify_git_metadata_no_links(real_git_dir: Path, common_git_dir: Path) -> None:
    if _is_link(real_git_dir) or _is_link(common_git_dir):
        raise ValueError("Refusing link Git metadata directory")
    for req_dir in (common_git_dir / "refs", common_git_dir / "logs", real_git_dir / "logs"):
        if os.path.lexists(req_dir) and (_is_link(req_dir) or not req_dir.is_dir()):
            raise ValueError(f"Refusing link or non-directory Git metadata directory: {req_dir.name}")
    for root, names in (
        (real_git_dir, ("HEAD", "ORIG_HEAD", "refs", "logs/HEAD", "logs/ORIG_HEAD", "index", "packed-refs", "config.worktree")),
        (common_git_dir, ("ORIG_HEAD", "logs/HEAD", "logs/ORIG_HEAD", "packed-refs", "config", "objects")),
    ):
        for name in names:
            candidate = root / name
            if os.path.lexists(candidate) and _is_link(candidate):
                raise ValueError(f"Refusing link inside Git metadata: {candidate.name}")
    _verify_loose_oid_file(real_git_dir / "ORIG_HEAD", "ORIG_HEAD")
    if common_git_dir != real_git_dir:
        _verify_loose_oid_file(common_git_dir / "ORIG_HEAD", "common ORIG_HEAD")
    _verify_head_symref_no_links(real_git_dir, common_git_dir)


def _verify_linked_gitfile_backlinks(
    dot_git: Path,
    worktree_root: Path,
    real_git_dir: Path,
    common_git_dir: Path,
    *,
    allowed_ancestors: frozenset[Path],
) -> None:
    raw_gitfile = _read_bounded_regular(dot_git, 4096).decode("utf-8", errors="strict").strip()
    target_text = raw_gitfile[len("gitdir:"):].strip()
    resolved_target = _assert_path_has_no_links(
        worktree_root, Path(target_text), label="workspace .git gitdir pointer", allowed_ancestors=allowed_ancestors,
    )
    if resolved_target != real_git_dir or not real_git_dir.is_dir():
        raise ValueError("Refusing symlink or missing gitdir target in workspace .git file")
    backlink = _resolve_git_pointer_file(
        real_git_dir, real_git_dir / "gitdir", "gitdir backlink", allowed_ancestors=allowed_ancestors,
    )
    if backlink != dot_git.resolve():
        raise ValueError("Refusing forged .git file: linked worktree gitdir backlink does not point to workspace")
    common_backlink = _resolve_git_pointer_file(
        real_git_dir, real_git_dir / "commondir", "commondir pointer", allowed_ancestors=allowed_ancestors,
    )
    if common_backlink != common_git_dir or not common_git_dir.is_dir() or common_git_dir == real_git_dir:
        raise ValueError("Refusing forged .git file: linked worktree commondir pointer is invalid")
    worktrees_dir = common_git_dir / "worktrees"
    if (
        not os.path.lexists(worktrees_dir)
        or _is_link(worktrees_dir)
        or not worktrees_dir.is_dir()
        or real_git_dir.parent != worktrees_dir.resolve()
    ):
        raise ValueError("Refusing forged .git file: linked worktree admin dir is outside common git worktrees directory")


def verify_worktree_git_dirs(workspace: Path) -> tuple[Path, Path, Path]:
    """Verify workspace is a genuine Git worktree root with intact bidirectional linked-worktree backlinks."""
    allowed_ancestors = frozenset(anc for anc in workspace.absolute().parents if os.path.lexists(anc) and _is_link(anc))
    resolved_ws = workspace.resolve()
    dot_git = resolved_ws / ".git"
    if not os.path.lexists(dot_git):
        raise ValueError("workspace_dir must be a valid Git worktree root")
    if _is_link(dot_git):
        raise ValueError("Refusing symlink .git metadata in workspace repository")
    located = _locate_git_dirs_pure_python(resolved_ws)
    if located is None or located[0] != resolved_ws:
        raise ValueError("workspace_dir must be a valid Git worktree root")
    worktree_root, real_git_dir, common_git_dir = located
    dot_git_st = os.lstat(dot_git)
    if stat.S_ISDIR(dot_git_st.st_mode):
        if os.path.lexists(real_git_dir / "commondir"):
            raise ValueError("Refusing unexpected commondir redirect inside primary .git directory")
        if real_git_dir != dot_git.resolve() or common_git_dir != real_git_dir:
            raise ValueError("Primary .git directory identity mismatch")
    elif stat.S_ISREG(dot_git_st.st_mode):
        _verify_linked_gitfile_backlinks(
            dot_git, worktree_root, real_git_dir, common_git_dir, allowed_ancestors=allowed_ancestors,
        )
    else:
        raise ValueError("Unsupported .git entry type in workspace repository")
    _verify_git_metadata_no_links(real_git_dir, common_git_dir)
    return worktree_root, real_git_dir, common_git_dir


def _detect_sha256_object_format(common_git_dir: Path) -> bool:
    """Detect extensions.objectformat=sha256 via bounded pure-Python text scan (no git execution)."""
    cfg_path = common_git_dir / "config"
    if not os.path.lexists(cfg_path):
        return False
    raw = _read_bounded_regular(cfg_path, 65_536).decode("utf-8", errors="replace")
    in_extensions = False
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ";")):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            in_extensions = stripped[1:-1].strip().lower() == "extensions"
            continue
        if in_extensions and "=" in stripped:
            k, v = stripped.split("=", 1)
            if k.strip().lower() == "objectformat" and v.strip().lower() == "sha256":
                return True
    return False


def _resolve_head_pure_python(real_git_dir: Path, common_git_dir: Path) -> str:
    """Resolve HEAD to either a validated commit OID or symbolic ref without running git."""
    raw_head = _read_bounded_regular(real_git_dir / "HEAD", 4096).decode("utf-8", errors="strict").strip()
    if _COMMIT_OID_RE.fullmatch(raw_head):
        return raw_head
    if not raw_head.startswith("ref:"):
        raise ValueError("Malformed HEAD in repository")
    ref_name = raw_head[4:].strip()
    if not _is_valid_git_ref_name(ref_name):
        raise ValueError(f"Unsupported HEAD symbolic ref: {ref_name!r}")
    search_bases = (
        (real_git_dir, common_git_dir)
        if real_git_dir != common_git_dir and ref_name.startswith(_PER_WORKTREE_REF_PREFIXES)
        else (common_git_dir,)
    )
    for base in search_bases:
        cur = base
        symlink_hit = False
        for part in ref_name.split("/"):
            cur = cur / part
            if os.path.lexists(cur) and _is_link(cur):
                symlink_hit = True
                break
        if symlink_hit:
            raise ValueError(f"Refusing symlink inside git ref path: {ref_name!r}")
        if os.path.lexists(cur):
            val = _read_bounded_regular(cur, 256).decode("utf-8", errors="strict").strip()
            if not _COMMIT_OID_RE.fullmatch(val):
                raise ValueError(f"Refusing symbolic or malformed loose HEAD target ref: {ref_name!r}")
            return val
    packed = common_git_dir / "packed-refs"
    if os.path.lexists(packed):
        for line in _read_bounded_regular(packed, 4 * 1024 * 1024).decode("utf-8", errors="replace").splitlines():
            if not line or line.startswith(("#", "^")):
                continue
            parts = line.split(" ", 1)
            if len(parts) == 2 and parts[1].strip() == ref_name and _COMMIT_OID_RE.fullmatch(parts[0].strip()):
                return parts[0].strip()
    return f"ref: {ref_name}"


@contextmanager
def isolated_git_context(
    repository: Path,
    *,
    git: str = "git",
    sanitized_env: bool = True,
    scratch_root: Path | None = None,
) -> Iterator[tuple[str, dict[str, str], list[str], Path]]:
    """Provide a host-owned synthetic GIT_DIR so candidate git commands never read repo-local config."""
    located = _locate_git_dirs_pure_python(repository)
    if located is None:
        raise ValueError(f"Not a git repository: {repository}")
    worktree_root, real_git_dir, common_git_dir = located
    sha256_fmt = _detect_sha256_object_format(common_git_dir)
    head_content = _resolve_head_pure_python(real_git_dir, common_git_dir)
    excluded = (repository.resolve(), worktree_root, real_git_dir, common_git_dir)
    env = _sanitized_git_env(sanitized_env=sanitized_env, excluded_roots=excluded)
    resolved_git = _resolve_git_executable(git, env, excluded_roots=excluded)
    with tempfile.TemporaryDirectory(prefix="ergora-hgit-", dir=str(scratch_root) if scratch_root else None) as tmp:
        hgit = Path(tmp)
        (hgit / "refs").mkdir(mode=0o700)
        (hgit / "objects").mkdir(mode=0o700)
        if sha256_fmt:
            cfg_text = (
                "[core]\n\trepositoryformatversion = 1\n\tfilemode = true\n\tbare = false\n"
                "[extensions]\n\tobjectformat = sha256\n"
            )
        else:
            cfg_text = "[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n\tbare = false\n"
        (hgit / "config").write_text(cfg_text, encoding="utf-8")
        (hgit / "HEAD").write_text(head_content + "\n", encoding="utf-8")
        env.update(GIT_DIR=str(hgit), GIT_OBJECT_DIRECTORY=str(common_git_dir / "objects"),
                   GIT_INDEX_FILE=str(real_git_dir / "index"), GIT_WORK_TREE=str(worktree_root))
        yield resolved_git, env, _git_command(resolved_git, env), worktree_root


def _git_command(git: str, env: dict[str, str], *, allow_file_transport: bool = False) -> list[str]:
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
               GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0", LC_ALL="C",
               GIT_ALLOW_PROTOCOL="file" if allow_file_transport else "")
    settings = (
        "core.fsmonitor=false", f"core.hooksPath={os.devnull}", "core.pager=cat", "core.editor=false",
        "core.sshCommand=false", "core.askPass=false", "core.gitProxy=", "core.alternateRefsCommand=",
        f"core.attributesFile={os.devnull}", f"core.excludesFile={os.devnull}", "protocol.allow=never",
        "core.autocrlf=false", "core.protectNTFS=true", "core.protectHFS=true",
        "diff.cachetextconv=false", "credential.helper=", "filter.lfs.clean=", "filter.lfs.smudge=",
        "filter.lfs.process=", "status.submoduleSummary=false", "submodule.recurse=false",
    )
    return [git, "--no-pager", "--no-replace-objects", "--literal-pathspecs",
            *(arg for setting in settings for arg in ("-c", setting))]


def offline_git_command(
    repository: Path | str,
    *arguments: str,
    git: str = "git",
    allow_file_transport: bool = False,
    sanitized_env: bool = True,
    deadline: float | None = None,
    stop_check: Callable[[], bool] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Prepare a hardened local Git command with credential stripping and local helper neutralization."""
    repo_path = Path(repository)
    excluded_list: list[Path] = [repo_path]
    with suppress(OSError, ValueError):
        located = _locate_git_dirs_pure_python(repo_path)
        if located is not None:
            excluded_list.extend(located)
    excluded = tuple(excluded_list)
    env = _sanitized_git_env(sanitized_env=sanitized_env, excluded_roots=excluded)
    resolved_git = _resolve_git_executable(git, env, excluded_roots=excluded)
    command = _git_command(resolved_git, env, allow_file_transport=allow_file_transport)
    # Only commands reading repository config need to override a local external diff.
    command.extend(("-c", "diff.external="))
    if arguments[:1] != ("--version",):
        _apply_git_config_env(
            env,
            _local_helper_overrides(
                repository, git=resolved_git, env=env, deadline=deadline, stop_check=stop_check,
            ),
        )
    if allow_file_transport:
        command.extend(("-c", "protocol.file.allow=always"))
    command.extend(("-C", str(repository), *arguments))
    return command, env


_CODE_SUFFIXES = (
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go", ".rs", ".java", ".kt", ".kts",
    ".scala", ".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".cs", ".rb", ".php", ".swift", ".sh", ".cu", ".cuh",
)


def classify_change_path(path: str) -> str:
    parts = path.lower().split("/")
    name = parts[-1]
    if ("generated" in parts or ".generated." in name or name.endswith((".lock", ".min.js", ".min.css", "_pb2.py"))
            or name in {"package-lock.json", "pnpm-lock.yaml", "go.sum", "npm-shrinkwrap.json", "code_map.md"}):
        return "generated_or_lock"
    if ({"tests", "test", "__tests__"}.intersection(parts) or name == "conftest.py" or name.startswith("test_")
            or name.rsplit(".", 1)[0].endswith("_test") or ".test." in name or ".spec." in name):
        return "test"
    if ({"docs", ".github"}.intersection(parts)
            or name in {"readme", "license", "copying", "dockerfile", "makefile", ".gitignore", ".gitattributes", "go.mod"}
            or (name.startswith(("readme.", "readme-", "license.", "license-", "dockerfile.", "dockerfile-"))
                and not name.endswith(_CODE_SUFFIXES))
            or name.endswith((".md", ".rst", ".txt", ".json", ".yaml", ".yml", ".ini", ".toml", ".cfg", ".xml"))):
        return "docs_config"
    return "prod_code"


class GitChange(NamedTuple):
    before: str
    after: str
    old: str
    new: str
    status: str
    first: bytes
    last: bytes
    added: int | None
    deleted: int | None

    @property
    def category(self) -> str:
        if self.status == "R" and self.old == self.new and self.before == self.after and self.added == self.deleted == 0:
            return "rename_only"
        return "binary" if self.added is None else classify_change_path(self.last.decode(errors="surrogateescape"))


def parse_diff(raw: bytes) -> tuple[list[GitChange], bytes, bytes]:
    """Split a single --raw --numstat -z --patch queue, checking both names for every rename."""
    if not raw:
        return [], b"", b""
    records, separator, patch = raw.partition(b"\0\0")
    fields = iter(records.split(b"\0"))
    metadata, changes = [], []
    try:
        field = next(fields)
        while field.startswith(b":"):
            before, after, old, new, status = field[1:].decode("ascii").split()
            first = next(fields)
            last = next(fields) if status.startswith("R") else first
            metadata.append((before, after, old, new, status[0], first, last))
            field = next(fields)
        for i, (before, after, old, new, status, first, last) in enumerate(metadata):
            added, deleted, name = (next(fields) if i else field).split(b"\t", 2)
            paths = (name, name) if name else (next(fields), next(fields))
            if paths != (first, last) or not all(paths):
                raise ValueError("Git raw and numstat paths disagree")
            a, d = (None, None) if added == deleted == b"-" else (int(added), int(deleted))
            changes.append(GitChange(before, after, old, new, status, first, last, a, d))
    except StopIteration as error:
        raise ValueError("Incomplete Git diff inventory") from error
    if not separator or not changes or not patch or next(fields, None) is not None:
        raise ValueError("Invalid Git diff framing")
    return changes, records, patch


def check_diff_stderr(detail: str, limitations: list[str]) -> None:
    if detail and not re.fullmatch(
        r"warning: (?:exhaustive |inexact )?rename detection was skipped due to too many files\.\n"
        r"warning: you may want to set your diff\.renameLimit variable to at least [0-9]+ and retry the command\.\n?", detail,
    ):
        raise ValueError("Git material read failed: " + detail)
    if detail:
        limitations.append("rename_detection_truncated")


def text_blob(content: bytes) -> dict:
    if b"\0" in content:
        raise ValueError("Complete review source contains binary content")
    if content.startswith((b"version https://git-lfs.github.com/spec/v1\n",
                           b"version https://git-lfs.github.com/spec/v1\r\n")):
        raise ValueError("Complete review source requires LFS content, not a pointer")
    return {"sha256": hashlib.sha256(content).hexdigest(), "text": content.decode("utf-8")}


class GitMaterialSizeError(ValueError):
    """The complete Git material exceeds its caller's byte limit."""

    def __init__(
        self,
        message: str,
        *,
        measured_bytes: int | None = None,
        limit_bytes: int | None = None,
        is_lower_bound: bool = False,
    ) -> None:
        super().__init__(message)
        self.measured_bytes = measured_bytes
        self.limit_bytes = limit_bytes
        self.is_lower_bound = is_lower_bound


class GitMaterials:
    """Read exact objects, never the worktree, filters or an implicit fetch."""

    def __init__(self, repository: Path, *, git: str = "git", scratch: Path | None = None,
                 max_bytes: int = 1_000_000):
        self.repository = repository
        self.git = git
        self.scratch = scratch
        self.max_bytes = max_bytes
        self._checked = False

    def _run(self, arguments: tuple[str, ...], limit: int, input_data: bytes | None,
             *, reject_stderr: bool = False, diff_limitations: list[str] | None = None) -> bytes:
        command, env = offline_git_command(self.repository, *arguments, git=self.git)
        # File stdin avoids a batch read/write pipe deadlock. Two drainers work
        # on Windows pipes too; neither output nor diagnostic capture is unbounded.
        with tempfile.TemporaryFile(dir=self.scratch) as source:
            source.write(input_data or b"")
            source.seek(0)
            with subprocess.Popen(command, env=env, stdin=source, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
                def drain(stream, budget, *, complete):
                    content = bytearray()
                    while chunk := stream.read(65536):
                        if complete and len(content) + len(chunk) > budget:
                            process.kill()
                            observed = len(content) + len(chunk)
                            raise GitMaterialSizeError(
                                f"Complete Git material exceeds the configured input byte limit of "
                                f"{budget:,} bytes (at least {observed:,} bytes read before stopping).",
                                measured_bytes=observed,
                                limit_bytes=budget,
                                is_lower_bound=True,
                            )
                        content.extend(chunk[:max(0, budget - len(content))])
                    return bytes(content)

                with ThreadPoolExecutor(max_workers=2) as readers:
                    output = readers.submit(drain, process.stdout, limit, complete=True)
                    errors = readers.submit(drain, process.stderr, 1500, complete=False)
                    try:
                        process.wait(timeout=60)
                        raw, detail = output.result(), errors.result()
                        if process.returncode or (reject_stderr and detail):
                            raise ValueError("Git material read failed: " + detail.decode("utf-8", errors="replace"))
                        if diff_limitations is not None:
                            check_diff_stderr(detail.decode("utf-8", "replace"), diff_limitations)
                        return raw
                    finally:
                        if process.poll() is None:
                            process.kill()
                        process.wait()

    def read(self, *arguments: str, limit: int | None = None, input_data: bytes | None = None,
             reject_stderr: bool = False, diff_limitations: list[str] | None = None) -> bytes:
        if not self._checked:
            version = self._run(("--version",), 1500, None).decode("ascii").strip()
            match = re.fullmatch(r"git version (\d+)\.(\d+)[^\n]*", version)
            if match is None or tuple(map(int, match.groups())) < (2, 43):
                raise ValueError("Offline material reading requires Git 2.43 or later with GIT_NO_LAZY_FETCH support")
            self._checked = True
        return self._run(arguments, self.max_bytes if limit is None else limit, input_data,
                         reject_stderr=reject_stderr, diff_limitations=diff_limitations)

    def resolve_commit_range(self, base: str, head: str, comparison: str) -> tuple[str, str]:
        object_format = self.read("rev-parse", "--show-object-format").decode("ascii").strip()
        oid_length = {"sha1": 40, "sha256": 64}.get(object_format)
        for commit in (base, head):
            if oid_length is None or not re.fullmatch("[0-9a-f]{" + str(oid_length) + "}", commit):
                raise ValueError("Review base and head must be full lowercase commit IDs, not refs or abbreviations")
            if self.read("cat-file", "-t", commit).strip() != b"commit":
                raise ValueError("Review requires actual local commit objects")
        if comparison == "merge-base":
            bases = self.read("merge-base", "--all", base, head).decode("ascii").splitlines()
            if len(bases) != 1:
                raise ValueError("Review requires one unique merge-base; select explicit base comparison if appropriate")
            diff_base = bases[0]
        elif comparison == "base":
            diff_base = base
        else:
            raise ValueError("Review comparison must be merge-base or base")
        return object_format, diff_base

    def repository_sources(self, commits: dict[str, str], paths: list[str], *,
                           authorize: Callable[[str], bool] | None = None,
                           skip_symlink_paths: set[str] | frozenset[str] | None = None) -> dict:
        """Read each full blob once after a batched size check; preserve CRLF."""
        repository, objects = {}, set()
        skipped_symlinks: set[str] = set()
        ordinary_files: set[str] = set()
        for label, commit in commits.items():
            files = {}
            tree = self.read("ls-tree", "-r", "-z", commit, "--", *paths)
            for entry in tree.split(b"\0"):
                if not entry:
                    continue
                metadata, name = entry.split(b"\t", 1)
                mode, kind, oid = metadata.decode("ascii").split()
                path = name.decode("utf-8")
                if mode == "120000" and kind == "blob" and skip_symlink_paths and path in skip_symlink_paths:
                    skipped_symlinks.add(path)
                    continue
                if kind != "blob" or mode not in ("100644", "100755"):
                    raise ValueError("Review source must be an ordinary Git file: " + path)
                if authorize is not None and not authorize(path):
                    raise ValueError("Review source exceeds the leaf read scope: " + path)
                files[path] = {"git_object": oid, "mode": mode}
                ordinary_files.add(path)
                objects.add(oid)
            repository[label] = {"commit": commit, "files": files}
        mixed = skipped_symlinks & ordinary_files
        if mixed:
            raise ValueError("Review source must be an ordinary Git file: " + sorted(mixed)[0])
        ordered = sorted(objects)
        requests = "".join(oid + "\n" for oid in ordered).encode("ascii")
        sizes = self.read("cat-file", "--batch-check", input_data=requests).splitlines()
        if len(sizes) != len(ordered):
            raise ValueError("Incomplete Git object size response")
        expected, total = {}, 0
        for oid, header in zip(ordered, sizes, strict=True):
            fields = header.decode("ascii").split()
            if len(fields) != 3 or fields[:2] != [oid, "blob"]:
                raise ValueError("Review object is not the requested local Git blob: " + oid)
            expected[oid] = int(fields[2])
            total += int(fields[2]) + len(header) + 2
        if total > self.max_bytes:
            raise GitMaterialSizeError(
                f"Complete Git material requires {total:,} bytes, exceeding the configured input byte limit "
                f"of {self.max_bytes:,} bytes.",
                measured_bytes=total,
                limit_bytes=self.max_bytes,
                is_lower_bound=False,
            )
        repository["blobs"] = {oid: text_blob(content) for oid, content in self.read_blobs(expected).items()}
        repository["scope"] = paths
        return repository

    def read_blobs(self, expected: dict[str, int]) -> dict[str, bytes]:
        if not expected:
            return {}
        requests = "".join(oid + "\n" for oid in expected).encode("ascii")
        raw = self.read("cat-file", "--batch", input_data=requests)
        offset, blobs = 0, {}
        for oid in expected:
            end = raw.index(b"\n", offset)
            if raw[offset:end] != f"{oid} blob {expected[oid]}".encode("ascii"):
                raise ValueError("Git blob header changed")
            start, finish = end + 1, end + 1 + expected[oid]
            content = raw[start:finish]
            if len(content) != expected[oid] or raw[finish:finish + 1] != b"\n":
                raise ValueError("Incomplete Git blob response")
            blobs[oid] = content
            offset = finish + 1
        if offset != len(raw):
            raise ValueError("Unexpected trailing Git blob response")
        return blobs
