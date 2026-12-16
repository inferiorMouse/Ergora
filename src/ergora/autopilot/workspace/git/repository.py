"""Isolated repository snapshot publication, reuse and deletion by verified identity."""

from __future__ import annotations

import errno
import hashlib
import os
import re
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.storage.assets import (
    canonical_json_bytes,
    canonical_sha256,
    make_publish_temp_name,
    parse_json,
    pinned_directory,
    publish_exclusive_at,
    read_regular_bytes,
    write_atomic_bytes,
)
from ergora.storage.state import file_lock

if os.name == "posix":
    import fcntl

_MAX_REPO_VIEW_META_BYTES = 2 << 20
_MAX_REPO_VIEW_FILES = 4096
_MAX_REPO_VIEW_BYTES = 128 << 20


def _open_dir_nofollow(parent_fd: int | None, name: str, *, create: bool = False) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(name, flags, dir_fd=parent_fd) if parent_fd is not None else os.open(name, flags)
    except FileNotFoundError:
        if not create:
            raise
        if parent_fd is not None:
            with suppress(FileExistsError):
                os.mkdir(name, 0o700, dir_fd=parent_fd)
            fd = os.open(name, flags, dir_fd=parent_fd)
        else:
            with suppress(FileExistsError):
                os.mkdir(name, 0o700)
            fd = os.open(name, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError(f"Refusing non-directory: {name}")
        if st.st_uid != os.getuid():
            raise ValueError(f"Refusing directory not owned by current user: {name}")
        os.fchmod(fd, 0o700)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_repo_root_fd(run_dir: Path, *, create: bool = False) -> int:
    with pinned_directory(run_dir) as run_fd:
        if run_fd is None:
            raise OSError("pinned directory descriptor unavailable")
        art_fd = _open_dir_nofollow(run_fd, "artifacts", create=create)
    try:
        return _open_dir_nofollow(art_fd, "workspace-repo", create=create)
    finally:
        os.close(art_fd)


_META_TMP_RE = re.compile(r"^(?:\.meta\.[0-9]+\.[0-9]+\.tmp|\.pending-[A-Za-z0-9._-]+)$")


def _sweep_stale_meta_temps_fd(repo_fd: int) -> None:
    with os.scandir(repo_fd) as entries:
        stale = [entry.name for entry in entries if _META_TMP_RE.fullmatch(entry.name) is not None]
    for name in stale:
        with suppress(OSError):
            os.unlink(name, dir_fd=repo_fd)


@contextmanager
def _lock_repo_fd(repo_fd: int) -> Iterator[None]:
    lock_fd = os.open(".lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=repo_fd)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)


def _rm_entry_fd(parent_fd: int, entry_name: str) -> None:
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    try:
        st = os.lstat(entry_name, dir_fd=parent_fd)
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(st.st_mode):
        with suppress(FileNotFoundError):
            os.unlink(entry_name, dir_fd=parent_fd)
        return
    try:
        child_fd = os.open(entry_name, flags, dir_fd=parent_fd)
    except FileNotFoundError:
        return
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            with suppress(FileNotFoundError):
                os.unlink(entry_name, dir_fd=parent_fd)
            return
        raise
    try:
        os.fchmod(child_fd, 0o700)
        with os.scandir(child_fd) as entries_iter:
            entries = [(entry.name, entry.is_dir(follow_symlinks=False)) for entry in entries_iter]
        for child_name, is_dir in entries:
            if is_dir:
                _rm_entry_fd(child_fd, child_name)
            else:
                with suppress(FileNotFoundError):
                    os.unlink(child_name, dir_fd=child_fd)
    finally:
        os.close(child_fd)
    with suppress(FileNotFoundError):
        os.rmdir(entry_name, dir_fd=parent_fd)


def _read_regular_fd(repo_fd: int, name: str, max_bytes: int) -> bytes:
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(name, open_flags, dir_fd=repo_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Refusing non-regular file: {name}")
        if st.st_size > max_bytes:
            raise ValueError(f"Repository metadata exceeds {max_bytes} bytes")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"Repository metadata exceeds {max_bytes} bytes")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _write_exclusive_meta_fd(repo_fd: int, meta_name: str, data: bytes) -> None:
    tmp_name = make_publish_temp_name(meta_name)
    fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o400, dir_fd=repo_fd)
    try:
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        with suppress(OSError):
            os.unlink(tmp_name, dir_fd=repo_fd)
        raise
    os.close(fd)
    published = False
    try:
        publish_exclusive_at(repo_fd, tmp_name, meta_name)
        published = True
    finally:
        if not published:
            with suppress(OSError):
                os.unlink(tmp_name, dir_fd=repo_fd)


def _verify_meta_view(raw: bytes, commit: str, expected_root: str) -> str:
    from ergora.agents.repository import repo_views

    view = parse_json(raw.decode("utf-8"), "Workspace repository view", finite=True, bounded=True)
    if not isinstance(view, dict) or view.get("commit") != commit or view.get("root") != expected_root:
        raise ValueError("Workspace repository view metadata mismatch")
    repo_views.verify_repo_materialization(view, check_git=view.get("mode") == "git-objects")
    return canonical_sha256(view)


def _is_reparse_or_link_stat(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(
        getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0),
    )


def _unlink_reparse_or_file(target: Path, st: os.stat_result) -> None:
    # Windows directory junctions are reparse points that must be removed with rmdir, never traversed.
    if stat.S_ISDIR(st.st_mode):
        target.rmdir()
    else:
        target.unlink()


def _delete_entry_verified_nonposix(target: Path, expected_stat: os.stat_result) -> None:
    if sys.platform == "win32":
        import ctypes
        import msvcrt

        api = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = ctypes.c_void_p
        api.CreateFileW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, handle, ctypes.c_uint32, ctypes.c_uint32, handle,
        ]
        api.CreateFileW.restype = handle
        api.SetFileInformationByHandle.argtypes = [handle, ctypes.c_int, handle, ctypes.c_uint32]
        api.SetFileInformationByHandle.restype = ctypes.c_int32
        api.CloseHandle.argtypes = [handle]
        api.CloseHandle.restype = ctypes.c_int32
        # DELETE | FILE_READ_ATTRIBUTES, share=0, OPEN_EXISTING, BACKUP_SEMANTICS | OPEN_REPARSE_POINT.
        # Opens files, symlinks, directory junctions, and empty directories without traversing reparse points.
        native = api.CreateFileW(str(target), 0x00010080, 0, None, 3, 0x02200000, None)
        if native == handle(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            crt_fd = msvcrt.open_osfhandle(native, os.O_RDONLY)
        except BaseException:
            api.CloseHandle(native)
            raise
        try:
            if not os.path.samestat(os.fstat(crt_fd), expected_stat):
                raise ValueError(f"Entry identity changed before removal: {target.name}")
            delete_flag = ctypes.c_byte(1)
            if not api.SetFileInformationByHandle(native, 4, ctypes.byref(delete_flag), 1):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            os.close(crt_fd)
        return
    if not os.path.samestat(target.lstat(), expected_stat):
        raise ValueError(f"Entry identity changed before removal: {target.name}")
    _unlink_reparse_or_file(target, expected_stat)


def _rm_entry_nonposix(target: Path) -> None:
    try:
        st = target.lstat()
    except FileNotFoundError:
        return
    if _is_reparse_or_link_stat(st) or not stat.S_ISDIR(st.st_mode):
        _delete_entry_verified_nonposix(target, st)
        return
    # Pin each real directory via NTFS no-delete handle and verify identity before scanning children.
    with pinned_directory(target):
        if not os.path.samestat(st, target.lstat()):
            raise ValueError(f"Directory identity changed during cleanup: {target.name}")
        with os.scandir(target) as entries_iter:
            child_names = [entry.name for entry in entries_iter]
        for child_name in child_names:
            _rm_entry_nonposix(target / child_name)
    _delete_entry_verified_nonposix(target, st)


def _snapshot_metadata(workspace: Path, commit: str, dest: Path, parent_fd: int | None = None) -> tuple[bytes, str]:
    from ergora.agents.repository import repo_views

    view = repo_views.materialize_repo_view(workspace, commit, dest, parent_fd=parent_fd, verify_blobs=True)
    if not isinstance(view, dict) or view.get("commit") != commit or view.get("root") != str(dest):
        raise ValueError("Workspace repository snapshot metadata mismatch")
    raw = canonical_json_bytes(view)
    if len(raw) + 1 > _MAX_REPO_VIEW_META_BYTES:
        raise ValueError("repository view metadata exceeds 2 MiB limit")
    return raw + b"\n", hashlib.sha256(raw).hexdigest()


def _exists_at(directory: int, name: str) -> bool:
    try:
        os.lstat(name, dir_fd=directory)
    except FileNotFoundError:
        return False
    return True


def _freeze_repo_view_posix(run_dir: Path, workspace_dir: Path, commit: str, *, check_only: bool = False) -> str | None:
    dest = run_dir / "artifacts" / "workspace-repo" / commit
    meta_name = f"{commit}.json"
    try:
        repo_fd = _open_repo_root_fd(run_dir, create=not check_only)
    except FileNotFoundError:
        if check_only:
            return None
        raise
    try:
        with _lock_repo_fd(repo_fd):
            if _exists_at(repo_fd, meta_name):
                raw = _read_regular_fd(repo_fd, meta_name, _MAX_REPO_VIEW_META_BYTES)
                return _verify_meta_view(raw, commit, str(dest))
            if check_only:
                return None
            # Only sweep stale publisher temps on cache miss (never scan cache dir on hits).
            _sweep_stale_meta_temps_fd(repo_fd)
            # Confirmed unpublished under lock: remove any orphaned tree before materializing.
            if _exists_at(repo_fd, commit):
                _rm_entry_fd(repo_fd, commit)
            if not os.path.samestat(os.fstat(repo_fd), dest.parent.lstat()):
                raise ValueError("Workspace repository cache directory changed before snapshot")
            try:
                meta_raw, sha = _snapshot_metadata(workspace_dir, commit, dest, repo_fd)
                st_pinned = os.lstat(commit, dir_fd=repo_fd)
                st_path = dest.lstat()
                if not stat.S_ISDIR(st_pinned.st_mode) or (st_pinned.st_dev, st_pinned.st_ino) != (st_path.st_dev, st_path.st_ino):
                    raise ValueError("Workspace repository directory changed during snapshot")
                _write_exclusive_meta_fd(repo_fd, meta_name, meta_raw)
                return sha
            except BaseException:
                with suppress(OSError):
                    if not _exists_at(repo_fd, meta_name):
                        _rm_entry_fd(repo_fd, commit)
                raise
    finally:
        os.close(repo_fd)


def _freeze_repo_view_nonposix(run_dir: Path, workspace_dir: Path, commit: str, *, check_only: bool = False) -> str | None:
    artifacts = run_dir / "artifacts"
    repo_root = artifacts / "workspace-repo"
    if check_only:
        try:
            repo_root.lstat()
        except FileNotFoundError:
            return None
    else:
        ws_identity._ensure_safe_dir(artifacts)
        ws_identity._ensure_safe_dir(repo_root)
    dest = repo_root / commit
    meta_path = repo_root / f"{commit}.json"
    with pinned_directory(repo_root), file_lock(repo_root / ".lock"):
        try:
            meta_path.lstat()
            meta_exists = True
        except FileNotFoundError:
            meta_exists = False
        if meta_exists:
            raw = read_regular_bytes(meta_path, max_bytes=_MAX_REPO_VIEW_META_BYTES, reject_symlink_ancestors=True)
            return _verify_meta_view(raw, commit, str(dest))
        if check_only:
            return None
        _rm_entry_nonposix(dest)
        try:
            meta_raw, sha = _snapshot_metadata(workspace_dir, commit, dest)
            write_atomic_bytes(meta_path, meta_raw, mode=0o400, exclusive=True)
            return sha
        except BaseException:
            try:
                meta_path.lstat()
            except FileNotFoundError:
                with suppress(OSError):
                    _rm_entry_nonposix(dest)
            except OSError:
                pass
            raise


def _freeze_repo_view_cli() -> None:
    mode, run_dir, workspace_dir, commit = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
    if mode not in ("--check-only", "--materialize"):
        raise ValueError("Invalid freeze helper mode")
    if ws_identity._HEX_HASH_RE.fullmatch(commit) is None:
        raise ValueError("Invalid commit hash for workspace repository snapshot")
    check_only = mode == "--check-only"
    worker = _freeze_repo_view_posix if os.name == "posix" else _freeze_repo_view_nonposix
    sha = worker(run_dir, workspace_dir, commit, check_only=check_only)
    if sha is None:
        sys.stdout.write("MISS")
    else:
        sys.stdout.write(f"HIT:{sha}")


def _cleanup_repo_entry_cli() -> None:
    repo_root, entry_name = Path(sys.argv[1]), sys.argv[2]
    if ws_identity._HEX_HASH_RE.fullmatch(entry_name) is None:
        raise ValueError("Invalid cleanup commit entry name")
    if os.name != "posix":
        try:
            repo_root.lstat()
        except FileNotFoundError:
            return
        with pinned_directory(repo_root), file_lock(repo_root / ".lock"):
            meta = repo_root / f"{entry_name}.json"
            try:
                meta.lstat()
            except FileNotFoundError:
                _rm_entry_nonposix(repo_root / entry_name)
            else:
                raise ValueError("Refusing to delete published repository snapshot")
        return
    try:
        if repo_root.name == "workspace-repo" and repo_root.parent.name == "artifacts":
            repo_fd = _open_repo_root_fd(repo_root.parent.parent, create=False)
        else:
            with pinned_directory(repo_root) as pinned_fd:
                if pinned_fd is None:
                    raise OSError("pinned directory descriptor unavailable")
                repo_fd = os.dup(pinned_fd)
    except FileNotFoundError:
        return
    try:
        with _lock_repo_fd(repo_fd):
            if _exists_at(repo_fd, f"{entry_name}.json"):
                raise ValueError("Refusing to delete published repository snapshot")
            _rm_entry_fd(repo_fd, entry_name)
    finally:
        os.close(repo_fd)
