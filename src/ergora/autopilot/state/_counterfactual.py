"""Bind the detached package to a single host comparison and its immutable winning archive."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from ergora.autopilot.state import _records
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.receipts import acceptance
from ergora.identity import canonical_json_bytes, canonical_sha256, sha256
from ergora.improvement import template_forge_eval as forge
from ergora.runtime import landlock
from ergora.storage import assets, blobs
from ergora.storage.state import State

CHECK = forge.COUNTERFACTUAL_CHECK
Reserve = Callable[[dict, float, forge.HostRunner], forge.HostRunner]
IDENTITY = ("run_id", "workspace_sha256", "comparison_manifest_sha256", "archive_sha256", "comparative_verdict",
            "writer_arm", "writer_product_inventory_sha256", "winner_arm", "winner_product_inventory", "winner_arm_digests")
_FIELDS = ("check_id", "subject_digest", "round", "status", "exit_code", "writer_leaf", "writer_attempt",
           "product_inventory_sha256", *IDENTITY)


class CheckFailed(ValueError):
    """A negative result on this writer attempt can only be repaired by revision."""


def scope(run: dict, writer: dict, command: dict | None) -> dict:
    """Use only the verified capture of this attempt and the admitted detached verifier."""
    path = writer["path"]
    node = run["node_states"][path]
    capture = node.get("workspace_receipt") or {}
    check = capture.get("acceptance_check") or {}
    if (not ws_identity.workspace_authorized(run["config"], writer) or node["status"] != "completed"
            or node.get("completed_round") != run["round"] or capture.get("round") != run["round"]
            or capture.get("instance") != path or not node.get("last_run_id")
            or capture.get("agent_run_id") != node["last_run_id"] or not ws_identity.verified_clean(capture)):
        raise ValueError("Missing clean writer capture for this round and attempt")
    if not command or command["isolation"] != "detached-worktree" or "verifier_sha256" in command:
        raise ValueError("A detached-worktree packaging check is required")
    verdict = acceptance.producer_acceptance_verdict(capture, command, path)
    if verdict == "rejected":
        raise CheckFailed("Detached package acceptance failed")
    if verdict != "passed":
        raise ValueError("Detached package acceptance was unavailable")
    if (check.get("stdout_truncated") is not False or not sha256(check.get("workspace_sha256"))
            or not sha256(check.get("product_inventory_sha256"))):
        raise ValueError("Detached acceptance lacks a workspace or product inventory digest")
    return {"run_id": run["run_id"], "round": run["round"], "leaf": path, "attempt": node["last_run_id"],
            "head": capture["round_end_head"], "workspace_sha256": check["workspace_sha256"],
            "product_inventory_sha256": check["product_inventory_sha256"]}


def latest(checks: list[dict], subject: dict) -> dict | None:
    return next((item for item in reversed(checks) if item.get("check_id") == CHECK
                 and item.get("round") == subject["round"] and item.get("subject_digest") == subject["head"]
                 and item.get("writer_leaf") == subject["leaf"] and item.get("writer_attempt") == subject["attempt"]), None)


def _machine_receipt(receipt: dict, subject: dict) -> dict:
    if (latest([receipt], subject) is None or receipt.get("run_id") != subject["run_id"]
            or receipt.get("workspace_sha256") != subject["workspace_sha256"]
            or receipt.get("writer_product_inventory_sha256") != subject["product_inventory_sha256"]
            or (receipt["status"] == "passed" and receipt["product_inventory_sha256"] != subject["product_inventory_sha256"])):
        raise ValueError("Comparison differs from the detached writer package or attempt")
    # Do not disclose runtime settings, hidden workloads, grades or configuration text to the auditor.
    pins = receipt["winner_arm_digests"]
    visible = {name: pin for name, pin in pins.items() if sha256(pin)}
    if receipt["status"] == "passed":
        visible["arm_sha256"] = forge.winning_comparison(receipt)["arm_sha256"]
    elif pins:
        visible["arm_sha256"] = canonical_sha256(pins)
    return {**{name: receipt[name] for name in _FIELDS}, "winner_arm_digests": visible}


def _root(run_dir: Path, subject: dict) -> Path:
    return run_dir / "artifacts" / "counterfactual" / canonical_sha256(subject)


def _read(path: Path) -> dict:
    return assets.decode_record(assets.read_regular_bytes(path, reject_symlink_ancestors=True))


def has_seal(run_dir: Path, subject: dict) -> bool:
    return (_root(run_dir, subject) / "receipt.json").exists()


def _sealed_comparison(run_dir: Path, subject: dict) -> tuple[dict, bytes]:
    """Trust the original host seal, never a digest supplied by an agent or a replacement check."""
    root = _root(run_dir, subject)
    seal = _read(root / "receipt.json")
    if _read(root / "request.json") != {**subject, "comparison_manifest_sha256": seal["comparison_manifest_sha256"]}:
        raise ValueError("Comparison reservation differs from the sealed package")
    archive = blobs.get_blob(_records.database(run_dir), seal["archive_sha256"])
    observed = forge.replay_host_check(archive, trusted_sha256=seal["archive_sha256"])
    if observed["comparison_manifest_sha256"] != seal["comparison_manifest_sha256"]:
        raise ValueError("Comparison archive differs from the authorized manifest")
    return _machine_receipt(observed, subject), archive


def replay(run_dir: Path, subject: dict) -> dict:
    return _sealed_comparison(run_dir, subject)[0]


def _matches(check: dict, verified: dict) -> bool:
    return canonical_json_bytes({k: check.get(k) for k in _FIELDS}) == canonical_json_bytes(verified)


def arm_digests(run_dir: Path, subject: dict, check: dict) -> set[str]:
    """Even a losing arm or a failed comparison exposed its inputs to the grader."""
    verified, archive = _sealed_comparison(run_dir, subject)
    if not _matches(check, verified):
        raise ValueError("Comparison receipt differs from the sealed archive")
    digests = set()
    for arm in json.loads(archive)["body"]["binding"]["arms"].values():
        digests.add(arm["workflow_digest"])
        if arm.get("subject_digest"):
            digests.add(arm["subject_digest"])
        digests.update(arm["product_inventory"].values())
        for skills in arm["effective_skills"].values():
            digests.update(skills.values())
    return digests


def require_current(run_dir: Path, subject: dict, checks: list[dict], *, frozen: list[dict] | None = None) -> dict:
    verified = replay(run_dir, subject)
    for candidates in (checks,) if frozen is None else (checks, frozen):
        check = latest(candidates, subject)
        if verified["status"] != "passed" or check is None or not _matches(check, verified):
            raise ValueError("Required check does not certify the identical winning archive and arm")
    return verified


def evaluate(state: State, run_dir: Path, subject: dict, plan: forge.HostComparison, *,
             stop_requested: Callable[[], bool], reserve: Reserve) -> dict:
    """Reserve before the first grader process. An interrupted request can only import its original result."""
    manifest = plan.manifest.document()
    writer = manifest["writer_arm"]
    if (not writer or any(manifest[k] != v for k, v in subject.items() if k != "product_inventory_sha256")
            or canonical_sha256(manifest["arms"][writer]["product_inventory"]) != subject["product_inventory_sha256"]):
        raise ValueError("Unauthorized writer package or comparison scope")
    forge.validate_host_key(plan.key)
    root = _root(run_dir, subject)
    request = {**subject, "comparison_manifest_sha256": canonical_sha256(manifest)}
    archive = plan.archive
    if archive is None:
        if plan.runner is None or stop_requested():
            raise ValueError("Counterfactual grader unavailable")
        # Match HostRunner's independent writable policy before consuming its one reservation.
        abi = landlock.probe_landlock().abi_version or 0
        available, reason = landlock.probe_acceptance_sandbox(min_abi=landlock.acceptance_tier(abi), read_only=False)
        if not available:
            raise ValueError(f"Counterfactual grader unavailable ({reason})")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if (root / "request.json").exists():
            raise ValueError("Reconcile the original counterfactual reservation before continuing")
        runner = reserve(request, manifest["wall_seconds"], replace(plan.runner, stop_requested=stop_requested))
        try:
            assets.write_atomic_bytes(root / "request.json", canonical_json_bytes(request), exclusive=True)
        except FileExistsError as error:
            raise ValueError("Reconcile the original counterfactual reservation before continuing") from error
        archive = runner.compare(plan.stages, plan.manifest, key=plan.key)
    receipt = forge.host_check_receipt(archive, plan.stages, plan.manifest, key=plan.key)
    result = _machine_receipt(receipt, subject)
    assets.write_immutable_record(root / "request.json", request)
    digest = blobs.put_blob(state, archive, "application/json")
    assets.write_immutable_record(root / "receipt.json", {"archive_sha256": digest,
                                                         "comparison_manifest_sha256": request["comparison_manifest_sha256"]})
    return result
