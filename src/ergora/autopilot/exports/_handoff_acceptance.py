"""Authenticate run acceptance, evidence trust and frozen manifest identity."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import ergora.definitions.workflows as workflow_definitions
from ergora.autopilot.attempts import _completion
from ergora.autopilot.coordination import _scheduler
from ergora.autopilot.exports import _handoff_files
from ergora.autopilot.inputs import _admission, _provenance
from ergora.autopilot.policy import profiles
from ergora.autopilot.settlement import _settlement
from ergora.autopilot.state import _projections, _rounds
from ergora.review import findings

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
    verified_review_provenance: tuple[dict[str, Any], ...] = ()

    @property
    def all_reviews_approved(self) -> bool:
        return findings.approved(self.verified_review_verdicts)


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
    recomputed_trust = _admission.evaluate_run_evidence_trust(run)
    if recomputed_trust is None:
        if any(key in report for key in (*_TRUST_REPORT_FIELDS, "evidence_trust")):
            raise ValueError(
                f"Autopilot run {safe_run_id} acceptance_report contains measured-adoption trust fields "
                "without matching run context"
            )
        _verify_admission_evidence_trust(run, None, safe_run_id)
        return None

    if (
        recomputed_trust.get("review_stage") == _admission.REVIEW_STAGE_MEASURED_ADOPTION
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


def handoff_approval(run: dict, safe_run_id: str) -> _completion.Approval:
    """Reject unsettled runs and bind the report before verifying its individual rows."""
    if not _handoff_files._is_exact_int(run.get("schema_version")) or run["schema_version"] != 1:
        raise ValueError(f"Autopilot run {safe_run_id} has unsupported schema_version")
    run_round = run.get("round")
    if not _handoff_files._is_exact_int(run_round) or run_round < 1:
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

    approval = _completion.approval_for_run(run, safe_run_id)
    _settlement.verify_settled_incumbent(run, approval.report)
    return approval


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
    coverage = _rounds.admission_coverage(run)
    if coverage.get("root_digest", manifest_root["digest"]) != manifest_root["digest"]:
        raise ValueError("Autopilot admission coverage contradicts frozen manifest root")
    return dict(manifest_root)


def _verify_manifest_on_disk(
    run_dir: Path, run: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    manifest_dir = profiles.ensure_safe_dir(run_dir / "manifest", create=False, label="Autopilot manifest")
    _handoff_files._reject_symlink_chain(manifest_dir, "Autopilot manifest", include_self=True)
    if not manifest_dir.exists():
        raise ValueError(f"Autopilot run {run['run_id']} is missing its frozen manifest directory")
    checked = workflow_definitions.inspect_manifest(manifest_dir, material=True, include_inventory=True)
    manifest_root = _extract_verified_manifest_root(checked, run)
    if checked.get("owner_run_id") != (run["run_id"] if "owner_clock" in run else None):
        raise ValueError(f"Autopilot run {run['run_id']} differs from its original owner manifest")
    extracted_leaves = _provenance.active_manifest_leaves(run, _scheduler.extract_leaves(checked["composition"]))
    _admission.verify_manifest_roles(checked["composition"], run, extracted_leaves)
    _projections.validate_manifest_projections(
        {**run, "leaves": extracted_leaves}, checked["composition"], manifest_root,
    )
    if "owner_clock" in run:
        return {leaf["path"]: leaf for leaf in extracted_leaves}, manifest_root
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
    return {path: item for path, item in manifest_agents.items() if path in flat_deps}, manifest_root
