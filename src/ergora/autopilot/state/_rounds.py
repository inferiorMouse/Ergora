"""Bind trial roles and replay immutable Autopilot round archives."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable, Sequence
from contextlib import contextmanager, suppress
from functools import partial
from pathlib import Path
from typing import Any, NamedTuple

from ergora.autopilot.policy import benchmark
from ergora.autopilot.policy._types import MAX_RUN_STATE_BYTES
from ergora.autopilot.state import _records
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.receipts import acceptance as ws_acceptance
from ergora.definitions import graph_contracts
from ergora.evidence.workspace import capture_complete, evidence_exclusion
from ergora.identity import canonical_json_bytes, canonical_sha256
from ergora.review import findings, tiering
from ergora.storage.assets import (
    check_document_tree,
    decode_record,
    fsync_directory,
    pinned_directory,
    read_regular_bytes,
    write_atomic_bytes,
    write_exclusive_bytes_at,
)


def specialist_paths(leaves: Sequence[dict]) -> list[str]:
    return [leaf["path"] for leaf in leaves if leaf["path"] != tiering.TRIAGE_LEAF]


def triage_binding(run: dict) -> dict:
    """The frozen work the operator can release without buying another round."""
    budget = run["config"]["budget"]
    return {
        "packet_sha256": run["initial_context"]["review_packet"]["packet_sha256"],
        "round": run["round"],
        "triage_attempt_id": run["node_states"][tiering.TRIAGE_LEAF]["last_run_id"],
        "skipped_leaves": specialist_paths(run["leaves"]),
        "remaining_budget": {
            "wall_seconds": max(0.0, budget["wall_seconds"] - run["execution_elapsed_seconds"]),
            "rounds_after_current": budget["max_rounds"] - run["round"],
        },
    }


def triage_ready(run: dict) -> bool:
    if not findings.triaged(run.get("workflow", {})):
        return False
    states = run["node_states"]
    if any(entry.get("action") == "continue_specialists" and entry.get("round") == run["round"]
           and entry.get("decision_card", {}).get("triage_attempt_id") == states[tiering.TRIAGE_LEAF]["last_run_id"]
           for entry in run.get("decision_history", ())):
        return False
    history = run["round_history"]
    previous = history[-1]["node_states"] if history else {}
    return (states[tiering.TRIAGE_LEAF]["status"] == "completed"
            and states[tiering.TRIAGE_LEAF]["completed_round"] == run["round"]
            and all(states[path]["status"] == "pending" and states[path]["last_run_id"] is None
                    and states[path]["attempts"] == previous.get(path, {}).get("attempts", 0)
                    for path in tiering.FULL_LEAVES))


def has_triage_exclusion(report: dict) -> bool:
    return "triage_short_circuited" in report or "skipped_by_triage" in report


def report_leaves(run: dict, leaves: list[dict], *, report: dict | None = None) -> list[dict]:
    """Validate the only permitted partial settlement against the admitted graph and attempt history."""
    if report is None:
        report = run.get("acceptance_report") or {}
    if not has_triage_exclusion(report):
        return leaves
    skipped = specialist_paths(leaves)
    executed = [leaf for leaf in leaves if leaf["path"] == tiering.TRIAGE_LEAF]
    if (report.get("triage_short_circuited") is not True or report.get("skipped_by_triage") != skipped
            or set(skipped) != tiering.FULL_LEAVES or len(executed) != 1 or not triage_ready(run)):
        raise ValueError("Invalid triage exclusions in review report")
    return executed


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


def _capture_exclusion(receipt: dict) -> dict:
    check = receipt.get("acceptance_check") or {}
    exclusion = {**evidence_exclusion(receipt), **evidence_exclusion(check)}
    if check.get("passed") is False:
        exclusion["evidence_incomplete"] = True
    return exclusion


def trial_exclusion(writer: dict, review: dict, receipt: dict) -> dict:
    """Keep exclusions from any participant, including the sealed host check."""
    return {**evidence_exclusion(writer), **evidence_exclusion(review),
            **evidence_exclusion(review.get("trial") or {}), **_capture_exclusion(receipt)}


def advancement_measurement(run: dict, receipt: dict, trial: dict, reviewer: dict) -> str | None:
    """Use the pinned verifier when admitted, otherwise the independent review's measured pair."""
    candidate, comparator = receipt.get("round_end_head"), receipt.get("round_start_head")
    if (not candidate or not comparator or candidate == comparator
            or receipt.get("git_observations_ok") is not True or not ws_identity.verified_clean(receipt)
            or not capture_complete(receipt) or _capture_exclusion(receipt) or evidence_exclusion(trial)
            or trial.get("candidate_disposition") != "advance_incumbent"
            or trial.get("measured_candidate") != candidate or trial.get("comparator_commit") != comparator
            or (receipt.get("workspace_repo_view") or {}).get("commit") != candidate):
        return None
    command = run.get("admission", {}).get("acceptance_command")
    if command is not None:
        try:
            if not ws_acceptance.producer_acceptance_passed(receipt, command, "Trial writer"):
                return None
        except (KeyError, ValueError):
            return None
        if "verifier_sha256" in command:
            check = receipt["acceptance_check"]
            verifier, digest = command["verifier_sha256"], check.get("stdout_sha256")
            if (not isinstance(verifier, str) or not re.fullmatch("[0-9a-f]{64}", verifier)
                    or check.get("measured_gain") is not True or check.get("stdout_truncated") is not False
                    or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)):
                return None
            return digest
    elif receipt.get("acceptance_check") is not None or run.get("config", {}).get("acceptance_command") is not None:
        return None
    measurement = trial.get("measurement")
    if (isinstance(measurement, dict) and benchmark.measured_workspace_gain(measurement, candidate, comparator)
            and benchmark.review_measurement_sha256(trial) == reviewer.get("trial_measurement_sha256")):
        return reviewer["trial_measurement_sha256"]
    return None


def verified_advance(run: dict, settlement: dict, receipt: dict, reviewer: dict, trial: dict | None = None) -> bool:
    """Recheck the pair against the original reviewer or verifier digest, including archived rounds."""
    measurement = advancement_measurement(run, receipt, settlement if trial is None else trial, reviewer)
    return (measurement is not None and not evidence_exclusion(settlement)
            and settlement.get("candidate_disposition") == "advance_incumbent"
            and settlement.get("working_incumbent_head") == receipt["round_end_head"]
            and settlement.get("working_incumbent_view") == receipt["workspace_repo_view"]
            and settlement.get("artifact_sha256") == receipt.get("artifact_sha256")
            and settlement.get("measurement_sha256") == measurement
            and (("verifier_sha256" in (receipt.get("acceptance_check") or {}))
                 or benchmark.review_measurement_sha256(settlement) == measurement)
            and settlement.get("measured_candidate") == receipt["round_end_head"]
            and settlement.get("comparator_commit") == receipt["round_start_head"])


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
            if any(settlement.get(k) != v for k, v in _capture_exclusion(receipt).items()):
                raise ValueError("Experiment history lost an exclusion from the sealed workspace")
            if settlement["candidate_disposition"] == "advance_incumbent":
                if not verified_advance(run, settlement, receipt, entry["node_states"][slots.reviewer]):
                    raise ValueError("Experiment history lacks a verified measurement for advancement")
                head, source = settlement["measured_candidate"], entry["round"]
            if settlement["working_incumbent_head"] != head:
                raise ValueError("Experiment history differs from the settled incumbent")
        if rollback := rollbacks.get(entry["round"] + 1):
            head, source = rollback["target_head"], rollback["to_round"]
    return head, source


def _non_advancing_trial(entry: dict, head: str, number: int, slots: graph_contracts.TrialRoles) -> bool:
    trial = entry.get("settlement") or {}
    disposition = trial.get("candidate_disposition")
    non_advancing = (
        disposition == "discard_to_incumbent"
        or (disposition == "diagnostic_only" and bool(trial.get("falsified_constraints")))
    )
    if (entry.get("partial") or trial.get("round") != number or not non_advancing
            or trial.get("working_incumbent_head") != head or trial.get("comparator_commit") != head
            or trial.get("downgrade_reason") or evidence_exclusion(trial)):
        return False
    nodes = entry.get("node_states") or {}
    writer = nodes.get(slots.writer) or {}
    receipt = writer.get("workspace_receipt") or {}
    return bool(receipt and receipt.get("round_end_head") == trial.get("measured_candidate")
                and receipt.get("round_start_head") == head and trial.get("review_sha256")
                and trial["review_sha256"] == (nodes.get(slots.reviewer) or {}).get("output_sha256")
                and trial.get("artifact_sha256") and trial["artifact_sha256"] == (writer.get("workspace_artifact") or {}).get("sha256")
                and capture_complete(receipt) and not _capture_exclusion(receipt))


def stagnation_advisory(run: dict) -> dict | None:
    """Count settled non-advancing trials. This advisory never certifies a measured gain."""
    head = run.get("working_incumbent_head")
    if not head or not (slots := trial_slots(run)):
        return None
    count = 0
    restart = max((item["new_round"] for item in run.get("rollback_history", ())), default=1)
    for entry in (run, *reversed(run.get("round_history", ()))):
        number = run["round"] - count
        if number < restart or not _non_advancing_trial(entry, head, number, slots):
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
            "outcome_reason", "evidence_incomplete", "measurement_sha256",
        ) if k in trial})
        if "downgrade_reason" in trial:
            ledger["trajectory"][-1].update(
                requested_disposition=trial["requested_disposition"], downgrade_reason=trial["downgrade_reason"],
            )
        if trial["falsified_constraints"] and not evidence_exclusion(trial):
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


class _ReviewBlob(NamedTuple):
    storage: str
    prefix: str
    field: str
    label: str
    field_type: type = str

    def reference(self, digest: str) -> dict:
        if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError(f"Invalid {self.label} digest")
        return {
            "schema_version": 1, "storage": self.storage, "blob_sha256": digest,
            "blob_relpath": f"review-rounds/{self.prefix}-{digest}.json",
        }

    def check(self, entry: dict) -> None:
        if not isinstance(entry, dict) or "storage" in entry or not isinstance(entry.get(self.field), self.field_type):
            raise ValueError(f"Invalid {self.label} payload")


_ROUND = _ReviewBlob("review_round_blob", "round", "reviews", "Autopilot review round blob", list)
_REVIEW = _ReviewBlob("review_entry_blob", "review", "reviewer_instance", "Autopilot review entry blob")
_ADJUDICATION = _ReviewBlob("review_adjudication_blob", "adj", "finding_id", "Autopilot review adjudication blob")


def _review_lists(run: dict) -> tuple[list, list, list, list]:
    def entries(container, key):
        if not isinstance(container, dict) or key not in container:
            return []
        value = container[key]
        if not isinstance(value, list):
            raise ValueError(f"Invalid Autopilot review list: {key}")
        return value

    context = run.get("initial_context")
    report = run.get("acceptance_report")
    ledger = report.get("review_ledger") if isinstance(report, dict) else None
    return (entries(context, "prior_review"), entries(context, "prior_adjudications"),
            entries(ledger, "rounds"), entries(ledger, "adjudications"))


def _check_review_order(lists: tuple[list, list, list, list]) -> None:
    # Compare ordered round references, never a combined document of reviewer outputs.
    prior, _, rounds, _ = lists
    if prior and rounds and canonical_json_bytes(prior) != canonical_json_bytes(rounds[:-1]):
        raise ValueError("Autopilot review rounds differ from the ordered prior history")


def _carried_axes(run: dict) -> dict:
    admission = run.get("admission", {})
    if not isinstance(admission, dict) or not isinstance(axes := admission.get("carried_review_axes", {}), dict):
        raise ValueError("Invalid carried_review_axes mapping")
    for path, row in axes.items():
        if (not isinstance(path, str) or not isinstance(row, dict) or not isinstance(row.get("prior_observation"), dict)
                or type(row.get("carried_from_round")) is not int or row["carried_from_round"] < 1
                or not isinstance(row.get("carried_from_run_id"), str) or not isinstance(row.get("reason"), str)):
            raise ValueError(f"Invalid carried_review_axes entry for {path}")
    return axes


def _with_reviews(run: dict, lists: tuple[list, list, list, list], convert: Callable[[_ReviewBlob, dict], dict]) -> dict:
    prior, carried, rounds, adjudications = lists
    if prior or carried:
        context = dict(run["initial_context"])
        if prior:
            context["prior_review"] = [convert(_ROUND, row) for row in prior]
        if carried:
            context["prior_adjudications"] = [convert(_ADJUDICATION, row) for row in carried]
        run = {**run, "initial_context": context}
    if axes := _carried_axes(run):
        converted = {path: {**row, "prior_observation": convert(_REVIEW, row["prior_observation"])}
                     for path, row in axes.items()}
        run = {**run, "admission": {**run["admission"], "carried_review_axes": converted}}
    if rounds or adjudications:
        report = run["acceptance_report"]
        ledger = dict(report["review_ledger"])
        if rounds:
            ledger["rounds"] = [convert(_ROUND, row) for row in rounds]
        if adjudications:
            ledger["adjudications"] = [convert(_ADJUDICATION, row) for row in adjudications]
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


def _load_review(directory: Path, kind: _ReviewBlob, entry: dict) -> dict:
    if not isinstance(entry, dict) or entry.get("storage") != kind.storage:
        raise ValueError(f"Invalid {kind.label} discriminator")
    digest = entry.get("blob_sha256", "")
    expected = kind.reference(digest)
    if canonical_json_bytes(expected) != canonical_json_bytes(entry):
        raise ValueError(f"Invalid {kind.label} reference")
    snapshot = _read_blob(directory, expected["blob_relpath"], digest, kind.label)
    kind.check(snapshot)
    if kind is _ROUND:
        snapshot["reviews"] = [_load_review(directory, _REVIEW, row) for row in snapshot["reviews"]]
    return snapshot


def resolve_round_history(directory: Path, run: dict) -> dict:
    """Expand verified entries for execution without changing the committed state identity."""
    entries = run.get("round_history", [])
    if not isinstance(entries, list):
        raise RoundHistoryError("Invalid Autopilot round history")
    history = []
    try:
        _records.run_round(run)
        for number, entry in enumerate(entries, 1):
            snapshot = load_round_history_entry(directory, entry)
            if snapshot["round"] != number:
                raise ValueError("Autopilot round blob reference is out of order")
            history.append(snapshot)
        if history:
            run = {**run, "round_history": history}
        lists = _review_lists(run)
        _check_review_order(lists)
        return _with_reviews(run, lists, partial(_load_review, directory))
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


def check_review_entry(entry: dict) -> None:
    """Check the complete, provenance-bound observation before accepting a leaf."""
    _REVIEW.check(entry)
    _blob_bytes(entry, _REVIEW.label)


def _store_entry(directory: Path, descriptor: int | None, number: int, entry: dict) -> dict:
    if entry.get("round") != number:
        raise ValueError("Autopilot archived rounds must be in order")
    raw = _blob_bytes(entry, "Autopilot round blob")
    ref = _reference(entry, hashlib.sha256(raw).hexdigest())
    _publish_blob(directory / ref["blob_relpath"], raw, descriptor)
    return ref


def _store_review(directory: Path, descriptor: int | None, kind: _ReviewBlob, entry: dict) -> dict:
    kind.check(entry)
    if kind is _ROUND:
        refs = [_store_review(directory, descriptor, _REVIEW, row) for row in entry["reviews"]]
        entry = {**entry, "reviews": refs}
    raw = _blob_bytes(entry, kind.label)
    ref = kind.reference(hashlib.sha256(raw).hexdigest())
    _publish_blob(directory / ref["blob_relpath"], raw, descriptor)
    return ref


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
    lists = _review_lists(run)
    if run.get("round_history"):
        with _archive_directory(directory, "rounds") as descriptor:
            references = [_store_entry(directory, descriptor, number, entry)
                          for number, entry in enumerate(run["round_history"], 1)]
        run = {**run, "round_history": references}
    if any(lists):
        with _archive_directory(directory, "review-rounds") as descriptor:
            run = _with_reviews(run, lists, partial(_store_review, directory, descriptor))
            _check_review_order(_review_lists(run))
    return run


def iter_completed_round_leaves(run: dict[str, Any], leaves: list[dict[str, Any]]):
    for history in (*run.get("round_history", []), run):
        view = {**run, **history}
        selected = report_leaves(run, leaves) if history is run else leaves
        for leaf in selected:
            path = leaf["path"]
            node = view["node_states"][path]
            attempt = node["last_run_id"]
            if history is not run and history.get("partial") and not attempt and node.get("status") == "pending":
                continue
            yield view, leaf, path, node, attempt
