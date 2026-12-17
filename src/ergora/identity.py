"""Canonical JSON bytes used to bind stored and native receipts."""

import hashlib
import json
import re

RUN_ID_RE = re.compile(r"^[a-f0-9]{12,64}$")


def canonical_json_bytes(value: object) -> bytes:
    """Encode structured JSON deterministically without NaN/Infinity."""
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode('utf-8')


def canonical_sha256(value: object) -> str:
    """Compute the canonical SHA-256 digest of a JSON-compatible value."""
    return sha256_bytes(canonical_json_bytes(value))


def sha256_bytes(raw: bytes) -> str:
    """Hash the complete, already encoded bytes."""
    return hashlib.sha256(raw).hexdigest()
