"""Host acceptance, post-command observations and durable outcome recording."""

from __future__ import annotations

import hashlib
import os
import subprocess
import time
import uuid
import xml.etree.ElementTree as ET
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from ergora.autopilot.policy import trial_custody
from ergora.autopilot.workspace.execution import cleanup as ws_cleanup
from ergora.autopilot.workspace.execution import sandbox as ws_sandbox
from ergora.autopilot.workspace.execution import supervision as ws_supervision
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.git import manifest as ws_manifest
from ergora.autopilot.workspace.git import objects as ws_objects
from ergora.autopilot.workspace.receipts import evidence as ws_evidence
from ergora.evidence.workspace import evidence_exclusion
from ergora.identity import sha256
from ergora.storage.assets import (
    MAX_TREE_BYTES,
    canonical_json_bytes,
    canonical_sha256,
    decode_record,
    fixed_file,
    write_atomic_bytes,
)

CONTROL_FIELDS = ("effective_isolation", "observed_abi", "min_abi", "handled_access_fs", "handled_access_net",
                  "read_only_seccomp", "writable_grants", "network_enforcement")


def seal_verifier_inputs(run_dir: Path, *, admitted_contract: dict, host_receipt: dict | None = None) -> dict[str, str]:
    """Publish host-only inputs by digest. No writer-controlled path is a verifier grant."""
    if (admitted_contract.get("run_id") != run_dir.name or not sha256(admitted_contract.get("verifier_sha256"))
            or not all(sha256(admitted_contract.get(key)) for key in ("contract_sha256", "request_sha256", "package_sha256"))
            or not admitted_contract.get("op_id")):
        raise ValueError("Measurement contract lacks a bound run, operation, request, package or verifier")
    inputs = {"contract": admitted_contract}
    if host_receipt is not None:
        if (host_receipt.get("producer_kind") != "host_collector_verified"
                or not trial_custody.authenticated_measurement(host_receipt, admitted_contract=admitted_contract)):
            raise ValueError("Unverified host measurement receipt")
        inputs["receipt"] = host_receipt
    elif admitted_contract.get("producer_kind") != "pinned_local_verifier":
        raise ValueError("A remote measurement requires a host collector receipt")
    refs = {}
    for kind, content in inputs.items():
        digest = canonical_sha256(content)
        ws_evidence._publish_evidence_bytes(run_dir / "artifacts/measurements", digest + ".json", canonical_json_bytes(content))
        refs[kind] = digest
    return refs


def _measurement_bytes(run_dir: Path, digest: str) -> bytes:
    if not sha256(digest):
        raise ValueError("Invalid measurement digest")
    with fixed_file(run_dir / "artifacts/measurements", digest + ".json", "Host measurement") as (stream, info):
        if info.st_mode & 0o222 or info.st_size > MAX_TREE_BYTES:
            raise ValueError("Expected a bounded read-only host measurement")
        raw = stream.read(MAX_TREE_BYTES + 1)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Host measurement input digest mismatch")
    return raw


def verifier_observations(
    stdout: bytes,
    candidate: str,
    comparator: str | None,
    *,
    admitted_contract: dict | None = None,
    host_receipt: dict | None = None,
    verifier_sha256: str | None = None,
) -> dict:
    """Authenticate a verifier's observation against host-only shot bindings, never its own assertions.

    The pinned local program produces a complete receipt. For remote collection
    it may instead echo the canonical digest of the independently sealed receipt.
    """
    unverified = {"producer_kind": "unverified_observation", "is_promotion_eligible_measurement": False}
    try:
        output = decode_record(stdout)
    except ValueError:
        return {**unverified, "evidence_incomplete": True}
    excluded = evidence_exclusion(output)
    if excluded or not isinstance(admitted_contract, dict):
        return {**unverified, **excluded}
    try:
        observed = trial_custody.validate_measurement_receipt(host_receipt if host_receipt is not None else output)
        digest = canonical_sha256(observed)
    except (ValueError, RecursionError):
        return {**unverified, "evidence_incomplete": True}
    producer = observed["producer_kind"]
    bindings = admitted_contract.get("authenticated_receipts", {})
    if (not sha256(verifier_sha256) or admitted_contract.get("verifier_sha256") != verifier_sha256
            or not isinstance(bindings, dict) or observed["candidate_commit"] != candidate
            or observed["comparator_commit"] != comparator):
        return {**unverified, "evidence_incomplete": True}
    if host_receipt is not None:
        if (producer != "host_collector_verified"
                or (output != {"measurement_ref": digest} and canonical_sha256(output) != digest)):
            return {**unverified, "evidence_incomplete": True}
    elif producer != "pinned_local_verifier" or admitted_contract.get("producer_kind") != producer:
        return {**unverified, "evidence_incomplete": True}
    op_id = observed["op_id"]
    if producer == "pinned_local_verifier" and op_id not in bindings:
        # Only the host calls this branch after pin, sandbox and teardown verification.
        bindings = {**bindings, op_id: digest}
    bound = {**admitted_contract, "authenticated_receipts": bindings}
    if not trial_custody.authenticated_measurement(observed, admitted_contract=bound):
        return {**unverified, "evidence_incomplete": True}
    eligible = trial_custody.is_promotion_eligible_measurement(observed, admitted_contract=bound)
    return {
        "producer_kind": producer, "measurement_ref": digest, "contract_sha256": observed["contract_sha256"],
        "op_id": op_id, "ordinal": observed["ordinal"], "request_sha256": observed["request_sha256"],
        "package_sha256": observed["package_sha256"],
        "measurement_status": observed["status"], "is_promotion_eligible_measurement": eligible,
        **trial_custody.measurement_exclusions(observed, admitted_contract=bound),
        **({"measured_gain": True} if eligible else {}),
    }


def _expected_comparator_for_contract(
    contract: dict,
    *,
    candidate: str,
    round_start_head: str | None,
    baseline_head: str | None,
) -> str | None:
    if (
        round_start_head
        and candidate == round_start_head
        and isinstance(baseline_head, str)
        and baseline_head
        and baseline_head != candidate
        and (
            contract.get("measurement_role") == "final"
            or (
                contract.get("measurement_role") == "comparable"
                and contract.get("purpose") == "trial"
                and contract.get("comparator_commit") == baseline_head
            )
        )
    ):
        return baseline_head
    return round_start_head


def verify_measurement_evidence(run_dir: Path, receipt: dict) -> None:
    """Recompute the original comparison from the sealed contract and terminal receipt on cold read."""
    check = receipt.get("acceptance_check") or {}
    ref = check.get("measurement_ref")
    if ref is None:
        if check.get("measured_gain") or check.get("is_promotion_eligible_measurement"):
            raise ValueError("Missing authenticated measurement receipt")
        return
    refs = check.get("verifier_inputs") or {}
    contract = decode_record(_measurement_bytes(run_dir, refs.get("contract", "")))
    observed = _measurement_bytes(run_dir, ref)
    remote = check.get("producer_kind") == "host_collector_verified"
    expected_comparator = _expected_comparator_for_contract(
        contract,
        candidate=receipt["round_end_head"],
        round_start_head=receipt["round_start_head"],
        baseline_head=receipt.get("baseline_head"),
    )
    if (contract.get("run_id") != run_dir.name or contract.get("round") != receipt["round"]
            or contract.get("comparator_commit") != expected_comparator
            or refs.get("receipt") != (ref if remote else None)
            or not sha256(check.get("verifier_sha256")) or contract.get("verifier_sha256") != check["verifier_sha256"]):
        raise ValueError("Measurement evidence differs from its frozen verifier inputs")
    result = verifier_observations(
        observed, receipt["round_end_head"], expected_comparator,
        admitted_contract=contract, host_receipt=decode_record(observed) if remote else None,
        verifier_sha256=check["verifier_sha256"],
    )
    if (result.get("measurement_ref") != ref or result.get("measured_gain") is not check.get("measured_gain")
            or any(check.get(key) != value for key, value in result.items())):
        raise ValueError("Sealed measurement differs from its original verifier result")


def _stage_verifier_inputs(run_dir: Path, policy_dir: Path, spec: dict, request: ws_identity.CaptureRequest, candidate: str) -> dict:
    refs = spec.get("verifier_inputs")
    if refs is None:
        return {}
    if (not isinstance(refs, dict) or not {"contract"} <= refs.keys() <= {"contract", "receipt"}
            or not all(sha256(digest) for digest in refs.values()) or not sha256(spec.get("verifier_sha256"))):
        raise ValueError("Invalid pinned verifier input references")
    inputs = {}
    for kind, digest in refs.items():
        ws_identity._check_capture_controls(request.deadline, request.stop_requested)
        raw = _measurement_bytes(run_dir, digest)
        inputs[kind] = decode_record(raw)
        write_atomic_bytes(policy_dir / f"{kind}.json", raw, mode=0o400, exclusive=True)
    contract = inputs["contract"]
    expected_comparator = _expected_comparator_for_contract(
        contract,
        candidate=candidate,
        round_start_head=request.round_start_head,
        baseline_head=request.baseline_head,
    )
    if (contract.get("run_id") != run_dir.name or contract.get("round") != request.round_num
            or contract.get("candidate_commit") != candidate or contract.get("comparator_commit") != expected_comparator
            or contract.get("verifier_sha256") != spec["verifier_sha256"]):
        raise ValueError("Measurement contract differs from the pinned run, round, candidate, comparator or verifier")
    if "receipt" in inputs:
        receipt = inputs["receipt"]
        if (receipt.get("producer_kind") != "host_collector_verified"
                or not trial_custody.authenticated_measurement(receipt, admitted_contract=contract)):
            raise ValueError("Host collection differs from the authenticated operation")
    elif contract.get("producer_kind") != "pinned_local_verifier":
        raise ValueError("A remote measurement requires a host collector receipt")
    return inputs


def producer_acceptance_passed(
    receipt: dict[str, Any], expected_acc: dict[str, Any], label: str,
) -> bool:
    return producer_acceptance_verdict(receipt, expected_acc, label) == "passed"


def producer_acceptance_verdict(
    receipt: dict[str, Any], expected_acc: dict[str, Any], label: str,
) -> Literal["passed", "rejected", "inconclusive"]:
    """Only a verified, completed product check can establish a conclusive rejection."""
    acc = receipt.get("acceptance_check")
    end_head = receipt.get("round_end_head")
    if (
        not isinstance(acc, dict)
        or acc.get("argv") != expected_acc["argv"]
        or acc.get("isolation") != expected_acc["isolation"]
        or type(acc.get("timeout_seconds")) is not int or acc.get("timeout_seconds") != expected_acc["timeout_seconds"]
        or acc.get("expose_output") is not expected_acc.get("expose_output", False)
        or acc.get("head") != end_head
        or acc.get("verifier_sha256") != expected_acc.get("verifier_sha256")
        or acc.get("packager_sha256") != expected_acc.get("packager_sha256")
        or (acc.get("measured_gain") and not expected_acc.get("verifier_sha256"))
        or acc.get("immutable_paths") != expected_acc.get("immutable_paths")
        or acc.get("overlay_from_baseline") != expected_acc.get("overlay_from_baseline")
        or acc.get("min_tests_executed") != expected_acc.get("min_tests_executed")
        or acc.get("junit_xml_relpath") != expected_acc.get("junit_xml_relpath")
    ):
        raise ValueError(f"{label} lacks matching sealed acceptance_command receipt")
    if acc.get("needs_reconciliation"):
        raise ValueError(f"{label} has unresolved acceptance_command cleanup reconciliation")
    if (
        not expected_acc.get("verifier_sha256")
        and expected_acc.get("immutable_paths")
        and acc.get("passed") is False
        and acc.get("reason") == "immutable_path_modified"
        and isinstance(acc.get("violating_paths"), list)
        and bool(acc["violating_paths"])
        and ws_identity.verified_clean(receipt)
        and receipt.get("post_acceptance_status_ok") is True
    ):
        return "rejected"
    profile = ws_sandbox.acceptance_profile(
        expected_acc, measurement_inputs=expected_acc.get("acceptance_profile") == "pinned_offline_verifier",
    )
    if (acc.get("requested_isolation") != profile or type(expected_acc.get("min_abi")) is not int
            or type(acc.get("observed_abi")) is not int or type(acc.get("writable_grants")) is not int):
        return "inconclusive"
    if profile == "read_only_detached" and any(key in acc for key in (
        "verifier_sha256", "verifier_inputs", "measurement_ref", "measurement_status", "producer_kind",
        "reused_check", "reused_attempt", "measured_gain", "is_promotion_eligible_measurement",
    )):
        return "inconclusive"
    try:
        controls = ws_sandbox.acceptance_controls(profile, acc["observed_abi"], acc["writable_grants"])
    except ValueError:
        return "inconclusive"
    if (controls["min_abi"] != expected_acc.get("min_abi")
            or any(type(acc.get(k)) is not type(v) or acc[k] != v for k, v in controls.items())):
        return "inconclusive"
    code = acc.get("exit_code")
    if not (
        acc.get("executed") is True
        and acc.get("sandboxed") is True
        and acc.get("tree_clean") is True
        and acc.get("wall_timed_out") is False
        and acc.get("limit_reason") is None
        and type(code) is int
        and acc.get("timed_out") is False
        and acc.get("mutated_workspace") is False
        and not acc.get("post_status_lines")
        and ws_identity.verified_clean(receipt)
        and receipt.get("post_acceptance_status_ok") is True
        and sha256(acc.get("workspace_sha256"))
        and isinstance(end_head, str)
        and bool(end_head)
        and acc.get("post_head") == end_head
    ):
        return "inconclusive"
    min_tests = expected_acc.get("min_tests_executed")
    if code == 0 and acc.get("passed") is True:
        if min_tests is not None:
            observed_tests = acc.get("tests_executed")
            if type(observed_tests) is not int or observed_tests < min_tests:
                return "inconclusive"
        return "passed"
    if (
        min_tests is not None
        and code == 0
        and acc.get("passed") is False
        and acc.get("reason") == "insufficient_tests_executed"
        and not expected_acc.get("verifier_sha256")
    ):
        return "rejected"
    if (code > 0 and acc.get("passed") is False and acc.get("reason") == f"nonzero_exit:{code}"
            and not expected_acc.get("verifier_sha256")):
        return "rejected"
    return "inconclusive"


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
    spec = capture_context["acceptance_spec"]
    payload: dict[str, Any] = {
        "schema_version": 2,
        "agent_run_id": agent_run_id,
        "head": head,
        "isolation": spec.get("isolation", "detached-worktree"),
        "requested_isolation": ws_sandbox.acceptance_profile(spec),
        **{k: spec[k] for k in ("min_abi", "packager_sha256", "verifier_sha256") if k in spec},
        "exit_code": res.exit_code,
        "timed_out": res.timed_out,
        "wall_timed_out": res.wall_timed_out,
        "elapsed": res.elapsed,
        "sandboxed": res.sandboxed,
        **(res.controls or {"effective_isolation": None}),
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
    if spec.get("expose_output"):
        payload["stdout_text"] = res.out_bytes.decode("utf-8", errors="replace")
        payload["stderr_text"] = res.err_bytes.decode("utf-8", errors="replace")
    write_atomic_bytes(path, canonical_json_bytes(payload), mode=0o600, exclusive=False)
    return path


def _acceptance_base_receipt(spec: dict[str, Any], end_head: str | None) -> dict[str, Any]:
    return {
        "argv": list(spec["argv"]),
        **{
            k: spec[k]
            for k in (
                "verifier_sha256", "packager_sha256", "min_abi",
                "immutable_paths", "overlay_from_baseline", "min_tests_executed", "junit_xml_relpath",
            )
            if k in spec
        },
        "isolation": str(spec.get("isolation") or "detached-worktree"),
        "timeout_seconds": int(spec["timeout_seconds"]),
        "expose_output": bool(spec.get("expose_output", False)),
        "head": end_head,
        "executed": False,
        "passed": False,
        "sandboxed": False,
        "requested_isolation": ws_sandbox.acceptance_profile(spec),
        "effective_isolation": None,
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


_MAX_JUNIT_XML_BYTES = 4 * 1024 * 1024
_MAX_JUNIT_XML_DEPTH = 64
_MAX_JUNIT_INT_DIGITS = 12


def _xml_local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _parse_nonneg_int(raw: str | None, *, default: int = 0) -> int | None:
    if raw is None:
        return default
    text = raw.strip()
    if not text or len(text) > _MAX_JUNIT_INT_DIGITS or not (text.isascii() and text.isdigit()):
        return None
    return int(text)


def _count_junit_node(elem: ET.Element, *, depth: int = 0) -> tuple[int, int, int, int] | None:
    """Walk concrete ``<testcase>`` nodes exactly once, returning (total, executed, failed_or_errored, skipped)."""
    if depth > _MAX_JUNIT_XML_DEPTH:
        return None
    tag = _xml_local_tag(elem.tag)
    if tag not in ("testsuite", "testsuites"):
        return None
    total = executed = failed_or_errored = skipped = 0
    for child in elem:
        child_tag = _xml_local_tag(child.tag)
        if child_tag == "testcase":
            if tag != "testsuite":
                return None
            # Reject nested testcase/testsuite inside a testcase.
            if any(_xml_local_tag(sub.tag) in ("testcase", "testsuite", "testsuites") for sub in child.iter() if sub is not child):
                return None
            total += 1
            sub_tags = {_xml_local_tag(sub.tag) for sub in child}
            if sub_tags & {"failure", "error"}:
                failed_or_errored += 1
            elif "skipped" in sub_tags:
                skipped += 1
            else:
                executed += 1
        elif child_tag == "testsuite":
            sub = _count_junit_node(child, depth=depth + 1)
            if sub is None:
                return None
            total += sub[0]
            executed += sub[1]
            failed_or_errored += sub[2]
            skipped += sub[3]
        elif child_tag == "testsuites":
            return None
        else:
            for descendant in child.iter():
                if _xml_local_tag(descendant.tag) in {
                    "testcase", "testsuite", "testsuites", "failure", "error", "skipped",
                }:
                    return None

    # Validate declared summary attributes (when present) against exact concrete <testcase> counts.
    if "tests" in elem.attrib:
        decl_tests = _parse_nonneg_int(elem.attrib["tests"])
        if decl_tests is None or decl_tests != total:
            return None
    if "failures" in elem.attrib or "errors" in elem.attrib:
        decl_fail = _parse_nonneg_int(elem.attrib.get("failures"), default=0)
        decl_err = _parse_nonneg_int(elem.attrib.get("errors"), default=0)
        if decl_fail is None or decl_err is None or decl_fail > 0 or decl_err > 0 or (decl_fail + decl_err) != failed_or_errored:
            return None
    if "skipped" in elem.attrib or "disabled" in elem.attrib:
        decl_skip = _parse_nonneg_int(elem.attrib.get("skipped"), default=0)
        decl_dis = _parse_nonneg_int(elem.attrib.get("disabled"), default=0)
        if decl_skip is None or decl_dis is None or (decl_skip + decl_dis) != skipped:
            return None
    return total, executed, failed_or_errored, skipped


def _parse_junit_xml_executed(raw: bytes) -> int | None:
    if not raw or len(raw) > _MAX_JUNIT_XML_BYTES:
        return None
    upper = raw.upper()
    if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
        return None
    try:
        root = ET.fromstring(raw)
        counts = _count_junit_node(root, depth=0)
    except (ET.ParseError, ValueError, LookupError, OverflowError, RecursionError):
        return None
    if counts is None:
        return None
    _, executed, failed_or_errored, _ = counts
    return None if failed_or_errored > 0 else executed


def _read_scratch_junit_xml(scratch_dir: Path, junit_xml_path: Path) -> bytes | None:
    root = scratch_dir.resolve()
    cur = junit_xml_path.parent
    while cur != root:
        if cur.is_symlink() or not cur.is_relative_to(root):
            return None
        cur = cur.parent
    if not os.path.lexists(junit_xml_path):
        return None
    try:
        with fixed_file(junit_xml_path.parent, junit_xml_path.name, "Acceptance JUnit XML") as (stream, info):
            if info.st_nlink != 1 or info.st_size <= 0 or info.st_size > _MAX_JUNIT_XML_BYTES:
                return None
            raw = stream.read(_MAX_JUNIT_XML_BYTES + 1)
    except (OSError, ValueError):
        return None
    return None if len(raw) > _MAX_JUNIT_XML_BYTES else raw


def _observe_tests_executed(
    *,
    scratch_dir: Path,
    junit_xml_path: Path | None,
) -> int | None:
    """Authoritative test execution floor verification via host-provisioned scratch JUnit XML only."""
    if junit_xml_path is None:
        return None
    try:
        raw = _read_scratch_junit_xml(scratch_dir, junit_xml_path)
        return _parse_junit_xml_executed(raw) if raw is not None else None
    except (OSError, ValueError, LookupError, ET.ParseError, OverflowError, RecursionError):
        return None


def _run_acceptance_command(
    run_dir: Path,
    request: ws_identity.CaptureRequest,
    resolved_ws: Path,
    end_head: str | None,
    capture_context: dict,
) -> tuple[dict[str, Any], ws_sandbox._AcceptanceExecResult | None]:
    """Execute host-owned acceptance_command at round_end_head against verified read-only materialization under Landlock."""
    agent_run_id, deadline, stop_requested = request.agent_run_id, request.deadline, request.stop_requested
    spec = capture_context["acceptance_spec"]
    argv = list(spec["argv"])
    isolation = str(spec.get("isolation") or "detached-worktree")
    timeout_seconds = int(spec["timeout_seconds"])
    base = _acceptance_base_receipt(spec, end_head)
    # Gate unsupported hosts BEFORE inspecting candidate HEAD, status, tree paths, or materializing files.
    host_sandbox_ok, host_sandbox_err = ws_sandbox.probe_acceptance_host_sandbox(
        resolved_ws, profile=base["requested_isolation"], min_abi=spec.get("min_abi"),
    )
    if not host_sandbox_ok:
        return {**base, "reason": host_sandbox_err or "sandbox_unavailable"}, None
    if end_head is None:
        return {**base, "reason": "no_commit_head"}, None
    rejected, pre_ignored = _check_candidate(resolved_ws, end_head, isolation, request)
    if rejected:
        return {**base, **rejected}, None
    immutable_paths = spec.get("immutable_paths") or ()
    if immutable_paths:
        baseline_head = request.baseline_head
        if not isinstance(baseline_head, str) or not ws_identity._HEX_HASH_RE.fullmatch(baseline_head):
            return {**base, "reason": "immutable_paths_missing_baseline"}, None
        try:
            diff_ok, violating, diff_err = ws_objects._diff_commit_tree_prefixes(
                resolved_ws, baseline_head, end_head, immutable_paths,
                deadline=deadline, stop_requested=stop_requested,
            )
        except ws_identity.CaptureTimeoutError:
            return {**base, "timed_out": True, "reason": "wall_timeout"}, None
        if not diff_ok:
            return {**base, "reason": f"immutable_path_check_failed: {diff_err[:160]}"}, None
        if violating:
            return {**base, "reason": "immutable_path_modified", "violating_paths": violating[:64]}, None
    overlay_paths = spec.get("overlay_from_baseline") or ()
    if overlay_paths and (
        not isinstance(request.baseline_head, str) or not ws_identity._HEX_HASH_RE.fullmatch(request.baseline_head)
    ):
        return {**base, "reason": "overlay_from_baseline_missing_baseline"}, None

    mutated = False
    post_head: str | None = end_head
    post_dirty: list[str] = []
    post_err = ""
    min_tests = spec.get("min_tests_executed")
    junit_rel = spec.get("junit_xml_relpath")
    tests_executed: int | None = None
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
                overlay_commit=request.baseline_head if overlay_paths else None,
                overlay_paths=overlay_paths,
            )
        except ws_identity.CaptureTimeoutError:
            return {**base, "timed_out": True, "reason": "wall_timeout"}, None
        if not mat_ok:
            return {**base, "reason": f"materialization_failed: {mat_err[:160]}"}, None
        capture_context["workspace_sha256"] = canonical_sha256(mat_manifest)
        packaging = base["requested_isolation"] == "read_only_detached"
        script = None
        if packaging or "verifier_sha256" in spec:
            role = "packager" if packaging else "verifier"
            script = policy_dir / f"{role}.py"
            digest = ws_sandbox.host_script_digest(argv, resolved_ws, packager=packaging, stage=script, request=request)
            if not digest or digest != spec[f"{role}_sha256"]:
                raise ValueError(f"Host {role} differs from frozen admission")
            argv[ws_sandbox.host_script_index(argv)] = str(script)
        inputs = _stage_verifier_inputs(run_dir, policy_dir, spec, request, end_head)
        junit_xml_path: Path | None = None
        if min_tests is not None or junit_rel is not None:
            if base["requested_isolation"] != "strict_acceptance":
                return {**base, "reason": "junit_xml_requires_strict_acceptance"}, None
            junit_xml_path = scratch_dir / (junit_rel or "junit.xml")
            if junit_xml_path.parent != scratch_dir:
                junit_xml_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if os.path.lexists(junit_xml_path):
                return {**base, "reason": "stale_junit_xml_before_launch"}, None
        launch = ws_sandbox.AcceptanceLaunch(
            run_dir, request, resolved_ws, mat_dir, scratch_dir, policy_dir, timeout_seconds, end_head,
            verifier=None if packaging else script,
            packager=script if packaging else None,
            measurement_contract=policy_dir / "contract.json" if "contract" in inputs else None,
            measurement_receipt=policy_dir / "receipt.json" if "receipt" in inputs else None,
            junit_xml=junit_xml_path,
        )
        res = ws_sandbox._execute_acceptance_subprocess(launch, argv)
        # Persist terminal outcome durably FIRST so downstream evidence parsing can never skip persistence.
        _persist_acceptance_outcome(
            run_dir, res, end_head,
            capture_context=capture_context,
        )
        if min_tests is not None:
            tests_executed = _observe_tests_executed(
                scratch_dir=scratch_dir,
                junit_xml_path=junit_xml_path,
            )
        try:
            if packaging and res.executed and not res.timed_out:
                launch.validate_staged(argv)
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
        and not res.wall_timed_out
        and res.controls is not None
        and res.limit_reason is None
        and res.exit_code == 0
    )
    if min_tests is not None and passed and (tests_executed is None or tests_executed < min_tests):
        passed = False
        reason = "insufficient_tests_executed"
    receipt: dict[str, Any] = {
        **base,
        "workspace_sha256": capture_context["workspace_sha256"],
        "executed": executed,
        "passed": passed,
        "reason": reason,
        **({"tests_executed": tests_executed} if tests_executed is not None else {}),
        "exit_code": res.exit_code,
        "timed_out": res.timed_out,
        "wall_timed_out": res.wall_timed_out,
        "tree_clean": res.tree_clean and cleanup_ok,
        "mutated_workspace": mutated,
        "post_head": post_head,
        "elapsed_seconds": res.elapsed,
        "sandboxed": res.sandboxed,
        "limit_reason": res.limit_reason,
        **(res.controls or {}),
        "stdout_sha256": hashlib.sha256(res.out_bytes).hexdigest(),
        "stderr_sha256": hashlib.sha256(res.err_bytes).hexdigest(),
        "stdout_bytes": len(res.out_bytes),
        "stderr_bytes": len(res.err_bytes),
        "stdout_truncated": res.out_trunc,
        "stderr_truncated": res.err_trunc,
    }
    if passed and isolation == "detached-worktree" and launch.verifier is None and not res.out_trunc and res.out_bytes.lstrip().startswith(b"{"):
        # A detached packaging verifier may attest the installed inventory without exposing its stdout.
        with suppress(ValueError, RecursionError):
            observation = decode_record(res.out_bytes)
            inventory = observation.get("product_inventory")
            pin = observation.get("product_inventory_sha256")
            if (isinstance(inventory, dict) and inventory and all(k.strip() and sha256(v) for k, v in inventory.items())
                    and ("product_inventory_sha256" not in observation or pin == canonical_sha256(inventory))):
                receipt["product_inventory_sha256"] = canonical_sha256(inventory)
            elif "product_inventory" not in observation and sha256(pin):
                receipt["product_inventory_sha256"] = pin
    if launch.verifier is not None:
        # An abort is evidence about the attempt even when the process reports no gain.
        verified = passed and not res.out_trunc
        verifier_comparator = (
            inputs["contract"]["comparator_commit"]
            if "contract" in inputs
            else request.round_start_head
        )
        observations = verifier_observations(
            res.out_bytes, end_head, verifier_comparator,
            admitted_contract=inputs.get("contract") if verified else None,
            host_receipt=inputs.get("receipt"), verifier_sha256=spec["verifier_sha256"],
        )
        if not verified:
            observations["evidence_incomplete"] = True
        if inputs:
            receipt["verifier_inputs"] = dict(spec["verifier_inputs"])
        if digest := observations.get("measurement_ref"):
            observed = inputs.get("receipt") or decode_record(res.out_bytes)
            ws_evidence._publish_evidence_bytes(run_dir / "artifacts/measurements", digest + ".json", canonical_json_bytes(observed))
        receipt.update(observations)
        # A local exit code cannot acknowledge cleanup of the original remote job.
        # The sealed collector receipt is authoritative even if verification failed.
        if (("receipt" in inputs and inputs["receipt"].get("cleanup_confirmed") is not True)
                or observations.get("needs_reconciliation")):
            receipt.update(needs_reconciliation=True, passed=False, evidence_incomplete=True)
            if passed:
                receipt["reason"] = "measurement_cleanup_unconfirmed"
        if verifier_comparator and end_head and verifier_comparator != end_head:
            with suppress(ws_identity.CaptureTimeoutError, OSError, ValueError):
                diff_ok, diff_text, _, _ = ws_identity._run_git(
                    resolved_ws,
                    ["diff", "--no-ext-diff", "--no-textconv", verifier_comparator, end_head, "--"],
                    max_bytes=ws_identity.MAX_DIFF_BYTES,
                    deadline=time.monotonic() + ws_manifest._ACCEPTANCE_POST_GRACE_SECONDS,
                    stop_requested=stop_requested,
                )
                if diff_ok and diff_text:
                    risk_flags = trial_custody.scan_optimization_risk_flags(diff_text)
                    if risk_flags:
                        receipt["optimization_risk_flags"] = risk_flags
    if not res.tree_clean or not cleanup_ok:
        receipt["needs_reconciliation"] = True
    if post_dirty:
        receipt["post_status_lines"] = post_dirty[:ws_manifest._MAX_ACCEPTANCE_STATUS_LINES]
    return receipt, res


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
