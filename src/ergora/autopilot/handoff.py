"""Export and inspect accepted proposals and attach operator execution evidence."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ergora.autopilot.exports import (
    _handoff_acceptance,
    _handoff_evidence,
    _handoff_files,
    _handoff_payloads,
    _handoff_receipts,
)
from ergora.autopilot.exports._handoff_files import HANDOFF_KINDS as HANDOFF_KINDS
from ergora.autopilot.exports._handoff_files import MAX_METRICS_BYTES as MAX_METRICS_BYTES
from ergora.autopilot.inputs import _admission
from ergora.autopilot.policy import profiles
from ergora.autopilot.policy._types import AutopilotNotFoundError
from ergora.autopilot.settlement import _acceptance
from ergora.autopilot.state import _store
from ergora.storage import assets
from ergora.storage.assets import (
    canonical_json_bytes,
    canonical_sha256,
    parse_json,
    read_regular_bytes,
    write_atomic_bytes,
)
from ergora.storage.state import State, file_lock, now


@dataclass(frozen=True)
class EvidenceSubmission:
    """Caller-supplied real-execution evidence files, metrics, and attestation."""

    evidence_files: list[Path]
    correctness_passed: bool
    metrics: dict[str, Any] | None = None
    summary: str = ""


def _persist_handoff_bytes(
    handoffs_dir: Path,
    stored_path: Path,
    encoded: bytes,
    output_dir: Path | None,
) -> Path | None:
    exported_path: Path | None = None
    with file_lock(handoffs_dir / ".handoffs.lock"):
        if output_dir is not None:
            export_target = _handoff_files._ensure_output_dir(output_dir, handoffs_dir, create=True)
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
    safe_kind = _handoff_files._validate_kind(kind)
    cleaned_notes = _handoff_files._validate_optional_text(notes, "notes", max_len=_handoff_files.MAX_NOTES_CHARS)

    run_dir, run, owner_history = _store.load_handoff_source(state, run_id)
    acceptance, verified_receipts, receipts_sha256 = _handoff_receipts._verify_live_run_for_handoff(state, run, run_dir, owner_history)
    _handoff_payloads._require_compatible_kind(safe_kind, acceptance.owner_head_sha256, verified_receipts)
    report = {**acceptance.report, "all_reviews_approved": acceptance.all_reviews_approved,
              "review_verdicts": list(acceptance.verified_review_verdicts)}

    if safe_kind == "training-experiment":
        kind_payload = _handoff_payloads._build_training_experiment_payload(
            run, report, verified_receipts, cleaned_notes, receipts_sha256
        )
    else:
        kind_payload = _handoff_payloads._build_development_work_payload(run, report, verified_receipts, cleaned_notes, receipts_sha256)

    handoff_id = f"ho-{uuid.uuid4().hex[:12]}"
    body: dict[str, Any] = {
        "schema_version": 1,
        "kind": "autopilot-execution-handoff",
        "handoff_id": handoff_id,
        "handoff_kind": safe_kind,
        "execution_authorized": False,
        "created_at": now(),
        "project": run["project"],
        "run_id": run_id,
        "round": run["round"],
        "profile_name": run.get("profile_name"),
        "workflow": dict(run["workflow"]),
        "manifest_digest": run["manifest_digest"],
        "preview_sha256": run["preview_sha256"],
        "fencing_epoch": run["fencing_epoch"],
        "acceptance": {
            "verdict": "accepted",
            "source": acceptance.acceptance_source,
            "all_reviews_approved": bool(report.get("all_reviews_approved")),
            "review_verdicts": list(acceptance.verified_review_verdicts),
            "review_provenance": list(acceptance.verified_review_provenance),
            "acceptance_note": run.get("acceptance_note"),
            "finished_at": run.get("finished_at"),
            "report_sha256": canonical_sha256(acceptance.report),
            **({"host_checks": report["host_checks"]} if "host_checks" in report else {}),
        },
        "notes": cleaned_notes,
        "receipts_sha256": receipts_sha256,
        "leaf_receipts": verified_receipts,
        "payload": kind_payload,
        **_benchmark_handoff_fields(run),
        **_acceptance.incumbent_fields(run),
    }
    if acceptance.owner_head_sha256 is not None:
        body["owner_head_sha256"] = acceptance.owner_head_sha256
    handoff_sha256 = canonical_sha256(body)
    record = {**body, "handoff_sha256": handoff_sha256}
    assets.check_document_tree(record, "Autopilot handoff")
    encoded = canonical_json_bytes(record) + b"\n"
    if len(encoded) > _handoff_files.MAX_HANDOFF_BYTES:
        raise ValueError(f"Serialized Autopilot handoff exceeds {_handoff_files.MAX_HANDOFF_BYTES} byte limit")

    handoffs_dir = _handoff_files._handoffs_dir(state, run_id, create=True)
    if output_dir is not None:
        _handoff_files._ensure_output_dir(output_dir, handoffs_dir, create=False)
    stored_path = _handoff_files._handoff_path(state, run_id, handoff_id, create_dir=True)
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
    raw, _ = _handoff_files._read_verified_regular_file(path, max_bytes=_handoff_files.MAX_HANDOFF_BYTES, label=f"Autopilot handoff {expected_handoff_id}")
    try:
        record = parse_json(raw.decode("utf-8"), f"Autopilot handoff {expected_handoff_id}", finite=True, bounded=True)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise ValueError(f"Corrupted Autopilot handoff {expected_handoff_id}: {error}") from error
    if (
        not isinstance(record, dict)
        or not _handoff_files._is_exact_int(record.get("schema_version"))
        or record["schema_version"] != 1
        or record.get("kind") != "autopilot-execution-handoff"
        or record.get("run_id") != expected_run_id
        or record.get("handoff_id") != expected_handoff_id
        or record.get("handoff_kind") not in _handoff_files.HANDOFF_KINDS
        or not _handoff_files._is_exact_int(record.get("round")) or record["round"] < 1
        or not _handoff_files._is_exact_int(record.get("fencing_epoch")) or record["fencing_epoch"] < 1
        or not isinstance(record.get("created_at"), str)
        or not record["created_at"].strip()
    ):
        raise ValueError(f"Corrupted Autopilot handoff record: {expected_handoff_id}")
    _verify_nested_handoff_gates(record, expected_handoff_id)
    recorded_sha = _handoff_files._validate_sha256(record.get("handoff_sha256"), f"Handoff {expected_handoff_id} handoff_sha256")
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
    run_id = str(run["run_id"])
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
        or record.get("fencing_epoch") != run.get("fencing_epoch")
        or record.get("round") != run.get("round")
        or any(record.get(k) != v for k, v in _acceptance.incumbent_fields(run).items())
        or record.get("receipts_sha256") != verified_receipts_sha256
        or record.get("owner_head_sha256") != owner_head_sha256
    ):
        raise ValueError(f"Autopilot handoff {record['handoff_id']} does not match live completed run {run_id}")
    _handoff_payloads._require_compatible_kind(record["handoff_kind"], owner_head_sha256, record["leaf_receipts"])


def _acceptance_matches(record: dict, acceptance: _handoff_acceptance._VerifiedRunAcceptance) -> bool:
    recorded = record.get("acceptance")
    return (
        isinstance(recorded, dict)
        and recorded.get("verdict") == "accepted"
        and recorded.get("source") == acceptance.acceptance_source
        and _review_fields_match(record, acceptance)
        and canonical_json_bytes(recorded.get("review_provenance")) == canonical_json_bytes(list(acceptance.verified_review_provenance))
        and recorded.get("report_sha256") == canonical_sha256(acceptance.report)
        and canonical_json_bytes(recorded.get("host_checks")) == canonical_json_bytes(acceptance.report.get("host_checks"))
    )


def _review_fields_match(record: dict, acceptance: _handoff_acceptance._VerifiedRunAcceptance) -> bool:
    section = "scope" if record["handoff_kind"] == "development-work" else "proposed_candidate_summary"
    summary = record["payload"].get(section)
    expected = canonical_json_bytes(list(acceptance.verified_review_verdicts))
    return all(isinstance(row, dict) and row.get("all_reviews_approved") is acceptance.all_reviews_approved
               and canonical_json_bytes(row.get("review_verdicts")) == expected for row in (record["acceptance"], summary))


@assets.without_publication_recovery()
def inspect_handoff(state: State, run_id: str, handoff_id: str) -> dict[str, Any]:
    """Load and verify a stored Autopilot execution handoff bundle against its live run."""
    safe_hid = _handoff_files._validate_handoff_id(handoff_id)
    run_dir, run, owner_history = _store.load_handoff_source(state, run_id)
    path = _handoff_files._handoff_path(state, run_id, safe_hid, create_dir=False)
    if not path.exists() and not path.is_symlink():
        raise AutopilotNotFoundError(f"Unknown Autopilot handoff: {safe_hid}")
    record = _read_handoff_record(path, run_id, safe_hid)
    acceptance, _, verified_receipts_sha256 = _handoff_receipts._verify_live_run_for_handoff(state, run, run_dir, owner_history)
    _verify_handoff_matches_run(record, run, verified_receipts_sha256, acceptance.owner_head_sha256)
    if not _acceptance_matches(record, acceptance):
        raise ValueError(f"Autopilot handoff {safe_hid} contradicts verified acceptance; export a fresh handoff")
    return record


@assets.without_publication_recovery()
def list_handoffs(state: State, run_id: str) -> list[dict[str, Any]]:
    """List and integrity-verify all stored handoff bundles for one Autopilot run."""
    run_dir, run, owner_history = _store.load_handoff_source(state, run_id)
    directory = _handoff_files._handoffs_dir(state, run_id, create=False)
    if not directory.exists():
        return []
    entries: list[dict[str, Any]] = []
    verified = None
    for path in sorted(directory.iterdir()):
        if path.name.startswith(".") or path.name.startswith("evidence-") or path.suffix != ".json":
            continue
        handoff_id = _handoff_files._validate_handoff_id(path.stem)
        record = _read_handoff_record(path, run_id, handoff_id)
        if verified is None:
            verified = _handoff_receipts._verify_live_run_for_handoff(state, run, run_dir, owner_history)
        acceptance, _, verified_receipts_sha256 = verified
        _verify_handoff_matches_run(record, run, verified_receipts_sha256, acceptance.owner_head_sha256)
        # Keep the inventory discoverable without displaying a contradicted approval.
        matches = _acceptance_matches(record, acceptance)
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
                "acceptance_verified": matches,
                **_acceptance.summarize_review_outcome(run if matches else {}),
                "path": record["path"],
            }
        )
    entries.sort(key=lambda item: (item["created_at"], item["handoff_id"]), reverse=True)
    return entries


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
    cleaned_summary = _handoff_files._validate_optional_text(submission.summary, "summary", max_len=_handoff_files.MAX_SUMMARY_CHARS)
    validated_metrics = _handoff_files._validate_metrics(submission.metrics)

    project = state.project(str(handoff["project"]))
    project_repo = Path(str(project["repo"])).resolve(strict=True)
    file_records, context_files = _handoff_evidence._hash_evidence_files(submission.evidence_files, project_repo)

    evidence_id = uuid.uuid4().hex[:12]
    operator_attestation = {
        "correctness_passed": submission.correctness_passed,
        "verified_by_training_readback": False,
        "note": _handoff_evidence.OPERATOR_ATTESTATION_NOTE,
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
        "evidence_trust_level": _admission.EVIDENCE_TRUST_LEVEL_OPERATOR_ATTESTATION,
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
        "review_stage": _admission.REVIEW_STAGE_MEASURED_ADOPTION,
        "correctness_passed": submission.correctness_passed,
        "evidence_trust_level": _admission.EVIDENCE_TRUST_LEVEL_OPERATOR_ATTESTATION,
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
    assets.check_document_tree(persisted, "Autopilot evidence packet")
    encoded = canonical_json_bytes(persisted) + b"\n"
    if len(encoded) > _handoff_files.MAX_EVIDENCE_PACKET_BYTES:
        raise ValueError(f"Serialized evidence packet exceeds {_handoff_files.MAX_EVIDENCE_PACKET_BYTES} byte limit")

    handoffs_dir = _handoff_files._handoffs_dir(state, handoff["run_id"], create=False)
    packet_path = handoffs_dir / f"evidence-{evidence_id}.json"
    if packet_path.parent != handoffs_dir:
        raise ValueError("Invalid evidence packet path")
    with file_lock(handoffs_dir / ".handoffs.lock"):
        try:
            write_atomic_bytes(packet_path, encoded, mode=0o600, exclusive=True)
        except FileExistsError as error:
            raise ValueError(f"Refusing to overwrite existing evidence packet: {packet_path.name}") from error
    return {**persisted, "path": str(packet_path)}


def verify_evidence_packet(packet_path: Path) -> dict[str, Any]:
    """Independently verify an evidence packet and every referenced evidence file SHA-256."""
    resolved, record = _handoff_evidence._load_evidence_packet_json(packet_path)
    _handoff_evidence._validate_evidence_packet_header(record, resolved.name)
    digest_error = _handoff_evidence._evidence_digest_error(record)
    result = {
        "schema_version": 1, "kind": "autopilot-evidence-verification",
        "packet_path": str(resolved), "evidence_id": record["evidence_id"],
        "packet_digest_verified": digest_error is None, "file_count": len(record["evidence_files"]),
        "execution_authorized": False,
    }
    if digest_error is not None:
        return {**result, "verified": False, "status": "failed", "verified_files": 0,
                "files": [], "errors": [digest_error]}
    entries = _handoff_evidence._validate_evidence_bindings(record, resolved.name)
    file_results = [_handoff_evidence._verify_referenced_evidence_file(entry) for entry in entries]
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

    if not _handoff_files._is_exact_int(max_items) or max_items < 0:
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
        handoff_id = _handoff_files._validate_handoff_id(record.get("handoff_id", ""))
        metadata: dict[str, Any] = {
            "handoff_id": handoff_id,
            "kind": _handoff_files._validate_kind(record.get("handoff_kind", "")),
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
        timestamp = _handoff_files._validate_optional_text(record.get(time_key, ""), time_key, max_len=64)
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
        _handoff_files._reject_symlink_chain(directory, "handoff status directory")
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
