"""Immutable archives of completed and partially revised Autopilot rounds."""

from __future__ import annotations

import hashlib
import os
import re
from contextlib import suppress
from graphlib import TopologicalSorter
from pathlib import Path
from typing import Any

from ergora.autopilot._types import MAX_RUN_STATE_BYTES
from ergora.identity import canonical_json_bytes, canonical_sha256
from ergora.storage.assets import (
    check_document_tree,
    decode_record,
    fsync_directory,
    pinned_directory,
    read_regular_bytes,
    write_atomic_bytes,
    write_exclusive_bytes_at,
)


def admission_coverage(run: dict) -> dict:
    """Read the admitted coverage before classifying a frozen run."""
    admission = run.get("admission")
    if admission is not None and not isinstance(admission, dict):
        raise ValueError("Autopilot admission must be an object")
    coverage = admission.get("coverage") if admission is not None else None
    if coverage is not None and not isinstance(coverage, dict):
        raise ValueError("Autopilot admission coverage must be an object")
    return coverage or {}


def is_optimization_loop(run: dict) -> bool:
    """Only the admitted three-role loop settles a working incumbent."""
    return (
        admission_coverage(run).get("kind") == "optimization-loop"
        and [leaf["path"] for leaf in run.get("leaves", ())] == ["root/plan", "root/execute", "root/review"]
    )


def incumbent_at(run: dict, number: int) -> tuple[str | None, int | None]:
    """Reconstruct the opening commit and its capture round, including explicit rollbacks."""
    head = run["initial_context"].get("workspace_baseline_head")
    source = None
    rollbacks = {item["new_round"]: item for item in run.get("rollback_history", ())}
    for entry in run.get("round_history", ()):
        if entry["round"] >= number:
            break
        if settlement := entry.get("settlement"):
            writer = entry["node_states"]["root/execute"]
            receipt = writer["workspace_receipt"]
            if (settlement["comparator_commit"] != head or receipt["round_start_head"] != head
                    or settlement["measured_candidate"] != receipt["round_end_head"]
                    or settlement["artifact_sha256"] != writer["workspace_artifact"]["sha256"]
                    or settlement["review_sha256"] != entry["node_states"]["root/review"]["output_sha256"]):
                raise ValueError("Experiment history differs from the verified trial")
            if settlement["candidate_disposition"] == "advance_incumbent":
                head, source = settlement["measured_candidate"], entry["round"]
            if settlement["working_incumbent_head"] != head:
                raise ValueError("Experiment history differs from the settled incumbent")
        if rollback := rollbacks.get(entry["round"] + 1):
            head, source = rollback["target_head"], rollback["to_round"]
    return head, source


def _measured_discard(entry: dict, head: str, number: int) -> bool:
    trial = entry.get("settlement") or {}
    if (entry.get("partial") or trial.get("round") != number or trial.get("candidate_disposition") != "discard_to_incumbent"
            or trial.get("working_incumbent_head") != head or trial.get("comparator_commit") != head
            or trial.get("downgrade_reason") or trial.get("evidence_incomplete")):
        return False
    delta = trial.get("measured_delta_summary")
    if not isinstance(delta, str) or not delta.strip() or re.search(
        r"\b(?:confounded|incomplete|unverified|inconclusive)\b|missing evidence", delta, re.IGNORECASE,
    ):
        return False
    nodes = entry.get("node_states") or {}
    writer = nodes.get("root/execute") or {}
    receipt = writer.get("workspace_receipt") or {}
    return bool(receipt and receipt.get("round_end_head") == trial.get("measured_candidate")
                and receipt.get("round_start_head") == head and trial.get("review_sha256")
                and trial["review_sha256"] == (nodes.get("root/review") or {}).get("output_sha256")
                and trial.get("artifact_sha256") and trial["artifact_sha256"] == (writer.get("workspace_artifact") or {}).get("sha256")
                and not any(receipt.get(key) for key in (
                    "evidence_discovery_incomplete", "evidence_read_failures", "evidence_collection_limit_reached", "evidence_omitted_files",
                    "truncated_evidence_files", "diff_truncated", "workspace_repo_view_skipped",
                )))


def stagnation_advisory(run: dict) -> dict | None:
    """Count only consecutive verified discards against the same incumbent."""
    head = run.get("working_incumbent_head")
    if not head:
        return None
    count = 0
    restart = max((item["new_round"] for item in run.get("rollback_history", ())), default=1)
    for entry in (run, *reversed(run.get("round_history", ()))):
        if run["round"] - count < restart:
            break
        if not _measured_discard(entry, head, run["round"] - count):
            break
        count += 1
    if count < 2:
        return None
    return {"triggered": True, "consecutive_non_advancing": count,
            "reasons": ["consecutive_measured_discards", "working_incumbent_unchanged"],
            "working_incumbent_head": head, "recommended_action": "consider_training_optimization_fork"}


def experiment_ledger(run: dict, number: int, contract: dict) -> dict:
    head, _ = incumbent_at(run, number)
    ledger: dict[str, Any] = {
        "contract": contract, "working_incumbent_head": head, "trajectory": [], "falsified_constraints": [],
    }
    for entry in run.get("round_history", ()):
        if entry["round"] >= number:
            break
        trial = entry.get("settlement")
        if not trial:
            continue
        ledger["trajectory"].append({k: trial[k] for k in (
            "round", "candidate_disposition", "measured_candidate", "comparator_commit", "measured_delta_summary",
        )})
        if "downgrade_reason" in trial:
            ledger["trajectory"][-1].update(
                requested_disposition=trial["requested_disposition"], downgrade_reason=trial["downgrade_reason"],
            )
        if trial["falsified_constraints"]:
            ledger["falsified_constraints"].append({k: trial[k] for k in (
                "round", "review_sha256", "artifact_sha256", "falsified_constraints",
            )})
        writer = entry["node_states"]["root/execute"]
        ledger["prior_trial"] = {
            "uri": writer["workspace_artifact"]["uri"], "sha256": trial["artifact_sha256"],
            "evidence_files": [f["path"] for f in writer["workspace_receipt"]["captured_evidence_files"]],
            "verdict": trial["verdict"], "review_summary": trial["review_summary"],
            "candidate_disposition": trial["candidate_disposition"],
            "advisory_observations": trial["advisory_observations"],
        }
    window = (run.get("admission") or {}).get("ledger_window")
    if window and len(ledger["trajectory"]) > window:
        for key in ("trajectory", "falsified_constraints"):
            archived = ledger[key][:-window]
            if archived:
                ledger["archived_" + key] = {"count": len(archived), "sha256": canonical_sha256(archived)}
                ledger[key] = ledger[key][-window:]
    return ledger


class RoundHistoryError(ValueError):
    """The committed history cannot be recovered from its original archives."""


def revision_leaves(leaves: dict[str, dict], start: str) -> set[str]:
    if start not in leaves:
        raise ValueError(f"revise_from must select an admitted leaf: {start!r}")
    deps = {path: leaf["depends_on"] for path, leaf in leaves.items()}
    reset = {start}
    for path in TopologicalSorter(deps).static_order():
        if reset.intersection(deps[path]):
            reset.add(path)
    return reset


def _blob_relpath(number: Any, digest: Any) -> str:
    if type(number) is not int or number < 1 or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("Invalid Autopilot round blob identity")
    return f"rounds/round-{number:04d}-{digest[:12]}.json"


def _reference(entry: dict, digest: str) -> dict:
    partial = entry.get("partial", False)
    if type(partial) is not bool or not isinstance(entry.get("node_states"), dict):
        raise ValueError("Invalid Autopilot round blob payload")
    return {
        "schema_version": 1, "storage": "round_blob", "round": entry.get("round"), "partial": partial,
        "completed_at": entry.get("completed_at"), "blob_relpath": _blob_relpath(entry.get("round"), digest),
        "blob_sha256": digest, **{k: entry[k] for k in ("benchmark_sha256", "artifact_handles") if k in entry},
    }


def load_round_history_entry(directory: Path, entry: dict) -> dict:
    """Read a canonical digest-bound archive, or return the original inline entry."""
    if not isinstance(entry, dict):
        raise ValueError("Invalid Autopilot round history entry")
    if entry.get("storage") != "round_blob":
        if "blob_relpath" in entry or "blob_sha256" in entry or not isinstance(entry.get("node_states"), dict):
            raise ValueError("Invalid Autopilot round blob discriminator")
        return entry
    digest = entry.get("blob_sha256")
    relative = _blob_relpath(entry.get("round"), digest)
    if relative != entry.get("blob_relpath"):
        raise ValueError("Invalid Autopilot round blob path")
    try:
        raw = read_regular_bytes(directory / relative, max_bytes=MAX_RUN_STATE_BYTES, reject_symlink_ancestors=True)
    except OSError as error:
        raise ValueError(f"Cannot read Autopilot round blob: {relative}") from error
    actual = hashlib.sha256(raw).hexdigest()
    if actual != digest:
        raise ValueError("Autopilot round blob digest mismatch")
    snapshot = decode_record(raw)
    check_document_tree(snapshot, "Autopilot round blob")
    if canonical_sha256(snapshot) != digest or canonical_json_bytes(_reference(snapshot, actual)) != canonical_json_bytes(entry):
        raise ValueError("Autopilot round blob differs from its canonical identity or metadata")
    return snapshot


def resolve_round_history(directory: Path, run: dict) -> dict:
    """Expand verified entries for execution without changing the committed state identity."""
    entries = run.get("round_history", [])
    if not isinstance(entries, list):
        raise RoundHistoryError("Invalid Autopilot round history")
    if not entries:
        return run
    history = []
    try:
        for number, entry in enumerate(entries, 1):
            snapshot = load_round_history_entry(directory, entry)
            if snapshot is not entry and snapshot["round"] != number:
                raise ValueError("Autopilot round blob reference is out of order")
            history.append(snapshot)
    except (ValueError, RecursionError) as error:
        raise RoundHistoryError(str(error)) from error
    return {**run, "round_history": history}


def _publish_blob(path: Path, raw: bytes, directory_fd: int | None) -> None:
    try:
        existing = read_regular_bytes(path, max_bytes=len(raw), reject_symlink_ancestors=True)
    except FileNotFoundError:
        try:
            if directory_fd is None:
                write_atomic_bytes(path, raw, mode=0o600, exclusive=True)
            else:
                write_exclusive_bytes_at(directory_fd, path.name, raw)
            return
        except FileExistsError:
            existing = read_regular_bytes(path, max_bytes=len(raw), reject_symlink_ancestors=True)
    if existing != raw:
        raise ValueError("Existing Autopilot round blob differs from its immutable bytes")


def _store_entry(directory: Path, descriptor: int | None, number: int, entry: dict) -> dict:
    if entry.get("round") != number:
        raise ValueError("Autopilot archived rounds must be in order")
    check_document_tree(entry, "Autopilot round blob")
    raw = canonical_json_bytes(entry)
    if len(raw) > MAX_RUN_STATE_BYTES:
        raise ValueError("Autopilot round blob exceeds the single-round state limit")
    ref = _reference(entry, hashlib.sha256(raw).hexdigest())
    _publish_blob(directory / ref["blob_relpath"], raw, descriptor)
    return ref


def compact_round_history(directory: Path, run: dict) -> dict:
    """Publish all archives before their ordered references can enter a recovery projection."""
    if not run.get("round_history"):
        return run
    rounds = directory / "rounds"
    with pinned_directory(directory) as parent:
        with suppress(FileExistsError):
            os.mkdir(rounds if parent is None else rounds.name, 0o700, dir_fd=parent)
        with pinned_directory(rounds) as descriptor:
            references = [_store_entry(directory, descriptor, number, entry)
                          for number, entry in enumerate(run["round_history"], 1)]
            # A retry may find entries whose previous directory sync failed.
            fsync_directory(rounds, nofollow_ancestors=True)
        fsync_directory(directory, nofollow_ancestors=True)
    return {**run, "round_history": references}
