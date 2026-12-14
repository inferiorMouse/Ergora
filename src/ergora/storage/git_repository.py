"""Resolve trusted Git executables and repository metadata without running Git."""

import os
import re
import shutil
import stat
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path

_SANITIZED_GIT_ENV_KEYS = (
    "PATH", "LANG", "LC_ALL", "TZ", "TMPDIR", "TEMP", "TMP",
    "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT",
)
_COMMIT_OID_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_REF_FORBIDDEN_CHARS = frozenset(" ~^:?*[\\")
_DEFAULT_TRUSTED_POSIX_PATHS = (
    "/usr/bin", "/bin", "/usr/local/bin", "/opt/homebrew/bin", "/opt/local/bin", "/run/current-system/sw/bin",
)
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
        _verify_relpath_no_links(base, ref_name.split("/"), "ref path")
        cur = base / ref_name
        if os.path.lexists(cur):
            val = _read_bounded_regular(cur, 256).decode("utf-8", errors="strict").strip()
            if not _COMMIT_OID_RE.fullmatch(val):
                raise ValueError(f"Refusing symbolic or malformed loose HEAD target ref: {ref_name!r}")
            return val
    return _packed_head(common_git_dir / "packed-refs", ref_name)


def _packed_head(packed: Path, ref_name: str) -> str:
    if os.path.lexists(packed):
        for line in _read_bounded_regular(packed, 4 * 1024 * 1024).decode("utf-8", errors="replace").splitlines():
            if not line or line.startswith(("#", "^")):
                continue
            parts = line.split(" ", 1)
            if len(parts) == 2 and parts[1].strip() == ref_name and _COMMIT_OID_RE.fullmatch(parts[0].strip()):
                return parts[0].strip()
    return f"ref: {ref_name}"
