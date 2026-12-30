"""Immutable record decoding and bounded file trees with original content identity."""

import ctypes
import errno
import hashlib
import json
import math
import os
import stat
import sys
import time
import uuid
from collections.abc import Callable
from contextlib import ExitStack, closing, contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from ergora.identity import canonical_json_bytes as canonical_json_bytes
from ergora.identity import canonical_sha256 as canonical_sha256

INPUT_LIMIT = 1_048_576
MAX_TREE_BYTES = 10_000_000


class _FileSizeError(ValueError):
    """A bounded file read exceeded its byte limit."""


class BundleCapacityError(ValueError):
    """The combined tree exceeds its byte, file count, directory count or depth limit."""


class WindowsReparsePointError(ValueError):
    """The opened Windows handle names a reparse point."""


def check_document_tree(value: Any, label: str) -> None:
    """Apply the standard depth and element bound to a decoded document tree."""
    if not isinstance(value, dict | list):
        return
    pending: list[tuple[Any, int]] = [(value, 1)]
    values = 1
    while pending:
        item, depth = pending.pop()
        if isinstance(item, dict):
            n = len(item)
            if n:
                child_depth = depth + 1
                values += n * 2
                if child_depth > 64 or values > 100_000:
                    raise ValueError(f"{label} exceeds 64 levels / 100000 values")
                for child in item.values():
                    if isinstance(child, dict | list):
                        pending.append((child, child_depth))
        else:
            n = len(item)
            if n:
                child_depth = depth + 1
                values += n
                if child_depth > 64 or values > 100_000:
                    raise ValueError(f"{label} exceeds 64 levels / 100000 values")
                for child in item:
                    if isinstance(child, dict | list):
                        pending.append((child, child_depth))


class _DuplicateKeyError(ValueError):
    def __init__(self, key: str) -> None:
        self.key = key


class _NonFiniteNumberError(ValueError):
    def __init__(self, token: str) -> None:
        self.token = token


def _unique_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value = dict(pairs)
    if len(value) != len(pairs):
        seen: set[str] = set()
        for key, _ in pairs:
            if key in seen:
                raise _DuplicateKeyError(key)
            seen.add(key)
    return value


def _finite_number(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise _NonFiniteNumberError(token)
    return value


_UNIQUE_DECODER = json.JSONDecoder(object_pairs_hook=_unique_object_pairs)
_FINITE_UNIQUE_DECODER = json.JSONDecoder(
    object_pairs_hook=_unique_object_pairs,
    parse_float=_finite_number,
    parse_constant=_finite_number,
)


def parse_json(text: str, label: str, *, finite: bool = False, bounded: bool = False) -> Any:
    """Decode JSON; observation callers can require finite and bounded data trees."""
    try:
        if type(text) is str and not text.startswith("\ufeff"):
            decoder = _FINITE_UNIQUE_DECODER if finite else _UNIQUE_DECODER
            value = decoder.decode(text)
        elif finite:
            value = json.loads(
                text,
                object_pairs_hook=_unique_object_pairs,
                parse_float=_finite_number,
                parse_constant=_finite_number,
            )
        else:
            value = json.loads(text, object_pairs_hook=_unique_object_pairs)
    except _DuplicateKeyError as error:
        raise ValueError(f"Duplicate JSON key in {label}: {error.key}") from None
    except _NonFiniteNumberError as error:
        raise ValueError(f"Non-finite JSON number in {label}: {error.token}") from None
    if bounded:
        check_document_tree(value, label)
    return value


def observation_bytes(value: Any, limit: int = INPUT_LIMIT) -> bytes:
    """Encode a bounded finite JSON observation and enforce its complete byte limit."""
    pending, count = [(value, 0)], 0
    while pending:
        item, depth = pending.pop()
        count += 1
        if depth > 64 or count > 100_000:
            raise ValueError('Configuration observation exceeds its complete bounds')
        if isinstance(item, dict):
            if not all(isinstance(key, str) for key in item):
                raise ValueError('Configuration observation keys must be strings')
            pending.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            pending.extend((child, depth + 1) for child in item)
        elif item is not None and type(item) not in (str, bool, int, float):
            raise ValueError('Configuration observations must be finite JSON values')
    try:
        raw = canonical_json_bytes(value)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise ValueError('Configuration observations must be finite bounded JSON') from error
    if len(raw) > limit:
        raise ValueError('Configuration observation exceeds its complete read capacity')
    return raw


def relative_path(value: str, label: str = "Definition") -> Path:
    path = PurePosixPath(value)
    if (not path.parts or path.is_absolute() or PureWindowsPath(value).drive or
            path.as_posix() != value or any(part in (".", "..") for part in path.parts) or
            any(char in value for char in '\\:<>"|?*') or any(ord(char) < 32 for char in value) or
            any(part.endswith((".", " ")) or PureWindowsPath(part).is_reserved() for part in path.parts)):
        raise ValueError(f"{label} resource requires a portable relative path: {value!r}")
    return Path(*path.parts)


def relative_input_path(value: Any) -> str:
    """Validate an ordinary normalized POSIX relative path without traversal segments."""
    if (not isinstance(value, str) or not value or '\\' in value or '\x00' in value
            or PurePosixPath(value).is_absolute() or str(PurePosixPath(value)) != value
            or any(part in ('.', '..') for part in value.split('/'))):
        raise ValueError('Configuration input paths must be ordinary relative paths')
    return value


def check_input_path(path: Path | str, root: Path | str) -> Path:
    """Ensure a relative path beneath root contains no symlinks or reparse points."""
    selected_path, selected_root = Path(path), Path(root)
    relative_input_path(selected_path.relative_to(selected_root).as_posix())
    for candidate in (selected_path, *selected_path.parents):
        try:
            linked = is_link(candidate)
        except FileNotFoundError:
            continue
        if linked:
            raise ValueError('Configuration input publications cannot use symlinks or reparse points')
    return selected_path


def read_raw(path: Path | str, limit: int = INPUT_LIMIT) -> bytes:
    """Read an ordinary bounded file without waiting on a FIFO or following links."""
    selected = Path(path)
    check_input_path(selected, selected.parent)
    descriptor = os.open(selected, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
                         | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0))
    with os.fdopen(descriptor, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError('Configuration inputs require ordinary files')
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('Complete configuration publication exceeds its read capacity')
    return raw


def read_windows_contract(path: Path, limit: int = INPUT_LIMIT) -> bytes:
    """Read the pinned regular file with concurrent writers excluded."""
    path = check_input_path(path.absolute(), path.absolute().parent)
    fd = open_windows_nofollow_fd(path, share_write=False)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Contract must be a regular file")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Contract exceeds size limit")
    return raw


def fsync_directory(directory: Path, *, nofollow_ancestors: bool = False) -> None:
    """Flush directory entry updates on POSIX filesystems that support O_DIRECTORY."""
    if not hasattr(os, 'O_DIRECTORY'):
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, 'O_NOFOLLOW', 0)
    if nofollow_ancestors and _supports_pinned_open():
        descriptor = _open_from_root(directory.absolute(), flags)
    else:
        descriptor = os.open(directory, flags)
    try:
        try:
            os.fsync(descriptor)
        except InterruptedError:
            os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_synced_bytes(descriptor: int, data: bytes, mode: int) -> None:
    with os.fdopen(descriptor, 'wb') as stream:
        if os.name != 'nt':
            os.fchmod(stream.fileno(), mode)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


_AT_FDCWD_LINUX = -100
_AT_FDCWD_DARWIN = -2
_RENAME_NOREPLACE = 1
_DARWIN_RENAME_EXCL = 0x00000004


def _linux_renameat2_noreplace(
    src_name: str, dst_name: str, *, dir_fd: int | None = None, require_symbol: bool = False,
) -> bool:
    """Attempt atomic single-link RENAME_NOREPLACE on Linux; return False if unsupported."""
    if sys.platform != 'linux':
        return False
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, 'renameat2', None)
    if renameat2 is None:
        if require_symbol:
            raise ValueError("Atomic publication requires Linux renameat2")
        return False
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    renameat2.restype = ctypes.c_int
    fd = _AT_FDCWD_LINUX if dir_fd is None else dir_fd
    ctypes.set_errno(0)
    rc = renameat2(fd, os.fsencode(src_name), fd, os.fsencode(dst_name), _RENAME_NOREPLACE)
    if rc == 0:
        return True
    err = ctypes.get_errno()
    if err in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
        return False
    raise OSError(err, os.strerror(err), dst_name)


def _darwin_renameatx_noreplace(
    src_name: str, dst_name: str, *, dir_fd: int | None = None,
) -> bool:
    """Attempt atomic single-link renameatx_np(RENAME_EXCL) on macOS; return False if unsupported."""
    if sys.platform != 'darwin':
        return False
    libc = ctypes.CDLL(None, use_errno=True)
    renameatx_np = getattr(libc, 'renameatx_np', None)
    if renameatx_np is None:
        return False
    renameatx_np.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    renameatx_np.restype = ctypes.c_int
    fd = _AT_FDCWD_DARWIN if dir_fd is None else dir_fd
    ctypes.set_errno(0)
    rc = renameatx_np(fd, os.fsencode(src_name), fd, os.fsencode(dst_name), _DARWIN_RENAME_EXCL)
    if rc == 0:
        return True
    err = ctypes.get_errno()
    if err in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP):
        return False
    raise OSError(err, os.strerror(err), dst_name)


def _destination_tag(destination_name: str) -> str:
    return hashlib.sha256(destination_name.encode('utf-8')).hexdigest()[:16]


def _publisher_pending_name(destination_name: str) -> str:
    return f'.pending-j-{_destination_tag(destination_name)}'


@contextmanager
def _publish_lock_at(directory_fd: int):
    import fcntl

    # The directory itself is the stable lock identity. Reopen it for an independent
    # lock owner even if two writers share an O_PATH descriptor. A sibling lock file
    # would become spurious content in sealed source and review-packet inventories.
    lock_fd = os.open('.', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=directory_fd)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)


def _fsync_dir_fd(directory_fd: int) -> None:
    """Fsync a pinned POSIX directory descriptor, reopening '.' O_RDONLY when given a Linux O_PATH fd."""
    try:
        os.fsync(directory_fd)
    except OSError as error:
        if error.errno != errno.EBADF:
            raise
        sync_fd = os.open('.', os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0), dir_fd=directory_fd)
        try:
            os.fsync(sync_fd)
        finally:
            os.close(sync_fd)


def make_publish_temp_name(destination_name: str) -> str:
    """Return a bounded publisher-owned sibling temporary filename bound to destination_name."""
    if not destination_name or Path(destination_name).name != destination_name or destination_name in ('.', '..'):
        raise ValueError('Expected a single filename for exclusive publication')
    return f'.pending-{_destination_tag(destination_name)}-{uuid.uuid4().hex[:16]}'


def _is_valid_publish_temp_name(destination_name: str, temp_name: Any) -> bool:
    prefix = f'.pending-{_destination_tag(destination_name)}-'
    return (isinstance(temp_name, str) and Path(temp_name).name == temp_name
            and temp_name.startswith(prefix) and len(temp_name) > len(prefix))


def _find_matching_journal_jtmp(
    directory_fd: int, destination_name: str, expected_dev: int, expected_ino: int,
) -> str | None:
    prefix = f'.jtmp-{_destination_tag(destination_name)}-'
    try:
        names = os.listdir(directory_fd)
    except OSError as error:
        if error.errno != errno.EBADF:
            return None
        try:
            list_fd = os.open('.', os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_CLOEXEC', 0), dir_fd=directory_fd)
        except OSError:
            return None
        try:
            names = os.listdir(list_fd)
        except OSError:
            return None
        finally:
            os.close(list_fd)
    for name in names:
        if not name.startswith(prefix):
            continue
        try:
            st = os.lstat(name, dir_fd=directory_fd)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode) and (st.st_dev, st.st_ino) == (expected_dev, expected_ino):
            return name
    return None


def _parse_publish_journal_doc(raw: bytes, destination_name: str) -> dict | None:
    if len(raw) > 1024:
        return None
    try:
        doc = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return None
    if (not isinstance(doc, dict) or doc.get('schema_version') != 1
            or doc.get('destination_name') != destination_name
            or not _is_valid_publish_temp_name(destination_name, doc.get('temp_name'))
            or type(doc.get('st_dev')) is not int or type(doc.get('st_ino')) is not int):
        return None
    return doc


def _read_publish_journal_at(
    directory_fd: int, pending_name: str, destination_name: str,
) -> tuple[dict, str | None] | None:
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(pending_name, flags, dir_fd=directory_fd)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 1024:
            return None
        orphan_jtmp: str | None = None
        if st.st_nlink == 2:
            orphan_jtmp = _find_matching_journal_jtmp(directory_fd, destination_name, st.st_dev, st.st_ino)
            if orphan_jtmp is None:
                return None
        elif st.st_nlink != 1:
            return None
        raw = os.read(fd, 1025)
    finally:
        os.close(fd)
    doc = _parse_publish_journal_doc(raw, destination_name)
    return None if doc is None else (doc, orphan_jtmp)


def _write_publish_journal_exclusive_at(
    directory_fd: int, pending_name: str, destination_name: str, temporary_name: str,
) -> None:
    if not _is_valid_publish_temp_name(destination_name, temporary_name):
        raise ValueError(f'Exclusive publication requires a publisher-owned temporary name: {temporary_name}')
    tmp_info = os.lstat(temporary_name, dir_fd=directory_fd)
    if not stat.S_ISREG(tmp_info.st_mode):
        raise ValueError(f'Expected regular temporary file for exclusive publication: {temporary_name}')
    payload = canonical_json_bytes({
        'schema_version': 1,
        'destination_name': destination_name,
        'temp_name': temporary_name,
        'st_dev': tmp_info.st_dev,
        'st_ino': tmp_info.st_ino,
    })
    jtmp = f'.jtmp-{_destination_tag(destination_name)}-{uuid.uuid4().hex[:16]}'
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    jfd = os.open(jtmp, flags, 0o600, dir_fd=directory_fd)
    moved = False
    try:
        try:
            with os.fdopen(jfd, 'wb') as stream:
                jfd = -1
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            if jfd >= 0:
                os.close(jfd)
        if (
            _linux_renameat2_noreplace(jtmp, pending_name, dir_fd=directory_fd)
            or _darwin_renameatx_noreplace(jtmp, pending_name, dir_fd=directory_fd)
        ):
            moved = True
            _fsync_dir_fd(directory_fd)
            return
        os.link(jtmp, pending_name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd, follow_symlinks=False)
        _fsync_dir_fd(directory_fd)
    finally:
        if not moved:
            with suppress(FileNotFoundError, OSError):
                os.unlink(jtmp, dir_fd=directory_fd)
    _fsync_dir_fd(directory_fd)


def _matched_pending_temp(
    directory_fd: int, pending_name: str, destination_name: str, fresh: os.stat_result,
) -> tuple[str, str | None] | None:
    loaded = _read_publish_journal_at(directory_fd, pending_name, destination_name)
    if loaded is None:
        return None
    journal, orphan_jtmp = loaded
    temp_name = journal['temp_name']
    if (journal['st_dev'], journal['st_ino']) != (fresh.st_dev, fresh.st_ino):
        return None
    temp_info = os.lstat(temp_name, dir_fd=directory_fd)
    if not stat.S_ISREG(temp_info.st_mode) or not os.path.samestat(temp_info, fresh):
        return None
    return temp_name, orphan_jtmp


def _recover_publisher_pending_link(
    directory_fd: int, destination_name: str, file_fd: int, details: os.stat_result,
) -> bool:
    """Recover a publisher-owned pending hard link left by a crash during portable POSIX link/unlink."""
    if os.name != 'posix' or details.st_nlink != 2:
        return False
    pending_name = _publisher_pending_name(destination_name)
    try:
        with _publish_lock_at(directory_fd):
            fresh = os.fstat(file_fd)
            if not stat.S_ISREG(fresh.st_mode):
                return False
            if fresh.st_nlink == 1:
                return True
            matched = (
                _matched_pending_temp(directory_fd, pending_name, destination_name, fresh)
                if fresh.st_nlink == 2
                else None
            )
            if matched is None:
                return False
            temp_name, orphan_jtmp = matched
            os.unlink(temp_name, dir_fd=directory_fd)
            if orphan_jtmp is not None:
                with suppress(FileNotFoundError, OSError):
                    os.unlink(orphan_jtmp, dir_fd=directory_fd)
            with suppress(FileNotFoundError, OSError):
                os.unlink(pending_name, dir_fd=directory_fd)
            _fsync_dir_fd(directory_fd)
            return True
    except OSError:
        return False


def _cleanup_prior_journal_locked(directory_fd: int, pending_name: str, destination_name: str) -> None:
    try:
        os.lstat(pending_name, dir_fd=directory_fd)
    except FileNotFoundError:
        return
    loaded = _read_publish_journal_at(directory_fd, pending_name, destination_name)
    if loaded is None:
        raise FileExistsError(errno.EEXIST, 'Refusing to overwrite existing foreign publish marker', pending_name)
    journal, orphan_jtmp = loaded
    temp_name = journal['temp_name']
    dst_info = None
    with suppress(FileNotFoundError):
        dst_info = os.lstat(destination_name, dir_fd=directory_fd)
    with suppress(FileNotFoundError):
        tmp_info = os.lstat(temp_name, dir_fd=directory_fd)
        if stat.S_ISREG(tmp_info.st_mode) and (tmp_info.st_dev, tmp_info.st_ino) == (journal['st_dev'], journal['st_ino']):
            os.unlink(temp_name, dir_fd=directory_fd)
    if orphan_jtmp is not None:
        with suppress(FileNotFoundError, OSError):
            os.unlink(orphan_jtmp, dir_fd=directory_fd)
    with suppress(FileNotFoundError):
        os.unlink(pending_name, dir_fd=directory_fd)
    _fsync_dir_fd(directory_fd)
    if dst_info is not None:
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), destination_name)


def publish_exclusive_at(
    directory_fd: int,
    temporary_name: str,
    destination_name: str,
    *,
    sync_dir=None,
    on_linked: Callable[[], None] | None = None,
) -> None:
    """Atomically publish a synced sibling temporary file inside a pinned POSIX directory without replacing."""
    sync = sync_dir or (lambda: _fsync_dir_fd(directory_fd))
    if (
        _linux_renameat2_noreplace(temporary_name, destination_name, dir_fd=directory_fd)
        or _darwin_renameatx_noreplace(temporary_name, destination_name, dir_fd=directory_fd)
    ):
        if on_linked is not None:
            on_linked()
        sync()
        return
    pending_name = _publisher_pending_name(destination_name)
    with _publish_lock_at(directory_fd):
        _cleanup_prior_journal_locked(directory_fd, pending_name, destination_name)
        _write_publish_journal_exclusive_at(directory_fd, pending_name, destination_name, temporary_name)
        linked = False
        try:
            os.link(temporary_name, destination_name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd, follow_symlinks=False)
            linked = True
            if on_linked is not None:
                on_linked()
            sync()
            os.unlink(temporary_name, dir_fd=directory_fd)
            sync()
            with suppress(FileNotFoundError, OSError):
                os.unlink(pending_name, dir_fd=directory_fd)
        except BaseException:
            if not linked:
                with suppress(FileNotFoundError, OSError):
                    os.unlink(pending_name, dir_fd=directory_fd)
            raise


def write_exclusive_bytes_at(directory_fd: int, name: str, data: bytes) -> None:
    """Publish private bytes without replacing a name or reopening a pinned POSIX directory."""
    temporary = make_publish_temp_name(name)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory_fd)
    published = False
    try:
        _write_synced_bytes(descriptor, data, 0o600)
        publish_exclusive_at(directory_fd, temporary, name)
        published = True
    finally:
        if not published:
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=directory_fd)


def write_atomic_bytes_at(
    directory_fd: int,
    name: str,
    data: bytes,
    *,
    mode: int = 0o600,
    on_staged: Callable[[], None] | None = None,
) -> None:
    """Atomically write and replace a file anchored strictly to a pinned POSIX directory descriptor."""
    temporary = make_publish_temp_name(name)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    descriptor = os.open(temporary, flags, 0o600, dir_fd=directory_fd)
    published = False
    try:
        _write_synced_bytes(descriptor, data, mode)
        if on_staged is not None:
            on_staged()
        os.replace(temporary, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        published = True
        _fsync_dir_fd(directory_fd)
    finally:
        if not published:
            with suppress(FileNotFoundError, OSError):
                os.unlink(temporary, dir_fd=directory_fd)


def publish_exclusive_file(
    temporary: Path,
    destination: Path,
    *,
    on_linked: Callable[[], None] | None = None,
) -> None:
    """Durably publish an already-synced sibling temporary file without replacing destination."""
    if os.name == 'nt':
        # Windows MoveFileW fails with FileExistsError if destination exists and leaves no hardlink to unlink.
        _retry_windows_sharing(lambda: os.rename(temporary, destination))
        if on_linked is not None:
            on_linked()
        fsync_directory(destination.parent)
        return
    flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    dir_fd = os.open(destination.parent, flags)
    try:
        publish_exclusive_at(
            dir_fd,
            temporary.name,
            destination.name,
            sync_dir=lambda: fsync_directory(destination.parent),
            on_linked=on_linked,
        )
    finally:
        os.close(dir_fd)


def _retry_windows_sharing(operation, *, codes: tuple[int, ...] = (5, 32)):
    if os.name != 'nt':
        return operation()
    for attempt in range(25):
        try:
            return operation()
        except PermissionError as error:
            if getattr(error, 'winerror', None) not in codes or attempt == 24:
                raise
            time.sleep(0.005 * (attempt + 1))
    raise AssertionError('Unreachable')


def write_atomic_bytes(path: Path, data: bytes, *, mode: int = 0o600, exclusive: bool = False) -> None:
    """Durably write bytes via a sibling temp file, fsync, atomic link/replace, and parent fsync."""
    temp_path = path.parent / make_publish_temp_name(path.name)
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, 'O_NOFOLLOW', 0)
        | getattr(os, 'O_BINARY', 0)
    )
    descriptor = os.open(temp_path, flags, 0o600)
    try:
        _write_synced_bytes(descriptor, data, mode)
        if exclusive:
            publish_exclusive_file(temp_path, path)
        else:
            _retry_windows_sharing(lambda: os.replace(temp_path, path))
            fsync_directory(path.parent)
    finally:
        if temp_path.exists():
            _retry_windows_sharing(lambda: temp_path.unlink(missing_ok=True))


def write_immutable_record(path: Path, value: object) -> None:
    """Create a JSON record once. A retry may observe the same canonical value."""
    raw = (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        write_atomic_bytes(path, raw, exclusive=True)
    except FileExistsError:
        if canonical_sha256(json.loads(read_raw(path, max(len(raw), 16 * INPUT_LIMIT)))) != canonical_sha256(value):
            raise ValueError(f'Immutable file already exists with different content: {path}') from None
        fsync_directory(path.parent)


def write_atomic_text(path: Path, content: str, *, mode: int = 0o600, exclusive: bool = False) -> None:
    """Durably write UTF-8 text with LF newlines via write_atomic_bytes."""
    write_atomic_bytes(path, content.encode('utf-8'), mode=mode, exclusive=exclusive)


def open_windows_nofollow_fd(path: Path, *, share_write: bool, writable: bool = False, directory: bool = False) -> int:
    """Open the final Windows path without traversing a reparse point, then transfer it to the CRT."""
    if sys.platform != 'win32':
        raise OSError('Windows file opening requires Windows')
    name = str(path)
    if '\0' in name:
        raise ValueError('File path contains an embedded null character')
    import msvcrt

    api = ctypes.WinDLL('kernel32', use_last_error=True)
    handle = ctypes.c_void_p
    api.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                               handle, ctypes.c_uint32, ctypes.c_uint32, handle]
    api.CreateFileW.restype = handle
    api.GetFileInformationByHandleEx.argtypes = [handle, ctypes.c_int, handle, ctypes.c_uint32]
    api.GetFileInformationByHandleEx.restype = ctypes.c_int
    api.CloseHandle.argtypes = [handle]
    api.CloseHandle.restype = ctypes.c_int
    # The ordinary CRT read shares reads and writes. Frozen contracts share only reads.
    share_mode = 3 if share_write else 1
    # FlushFileBuffers needs GENERIC_WRITE. Readers request only GENERIC_READ.
    access = 0xC0000000 if writable else 0x80000000
    flags = 0x00200000  # FILE_FLAG_OPEN_REPARSE_POINT
    if directory:
        flags |= 0x02000000  # FILE_FLAG_BACKUP_SEMANTICS
        access = 0xA0  # FILE_TRAVERSE | FILE_READ_ATTRIBUTES; omitting FILE_SHARE_DELETE pins against rename/delete
    native = api.CreateFileW(name, access, share_mode, None, 3, flags, None)
    if native == handle(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # FileAttributeTagInfo contains two DWORDs: attributes and reparse tag.
        attributes = (ctypes.c_uint32 * 2)()
        if not api.GetFileInformationByHandleEx(native, 9, ctypes.byref(attributes), ctypes.sizeof(attributes)):
            raise ctypes.WinError(ctypes.get_last_error())
        if attributes[0] & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise WindowsReparsePointError(f'Refusing symlink or reparse point: {path.name}')
        if directory and not attributes[0] & stat.FILE_ATTRIBUTE_DIRECTORY:
            raise NotADirectoryError(name)
        descriptor = msvcrt.open_osfhandle(native, (os.O_RDWR if writable else os.O_RDONLY) | os.O_BINARY)
        native = None  # Only the CRT closes the handle after a successful transfer.
        return descriptor
    finally:
        if native is not None:
            api.CloseHandle(native)


@contextmanager
def fixed_directory(root: Path, label: str, *, create: bool = False):
    """Pin each component without following links, including while creating sidecars."""
    if ".." in root.parts or (root.anchor and not root.is_absolute()):
        raise ValueError(f"{label} requires a complete directory path without traversal segments")
    absolute = root.absolute()
    if sys.platform == "win32":
        with ExitStack() as pins:
            for directory in (*reversed(absolute.parents), absolute):
                if create and directory.name:
                    directory.mkdir(mode=0o700, exist_ok=True)
                # Share read/write (without FILE_SHARE_DELETE) so NTFS pins the directory while permitting child links/renames.
                pin = open_windows_nofollow_fd(directory, share_write=True, directory=True)
                pins.callback(os.close, pin)
            yield None
        return
    if sys.platform == "darwin":
        if not all(hasattr(os, flag) for flag in ("O_DIRECTORY", "O_NOFOLLOW")):
            raise ValueError(f"{label} snapshot reads require POSIX no-follow directory descriptors")
    elif sys.platform != "linux" or not all(hasattr(os, flag) for flag in ("O_PATH", "O_DIRECTORY", "O_NOFOLLOW")):
        raise ValueError(f"{label} snapshot reads require Linux no-follow directory descriptors")
    if PureWindowsPath(root.as_posix()).drive:
        raise ValueError(f"{label} requires a complete directory path without traversal segments")
    descriptor = _directory_fd(absolute, create=create)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _directory_fd(absolute: Path, *, create: bool = False) -> int:
    base_flag = getattr(os, "O_PATH", os.O_RDONLY) if sys.platform == "linux" else os.O_RDONLY
    flags = base_flag | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(absolute.anchor, flags)
    try:
        for part in absolute.parts[1:]:
            try:
                child = os.open(part, flags, dir_fd=descriptor)
            except FileNotFoundError:
                if not create:
                    raise
                with suppress(FileExistsError):
                    os.mkdir(part, mode=0o700, dir_fd=descriptor)
                child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


_RECOVER_PENDING_LINKS = ContextVar("recover_pending_links", default=True)


@contextmanager
def without_publication_recovery():
    """Reject pending links throughout a read-only verification, including nested artifact reads."""
    token = _RECOVER_PENDING_LINKS.set(False)
    try:
        yield
    finally:
        _RECOVER_PENDING_LINKS.reset(token)


@contextmanager
def fixed_file(root: Path, name: str, label: str):
    """Open a regular file beneath the pinned root without blocking on special files."""
    relative = relative_path(name, label)
    if sys.platform == "win32" and not root.anchor:
        root = root.absolute()
    with fixed_directory(root / relative.parent, label) as directory:
        if directory is None:
            path = check_input_path(root / relative, root)
            expected = path.lstat()
            fd = open_windows_nofollow_fd(path, share_write=False)
        else:
            expected = None
            fd = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            details = os.fstat(fd)
            if expected is None:
                if (stat.S_ISREG(details.st_mode) and details.st_nlink == 2 and directory is not None
                        and _RECOVER_PENDING_LINKS.get()
                        and _recover_publisher_pending_link(directory, relative.name, fd, details)):
                    details = os.fstat(fd)
                if not stat.S_ISREG(details.st_mode) or details.st_nlink != 1:
                    raise ValueError(f"{label} resources must be ordinary files without hard links")
            elif (not stat.S_ISREG(details.st_mode) or details.st_nlink > 1
                  or not expected.st_ino or not details.st_ino
                  or not os.path.samestat(expected, details)):
                raise ValueError(f"{label} requires the original regular file without hard links")
            stream = os.fdopen(fd, "rb", buffering=65_536)
        except BaseException:
            os.close(fd)
            raise
        with stream:
            yield stream, details


def _open_from_root(path: Path, leaf_flags: int) -> int:
    """Open the selected path relative to pinned directory descriptors."""
    if not path.name:
        return os.open(path.anchor, leaf_flags)
    parent = _directory_fd(path.parent)
    try:
        return os.open(path.name, leaf_flags, dir_fd=parent)
    finally:
        os.close(parent)


@contextmanager
def pinned_directory(path: Path):
    """Hold a verified directory for publication. Windows denies renames while the handle is open."""
    path = check_input_path(path.absolute(), path.absolute().parent)
    windows = sys.platform == 'win32'
    if windows:
        try:
            # Share read/write (without FILE_SHARE_DELETE) so NTFS pins the directory while permitting child publication.
            descriptor = open_windows_nofollow_fd(path, share_write=True, directory=True)
        except NotADirectoryError as error:
            raise ValueError(f'Expected a directory: {path.name}') from error
    else:
        descriptor = _open_from_root(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield None if windows else descriptor
        if not windows and not os.path.samestat(os.fstat(descriptor), path.lstat()):
            raise ValueError(f'Directory changed during publication: {path.name}')
        check_input_path(path, path.parent)
    finally:
        os.close(descriptor)


def _supports_pinned_open() -> bool:
    return (sys.platform != 'win32' and bool(getattr(os, 'O_NOFOLLOW', 0))
            and hasattr(os, 'O_DIRECTORY') and os.open in os.supports_dir_fd
            and os.listdir in os.supports_fd and os.stat in os.supports_dir_fd)


def read_regular_with_stat(
    path: Path, *, max_bytes: int | None = None, reject_symlink_ancestors: bool = False,
) -> tuple[bytes, os.stat_result]:
    """Return the bytes and identity of the same opened regular file."""
    if reject_symlink_ancestors:
        if not path.name or '..' in path.parts or (path.anchor and not path.is_absolute()):
            raise ValueError('Expected a complete file path without traversal segments')
        path = path.absolute()
    descriptor, expected = _open_regular_fd(path, reject_symlink_ancestors)
    return _read_regular_descriptor(descriptor, path, max_bytes, expected, reject_symlink_ancestors)


def read_regular_bytes(
    path: Path, *, max_bytes: int | None = None, reject_symlink_ancestors: bool = False,
) -> bytes:
    """Read a bounded regular file, with optional no-follow checks on every path component."""
    return read_regular_with_stat(
        path, max_bytes=max_bytes, reject_symlink_ancestors=reject_symlink_ancestors,
    )[0]


def _check_fallback_path(path: Path, reject_symlink_ancestors: bool) -> None:
    if reject_symlink_ancestors:
        check_input_path(path, path.parent)
    elif is_link(path):
        raise ValueError(f'Refusing symlink or reparse point: {path.name}')


def _open_regular_fd(path: Path, reject_symlink_ancestors: bool) -> tuple[int, os.stat_result | None]:
    windows = sys.platform == 'win32'
    nofollow = getattr(os, 'O_NOFOLLOW', 0)
    flags = os.O_RDONLY | nofollow | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0)
    pinned = reject_symlink_ancestors and _supports_pinned_open()
    expected = None
    if not pinned and (reject_symlink_ancestors or windows or not nofollow):
        _check_fallback_path(path, reject_symlink_ancestors)
        expected = path.lstat()
        if not stat.S_ISREG(expected.st_mode):
            raise ValueError(f'Expected a regular file: {path.name}')
    if windows:
        return _retry_windows_sharing(lambda: open_windows_nofollow_fd(path, share_write=True), codes=(32,)), expected
    try:
        descriptor = _open_from_root(path, flags) if pinned else os.open(path, flags)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError(f'Refusing symlink path: {path.name}') from error
        if pinned and error.errno == errno.ENOTDIR:
            raise ValueError(f'Refusing symlink or non-directory ancestor: {path.name}') from error
        raise
    return descriptor, expected


def _read_regular_descriptor(
    descriptor: int, path: Path, max_bytes: int | None, expected: os.stat_result | None,
    reject_symlink_ancestors: bool,
) -> tuple[bytes, os.stat_result]:
    try:
        details = os.fstat(descriptor)
        if not stat.S_ISREG(details.st_mode):
            raise ValueError(f'Expected a regular file: {path.name}')
        if expected is not None:
            # Some Windows lstat results lack a file ID. The reparse and path checks still apply.
            if (sys.platform != 'win32' or expected.st_ino) and not os.path.samestat(expected, details):
                raise ValueError(f'File identity changed during open: {path.name}')
            _check_fallback_path(path, reject_symlink_ancestors)
        if max_bytes is not None and details.st_size > max_bytes:
            raise _FileSizeError(f'File exceeds {max_bytes} byte limit: {path.name}')
        with os.fdopen(descriptor, 'rb', closefd=False) as stream:
            # Size the common read to this file, even when the remaining tree budget is several MB.
            raw = stream.read(details.st_size + 1 if max_bytes is not None else -1)
            if max_bytes is not None and details.st_size < len(raw) <= max_bytes:
                # The file grew after fstat. Read through EOF or the original overflow sentinel.
                raw += stream.read(max_bytes + 1 - len(raw))
    finally:
        os.close(descriptor)
    if max_bytes is not None and len(raw) > max_bytes:
        raise _FileSizeError(f'File exceeds {max_bytes} byte limit: {path.name}')
    return raw, details


def decode_utf8_prefix(window: bytes, *, allow_tail_trim: bool) -> str | None:
    """Decode a complete prefix, trimming only a split final code point."""
    try:
        return window.decode()
    except UnicodeDecodeError as exc:
        if allow_tail_trim and exc.reason == "unexpected end of data" and exc.end == len(window) and exc.start:
            return window[:exc.start].decode()
        return None


def decode_record(raw: bytes) -> dict:
    try:
        value = parse_json(raw.decode(), "execution record", finite=True)
    except (UnicodeError, RecursionError) as error:
        raise ValueError('Execution record is not complete UTF-8 JSON') from error
    if not isinstance(value, dict):
        raise ValueError('Execution record must be a JSON object')
    return value


def manifest_digest(files: dict) -> str:
    """Original Skill identity, shared by on-disk and proposed file manifests."""
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def is_link(path: Path) -> bool:
    return _is_link_stat(path.lstat())


def _is_link_stat(details: os.stat_result) -> bool:
    return stat.S_ISLNK(details.st_mode) or bool(
        getattr(details, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _pin_inventory_directory(
    directory: Path, depth: int, expected: os.stat_result | None, descriptors: list[int], label: str,
) -> int:
    # Keep the current branch open while visiting its children in reverse discovery order.
    while len(descriptors) > depth:
        os.close(descriptors.pop())
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        if descriptors:
            descriptor = os.open(directory.name, flags, dir_fd=descriptors[-1])
        else:
            descriptor = _open_from_root(directory, flags)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError(f"{label} bundles require a real directory without symlinks or reparse points") from error
        raise
    descriptors.append(descriptor)
    if expected is not None and not os.path.samestat(expected, os.fstat(descriptor)):
        raise ValueError(f"{label} directory identity changed during inventory: {directory.name}")
    return descriptor


def _complete_inventory_path(directory: Path, label: str) -> Path:
    if '..' in directory.parts or (directory.anchor and not directory.is_absolute()):
        raise ValueError(f"{label} bundles require a complete directory path without traversal segments")
    return directory.absolute()


def _inventory_root_stat(directory: Path, label: str, strict: bool, pinned: bool) -> os.stat_result | None:
    if pinned:
        return None
    if strict:
        if directory.name:
            _check_fallback_path(directory, True)
        details = directory.lstat()
        if _is_link_stat(details) or not stat.S_ISDIR(details.st_mode):
            raise ValueError(f"{label} bundles require a real directory without symlinks or reparse points")
        return details
    if is_link(directory) or not directory.is_dir():
        raise ValueError(f"{label} bundles require a real directory without symlinks or reparse points")
    return None


def _check_directory_identity(directory: Path, expected: os.stat_result, label: str) -> None:
    message = f"{label} directory identity changed during inventory: {directory.name}"
    try:
        details = directory.lstat()
    except (FileNotFoundError, NotADirectoryError) as error:
        raise ValueError(message) from error
    if _is_link_stat(details) or not os.path.samestat(expected, details):
        raise ValueError(message)
    if directory.name:
        _check_fallback_path(directory, True)


def _fallback_directory_paths(parent: Path, expected: os.stat_result, label: str) -> list[Path]:
    _check_directory_identity(parent, expected, label)
    try:
        return list(parent.iterdir())
    finally:
        _check_directory_identity(parent, expected, label)


def _directory_entries(parent: Path, label: str, expected: os.stat_result | None, dir_fd: int | None):
    rejected = f"{label} trees cannot contain symlinks or reparse points"
    if dir_fd is not None:
        for name in os.listdir(dir_fd):
            details = os.lstat(name, dir_fd=dir_fd)
            if _is_link_stat(details):
                raise ValueError(rejected)
            yield parent / name, details
    else:
        paths = parent.iterdir() if expected is None else _fallback_directory_paths(parent, expected, label)
        for path in paths:
            details = path.lstat()
            if _is_link_stat(details):
                raise ValueError(rejected)
            yield path, details


def _inventory_entries(directory: Path, label: str, strict: bool):
    pinned = strict and _supports_pinned_open()
    root_stat = _inventory_root_stat(directory, label, strict, pinned)
    pending = [(directory, 0, root_stat)]
    descriptors: list[int] = []
    try:
        while pending:
            parent, depth, expected = pending.pop()
            dir_fd = _pin_inventory_directory(parent, depth, expected, descriptors, label) if pinned else None
            for path, details in _directory_entries(parent, label, expected, dir_fd):
                yield path, depth, details, dir_fd
                if stat.S_ISDIR(details.st_mode):
                    pending.append((path, depth + 1, details if strict else None))
            if expected is not None and not pinned:
                _check_directory_identity(parent, expected, label)
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def _fsync_member(path: Path, details: os.stat_result, dir_fd: int | None) -> None:
    if not stat.S_ISREG(details.st_mode):
        raise ValueError(f"Expected a regular file: {path.name}")
    if sys.platform == "win32":
        descriptor = open_windows_nofollow_fd(path, share_write=True, writable=True)
    else:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(path if dir_fd is None else path.name, flags, dir_fd=dir_fd)
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or (details.st_ino and not os.path.samestat(details, opened)):
            raise ValueError(f"File identity changed during sync: {path.name}")
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def fsync_tree(root: Path) -> None:
    """Flush regular files, then their directories from leaves to root, refusing links."""
    root = root.parent.resolve(strict=True) / root.name
    directories = [root]
    with closing(_inventory_entries(root, "Asset", strict=True)) as entries:
        for path, _, details, dir_fd in entries:
            if stat.S_ISDIR(details.st_mode):
                directories.append(path)
            else:
                _fsync_member(path, details, dir_fd)
    for directory in reversed(directories):
        fsync_directory(directory, nofollow_ancestors=True)


def _read_strict_entry(path: Path, max_bytes: int | None, dir_fd: int | None) -> tuple[bytes, os.stat_result]:
    if dir_fd is None:
        return read_regular_with_stat(path, max_bytes=max_bytes, reject_symlink_ancestors=True)
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0)
    try:
        descriptor = os.open(path.name, flags, dir_fd=dir_fd)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError(f'Refusing symlink path: {path.name}') from error
        raise
    return _read_regular_descriptor(descriptor, path, max_bytes, None, True)


def _hash_regular_entry(
    path: Path, *, label: str, max_bytes: int, strict: bool, dir_fd: int | None,
) -> tuple[int, str, int]:
    try:
        if strict:
            content, opened = _read_strict_entry(path, max_bytes, dir_fd)
        else:
            content, opened = read_regular_with_stat(path, max_bytes=max_bytes)
    except _FileSizeError as error:
        raise BundleCapacityError(f"{label} bundle exceeds 10 MB / 500 files. {error}") from error
    return len(content), hashlib.sha256(content).hexdigest(), stat.S_IMODE(opened.st_mode) & 0o111


def inventory_tree(directory: Path, *, label: str = "Skill", max_directories: int | None = None,
                   max_depth: int | None = None, reject_symlink_ancestors: bool = False) -> tuple[str, dict, list[str]]:
    if reject_symlink_ancestors:
        directory = _complete_inventory_path(directory, label)
    files, total, directories = {}, 0, []
    with closing(_inventory_entries(directory, label, reject_symlink_ancestors)) as entries:
        for path, depth, details, dir_fd in entries:
            if path.name == ".git":
                raise ValueError(f"{label} bundles cannot contain .git")
            if stat.S_ISDIR(details.st_mode):
                directories.append(path.relative_to(directory).as_posix())
                if ((max_directories is not None and len(directories) > max_directories) or
                        (max_depth is not None and depth >= max_depth)):
                    raise BundleCapacityError(f"{label} bundle exceeds directory count or depth limit")
            elif stat.S_ISREG(details.st_mode):
                if len(files) >= 500:
                    raise BundleCapacityError(f"{label} bundle exceeds 10 MB / 500 files")
                size, digest, executable_bits = _hash_regular_entry(
                    path, label=label, max_bytes=MAX_TREE_BYTES - total,
                    strict=reject_symlink_ancestors, dir_fd=dir_fd,
                )
                total += size
                files[path.relative_to(directory).as_posix()] = {"sha256": digest, "executable_bits": executable_bits}
            else:
                raise ValueError(f"{label} bundles cannot contain special files: {path.name}")
    files = dict(sorted(files.items()))
    digest = manifest_digest(files)
    return digest, files, sorted(directories)


def digest_tree(directory: Path) -> tuple[str, dict]:
    """Keep the established Skill interface, identity and directory acceptance."""
    digest, files, _ = inventory_tree(directory)
    return digest, files


def publish_directory(staged: Path, destination: Path) -> None:
    """Publish a directory and persist the parent entry."""
    rename_exclusive(staged, destination)
    fsync_directory(destination.parent)


def rename_exclusive(staged: Path, destination: Path, *, dir_fd: int | None = None) -> None:
    """Publish without replacement. Unsupported directory renames need serialized publishers."""
    if os.name == "nt":
        staged.rename(destination)
    elif sys.platform == "linux":
        if _linux_renameat2_noreplace(str(staged), str(destination), dir_fd=dir_fd, require_symbol=True):
            return
        source = os.lstat(staged, dir_fd=dir_fd)
        with suppress(FileNotFoundError):
            os.lstat(destination, dir_fd=dir_fd)
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(destination))
        if stat.S_ISDIR(source.st_mode):
            os.rename(staged, destination, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        else:
            os.link(staged, destination, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
            os.unlink(staged, dir_fd=dir_fd)
    elif sys.platform == "darwin":
        if not _darwin_renameatx_noreplace(str(staged), str(destination), dir_fd=dir_fd):
            raise ValueError("Atomic publication requires Linux renameat2, macOS renameatx_np, or Windows")
    else:
        raise ValueError("Atomic publication is supported on Linux, macOS, and Windows")
