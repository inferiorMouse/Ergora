"""Run-owned storage and Task MCP transport for frozen operator evidence."""

import hashlib
import json
import re
from pathlib import Path

from ergora.autopilot.policy._types import (
    MAX_CONTEXT_FILE_BYTES,
    MAX_EVIDENCE_FILE_BYTES,
    MAX_EVIDENCE_FILES,
    MAX_TOTAL_CONTEXT_BYTES,
)
from ergora.definitions.workflows import OperatorEvidence
from ergora.storage.assets import canonical_json_bytes, parse_json, read_regular_bytes, write_atomic_bytes


def split_attachment(content: bytes) -> list[bytes]:
    """Preserve lines where possible and split long UTF-8 lines at code point boundaries."""
    parts = []
    start = 0
    while len(content) - start > MAX_CONTEXT_FILE_BYTES:
        end = start + MAX_CONTEXT_FILE_BYTES
        newline = content.rfind(b"\n", start, end)
        if newline >= start:
            end = newline + 1
        else:
            while content[end] & 0xC0 == 0x80:
                end -= 1
        parts.append(content[start:end])
        start = end
    return [*parts, content[start:]]


def task_mcp_parts(files: list[dict]) -> tuple[OperatorEvidence, ...]:
    parts = []
    for snapshot in files:
        item = OperatorEvidence.from_snapshot(snapshot)
        if len(item.content) <= MAX_CONTEXT_FILE_BYTES:
            parts.append(item)
        else:
            parts.extend(OperatorEvidence(f"{item.name[:120]}-part{number:02d}", part)
                         for number, part in enumerate(split_attachment(item.content), 1))
    if len(parts) > MAX_EVIDENCE_FILES:
        total = sum(len(part.content) for part in parts)
        raise ValueError(f"Operator evidence exceeds {MAX_EVIDENCE_FILES} Task MCP attachments after splitting "
                         f"({len(parts)} parts through {parts[-1].name}, {total} bytes, "
                         f"capacity {MAX_EVIDENCE_FILES * MAX_CONTEXT_FILE_BYTES} bytes at {MAX_CONTEXT_FILE_BYTES} bytes per part)")
    return tuple(parts)


def publish(directory: Path, context: dict) -> None:
    files = context.get("evidence_files", [])
    encoded = canonical_json_bytes(files)
    if len(encoded) <= MAX_TOTAL_CONTEXT_BYTES:
        return
    write_atomic_bytes(directory / "operator-evidence.json", encoded, mode=0o400, exclusive=True)
    context["evidence_blob_sha256"] = hashlib.sha256(encoded).hexdigest()


def compact(run: dict) -> dict:
    context = run.get("initial_context", {})
    if "evidence_blob_sha256" not in context or "evidence_files" not in context:
        return run
    if hashlib.sha256(canonical_json_bytes(context["evidence_files"])).hexdigest() != context["evidence_blob_sha256"]:
        raise ValueError("Frozen operator evidence differs from the admitted snapshot")
    return {**run, "initial_context": {k: v for k, v in context.items() if k != "evidence_files"}}


def expand(directory: Path, run: dict) -> dict:
    context = run.get("initial_context", {})
    if "evidence_blob_sha256" not in context:
        return run
    digest = context["evidence_blob_sha256"]
    if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("Frozen operator evidence is missing or invalid")
    try:
        # A single UTF-8 control byte can occupy six bytes in JSON.
        encoded = read_regular_bytes(
            directory / "operator-evidence.json",
            max_bytes=6 * MAX_EVIDENCE_FILE_BYTES + 65_536,
            reject_symlink_ancestors=True,
        )
        if hashlib.sha256(encoded).hexdigest() != digest or "evidence_files" in context:
            raise ValueError("Frozen operator evidence differs from the admitted snapshot")
        parsed = parse_json(encoded.decode("utf-8"), "Frozen operator evidence", finite=True, bounded=True)
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise ValueError("Frozen operator evidence is missing or invalid") from error
    if not isinstance(parsed, list):
        raise ValueError("Frozen operator evidence is missing or invalid")
    return {**run, "initial_context": {**context, "evidence_files": parsed}}
