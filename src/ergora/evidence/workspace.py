"""Workspace capture integrity shared by trial and lesson consumers."""


def capture_complete(receipt: dict) -> bool:
    # Bounded diagnostic previews are independent of required promotion proof.
    # An unexplained truncation or a clipped required observation still fails closed.
    diagnostics = sum(1 for row in receipt.get("captured_evidence_files", ())
                      if row.get("clipped") is True and row.get("provenance") in ("writer_submission", "writer_commentary"))
    if receipt.get("truncated_evidence_files", 0) != diagnostics:
        return False
    return not any(receipt.get(key) for key in (
        "evidence_discovery_incomplete", "evidence_read_failures", "evidence_collection_limit_reached", "evidence_omitted_files",
        "clipped_required", "missing_required", "diff_truncated", "workspace_repo_view_skipped",
    ))


def evidence_exclusion(payload: dict) -> dict:
    """Keep explicit aborts distinct from measured regressions, regardless of the accompanying prose."""
    if payload.get("outcome_reason") in ("local_preflight_aborted", "infra_env_abort"):
        return {"outcome_reason": payload["outcome_reason"], "evidence_incomplete": True}
    if (payload.get("outcome_reason") or payload.get("confounded") or payload.get("incomplete") or payload.get("evidence_incomplete")
            or payload.get("evidence_complete") is False
            or payload.get("evidence_status") in ("incomplete", "confounded", "unverified")):
        return {"evidence_incomplete": True}
    return {}
