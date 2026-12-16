"""Commands, provider identities and observations shared by job runners."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath
from typing import Literal, Protocol

JobState = Literal[
    "pending", "running", "succeeded", "failed", "timed_out", "cancelling", "cancelled", "missing", "unknown"
]


def validate_label(value: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9](?:[-_.a-zA-Z0-9]{0,61}[a-zA-Z0-9])?", value):
        raise ValueError("Run and job IDs must be nonempty Kubernetes label values of at most 63 characters")


def resource_name(run_id: str, job_id: str) -> str:
    validate_label(run_id)
    validate_label(job_id)
    digest = hashlib.sha256(f"{run_id}\0{job_id}".encode()).hexdigest()
    return "ergora-" + digest[:40]


class JobPreparationStopped(InterruptedError):
    """Private launch preparation stopped before any payload was dispatched."""


BLACKBOX_KIND = "blackbox_node/v1"


@dataclass(frozen=True, slots=True)
class DeclaredOutput:
    name: str
    rel_path: str
    media_type: str
    max_bytes: int
    format_hint: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", self.name):
            raise ValueError("Invalid declared output name")
        if self.name.endswith(".") or PureWindowsPath(self.name).is_reserved():
            raise ValueError("Declared output requires a portable name")
        path = self.rel_path
        if (not isinstance(path, str) or not path or PurePosixPath(path).is_absolute()
                or PureWindowsPath(path).drive or any(part in ("", ".", "..") for part in path.split("/"))
                or any(part.endswith((".", " ")) or PureWindowsPath(part).is_reserved() for part in path.split("/"))
                or any(c in path for c in '\\:<>"|?*') or any(ord(c) < 32 for c in path)):
            raise ValueError("Declared output requires a confined relative path")
        if (not isinstance(self.media_type, str) or not self.media_type.strip()
                or (self.format_hint is not None and not isinstance(self.format_hint, str))
                or type(self.max_bytes) is not int or self.max_bytes < 0):
            raise ValueError("Invalid declared output media type, format or byte limit")


@dataclass(frozen=True, slots=True)
class JobSpec:
    run_id: str
    job_id: str
    command: tuple[str, ...]
    timeout_seconds: int
    image: str | None = None
    gpu_count: int = 0
    backoff_limit: int = 0
    working_directory: str | None = None

    kind: str | None = None
    executable_sha256: str | None = None
    env_allowlist: tuple[str, ...] | None = None
    declared_outputs: tuple[DeclaredOutput, ...] = ()
    isolation: str | None = None
    authority: str | None = None
    driver_sha256: str | None = None
    driver_arg: int = 0
    shared_export: dict | None = None
    staged_inputs: bool = False
    trusted_host_command: bool = False
    operation_key: str | None = None

    @property
    def blackbox(self) -> bool:
        return any(value is not None for value in (self.kind, self.executable_sha256, self.env_allowlist,
                   self.isolation, self.authority, self.shared_export, self.driver_sha256)) or bool(self.declared_outputs) or self.staged_inputs or self.trusted_host_command

    def __post_init__(self) -> None:
        if self.operation_key is not None and (not isinstance(self.operation_key, str) or not self.operation_key.strip()):
            raise ValueError("Job operation key must be nonempty")
        validate_label(self.run_id)
        validate_label(self.job_id)
        if (
            not isinstance(self.command, tuple)
            or not self.command
            or any(not isinstance(arg, str) or "\0" in arg for arg in self.command)
            or not self.command[0]
        ):
            raise ValueError("Job command requires a tuple of literal arguments and an executable")
        if type(self.timeout_seconds) is not int or not 1 <= self.timeout_seconds <= 2_147_483_647:
            raise ValueError("Job deadline must be a positive bounded number of whole seconds")
        if type(self.backoff_limit) is not int or not 0 <= self.backoff_limit <= 6:
            raise ValueError("Job backoff limit must be between zero and six")
        if type(self.gpu_count) is not int or not 0 <= self.gpu_count <= 1024:
            raise ValueError("GPU count must be a nonnegative integer of at most 1024")
        if self.working_directory is not None and (
            not isinstance(self.working_directory, str) or not self.working_directory or "\0" in self.working_directory
        ):
            raise ValueError("Invalid job working directory")
        self._validate_blackbox()

    def _validate_blackbox(self) -> None:
        if self.kind not in (None, BLACKBOX_KIND) or self.authority not in (None, "official", "exploratory"):
            raise ValueError("Invalid black-box contract or authority")
        for digest in (self.executable_sha256, self.driver_sha256):
            if digest is not None and (not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest)):
                raise ValueError("Invalid pinned executable or driver digest")
        if type(self.driver_arg) is not int or not 0 <= self.driver_arg < len(self.command):
            raise ValueError("Invalid pinned driver argument")
        if self.env_allowlist is not None and (not isinstance(self.env_allowlist, tuple)
                or any(not isinstance(k, str) or not re.fullmatch("[A-Za-z_][A-Za-z_0-9]*", k) for k in self.env_allowlist)
                or len(set(self.env_allowlist)) != len(self.env_allowlist)):
            raise ValueError("Invalid job environment allowlist")
        if self.isolation not in (None, "auto_bwrap_or_fallback", "landlock", "isolated_env"):
            raise ValueError("Unsupported job isolation requirement")
        if type(self.trusted_host_command) is not bool or self.trusted_host_command != (self.isolation == "isolated_env"):
            raise ValueError("Environment-only isolation requires an explicitly trusted host command")
        if self.blackbox and self.image is None and self.authority != "exploratory" and self.executable_sha256 is None:
            raise ValueError("Official local black-box Jobs require executable_sha256")
        if (any(not isinstance(o, DeclaredOutput) for o in self.declared_outputs)
                or len({o.name.casefold() for o in self.declared_outputs}) != len(self.declared_outputs)
                or len({o.rel_path.casefold() for o in self.declared_outputs}) != len(self.declared_outputs)):
            raise ValueError("Declared outputs require distinct names and paths")


@dataclass(frozen=True, slots=True)
class JobHandle:
    runner: str
    run_id: str
    job_id: str
    uid: str
    namespace: str = ""
    context: str = ""
    controller_label: str = ""


@dataclass(frozen=True, slots=True)
class JobObservation:
    state: JobState
    returncode: int | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class JobArtifacts:
    """Complete named byte streams, including provider metadata when available."""

    files: tuple[tuple[str, bytes], ...]


class JobRunner(Protocol):
    def submit(self, spec: JobSpec) -> JobHandle: ...
    def observe(self, handle: JobHandle, *, cancellation_requested: bool = False) -> JobObservation: ...
    def cancel(self, handle: JobHandle) -> JobObservation: ...
    def fetch_artifacts(self, handle: JobHandle) -> JobArtifacts: ...


class RecoverableJobRunner(JobRunner, Protocol):
    """Optional discovery capability for a lost submission acknowledgement."""

    def lookup(self, operation_key: str) -> JobHandle | None: ...
