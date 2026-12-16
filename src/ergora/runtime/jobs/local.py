"""Local process and GPU guard submission with original per-job receipts."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from uuid import uuid4

from ergora.runtime.gpu import gpu_guard
from ergora.runtime.gpu.gpu_pool import LocalGpuPool
from ergora.runtime.jobs.contract import (
    JobArtifacts,
    JobHandle,
    JobObservation,
    JobSpec,
    JobState,
    resource_name,
)
from ergora.runtime.jobs.local_worker import BlackboxCommandSpec, blackbox_command, publish, retry_windows_sharing
from ergora.runtime.process import process_identity

_ARTIFACT_LIMIT = 16 * 1024 * 1024


@dataclass(frozen=True)
class GpuLease:
    """The submitting owner's existing pool, frozen input refs and admission callbacks."""

    run_id: str
    command: tuple[str, ...]
    working_directory: Path
    environment: dict[str, str]
    pool: LocalGpuPool
    device_uuids: tuple[str, ...]
    origin: dict
    source_refs: list[dict]
    config_ref: dict
    guard_source_refs: list[dict]
    authorize: Callable[[dict], None]
    stop_requested: Callable[[], bool]
    before_request: Callable[[dict, str, dict], None] | None = None


def _guarded_command(lease: GpuLease, root: Path, deadline: float, uid: str) -> dict:
    stop_reason = None

    def stopped():
        nonlocal stop_reason
        if stop_reason is None:
            original_stop = lease.stop_requested()
            if type(original_stop) is not bool:
                raise ValueError("Original GPU stop observation must be boolean")
            if (root / "cancel").exists() or original_stop:
                stop_reason = "cancelled"
            elif time.monotonic() >= deadline:
                stop_reason = "timed_out"
        return stop_reason is not None

    def record_request(request, lease_id, guardian):
        publish(
            root / "gpu-request.json",
            {
                "request": request,
                "lease_id": lease_id,
                "guardian": guardian,
                "session_id": lease.pool.session["session_id"],
                "output": str(lease.pool.proof_directory(lease_id) / "command-output"),
            },
        )
        if lease.before_request is not None:
            lease.before_request(request, lease_id, guardian)

    if stopped():
        publish(root / "gpu-unsent.json", {"status": stop_reason, "uid": uid})
        return {"status": stop_reason, "returncode": None, "output": None}
    try:
        receipt = gpu_guard.run_owned_guard(
            lease.pool,
            lease.origin,
            list(lease.command),
            lease.working_directory,
            lease.environment,
            device_uuids=lease.device_uuids,
            source_refs=lease.source_refs,
            config_ref=lease.config_ref,
            guard_source_refs=lease.guard_source_refs,
            authorize=lease.authorize,
            stop_requested=stopped,
            before_request=record_request,
        )
    except gpu_guard.GuardAdmissionRefused:
        if stop_reason is None:
            raise
        publish(root / "gpu-unsent.json", {"status": stop_reason, "uid": uid})
        return {"status": stop_reason, "returncode": None, "output": None}
    publish(root / "gpu-guard.json", receipt)
    if (stop_reason and receipt["request_id"] is None and receipt["resource"] is None
            and receipt["process_result"] is None and receipt["guard_returncode"] == 0):
        publish(root / "gpu-unsent.json", {"status": stop_reason, "uid": uid})
        return {"status": stop_reason, "returncode": None, "output": None}
    resource = receipt.get("resource") or {}
    if resource.get("status") in ("cancelled", "expired", "rejected") and receipt["process_result"] is None:
        return {
            "status": {"cancelled": "cancelled", "expired": "timed_out", "rejected": "failed"}[resource["status"]],
            "returncode": None,
            "output": None,
        }
    # The guard can close its socket after publishing the original stopped proof.
    # The pool's reconciled release and that process result survive a lost reply.
    if resource.get("status") != "released" or receipt["process_result"] is None:
        raise RuntimeError("Original GPU execution or release is unconfirmed")
    result = receipt["process_result"].copy()
    if result["status"] == "cancelled" and result["returncode"] is None and not Path(result["output"]).exists():
        result["output"] = None
    if result["status"] == "cancelled" and stop_reason:
        result["status"] = stop_reason
    return result


class LocalJobRunner:
    def __init__(self, directory: Path | None = None, *, gpu_lease: Callable[[JobSpec], GpuLease] | None = None,
                 stop_requested: Callable[[], bool] | None = None):
        self.directory = (directory or Path(".ergora/jobs")).absolute()
        self.gpu_lease = gpu_lease
        self.stop_requested = stop_requested

    def lookup(self, operation_key: str) -> JobHandle | None:
        match = None
        for path in self.directory.glob("ergora-*/operation.json"):
            if json.loads(path.read_bytes()) not in ({"operation_key": operation_key}, {"operation_key": operation_key, "gpu": True}):
                continue
            handle = JobHandle(**json.loads((path.parent / "handle.json").read_bytes()))
            if match is not None or self._directory_for(handle) != path.parent:
                return None
            match = handle
        return match

    def submit(self, spec: JobSpec) -> JobHandle:
        if sys.platform != "linux" and os.name != "nt":
            raise ValueError("Local process-tree ownership requires Linux or Windows")
        if spec.image is not None or spec.backoff_limit:
            raise ValueError("Local execution supports host commands with zero retries")
        if spec.gpu_count and self.gpu_lease is None:
            raise ValueError("Local GPU execution requires an original GPU pool lease binding")
        cwd = Path(spec.working_directory or os.getcwd()).resolve(strict=True)
        if not cwd.is_dir():
            raise ValueError("Local job requires an existing working directory")
        deadline = time.monotonic() + spec.timeout_seconds
        lease = self.gpu_lease(spec) if spec.gpu_count and self.gpu_lease else None
        if spec.gpu_count and (lease is None or len(lease.device_uuids) != spec.gpu_count):
            raise ValueError("GPU request differs from its bound physical device count")
        if lease is not None:
            if (
                lease.run_id != spec.run_id
                or lease.origin.get("operation_id") != spec.job_id
                or lease.command != spec.command
                or lease.working_directory != cwd
                or lease.environment.get("CUDA_VISIBLE_DEVICES") != ",".join(lease.device_uuids)
            ):
                raise ValueError("GPU lease differs from its authorized run, command, directory or device selection")
            lease = replace(
                lease,
                environment=lease.environment.copy(),
                origin=deepcopy(lease.origin),
                source_refs=deepcopy(lease.source_refs),
                config_ref=deepcopy(lease.config_ref),
                guard_source_refs=deepcopy(lease.guard_source_refs),
            )
        root = self.directory / resource_name(spec.run_id, spec.job_id)
        root.mkdir(parents=True, exist_ok=False, mode=0o700)
        command = spec.command
        env = None
        if spec.blackbox:
            devices = lease.device_uuids if lease else ()
            command, cwd, env = blackbox_command(spec, BlackboxCommandSpec(root, cwd, devices, deadline, self.stop_requested))
            if lease is not None:
                env["CUDA_VISIBLE_DEVICES"] = ",".join(lease.device_uuids)
                lease = replace(lease, command=command, working_directory=cwd, environment=env)
        handle = JobHandle("local", spec.run_id, spec.job_id, uuid4().hex)
        publish(root / "handle.json", asdict(handle))

        request = {"command": command, "env": env, "cwd": str(cwd), "directory": str(root), "deadline": deadline}
        if spec.operation_key is not None and lease is None:
            # Transfer command ownership before acknowledging. The CLI may now exit.
            worker = subprocess.Popen(
                [sys.executable, "-m", "ergora.runtime.jobs.local_worker"], stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
            )
            try:
                if worker.stdin is None:
                    raise RuntimeError("Missing local worker input pipe")
                with worker.stdin:
                    if sys.platform == "linux":
                        publish(root / "owner.json", process_identity.identity(worker.pid))
                    publish(root / "operation.json", {"operation_key": spec.operation_key})
                    worker.stdin.write(json.dumps(request).encode())
            finally:
                # Keep the PID reserved until its identity is captured, even on publication failure.
                threading.Thread(target=worker.wait, daemon=True).start()
            return handle

        def execute():
            try:
                if lease is not None:
                    result = _guarded_command(lease, root, deadline, handle.uid)
                    publish(root / "result.json", result)
                else:
                    child = subprocess.run(
                        [sys.executable, "-m", "ergora.runtime.jobs.local_worker"],
                        input=json.dumps(request),
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if child.returncode and not (root / "result.json").exists():
                        raise RuntimeError(child.stderr.strip() or f"Local supervisor exited {child.returncode}")
            except Exception as error:
                publish(
                    root / "result.json",
                    {"status": "unknown", "returncode": None, "reason": str(error), "output": None},
                )

        thread = threading.Thread(target=execute, name="ergora-local-job", daemon=False)
        if sys.platform == "linux":
            publish(root / "owner.json", process_identity.identity(os.getpid()))
        if spec.operation_key is not None:
            publish(root / "operation.json", {"operation_key": spec.operation_key, "gpu": True})
        thread.start()
        return handle

    def _directory_for(self, handle: JobHandle) -> Path:
        root = self.directory / resource_name(handle.run_id, handle.job_id)
        if handle.runner != "local" or json.loads((root / "handle.json").read_bytes()) != asdict(handle):
            raise ValueError("Handle differs from the original local submission")
        return root

    def observe(self, handle: JobHandle, *, cancellation_requested: bool = False) -> JobObservation:
        root = self._directory_for(handle)
        result_path = root / "result.json"
        if not result_path.exists():
            state: JobState = "pending"
            output = root / "output"
            request = root / "gpu-request.json"
            operation = root / "operation.json"
            if request.exists():
                output = Path(json.loads(request.read_bytes())["output"])
            elif sys.platform == "linux" and operation.exists() and not json.loads(operation.read_bytes()).get("gpu"):
                # The detached worker owns the job before its output directory exists.
                state = "running"
            if output.is_dir():
                state = "running"
            if (root / "cancel").exists():
                state = "cancelling"
            observation = JobObservation(state)
            if sys.platform == "linux":
                owner = json.loads((root / "owner.json").read_bytes())
                try:
                    alive = process_identity.identity(owner["pid"]) == owner
                except (FileNotFoundError, ProcessLookupError, ValueError):
                    alive = False
                if not alive:
                    observation = JobObservation(
                        "unknown", reason="Original local owner exited without a terminal receipt"
                    )
            if not result_path.exists():
                return observation
        result = json.loads(retry_windows_sharing(result_path.read_bytes))
        return JobObservation(result["status"], result["returncode"], result.get("reason"))

    def cancel(self, handle: JobHandle) -> JobObservation:
        root = self._directory_for(handle)
        if not (root / "result.json").exists():
            (root / "cancel").touch(mode=0o600)
        return self.observe(handle)

    def fetch_artifacts(self, handle: JobHandle) -> JobArtifacts:
        root = self._directory_for(handle)
        result = json.loads(retry_windows_sharing((root / "result.json").read_bytes))
        paths = [root / "result.json"]
        paths.extend(root / name for name in ("gpu-request.json", "gpu-guard.json", "isolation.json") if (root / name).exists())
        if result["output"] is not None:
            output = Path(result["output"])
            paths.extend(output / name for name in ("stdout.txt", "stderr.txt"))
            if (output / "process-cleanup.json").exists():
                paths.append(output / "process-cleanup.json")
        files = []
        for path in paths:
            flags = (
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
            )
            descriptor = retry_windows_sharing(lambda p=path, f=flags: os.open(p, f))
            with os.fdopen(descriptor, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError("Local job artifact must be an ordinary file")
                data = stream.read(_ARTIFACT_LIMIT + 1)
            if len(data) > _ARTIFACT_LIMIT:
                raise ValueError("Local job artifact exceeds read capacity")
            files.append((path.name, data))
        return JobArtifacts(tuple(files))
