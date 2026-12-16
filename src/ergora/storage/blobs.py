"""Durable, content-addressed binary artifacts."""

import hashlib
import re
import sqlite3
from contextlib import nullcontext
from pathlib import Path

from ergora.storage.assets import (
    fsync_directory,
    is_link,
    read_regular_bytes,
    without_publication_recovery,
    write_atomic_bytes,
)
from ergora.storage.state import State, now

_INLINE_LIMIT = 65_536


def _path(digest: str) -> str:
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("Invalid artifact digest")
    return f"blobs/{digest[:2]}/{digest}"


def _read(root: Path, row: sqlite3.Row) -> bytes:
    digest, size, data, relative = row["sha256"], row["size"], row["inline_blob"], row["cas_relpath"]
    if size >= _INLINE_LIMIT:
        if data is not None or relative != _path(digest):
            raise ValueError("Invalid artifact location")
        data = read_regular_bytes(root / relative, max_bytes=size, reject_symlink_ancestors=True)
    elif data is None or relative is not None:
        raise ValueError("Invalid inline artifact")
    if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Artifact digest mismatch")
    return data


def put_blob(state: State, payload: bytes, media_type: str = "application/octet-stream", *,
             db: sqlite3.Connection | None = None) -> str:
    """Publish durable bytes, optionally binding the row to the caller's State transaction."""
    if state.read_only:
        raise ValueError("Cannot publish artifacts to read-only state")
    digest = hashlib.sha256(payload).hexdigest()
    relative = None
    if len(payload) >= _INLINE_LIMIT:
        relative = _path(digest)
        target = state.root / relative
        for directory in (target.parent.parent, target.parent):
            directory.mkdir(mode=0o700, exist_ok=True)
            if is_link(directory):
                raise ValueError("Artifact directory must not be a link")
            fsync_directory(directory.parent)
        try:
            write_atomic_bytes(target, payload, exclusive=True)
        except FileExistsError:
            fsync_directory(target.parent)
        if read_regular_bytes(target, max_bytes=len(payload), reject_symlink_ancestors=True) != payload:
            raise ValueError("Artifact digest mismatch")
    with state.transaction() if db is None else nullcontext(db) as writer:
        inserted = writer.execute(
            "INSERT INTO artifact_blobs VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(sha256) DO NOTHING",
            (digest, len(payload), media_type, None if relative else payload, relative, now()),
        ).rowcount
        existing = None if inserted else writer.execute("SELECT * FROM artifact_blobs WHERE sha256=?", (digest,)).fetchone()
    if existing is not None:
        _read(state.root, existing)
    return digest


def get_blob(state: State, digest: str) -> bytes:
    row = state.read_query(
        lambda db: db.execute("SELECT * FROM artifact_blobs WHERE sha256=?", (digest,)).fetchone()
    )
    if row is None:
        raise ValueError("Unknown artifact digest")
    return _read(state.root, row)


@without_publication_recovery()
def verify_blob(state: State, sha256: str) -> dict:
    """Authenticate the whole nonempty artifact without publishing or recovering data."""
    payload = get_blob(State(state.root, read_only=True), sha256)
    if not payload:
        raise ValueError("Empty artifact evidence")
    return {"sha256": sha256, "size": len(payload)}


def verify_blobs(db: sqlite3.Connection, root: Path) -> None:
    for row in db.execute("SELECT * FROM artifact_blobs"):
        _read(root, row)
