"""Publish sealed captures, recover interrupted outcomes and verify receipts."""

from __future__ import annotations

import hashlib
import os
from contextlib import suppress
from pathlib import Path
from typing import Any, TypedDict, Unpack

from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.receipts import acceptance as ws_acceptance
from ergora.autopilot.workspace.receipts import evidence as ws_evidence
from ergora.autopilot.workspace.receipts import report as ws_report
from ergora.definitions import workflows as workflow_definitions
from ergora.evidence import experiments
from ergora.storage.artifacts import LocalReadOnlyArtifactStore
from ergora.storage.assets import (
    canonical_json_bytes,
    fixed_file,
    parse_json,
    pinned_directory,
    without_publication_recovery,
    write_atomic_bytes,
)


def _is_unobserved_sandbox_unavailable_receipt(receipt: dict[str, Any]) -> bool:
    acc = receipt.get("acceptance_check")
    return (
        receipt.get("git_status_ok") is False
        and receipt.get("git_observations_ok") is False
        and receipt.get("round_end_head") is None
        and isinstance(acc, dict)
        and str(acc.get("reason", "")).startswith("sandbox_unavailable")
    )


def _register_report(root: Path, request: ws_identity.CaptureRequest, receipt: dict, expected_sha: str, size: int):
    instance, run_id, round_num = request.instance, request.agent_run_id, request.round_num
    locator = f"ws-{run_id}.md"
    provenance = {"instance": instance, "run_id": run_id, "round": round_num}
    handle = LocalReadOnlyArtifactStore().register(
        root,
        locator,
        block_table_dir=root.parent / "blocks",
        media_type="text/markdown; charset=utf-8",
        format_hint="markdown",
        provenance=provenance,
        sealed_readonly=True,
    )
    if handle.get("sha256") != expected_sha or handle.get("size_bytes") != size:
        raise ValueError("Registered workspace artifact handle differs from verified host capture")
    artifact_entry = {
        **provenance,
        "uri": f"workspace/{locator}",
        "sha256": expected_sha,
        "size": size,
        "handle": handle,
    }
    receipt = {
        **receipt,
        "artifact_uri": artifact_entry["uri"],
        "artifact_sha256": artifact_entry["sha256"],
        "artifact_size": artifact_entry["size"],
    }
    sidecar_raw = canonical_json_bytes({"schema_version": 1, "receipt": receipt, "artifact": artifact_entry}) + b"\n"
    if len(sidecar_raw) > ws_report._MAX_RECEIPT_SIDECAR_BYTES:
        raise ValueError("Workspace capture receipt sidecar exceeds maximum byte limit")
    return receipt, artifact_entry, sidecar_raw


def _checked_report(request: ws_identity.CaptureRequest, receipt: dict, markdown: str) -> bytes:
    ws_report._validate_capture_request_identity(request)
    instance, run_id, round_num = request.instance, request.agent_run_id, request.round_num
    git_status_valid = receipt.get("git_status_ok") is True or _is_unobserved_sandbox_unavailable_receipt(receipt)
    if (
        not isinstance(receipt, dict)
        or receipt.get("instance") != instance
        or receipt.get("agent_run_id") != run_id
        or type(receipt.get("round")) is not int
        or receipt.get("round") != round_num
        or not git_status_valid
        or "round_start_head" not in receipt
        or type(receipt["round_start_head"]) is not type(request.round_start_head)
        or receipt["round_start_head"] != request.round_start_head
    ):
        raise ValueError("Workspace capture receipt identity or git_status_ok differs from capture request")
    raw = markdown.encode("utf-8")
    if len(raw) > ws_identity.MAX_WORKSPACE_ARTIFACT_BYTES:
        raise ValueError("Assembled workspace artifact exceeds maximum byte limit")
    if not raw[:2048].partition(b"\n")[0].endswith(ws_report.receipt_binding(receipt).encode()):
        raise ValueError("Workspace receipt differs from the sealed report binding")
    return raw


def _prepare_recovery(run_dir: Path, run_id: str, receipt: dict, expected_sha: str) -> None:
    root = run_dir / "artifacts/workspace"
    if (outcome := _load_validated_outcome_journal(root, run_id)):
        # The outcome is temporary. Keep enough to finish a crash between the two exclusive links.
        prepared = dict(receipt)
        check = prepared.pop("acceptance_check")
        if "acceptance_receipt" in outcome and canonical_json_bytes(outcome["acceptance_receipt"]) != canonical_json_bytes(check):
            raise ValueError("Workspace report differs from the durable acceptance outcome")
        outcome.update(prepared_receipt=prepared, report_sha256=expected_sha, acceptance_receipt=check)
        journal = canonical_json_bytes(outcome)
        if len(journal) > _MAX_PREPARED_BYTES:
            raise ValueError("Prepared acceptance outcome exceeds byte limit")
        write_atomic_bytes(ws_acceptance._acceptance_outcome_path(run_dir, run_id), journal, mode=0o600, exclusive=False)


def _register_workspace_capture(
    run_dir: Path,
    request: ws_identity.CaptureRequest,
    markdown: str,
    receipt: dict[str, Any],
    *,
    allow_finish_on_deadline: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    raw = _checked_report(request, receipt, markdown)
    run_id = request.agent_run_id
    staging = run_dir / "artifacts"
    ws_identity._ensure_safe_dir(staging)
    root = staging / "workspace"
    ws_identity._ensure_safe_dir(root)
    locator = f"ws-{run_id}.md"
    sidecar = f"ws-{run_id}.receipt.json"
    expected_sha = hashlib.sha256(raw).hexdigest()
    if allow_finish_on_deadline:
        _prepare_recovery(run_dir, run_id, receipt, expected_sha)
    created_names: list[str] = []
    rollback_fd: int | None = None
    try:
        with pinned_directory(root) as dir_fd:
            if dir_fd is not None:
                rollback_fd = os.dup(dir_fd)
            target = root / locator
            sidecar_path = root / sidecar
            try:
                ws_evidence._link_exclusive_sealed(target, raw, created_names, dir_fd=dir_fd, mode=0o400)
            except FileExistsError:
                ws_evidence._verify_existing_sealed(root, locator, raw, ws_identity.MAX_WORKSPACE_ARTIFACT_BYTES, dir_fd=dir_fd)
            receipt, artifact_entry, sidecar_raw = _register_report(root, request, receipt, expected_sha, len(raw))
            if allow_finish_on_deadline:
                if request.stop_requested is not None and request.stop_requested():
                    raise ws_identity.CaptureStoppedError("Stopped before sealing workspace capture sidecar")
            else:
                ws_identity._check_capture_controls(request.deadline, request.stop_requested)
            try:
                ws_evidence._link_exclusive_sealed(sidecar_path, sidecar_raw, created_names, dir_fd=dir_fd, mode=0o400)
            except FileExistsError:
                ws_evidence._verify_existing_sealed(root, sidecar, sidecar_raw, ws_report._MAX_RECEIPT_SIDECAR_BYTES, dir_fd=dir_fd)
        created_names.clear()
    except BaseException:
        ws_evidence._rollback_created_names(root, rollback_fd, created_names)
        raise
    finally:
        if rollback_fd is not None:
            with suppress(OSError):
                os.close(rollback_fd)
    return receipt, artifact_entry


_MAX_OUTCOME_JOURNAL_BYTES = 1024 * 1024
_MAX_PREPARED_BYTES = _MAX_OUTCOME_JOURNAL_BYTES + ws_report._MAX_RECEIPT_SIDECAR_BYTES + 256


def _load_validated_outcome_journal(root: Path, agent_run_id: str) -> dict[str, Any] | None:
    name = f"accept-{agent_run_id}.outcome.json"
    if not os.path.lexists(root / name):
        return None
    try:
        with fixed_file(root, name, "Acceptance outcome journal") as (stream, details):
            raw = stream.read(_MAX_PREPARED_BYTES + 1)
        if len(raw) > _MAX_PREPARED_BYTES:
            return None
        parsed = parse_json(raw.decode("utf-8"), "Acceptance outcome journal", finite=True, bounded=True)
    except (OSError, ValueError):
        return None
    if (not isinstance(parsed, dict) or parsed.get("agent_run_id") != agent_run_id
            or (len(raw) > _MAX_OUTCOME_JOURNAL_BYTES and "prepared_receipt" not in parsed)):
        return None
    if type(parsed.get("schema_version")) is not int or parsed["schema_version"] != 2:
        raise ValueError("Unsupported acceptance outcome journal version")
    if not isinstance(parsed.get("head"), str) or not isinstance(parsed.get("stdout_sha256"), str) or not isinstance(parsed.get("stderr_sha256"), str):
        return None
    check = parsed.get("acceptance_receipt")
    # A completed nonzero exit can reject a package just as conclusively as a pass can accept it.
    if isinstance(check, dict) and (check.get("passed") is True or (
        check.get("executed") is True and check.get("tree_clean") is True and check.get("mutated_workspace") is False
    )):
        observed = ("head", "isolation", "requested_isolation", "packager_sha256", "verifier_sha256",
                    *ws_acceptance.CONTROL_FIELDS, "executed", "tree_clean", "sandboxed", "exit_code", "limit_reason",
                    "timed_out", "wall_timed_out", "stdout_truncated", "stderr_truncated", "stdout_bytes", "stderr_bytes",
                    "stdout_sha256", "stderr_sha256")
        if (parsed.get("post_observed") is not True or not isinstance(parsed.get("capture_context"), dict)
                or parsed.get("spawn_err") is not None or parsed.get("sandbox_err") is not None
                or parsed["capture_context"].get("post_acceptance_status_ok") is not True
                or parsed["capture_context"].get("git_status_short") != []
                or any(canonical_json_bytes(check.get(k)) != canonical_json_bytes(parsed.get(k)) for k in observed)
                or check.get("workspace_sha256") != parsed["capture_context"].get("workspace_sha256")):
            raise ValueError("Acceptance receipt differs from the observed execution or post-tree journal")
    return parsed


def _seal_capture_from_outcome_journal(run_dir: Path, agent_run_id: str, outcome: dict[str, Any]) -> bool:
    ctx = outcome.get("capture_context")
    if not isinstance(ctx, dict):
        return False
    instance = ctx.get("instance")
    round_num = ctx.get("round")
    ws_dir = ctx.get("workspace_dir")
    ws_ident = ctx.get("workspace_identity")
    spec = ctx.get("acceptance_spec")
    if (
        not isinstance(instance, str)
        or type(round_num) is not int
        or round_num < 1
        or not isinstance(ws_dir, str)
        or not isinstance(ws_ident, dict)
        or not isinstance(spec, dict)
    ):
        return False
    acc = outcome.get("acceptance_receipt")
    if not isinstance(acc, dict):
        base = ws_acceptance._acceptance_base_receipt(spec, outcome["head"])
        sandboxed = bool(outcome.get("sandboxed"))
        executed = bool(outcome.get("executed")) and outcome.get("spawn_err") is None and outcome.get("sandbox_err") is None and sandboxed
        reason = (
            str(outcome["sandbox_err"]) if outcome.get("sandbox_err")
            else f"spawn_error: {outcome['spawn_err']}" if outcome.get("spawn_err")
            else f"resource_limit_exceeded:{outcome['limit_reason']}" if outcome.get("limit_reason")
            else "process_tree_cleanup_failed" if not outcome.get("tree_clean")
            else "wall_timeout" if outcome.get("wall_timed_out")
            else "timed_out" if outcome.get("timed_out")
            else "recovered_before_post_tree_check"
        )
        acc = {
            **base,
            "executed": executed,
            "passed": False,
            "reason": reason,
            "exit_code": outcome.get("exit_code"),
            "timed_out": bool(outcome.get("timed_out")),
            "mutated_workspace": True,
            "post_head": None,
            "elapsed_seconds": float(outcome.get("elapsed", 0.0)),
            "sandboxed": sandboxed,
            **{k: outcome[k] for k in ws_acceptance.CONTROL_FIELDS if k in outcome},
            "limit_reason": outcome.get("limit_reason"),
            "workspace_sha256": ctx.get("workspace_sha256"),
            "wall_timed_out": bool(outcome.get("wall_timed_out")),
            "tree_clean": bool(outcome.get("tree_clean")),
            "stdout_sha256": outcome["stdout_sha256"],
            "stderr_sha256": outcome["stderr_sha256"],
            "stdout_bytes": int(outcome.get("stdout_bytes", 0)),
            "stderr_bytes": int(outcome.get("stderr_bytes", 0)),
            "stdout_truncated": bool(outcome.get("stdout_truncated", False)),
            "stderr_truncated": bool(outcome.get("stderr_truncated", False)),
            "needs_reconciliation": not bool(outcome.get("tree_clean")),
        }
    req = ws_identity.CaptureRequest(
        round_num=round_num,
        instance=instance,
        agent_run_id=agent_run_id,
        baseline_head=ctx.get("baseline_head"),
        round_start_head=ctx.get("round_start_head"),
        evidence_drop_dir=None,
        expected_identity=ws_ident,
        acceptance_command=spec,
    )
    status = ctx.get("git_status_short")
    post_ok = (outcome.get("post_observed") is True and ctx.get("post_acceptance_status_ok") is True
               and isinstance(status, list))
    recovered_receipt: dict[str, Any] = {
        "round": round_num,
        "instance": instance,
        "agent_run_id": agent_run_id,
        "workspace_dir": ws_dir,
        "workspace_identity": ws_ident,
        "baseline_head": ctx.get("baseline_head"),
        "round_start_head": ctx.get("round_start_head"),
        "round_end_head": outcome["head"],
        "change_metrics": ctx.get("change_metrics"),
        "git_status_ok": True,
        "git_observations_ok": False,
        "post_acceptance_status_ok": post_ok,
        "git_errors": ["recovered_from_outcome_journal"],
        "git_status_short": status if post_ok else [],
        "round_commits": [],
        "commits_since_baseline": [],
        "round_diff_stat": "",
        "baseline_diff_stat": "",
        "captured_evidence_files": [],
        "diff_paths": [],
        "evidence_paths": [],
        "acceptance_check": acc,
        "workspace_repo_view_skipped": "recovered_from_outcome",
    }
    if acc.get("passed") and not ws_acceptance.producer_acceptance_passed(recovered_receipt, spec, instance):
        raise ValueError("Acceptance outcome lacks a verified post-tree observation and matching isolation")
    # A prepared view is immutable and will be verified against its original HEAD on consumption.
    if "prepared_receipt" in outcome:
        prepared = outcome["prepared_receipt"]
        if (not isinstance(prepared, dict) or not isinstance(prepared.get("git_status_short"), list)
                or prepared.get("post_acceptance_status_ok") is not post_ok
                or bool(prepared["git_status_short"]) != bool(recovered_receipt["git_status_short"])
                or any(prepared.get(k) != recovered_receipt[k] for k in ("instance", "agent_run_id", "round", "round_end_head"))):
            raise ValueError("Prepared workspace observation differs from the acceptance attempt")
        if (view := prepared.get("workspace_repo_view")) is not None:
            if not isinstance(view, dict) or view.get("commit") != outcome["head"]:
                raise ValueError("Prepared workspace snapshot differs from the acceptance attempt")
            recovered_receipt["workspace_repo_view"] = view
            del recovered_receipt["workspace_repo_view_skipped"]
    out_text = outcome.get("stdout_text", "") if isinstance(outcome.get("stdout_text"), str) else ""
    err_text = outcome.get("stderr_text", "") if isinstance(outcome.get("stderr_text"), str) else ""
    header_reserve = len(ws_report._format_capture_header(req, recovered_receipt).encode("utf-8")) + 1 + ws_report._index_reserve(req, 0)
    body_sections, _ = ws_report._build_body_sections(
        body_budget=ws_identity.MAX_WORKSPACE_ARTIFACT_BYTES - header_reserve,
        diffs=ws_report.DiffSections(req, ("", False), ("", False)),
        acceptance_output=(acc, out_text, err_text),
    )
    markdown = ws_report._indexed_capture(req, recovered_receipt, body_sections)
    _register_workspace_capture(run_dir, req, markdown, recovered_receipt, allow_finish_on_deadline=True)
    with suppress(OSError):
        ws_acceptance._acceptance_outcome_path(run_dir, agent_run_id).unlink(missing_ok=True)
    return True


def _resume_capture(run_dir: Path, agent_run_id: str) -> None:
    """After a crash use the durable outcome, including the exact prepared seal if published."""
    root = run_dir / "artifacts/workspace"
    outcome = _load_validated_outcome_journal(root, agent_run_id)
    if outcome is None:
        return
    locator = f"ws-{agent_run_id}.md"
    if not os.path.lexists(root / locator):
        _seal_capture_from_outcome_journal(run_dir, agent_run_id, outcome)
        return
    receipt = outcome.get("prepared_receipt")
    if not isinstance(receipt, dict) or not isinstance(outcome.get("acceptance_receipt"), dict):
        raise ValueError("Workspace report lacks its prepared acceptance receipt")
    receipt["acceptance_check"] = outcome["acceptance_receipt"]
    with fixed_file(root, locator, "Workspace artifact") as (stream, details):
        raw = stream.read(ws_identity.MAX_WORKSPACE_ARTIFACT_BYTES + 1)
        if details.st_mode & 0o222 or hashlib.sha256(raw).hexdigest() != outcome.get("report_sha256"):
            raise ValueError("Workspace report differs from the prepared acceptance outcome")
    request = ws_identity.CaptureRequest(
        receipt["instance"], agent_run_id, receipt["round"], receipt["baseline_head"], receipt["round_start_head"], None,
    )
    _register_workspace_capture(run_dir, request, raw.decode(), receipt)
    with suppress(OSError):
        ws_acceptance._acceptance_outcome_path(run_dir, agent_run_id).unlink(missing_ok=True)


def _read_capture_sidecar(root: Path, agent_run_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    sidecar = f"ws-{agent_run_id}.receipt.json"
    with fixed_file(root, sidecar, "Workspace capture receipt") as (stream, details):
        if details.st_mode & 0o222:
            raise ValueError(f"Workspace capture receipt {sidecar} must be read-only")
        if details.st_size > ws_report._MAX_RECEIPT_SIDECAR_BYTES:
            raise ValueError(f"Workspace capture receipt {sidecar} exceeds byte limit")
        raw = stream.read(ws_report._MAX_RECEIPT_SIDECAR_BYTES + 1)
    if len(raw) > ws_report._MAX_RECEIPT_SIDECAR_BYTES:
        raise ValueError(f"Workspace capture receipt {sidecar} exceeds byte limit")
    parsed = parse_json(raw.decode("utf-8"), "Workspace capture receipt", finite=True, bounded=True)
    if not isinstance(parsed, dict) or type(parsed.get("schema_version")) is not int or parsed.get("schema_version") != 1:
        raise ValueError("Workspace capture receipt has invalid schema version")
    receipt, artifact = parsed.get("receipt"), parsed.get("artifact")
    if not isinstance(receipt, dict) or not isinstance(artifact, dict):
        raise ValueError("Workspace capture receipt is missing receipt or artifact entry")
    return receipt, artifact


class CaptureExpectations(TypedDict, total=False):
    expected_round: int | None
    expected_workspace_dir: str | None
    expected_start_head: str | None
    expected_artifact_sha256: str | None
    audience: str


def _verify_report(root: Path, handle: dict, receipt: dict) -> None:
    first = bytearray()

    def remember_title(block: bytes) -> None:
        if len(first) < 2048:
            first.extend(block[:2048 - len(first)])

    LocalReadOnlyArtifactStore().verify(
        handle, grant_root=root, block_table_dir=root.parent / "blocks", verify_all_blocks=True, on_block=remember_title,
    )
    if not first.partition(b"\n")[0].endswith(ws_report.receipt_binding(receipt).encode()):
        raise ValueError("Workspace capture sidecar disagrees with the sealed artifact receipt")


def _capture_sidecar(run_dir: Path, agent_run_id: str) -> Path:
    if not isinstance(agent_run_id, str) or ws_identity._RUN_ID_RE.fullmatch(agent_run_id) is None:
        raise ValueError(f"Invalid agent run ID for workspace capture: {agent_run_id!r}")
    return run_dir / "artifacts/workspace" / f"ws-{agent_run_id}.receipt.json"


def recover_and_load_round_capture(
    run_dir: Path, *, instance: str, agent_run_id: str, members: dict | None = None,
    **expected: Unpack[CaptureExpectations],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resume interrupted publication only during active attempt recovery."""
    if not os.path.lexists(_capture_sidecar(run_dir, agent_run_id)):
        _resume_capture(run_dir, agent_run_id)
    return _load_round_capture(run_dir, instance=instance, agent_run_id=agent_run_id, members=members, **expected)


def inspect_round_capture_readonly(
    run_dir: Path, *, instance: str, agent_run_id: str, members: dict | None = None,
    **expected: Unpack[CaptureExpectations],
) -> dict[str, Any]:
    """Describe available evidence without replaying the acceptance journal."""
    result: dict[str, Any] = {"status": "unavailable", "receipt": None, "artifact": None,
                              "reason": None, "has_outcome_journal": False}
    try:
        sidecar = _capture_sidecar(run_dir, agent_run_id)
        result["has_outcome_journal"] = os.path.lexists(ws_acceptance._acceptance_outcome_path(run_dir, agent_run_id))
        if not os.path.lexists(sidecar):
            return {**result, "status": "missing_receipt", "reason": "Workspace capture receipt is missing"}
        receipt, artifact = load_verified_round_capture(
            run_dir, instance=instance, agent_run_id=agent_run_id, members=members, **expected,
        )
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as error:
        return {**result, "reason": str(error)}
    return {**result, "status": "verified", "receipt": receipt, "artifact": artifact}


@without_publication_recovery()
def load_verified_round_capture(
    run_dir: Path, *, instance: str, agent_run_id: str, members: dict | None = None,
    **expected: Unpack[CaptureExpectations],
) -> tuple[dict[str, Any], dict[str, Any]]:
    return _load_round_capture(run_dir, instance=instance, agent_run_id=agent_run_id, members=members, **expected)


def _load_round_capture(
    run_dir: Path,
    *,
    instance: str,
    agent_run_id: str,
    members: dict | None = None,
    **expected: Unpack[CaptureExpectations],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Verify the single structured receipt and its sealed report in one streaming read."""
    expected_round = expected.get("expected_round")
    expected_workspace_dir = expected.get("expected_workspace_dir")
    expected_start_head = expected.get("expected_start_head", ws_identity._UNSET)
    expected_artifact_sha256 = expected.get("expected_artifact_sha256")
    sidecar = _capture_sidecar(run_dir, agent_run_id)
    if not os.path.lexists(sidecar):
        raise FileNotFoundError(sidecar)
    root = sidecar.parent
    receipt, artifact = _read_capture_sidecar(root, agent_run_id)
    uri, size, handle = workflow_definitions.validate_workspace_artifact_entry(artifact)
    checks = (
        artifact["instance"] == instance,
        artifact["run_id"] == agent_run_id,
        expected_round is None or artifact["round"] == expected_round,
        expected_artifact_sha256 is None or artifact["sha256"] == expected_artifact_sha256,
        receipt.get("instance") == instance,
        all(isinstance(receipt.get(key), list) and all(isinstance(path, str) and path for path in receipt[key])
            for key in ("diff_paths", "evidence_paths")),
        isinstance(receipt.get("captured_evidence_files"), list)
        and isinstance(receipt.get("evidence_paths"), list) and len(receipt["evidence_paths"]) == len(receipt["captured_evidence_files"]),
        receipt.get("agent_run_id") == agent_run_id,
        type(receipt.get("round")) is int and receipt.get("round") == artifact["round"],
        receipt.get("artifact_uri") == uri,
        receipt.get("artifact_sha256") == artifact["sha256"],
        type(receipt.get("artifact_size")) is int and receipt.get("artifact_size") == size,
        receipt.get("git_status_ok") is True or _is_unobserved_sandbox_unavailable_receipt(receipt),
        expected_workspace_dir is None or receipt.get("workspace_dir") == expected_workspace_dir,
        "round_start_head" in receipt,
        receipt.get("round_start_head") is None or isinstance(receipt.get("round_start_head"), str),
        expected_start_head is ws_identity._UNSET or (
            "round_start_head" in receipt
            and type(receipt["round_start_head"]) is type(expected_start_head)
            and receipt["round_start_head"] == expected_start_head
        ),
    )
    if not all(checks):
        raise ValueError("Workspace capture receipt differs from its reserved attempt or sealed artifact")
    if size > ws_identity.MAX_WORKSPACE_ARTIFACT_BYTES or handle.get("size_bytes", 0) > ws_identity.MAX_WORKSPACE_ARTIFACT_BYTES:
        raise ValueError("Sealed workspace artifact exceeds maximum byte limit")
    _verify_report(root, handle, receipt)
    ws_acceptance.verify_measurement_evidence(run_dir, receipt)
    handles = ws_evidence.evidence_handles(root, receipt, verify=True,
                                            audience=expected.get("audience", experiments.REVIEWER))
    if members is not None:
        members.update(handles)
    return receipt, artifact


def verify_saved_workspace_capture_matches(
    label: str,
    saved_receipt: Any,
    saved_artifact: Any,
    loaded_receipt: dict[str, Any],
    loaded_artifact: dict[str, Any],
) -> None:
    """Require complete canonical-JSON agreement between saved node state and verified capture sidecar."""
    if (
        not isinstance(saved_receipt, dict)
        or not isinstance(saved_artifact, dict)
        or not isinstance(saved_artifact.get("sha256"), str)
        or not (
            saved_receipt.get("git_status_ok") is True
            or _is_unobserved_sandbox_unavailable_receipt(saved_receipt)
        )
    ):
        raise ValueError(f"{label}: saved workspace capture receipt or artifact is missing or malformed")
    if (
        canonical_json_bytes(saved_receipt) != canonical_json_bytes(loaded_receipt)
        or canonical_json_bytes(saved_artifact) != canonical_json_bytes(loaded_artifact)
    ):
        raise ValueError(f"{label}: saved workspace capture differs from verified capture sidecar")
