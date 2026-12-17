"""Host acceptance, post-command observations and durable outcome recording."""

from __future__ import annotations

import hashlib
import os
import subprocess
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ergora.autopilot.policy import benchmark
from ergora.autopilot.workspace.execution import cleanup as ws_cleanup
from ergora.autopilot.workspace.execution import sandbox as ws_sandbox
from ergora.autopilot.workspace.execution import supervision as ws_supervision
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.git import manifest as ws_manifest
from ergora.autopilot.workspace.git import objects as ws_objects
from ergora.storage.assets import canonical_json_bytes, write_atomic_bytes


def producer_acceptance_passed(
    receipt: dict[str, Any], expected_acc: dict[str, Any], label: str,
) -> bool:
    acc = receipt.get("acceptance_check")
    end_head = receipt.get("round_end_head")
    if (
        not isinstance(acc, dict)
        or acc.get("argv") != expected_acc["argv"]
        or acc.get("isolation") != expected_acc["isolation"]
        or acc.get("timeout_seconds") != expected_acc["timeout_seconds"]
        or bool(acc.get("expose_output", False)) != bool(expected_acc.get("expose_output", False))
        or acc.get("head") != end_head
        or acc.get("verifier_sha256") != expected_acc.get("verifier_sha256")
        or (acc.get("measured_gain") and not expected_acc.get("verifier_sha256"))
    ):
        raise ValueError(f"{label} lacks matching sealed acceptance_command receipt")
    if acc.get("needs_reconciliation"):
        raise ValueError(f"{label} has unresolved acceptance_command cleanup reconciliation")
    return (
        acc.get("executed") is True
        and acc.get("sandboxed") is True
        and acc.get("passed") is True
        and acc.get("exit_code") == 0
        and acc.get("timed_out") is False
        and acc.get("mutated_workspace") is False
        and isinstance(end_head, str)
        and bool(end_head)
        and acc.get("post_head") == end_head
    )


def _acceptance_outcome_path(run_dir: Path, agent_run_id: str) -> Path:
    return run_dir / "artifacts" / "workspace" / f"accept-{agent_run_id}.outcome.json"


def _persist_acceptance_outcome(
    run_dir: Path,
    res: ws_sandbox._AcceptanceExecResult,
    head: str,
    *, capture_context: dict[str, Any], acceptance_receipt: dict[str, Any] | None = None,
) -> Path:
    agent_run_id = capture_context["agent_run_id"]
    path = _acceptance_outcome_path(run_dir, agent_run_id)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    expose = bool(
        (acceptance_receipt or {}).get("expose_output")
        or ((capture_context or {}).get("acceptance_spec") or {}).get("expose_output")
    )
    payload: dict[str, Any] = {
        "schema_version": 2,
        "agent_run_id": agent_run_id,
        "head": head,
        "exit_code": res.exit_code,
        "timed_out": res.timed_out,
        "wall_timed_out": res.wall_timed_out,
        "elapsed": res.elapsed,
        "sandboxed": res.sandboxed,
        "executed": res.executed,
        "tree_clean": res.tree_clean,
        "spawn_err": res.spawn_err,
        "sandbox_err": res.sandbox_err,
        "limit_reason": res.limit_reason,
        "stdout_sha256": hashlib.sha256(res.out_bytes).hexdigest(),
        "stderr_sha256": hashlib.sha256(res.err_bytes).hexdigest(),
        "stdout_bytes": len(res.out_bytes),
        "stderr_bytes": len(res.err_bytes),
        "stdout_truncated": res.out_trunc,
        "stderr_truncated": res.err_trunc,
        "post_observed": acceptance_receipt is not None,
    }
    payload["capture_context"] = capture_context
    if acceptance_receipt is not None:
        payload["acceptance_receipt"] = acceptance_receipt
    if expose:
        payload["stdout_text"] = res.out_bytes.decode("utf-8", errors="replace")
        payload["stderr_text"] = res.err_bytes.decode("utf-8", errors="replace")
    write_atomic_bytes(path, canonical_json_bytes(payload), mode=0o600, exclusive=False)
    return path


def _acceptance_base_receipt(spec: dict[str, Any], end_head: str | None) -> dict[str, Any]:
    return {
        "argv": list(spec["argv"]),
        **({"verifier_sha256": spec["verifier_sha256"]} if "verifier_sha256" in spec else {}),
        "isolation": str(spec.get("isolation") or "detached-worktree"),
        "timeout_seconds": int(spec["timeout_seconds"]),
        "expose_output": bool(spec.get("expose_output", False)),
        "head": end_head,
        "executed": False,
        "passed": False,
        "sandboxed": False,
        "reason": "",
        "exit_code": None,
        "timed_out": False,
        "mutated_workspace": False,
        "elapsed_seconds": 0.0,
        "stdout_sha256": hashlib.sha256(b"").hexdigest(),
        "stderr_sha256": hashlib.sha256(b"").hexdigest(),
        "stdout_bytes": 0,
        "stderr_bytes": 0,
        "stdout_truncated": False,
        "stderr_truncated": False,
    }


@dataclass
class _Materialization:
    run_dir: Path
    agent_run_id: str
    token: str
    directories: tuple[Path, Path, Path]
    created: list[tuple[Path, int | None, int | None]] = field(default_factory=list)
    confirmed: bool = False

    def __enter__(self):
        record = ws_supervision._record_acceptance_materialization
        self.path = record(self.run_dir, self.agent_run_id, self.token, self.directories)
        try:
            for path in self.directories:
                path.mkdir(mode=0o700, exist_ok=False)
                info = path.lstat() if os.name == "posix" else None
                self.created.append((path, info.st_dev if info else None, info.st_ino if info else None))
            record(self.run_dir, self.agent_run_id, self.token, self.directories)
        except BaseException:
            self._cleanup()
            raise
        return self

    def _cleanup(self):
        self.confirmed = True
        for path, dev, ino in reversed(self.created):
            if not ws_cleanup._remove_materialized_dir_at(path.parent, path.name, expected_dev=dev, expected_ino=ino):
                self.confirmed = False
        if self.confirmed:
            with suppress(OSError):
                self.path.unlink(missing_ok=True)

    def __exit__(self, *_):
        self._cleanup()


def _check_candidate(resolved_ws: Path, end_head: str, isolation: str, request: ws_identity.CaptureRequest):
    deadline, stop_requested = request.deadline, request.stop_requested
    try:
        for include_ignored in (False, True):
            ok, lines, err = ws_identity._porcelain_status_lines(
                resolved_ws, include_ignored=include_ignored, deadline=deadline, stop_requested=stop_requested,
            )
            if not ok:
                return {"reason": f"pre_status_failed: {err[:160]}"}, []
            if lines and (not include_ignored or isolation == "workspace"):
                reason = "ignored_files_in_workspace" if include_ignored else "dirty_workspace"
                return {"reason": reason, "pre_status_lines": lines[:ws_manifest._MAX_ACCEPTANCE_STATUS_LINES]}, []
            pre_ignored = lines
        if isolation == "workspace":
            ok, err = ws_manifest._verify_workspace_matches_commit(
                resolved_ws, end_head, deadline=deadline, stop_requested=stop_requested,
            )
            if not ok:
                return {"reason": f"workspace_commit_mismatch: {err[:160]}"}, []
    except ws_identity.CaptureTimeoutError:
        return {"timed_out": True, "reason": "wall_timeout"}, []
    return None, pre_ignored


def _run_acceptance_command(
    run_dir: Path,
    request: ws_identity.CaptureRequest,
    resolved_ws: Path,
    end_head: str | None,
    capture_context: dict,
) -> tuple[dict[str, Any], str, str]:
    """Execute host-owned acceptance_command at round_end_head against verified read-only materialization under Landlock."""
    agent_run_id, deadline, stop_requested = request.agent_run_id, request.deadline, request.stop_requested
    spec = capture_context["acceptance_spec"]
    argv = list(spec["argv"])
    isolation = str(spec.get("isolation") or "detached-worktree")
    timeout_seconds = int(spec["timeout_seconds"])
    base = _acceptance_base_receipt(spec, end_head)
    # Gate unsupported hosts BEFORE inspecting candidate HEAD, status, tree paths, or materializing files.
    host_sandbox_ok, host_sandbox_err = ws_sandbox.probe_acceptance_host_sandbox(resolved_ws)
    if not host_sandbox_ok:
        return {**base, "reason": host_sandbox_err or "sandbox_unavailable"}, "", ""
    if end_head is None:
        return {**base, "reason": "no_commit_head"}, "", ""
    rejected, pre_ignored = _check_candidate(resolved_ws, end_head, isolation, request)
    if rejected:
        return {**base, **rejected}, "", ""

    mutated = False
    post_head: str | None = end_head
    post_dirty: list[str] = []
    post_err = ""
    scratch_parent = ws_supervision._acceptance_scratch_root(run_dir)
    attempt_token = uuid.uuid4().hex[:12]
    mat_dir = scratch_parent / f"mat-{agent_run_id}-{attempt_token}"
    scratch_dir = scratch_parent / f"scratch-{agent_run_id}-{attempt_token}"
    policy_dir = scratch_parent / f"policy-{agent_run_id}-{attempt_token}"
    cleanup = _Materialization(run_dir, agent_run_id, attempt_token, (mat_dir, scratch_dir, policy_dir))
    with cleanup:
        # Execute BOTH detached-worktree and workspace modes from the immutable verified materialization
        # (zero .git exposure, zero live-workspace TOCTOU mutation window during execution).
        try:
            mat_ok, mat_manifest, mat_err = ws_objects._materialize_commit_readonly(
                resolved_ws, end_head, mat_dir, deadline=deadline, stop_requested=stop_requested,
            )
        except ws_identity.CaptureTimeoutError:
            return {**base, "timed_out": True, "reason": "wall_timeout"}, "", ""
        if not mat_ok:
            return {**base, "reason": f"materialization_failed: {mat_err[:160]}"}, "", ""
        verifier = None
        if "verifier_sha256" in spec:
            verifier = policy_dir / "verifier.py"
            digest = ws_sandbox.measurement_verifier_digest(argv, resolved_ws, stage=verifier, request=request)
            if not digest or digest != spec["verifier_sha256"]:
                raise ValueError("Measurement verifier differs from frozen admission")
            argv[ws_sandbox.verifier_script_index(argv)] = str(verifier)
        launch = ws_sandbox.AcceptanceLaunch(
            run_dir, request, resolved_ws, mat_dir, scratch_dir, policy_dir, timeout_seconds, end_head, verifier,
        )
        res = ws_sandbox._execute_acceptance_subprocess(launch, argv)
        # Persist terminal outcome durably (never silently suppressed) before post-tree observation.
        _persist_acceptance_outcome(
            run_dir, res, end_head,
            capture_context=capture_context,
        )
        try:
            mutated, post_head, post_dirty, post_err = ws_manifest._observe_post_tree(
                (resolved_ws, end_head), isolation, pre_ignored, (mat_dir, mat_manifest), stop_requested,
            )
        except (ws_identity.CaptureTimeoutError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            mutated, post_head, post_dirty, post_err = True, None, [], f"post_tree_check_failed: {str(error)[:120]}"
    cleanup_ok = cleanup.confirmed
    executed = res.executed and res.spawn_err is None and res.sandbox_err is None and res.sandboxed
    reason = _acceptance_result_reason(res, mutated=mutated, post_err=post_err, cleanup_ok=cleanup_ok)
    passed = (
        executed
        and res.sandboxed
        and res.tree_clean
        and cleanup_ok
        and not mutated
        and not res.timed_out
        and res.limit_reason is None
        and res.exit_code == 0
    )
    receipt: dict[str, Any] = {
        **base,
        "executed": executed,
        "passed": passed,
        "reason": reason,
        "exit_code": res.exit_code,
        "timed_out": res.timed_out,
        "mutated_workspace": mutated,
        "post_head": post_head,
        "elapsed_seconds": res.elapsed,
        "sandboxed": res.sandboxed,
        "stdout_sha256": hashlib.sha256(res.out_bytes).hexdigest(),
        "stderr_sha256": hashlib.sha256(res.err_bytes).hexdigest(),
        "stdout_bytes": len(res.out_bytes),
        "stderr_bytes": len(res.err_bytes),
        "stdout_truncated": res.out_trunc,
        "stderr_truncated": res.err_trunc,
    }
    if verifier is not None:
        # An abort is evidence about the attempt even when the process reports no gain.
        observations = benchmark.verifier_observations(res.out_bytes, end_head, request.round_start_head)
        if not passed or res.out_trunc:
            observations.pop("measured_gain", None)
            observations["evidence_incomplete"] = True
        receipt.update(observations)
    if not res.tree_clean or not cleanup_ok:
        receipt["needs_reconciliation"] = True
    if post_dirty:
        receipt["post_status_lines"] = post_dirty[:ws_manifest._MAX_ACCEPTANCE_STATUS_LINES]
    _persist_acceptance_outcome(
        run_dir, res, end_head,
        capture_context=capture_context, acceptance_receipt=receipt,
    )
    expose = bool(base.get("expose_output"))
    out_text = res.out_bytes.decode("utf-8", errors="replace") if expose else ""
    err_text = res.err_bytes.decode("utf-8", errors="replace") if expose else ""
    return receipt, out_text, err_text


def _acceptance_result_reason(
    res: ws_sandbox._AcceptanceExecResult, *, mutated: bool, post_err: str, cleanup_ok: bool,
) -> str:
    if res.sandbox_err is not None and not (
        res.timed_out and res.sandbox_err == "sandbox_enforcement_failed: launcher exited before sandbox ACK"
    ):
        return res.sandbox_err
    if res.spawn_err is not None:
        return f"spawn_error: {res.spawn_err}"
    if res.limit_reason is not None:
        return f"resource_limit_exceeded:{res.limit_reason}"
    if not res.tree_clean:
        return "process_tree_cleanup_failed"
    if not cleanup_ok:
        return "materialization_cleanup_failed"
    return _post_result(res, mutated, post_err)


def _post_result(res: ws_sandbox._AcceptanceExecResult, mutated: bool, post_err: str) -> str:
    if mutated:
        return f"post_status_failed: {post_err[:160]}" if post_err else "workspace_mutated"
    if res.wall_timed_out:
        return "wall_timeout"
    if res.timed_out:
        return "timed_out"
    if res.exit_code != 0:
        return f"nonzero_exit:{res.exit_code}"
    return "passed"
