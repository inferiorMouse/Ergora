"""Validate operator evidence packets, file digests and next-round input eligibility."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from ergora.autopilot.coordination import engine
from ergora.autopilot.exports import _handoff_files
from ergora.autopilot.inputs import _admission
from ergora.autopilot.policy import profiles
from ergora.autopilot.policy._types import MAX_EVIDENCE_FILE_BYTES, MAX_EVIDENCE_FILES
from ergora.autopilot.state import _store
from ergora.storage.assets import (
    canonical_json_bytes,
    canonical_sha256,
    check_input_path,
    parse_json,
    relative_input_path,
)

OPERATOR_ATTESTATION_NOTE = (
    "Caller-supplied attestation; SHA-256 verifies file integrity only, not independent runner verification."
)
_EXPECTED_EXTRA_KEYS = frozenset(
    {
        "source_run_id",
        "handoff_id",
        "handoff_kind",
        "handoff_sha256",
        "evidence_id",
        "evidence_sha256",
        "correctness_passed",
        "evidence_trust_level",
        "operator_attestation",
        "summary",
        "metrics",
        "evidence_digests",
    }
)
_EXPECTED_EVIDENCE_FILE_KEYS = frozenset(
    {
        "name",
        "path",
        "repo_relative_path",
        "bytes",
        "sha256",
        "included_in_context_files",
    }
)
_REQUIRED_EVIDENCE_PACKET_KEYS = frozenset(
    {
        "schema_version",
        "kind",
        "evidence_id",
        "recorded_at",
        "project",
        "run_id",
        "handoff_id",
        "handoff_kind",
        "handoff_sha256",
        "execution_authorized",
        "evidence_trust_level",
        "operator_attestation",
        "correctness_passed",
        "summary",
        "metrics",
        "evidence_files",
        "evidence_sha256",
        "next_round_inputs",
        "packet_sha256",
    }
)


def _resolve_context_eligibility(
    abs_path: Path,
    raw: bytes,
    project_repo: Path,
    context_bytes_used: int,
) -> tuple[str | None, bool, int]:
    if not abs_path.is_relative_to(project_repo):
        return None, False, context_bytes_used
    rel = relative_input_path(abs_path.relative_to(project_repo).as_posix())
    if len(rel) > 1024 or rel != rel.strip() or "\n" in rel or "\r" in rel:
        return None, False, context_bytes_used
    check_input_path(project_repo / rel, project_repo)
    if len(raw) > engine.MAX_CONTEXT_FILE_BYTES or context_bytes_used + len(raw) > engine.MAX_TOTAL_CONTEXT_BYTES:
        return rel, False, context_bytes_used
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return rel, False, context_bytes_used
    if "\x00" in text:
        return rel, False, context_bytes_used
    return rel, True, context_bytes_used + len(raw)


def _hash_evidence_files(
    evidence_files: list[Path],
    project_repo: Path,
) -> tuple[list[dict[str, Any]], list[str]]:
    if not isinstance(evidence_files, list) or not (1 <= len(evidence_files) <= MAX_EVIDENCE_FILES):
        raise ValueError(f"evidence_files must be a list of 1 to {MAX_EVIDENCE_FILES} file paths")
    seen_paths: set[Path] = set()
    file_records: list[dict[str, Any]] = []
    context_files: list[str] = []
    context_bytes_used = 0
    for item in evidence_files:
        raw, abs_path = _handoff_files._read_verified_regular_file(
            item,
            max_bytes=MAX_EVIDENCE_FILE_BYTES,
            label="Evidence file",
        )
        if abs_path in seen_paths:
            raise ValueError(f"Duplicate evidence file path: {abs_path.name}")
        seen_paths.add(abs_path)
        digest = hashlib.sha256(raw).hexdigest()
        repo_rel, included, context_bytes_used = _resolve_context_eligibility(
            abs_path,
            raw,
            project_repo,
            context_bytes_used,
        )
        if included and repo_rel is not None:
            context_files.append(repo_rel)
        file_records.append(
            {
                "name": abs_path.name,
                "path": str(abs_path),
                "repo_relative_path": repo_rel,
                "bytes": len(raw),
                "sha256": digest,
                "included_in_context_files": included,
            }
        )
    return file_records, context_files


def _load_evidence_packet_json(packet_path: Path) -> tuple[Path, dict[str, Any]]:
    raw, resolved = _handoff_files._read_verified_regular_file(
        packet_path,
        max_bytes=_handoff_files.MAX_EVIDENCE_PACKET_BYTES,
        label="Evidence packet",
    )
    try:
        record = parse_json(raw.decode("utf-8"), f"Evidence packet {resolved.name}", finite=True, bounded=True)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise ValueError(f"Corrupted evidence packet {resolved.name}: {error}") from error
    if not isinstance(record, dict):
        raise ValueError(f"Corrupted evidence packet schema: {resolved.name}")
    return resolved, record


def _validate_context_relpath(rel: Any, label: str) -> str:
    if not isinstance(rel, str) or not rel or len(rel) > 1024 or rel != rel.strip() or "\n" in rel or "\r" in rel:
        raise ValueError(f"Evidence packet contains invalid {label}")
    return relative_input_path(rel)


def _validate_single_evidence_file_entry(entry: Any, seen: set[str], name: str) -> dict[str, Any]:
    if not isinstance(entry, dict) or set(entry) != _EXPECTED_EVIDENCE_FILE_KEYS:
        raise ValueError(f"Evidence packet contains malformed evidence_files entry: {name}")
    raw_path = entry.get("path")
    normalized_path = _handoff_files._validate_absolute_normalized_path_str(raw_path, f"Evidence packet file path in {name}")
    norm_key = str(normalized_path)
    if norm_key in seen:
        raise ValueError(f"Evidence packet contains duplicate evidence_files path: {norm_key}")
    seen.add(norm_key)
    if not isinstance(entry.get("name"), str) or not entry["name"].strip():
        raise ValueError(f"Evidence packet file entry missing name: {name}")
    _handoff_files._validate_sha256(entry.get("sha256"), f"Evidence file sha256 in {name}")
    size = entry.get("bytes")
    if not _handoff_files._is_exact_int(size) or not (0 <= size <= MAX_EVIDENCE_FILE_BYTES):
        raise ValueError(f"Evidence packet file byte count out of bounds: {name}")
    included = entry.get("included_in_context_files")
    if type(included) is not bool:
        raise ValueError(f"Evidence packet file included_in_context_files must be a boolean: {name}")
    repo_rel = entry.get("repo_relative_path")
    if repo_rel is not None:
        _validate_context_relpath(repo_rel, f"repo_relative_path in {name}")
    elif included:
        raise ValueError(f"Evidence packet file marked included_in_context_files lacks repo_relative_path: {name}")
    return entry


def _validate_next_round_inputs(
    record: dict[str, Any],
    entries: list[dict[str, Any]],
    name: str,
) -> None:
    next_inputs = record.get("next_round_inputs")
    if not isinstance(next_inputs, dict) or set(next_inputs) != {"context_files", "extra"}:
        raise ValueError(f"Evidence packet next_round_inputs schema mismatch: {name}")
    context_files = next_inputs.get("context_files")
    if not isinstance(context_files, list) or len(context_files) > MAX_EVIDENCE_FILES:
        raise ValueError(f"Evidence packet context_files out of bounds: {name}")
    for rel in context_files:
        _validate_context_relpath(rel, f"context_files entry: {name}")
    expected_context_files = [
        str(item["repo_relative_path"]) for item in entries if item["included_in_context_files"] is True
    ]
    if context_files != expected_context_files:
        raise ValueError(f"Evidence packet next_round_inputs.context_files mismatch: {name}")

    extra = next_inputs.get("extra")
    if not isinstance(extra, dict):
        raise ValueError(f"Evidence packet next_round_inputs.extra schema mismatch: {name}")
    has_review_stage = "review_stage" in extra
    allowed_extra_keys = _EXPECTED_EXTRA_KEYS | {"review_stage"} if has_review_stage else _EXPECTED_EXTRA_KEYS
    if set(extra) != allowed_extra_keys:
        raise ValueError(f"Evidence packet next_round_inputs.extra schema mismatch: {name}")
    if has_review_stage and extra.get("review_stage") != _admission.REVIEW_STAGE_MEASURED_ADOPTION:
        raise ValueError(f"Evidence packet next_round_inputs.extra review_stage mismatch: {name}")
    _handoff_files._validate_finite_json_mapping(
        extra,
        "next_round_inputs.extra",
        max_bytes=profiles.MAX_EXTRA_BYTES,
        max_depth=_handoff_files.MAX_METRICS_DEPTH + 4,
    )
    expected_digests = [{"name": item["name"], "sha256": item["sha256"], "bytes": item["bytes"]} for item in entries]
    expected_extra = {
        "source_run_id": record["run_id"],
        "handoff_id": record["handoff_id"],
        "handoff_kind": record["handoff_kind"],
        "handoff_sha256": record["handoff_sha256"],
        "evidence_id": record["evidence_id"],
        "evidence_sha256": record["evidence_sha256"],
        "correctness_passed": record["correctness_passed"],
        "evidence_trust_level": record["evidence_trust_level"],
        "operator_attestation": record["operator_attestation"],
        "summary": record["summary"],
        "metrics": record["metrics"],
        "evidence_digests": expected_digests,
        **({"review_stage": _admission.REVIEW_STAGE_MEASURED_ADOPTION} if has_review_stage else {}),
    }
    if canonical_json_bytes(extra) != canonical_json_bytes(expected_extra):
        raise ValueError(f"Evidence packet next_round_inputs binding mismatch: {name}")


def _evidence_digest_error(record: dict[str, Any]) -> str | None:
    packet_body = {k: v for k, v in record.items() if k != "packet_sha256"}
    if canonical_sha256(packet_body) != record["packet_sha256"]:
        return "Evidence packet digest mismatch (packet_sha256)"
    if "next_input_sha256" in record and canonical_sha256(record["next_round_inputs"]) != record["next_input_sha256"]:
        return "Next-round input digest mismatch (next_input_sha256)"
    core = {k: v for k, v in packet_body.items() if k not in ("evidence_sha256", "next_round_inputs", "next_input_sha256")}
    if canonical_sha256(core) != record["evidence_sha256"]:
        return "Evidence core digest mismatch (evidence_sha256)"
    return None


def _validate_evidence_packet_header(record: dict[str, Any], name: str) -> None:
    if (
        record.keys() - {"next_input_sha256"} != _REQUIRED_EVIDENCE_PACKET_KEYS
        or not _handoff_files._is_exact_int(record.get("schema_version"))
        or record["schema_version"] != 1
        or record.get("kind") != "autopilot-execution-evidence"
        or not isinstance(record["handoff_kind"], str)
        or record.get("handoff_kind") not in _handoff_files.HANDOFF_KINDS
        or not isinstance(record.get("evidence_id"), str)
        or _handoff_files._SAFE_ID_RE.fullmatch(record["evidence_id"]) is None
        or not isinstance(record.get("project"), str)
        or not record["project"].strip()
        or not isinstance(record.get("recorded_at"), str)
        or not record["recorded_at"].strip()
    ):
        raise ValueError(f"Corrupted evidence packet schema: {name}")
    entries = record["evidence_files"]
    if not isinstance(entries, list) or not (1 <= len(entries) <= MAX_EVIDENCE_FILES):
        raise ValueError(f"Evidence packet must reference 1 to {MAX_EVIDENCE_FILES} files: {name}")


def _validate_evidence_bindings(record: dict[str, Any], name: str) -> list[dict[str, Any]]:
    if not isinstance(record["run_id"], str) or not isinstance(record["handoff_id"], str):
        raise ValueError(f"Evidence packet run_id and handoff_id must be strings: {name}")
    _store.validate_run_id(record["run_id"])
    _handoff_files._validate_handoff_id(record["handoff_id"])
    _handoff_files._validate_sha256(record["handoff_sha256"], "handoff_sha256")
    if record.get("execution_authorized") is not False:
        raise ValueError("Evidence packet violates execution_authorized=false invariant")
    if type(record.get("correctness_passed")) is not bool:
        raise ValueError("Evidence packet correctness_passed must be a boolean")
    expected_attestation = {
        "correctness_passed": record["correctness_passed"],
        "verified_by_training_readback": False,
        "note": OPERATOR_ATTESTATION_NOTE,
    }
    if (
        record.get("evidence_trust_level") != _admission.EVIDENCE_TRUST_LEVEL_OPERATOR_ATTESTATION
        or not isinstance(record.get("operator_attestation"), dict)
        or canonical_json_bytes(record["operator_attestation"]) != canonical_json_bytes(expected_attestation)
    ):
        raise ValueError(f"Evidence packet operator_attestation metadata mismatch: {name}")
    _handoff_files._validate_optional_text(record["summary"], "summary", max_len=_handoff_files.MAX_SUMMARY_CHARS)
    if not isinstance(record["metrics"], dict):
        raise ValueError(f"Evidence packet metrics must be a mapping: {name}")
    _handoff_files._validate_metrics(record["metrics"])
    seen: set[str] = set()
    entries = [_validate_single_evidence_file_entry(entry, seen, name) for entry in record["evidence_files"]]
    _validate_next_round_inputs(record, entries, name)
    return entries


def _verify_referenced_evidence_file(entry: dict[str, Any]) -> dict[str, Any]:
    path_str = str(entry["path"])
    expected_sha = str(entry["sha256"])
    expected_bytes = int(entry["bytes"])
    try:
        target = _handoff_files._validate_absolute_normalized_path_str(entry.get("path"), "Evidence file")
        raw, _ = _handoff_files._read_verified_regular_file(target, max_bytes=MAX_EVIDENCE_FILE_BYTES, label="Evidence file")
    except (OSError, ValueError) as error:
        return {
            "path": path_str,
            "expected_sha256": expected_sha,
            "actual_sha256": None,
            "expected_bytes": expected_bytes,
            "actual_bytes": None,
            "verified": False,
            "error": str(error),
        }
    actual_sha = hashlib.sha256(raw).hexdigest()
    actual_bytes = len(raw)
    error_msg: str | None = None
    if actual_bytes != expected_bytes:
        error_msg = f"byte length mismatch (expected {expected_bytes}, got {actual_bytes})"
    elif actual_sha != expected_sha:
        error_msg = f"sha256 mismatch (expected {expected_sha[:12]}, got {actual_sha[:12]})"
    return {
        "path": path_str,
        "expected_sha256": expected_sha,
        "actual_sha256": actual_sha,
        "expected_bytes": expected_bytes,
        "actual_bytes": actual_bytes,
        "verified": error_msg is None,
        "error": error_msg,
    }
