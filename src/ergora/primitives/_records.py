"""Shared checks and locking for local host records."""

import math
from datetime import UTC, datetime
from pathlib import Path

from ergora.identity import canonical_json_bytes
from ergora.storage.assets import decode_record, read_regular_bytes
from ergora.storage.state import file_lock


def locked(path: Path):
    # Lock a stable sibling, not an inode replaced during publication.
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    return file_lock(path.with_name(path.name + '.lock'))


def read_or_empty(path: Path) -> bytes:
    try:
        return read_regular_bytes(path)
    except FileNotFoundError:
        return b''


def encode_record(record: dict) -> bytes:
    """Refuse lossy JSON coercions (notably non-string keys) before irreversible writes."""
    try:
        raw = canonical_json_bytes(record)
        if decode_record(raw) != record:
            raise ValueError('Record must round-trip as JSON with string object keys')
        return raw
    except (TypeError, RecursionError) as error:
        raise ValueError('Invalid JSON record') from error


def finite(value: object) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def utc_timestamp(value: str) -> bool:
    return isinstance(value, str) and datetime.fromisoformat(value).tzinfo == UTC
