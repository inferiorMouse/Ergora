"""Bind trial roles and replay immutable Autopilot round archives."""

from __future__ import annotations

import hashlib
import os
import re
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from ergora.autopilot._types import MAX_RUN_STATE_BYTES
from ergora.definitions import graph_contracts
from ergora.evidence.workspace import capture_complete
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


def blind_paths(run: dict) -> frozenset[str]:
    """Honor both frozen preset locks and full or short projection keys."""
    admission = run.get("admission") or {}
    inputs = (run.get("config") or {}).get("inputs") or run.get("initial_context") or {}
    declared = (inputs.get("extra") or {}).get("leaf_projections") or {}
    paths = set()
    for modes in (admission.get("preset_leaf_projections", {}), declared):
        if not isinstance(modes, dict):
            raise ValueError("leaf_projections must be a mapping")
        for key, value in modes.items():
            if not isinstance(key, str):
                raise ValueError("Invalid leaf_projections key")
            mode = value.get("mode") if isinstance(value, dict) else value
            if mode == "blind_problem_brief":
                paths.add(key if key.startswith("root/") else f"root/{key}")
    return frozenset(paths)


def trial_slots(run: dict) -> graph_contracts.TrialRoles | None:
    leaves = run.get("leaves", ())
    admission = run.get("admission") or {}
    kind = admission_coverage(run).get("kind", admission.get("runtime_kind"))
    # Older admissions inferred only three-leaf trials. Never grant new ledger access on replay.
    if admission and "trial_roles" not in admission and kind != "optimization-loop" and (kind or len(leaves) != 3):
        return None
    return graph_contracts.resolve_trial_roles(
        leaves, declared=admission.get("trial_roles"), blind_paths=blind_paths(run),
    )


def incumbent_at(run: dict, number: int, slots: graph_contracts.TrialRoles) -> tuple[str | None, int | None]:
    """Reconstruct the opening commit and its capture round, including explicit rollbacks."""
    head = run["initial_context"].get("workspace_baseline_head")
    source = None
    rollbacks = {item["new_round"]: item for item in run.get("rollback_history", ())}
    for entry in run.get("round_history", ()):
        if entry["round"] >= number:
            break
        if settlement := entry.get("settlement"):
            writer = entry["node_states"][slots.writer]
            receipt = writer["workspace_receipt"]
            if (settlement["comparator_commit"] != head or receipt["round_start_head"] != head
                    or settlement["measured_candidate"] != receipt["round_end_head"]
                    or settlement["artifact_sha256"] != writer["workspace_artifact"]["sha256"]
                    or settlement["review_sha256"] != entry["node_states"][slots.reviewer]["output_sha256"]):
                raise ValueError("Experiment history differs from the verified trial")
            if settlement["candidate_disposition"] == "advance_incumbent":
                head, source = settlement["measured_candidate"], entry["round"]
            if settlement["working_incumbent_head"] != head:
                raise ValueError("Experiment history differs from the settled incumbent")
        if rollback := rollbacks.get(entry["round"] + 1):
            head, source = rollback["target_head"], rollback["to_round"]
    return head, source


def _measured_non_advancing(entry: dict, head: str, number: int, slots: graph_contracts.TrialRoles) -> bool:
    trial = entry.get("settlement") or {}
    disposition = trial.get("candidate_disposition")
    non_advancing = (
        disposition == "discard_to_incumbent"
        or (disposition == "diagnostic_only" and bool(trial.get("falsified_constraints")))
    )
    if (entry.get("partial") or trial.get("round") != number or not non_advancing
            or trial.get("working_incumbent_head") != head or trial.get("comparator_commit") != head
            or trial.get("downgrade_reason") or trial.get("evidence_incomplete")):
        return False
    delta = trial.get("measured_delta_summary")
    if not isinstance(delta, str) or not delta.strip():
        return False
    nodes = entry.get("node_states") or {}
    writer = nodes.get(slots.writer) or {}
    receipt = writer.get("workspace_receipt") or {}
    return bool(receipt and receipt.get("round_end_head") == trial.get("measured_candidate")
                and receipt.get("round_start_head") == head and trial.get("review_sha256")
                and trial["review_sha256"] == (nodes.get(slots.reviewer) or {}).get("output_sha256")
                and trial.get("artifact_sha256") and trial["artifact_sha256"] == (writer.get("workspace_artifact") or {}).get("sha256")
                and capture_complete(receipt))


def stagnation_advisory(run: dict) -> dict | None:
    """Count consecutive verified non-advancing trials (discards or falsified diagnostics) against the same incumbent."""
    head = run.get("working_incumbent_head")
    if not head or not (slots := trial_slots(run)):
        return None
    count = 0
    restart = max((item["new_round"] for item in run.get("rollback_history", ())), default=1)
    for entry in (run, *reversed(run.get("round_history", ()))):
        number = run["round"] - count
        if number < restart or not _measured_non_advancing(entry, head, number, slots):
            break
        count += 1
    if count < 2:
        return None
    return {"triggered": True, "consecutive_non_advancing": count,
            "reasons": ["consecutive_non_advancing_trials", "working_incumbent_unchanged"],
            "working_incumbent_head": head, "recommended_action": "consider_training_optimization_fork"}


def experiment_ledger(run: dict, number: int, contract: dict) -> dict:
    if not (slots := trial_slots(run)):
        raise ValueError("Experiment ledger requires a planning chain")
    head, _ = incumbent_at(run, number, slots)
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
        writer = entry["node_states"][slots.writer]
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


def _blob_name(number: Any, digest: Any) -> str:
    if type(number) is not int or number < 1 or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("Invalid Autopilot round blob identity")
    return f"round-{number:04d}-{digest[:12]}.json"


def _blob_relpath(number: Any, digest: Any) -> str:
    return f"rounds/{_blob_name(number, digest)}"


def _review_blob_relpath(number: int, digest: str) -> str:
    return f"review-rounds/{_blob_name(number, digest)}"


def _review_reference(number: int, digest: str) -> dict:
    return {
        "schema_version": 1, "storage": "review_round_blob", "round": number,
        "blob_relpath": _review_blob_relpath(number, digest), "blob_sha256": digest,
    }


def _check_review_round(entry: dict) -> None:
    if not isinstance(entry, dict) or "storage" in entry or not isinstance(entry.get("reviews"), list):
        raise ValueError("Invalid Autopilot review round blob payload")


def _review_lists(run: dict, *, loading: bool) -> tuple[list, list]:
    def entries(container, key):
        if not isinstance(container, dict) or key not in container:
            return []
        value = container[key]
        if loading and value is None:
            return []
        if not isinstance(value, list):
            raise ValueError(f"Invalid Autopilot review round list: {key}")
        return value

    report = run.get("acceptance_report")
    ledger = report.get("review_ledger") if isinstance(report, dict) else None
    return entries(run.get("initial_context"), "prior_review"), entries(ledger, "rounds")


def _with_reviews(run: dict, prior: list, settled: list) -> dict:
    if prior:
        run = {**run, "initial_context": {**run["initial_context"], "prior_review": prior}}
    if settled:
        report = run["acceptance_report"]
        ledger = {**report["review_ledger"], "rounds": settled}
        run = {**run, "acceptance_report": {**report, "review_ledger": ledger}}
    return run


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
    """Read a canonical digest-bound archive."""
    if not isinstance(entry, dict):
        raise ValueError("Invalid Autopilot round history entry")
    if entry.get("storage") != "round_blob":
        raise ValueError("Invalid Autopilot round blob discriminator")
    digest = entry.get("blob_sha256", "")
    relative = _blob_relpath(entry.get("round"), digest)
    if relative != entry.get("blob_relpath"):
        raise ValueError("Invalid Autopilot round blob path")
    snapshot = _read_blob(directory, relative, digest, "Autopilot round blob")
    if canonical_json_bytes(_reference(snapshot, digest)) != canonical_json_bytes(entry):
        raise ValueError("Autopilot round blob differs from its canonical metadata")
    return snapshot


def _read_blob(directory: Path, relative: str, digest: str, label: str) -> dict:
    try:
        raw = read_regular_bytes(directory / relative, max_bytes=MAX_RUN_STATE_BYTES, reject_symlink_ancestors=True)
    except OSError as error:
        raise ValueError(f"Cannot read {label}: {relative}") from error
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError(f"{label} digest mismatch")
    snapshot = decode_record(raw)
    check_document_tree(snapshot, label)
    if canonical_sha256(snapshot) != digest:
        raise ValueError(f"{label} differs from its canonical identity")
    return snapshot


def _load_review(directory: Path, number: int, entry: dict) -> dict:
    if not isinstance(entry, dict) or entry.get("storage") != "review_round_blob":
        raise ValueError("Invalid Autopilot review round blob discriminator")
    digest = entry.get("blob_sha256", "")
    expected = _review_reference(number, digest)
    if canonical_json_bytes(expected) != canonical_json_bytes(entry):
        raise ValueError("Invalid Autopilot review round blob reference")
    snapshot = _read_blob(directory, expected["blob_relpath"], digest, "Autopilot review round blob")
    _check_review_round(snapshot)
    return snapshot


def resolve_round_history(directory: Path, run: dict) -> dict:
    """Expand verified entries for execution without changing the committed state identity."""
    entries = run.get("round_history", [])
    if not isinstance(entries, list):
        raise RoundHistoryError("Invalid Autopilot round history")
    history = []
    try:
        for number, entry in enumerate(entries, 1):
            snapshot = load_round_history_entry(directory, entry)
            if snapshot["round"] != number:
                raise ValueError("Autopilot round blob reference is out of order")
            history.append(snapshot)
        if history:
            run = {**run, "round_history": history}
        prior, settled = _review_lists(run, loading=True)
        return _with_reviews(
            run, [_load_review(directory, i, entry) for i, entry in enumerate(prior, 1)],
            [_load_review(directory, i, entry) for i, entry in enumerate(settled, 1)],
        )
    except (ValueError, RecursionError) as error:
        raise RoundHistoryError(str(error)) from error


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


def _blob_bytes(entry: dict, label: str) -> bytes:
    check_document_tree(entry, label)
    raw = canonical_json_bytes(entry)
    if len(raw) > MAX_RUN_STATE_BYTES:
        raise ValueError(f"{label} exceeds the single-round state limit")
    return raw


def _store_entry(directory: Path, descriptor: int | None, number: int, entry: dict) -> dict:
    if entry.get("round") != number:
        raise ValueError("Autopilot archived rounds must be in order")
    raw = _blob_bytes(entry, "Autopilot round blob")
    ref = _reference(entry, hashlib.sha256(raw).hexdigest())
    _publish_blob(directory / ref["blob_relpath"], raw, descriptor)
    return ref


def _store_reviews(directory: Path, descriptor: int | None, entries: list) -> list:
    references = []
    for number, entry in enumerate(entries, 1):
        _check_review_round(entry)
        raw = _blob_bytes(entry, "Autopilot review round blob")
        ref = _review_reference(number, hashlib.sha256(raw).hexdigest())
        _publish_blob(directory / ref["blob_relpath"], raw, descriptor)
        references.append(ref)
    return references


@contextmanager
def _archive_directory(directory: Path, name: str):
    rounds = directory / name
    with pinned_directory(directory) as parent:
        with suppress(FileExistsError):
            os.mkdir(rounds if parent is None else rounds.name, 0o700, dir_fd=parent)
        with pinned_directory(rounds) as descriptor:
            yield descriptor
            # A retry may find entries whose previous directory sync failed.
            fsync_directory(rounds, nofollow_ancestors=True)
        fsync_directory(directory, nofollow_ancestors=True)


def compact_round_history(directory: Path, run: dict) -> dict:
    """Publish all archives before their ordered references can enter a recovery projection."""
    prior, settled = _review_lists(run, loading=False)
    if run.get("round_history"):
        with _archive_directory(directory, "rounds") as descriptor:
            references = [_store_entry(directory, descriptor, number, entry)
                          for number, entry in enumerate(run["round_history"], 1)]
        run = {**run, "round_history": references}
    if prior or settled:
        with _archive_directory(directory, "review-rounds") as descriptor:
            run = _with_reviews(run, _store_reviews(directory, descriptor, prior),
                                _store_reviews(directory, descriptor, settled))
    return run


def iter_completed_round_leaves(run: dict[str, Any], leaves: list[dict[str, Any]]):
    for history in (*run.get("round_history", []), run):
        view = {**run, **history}
        for leaf in leaves:
            path = leaf["path"]
            node = view["node_states"][path]
            attempt = node["last_run_id"]
            if history is not run and history.get("partial") and not attempt and node.get("status") == "pending":
                continue
            yield view, leaf, path, node, attempt
