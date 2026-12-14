"""Offline state snapshots; canonical records and their absolute paths stay intact."""

import contextlib
import errno
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
from ast import literal_eval
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import ergora.definitions.agents as agent_definitions
import ergora.definitions.skills as skill_assets
import ergora.definitions.workflows as workflow_definitions
import ergora.issues.application as issues
import ergora.issues.writebacks as issue_writebacks
from ergora.configuration import validation as contracts
from ergora.definitions.bundles import parse_json
from ergora.storage.assets import (
    WindowsReparsePointError,
    fixed_directory,
    fsync_directory,
    open_windows_nofollow_fd,
    publish_directory,
    write_atomic_text,
)
from ergora.storage.assets import is_link as _is_link
from ergora.storage.blobs import verify_blobs
from ergora.storage.state import (
    APPLICATION_ID,
    SCHEMA_VERSION,
    State,
    file_lock,
    inspect_schema,
    now,
    open_database,
    peek_header_ids,
    resolve_home,
    tracked_connection,
)

_ACTIVE_COPY_ROOT_FD: ContextVar[int | None] = ContextVar("_ACTIVE_COPY_ROOT_FD", default=None)
_SOURCE_EXCLUSIONS = frozenset({".schema.lock", "ergora.sqlite3", "ergora.sqlite3-wal", "ergora.sqlite3-shm", "ergora.sqlite3-journal"})
_MAX_MANIFEST_BYTES = 16 * 1_048_576
_WIN_FORBIDDEN_CHARS = frozenset('<>:"/\\|?*')
_WIN_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"COM{i}" for i in range(10)),
    *(f"LPT{i}" for i in range(10)),
    *(f"COM{s}" for s in ("\u00b9", "\u00b2", "\u00b3")),
    *(f"LPT{s}" for s in ("\u00b9", "\u00b2", "\u00b3")),
})


def _relative(value: str, *, platform_name: str | None = None) -> Path:
    if not isinstance(value, str) or not value or "\\" in value or "\0" in value:
        raise ValueError(f"Unsafe state backup path: {value!r}")
    path = PurePosixPath(value)
    target_platform = platform_name or sys.platform
    is_win = target_platform == "win32"
    if path.is_absolute() or path.as_posix() != value or not path.parts:
        raise ValueError(f"Unsafe state backup path: {value!r}")
    if is_win and PureWindowsPath(value).drive:
        raise ValueError(f"Unsafe state backup path: {value!r}")
    for part in path.parts:
        if not part or part in (".", "..") or any(ord(ch) < 32 or ord(ch) == 127 for ch in part):
            raise ValueError(f"Unsafe state backup path: {value!r}")
        if is_win and (
            part.endswith((" ", "."))
            or any(ch in _WIN_FORBIDDEN_CHARS for ch in part)
            or part.split(".", 1)[0].rstrip(" ").upper() in _WIN_RESERVED_NAMES
        ):
            raise ValueError(f"Unsafe state backup path: {value!r}")
    return Path(*path.parts)


def _staging_target(base: Path, relative_name: str) -> Path:
    """Resolve relative_name inside base after strict component validation and containment proof."""
    rel = _relative(relative_name)
    base_resolved = base.resolve()
    candidate = base / rel
    if not candidate.resolve().is_relative_to(base_resolved):
        raise ValueError(f"State backup path escapes staging root: {relative_name!r}")
    cur = base
    for part in rel.parts:
        cur = cur / part
        if os.path.lexists(cur) and _is_link(cur):
            raise ValueError(f"State backup staging refuses symlink component: {relative_name!r}")
    return candidate


@contextmanager
def _open_regular(path: Path, label: str, *, dir_fd: int | None = None, entry_name: str | None = None):
    if dir_fd is not None and entry_name is not None:
        expected = os.lstat(entry_name, dir_fd=dir_fd)
        if stat.S_ISLNK(expected.st_mode):
            raise ValueError(f"State backup does not follow symbolic links or reparse points: {label}")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        try:
            descriptor = os.open(entry_name, flags, dir_fd=dir_fd)
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise ValueError(f"State backup does not follow symbolic links or reparse points: {label}") from error
            raise
    else:
        expected = path.lstat()
        if _is_link(path):
            raise ValueError(f"State backup does not follow symbolic links or reparse points: {label}")
        if sys.platform == "win32":
            try:
                descriptor = open_windows_nofollow_fd(path, share_write=True)
            except WindowsReparsePointError as error:
                raise ValueError(f"State backup does not follow symbolic links or reparse points: {label}") from error
        else:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
            try:
                descriptor = os.open(path, flags)
            except OSError as error:
                if error.errno == errno.ELOOP:
                    raise ValueError(f"State backup does not follow symbolic links or reparse points: {label}") from error
                raise
    with os.fdopen(descriptor, "rb") as stream:
        details = os.fstat(stream.fileno())
        if not stat.S_ISREG(details.st_mode):
            raise ValueError(f"State backup does not copy special files: {label}")
        if not expected.st_ino or not details.st_ino or not os.path.samestat(expected, details):
            raise ValueError(f"State backup target changed during open: {label}")
        yield stream, details


def _open_posix_dir_pinned_from_root(directory: Path) -> int:
    """Open an absolute POSIX directory by walking component-by-component with O_NOFOLLOW | O_DIRECTORY."""
    absolute = directory.absolute()
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(absolute.anchor, flags)
    try:
        for part in absolute.parts[1:]:
            child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


@contextmanager
def _pin_backup_directory(directory: Path, label: str):
    """Pin directory components against concurrent replacement across Linux, Windows, and macOS."""
    if sys.platform in ("linux", "win32"):
        with fixed_directory(directory, label) as dir_fd:
            yield dir_fd
        return
    fd = _open_posix_dir_pinned_from_root(directory)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _open_child_dir_pinned(parent_fd: int | None, child_path: Path, entry_name: str, label: str):
    """Descend into one child directory relative to its pinned parent fd on POSIX (never reopening full paths)."""
    if parent_fd is not None and os.name == "posix":
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(entry_name, flags, dir_fd=parent_fd)
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise ValueError(f"State backup does not follow symbolic links or reparse points: {label}") from error
            raise
        try:
            yield fd
        finally:
            os.close(fd)
        return
    with _pin_backup_directory(child_path, label) as dir_fd:
        yield dir_fd


def _open_rel_parent_fd(root_fd: int, rel_parent: Path) -> int:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    cur = os.dup(root_fd)
    try:
        for part in rel_parent.parts:
            if part in ("", "."):
                continue
            nxt = os.open(part, flags, dir_fd=cur)
            os.close(cur)
            cur = nxt
        return cur
    except BaseException:
        os.close(cur)
        raise


def _listdir_pinned(current: Path, dir_fd: int | None) -> list[str]:
    if dir_fd is None:
        return sorted(entry.name for entry in current.iterdir())
    # Linux fixed_directory yields an O_PATH fd; open "." with O_RDONLY relative to it for listdir.
    read_fd = os.open(".", os.O_RDONLY | getattr(os, "O_DIRECTORY", 0), dir_fd=dir_fd)
    try:
        return sorted(os.listdir(read_fd))
    finally:
        os.close(read_fd)


def _stream_regular_verified(
    root: Path,
    relative_name: str,
    target: Path,
    expected_details: dict,
) -> None:
    """Stream regular file bytes from a pinned no-follow handle with strict expected-size enforcement."""
    rel = _relative(relative_name)
    expected_size = expected_details["size"]
    if type(expected_size) is not int or expected_size < 0:
        raise ValueError(f"Invalid manifest size for state file: {relative_name}")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    root_fd = _ACTIVE_COPY_ROOT_FD.get()
    owned_fd: int | None = None
    try:
        if root_fd is not None and os.name == "posix":
            owned_fd = _open_rel_parent_fd(root_fd, rel.parent)
            dir_cm: Any = contextlib.nullcontext(owned_fd)
        else:
            dir_cm = _pin_backup_directory(root / rel.parent, f"State backup {relative_name}")
        with dir_cm as dir_fd:
            open_kw = {"dir_fd": dir_fd, "entry_name": rel.name} if dir_fd is not None else {}
            with _open_regular(root / rel, relative_name, **open_kw) as (stream, details):
                if details.st_size != expected_size or stat.S_IMODE(details.st_mode) != expected_details["mode"]:
                    raise ValueError(f"State file changed while copying: {relative_name}")
                hasher = hashlib.sha256()
                size = 0
                with open(target, "wb") as out:
                    while True:
                        remaining = expected_size - size
                        chunk = stream.read(min(65536, remaining + 1))
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > expected_size:
                            raise ValueError(f"State file grew past manifest size while copying: {relative_name}")
                        hasher.update(chunk)
                        out.write(chunk)
                    out.flush()
                    os.fsync(out.fileno())
                after = os.fstat(stream.fileno())
                if not os.path.samestat(details, after) or size != details.st_size:
                    raise ValueError(f"State file changed while copying: {relative_name}")
                if (
                    hasher.hexdigest() != expected_details["sha256"]
                    or size != expected_size
                    or stat.S_IMODE(details.st_mode) != expected_details["mode"]
                ):
                    raise ValueError(f"State file changed while copying: {relative_name}")
                os.chmod(target, stat.S_IMODE(details.st_mode))
                os.utime(target, ns=(details.st_atime_ns, details.st_mtime_ns))
    finally:
        if owned_fd is not None:
            os.close(owned_fd)


def _copy_regular_verified(
    root: Path,
    relative_name: str,
    target: Path,
    expected_details: dict,
) -> None:
    """Copy a verified regular file into a backup or restore staging tree."""
    _stream_regular_verified(root, relative_name, target, expected_details)


def _chmod_tree_writable_for_cleanup(root: Path) -> None:
    for dirpath, _, filenames in os.walk(root):
        for fname in filenames:
            with contextlib.suppress(OSError):
                os.chmod(Path(dirpath) / fname, 0o600)


@contextmanager
def _temp_staging_dir(*, prefix: str, parent: Path):
    """Temporary staging directory that safely clears read-only bits before cleanup (e.g. Windows sealed files)."""
    raw = tempfile.mkdtemp(prefix=prefix, dir=parent.resolve())
    stage = Path(raw).resolve()
    try:
        yield stage
    finally:
        if stage.exists():
            _chmod_tree_writable_for_cleanup(stage)
            shutil.rmtree(stage, ignore_errors=True)


def _sync_tree(root: Path) -> None:
    """Fsync staged regular files and directories before atomic directory publication."""
    if os.name == "nt":
        # Windows CRT rejects fsync() on O_RDONLY file descriptors with EBADF and has no directory fsync.
        return
    directories: list[Path] = []
    pending = [root]
    while pending:
        current = pending.pop()
        directories.append(current)
        for entry in current.iterdir():
            if _is_link(entry):
                continue
            details = entry.lstat()
            if stat.S_ISDIR(details.st_mode):
                pending.append(entry)
            elif stat.S_ISREG(details.st_mode):
                fd = os.open(entry, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
    for directory in reversed(directories):
        fsync_directory(directory)


def _digest_stream_bounded(stream: Any, details: os.stat_result, relative: str, expected_size: int) -> str:
    if details.st_size != expected_size:
        raise ValueError(f"State backup file changed (size differs from manifest): {relative}")
    hasher = hashlib.sha256()
    read_size = 0
    while True:
        remaining = expected_size - read_size
        chunk = stream.read(min(65536, remaining + 1))
        if not chunk:
            break
        read_size += len(chunk)
        if read_size > expected_size:
            raise ValueError(f"State backup file grew past manifest size: {relative}")
        hasher.update(chunk)
    after = os.fstat(stream.fileno())
    if not os.path.samestat(details, after) or read_size != expected_size or after.st_size != expected_size:
        raise ValueError(f"State backup file changed during inventory: {relative}")
    return hasher.hexdigest()


def _inventory_pinned(
    root: Path,
    rel_dir: Path,
    exclusions: frozenset[str],
    files: dict,
    directories: list[str],
    *,
    dir_fd: int | None = None,
    expected_files: dict[str, dict] | None = None,
) -> None:
    current = root / rel_dir if rel_dir.parts else root
    names = _listdir_pinned(current, dir_fd)
    for name in names:
        rel = rel_dir / name if rel_dir.parts else Path(name)
        relative = rel.as_posix()
        if relative in exclusions:
            continue
        _relative(relative)
        child = current / name
        if dir_fd is not None:
            linfo = os.lstat(name, dir_fd=dir_fd)
            if stat.S_ISLNK(linfo.st_mode):
                raise ValueError(f"State backup does not follow symbolic links or reparse points: {relative}")
        else:
            if _is_link(child):
                raise ValueError(f"State backup does not follow symbolic links or reparse points: {relative}")
            linfo = child.lstat()
        if stat.S_ISDIR(linfo.st_mode):
            directories.append(relative)
            with _open_child_dir_pinned(dir_fd, child, name, f"State backup {relative}") as child_fd:
                _inventory_pinned(
                    root, rel, exclusions, files, directories, dir_fd=child_fd, expected_files=expected_files,
                )
        elif stat.S_ISREG(linfo.st_mode):
            if expected_files is not None and relative not in expected_files:
                raise ValueError("State backup file inventory changed (missing or unexpected files)")
            open_kw = {"dir_fd": dir_fd, "entry_name": name} if dir_fd is not None else {}
            with _open_regular(child, relative, **open_kw) as (stream, details):
                if expected_files is not None:
                    expected_size = int(expected_files[relative]["size"])
                    digest = _digest_stream_bounded(stream, details, relative, expected_size)
                else:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
            files[relative] = {"sha256": digest, "size": details.st_size, "mode": stat.S_IMODE(details.st_mode)}
        else:
            raise ValueError(f"State backup does not copy special files: {relative}")


def _inventory(
    root: Path, exclusions=frozenset(), *, expected_files: dict[str, dict] | None = None,
) -> tuple[dict, list[str]]:
    if not root.is_dir() or _is_link(root):
        raise ValueError(f"State backup requires a real directory: {root}")
    files, directories = {}, []
    with _pin_backup_directory(root, "State backup root") as root_fd:
        _inventory_pinned(
            root, Path(), exclusions, files, directories, dir_fd=root_fd, expected_files=expected_files,
        )
    return dict(sorted(files.items())), sorted(directories)


@contextmanager
def _database(path: Path, *, sealed: bool = False):
    if not path.is_file() or _is_link(path):
        raise ValueError(f"No regular state database at {path}")
    try:
        uri = path.resolve().as_uri() + "?mode=ro" + ("&immutable=1" if sealed else "")
        with tracked_connection(path, lambda: open_database(uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            yield db
    except sqlite3.Error as error:
        raise ValueError(f"State database operation failed at {path}: {error}") from error


def info(root: Path) -> dict:
    database = root / "ergora.sqlite3"
    header = peek_header_ids(database)
    if header is not None and header[:2] not in ((0, 0), (SCHEMA_VERSION, APPLICATION_ID)):
        return {"home": str(root), "database_schema_version": header[0], "current_schema_version": SCHEMA_VERSION,
                "supported": False, "upgrade_required": False}
    with _database(database) as db:
        status, version, _ = inspect_schema(db)
    return {"home": str(root), "database_schema_version": version, "current_schema_version": SCHEMA_VERSION,
            "supported": status in ("current", "uninitialized"), "upgrade_required": status == "uninitialized"}


@contextmanager
def _recovery_file(path: Path):
    descriptor = os.open(
        path,
        os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0),
    )
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"Recovery scope requires an ordinary file: {path}")
        yield stream


def _file_identity(details: os.stat_result) -> tuple:
    return (details.st_dev, details.st_ino, details.st_mode, details.st_size,
            details.st_mtime_ns, details.st_ctime_ns)


def _control_catalog_inputs(root: Path) -> dict[str, tuple]:
    if os.path.lexists(root / "ergora.sqlite3-journal"):
        raise ValueError("Original control database has a rollback journal; recover that offline state before checking the scope")
    snapshot = {}
    for name in ("ergora.sqlite3", "ergora.sqlite3-wal"):
        try:
            details = (root / name).lstat()
        except FileNotFoundError:
            if name == "ergora.sqlite3":
                raise ValueError("No existing Ergora state database in the selected home") from None
            continue
        if not stat.S_ISREG(details.st_mode):
            raise ValueError(f"Control database and sidecars must be ordinary files: {root / name}")
        snapshot[name] = _file_identity(details)
    return snapshot


@contextmanager
def _offline_control_catalog(root: Path):
    # SQLite can write WAL or SHM even with mode=ro. Read retained WAL frames
    # and rebuild SHM in private staging without connecting to the original.
    temporary_base = Path("/tmp").resolve()
    if temporary_base.is_relative_to(root):
        raise ValueError("Control catalog staging requires a temporary directory outside the original control home")
    inputs = _control_catalog_inputs(root)
    with tempfile.TemporaryDirectory(prefix="ergora-recovery-scope-", dir=temporary_base) as temporary:
        staged = Path(temporary)
        changed = "Control database changed while staging recovery scope; stop writers before retrying"
        for name, identity in inputs.items():
            try:
                with _recovery_file(root / name) as reader, (staged / name).open("xb") as writer:
                    if _file_identity(os.fstat(reader.fileno())) != identity:
                        raise ValueError(changed)
                    shutil.copyfileobj(reader, writer)
            except FileNotFoundError as error:
                raise ValueError(changed) from error
        if _control_catalog_inputs(root) != inputs:
            raise ValueError(changed)
        with _database(staged / "ergora.sqlite3") as db:
            if [row[0] for row in db.execute("PRAGMA quick_check")] != ["ok"]:
                raise ValueError("Staged control database integrity check failed")
        yield State(staged, read_only=True)


def _recovery_directory(path: Path, name: str) -> Path:
    if not path.is_absolute() or not path.is_dir() or path.resolve() != path:
        raise ValueError(f"Missing or redirected original {name} directory: {path}")
    return path


def _temporal_file(entry: Path, *, database: bool = False) -> dict:
    target = entry
    try:
        link = os.readlink(entry) if entry.is_symlink() else None
        if link is not None:
            # Keep a direct symlink's exact text and every location tar must cover.
            # A multi-hop link or noncanonical intermediate directory needs manual inventory.
            target = Path(os.path.abspath(entry.parent / link))
            if link != os.path.normpath(link) or entry.resolve(strict=True) != target:
                raise ValueError(f"Recovery scope requires a direct Temporal SQLite link: {entry}")
        with _recovery_file(target) as stream:
            if database:
                if stream.read(16) != b"SQLite format 3\0":
                    raise ValueError(f"Original local Temporal database is not SQLite: {target}")
                stream.seek(0)
            size = os.fstat(stream.fileno()).st_size
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        return {"path": str(entry), "link": link, "payload_path": str(target),
                "size": size, "sha256": digest}
    except FileNotFoundError as error:
        raise ValueError(f"Missing original local Temporal SQLite dependency: {target} (from {entry})") from error


def recovery_scope(root: Path, project_id: str, *, task_id: str | None = None,
                   expected: Path | None = None) -> dict:
    """Observe one registered local stack while its execution writers are stopped."""
    from ergora.configuration import registrations
    from ergora.operations import services
    from ergora.storage.candidate_exports import CandidateRecords
    from ergora.storage.git import GitMaterials

    if sys.platform != "linux":
        raise ValueError("Registered local recovery scope requires Linux; use WSL2")
    control_home = resolve_home(root)
    with _offline_control_catalog(control_home) as catalog:
        project, database = services.local_temporal_recovery(catalog, project_id)
        observed = registrations.status(catalog, project_id)
    publication = registrations.publication_identity(control_home, project)
    if (not observed["consistent"] or observed["sha256"] != publication["sha256"]
            or observed["revision"] != project["revision"]):
        raise ValueError("Original project registration differs from its local publication")
    execution = project["registration"]["definition"]["execution"]
    directories = {"control_home": control_home, "repository": Path(project["repo"]),
                   **{name: Path(value) for name, value in execution.items()}}
    roots = {name: str(_recovery_directory(path, name)) for name, path in directories.items()}
    temporal_database = _temporal_file(database, database=True)
    locations = dict.fromkeys((database, Path(temporal_database["payload_path"])))
    sidecars = [str(location) + suffix for location in locations for suffix in ("-journal", "-wal", "-shm")]
    temporal = {"storage": "local-supervisor-sqlite", "database": temporal_database,
                "sidecars": [_temporal_file(Path(path)) for path in sidecars if os.path.lexists(path)]}

    repository = directories["repository"]
    git = GitMaterials(repository)
    if Path(os.fsdecode(git.read("rev-parse", "--show-toplevel", limit=4096).removesuffix(b"\n"))) != repository:
        raise ValueError("Original registered path is not the restored Git worktree")
    git_paths = {}
    for name, argument in (("directory", "--absolute-git-dir"), ("common_directory", "--git-common-dir")):
        value = git.read("rev-parse", "--path-format=absolute", argument, limit=4096).removesuffix(b"\n")
        git_paths[name] = str(_recovery_directory(Path(os.fsdecode(value)).resolve(), f"Git {name}"))
    git_paths["head"] = git.read("rev-parse", "--verify", "HEAD^{commit}", limit=128).decode("ascii").strip()
    objects = Path(git_paths["common_directory"]) / "objects"
    alternates_file = objects / "info/alternates"
    if os.path.lexists(alternates_file):
        # Git reports the complete alternate list, including borrowed stores of borrowed stores.
        # A missing store can appear only on stderr even when Git exits successfully.
        report = git.read("-c", "core.quotePath=true", "count-objects", "--verbose",
                          limit=32_768, reject_stderr=True)
        borrowed = []
        for line in report.split(b"\n"):
            if line.startswith(b"alternate: "):
                value = line.removeprefix(b"alternate: ")
                if value.startswith(b'"'):
                    value = literal_eval("b" + value.decode("ascii"))
                borrowed.append(str(_recovery_directory(Path(os.fsdecode(value)), "Git alternate object")))
        alternate_targets = set()
        for object_directory in (objects, *map(Path, borrowed)):
            path = object_directory / "info/alternates"
            if path.is_symlink():
                if not path.is_file():
                    raise ValueError(f"Missing or invalid original Git alternates file target: {path}")
                alternate_targets.add(str(path.resolve(strict=True)))
        # Git's fsck accepts missing promised objects. Recovery needs the objects available offline.
        git.read("rev-list", "--quiet", "--objects", "--missing=error", "--all", "--reflog",
                 "--indexed-objects", "HEAD", limit=4096, reject_stderr=True)
        if borrowed:
            git_paths["alternate_object_directories"] = sorted(set(borrowed))
        if alternate_targets:
            git_paths["alternate_file_targets"] = sorted(alternate_targets)

    submission = None
    if task_id is not None:
        submission = CandidateRecords(project, control_home, task_id).submission_status()
    inventory = {"schema_version": 1, "scope": "registered-project-local-recovery",
                 "project": {"id": project_id, "revision": project["revision"], **publication},
                 "roots": roots, "temporal": temporal, "git": git_paths, "submission": submission}
    if expected is None:
        return {"status": "observed", "inventory": inventory}
    with _recovery_file(expected) as stream:
        encoded = stream.read(65_537)
    if len(encoded) > 65_536:
        raise ValueError("Expected recovery scope exceeds 64 KiB")
    record = parse_json(encoded.decode("utf-8"), "expected recovery scope", finite=True, bounded=True)
    if (not isinstance(record, dict) or record.keys() != {"status", "inventory"}
            or record["status"] != "observed" or not isinstance(record["inventory"], dict)
            or record["inventory"].keys() != inventory.keys()):
        raise ValueError("Expected recovery scope must be the original discovery output")
    for section, actual in inventory.items():
        if json.dumps(record["inventory"][section], sort_keys=True) != json.dumps(actual, sort_keys=True):
            raise ValueError(f"Restored {section} differs from the recorded recovery scope")
    return {"status": "verified", "inventory": inventory}


def _check_assets(db: sqlite3.Connection, data: Path, original_home: Path) -> dict:
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    checked = {"skills": 0, "source_snapshots": 0, "agent_definitions": agent_definitions.verify_store(data),
               "workflow_definitions": workflow_definitions.verify_store(data)}
    if "skill_versions" in tables:
        for row in db.execute("SELECT digest,document FROM skill_versions"):
            document = json.loads(row["document"])
            if (not isinstance(document, dict) or not isinstance(document.get("path"), str) or
                    not isinstance(document.get("digest"), str)):
                raise ValueError("Invalid Skill asset record in state backup database")
            try:
                relative = Path(document["path"]).relative_to(original_home).as_posix()
            except ValueError as error:
                raise ValueError("Skill asset path does not belong to the recorded state home") from error
            actual, _ = skill_assets.digest_tree(data / _relative(relative))
            if actual != row["digest"] or document["digest"] != row["digest"]:
                raise ValueError(f"Skill asset identity does not match database: {relative}")
            checked["skills"] += 1
    if "source_snapshots" in tables:
        for row in db.execute("SELECT project,sha FROM source_snapshots"):
            relative = _relative(f"sources/{row['project']}/{row['sha']}.raw")
            with _open_regular(data / relative, relative.as_posix()) as (stream, _):
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
            if actual != row["sha"]:
                raise ValueError(f"Source snapshot identity does not match database: {relative}")
            checked["source_snapshots"] += 1
    return {**checked, **issues.validate_storage(db), **issue_writebacks.validate_storage(db)}


def _validate_manifest_document(encoded: bytes) -> tuple[dict, Path]:
    manifest = json.loads(encoded.decode("utf-8"))
    contracts.validate(manifest, contracts.STATE_BACKUP, "State backup manifest")
    if manifest["platform"] != sys.platform:
        raise ValueError("State backup verification and restore require the recorded platform")
    original_home = Path(manifest["source_home"])
    if not original_home.is_absolute():
        raise ValueError("State backup source_home must be absolute")
    for value in [*manifest["directories"], *manifest["files"]]:
        _relative(value, platform_name=manifest["platform"])
    return manifest, original_home


def _verify_staged_bundle(bundle: Path, encoded: bytes, manifest: dict, original_home: Path) -> dict:
    """Verify inventory, SQLite integrity, and assets inside a private staged backup bundle."""
    data = bundle / "data"
    files, directories = _inventory(data, expected_files=manifest["files"])
    if files.keys() != manifest["files"].keys():
        raise ValueError("State backup file inventory changed (missing or unexpected files)")
    for name, details in files.items():
        if details != manifest["files"][name]:
            raise ValueError(f"State backup file changed: {name}")
    if directories != manifest["directories"]:
        raise ValueError("State backup directory inventory changed")
    with _database(data / "ergora.sqlite3", sealed=True) as db:
        status, version, _ = inspect_schema(db)
        if version != manifest["database_schema_version"] or status not in ("current", "uninitialized"):
            raise ValueError("State backup database version is mismatched or unsupported")
        if [row[0] for row in db.execute("PRAGMA integrity_check")] != ["ok"]:
            raise ValueError("State backup database integrity check failed")
        if status == "current":
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("State backup foreign key check failed")
            verify_blobs(db, data)
        assets = _check_assets(db, data, original_home)
    return {
        "status": "verified", "backup": str(bundle.resolve()), "source_home": str(original_home),
        "platform": manifest["platform"],
        "database_schema_version": version,
        "files": len(files),
        "manifest_sha256": hashlib.sha256(encoded).hexdigest(),
        **assets,
    }


def _stage_backup_from_manifest(
    backup: Path, encoded: bytes, manifest: dict, bundle: Path, *, copy_fn: Any = None,
) -> None:
    """Copy a backup into a private staging bundle strictly from one authenticated manifest."""
    copier = copy_fn or _copy_regular_verified
    bundle_data = bundle / "data"
    bundle_data.mkdir(parents=True, mode=0o700)
    bundle.chmod(0o700)
    manifest_dst = bundle / "manifest.json"
    with open(manifest_dst, "wb") as out:
        out.write(encoded)
        out.flush()
        os.fsync(out.fileno())
    os.chmod(manifest_dst, 0o600)
    for directory in manifest["directories"]:
        _staging_target(bundle_data, directory).mkdir(parents=True, exist_ok=True, mode=0o700)
    src_data = backup / "data"
    with _pin_backup_directory(src_data, "State backup data") as src_data_fd:
        token = _ACTIVE_COPY_ROOT_FD.set(src_data_fd)
        try:
            for name, details in manifest["files"].items():
                copier(
                    src_data, name, _staging_target(bundle_data, name), details,
                )
        finally:
            _ACTIVE_COPY_ROOT_FD.reset(token)


def verify(backup: Path) -> dict:
    if not backup.is_dir() or _is_link(backup) or _is_link(backup / "manifest.json"):
        raise ValueError("State backup and manifest must not be symbolic links")
    try:
        encoded, manifest, original_home = _read_verified_backup_manifest(backup)
    except ValueError as error:
        if "symbolic links" in str(error) or "reparse" in str(error):
            raise ValueError("State backup and manifest must not be symbolic links") from error
        raise
    data = backup / "data"
    files, directories = _inventory(data, expected_files=manifest["files"])
    if files.keys() != manifest["files"].keys():
        raise ValueError("State backup file inventory changed (missing or unexpected files)")
    for name, details in files.items():
        if details != manifest["files"][name]:
            raise ValueError(f"State backup file changed: {name}")
    if directories != manifest["directories"]:
        raise ValueError("State backup directory inventory changed")
    # Run SQLite and asset inspection against a private staged copy rather than reopening mutable paths.
    with _temp_staging_dir(prefix=".ergora-verify-", parent=Path(tempfile.gettempdir()).resolve()) as temporary:
        bundle = temporary / "bundle"
        _stage_backup_from_manifest(backup, encoded, manifest, bundle, copy_fn=_stream_regular_verified)
        staged = _verify_staged_bundle(bundle, encoded, manifest, original_home)
    return {**staged, "backup": str(backup.resolve())}


def create(root: Path, destination: Path, *, offline: bool = False) -> dict:
    if not offline:
        raise ValueError("Stop state writers and external work, then explicitly select --offline")
    destination = destination.expanduser().absolute()
    if destination.exists() or destination.is_symlink():
        raise ValueError("Choose a new backup directory; existing destinations are not replaced")
    destination = destination.resolve()
    if destination.is_relative_to(root):
        raise ValueError("Choose a backup directory outside the state home")
    database = root / "ergora.sqlite3"
    header = peek_header_ids(database)
    if header is not None and header[:2] not in ((0, 0), (SCHEMA_VERSION, APPLICATION_ID)):
        raise ValueError(f"Unsupported state database schema {header[0]}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with _temp_staging_dir(prefix=".ergora-backup-", parent=destination.parent) as temporary:
        bundle = temporary / "bundle"
        data = bundle / "data"
        data.mkdir(parents=True, mode=0o700)
        bundle.chmod(0o700)
        with file_lock(root / ".schema.lock"), _database(database) as db:
            version_before = db.execute("PRAGMA data_version").fetchone()[0]
            status, version, _ = inspect_schema(db)
            if status not in ("current", "uninitialized"):
                raise ValueError(f"Unsupported state database schema {version}")
            files, directories = _inventory(root, _SOURCE_EXCLUSIONS)
            with closing(open_database(data / "ergora.sqlite3", writable=True)) as snapshot:
                db.backup(snapshot)
            (data / "ergora.sqlite3").chmod(0o600)
            for directory in directories:
                (data / _relative(directory)).mkdir(parents=True, exist_ok=True, mode=0o700)
            with _pin_backup_directory(root, "State backup root") as root_fd:
                token = _ACTIVE_COPY_ROOT_FD.set(root_fd)
                try:
                    for name, details in files.items():
                        target = data / _relative(name)
                        _copy_regular_verified(root, name, target, details)
                finally:
                    _ACTIVE_COPY_ROOT_FD.reset(token)
            if _inventory(root, _SOURCE_EXCLUSIONS) != (files, directories) or db.execute("PRAGMA data_version").fetchone()[0] != version_before:
                raise ValueError("State files changed during offline backup; stop writers before retrying")
            copied, copied_directories = _inventory(data)
            for name, details in files.items():
                if copied[name] != details:
                    raise ValueError(f"State file changed while copying: {name}")
            manifest = {"schema_version": 1, "source_home": str(root), "platform": sys.platform,
                        "database_schema_version": version, "created": now(),
                        "directories": copied_directories, "files": copied}
            write_atomic_text(bundle / "manifest.json", json.dumps(manifest, ensure_ascii=True, indent=2) + "\n", mode=0o600)
        _sync_tree(bundle)
        result = verify(bundle)
        if destination.exists() or destination.is_symlink():
            raise ValueError("Backup destination appeared during copying; it was not replaced")
        try:
            publish_directory(bundle, destination)
        except FileExistsError as error:
            raise ValueError("Backup destination appeared during copying; it was not replaced") from error
    return {**result, "status": "backed_up", "backup": str(destination)}


def _read_verified_backup_manifest(backup: Path) -> tuple[bytes, dict, Path]:
    with _pin_backup_directory(backup, "State backup root") as bfd:
        open_kw = {"dir_fd": bfd, "entry_name": "manifest.json"} if bfd is not None else {}
        with _open_regular(backup / "manifest.json", "manifest.json", **open_kw) as (stream, _):
            encoded = stream.read(_MAX_MANIFEST_BYTES + 1)
    if len(encoded) > _MAX_MANIFEST_BYTES:
        raise ValueError("State backup manifest exceeds size limit")
    manifest, original_home = _validate_manifest_document(encoded)
    return encoded, manifest, original_home


def restore(root: Path, backup: Path, *, offline: bool = False) -> dict:
    if not offline:
        raise ValueError("Stop state writers and external work, then explicitly select --offline")
    if not backup.is_dir() or _is_link(backup) or _is_link(backup / "manifest.json"):
        raise ValueError("State backup and manifest must not be symbolic links")
    manifest_bytes, manifest, original_home = _read_verified_backup_manifest(backup)
    if original_home != root:
        raise ValueError("Restore requires the original state home; absolute record paths are not rewritten")
    if root.exists() or root.is_symlink():
        raise ValueError("Restore requires a nonexistent home; keep the existing home aside before restoring")
    src_files, src_directories = _inventory(backup / "data", expected_files=manifest["files"])
    if src_files.keys() != manifest["files"].keys():
        raise ValueError("State backup file inventory changed (missing or unexpected files)")
    for name, details in src_files.items():
        if details != manifest["files"][name]:
            raise ValueError(f"State backup file changed: {name}")
    if src_directories != manifest["directories"]:
        raise ValueError("State backup directory inventory changed")
    root.parent.mkdir(parents=True, exist_ok=True)
    with _temp_staging_dir(prefix=".ergora-restore-", parent=root.parent) as temporary:
        bundle = temporary / "bundle"
        bundle_data = bundle / "data"
        _stage_backup_from_manifest(backup, manifest_bytes, manifest, bundle)
        _sync_tree(bundle)
        staged = _verify_staged_bundle(bundle, manifest_bytes, manifest, original_home)
        result = {**staged, "backup": str(backup.resolve())}
        if root.exists() or root.is_symlink():
            raise ValueError("Restore target appeared during staging; it was not replaced")
        try:
            publish_directory(bundle_data, root)
        except FileExistsError as error:
            raise ValueError("Restore target appeared during staging; it was not replaced") from error
    return {**result, "status": "restored", "home": str(root)}
