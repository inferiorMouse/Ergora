"""Validate handoff identifiers, normalized paths and bounded record values."""

from __future__ import annotations

import math
import os
import re
from pathlib import Path
from typing import Any, TypeGuard

from ergora.autopilot.policy import profiles
from ergora.autopilot.policy._types import AutopilotNotFoundError
from ergora.autopilot.state import _store
from ergora.storage.assets import (
    canonical_json_bytes,
    check_document_tree,
    is_link,
    parse_json,
    read_regular_with_stat,
)
from ergora.storage.state import State

HANDOFF_KINDS = frozenset({"training-experiment", "development-work"})
MAX_HANDOFF_BYTES = 2_097_152
MAX_EVIDENCE_PACKET_BYTES = 1_048_576
MAX_METRICS_BYTES = 65_536
MAX_METRICS_DEPTH = 56
MAX_NOTES_CHARS = 8_192
MAX_SUMMARY_CHARS = 8_192
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")


def _is_exact_int(value: Any) -> TypeGuard[int]:
    return type(value) is int


def _validate_handoff_id(handoff_id: str) -> str:
    if (
        not isinstance(handoff_id, str)
        or _SAFE_ID_RE.fullmatch(handoff_id) is None
        or handoff_id.startswith("evidence-")
    ):
        raise ValueError(f"Invalid Autopilot handoff ID: {handoff_id!r}")
    return handoff_id


def _validate_kind(kind: str) -> str:
    if not isinstance(kind, str) or kind not in HANDOFF_KINDS:
        raise ValueError(f"Unsupported handoff kind {kind!r}; expected one of {sorted(HANDOFF_KINDS)}")
    return kind


def _validate_sha256(value: Any, label: str) -> str:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a 64-character lowercase SHA-256 hex digest")
    return value


def _validate_optional_text(value: Any, label: str, *, max_len: int) -> str:
    if not isinstance(value, str) or "\x00" in value:
        raise ValueError(f"{label} must be a string without NUL bytes")
    cleaned = value.strip()
    if len(cleaned) > max_len:
        raise ValueError(f"{label} exceeds maximum length of {max_len} characters")
    return cleaned


def _push_json_mapping(
    mapping: dict[Any, Any],
    path: str,
    depth: int,
    pending: list[tuple[Any, str, int]],
) -> None:
    for key, child in mapping.items():
        if not isinstance(key, str):
            raise ValueError(f"{path} keys must be strings")
        if profiles.looks_like_credential_key(key):
            raise ValueError(f"Evidence payload must not embed secret or credential fields: {path}.{key}")
        pending.append((child, f"{path}.{key}", depth + 1))


def _validate_finite_json_mapping(
    raw: dict[str, Any],
    label: str,
    *,
    max_bytes: int,
    max_depth: int,
) -> dict[str, Any]:
    check_document_tree(raw, label)
    pending: list[tuple[Any, str, int]] = [(raw, label, 1)]
    while pending:
        current, path, depth = pending.pop()
        if depth > max_depth:
            raise ValueError(f"{label} exceeds maximum nesting depth of {max_depth}: {path}")
        if isinstance(current, dict):
            _push_json_mapping(current, path, depth, pending)
        elif isinstance(current, list):
            pending.extend((child, f"{path}[{idx}]", depth + 1) for idx, child in enumerate(current))
        elif (
            current is None or type(current) in (bool, int, str) or (type(current) is float and math.isfinite(current))
        ):
            continue
        elif type(current) is float:
            raise ValueError(f"Non-finite floating-point value in {path}")
        else:
            raise ValueError(f"Unsupported non-JSON value type {type(current).__name__} in {path}")
    encoded = canonical_json_bytes(raw)
    if len(encoded) > max_bytes:
        raise ValueError(f"{label} exceeds serialized limit of {max_bytes} bytes")
    return parse_json(encoded.decode("utf-8"), label, finite=True, bounded=True)


def _validate_metrics(raw: dict[str, Any] | None) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("Evidence metrics must be a mapping")
    return _validate_finite_json_mapping(
        raw,
        "metrics",
        max_bytes=MAX_METRICS_BYTES,
        max_depth=MAX_METRICS_DEPTH,
    )


def _validate_absolute_normalized_path_str(raw: Any, label: str) -> Path:
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise ValueError(f"{label} must be a non-empty string without NUL bytes")
    if raw.startswith("//") or not os.path.isabs(raw) or os.path.normpath(raw) != raw:
        raise ValueError(f"{label} must be an absolute normalized path: {raw}")
    path = Path(raw)
    if ".." in path.parts:
        raise ValueError(f"{label} must not contain '..' traversal segments: {raw}")
    return path


def _normalize_safe_path(path: Path, label: str, *, require_absolute: bool = False) -> Path:
    if not isinstance(path, Path):
        raise ValueError(f"{label} must be a Path")
    raw_text = str(path)
    if not raw_text or "\x00" in raw_text:
        raise ValueError(f"{label} must be a non-empty path without NUL bytes")
    if ".." in path.parts:
        raise ValueError(f"{label} must not contain '..' traversal segments: {raw_text}")
    if require_absolute:
        _validate_absolute_normalized_path_str(raw_text, label)
    expanded = path.expanduser()
    if "\x00" in str(expanded) or ".." in expanded.parts:
        raise ValueError(f"{label} must not contain '..' traversal segments or NUL bytes")
    return expanded


def _reject_symlink_chain(path: Path, label: str, *, include_self: bool = True) -> None:
    targets = (path, *path.parents) if include_self else path.parents
    for candidate in targets:
        try:
            linked = is_link(candidate)
        except FileNotFoundError:
            continue
        if linked:
            raise ValueError(f"Refusing symlink or reparse point in {label}: {candidate.name or candidate}")


def _read_verified_regular_file(path: Path, *, max_bytes: int, label: str) -> tuple[bytes, Path]:
    """Bind the retained path to the descriptor that supplied the bytes."""
    expanded = _normalize_safe_path(path, label).absolute()
    try:
        raw, opened = read_regular_with_stat(expanded, max_bytes=max_bytes, reject_symlink_ancestors=True)
    except FileNotFoundError:
        raise ValueError(f"{label} does not exist: {expanded}") from None
    _reject_symlink_chain(expanded, label)
    resolved = expanded.resolve(strict=True)
    if not os.path.samestat(resolved.lstat(), opened):
        raise ValueError(f"{label} identity changed after read: {expanded.name}")
    return raw, resolved


def _handoffs_dir(state: State, run_id: str, *, create: bool = False) -> Path:
    run_dir = _store.run_dir(state, run_id)
    if not run_dir.exists():
        raise AutopilotNotFoundError(f"Unknown Autopilot run: {run_id}")
    return profiles.ensure_safe_dir(run_dir / "handoffs", create=create, label="Autopilot handoffs")


def _handoff_path(state: State, run_id: str, handoff_id: str, *, create_dir: bool = False) -> Path:
    safe_hid = _validate_handoff_id(handoff_id)
    directory = _handoffs_dir(state, run_id, create=create_dir)
    path = directory / f"{safe_hid}.json"
    if path.parent != directory:
        raise ValueError("Invalid Autopilot handoff path")
    return path


def _reject_output_inside_handoffs(target: Path, handoffs_dir: Path) -> None:
    resolved_handoffs = handoffs_dir.resolve()
    resolved_target = target.resolve() if target.exists() else target.absolute()
    if resolved_target == resolved_handoffs or resolved_target.is_relative_to(resolved_handoffs):
        raise ValueError("Handoff output_dir must not point inside the run's internal handoffs directory")


def _ensure_output_dir(output_dir: Path, handoffs_dir: Path, *, create: bool) -> Path:
    target = _normalize_safe_path(output_dir, "Handoff output_dir")
    _reject_symlink_chain(target, "Handoff output_dir", include_self=True)
    _reject_output_inside_handoffs(target, handoffs_dir)
    if target.exists() or target.is_symlink():
        if is_link(target) or not target.is_dir():
            raise ValueError(f"Handoff output_dir must be a real non-symlink directory: {target.name}")
    elif create:
        missing: list[Path] = []
        cursor = target
        while not cursor.exists() and not cursor.is_symlink():
            missing.append(cursor)
            if cursor.parent == cursor:
                break
            cursor = cursor.parent
        _reject_symlink_chain(cursor, "Handoff output_dir", include_self=True)
        if not cursor.is_dir():
            raise ValueError(f"Handoff output_dir ancestor must be a real non-symlink directory: {cursor.name}")
        for part in reversed(missing):
            profiles.ensure_safe_dir(part, create=True, label="Handoff output")
    if target.exists():
        _reject_symlink_chain(target, "Handoff output_dir", include_self=True)
        _reject_output_inside_handoffs(target, handoffs_dir)
        export_file = target / "handoff.json"
        if export_file.exists() or export_file.is_symlink():
            raise ValueError(f"Refusing to overwrite existing handoff file: {export_file}")
    return target
