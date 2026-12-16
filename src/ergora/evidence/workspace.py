"""Workspace capture integrity shared by trial and lesson consumers."""


def capture_complete(receipt: dict) -> bool:
    return not any(receipt.get(key) for key in (
        "evidence_discovery_incomplete", "evidence_read_failures", "evidence_collection_limit_reached", "evidence_omitted_files",
        "truncated_evidence_files", "diff_truncated", "workspace_repo_view_skipped",
    ))
