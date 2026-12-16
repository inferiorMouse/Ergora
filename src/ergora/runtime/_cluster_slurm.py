"""Read Slurm queue, accounting and partition observations."""

from __future__ import annotations

import re
import shutil
from typing import Any

from ergora.runtime._cluster_contract import (
    ClusterAllocator,
    CommandRunner,
    JobReleaseObservation,
    QuotaSnapshot,
    ReleaseVerdict,
    _default_run_command,
    _run_safely,
    _sha256_bytes,
    _unknown_observation,
    _utc_now,
    _validate_identifier,
    _validate_timeout,
)

_SLURM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:+-]{0,127}$")
_SLURM_ACTIVE_STATES = frozenset(
    {
        "PENDING",
        "CONFIGURING",
        "RUNNING",
        "COMPLETING",
        "SUSPENDED",
        "STOPPED",
        "SIGNALING",
        "STAGE_OUT",
        "REQUEUED",
        "RESIZING",
    }
)
_SLURM_TERMINAL_STATES = frozenset(
    {
        "COMPLETED",
        "FAILED",
        "CANCELLED",
        "TIMEOUT",
        "NODE_FAIL",
        "OUT_OF_MEMORY",
        "PREEMPTED",
        "BOOT_FAIL",
        "DEADLINE",
    }
)


def _slurm_base_state(raw_state: str) -> str:
    token = raw_state.strip().split()[0] if raw_state.strip() else ""
    return token.rstrip("+").upper()


def _matches_slurm_job(row_id: str, job_id: str) -> bool:
    if not row_id or "." in row_id:
        return False
    return row_id == job_id or row_id.startswith((f"{job_id}_", f"{job_id}+"))


def _parse_slurm_sacct_rows(stdout: bytes, job_id: str) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for line in stdout.decode("utf-8", errors="replace").splitlines():
        parts = line.strip().split("|")
        if len(parts) < 7:
            continue
        job_id_col = parts[0].strip()
        raw_id_col = parts[1].strip()
        if "." in job_id_col or "." in raw_id_col:
            continue
        if _matches_slurm_job(job_id_col, job_id) or _matches_slurm_job(raw_id_col, job_id):
            rows.append(
                {
                    "job_id": job_id_col or raw_id_col,
                    "job_id_raw": raw_id_col,
                    "state": parts[2].strip(),
                    "nodelist": parts[3].strip(),
                    "elapsed_raw": parts[4].strip(),
                    "end": parts[5].strip(),
                    "exit_code": parts[6].strip(),
                }
            )
    return rows


def _parse_slurm_squeue_rows(stdout: bytes, job_id: str) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for line in stdout.decode("utf-8", errors="replace").splitlines():
        parts = line.strip().split("|")
        if len(parts) < 5:
            continue
        job_id_col = parts[0].strip()
        raw_id_col = parts[1].strip()
        if "." in job_id_col or "." in raw_id_col:
            continue
        if _matches_slurm_job(job_id_col, job_id) or _matches_slurm_job(raw_id_col, job_id):
            rows.append(
                {
                    "job_id": job_id_col or raw_id_col,
                    "job_id_raw": raw_id_col,
                    "state": parts[2].strip(),
                    "nodelist": parts[3].strip(),
                    "elapsed": parts[4].strip(),
                }
            )
    return rows


def _classify_slurm_row(row: dict[str, str]) -> tuple[ReleaseVerdict, str]:
    base_state = _slurm_base_state(row["state"])
    if base_state in _SLURM_ACTIVE_STATES:
        return "active", f"Slurm job {row['job_id']} is still active ({row['state']})"
    if base_state not in _SLURM_TERMINAL_STATES:
        return "unknown", f"Unrecognized Slurm state {row['state']!r} on {row['job_id']}"
    nodelist = row["nodelist"].strip()
    no_nodes = nodelist in ("", "None assigned", "(None)", "None")
    elapsed_zero = row["elapsed_raw"].isdigit() and int(row["elapsed_raw"]) == 0
    if no_nodes and elapsed_zero:
        return "not_allocated", f"Slurm job {row['job_id']} ended ({row['state']}) with zero assigned nodes"
    end_time = row["end"].strip()
    if end_time and end_time not in ("Unknown", "None", "N/A"):
        return "released", f"Slurm accounting recorded terminal state {row['state']} with end time {end_time}"
    return "unknown", f"Slurm terminal state {row['state']!r} on {row['job_id']} lacks a confirmed end timestamp"


def _aggregate_slurm_rows(rows: list[dict[str, str]]) -> tuple[str, ReleaseVerdict, str]:
    classified = [_classify_slurm_row(row) for row in rows]
    verdicts = [item[0] for item in classified]
    states = sorted({row["state"] for row in rows})
    summary_state = states[0] if len(states) == 1 else ",".join(states)
    if "active" in verdicts:
        reason = next(msg for verdict, msg in classified if verdict == "active")
        return summary_state, "active", reason
    if "unknown" in verdicts:
        reason = next(msg for verdict, msg in classified if verdict == "unknown")
        return summary_state, "unknown", reason
    if all(verdict == "not_allocated" for verdict in verdicts):
        return summary_state, "not_allocated", classified[0][1]
    return summary_state, "released", f"All {len(rows)} matching Slurm job record(s) confirmed released"


class SlurmAllocator(ClusterAllocator):
    """Read-only Slurm allocator observer using sacct -X, squeue, and sinfo.

    In ``observe_job_release``, ``scope`` selects a Slurm cluster name (``-M``).
    In ``observe_quota``, ``scope`` selects a Slurm partition name (``-p``).
    """

    name = "slurm"
    description = "Read-only Slurm job release and partition capacity observer (sacct/squeue/sinfo)."

    def __init__(self, *, runner: CommandRunner = _default_run_command) -> None:
        self._runner = runner

    def probe(self) -> dict[str, Any]:
        bins = {cmd: shutil.which(cmd) for cmd in ("sacct", "squeue", "sinfo")}
        return {
            "allocator": self.name,
            "available": bool(bins["sacct"] or bins["squeue"]),
            "executables": bins,
        }

    def observe_job_release(
        self,
        job_id: str,
        *,
        scope: str | None = None,
        timeout: float = 30.0,
    ) -> JobReleaseObservation:
        valid_id = _validate_identifier(job_id, _SLURM_ID_RE, "Slurm job ID")
        valid_cluster = _validate_identifier(scope, _SLURM_ID_RE, "Slurm cluster") if scope else None
        limit = _validate_timeout(timeout)

        target = (self.name, valid_id, valid_cluster)
        squeue_argv = ["squeue", "-h", "-j", valid_id, "-o", "%i|%A|%T|%N|%M"]
        if valid_cluster:
            squeue_argv.extend(["-M", valid_cluster])
        squeue_proc, squeue_err = _run_safely(self._runner, squeue_argv, limit)
        if squeue_err is not None:
            return _unknown_observation(target, "UNAVAILABLE", squeue_err)
        if squeue_proc is not None and squeue_proc.returncode == 0:
            active_rows = _parse_slurm_squeue_rows(squeue_proc.stdout, valid_id)
            if active_rows:
                return JobReleaseObservation(
                    allocator=self.name,
                    job_id=valid_id,
                    scope=valid_cluster,
                    job_state=active_rows[0]["state"],
                    release_verdict="active",
                    safe_to_reuse_conflicting_allocation=False,
                    observed_at=_utc_now(),
                    raw_sha256=_sha256_bytes(squeue_proc.stdout),
                    reason=f"{len(active_rows)} matching Slurm job/array task(s) remain active in squeue",
                    details={"source": "squeue", "rows": active_rows},
                )

        sacct_argv = [
            "sacct",
            "-X",
            "-j",
            valid_id,
            "--parsable2",
            "--noheader",
            "--format=JobID,JobIDRaw,State,NodeList,ElapsedRaw,End,ExitCode",
        ]
        if valid_cluster:
            sacct_argv.extend(["-M", valid_cluster])
        sacct_proc, sacct_err = _run_safely(self._runner, sacct_argv, limit)
        if sacct_err is not None or sacct_proc is None:
            return _unknown_observation(target, "UNAVAILABLE", sacct_err or "sacct unavailable")
        if sacct_proc.returncode != 0:
            return _unknown_observation(
                target,
                "UNAVAILABLE",
                f"sacct failed with return code {sacct_proc.returncode}",
                sacct_proc.stderr or sacct_proc.stdout,
                {"source": "sacct", "returncode": sacct_proc.returncode},
            )

        rows = _parse_slurm_sacct_rows(sacct_proc.stdout, valid_id)
        if not rows:
            return _unknown_observation(
                target,
                "NOT_FOUND",
                "Job ID not found in Slurm queue or accounting records",
                sacct_proc.stdout,
                {"source": "sacct"},
            )

        summary_state, verdict, reason = _aggregate_slurm_rows(rows)
        return JobReleaseObservation(
            allocator=self.name,
            job_id=valid_id,
            scope=valid_cluster,
            job_state=summary_state,
            release_verdict=verdict,
            safe_to_reuse_conflicting_allocation=verdict in ("released", "not_allocated"),
            observed_at=_utc_now(),
            raw_sha256=_sha256_bytes(sacct_proc.stdout),
            reason=reason,
            details={"source": "sacct", "rows": rows},
        )

    def observe_quota(
        self,
        *,
        scope: str | None = None,
        timeout: float = 30.0,
    ) -> QuotaSnapshot:
        valid_partition = _validate_identifier(scope, _SLURM_ID_RE, "Slurm partition") if scope else None
        limit = _validate_timeout(timeout)
        argv = ["sinfo", "-h", "-o", "%P|%D|%T|%G"]
        if valid_partition:
            argv.extend(["-p", valid_partition])
        proc, err = _run_safely(self._runner, argv, limit)
        if err is not None or proc is None:
            raise ValueError(err or "sinfo unavailable")
        if proc.returncode != 0:
            raise ValueError(f"sinfo failed with exit code {proc.returncode}")
        partitions: list[dict[str, Any]] = []
        for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
            parts = line.strip().split("|")
            if len(parts) < 4:
                continue
            partitions.append(
                {
                    "partition": parts[0].strip(),
                    "nodes": int(parts[1]) if parts[1].strip().isdigit() else parts[1].strip(),
                    "state": parts[2].strip(),
                    "gres": parts[3].strip(),
                }
            )
        return QuotaSnapshot(
            allocator=self.name,
            scope=valid_partition or "all-partitions",
            observed_at=_utc_now(),
            raw_sha256=_sha256_bytes(proc.stdout),
            resources={"partitions": partitions},
            note="Partition-level node and GRES summary from sinfo; does not bind to a single job lease.",
        )
