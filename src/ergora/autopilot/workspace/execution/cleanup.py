"""Identity-checked, descriptor-bounded cleanup of materialized trees."""

from __future__ import annotations

import os
import shutil
from contextlib import suppress
from pathlib import Path

from ergora.storage.assets import is_link
from ergora.storage.cleanup import remove_tree_at


def _remove_materialized_dir_at(
    parent: Path,
    name: str,
    *,
    expected_dev: int | None = None,
    expected_ino: int | None = None,
) -> bool:
    """Remove a host-owned scratch/materialization directory pinned under parent with exact inode verification."""
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        return False
    target = parent / name
    if os.name == "posix":
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            parent_fd = os.open(parent, dir_flags)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        try:
            return remove_tree_at(parent_fd, name, expected_dev=expected_dev, expected_ino=expected_ino)
        finally:
            with suppress(OSError):
                os.close(parent_fd)
    if not os.path.lexists(target) or is_link(target):
        return not os.path.lexists(target)
    for dirpath, _, filenames in os.walk(target):
        for fname in filenames:
            p = Path(dirpath) / fname
            if not is_link(p):
                with suppress(OSError):
                    os.chmod(p, 0o600)
    with suppress(OSError):
        shutil.rmtree(target, ignore_errors=False)
    return not os.path.lexists(target)
