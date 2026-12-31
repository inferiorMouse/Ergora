"""Descriptor-relative removal of owned POSIX scratch trees."""

from __future__ import annotations

import os
import stat
import sys
from contextlib import suppress
from typing import Any

_DIR_FLAGS = getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


def _check_directory(fd: int, dev: int | None, ino: int | None) -> os.stat_result:
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode) or (dev is not None and ino is not None and (st.st_dev, st.st_ino) != (dev, ino)):
        raise OSError("Cleanup directory identity changed")
    if st.st_uid != os.geteuid():
        raise PermissionError("Cleanup directory belongs to another user")
    return st


def _open_cleanup_dir_verified(parent_fd: int, name: str, expected_dev: int | None, expected_ino: int | None) -> tuple[str, int, int, int]:
    """Restore inaccessible owned directories through a pinned descriptor, then verify the reopened directory."""
    fd = -1
    try:
        try:
            fd = os.open(name, os.O_RDONLY | _DIR_FLAGS, dir_fd=parent_fd)
        except PermissionError:
            if sys.platform != "linux" or not hasattr(os, "O_PATH"):
                raise
            path_fd = os.open(name, os.O_PATH | _DIR_FLAGS, dir_fd=parent_fd)
            try:
                st = _check_directory(path_fd, expected_dev, expected_ino)
                expected_dev, expected_ino = st.st_dev, st.st_ino
                os.chmod(f"/proc/self/fd/{path_fd}", 0o700)
            finally:
                os.close(path_fd)
            fd = os.open(name, os.O_RDONLY | _DIR_FLAGS, dir_fd=parent_fd)
        st = _check_directory(fd, expected_dev, expected_ino)
        with suppress(OSError):
            os.fchmod(fd, 0o700)
        return "ok", fd, st.st_dev, st.st_ino
    except OSError as error:
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)
        return "missing" if isinstance(error, FileNotFoundError) else "error", -1, 0, 0
    except BaseException:
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)
        raise


def _verified_rmdir_at(parent_fd: int, name: str, expected_dev: int, expected_ino: int) -> bool:
    try:
        cur_st = os.lstat(name, dir_fd=parent_fd)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if not stat.S_ISDIR(cur_st.st_mode) or (cur_st.st_dev, cur_st.st_ino) != (expected_dev, expected_ino):
        return False
    try:
        os.rmdir(name, dir_fd=parent_fd)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


MAX_OPEN_CLEANUP_FDS = 64


def _ensure_cleanup_frame_fd(parent_fd: int, stack: list[list[Any]], idx: int) -> int:
    """Return an open verified dir_fd for stack[idx], reopening from the nearest open ancestor if evicted."""
    if idx < 0:
        return parent_fd
    if stack[idx][1] >= 0:
        return int(stack[idx][1])
    anchor = idx - 1
    while anchor >= 0 and stack[anchor][1] < 0:
        anchor -= 1
    cur_fd = parent_fd if anchor < 0 else int(stack[anchor][1])
    owns_cur = False
    keep_from = max(anchor + 1, idx - (MAX_OPEN_CLEANUP_FDS // 2) + 1)
    try:
        for hop in range(anchor + 1, idx + 1):
            h_name, _, h_dev, h_ino, _ = stack[hop]
            status, next_fd, _, _ = _open_cleanup_dir_verified(cur_fd, h_name, h_dev, h_ino)
            if owns_cur:
                with suppress(OSError):
                    os.close(cur_fd)
                owns_cur = False
            if status != "ok":
                raise OSError("Cannot reopen cleanup directory")
            if hop >= keep_from:
                stack[hop][1] = next_fd
                cur_fd = next_fd
                owns_cur = False
            else:
                cur_fd = next_fd
                owns_cur = True
        return int(stack[idx][1])
    finally:
        if owns_cur:
            with suppress(OSError):
                os.close(cur_fd)


def _clear_files(fd: int) -> list[tuple[str, int | None, int | None]]:
    children = []
    for name in os.listdir(fd):
        with suppress(FileNotFoundError):
            st = os.lstat(name, dir_fd=fd)
            if stat.S_ISDIR(st.st_mode):
                children.append((name, st.st_dev, st.st_ino))
            else:
                os.unlink(name, dir_fd=fd)
    return children


def _close_frame(frame: list[Any]) -> None:
    if frame[1] >= 0:
        with suppress(OSError):
            os.close(frame[1])
        frame[1] = -1


def remove_tree_at(parent_fd: int, name: str, *, expected_dev: int | None = None, expected_ino: int | None = None) -> bool:
    """Walk iteratively, retaining a bounded window of verified open ancestors."""
    if not name or "/" in name or name in (".", ".."):
        return False
    stack: list[list[Any]] = []
    pending: list[tuple[str, int | None, int | None]] = [(name, expected_dev, expected_ino)]
    try:
        while pending or stack:
            if pending:
                parent = _ensure_cleanup_frame_fd(parent_fd, stack, len(stack) - 1)
                status, fd, dev, ino = _open_cleanup_dir_verified(parent, *pending[-1])
                if status == "missing":
                    pending.pop()
                    continue
                if status != "ok":
                    return False
                stack.append([pending.pop()[0], fd, dev, ino, None])
                if len(stack) > MAX_OPEN_CLEANUP_FDS:
                    _close_frame(stack[-MAX_OPEN_CLEANUP_FDS - 1])
                pending = stack[-1][4] = _clear_files(fd)
            else:
                frame = stack.pop()
                _close_frame(frame)
                holder = _ensure_cleanup_frame_fd(parent_fd, stack, len(stack) - 1)
                if not _verified_rmdir_at(holder, frame[0], frame[2], frame[3]):
                    return False
                pending = stack[-1][4] if stack else []
        return True
    except OSError:
        return False
    finally:
        for frame in stack:
            _close_frame(frame)
