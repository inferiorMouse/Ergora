"""Shared cluster observation types and bounded command execution."""

from __future__ import annotations

import hashlib
import math
import re
import subprocess
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

ReleaseVerdict = Literal["released", "not_allocated", "active", "unknown"]

CommandRunner = Callable[[list[str], float], subprocess.CompletedProcess[bytes]]


def utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def validate_timeout(timeout: float) -> float:
    if not isinstance(timeout, int | float) or isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Timeout must be a finite positive number of seconds")
    return float(timeout)


def default_run_command(argv: list[str], timeout: float) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        argv,
        capture_output=True,
        check=False,
        timeout=timeout,
    )


def run_safely(
    runner: CommandRunner,
    argv: list[str],
    timeout: float,
) -> tuple[subprocess.CompletedProcess[bytes] | None, str | None]:
    try:
        return runner(argv, timeout), None
    except subprocess.TimeoutExpired:
        return None, f"Command {argv[0]!r} timed out after {timeout}s"
    except FileNotFoundError:
        return None, f"Command {argv[0]!r} is not installed or not on PATH"
    except OSError as error:
        return None, f"Command {argv[0]!r} failed to launch: {error}"


def validate_identifier(value: str, pattern: re.Pattern[str], label: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError(f"Invalid {label}: {value!r}")
    return value


@dataclass(frozen=True)
class ObservationTarget:
    allocator: str
    job_id: str
    scope: str | None


def unknown_observation(
    target: ObservationTarget,
    job_state: str,
    reason: str,
    raw: bytes = b"",
    details: dict[str, Any] | None = None,
) -> JobReleaseObservation:
    return JobReleaseObservation(
        allocator=target.allocator,
        job_id=target.job_id,
        scope=target.scope,
        job_state=job_state,
        release_verdict="unknown",
        safe_to_reuse_conflicting_allocation=False,
        observed_at=utc_now(),
        raw_sha256=sha256_bytes(raw),
        reason=reason,
        details=details or {},
    )


@dataclass(frozen=True)
class JobReleaseObservation:
    """Read-only, honest observation of a cluster job's resource release state."""

    allocator: str
    job_id: str
    scope: str | None
    job_state: str
    release_verdict: ReleaseVerdict
    safe_to_reuse_conflicting_allocation: bool
    observed_at: str
    raw_sha256: str
    reason: str
    details: dict[str, Any] = field(default_factory=dict)
    schema_version: int = 1

    def __post_init__(self) -> None:
        expected_safe = self.release_verdict in ("released", "not_allocated")
        if self.safe_to_reuse_conflicting_allocation != expected_safe:
            raise ValueError(
                "safe_to_reuse_conflicting_allocation must be True if and only if "
                "release_verdict is 'released' or 'not_allocated'"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "allocator": self.allocator,
            "job_id": self.job_id,
            "scope": self.scope,
            "job_state": self.job_state,
            "release_verdict": self.release_verdict,
            "safe_to_reuse_conflicting_allocation": self.safe_to_reuse_conflicting_allocation,
            "observed_at": self.observed_at,
            "raw_sha256": self.raw_sha256,
            "reason": self.reason,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class QuotaSnapshot:
    """Read-only snapshot of cluster partition/namespace/pool capacity."""

    allocator: str
    scope: str
    observed_at: str
    raw_sha256: str
    resources: dict[str, Any]
    note: str
    schema_version: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "allocator": self.allocator,
            "scope": self.scope,
            "observed_at": self.observed_at,
            "raw_sha256": self.raw_sha256,
            "resources": dict(self.resources),
            "note": self.note,
        }


class ClusterAllocator(ABC):
    """Read-only adapter contract for observing multi-node cluster allocators."""

    name: str
    description: str

    @abstractmethod
    def probe(self) -> dict[str, Any]:
        """Check local CLI availability without mutating cluster state."""

    @abstractmethod
    def observe_job_release(
        self,
        job_id: str,
        *,
        scope: str | None = None,
        timeout: float = 30.0,
    ) -> JobReleaseObservation:
        """Inspect whether a specific cluster job's resources have been released."""

    @abstractmethod
    def observe_quota(
        self,
        *,
        scope: str | None = None,
        timeout: float = 30.0,
    ) -> QuotaSnapshot:
        """Read current partition, namespace, or pool quota metadata."""
