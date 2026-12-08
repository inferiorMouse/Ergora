"""Cryptographically bound handoff bridge from accepted Autopilot proposals to execution."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, TypeGuard

import ergora.definitions.workflows as workflow_definitions
from ergora.autopilot import (
    _checkpoints,
    _dispatch,
    _owner_receipts,
    _projections,
    _receipts,
    _scheduler,
    _store,
    _workspace,
    engine,
    profiles,
    specialist_selection,
)
from ergora.autopilot._types import MAX_EVIDENCE_FILE_BYTES, MAX_EVIDENCE_FILES, AutopilotNotFoundError
from ergora.storage.assets import (
    canonical_json_bytes,
    canonical_sha256,
    check_document_tree,
    check_input_path,
    is_link,
    parse_json,
    read_regular_bytes,
    read_regular_with_stat,
    relative_input_path,
    write_atomic_bytes,
)
from ergora.storage.state import State, file_lock, now

HANDOFF_KINDS = frozenset({"training-experiment", "development-work"})

EVIDENCE_TRUST_LEVEL_OPERATOR_ATTESTATION = _store.EVIDENCE_TRUST_LEVEL_OPERATOR_ATTESTATION
EVIDENCE_TRUST_LEVEL_MISSING = _store.EVIDENCE_TRUST_LEVEL_MISSING
REVIEW_STAGE_MEASURED_ADOPTION = _store.REVIEW_STAGE_MEASURED_ADOPTION
MEASURED_ADOPTION_STATUS_MISSING = _store.MEASURED_ADOPTION_STATUS_MISSING
MEASURED_ADOPTION_STATUS_UNAVAILABLE = _store.MEASURED_ADOPTION_STATUS_UNAVAILABLE
evaluate_evidence_trust = _store.evaluate_evidence_trust
OPERATOR_ATTESTATION_NOTE = (
    "Caller-supplied attestation; SHA-256 verifies file integrity only, not independent runner verification."
)

MAX_HANDOFF_BYTES = 2_097_152
MAX_EVIDENCE_PACKET_BYTES = 1_048_576
MAX_METRICS_BYTES = 65_536
MAX_METRICS_DEPTH = 56
MAX_NOTES_CHARS = 8_192
MAX_SUMMARY_CHARS = 8_192

_RUN_ID_RE = re.compile(r"^[a-f0-9]{12,64}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
_UPSTREAM_PRODUCER_LINE_RE = re.compile(
    r"^- (?P<path>root(?:/[a-z0-9]+(?:-[a-z0-9]+)*)+) "
    r"\[(?:run=[A-Za-z0-9][A-Za-z0-9_-]{0,63} input_sha256=[a-f0-9]{64} result_sha256=[a-f0-9]{64}"
    r"(?: verdict=[a-z_-]+)?|custom runner attempt=[^\]]+)\]$"
)
_FACTUAL_UPSTREAM_PRODUCER_LINE_RE = re.compile(
    r"^- (?P<path>root(?:/[a-z0-9]+(?:-[a-z0-9]+)*)+) "
    r"\[(?:run=[A-Za-z0-9][A-Za-z0-9_-]{0,63} input_sha256=[a-f0-9]{64} result_sha256=[a-f0-9]{64}"
    r"|attempt=[^\]]+) narrative_stripped=true\]$"
)
_UPSTREAM_SUMMARY_PREFIXES = ("  Verified Summary: ", "  Unverified Custom Runner Summary: ")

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


@dataclass(frozen=True)
class EvidenceSubmission:
    """Caller-supplied real-execution evidence files, metrics, and attestation."""

    evidence_files: list[Path]
    correctness_passed: bool
    metrics: dict[str, Any] | None = None
    summary: str = ""


def _is_exact_int(value: Any) -> TypeGuard[int]:
    return type(value) is int


def _validate_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or _RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError(f"Invalid Autopilot run ID: {run_id!r}")
    return run_id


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


def _run_dir(state: State, run_id: str) -> Path:
    safe_id = _validate_run_id(run_id)
    ap_root = profiles.autopilot_root(state, create=False)
    runs_root = profiles.ensure_safe_dir(ap_root / "runs", create=False, label="Autopilot runs")
    candidate = runs_root / safe_id
    if candidate.parent != runs_root:
        raise ValueError("Invalid Autopilot run path")
    return profiles.ensure_safe_dir(candidate, create=False, label="Autopilot run")


def _handoffs_dir(state: State, run_id: str, *, create: bool = False) -> Path:
    run_dir = _run_dir(state, run_id)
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


_TRUST_REPORT_FIELDS = (
    "review_stage",
    "evidence_trust_level",
    "verified_by_training_readback",
    "measured_adoption_eligible",
    "measured_adoption_status",
)


@dataclass
class _VerifiedRunAcceptance:
    report: dict[str, Any]
    acceptance_source: str
    evidence_trust: dict[str, Any] | None
    owner_head_sha256: str | None = None
    verified_review_verdicts: tuple[dict[str, Any], ...] = ()

    @property
    def all_reviews_approved(self) -> bool:
        return _checkpoints.reviews_approved(self.verified_review_verdicts)


@dataclass(frozen=True)
class _LeafVerificationContext:
    state: State
    run: dict[str, Any]
    evidence_trust: dict[str, Any] | None
    skipped_paths: frozenset[str]
    owner_backed: bool = False


@dataclass(frozen=True)
class _VerifiedLeaf:
    receipt: dict[str, Any]
    rendered_evidence: list[str]
    task: bytes
    dispatch_round: int
    envelope: dict[str, Any] | None
    document: dict[str, Any]


def _upstream_reference(receipt: dict[str, Any]) -> dict[str, str]:
    return {
        "instance": receipt["node"],
        "run_id": receipt["agent_run_id"],
        "input_digest": receipt["input_digest"],
        "result_sha256": receipt["result_sha256"],
    }


def _trust_fields_match(candidate: dict[str, Any], expected: dict[str, Any]) -> bool:
    for key in _TRUST_REPORT_FIELDS:
        actual_val = candidate.get(key)
        expected_val = expected.get(key)
        if type(actual_val) is not type(expected_val) or actual_val != expected_val:
            return False
    return True


def _verify_report_evidence_trust(
    report: dict[str, Any],
    recomputed_trust: dict[str, Any],
    safe_run_id: str,
) -> None:
    for key in _TRUST_REPORT_FIELDS:
        if key not in report:
            continue
        actual_val = report[key]
        expected_val = recomputed_trust.get(key)
        if type(actual_val) is not type(expected_val) or actual_val != expected_val:
            raise ValueError(
                f"Autopilot run {safe_run_id} acceptance_report.{key} contradicts recomputed evidence trust"
            )
    raw_nested_trust = report.get("evidence_trust")
    if raw_nested_trust is not None and (
        not isinstance(raw_nested_trust, dict) or not _trust_fields_match(raw_nested_trust, recomputed_trust)
    ):
        raise ValueError(
            f"Autopilot run {safe_run_id} acceptance_report.evidence_trust contradicts recomputed evidence trust"
        )


def _verify_admission_evidence_trust(
    run: dict[str, Any],
    recomputed_trust: dict[str, Any] | None,
    safe_run_id: str,
) -> None:
    raw_admission = run.get("admission")
    if raw_admission is not None and not isinstance(raw_admission, dict):
        raise ValueError(f"Autopilot run {safe_run_id} has malformed admission metadata")
    raw_admission_trust = raw_admission.get("evidence_trust") if isinstance(raw_admission, dict) else None
    if raw_admission_trust is None:
        return
    if recomputed_trust is None:
        raise ValueError(
            f"Autopilot run {safe_run_id} admission.evidence_trust is present without matching measured-adoption run context"
        )
    if not isinstance(raw_admission_trust, dict) or not _trust_fields_match(raw_admission_trust, recomputed_trust):
        raise ValueError(
            f"Autopilot run {safe_run_id} admission.evidence_trust contradicts recomputed evidence trust"
        )


def _verify_evidence_trust_for_handoff(
    run: dict[str, Any],
    report: dict[str, Any],
    safe_run_id: str,
) -> dict[str, Any] | None:
    recomputed_trust = _store.evaluate_run_evidence_trust(run)
    if recomputed_trust is None:
        if any(key in report for key in (*_TRUST_REPORT_FIELDS, "evidence_trust")):
            raise ValueError(
                f"Autopilot run {safe_run_id} acceptance_report contains measured-adoption trust fields "
                "without matching run context"
            )
        _verify_admission_evidence_trust(run, None, safe_run_id)
        return None

    if (
        recomputed_trust.get("review_stage") == REVIEW_STAGE_MEASURED_ADOPTION
        and recomputed_trust.get("measured_adoption_eligible") is not True
    ):
        raise ValueError(
            f"Autopilot run {safe_run_id} is not eligible for measured-adoption execution handoff "
            f"(evidence_trust_level={recomputed_trust.get('evidence_trust_level')!r}, "
            f"measured_adoption_eligible={recomputed_trust.get('measured_adoption_eligible')!r})"
        )

    _verify_report_evidence_trust(report, recomputed_trust, safe_run_id)
    _verify_admission_evidence_trust(run, recomputed_trust, safe_run_id)
    return recomputed_trust


def _verify_run_acceptance(run: dict[str, Any], safe_run_id: str) -> _VerifiedRunAcceptance:
    if not _is_exact_int(run.get("schema_version")) or run["schema_version"] != 1:
        raise ValueError(f"Autopilot run {safe_run_id} has unsupported schema_version")
    run_round = run.get("round")
    if not _is_exact_int(run_round) or run_round < 1:
        raise ValueError(f"Autopilot run {safe_run_id} has invalid round number")
    status = run.get("status")
    if status != "completed":
        raise ValueError(
            f"Autopilot run {safe_run_id} is not eligible for execution handoff "
            f"(status={status!r}; requires completed and accepted run)"
        )
    if (
        run.get("pending_decision") is not None
        or run.get("reconciliation") is not None
        or run.get("in_flight") is not None
        or bool(run.get("in_flight_leaves"))
    ):
        raise ValueError(f"Autopilot run {safe_run_id} has unresolved pending, reconciliation, or in-flight state")

    report = run.get("acceptance_report")
    if not isinstance(report, dict) or not _is_exact_int(report.get("schema_version")) or report["schema_version"] != 1:
        raise ValueError(f"Autopilot run {safe_run_id} has missing or invalid acceptance_report")
    if (
        report.get("run_id") != safe_run_id
        or report.get("project") != run.get("project")
        or report.get("manifest_digest") != run.get("manifest_digest")
        or not _is_exact_int(report.get("round"))
        or report["round"] != run_round
    ):
        raise ValueError(f"Autopilot run {safe_run_id} acceptance_report does not match run identity")
    if "verdict" in report and report["verdict"] != "accepted":
        raise ValueError(
            f"Autopilot run {safe_run_id} acceptance_report verdict is {report['verdict']!r}; expected 'accepted'"
        )

    decisions = run.get("decision_history")
    human_accepted = isinstance(decisions, list) and any(
        isinstance(item, dict)
        and item.get("action") == "approve"
        and item.get("node") == profiles.FINAL_ACCEPT_GATE
        and item.get("phase") == "after"
        and _is_exact_int(item.get("round"))
        and item["round"] == run_round
        for item in decisions
    )
    checkpoints = run.get("checkpoints")
    final_gate = checkpoints.get(profiles.FINAL_ACCEPT_GATE) if isinstance(checkpoints, dict) else None
    final_mode = final_gate.get("mode") if isinstance(final_gate, dict) else None
    auto_accepted = report.get("all_reviews_approved") is True and final_mode == "auto"
    if not (human_accepted or auto_accepted):
        raise ValueError(
            f"Autopilot run {safe_run_id} lacks verified final acceptance approval or auto-acceptance eligibility"
        )
    evidence_trust = _verify_evidence_trust_for_handoff(run, report, safe_run_id)
    return _VerifiedRunAcceptance(
        report=report,
        acceptance_source="human_final_accept" if human_accepted else "auto_accept",
        evidence_trust=evidence_trust,
    )


def _extract_verified_manifest_root(checked: dict[str, Any], run: dict[str, Any]) -> dict[str, Any]:
    manifest_doc = checked.get("manifest")
    if (
        not isinstance(manifest_doc, dict)
        or checked.get("digest") != run.get("manifest_digest")
        or manifest_doc.get("preview_sha256") != run.get("preview_sha256")
    ):
        raise ValueError(f"Autopilot run {run['run_id']} frozen manifest digest mismatch on disk")
    manifest_root = manifest_doc.get("root")
    if (
        not isinstance(manifest_root, dict)
        or not isinstance(manifest_root.get("id"), str)
        or not isinstance(manifest_root.get("version"), str)
        or not isinstance(manifest_root.get("digest"), str)
    ):
        raise ValueError(f"Autopilot run {run['run_id']} frozen manifest has malformed root reference")
    run_wf = run.get("workflow")
    if (
        not isinstance(run_wf, dict)
        or run_wf.get("id") != manifest_root["id"]
        or run_wf.get("version") != manifest_root["version"]
    ):
        raise ValueError(f"Autopilot run {run['run_id']} workflow metadata differs from frozen manifest root")
    return dict(manifest_root)


def _verify_manifest_on_disk(
    run_dir: Path, run: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], dict[str, Any], set[str] | None]:
    manifest_dir = profiles.ensure_safe_dir(run_dir / "manifest", create=False, label="Autopilot manifest")
    _reject_symlink_chain(manifest_dir, "Autopilot manifest", include_self=True)
    if not manifest_dir.exists():
        raise ValueError(f"Autopilot run {run['run_id']} is missing its frozen manifest directory")
    checked = workflow_definitions.inspect_manifest(manifest_dir, material=True, include_inventory=True)
    manifest_root = _extract_verified_manifest_root(checked, run)
    if checked.get("owner_run_id") != (run["run_id"] if "owner_clock" in run else None):
        raise ValueError(f"Autopilot run {run['run_id']} differs from its original owner manifest")
    omitted = specialist_selection.verify_frozen_selection(checked, run, _scheduler.extract_leaves)
    extracted_leaves = _scheduler.extract_leaves(checked["composition"])
    active_paths = {
        item["path"]
        for item in run.get("leaves", ())
        if isinstance(item, dict) and isinstance(item.get("path"), str)
    }
    manifest_active_leaves = (
        [
            {**leaf, "depends_on": [dep for dep in leaf.get("depends_on", ()) if dep in active_paths]}
            for leaf in extracted_leaves
            if leaf["path"] in active_paths
        ]
        if active_paths
        else extracted_leaves
    )
    _projections.validate_workflow_context_resources({**run, "leaves": manifest_active_leaves}, checked.get("composition"))
    if "owner_clock" in run:
        return {leaf["path"]: leaf for leaf in extracted_leaves}, manifest_root, omitted
    instances = (checked.get("composition") or {}).get("instances")
    if not isinstance(instances, list):
        raise ValueError(f"Autopilot run {run['run_id']} frozen manifest has malformed composition")
    flat_deps = {leaf["path"]: list(leaf["depends_on"]) for leaf in extracted_leaves}
    manifest_agents: dict[str, dict[str, Any]] = {}
    for inst in instances:
        if isinstance(inst, dict) and inst.get("kind") in {"agent", "tool"}:
            inst_path = str(inst["path"])
            if inst_path in manifest_agents:
                raise ValueError(f"Duplicate agent leaf in frozen manifest: {inst_path}")
            entry = {**inst, "role": "tool"} if inst.get("kind") == "tool" else dict(inst)
            if inst_path in flat_deps:
                entry["leaf_depends_on"] = flat_deps[inst_path]
            manifest_agents[inst_path] = entry
    if not manifest_agents:
        raise ValueError(f"Autopilot run {run['run_id']} frozen manifest contains no agent leaves")
    return manifest_agents, manifest_root, omitted


def _task_lines(task_text: str) -> list[str]:
    return task_text.replace("\r\n", "\n").removesuffix("\n").split("\n")


def _extract_frozen_structured_parameters(task_text: str) -> list[dict[str, Any]]:
    """Extract canonical single-line JSON Structured Parameters dicts from a verified frozen task.txt."""
    lines = _task_lines(task_text)
    blocks: list[dict[str, Any]] = []
    for idx, line in enumerate(lines):
        if line != "Structured Parameters:" or idx == 0 or lines[idx - 1] != "" or idx + 1 >= len(lines):
            continue
        if idx + 2 < len(lines) and lines[idx + 2] != "":
            continue
        payload = lines[idx + 1]
        if not (payload.startswith("{") and payload.endswith("}")):
            continue
        try:
            parsed = parse_json(payload, "Frozen leaf Structured Parameters", finite=True, bounded=True)
        except (ValueError, json.JSONDecodeError, RecursionError):
            continue
        if isinstance(parsed, dict):
            blocks.append(parsed)
    return blocks


def _match_upstream_producer_line(lines: list[str], idx: int, *, allow_factual: bool = True) -> str | None:
    line = lines[idx]
    if allow_factual and (factual := _FACTUAL_UPSTREAM_PRODUCER_LINE_RE.fullmatch(line)) is not None:
        return factual.group("path")
    match = _UPSTREAM_PRODUCER_LINE_RE.fullmatch(line)
    if match is not None and idx + 1 < len(lines) and lines[idx + 1].startswith(_UPSTREAM_SUMMARY_PREFIXES):
        return match.group("path")
    return None


def _is_post_upstream_section_boundary(lines: list[str], idx: int) -> bool:
    if idx == 0 or lines[idx - 1] != "" or idx + 1 >= len(lines):
        return False
    line = lines[idx]
    nxt = lines[idx + 1]
    if line == _dispatch._WORKSPACE_ENV_HEADING:
        return nxt.startswith("- Workspace Directory: ")
    if line == _projections.ADVISORY_HEADING:
        return nxt.startswith("- [")
    if line == _projections.FEEDBACK_HEADING:
        return (
            nxt.startswith("- [round ")
            or nxt in (_projections.REVIEWER_REVISION_GUARD, _projections.AUTHOR_REVISION_GUARD)
        )
    return False


def _extract_upstream_evidence_producers(task_text: str) -> set[str]:
    """Extract producer leaf paths from Completed Upstream Evidence headers in a verified frozen task.txt."""
    lines = _task_lines(task_text)
    producers: set[str] = set()
    in_upstream = False
    in_response = False
    allow_factual = True
    for idx, line in enumerate(lines):
        if not in_upstream:
            if (
                line == _dispatch.UPSTREAM_HEADING
                and idx > 0
                and lines[idx - 1] == ""
                and idx + 1 < len(lines)
                and _match_upstream_producer_line(lines, idx + 1) is not None
            ):
                in_upstream = True
            continue
        if in_response:
            if line == "  End Verified Response":
                in_response = False
            elif (producer := _match_upstream_producer_line(lines, idx, allow_factual=False)) is not None:
                producers.add(producer)
            continue
        if line == "  Verified Response (artifacts.response):":
            in_response = True
            continue
        if _is_post_upstream_section_boundary(lines, idx):
            allow_factual = False
            continue
        if (producer := _match_upstream_producer_line(lines, idx, allow_factual=allow_factual)) is not None:
            producers.add(producer)
    return producers


def _verify_frozen_leaf_task(
    task_text: str,
    leaf_path: str,
    verify_ctx: _LeafVerificationContext,
    *,
    upstream_scan_text: str | None = None,
) -> None:
    run_id = str(verify_ctx.run["run_id"])
    has_measured_stage = any(
        block.get("review_stage") == REVIEW_STAGE_MEASURED_ADOPTION
        for block in _extract_frozen_structured_parameters(task_text)
    )
    if has_measured_stage and (
        not isinstance(verify_ctx.evidence_trust, dict)
        or verify_ctx.evidence_trust.get("review_stage") != REVIEW_STAGE_MEASURED_ADOPTION
        or verify_ctx.evidence_trust.get("measured_adoption_eligible") is not True
    ):
        raise ValueError(
            f"Autopilot run {run_id} frozen leaf {leaf_path} input declares "
            f"review_stage={REVIEW_STAGE_MEASURED_ADOPTION!r} without verified eligible evidence trust"
        )
    if verify_ctx.skipped_paths:
        scan_target = task_text if upstream_scan_text is None else upstream_scan_text
        referenced_skipped = sorted(_extract_upstream_evidence_producers(scan_target) & verify_ctx.skipped_paths)
        if referenced_skipped:
            raise ValueError(
                f"Autopilot run {run_id} frozen leaf {leaf_path} input references upstream evidence "
                f"from leaf declared skipped: {', '.join(referenced_skipped)}"
            )


def _verify_single_leaf_receipt(
    verify_ctx: _LeafVerificationContext,
    leaf: dict[str, Any],
    report_row: dict[str, Any],
    *,
    used_as_producer: bool,
) -> _VerifiedLeaf:
    run = verify_ctx.run
    original = _receipts.verify_leaf(verify_ctx.state, run, leaf)
    receipt = original.receipt
    if (
        report_row.get("status") != "completed" or report_row.get("agent_run_id") != receipt["agent_run_id"]
        or report_row.get("input_digest") != receipt["input_digest"] or report_row.get("output_sha256") != receipt["result_sha256"]
        or report_row.get("verdict") != receipt["verdict"]
    ):
        raise ValueError(f"Leaf {leaf['path']} acceptance_report receipt differs from run node state")
    node = run["node_states"][leaf["path"]]
    if verify_ctx.owner_backed and node.get("used_custom_runner") is True:
        raise ValueError(f"Leaf {leaf['path']} is missing original Agent evidence from its custom runner")
    if not verify_ctx.owner_backed and "capability" not in leaf:
        scan_slice: str | None = None
        if verify_ctx.skipped_paths:
            try:
                opening = _dispatch._dispatched_opening(
                    original.task, run, leaf, original.dispatch_round, attempt_run_id=receipt["agent_run_id"],
                ).content
                if original.task.startswith(opening):
                    scan_slice = original.task[len(opening):].decode("utf-8", errors="replace")
            except ValueError:
                scan_slice = None
        _verify_frozen_leaf_task(
            original.task.decode("utf-8-sig"), leaf["path"], verify_ctx, upstream_scan_text=scan_slice,
        )
    if "capability" not in leaf:
        _dispatch.verify_opening_rendering(
            original.task,
            run,
            leaf,
            _dispatch.OpeningAttempt(original.dispatch_round, receipt["agent_run_id"]),
            original.supplied_input["request"],
        )
    rendered = (
        _dispatch.render_original_upstream(_upstream_reference(receipt), original.document, leaf["role"])
        if verify_ctx.owner_backed and used_as_producer else []
    )
    return _VerifiedLeaf(
        receipt, rendered, original.task, original.dispatch_round,
        original.supplied_input.get("leaf_envelope"), original.document,
    )


def _validate_admission_group_list(raw: Any, expected: set[str], label: str, run_id: str) -> None:
    if raw is None:
        return
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        raise ValueError(f"Autopilot run {run_id} admission.coverage.{label} must be a list of group IDs")
    if len(set(raw)) != len(raw) or set(raw) != expected:
        raise ValueError(f"Autopilot run {run_id} admission.coverage.{label} contradicts config.specialist_groups")


def _verify_declared_skipped_list(
    raw_skipped: Any,
    selection: specialist_selection.SpecialistSelection,
    run_id: str,
) -> None:
    if not isinstance(raw_skipped, list):
        raise ValueError(f"Autopilot run {run_id} declares malformed skipped_leaf_paths")
    skipped: set[str] = set()
    for item in raw_skipped:
        if not isinstance(item, str) or item not in selection.allowed_optional_paths:
            raise ValueError(f"Autopilot run {run_id} declares invalid skipped specialist leaf: {item!r}")
        if item in skipped:
            raise ValueError(f"Autopilot run {run_id} declares duplicate skipped specialist leaf: {item!r}")
        skipped.add(item)
    if skipped == selection.skipped_paths:
        return
    if len(selection.allowed_optional_paths) - len(skipped) < selection.min_specialists:
        raise ValueError(
            f"Autopilot run {run_id} leaves fewer active specialists than authoritative minimum {selection.min_specialists}"
        )
    raise ValueError(f"Autopilot run {run_id} admission.coverage.skipped_leaf_paths contradicts config.specialist_groups")


def _verify_specialist_admission_projection(
    admission_cov: dict[str, Any],
    selection: specialist_selection.SpecialistSelection,
    run_id: str,
) -> None:
    if admission_cov.get("kind") != "specialist-fanout":
        raise ValueError(f"Autopilot run {run_id} admission.coverage.kind contradicts specialist-fanout config")
    raw_skipped = admission_cov.get("skipped_leaf_paths")
    if raw_skipped is not None:
        _verify_declared_skipped_list(raw_skipped, selection, run_id)
    _validate_admission_group_list(
        admission_cov.get("selected_groups"), selection.selected_groups, "selected_groups", run_id
    )
    _validate_admission_group_list(
        admission_cov.get("skipped_groups"), selection.skipped_groups, "skipped_groups", run_id
    )


def _declared_skipped_leaf_paths(
    run: dict[str, Any],
    manifest_agents: dict[str, dict[str, Any]],
    manifest_root: dict[str, Any],
) -> set[str]:
    run_id = str(run["run_id"])
    raw_config = run.get("config")
    if not isinstance(raw_config, dict):
        raise ValueError(f"Autopilot run {run_id} has missing or invalid config")
    raw_groups = raw_config.get("specialist_groups")

    admission = run.get("admission")
    admission_cov = admission.get("coverage") if isinstance(admission, dict) else None
    if admission_cov is not None and not isinstance(admission_cov, dict):
        raise ValueError(f"Autopilot run {run_id} has malformed admission.coverage")
    if (
        isinstance(admission_cov, dict)
        and admission_cov.get("root_digest") is not None
        and admission_cov.get("root_digest") != manifest_root["digest"]
    ):
        raise ValueError(f"Autopilot run {run_id} admission.coverage.root_digest contradicts frozen manifest root")

    if raw_groups is None:
        raw_skipped = admission_cov.get("skipped_leaf_paths") if isinstance(admission_cov, dict) else None
        raw_skipped_groups = admission_cov.get("skipped_groups") if isinstance(admission_cov, dict) else None
        if raw_skipped is not None and raw_skipped != []:
            raise ValueError(
                f"Autopilot run {run_id} declares invalid skipped specialist leaf(s) without config.specialist_groups"
            )
        if raw_skipped_groups is not None and raw_skipped_groups != []:
            raise ValueError(
                f"Autopilot run {run_id} declares skipped_groups without config.specialist_groups"
            )
        return set()

    selection = specialist_selection.historical_selection(run, manifest_agents, manifest_root)
    if isinstance(admission_cov, dict):
        _verify_specialist_admission_projection(admission_cov, selection, run_id)
    return set(selection.skipped_paths)


def _verify_leaf_manifest_permissions(
    leaf: dict[str, Any], inst: dict[str, Any], run_id: str, leaf_path: str,
) -> None:
    if inst.get("kind") == "tool" or "capability" in inst:
        return
    if "readonly_safe" in leaf and type(leaf["readonly_safe"]) is not bool:
        raise ValueError(f"Autopilot run {run_id} leaf {leaf_path} readonly_safe must be a boolean")
    if not isinstance(inst.get("permissions"), dict):
        return
    perms = inst["permissions"]
    if leaf.get("permissions") != perms:
        raise ValueError(f"Autopilot run {run_id} leaf {leaf_path} permissions differ from frozen manifest")
    frozen_readonly = not (perms.get("write") or perms.get("shell") or perms.get("network"))
    if not frozen_readonly and leaf.get("readonly_safe"):
        raise ValueError(f"Autopilot run {run_id} leaf {leaf_path} readonly_safe differs from frozen manifest")


def _verify_manifest_leaf_binding(
    leaves: list[dict[str, Any]],
    manifest_agents: dict[str, dict[str, Any]],
    run_id: str,
    *,
    skipped_paths: set[str] | None = None,
) -> list[str]:
    expected_nodes: list[str] = []
    skipped = skipped_paths or set()
    for leaf in leaves:
        if not isinstance(leaf, dict) or not isinstance(leaf.get("path"), str):
            raise ValueError(f"Autopilot run {run_id} has malformed leaf descriptor")
        leaf_path = leaf["path"]
        expected_nodes.append(leaf_path)
        inst = manifest_agents.get(leaf_path)
        if inst is None:
            raise ValueError(f"Autopilot run {run_id} leaf {leaf_path} is absent from frozen manifest")
        if (
            leaf.get("role") != inst.get("role")
            or leaf.get("ref") != inst.get("ref") or leaf.get("capability") != inst.get("capability")
            or leaf.get("short_path") != leaf_path.removeprefix("root/")
        ):
            raise ValueError(f"Autopilot run {run_id} leaf {leaf_path} differs from frozen manifest instance")
        _verify_leaf_manifest_permissions(leaf, inst, run_id, leaf_path)
        if inst.get("role") == "reviewer":
            _store.frozen_review_requirement(leaf, inst, run_id)
    node_set = set(expected_nodes)
    if len(expected_nodes) != len(node_set):
        raise ValueError(f"Autopilot run {run_id} contains duplicate leaf paths")
    if expected_nodes != [path for path in manifest_agents if path not in skipped]:
        raise ValueError(f"Autopilot run {run_id} leaves do not match frozen manifest agent instance order")
    return expected_nodes


def _historical_review_report(leaves: list[dict[str, Any]], rows: Any) -> bool:
    return (
        isinstance(rows, list)
        and all(isinstance(row, dict) and "review_requirement" not in row for row in rows)
        and all("review_requirement" not in leaf for leaf in leaves if leaf["role"] == "reviewer")
    )


def _verify_reviewer_verdicts(
    run_id: str,
    report: dict[str, Any],
    manifest_agents: dict[str, dict[str, Any]],
    receipts: list[dict[str, Any]],
    *,
    leaves: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], ...]:
    manifest_reviewers = {path for path, inst in manifest_agents.items() if inst.get("role") == "reviewer"}
    reviewer_receipts = [receipt for receipt in receipts if receipt["role"] == "reviewer"]
    if manifest_reviewers and not reviewer_receipts:
        raise ValueError(f"Autopilot run {run_id} has zero verified reviewer receipts for frozen manifest")
    if {receipt["node"] for receipt in reviewer_receipts} != manifest_reviewers:
        raise ValueError(f"Autopilot run {run_id} verified reviewer receipts do not match frozen manifest reviewers")
    expected_reviews = tuple(_receipts.review_row(item, manifest_agents[item["node"]]) for item in reviewer_receipts)
    recorded_reviews = report.get("review_verdicts")
    expected_report_rows = list(expected_reviews)
    if _historical_review_report(leaves or [], recorded_reviews):
        # The original report counted all reviewers. Verify that claim separately from current eligibility.
        expected_report_rows = [{"node": row["node"], "verdict": row["verdict"]} for row in expected_reviews]
    expected_all_approved = _checkpoints.reviews_approved(expected_report_rows)
    recorded_all_approved = report.get("all_reviews_approved")
    # Historical reports could claim approval even for an empty verified reviewer set.
    if type(recorded_all_approved) is not bool or (expected_reviews and recorded_all_approved is not expected_all_approved):
        raise ValueError(
            f"Autopilot run {run_id} acceptance_report.all_reviews_approved contradicts verified leaf verdicts"
        )
    if recorded_reviews != expected_report_rows:
        raise ValueError(
            f"Autopilot run {run_id} acceptance_report.review_verdicts contradicts verified leaf verdicts"
        )
    return expected_reviews


def _verify_all_leaf_receipts(
    state: State,
    run: dict[str, Any],
    acceptance: _VerifiedRunAcceptance,
    manifest_agents: dict[str, dict[str, Any]],
    skipped_paths: set[str],
) -> list[dict[str, Any]]:
    report = acceptance.report
    leaves = run.get("leaves")
    report_rows = report.get("leaf_results")
    if not isinstance(leaves, list) or not leaves or not isinstance(report_rows, list):
        raise ValueError(f"Autopilot run {run['run_id']} has missing leaf receipts")
    expected_nodes = _verify_manifest_leaf_binding(
        leaves, manifest_agents, str(run["run_id"]), skipped_paths=skipped_paths
    )
    row_by_node: dict[str, dict[str, Any]] = {}
    for row in report_rows:
        if not isinstance(row, dict) or not isinstance(row.get("node"), str) or row["node"] in row_by_node:
            raise ValueError(f"Autopilot run {run['run_id']} has malformed or duplicate leaf_results entries")
        row_by_node[row["node"]] = row
    if set(row_by_node) != set(expected_nodes):
        raise ValueError(f"Autopilot run {run['run_id']} acceptance_report leaf set does not match workflow leaves")

    verify_ctx = _LeafVerificationContext(
        state=state,
        run=run,
        evidence_trust=acceptance.evidence_trust,
        skipped_paths=frozenset(skipped_paths),
        owner_backed=acceptance.owner_head_sha256 is not None,
    )
    receipts = _verified_leaf_results(verify_ctx, leaves, manifest_agents, row_by_node)
    if skipped_paths and isinstance(run.get("node_states"), dict):
        leaked_skipped = sorted(skipped_paths & set(run["node_states"]))
        if leaked_skipped:
            raise ValueError(
                f"Autopilot run {run['run_id']} node_states contains leaf declared skipped: "
                f"{', '.join(leaked_skipped)}"
            )
    acceptance.verified_review_verdicts = _verify_reviewer_verdicts(
        str(run["run_id"]), report, manifest_agents, receipts, leaves=leaves
    )
    requires_review = acceptance.acceptance_source == "auto_accept" or acceptance.evidence_trust is not None
    if requires_review and not acceptance.all_reviews_approved:
        raise ValueError(f"Autopilot run {run['run_id']} requires independent reviewer approval for execution handoff")
    return receipts


def _verified_leaf_results(
    verify_ctx: _LeafVerificationContext, leaves: list[dict[str, Any]],
    manifest_agents: dict[str, dict[str, Any]], report_rows: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    used = {path for leaf in manifest_agents.values() for path in leaf.get("depends_on", ())}
    originals = {
        leaf["path"]: _verify_single_leaf_receipt(
            verify_ctx, leaf, report_rows[leaf["path"]], used_as_producer=leaf["path"] in used,
        )
        for leaf in leaves
    }
    if _projections.has_projection_policy(verify_ctx.run) or not _scheduler._is_legacy_serial_run(verify_ctx.run):
        for leaf in leaves:
            inst = manifest_agents[leaf["path"]]
            expected_deps = [
                dep for dep in inst.get("leaf_depends_on", inst.get("depends_on", ()))
                if dep not in verify_ctx.skipped_paths
            ]
            if leaf.get("depends_on") != expected_deps:
                raise ValueError(
                    f"Autopilot run {verify_ctx.run['run_id']} leaf {leaf['path']} dependencies differ from frozen manifest"
                )
    if verify_ctx.owner_backed:
        for leaf in leaves:
            _verify_owner_dependencies(verify_ctx, leaf, manifest_agents[leaf["path"]], originals)
    else:
        for leaf in leaves:
            if "capability" in leaf:
                continue
            manifest_leaf = manifest_agents[leaf["path"]]
            resolved_leaf = (
                {**manifest_leaf, "depends_on": manifest_leaf["leaf_depends_on"]}
                if "leaf_depends_on" in manifest_leaf
                else manifest_leaf
            )
            projection = _dispatch.effective_run_projection(verify_ctx.run, resolved_leaf)
            if projection.mode == _dispatch.PROJECTION_REVIEWER_FACTUAL:
                _verify_projected_upstream_prefix(verify_ctx, leaf, resolved_leaf, originals)
    return [item.receipt for item in originals.values()]


def _render_projected_upstream_lines(
    verify_ctx: _LeafVerificationContext,
    manifest_leaf: dict[str, Any],
    producers: list[_VerifiedLeaf],
    *,
    spilled_by_instance: dict[str, Any],
    ws_by_instance: dict[str, Any],
) -> list[str]:
    run = verify_ctx.run
    projection = _dispatch.effective_run_projection(run, manifest_leaf)
    if projection.mode == _dispatch.PROJECTION_BLIND_PROBLEM_BRIEF:
        return []
    run_dir = _run_dir(verify_ctx.state, str(run["run_id"]))
    leaf_by_path = {
        item["path"]: item
        for item in run.get("leaves", ())
        if isinstance(item, dict) and isinstance(item.get("path"), str)
    }
    rendered = ["", _dispatch.UPSTREAM_HEADING] if producers else []
    for producer in producers:
        node_path = producer.receipt["node"]
        spilled = spilled_by_instance.get(node_path)
        rendered.extend(
            _dispatch.render_upstream_for_leaf(
                projection,
                _upstream_reference(producer.receipt),
                producer.document,
                producer.receipt["role"],
                spilled=spilled,
            )
        )
        ws_art = ws_by_instance.get(node_path)
        producer_leaf = leaf_by_path.get(node_path)
        node_state = (run.get("node_states") or {}).get(node_path) or {}
        same_settled_attempt = (
            node_state.get("completed_round") == producer.dispatch_round
            and node_state.get("last_run_id") == producer.receipt["agent_run_id"]
        )
        has_ws_capture = (
            ws_art is not None
            or (producer_leaf is not None and _workspace.workspace_authorized(run["config"], producer_leaf))
            or (
                same_settled_attempt
                and (
                    isinstance(node_state.get("workspace_artifact"), dict)
                    or isinstance(node_state.get("workspace_receipt"), dict)
                )
            )
        )
        if spilled is None and has_ws_capture:
            expected_sha = (
                ws_art.get("sha256")
                if isinstance(ws_art, dict) and isinstance(ws_art.get("sha256"), str)
                else (node_state.get("workspace_artifact") or {}).get("sha256")
                if same_settled_attempt and isinstance(node_state.get("workspace_artifact"), dict)
                else None
            )
            ws_receipt, loaded_art = _workspace.load_verified_round_capture(
                run_dir,
                instance=node_path,
                agent_run_id=producer.receipt["agent_run_id"],
                expected_round=producer.dispatch_round,
                expected_artifact_sha256=expected_sha if isinstance(expected_sha, str) else None,
            )
            if same_settled_attempt:
                _workspace.verify_saved_workspace_capture_matches(
                    f"Handoff upstream workspace capture for {node_path}",
                    node_state.get("workspace_receipt"),
                    node_state.get("workspace_artifact"),
                    ws_receipt,
                    loaded_art,
                )
            rendered.extend(
                _workspace.render_workspace_receipt_lines(
                    ws_receipt, strip_commit_subjects=projection.strip_upstream_narrative,
                )
            )
    return rendered


def _verify_projected_upstream_prefix(
    verify_ctx: _LeafVerificationContext,
    leaf: dict[str, Any],
    manifest_leaf: dict[str, Any],
    originals: dict[str, _VerifiedLeaf],
) -> None:
    run = verify_ctx.run
    original = originals[leaf["path"]]
    raw_deps = manifest_leaf.get("leaf_depends_on", manifest_leaf["depends_on"])
    paths = [path for path in raw_deps if path not in verify_ctx.skipped_paths]
    if leaf.get("depends_on") != paths:
        raise ValueError(f"Leaf {leaf['path']} dependencies differ from the ordered frozen graph")
    producers = [originals[path] for path in paths]
    if any(producer.dispatch_round > original.dispatch_round for producer in producers):
        raise ValueError(f"Leaf {leaf['path']} cites a producer dispatched in a future round")
    envelope = original.envelope or {}
    ws_by_instance = {item["instance"]: item for item in envelope.get("workspace_artifacts", ())}
    _dispatch.verify_settled_workspace_captures_for_leaf(
        _run_dir(verify_ctx.state, str(run["run_id"])),
        run,
        manifest_leaf,
        dispatch_round=original.dispatch_round,
    )
    rendered = _render_projected_upstream_lines(
        verify_ctx,
        manifest_leaf,
        producers,
        spilled_by_instance={},
        ws_by_instance=ws_by_instance,
    )
    _dispatch.verify_leaf_task_prefix(
        original.task,
        run,
        manifest_leaf,
        _dispatch.OpeningAttempt(original.dispatch_round, original.receipt["agent_run_id"]),
        rendered,
    )


def _verify_owner_dependencies(
    verify_ctx: _LeafVerificationContext, leaf: dict[str, Any],
    manifest_leaf: dict[str, Any], originals: dict[str, _VerifiedLeaf],
) -> None:
    run = verify_ctx.run
    original = originals[leaf["path"]]
    envelope = original.envelope
    assert envelope is not None
    paths = [path for path in manifest_leaf["depends_on"] if path not in verify_ctx.skipped_paths]
    if leaf.get("depends_on") != paths:
        raise ValueError(f"Leaf {leaf['path']} dependencies differ from the ordered frozen graph")
    producers = [originals[path] for path in paths]
    if any(producer.dispatch_round > original.dispatch_round for producer in producers):
        raise ValueError(f"Leaf {leaf['path']} cites a producer dispatched in a future round")
    if envelope["upstream"] != [_upstream_reference(producer.receipt) for producer in producers]:
        raise ValueError(f"Leaf {leaf['path']} frozen upstream receipts differ from its exact original producers")
    if "capability" in leaf:
        return  # Tool input and original grant were verified with the provider receipt.
    _verify_owner_parameters(verify_ctx, leaf["path"], envelope["inputs_extra"])
    if (
        _projections.has_projection_policy(run)
        and _dispatch.effective_run_projection(run, manifest_leaf).mode == _dispatch.PROJECTION_REVIEWER_FACTUAL
    ):
        _dispatch.verify_settled_workspace_captures_for_leaf(
            _run_dir(verify_ctx.state, str(run["run_id"])),
            run,
            manifest_leaf,
            dispatch_round=original.dispatch_round,
        )
    spilled_by_instance = {item["instance"]: item for item in envelope.get("spilled_upstream", ())}
    ws_by_instance = {item["instance"]: item for item in envelope.get("workspace_artifacts", ())}
    rendered = _render_projected_upstream_lines(
        verify_ctx,
        manifest_leaf,
        producers,
        spilled_by_instance=spilled_by_instance,
        ws_by_instance=ws_by_instance,
    )
    _dispatch.verify_leaf_task_prefix(
        original.task,
        run,
        manifest_leaf,
        _dispatch.OpeningAttempt(original.dispatch_round, original.receipt["agent_run_id"]),
        rendered,
    )


def _verify_owner_parameters(verify_ctx: _LeafVerificationContext, leaf_path: str, extra: dict[str, Any]) -> None:
    run = verify_ctx.run
    frozen = canonical_json_bytes(extra)
    initial = run["initial_context"]["extra"]
    configured = run["config"]["inputs"]["extra"]
    if canonical_json_bytes(initial) != frozen or canonical_json_bytes(configured) != frozen:
        raise ValueError(f"Leaf {leaf_path} frozen parameters differ from the Autopilot run")
    trust = verify_ctx.evidence_trust or {}
    if extra.get("review_stage") == REVIEW_STAGE_MEASURED_ADOPTION and (
        trust.get("review_stage") != REVIEW_STAGE_MEASURED_ADOPTION or trust.get("measured_adoption_eligible") is not True
    ):
        raise ValueError(f"Leaf {leaf_path} declares measured adoption without verified eligible evidence trust")


def _verify_live_run_for_handoff(
    state: State,
    run: dict[str, Any],
    safe_run_id: str,
) -> tuple[_VerifiedRunAcceptance, list[dict[str, Any]], str]:
    run_dir = _run_dir(state, safe_run_id)
    _store.external_context(run_dir, run["initial_context"], verify=True)
    acceptance = _verify_run_acceptance(run, safe_run_id)
    owner_head = _owner_receipts.confirm_acceptance(run_dir, run)
    if owner_head is not None and acceptance.acceptance_source != "human_final_accept":
        raise ValueError("An owner-backed handoff requires human final acceptance")
    acceptance = replace(acceptance, owner_head_sha256=owner_head)
    manifest_agents, manifest_root, omitted = _verify_manifest_on_disk(run_dir, run)
    skipped = omitted if omitted is not None else _declared_skipped_leaf_paths(run, manifest_agents, manifest_root)
    _checkpoints.verify_benchmark_history(state, run_dir, run)
    verified_receipts = _verify_all_leaf_receipts(state, run, acceptance, manifest_agents, skipped)
    _store.verify_admitted_agent_membership(run_dir, run, run["leaves"], complete=True)
    return acceptance, verified_receipts, canonical_sha256(verified_receipts)


def _require_compatible_kind(kind: str, owner_head: str | None, receipts: list[dict]) -> None:
    if owner_head is not None and kind == "training-experiment" and not any(
        receipt["role"] == "experiment-planner" for receipt in receipts
    ):
        raise ValueError(
            "A training-experiment handoff requires an original experiment-planner receipt. Use development-work for reviews."
        )


def _compact_receipt_ref(receipt: dict[str, Any]) -> dict[str, Any]:
    return {
        "node": receipt["node"],
        "short_node": receipt["short_node"],
        "role": receipt["role"],
        "agent_run_id": receipt["agent_run_id"],
        "input_digest": receipt["input_digest"],
        "result_sha256": receipt["result_sha256"],
        "verdict": receipt["verdict"],
        "summary": receipt["summary"],
    }


def _build_training_experiment_payload(
    run: dict[str, Any],
    report: dict[str, Any],
    receipts: list[dict[str, Any]],
    notes: str,
    receipts_sha256: str,
) -> dict[str, Any]:
    expected_stages = [leaf["short_path"] for leaf in run["leaves"]]
    predecessor_receipts = {item["short_node"]: _compact_receipt_ref(item) for item in receipts}

    initial_ctx = run.get("initial_context") or {}
    context_sources = [
        relative_input_path(item["source"])
        for item in initial_ctx.get("context_files") or []
        if isinstance(item, dict) and isinstance(item.get("source"), str)
    ]
    task_file = initial_ctx.get("task_file")
    if isinstance(task_file, dict) and isinstance(task_file.get("source"), str):
        context_sources = [relative_input_path(task_file["source"]), *context_sources]

    trace_note = (
        f"Autopilot proposal run={run['run_id']} round={run['round']} "
        f"manifest_digest={run['manifest_digest']} receipts_sha256={receipts_sha256}"
    )
    if notes:
        trace_note = f"{trace_note}; operator_notes={notes}"

    return {
        "execution_authorized": False,
        "predecessor_stages": {
            "expected": expected_stages,
            "present": list(predecessor_receipts),
            "missing": [stage for stage in expected_stages if stage not in predecessor_receipts],
        },
        "predecessor_receipts": predecessor_receipts,
        "proposed_candidate_summary": {
            "goal": initial_ctx.get("goal"),
            "acceptance_note": run.get("acceptance_note"),
            "all_reviews_approved": bool(report.get("all_reviews_approved")),
            "review_verdicts": list(report.get("review_verdicts", [])),
            "stage_summaries": {item["short_node"]: item["summary"] for item in receipts},
        },
        "workload_parameters": {
            "context_sources": context_sources,
            "extra_parameters": dict(initial_ctx.get("extra") or {}),
            "proposal_budget": dict((run.get("config") or {}).get("budget") or {}),
            "execution_elapsed_seconds": report.get("execution_elapsed_seconds"),
        },
        "experiment_draft_scaffold": {
            "schema_version": 1,
            "execution": {"operation": "full-verify"},
            "contract_approved": False,
            "experiment_id": None,
            "baseline_id": None,
            "runner_template_id": None,
            "baseline_commit": None,
            "candidate_commit": None,
            "quality_required": True,
            "notes": trace_note,
        },
        "required_operator_gates": [
            "Freeze the baseline and candidate commits, workload, quality checks and resource limits.",
            "Freeze the Job request in loop.benchmark and start the workflow with --allow-tool job.local or --allow-tool job.k8s.",
            "Verify the paired measurements against their original Job receipts before deciding on adoption.",
        ],
    }


def _classify_development_stage(receipt: dict[str, Any]) -> str:
    short_lower = receipt["short_node"].lower()
    role_lower = receipt["role"].lower()
    if role_lower == "reviewer" or "review" in short_lower:
        return "review"
    if any(token in short_lower for token in ("contract", "design", "spec")):
        return "contract"
    if role_lower in ("planner", "inspector", "analyst") or any(
        token in short_lower for token in ("plan", "inventory", "flow", "analysis", "assess")
    ):
        return "planning"
    return "other"


def _extract_allowed_paths(initial_ctx: dict[str, Any]) -> list[str]:
    extra = initial_ctx.get("extra") or {}
    if "allowed_paths" in extra and extra["allowed_paths"] is not None:
        raw_allowed = extra["allowed_paths"]
        if not isinstance(raw_allowed, list):
            raise ValueError("initial_context.extra.allowed_paths must be a list of relative paths")
        validated: list[str] = []
        for entry in raw_allowed:
            if not isinstance(entry, str):
                raise ValueError("initial_context.extra.allowed_paths entries must be strings")
            validated.append(relative_input_path(entry))
        return sorted(set(validated))
    sources: list[str] = []
    task_file = initial_ctx.get("task_file")
    if isinstance(task_file, dict) and isinstance(task_file.get("source"), str):
        sources.append(relative_input_path(task_file["source"]))
    for item in initial_ctx.get("context_files") or []:
        if isinstance(item, dict) and isinstance(item.get("source"), str):
            sources.append(relative_input_path(item["source"]))
    return sorted(set(sources))


def _extract_str_list(extra: dict[str, Any], key: str) -> list[str]:
    value = extra.get(key)
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def _build_development_work_payload(
    run: dict[str, Any],
    report: dict[str, Any],
    receipts: list[dict[str, Any]],
    notes: str,
    receipts_sha256: str,
) -> dict[str, Any]:
    stage_receipts: dict[str, list[dict[str, Any]]] = {
        "planning": [],
        "contract": [],
        "review": [],
        "other": [],
    }
    for receipt in receipts:
        stage_receipts[_classify_development_stage(receipt)].append(_compact_receipt_ref(receipt))

    initial_ctx = run.get("initial_context") or {}
    extra = initial_ctx.get("extra") or {}
    allowed_paths = _extract_allowed_paths(initial_ctx)
    acceptance_criteria = _extract_str_list(extra, "acceptance")
    constraints = _extract_str_list(extra, "constraints")
    budget_cfg = (run.get("config") or {}).get("budget") or {}

    return {
        "execution_authorized": False,
        "stage_receipts": stage_receipts,
        "scope": {
            "goal": initial_ctx.get("goal"),
            "allowed_paths": allowed_paths,
            "acceptance_criteria": acceptance_criteria,
            "constraints": constraints,
            "acceptance_note": run.get("acceptance_note"),
            "all_reviews_approved": bool(report.get("all_reviews_approved")),
            "review_verdicts": list(report.get("review_verdicts", [])),
            "operator_notes": notes,
        },
        "task_draft_scaffold": {
            "project": run["project"],
            "task_type": None,
            "issue_id": None,
            "starting_sha": None,
            "input": {
                "goal": initial_ctx.get("goal"),
                "allowed_paths": allowed_paths,
                "acceptance": acceptance_criteria,
                "constraints": constraints,
                "work_units": [],
            },
            "budget": {
                "wall_seconds": budget_cfg.get("wall_seconds"),
            },
            "source_proposal": {
                "run_id": run["run_id"],
                "round": run["round"],
                "manifest_digest": run["manifest_digest"],
                "receipts_sha256": receipts_sha256,
            },
        },
        "required_operator_gates": [
            "Bind real issue_id, starting_sha, task_type, and work_units for explicit development preparation.",
            "Use the project's development workflow to preview and prepare the task under a single budget.",
            "Confirm both prepare_sha256 and preview_sha256 before authorizing task creation.",
            "Approve the frozen implementation plan before workspace write/shell execution begins.",
        ],
    }


def _persist_handoff_bytes(
    handoffs_dir: Path,
    stored_path: Path,
    encoded: bytes,
    output_dir: Path | None,
) -> Path | None:
    exported_path: Path | None = None
    with file_lock(handoffs_dir / ".handoffs.lock"):
        if output_dir is not None:
            export_target = _ensure_output_dir(output_dir, handoffs_dir, create=True)
            exported_path = export_target / "handoff.json"
        try:
            write_atomic_bytes(stored_path, encoded, mode=0o600, exclusive=True)
        except FileExistsError as error:
            raise ValueError(f"Refusing to overwrite existing handoff file: {stored_path.name}") from error
        if exported_path is not None:
            try:
                write_atomic_bytes(exported_path, encoded, mode=0o600, exclusive=True)
            except FileExistsError as error:
                stored_path.unlink(missing_ok=True)
                raise ValueError(f"Refusing to overwrite existing handoff file: {exported_path}") from error
            except Exception:
                stored_path.unlink(missing_ok=True)
                raise
    return exported_path


def _benchmark_handoff_fields(run: dict[str, Any]) -> dict[str, Any]:
    if "benchmark" not in run["config"].get("loop", {}):
        return {}
    fields = {"loop_stop_reason": run["loop_stop_reason"], "current_best": run["current_best"]}
    if "decision_card" in run:
        fields["decision_card"] = run["decision_card"]
    return fields


def export_execution_handoff(
    state: State,
    run_id: str,
    *,
    kind: str,
    output_dir: Path | None = None,
    notes: str = "",
) -> dict[str, Any]:
    """Export an immutable, cryptographically bound handoff bundle from an accepted Autopilot run."""
    safe_run_id = _validate_run_id(run_id)
    safe_kind = _validate_kind(kind)
    cleaned_notes = _validate_optional_text(notes, "notes", max_len=MAX_NOTES_CHARS)

    _, run = _store.load_run_state(state, safe_run_id)
    acceptance, verified_receipts, receipts_sha256 = _verify_live_run_for_handoff(state, run, safe_run_id)
    _require_compatible_kind(safe_kind, acceptance.owner_head_sha256, verified_receipts)
    report = {**acceptance.report, "all_reviews_approved": acceptance.all_reviews_approved}

    if safe_kind == "training-experiment":
        kind_payload = _build_training_experiment_payload(
            run, report, verified_receipts, cleaned_notes, receipts_sha256
        )
    else:
        kind_payload = _build_development_work_payload(run, report, verified_receipts, cleaned_notes, receipts_sha256)

    handoff_id = f"ho-{uuid.uuid4().hex[:12]}"
    body: dict[str, Any] = {
        "schema_version": 1,
        "kind": "autopilot-execution-handoff",
        "handoff_id": handoff_id,
        "handoff_kind": safe_kind,
        "execution_authorized": False,
        "created_at": now(),
        "project": run["project"],
        "run_id": safe_run_id,
        "round": run["round"],
        "profile_name": run.get("profile_name"),
        "workflow": dict(run["workflow"]),
        "manifest_digest": run["manifest_digest"],
        "preview_sha256": run["preview_sha256"],
        "run_state_sha256": run["state_sha256"],
        "acceptance": {
            "verdict": "accepted",
            "source": acceptance.acceptance_source,
            "all_reviews_approved": bool(report.get("all_reviews_approved")),
            "review_verdicts": list(report.get("review_verdicts", [])),
            "acceptance_note": run.get("acceptance_note"),
            "finished_at": run.get("finished_at"),
            "report_sha256": canonical_sha256(acceptance.report),
        },
        "notes": cleaned_notes,
        "receipts_sha256": receipts_sha256,
        "leaf_receipts": verified_receipts,
        "payload": kind_payload,
        **_benchmark_handoff_fields(run),
    }
    if acceptance.owner_head_sha256 is not None:
        body["owner_head_sha256"] = acceptance.owner_head_sha256
    handoff_sha256 = canonical_sha256(body)
    record = {**body, "handoff_sha256": handoff_sha256}
    encoded = canonical_json_bytes(record) + b"\n"
    if len(encoded) > MAX_HANDOFF_BYTES:
        raise ValueError(f"Serialized Autopilot handoff exceeds {MAX_HANDOFF_BYTES} byte limit")

    handoffs_dir = _handoffs_dir(state, safe_run_id, create=True)
    if output_dir is not None:
        _ensure_output_dir(output_dir, handoffs_dir, create=False)
    stored_path = _handoff_path(state, safe_run_id, handoff_id, create_dir=True)
    exported_path = _persist_handoff_bytes(handoffs_dir, stored_path, encoded, output_dir)

    result: dict[str, Any] = {**record, "path": str(stored_path)}
    if exported_path is not None:
        result["exported_path"] = str(exported_path)
    return result


def _verify_nested_handoff_gates(record: dict[str, Any], handoff_id: str) -> None:
    if record.get("execution_authorized") is not False:
        raise ValueError(f"Autopilot handoff {handoff_id} violates execution_authorized=false invariant")
    payload = record.get("payload")
    if not isinstance(payload, dict) or payload.get("execution_authorized") is not False:
        raise ValueError(f"Autopilot handoff {handoff_id} payload violates execution_authorized=false invariant")
    if record.get("handoff_kind") == "training-experiment":
        scaffold = payload.get("experiment_draft_scaffold")
        if not isinstance(scaffold, dict) or scaffold.get("contract_approved") is not False:
            raise ValueError(
                f"Autopilot handoff {handoff_id} training scaffold violates contract_approved=false invariant"
            )


def _read_handoff_record(path: Path, expected_run_id: str, expected_handoff_id: str) -> dict[str, Any]:
    raw, _ = _read_verified_regular_file(path, max_bytes=MAX_HANDOFF_BYTES, label=f"Autopilot handoff {expected_handoff_id}")
    try:
        record = parse_json(raw.decode("utf-8"), f"Autopilot handoff {expected_handoff_id}", finite=True, bounded=True)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise ValueError(f"Corrupted Autopilot handoff {expected_handoff_id}: {error}") from error
    if (
        not isinstance(record, dict)
        or not _is_exact_int(record.get("schema_version"))
        or record["schema_version"] != 1
        or record.get("kind") != "autopilot-execution-handoff"
        or record.get("run_id") != expected_run_id
        or record.get("handoff_id") != expected_handoff_id
        or record.get("handoff_kind") not in HANDOFF_KINDS
        or not _is_exact_int(record.get("round"))
        or record["round"] < 1
        or not isinstance(record.get("created_at"), str)
        or not record["created_at"].strip()
    ):
        raise ValueError(f"Corrupted Autopilot handoff record: {expected_handoff_id}")
    _verify_nested_handoff_gates(record, expected_handoff_id)
    recorded_sha = _validate_sha256(record.get("handoff_sha256"), f"Handoff {expected_handoff_id} handoff_sha256")
    body = {k: v for k, v in record.items() if k != "handoff_sha256"}
    if canonical_sha256(body) != recorded_sha:
        raise ValueError(f"Autopilot handoff digest mismatch: {expected_handoff_id}")
    receipts = record.get("leaf_receipts")
    if not isinstance(receipts, list) or canonical_sha256(receipts) != record.get("receipts_sha256"):
        raise ValueError(f"Autopilot handoff leaf receipts digest mismatch: {expected_handoff_id}")
    return {**record, "path": str(path)}


def _verify_handoff_matches_run(
    record: dict[str, Any],
    run: dict[str, Any],
    verified_receipts_sha256: str,
    owner_head_sha256: str | None,
) -> None:
    safe_run_id = str(run["run_id"])
    benchmark_fields = {k: record[k] for k in ("decision_card", "loop_stop_reason", "current_best") if k in record}
    expected = _benchmark_handoff_fields(run)
    if "committed_loop_round" not in run and "current_best" not in record:
        # Original packages sealed these fields only for a ceiling decision.
        expected = {k: v for k, v in expected.items() if k != "current_best" and "decision_card" in expected}
    if (
        canonical_json_bytes(benchmark_fields) != canonical_json_bytes(expected)
        or record.get("project") != run.get("project")
        or record.get("manifest_digest") != run.get("manifest_digest")
        or record.get("preview_sha256") != run.get("preview_sha256")
        or record.get("run_state_sha256") != run.get("state_sha256")
        or record.get("round") != run.get("round")
        or record.get("receipts_sha256") != verified_receipts_sha256
        or record.get("owner_head_sha256") != owner_head_sha256
    ):
        raise ValueError(f"Autopilot handoff {record['handoff_id']} does not match live completed run {safe_run_id}")
    _require_compatible_kind(record["handoff_kind"], owner_head_sha256, record["leaf_receipts"])


def inspect_handoff(state: State, run_id: str, handoff_id: str) -> dict[str, Any]:
    """Load and verify a stored Autopilot execution handoff bundle against its live run."""
    safe_run_id = _validate_run_id(run_id)
    safe_hid = _validate_handoff_id(handoff_id)
    _, run = _store.load_run_state(state, safe_run_id)
    path = _handoff_path(state, safe_run_id, safe_hid, create_dir=False)
    if not path.exists() and not path.is_symlink():
        raise AutopilotNotFoundError(f"Unknown Autopilot handoff: {safe_hid}")
    record = _read_handoff_record(path, safe_run_id, safe_hid)
    acceptance, _, verified_receipts_sha256 = _verify_live_run_for_handoff(state, run, safe_run_id)
    _verify_handoff_matches_run(record, run, verified_receipts_sha256, acceptance.owner_head_sha256)
    recorded = record.get("acceptance")
    if (
        not isinstance(recorded, dict)
        or recorded.get("source") != acceptance.acceptance_source
        or recorded.get("all_reviews_approved") is not acceptance.all_reviews_approved
        or recorded.get("review_verdicts") != acceptance.report["review_verdicts"]
        or recorded.get("report_sha256") != canonical_sha256(acceptance.report)
    ):
        raise ValueError(f"Autopilot handoff {safe_hid} contradicts verified acceptance; export a fresh handoff")
    return record


def list_handoffs(state: State, run_id: str) -> list[dict[str, Any]]:
    """List and integrity-verify all stored handoff bundles for one Autopilot run."""
    safe_run_id = _validate_run_id(run_id)
    _, run = _store.load_run_state(state, safe_run_id)
    directory = _handoffs_dir(state, safe_run_id, create=False)
    if not directory.exists():
        return []
    entries: list[dict[str, Any]] = []
    verified_receipts_sha256: str | None = None
    owner_head_sha256 = None
    for path in sorted(directory.iterdir()):
        if path.name.startswith(".") or path.name.startswith("evidence-") or path.suffix != ".json":
            continue
        handoff_id = _validate_handoff_id(path.stem)
        record = _read_handoff_record(path, safe_run_id, handoff_id)
        if verified_receipts_sha256 is None:
            acceptance, _, verified_receipts_sha256 = _verify_live_run_for_handoff(state, run, safe_run_id)
            owner_head_sha256 = acceptance.owner_head_sha256
        _verify_handoff_matches_run(record, run, verified_receipts_sha256, owner_head_sha256)
        entries.append(
            {
                "handoff_id": record["handoff_id"],
                "handoff_kind": record["handoff_kind"],
                "run_id": record["run_id"],
                "project": record["project"],
                "round": record["round"],
                "execution_authorized": record["execution_authorized"],
                "created_at": record["created_at"],
                "handoff_sha256": record["handoff_sha256"],
                "receipts_sha256": record["receipts_sha256"],
                "leaf_count": len(record["leaf_receipts"]),
                "path": record["path"],
            }
        )
    entries.sort(key=lambda item: (item["created_at"], item["handoff_id"]), reverse=True)
    return entries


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
        raw, abs_path = _read_verified_regular_file(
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


def attach_execution_evidence(
    state: State,
    run_id: str,
    handoff_id: str,
    submission: EvidenceSubmission,
) -> dict[str, Any]:
    """Attach caller-attested execution evidence to a handoff and build next-round inputs."""
    if not isinstance(submission, EvidenceSubmission):
        raise ValueError("submission must be an EvidenceSubmission instance")
    handoff = inspect_handoff(state, run_id, handoff_id)
    if type(submission.correctness_passed) is not bool:
        raise ValueError("correctness_passed must be a boolean")
    cleaned_summary = _validate_optional_text(submission.summary, "summary", max_len=MAX_SUMMARY_CHARS)
    validated_metrics = _validate_metrics(submission.metrics)

    project = state.project(str(handoff["project"]))
    project_repo = Path(str(project["repo"])).resolve(strict=True)
    file_records, context_files = _hash_evidence_files(submission.evidence_files, project_repo)

    evidence_id = uuid.uuid4().hex[:12]
    operator_attestation = {
        "correctness_passed": submission.correctness_passed,
        "verified_by_training_readback": False,
        "note": OPERATOR_ATTESTATION_NOTE,
    }
    core_body: dict[str, Any] = {
        "schema_version": 1,
        "kind": "autopilot-execution-evidence",
        "evidence_id": evidence_id,
        "recorded_at": now(),
        "project": handoff["project"],
        "run_id": handoff["run_id"],
        "handoff_id": handoff["handoff_id"],
        "handoff_kind": handoff["handoff_kind"],
        "handoff_sha256": handoff["handoff_sha256"],
        "execution_authorized": False,
        "evidence_trust_level": EVIDENCE_TRUST_LEVEL_OPERATOR_ATTESTATION,
        "operator_attestation": operator_attestation,
        "correctness_passed": submission.correctness_passed,
        "summary": cleaned_summary,
        "metrics": validated_metrics,
        "evidence_files": file_records,
    }
    evidence_sha256 = canonical_sha256(core_body)

    extra_payload: dict[str, Any] = {
        "source_run_id": handoff["run_id"],
        "handoff_id": handoff["handoff_id"],
        "handoff_kind": handoff["handoff_kind"],
        "handoff_sha256": handoff["handoff_sha256"],
        "evidence_id": evidence_id,
        "evidence_sha256": evidence_sha256,
        "review_stage": REVIEW_STAGE_MEASURED_ADOPTION,
        "correctness_passed": submission.correctness_passed,
        "evidence_trust_level": EVIDENCE_TRUST_LEVEL_OPERATOR_ATTESTATION,
        "operator_attestation": operator_attestation,
        "summary": cleaned_summary,
        "metrics": validated_metrics,
        "evidence_digests": [
            {"name": item["name"], "sha256": item["sha256"], "bytes": item["bytes"]} for item in file_records
        ],
    }
    if len(canonical_json_bytes(extra_payload)) > profiles.MAX_EXTRA_BYTES:
        raise ValueError(f"next_round_inputs.extra exceeds Autopilot limit of {profiles.MAX_EXTRA_BYTES} bytes")
    next_round_inputs: dict[str, Any] = {
        "context_files": context_files,
        "extra": extra_payload,
    }
    packet_body: dict[str, Any] = {
        **core_body,
        "evidence_sha256": evidence_sha256,
        "next_round_inputs": next_round_inputs,
    }
    packet_sha256 = canonical_sha256(packet_body)
    persisted = {**packet_body, "packet_sha256": packet_sha256}
    encoded = canonical_json_bytes(persisted) + b"\n"
    if len(encoded) > MAX_EVIDENCE_PACKET_BYTES:
        raise ValueError(f"Serialized evidence packet exceeds {MAX_EVIDENCE_PACKET_BYTES} byte limit")

    handoffs_dir = _handoffs_dir(state, handoff["run_id"], create=False)
    packet_path = handoffs_dir / f"evidence-{evidence_id}.json"
    if packet_path.parent != handoffs_dir:
        raise ValueError("Invalid evidence packet path")
    with file_lock(handoffs_dir / ".handoffs.lock"):
        try:
            write_atomic_bytes(packet_path, encoded, mode=0o600, exclusive=True)
        except FileExistsError as error:
            raise ValueError(f"Refusing to overwrite existing evidence packet: {packet_path.name}") from error
    return {**persisted, "path": str(packet_path)}


def _load_evidence_packet_json(packet_path: Path) -> tuple[Path, dict[str, Any]]:
    raw, resolved = _read_verified_regular_file(
        packet_path,
        max_bytes=MAX_EVIDENCE_PACKET_BYTES,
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
    normalized_path = _validate_absolute_normalized_path_str(raw_path, f"Evidence packet file path in {name}")
    norm_key = str(normalized_path)
    if norm_key in seen:
        raise ValueError(f"Evidence packet contains duplicate evidence_files path: {norm_key}")
    seen.add(norm_key)
    if not isinstance(entry.get("name"), str) or not entry["name"].strip():
        raise ValueError(f"Evidence packet file entry missing name: {name}")
    _validate_sha256(entry.get("sha256"), f"Evidence file sha256 in {name}")
    size = entry.get("bytes")
    if not _is_exact_int(size) or not (0 <= size <= MAX_EVIDENCE_FILE_BYTES):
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
    if has_review_stage and extra.get("review_stage") != REVIEW_STAGE_MEASURED_ADOPTION:
        raise ValueError(f"Evidence packet next_round_inputs.extra review_stage mismatch: {name}")
    _validate_finite_json_mapping(
        extra,
        "next_round_inputs.extra",
        max_bytes=profiles.MAX_EXTRA_BYTES,
        max_depth=MAX_METRICS_DEPTH + 4,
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
        **({"review_stage": REVIEW_STAGE_MEASURED_ADOPTION} if has_review_stage else {}),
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
        or not _is_exact_int(record.get("schema_version"))
        or record["schema_version"] != 1
        or record.get("kind") != "autopilot-execution-evidence"
        or not isinstance(record["handoff_kind"], str)
        or record.get("handoff_kind") not in HANDOFF_KINDS
        or not isinstance(record.get("evidence_id"), str)
        or _SAFE_ID_RE.fullmatch(record["evidence_id"]) is None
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
    _validate_run_id(record["run_id"])
    _validate_handoff_id(record["handoff_id"])
    _validate_sha256(record["handoff_sha256"], "handoff_sha256")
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
        record.get("evidence_trust_level") != EVIDENCE_TRUST_LEVEL_OPERATOR_ATTESTATION
        or not isinstance(record.get("operator_attestation"), dict)
        or canonical_json_bytes(record["operator_attestation"]) != canonical_json_bytes(expected_attestation)
    ):
        raise ValueError(f"Evidence packet operator_attestation metadata mismatch: {name}")
    _validate_optional_text(record["summary"], "summary", max_len=MAX_SUMMARY_CHARS)
    if not isinstance(record["metrics"], dict):
        raise ValueError(f"Evidence packet metrics must be a mapping: {name}")
    _validate_metrics(record["metrics"])
    seen: set[str] = set()
    entries = [_validate_single_evidence_file_entry(entry, seen, name) for entry in record["evidence_files"]]
    _validate_next_round_inputs(record, entries, name)
    return entries


def _verify_referenced_evidence_file(entry: dict[str, Any]) -> dict[str, Any]:
    path_str = str(entry["path"])
    expected_sha = str(entry["sha256"])
    expected_bytes = int(entry["bytes"])
    try:
        target = _validate_absolute_normalized_path_str(entry.get("path"), "Evidence file")
        raw, _ = _read_verified_regular_file(target, max_bytes=MAX_EVIDENCE_FILE_BYTES, label="Evidence file")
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


def verify_evidence_packet(packet_path: Path) -> dict[str, Any]:
    """Independently verify an evidence packet and every referenced evidence file SHA-256."""
    resolved, record = _load_evidence_packet_json(packet_path)
    _validate_evidence_packet_header(record, resolved.name)
    digest_error = _evidence_digest_error(record)
    result = {
        "schema_version": 1, "kind": "autopilot-evidence-verification",
        "packet_path": str(resolved), "evidence_id": record["evidence_id"],
        "packet_digest_verified": digest_error is None, "file_count": len(record["evidence_files"]),
        "execution_authorized": False,
    }
    if digest_error is not None:
        return {**result, "verified": False, "status": "failed", "verified_files": 0,
                "files": [], "errors": [digest_error]}
    entries = _validate_evidence_bindings(record, resolved.name)
    file_results = [_verify_referenced_evidence_file(entry) for entry in entries]
    errors = [f"{item.get('path') or '<unknown>'}: {item['error']}" for item in file_results if not item["verified"]]
    all_verified = bool(file_results) and not errors
    return {
        **result,
        "verified": all_verified,
        "status": "verified" if all_verified else "failed",
        "run_id": record["run_id"],
        "handoff_id": record["handoff_id"],
        "handoff_kind": record["handoff_kind"],
        "handoff_sha256": record["handoff_sha256"],
        "evidence_sha256": record["evidence_sha256"],
        "packet_sha256": record["packet_sha256"],
        "evidence_trust_level": record["evidence_trust_level"],
        "operator_attestation": dict(record["operator_attestation"]),
        "correctness_passed": record["correctness_passed"],
        "verified_files": sum(1 for item in file_results if item["verified"]),
        "files": file_results,
        "errors": errors,
    }


def summarize_handoffs(run_dir: Path, *, max_items: int = 32) -> dict[str, Any]:
    """Sample recorded metadata for status without verifying receipts or referenced files.

    The item limit covers both record types. Large, unreadable, malformed, or
    unsampled records make the summary truncated. Digest flags report presence.
    """
    from itertools import islice

    if not _is_exact_int(max_items) or max_items < 0:
        raise ValueError("max_items must be a non-negative integer")

    def read_metadata(path: Path) -> dict[str, Any]:
        raw = read_regular_bytes(path, max_bytes=128 * 1024, reject_symlink_ancestors=True)
        record = parse_json(raw.decode("utf-8"), "Handoff status record", finite=True, bounded=True)
        is_evidence = path.name.startswith("evidence-")
        expected_kind = "autopilot-execution-evidence" if is_evidence else "autopilot-execution-handoff"
        id_key = "evidence_id" if is_evidence else "handoff_id"
        expected_id = path.stem.removeprefix("evidence-") if is_evidence else path.stem
        if not isinstance(record, dict) or record.get("kind") != expected_kind or record.get(id_key) != expected_id:
            raise ValueError("Invalid handoff status record identity")
        handoff_id = _validate_handoff_id(record.get("handoff_id", ""))
        metadata: dict[str, Any] = {
            "handoff_id": handoff_id,
            "kind": _validate_kind(record.get("handoff_kind", "")),
        }
        if is_evidence:
            fields = ("recorded_at", "evidence_sha256", "packet_sha256")
            attestation = record.get("operator_attestation")
            metadata.update(
                evidence_id=expected_id,
                attestation_count=int(isinstance(attestation, dict) and type(attestation.get("correctness_passed")) is bool),
            )
        else:
            timestamp_key = "exported_at" if "exported_at" in record else "created_at"
            fields = (timestamp_key, "handoff_sha256", "receipts_sha256")
        time_key, digest_key, integrity_key = fields
        timestamp = _validate_optional_text(record.get(time_key, ""), time_key, max_len=64)
        metadata.update({
            "recorded_at" if is_evidence else "exported_at": timestamp or None,
            "digest_present": bool(record.get(digest_key)),
            "integrity_present": bool(record.get(integrity_key)),
        })
        return metadata

    directory = run_dir / "handoffs"
    handoffs: list[dict[str, Any]] = []
    evidence: list[dict[str, Any]] = []
    summary = {"handoffs": handoffs, "evidence": evidence, "attestation_count": 0, "truncated": False}
    scan_limit = max(32, max_items * 4)
    try:
        _reject_symlink_chain(directory, "handoff status directory")
        with os.scandir(directory) as entries:
            names = [entry.name for entry in islice(entries, scan_limit + 1)]
    except FileNotFoundError:
        return summary
    except (OSError, ValueError):
        summary["truncated"] = True
        return summary

    records = [name for name in names[:scan_limit] if name.startswith(("ho-", "handoff-", "evidence-"))
               and name.endswith(".json")]
    summary["truncated"] = len(names) > scan_limit or len(records) > max_items
    for name in sorted(records)[:max_items]:
        try:
            metadata = read_metadata(directory / name)
        except (OSError, ValueError, RecursionError):
            summary["truncated"] = True
            continue
        rows = evidence if "evidence_id" in metadata else handoffs
        rows.append(metadata)
    summary["attestation_count"] = sum(item["attestation_count"] for item in evidence)
    return summary
