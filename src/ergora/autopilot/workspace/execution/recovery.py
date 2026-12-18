"""Reconcile abandoned acceptance processes and scratch material before resuming."""

from __future__ import annotations

import os
import re
import signal
import stat
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any

from ergora.agents.backend_adapters.antigravity import cleanup_workspace_scratch_dir
from ergora.autopilot.workspace.execution import cleanup as ws_cleanup
from ergora.autopilot.workspace.execution import supervision as ws_supervision
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.evidence import agent_sources
from ergora.runtime.process import process_identity
from ergora.storage.assets import fixed_file, is_link, parse_json
from ergora.storage.state import State


def _read_leader_record(run_output: Path, filename: str) -> dict[str, Any] | None:
    if not os.path.lexists(run_output / filename):
        return None
    with fixed_file(run_output, filename, "Workspace process lifecycle") as (stream, details):
        if details.st_size > 8192:
            raise ValueError(f"Oversized process lifecycle record: {filename}")
        data = parse_json(stream.read(8193).decode("utf-8"), "Workspace process lifecycle", finite=True, bounded=True)
    return data if isinstance(data, dict) else None


def _confirmed_subreaper_exit(leader: dict, exited: dict | None) -> bool:
    return (leader.get("subreaper") is True and isinstance(leader.get("leader"), dict)
            and type(leader.get("pgid")) is int and leader["pgid"] == leader["leader"].get("pid")
            and exited is not None and exited.get("subtree_cleanup_confirmed") is True
            and exited.get("leader") == leader["leader"] and exited.get("pgid") == leader["pgid"])


def grader_cleanup_confirmed(output: Path) -> bool:
    """A lost grader's original subreaper can finish cleanup after the driver has exited."""
    try:
        leader = _read_leader_record(output, "process-leader.json")
        exited = _read_leader_record(output, "process-exited.json")
        return leader is not None and _confirmed_subreaper_exit(leader, exited)
    except (OSError, ValueError):
        return False


def _check_writer_process_terminated(state: State, project_id: str, agent_run_id: str) -> tuple[bool, str]:
    run_output = state.root / "runs" / agent_run_id
    try:
        leader_rec = _read_leader_record(run_output, "process-leader.json") if run_output.is_dir() else None
        exited_rec = _read_leader_record(run_output, "process-exited.json") if run_output.is_dir() else None
    except (OSError, ValueError) as error:
        return False, f"Could not inspect workspace writer process identity: {error}"
    if exited_rec is not None and exited_rec.get("subtree_cleanup_confirmed") is False:
        return False, f"Workspace writer {agent_run_id} subtree cleanup was unconfirmed"
    if leader_rec is not None:
        if leader_rec.get("subreaper") is True and not _confirmed_subreaper_exit(leader_rec, exited_rec):
            leader_info = leader_rec.get("leader")
            if isinstance(leader_info, dict):
                process_identity.signal_verified_leader_pidfd(leader_info, int(signal.SIGTERM))
            return False, f"Workspace writer {agent_run_id} subreaper subtree cleanup is unconfirmed"
        return process_identity.terminate_and_confirm_leader(
            leader_rec.get("leader") or {},
            pgid=leader_rec.get("pgid"),
            env_marker=agent_run_id.encode("ascii"),
        )
    return _terminal_writer_status(state, project_id, agent_run_id)


def _terminal_writer_status(state: State, project_id: str, agent_run_id: str) -> tuple[bool, str]:
    if not agent_sources.run_id_exists(state, agent_run_id):
        return True, "No native workspace run record created"
    try:
        meta = agent_sources.record(state, project_id, agent_run_id)
        status = meta.get("status") if isinstance(meta, dict) else None
    except (OSError, ValueError) as error:
        return False, f"Could not inspect native workspace run record for {agent_run_id}: {error}"
    if status not in ws_identity._TERMINAL_NATIVE_STATUSES:
        return False, f"Workspace writer {agent_run_id} has non-terminal status={status!r} without durable process identity"
    return True, f"Workspace writer {agent_run_id} ended in terminal status={status!r}"


def _verify_durable_reap_receipt(parent: Path, receipt_name: Any, expected_supervisor_pid: Any) -> bool:
    if not isinstance(receipt_name, str) or not receipt_name.startswith("accept-") or not receipt_name.endswith(".reaped.json"):
        return False
    if "/" in receipt_name or "\\" in receipt_name:
        return False
    if not os.path.lexists(parent / receipt_name):
        return False
    try:
        data = _read_leader_record(parent, receipt_name)
    except (OSError, ValueError):
        return False
    return (
        isinstance(data, dict)
        and data.get("schema_version") == 1
        and data.get("reaped") is True
        and type(expected_supervisor_pid) is int
        and data.get("supervisor_pid") == expected_supervisor_pid
    )


def _confirm_reap(path: Path, leader: dict, marker: str, reap_name: Any) -> tuple[bool, str]:
    # Never certify same-boot cleanup after losing the subreaper without a durable ECHILD receipt.
    recorded_boot = leader.get("boot_id")
    try:
        current_boot: str | None = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return False, f"Could not read host boot_id while reconciling {path.name}"
    rebooted = isinstance(recorded_boot, str) and recorded_boot != current_boot
    if not rebooted:
        raw_start = leader.get("start_ticks")
        min_start = int(raw_start) if (isinstance(raw_start, int) or (isinstance(raw_start, str) and raw_start.isdigit())) else None
        # Best-effort terminate any visible marker-bearing descendants even when ECHILD proof is missing.
        ws_supervision._terminate_and_confirm_marker_descendants(marker, min_starttime=min_start)
        if not _verify_durable_reap_receipt(path.parent, reap_name, leader.get("pid")):
            return (
                False,
                f"Acceptance supervisor exited without durable whole-tree ECHILD receipt on current boot ({path.name})",
            )
    return True, ""


def _reconcile_acceptance_leader_file(path: Path) -> tuple[bool, str]:
    if not os.path.lexists(path):
        return True, ""
    try:
        leader_rec = _read_leader_record(path.parent, path.name)
    except (OSError, ValueError) as error:
        return False, f"Could not inspect acceptance_command process identity ({path.name}): {error}"
    if not isinstance(leader_rec, dict) or not isinstance(leader_rec.get("leader"), dict):
        return False, f"Malformed acceptance_command leader record: {path.name}"
    return _reap_leader(path, leader_rec)


def _reap_leader(path: Path, leader_rec: dict) -> tuple[bool, str]:
    marker_raw = leader_rec.get("marker")
    if not isinstance(marker_raw, str) or not marker_raw.strip():
        return False, f"Malformed acceptance_command leader record (missing marker): {path.name}"
    marker = marker_raw.strip()
    marker_bytes = marker.encode("ascii", errors="ignore")
    if not marker_bytes:
        return False, f"Malformed acceptance_command leader record (invalid marker): {path.name}"
    leader = leader_rec["leader"]
    ok, detail = process_identity.terminate_and_confirm_leader(
        leader, pgid=leader_rec.get("pgid"), env_marker=marker_bytes,
    )
    if not ok:
        return False, detail
    reap_name = leader_rec.get("reap_receipt")
    if sys.platform == "linux":
        confirmed, failure = _confirm_reap(path, leader, marker, reap_name)
        if not confirmed:
            return False, failure
    if isinstance(reap_name, str) and "/" not in reap_name and "\\" not in reap_name:
        with suppress(OSError):
            (path.parent / reap_name).unlink(missing_ok=True)
    with suppress(OSError):
        path.unlink(missing_ok=True)
    return True, detail


def _verified_owned_scratch_dir(
    scratch_parent: Path, entry: Any, *, expected_name: str,
) -> tuple[bool, str | None, int | None, int | None, str]:
    if not isinstance(entry, dict):
        return False, None, None, None, "missing directory identity entry"
    raw_path = entry.get("path")
    name = entry.get("name")
    if not isinstance(raw_path, str) or not raw_path or not isinstance(name, str) or name != expected_name:
        return False, None, None, None, f"unexpected directory name {name!r}"
    if "/" in name or "\\" in name or name in (".", ".."):
        return False, None, None, None, f"unsafe directory name {name!r}"
    candidate = scratch_parent / name
    if Path(raw_path) != candidate:
        return False, None, None, None, f"path {raw_path!r} outside run-owned scratch parent {scratch_parent}"
    return _scratch_identity(candidate, entry, name)


def _scratch_identity(candidate: Path, entry: dict, name: str):
    if not os.path.lexists(candidate):
        # Absent directory: skip deletion entirely rather than enqueueing an unverified name.
        return True, None, None, None, ""
    if is_link(candidate):
        return False, None, None, None, f"refusing symlink cleanup target: {candidate}"
    if os.name == "posix":
        st = candidate.lstat()
        if not stat.S_ISDIR(st.st_mode):
            return False, None, None, None, f"refusing non-directory cleanup target: {candidate}"
        rec_dev, rec_ino = entry.get("st_dev"), entry.get("st_ino")
        if type(rec_dev) is not int or type(rec_ino) is not int or (st.st_dev, st.st_ino) != (rec_dev, rec_ino):
            return False, None, None, None, f"missing or mismatched directory identity before cleanup: {candidate}"
        return True, name, rec_dev, rec_ino, ""
    return True, name, None, None, ""


def _reconcile_acceptance_materialization_file(run_dir: Path, path: Path) -> tuple[bool, str]:
    if not os.path.lexists(path):
        return True, ""
    prefix, suffix = "accept-", ".materialization.json"
    if not (path.name.startswith(prefix) and path.name.endswith(suffix)):
        return False, f"Unexpected acceptance materialization record name: {path.name}"
    expected_aid = path.name[len(prefix) : -len(suffix)]
    try:
        rec = _read_leader_record(path.parent, path.name)
    except (OSError, ValueError) as error:
        return False, f"Could not inspect acceptance_command materialization record ({path.name}): {error}"
    token = rec.get("attempt_token") if isinstance(rec, dict) else None
    if (
        not isinstance(rec, dict)
        or rec.get("agent_run_id") != expected_aid
        or not isinstance(token, str)
        or not re.fullmatch(r"[0-9a-f]{8,32}", token)
    ):
        return False, f"Malformed or mismatched acceptance_command materialization record: {path.name}"
    scratch_parent = (run_dir / "artifacts" / "workspace-scratch").resolve()
    if rec.get("parent_dir") != str(scratch_parent):
        return False, f"Refusing acceptance materialization outside run-owned scratch root: {rec.get('parent_dir')!r}"
    return _remove_owned_entries(path, rec, scratch_parent, f"{expected_aid}-{token}")


def _remove_owned_entries(path: Path, rec: dict, scratch_parent: Path, suffix: str) -> tuple[bool, str]:
    entries_to_check: list[tuple[str, str]] = [
        ("materialization", f"mat-{suffix}"),
        ("scratch", f"scratch-{suffix}"),
    ]
    if "policy" in rec:
        entries_to_check.append(("policy", f"policy-{suffix}"))
    targets: list[tuple[str, int | None, int | None]] = []
    for key, exact_name in entries_to_check:
        ok_entry, d_name, d_dev, d_ino, err = _verified_owned_scratch_dir(
            scratch_parent, rec.get(key), expected_name=exact_name,
        )
        if not ok_entry:
            return False, f"Refusing unsafe acceptance cleanup target ({path.name}, {key}): {err}"
        if d_name is not None:
            targets.append((d_name, d_dev, d_ino))
    for d_name, d_dev, d_ino in targets:
        if not ws_cleanup._remove_materialized_dir_at(scratch_parent, d_name, expected_dev=d_dev, expected_ino=d_ino):
            return False, f"Could not confirm removal of acceptance directory: {scratch_parent / d_name}"
    with suppress(OSError):
        path.unlink(missing_ok=True)
    return True, ""


def _reconcile_acceptance_leader(run_dir: Path, agent_run_id: str) -> tuple[bool, str]:
    ok, detail = _reconcile_acceptance_leader_file(ws_supervision._acceptance_leader_path(run_dir, agent_run_id))
    if not ok:
        return False, detail
    return _reconcile_acceptance_materialization_file(run_dir, ws_supervision._acceptance_materialization_path(run_dir, agent_run_id))


def has_pending_acceptance_artifacts(run_dir: Path) -> bool:
    """Return True if any unresolved acceptance leader or materialization record exists under run_dir."""
    ws_root = run_dir / "artifacts" / "workspace"
    if not ws_root.is_dir():
        return False
    return any(
        entry.name.startswith("accept-") and entry.name.endswith((".leader.json", ".materialization.json"))
        for entry in ws_root.iterdir()
    )


def reconcile_run_acceptance_artifacts(run_dir: Path) -> tuple[bool, str]:
    """Reconcile all outstanding acceptance leader and materialization records independently of in_flight."""
    ws_root = run_dir / "artifacts" / "workspace"
    if not ws_root.is_dir():
        return True, ""
    entries = sorted(ws_root.iterdir(), key=lambda p: p.name)
    for entry in entries:
        if entry.name.startswith("accept-") and entry.name.endswith(".leader.json"):
            ok, detail = _reconcile_acceptance_leader_file(entry)
            if not ok:
                return False, detail
    for entry in entries:
        if entry.name.startswith("accept-") and entry.name.endswith(".materialization.json"):
            ok, detail = _reconcile_acceptance_materialization_file(run_dir, entry)
            if not ok:
                return False, detail
    return True, ""


def reconcile_stopped_writer(state: State, run: dict[str, Any], entry: dict[str, Any]) -> tuple[bool, str]:
    """Confirm that a lost or stopping workspace writer and any acceptance subprocess have exited."""
    agent_run_id = str(entry.get("agent_run_id") or "")
    if entry.get("used_custom_runner"):
        return False, f"Custom workspace runner attempt {agent_run_id} termination is unconfirmed"
    if ws_identity._RUN_ID_RE.fullmatch(agent_run_id) is None:
        return False, "Workspace attempt lacks a valid agent_run_id"
    project_id = str(run.get("project") or "")
    ok, detail = _check_writer_process_terminated(state, project_id, agent_run_id)
    if not ok:
        return False, detail
    run_id = str(run.get("run_id") or "")
    if run_id:
        acc_ok, acc_detail = _reconcile_acceptance_leader(state.root / "autopilot" / "runs" / run_id, agent_run_id)
        if not acc_ok:
            return False, acc_detail
    ws_dir = Path(entry["workspace_dir"]) if isinstance(entry.get("workspace_dir"), str) else (
        Path(run["config"]["workspace_dir"]) if (run.get("config") or {}).get("workspace_dir") else None
    )
    if not cleanup_workspace_scratch_dir(state.root / "runs" / f"{agent_run_id}.protocol", cwd=ws_dir):
        return False, f"Workspace writer {agent_run_id} scratch HOME cleanup is unconfirmed"
    return True, f"Workspace writer {agent_run_id} confirmed terminated and scratch cleaned"
