"""Generic reference external MeasurementProvider for remote GPU measurement custody.

Install an operator-approved copy outside the candidate workspace and load it with
``--measurement-provider /abs/path/remote_provider.py:RemoteMeasurementProvider``.

This reference implementation demonstrates the four host custody invariants required by
``ergora.autopilot.policy._types.MeasurementProvider`` without embedding site-specific
cluster names or credentials:
1. Idempotent ``submit()`` and explicit ``lookup()`` keyed by original ``operation_key``,
   plus restart recovery from durable backend metadata using journaled handles.
2. Strict original-handle (``runner``, ``run_id``, ``job_id``, ``uid``, ``namespace``,
   ``context``) and ``operation_key`` attestation checks on both ``collect()`` and
   ``cancel()`` — conflicting backend identity evidence is never overwritten.
3. Fail-closed GPU release custody: ``cleanup_confirmed`` is True ONLY when the backend
   affirmatively reports ``gpu_release_confirmed is True`` and ``reconciliation_required is False``.
4. Non-destructive ``cancel()`` that withholds confirmation while work is active or draining.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict
from typing import Any, Protocol

from ergora.runtime.jobs import JobHandle

_SETTLED_STATES = frozenset({"succeeded", "failed", "cancelled", "timed_out"})


class RemoteMeasurementBackend(Protocol):
    """Minimal site-adapter interface wrapped by RemoteMeasurementProvider."""

    def submit_job(self, operation_key: str, contract: dict[str, Any], configuration: bytes) -> dict[str, Any]:
        """Submit or return the existing remote job metadata for ``operation_key``."""
        ...

    def lookup_job(self, operation_key: str) -> dict[str, Any] | None:
        """Look up an existing remote job strictly by ``operation_key``."""
        ...

    def lookup_handle(self, handle: JobHandle) -> dict[str, Any] | None:
        """Look up durable remote job metadata by journaled ``JobHandle`` across restarts."""
        ...

    def poll_job(self, handle: JobHandle) -> dict[str, Any] | None:
        """Return terminal observation + attested handle/operation_key + release custody, or None while active."""
        ...

    def cancel_job(self, handle: JobHandle) -> dict[str, Any] | None:
        """Request cancellation and return terminal attested handle/operation_key + release custody, or None."""
        ...


def release_is_confirmed(observation: Mapping[str, Any]) -> bool:
    """Return True only when GPU release and reconciliation clearance are affirmatively verified."""
    if observation.get("gpu_release_confirmed") is not True:
        return False
    if observation.get("reconciliation_required") is not False:
        return False
    for flag in ("cleanup_confirmed", "owned_workers_reaped", "teardown_verified"):
        if flag in observation and observation[flag] is not True:
            return False
    return True


class InMemoryMeasurementBackend:
    """Deterministic in-memory backend for local reference testing and dry runs."""

    def __init__(self) -> None:
        self._jobs: dict[str, dict[str, Any]] = {}
        self._observations: dict[str, dict[str, Any]] = {}
        self._cancellations: dict[str, dict[str, Any]] = {}
        self._counter = 0

    def submit_job(self, operation_key: str, contract: dict[str, Any], configuration: bytes) -> dict[str, Any]:
        del configuration
        existing = self._jobs.get(operation_key)
        if existing is not None:
            if existing["request_sha256"] != contract.get("request_sha256"):
                raise ValueError(f"Conflicting submission for existing operation_key: {operation_key}")
            return dict(existing)
        self._counter += 1
        record = {
            "operation_key": operation_key,
            "run_id": str(contract["run_id"]),
            "job_id": f"job-{self._counter:04d}",
            "uid": f"uid-{self._counter:04d}",
            "namespace": "measurement",
            "context": "remote-cluster",
            "request_sha256": str(contract.get("request_sha256") or ""),
        }
        self._jobs[operation_key] = record
        return dict(record)

    def lookup_job(self, operation_key: str) -> dict[str, Any] | None:
        existing = self._jobs.get(operation_key)
        return dict(existing) if existing is not None else None

    def lookup_handle(self, handle: JobHandle) -> dict[str, Any] | None:
        for record in self._jobs.values():
            if (
                record["run_id"] == handle.run_id
                and record["job_id"] == handle.job_id
                and record["uid"] == handle.uid
                and record.get("namespace", "") == handle.namespace
                and record.get("context", "") == handle.context
            ):
                return dict(record)
        return None

    def set_observation(self, operation_key: str, observation: dict[str, Any] | None) -> None:
        if observation is None:
            self._observations.pop(operation_key, None)
        else:
            self._observations[operation_key] = dict(observation)

    def set_cancellation(self, operation_key: str, cancellation: dict[str, Any] | None) -> None:
        if cancellation is None:
            self._cancellations.pop(operation_key, None)
        else:
            self._cancellations[operation_key] = dict(cancellation)

    def poll_job(self, handle: JobHandle) -> dict[str, Any] | None:
        record = self.lookup_handle(handle)
        if record is None:
            return None
        obs = self._observations.get(record["operation_key"])
        return dict(obs) if obs is not None else None

    def cancel_job(self, handle: JobHandle) -> dict[str, Any] | None:
        record = self.lookup_handle(handle)
        if record is None:
            return None
        reply = self._cancellations.get(record["operation_key"])
        return dict(reply) if reply is not None else None


class RemoteMeasurementProvider:
    """Reference implementation of ``ergora.autopilot.policy._types.MeasurementProvider``."""

    def __init__(
        self,
        config: Mapping[str, Any] | None = None,
        *,
        backend: RemoteMeasurementBackend | None = None,
    ) -> None:
        cfg = dict(config or {})
        provider_name = cfg.get("provider", "remote_reference")
        if not isinstance(provider_name, str) or not provider_name.strip():
            raise ValueError("RemoteMeasurementProvider requires a non-empty provider name")
        self.provider: str = provider_name.strip()
        self._backend: RemoteMeasurementBackend = backend if backend is not None else InMemoryMeasurementBackend()
        self._handles_by_op: dict[str, JobHandle] = {}
        self._request_by_op: dict[str, str] = {}
        self._op_by_uid: dict[tuple[str, str], str] = {}

    def _build_handle(self, operation_key: str, raw: Mapping[str, Any]) -> JobHandle:
        run_id = raw.get("run_id")
        job_id = raw.get("job_id")
        uid = raw.get("uid")
        if not all(isinstance(v, str) and v.strip() for v in (run_id, job_id, uid)):
            raise ValueError(f"Remote backend returned incomplete handle metadata for {operation_key}")
        namespace = raw.get("namespace")
        context = raw.get("context")
        return JobHandle(
            runner=self.provider,
            run_id=str(run_id),
            job_id=str(job_id),
            uid=str(uid),
            namespace=str(namespace) if isinstance(namespace, str) else "",
            context=str(context) if isinstance(context, str) else "",
        )

    def _cache_handle(self, operation_key: str, raw: Mapping[str, Any]) -> JobHandle:
        handle = self._build_handle(operation_key, raw)
        self._handles_by_op[operation_key] = handle
        self._op_by_uid[(handle.job_id, handle.uid)] = operation_key
        if isinstance(raw.get("request_sha256"), str):
            self._request_by_op[operation_key] = raw["request_sha256"]
        return handle

    def _operation_key_for_handle(self, handle: JobHandle) -> str:
        if handle.runner != self.provider or not handle.uid:
            raise ValueError("Measurement handle does not match this provider or lacks an original UID")
        op_key = self._op_by_uid.get((handle.job_id, handle.uid))
        if op_key is None:
            # Restart recovery: reconstruct and verify the full binding from durable backend metadata.
            recovered = self._backend.lookup_handle(handle)
            if recovered is None:
                raise ValueError("Unknown measurement handle UID; refusing cross-operation readback")
            recovered_op = recovered.get("operation_key")
            if not isinstance(recovered_op, str) or not recovered_op.strip():
                raise ValueError("Recovered backend metadata lacks an original operation_key")
            bound_handle = self._build_handle(recovered_op, recovered)
            if bound_handle != handle:
                raise ValueError("Recovered backend handle differs from the journaled measurement handle")
            self._cache_handle(recovered_op, recovered)
            return recovered_op
        if self._handles_by_op.get(op_key) != handle:
            raise ValueError("Measurement handle differs from its originally bound job identity")
        return op_key

    def _verify_backend_attestation(
        self,
        payload: Mapping[str, Any],
        *,
        expected_op_key: str,
        expected_handle: JobHandle,
        label: str,
    ) -> None:
        if payload.get("operation_key") != expected_op_key:
            raise ValueError(f"Remote backend {label} operation_key differs from original operation")
        if payload.get("handle") != asdict(expected_handle):
            raise ValueError(f"Remote backend {label} handle differs from original job identity or UID")

    def submit(self, operation_key: str, contract: dict[str, Any], configuration: bytes) -> JobHandle:
        if not isinstance(operation_key, str) or not operation_key.strip():
            raise ValueError("operation_key must be a non-empty string")
        request_sha = str(contract.get("request_sha256") or "")
        if operation_key in self._handles_by_op:
            if self._request_by_op.get(operation_key) != request_sha:
                raise ValueError(f"Conflicting request_sha256 for existing operation_key: {operation_key}")
            return self._handles_by_op[operation_key]
        existing = self._backend.lookup_job(operation_key)
        if existing is not None:
            if existing.get("request_sha256") and existing["request_sha256"] != request_sha:
                raise ValueError(f"Conflicting remote job for existing operation_key: {operation_key}")
            self._request_by_op[operation_key] = request_sha
            return self._cache_handle(operation_key, existing)
        submitted = self._backend.submit_job(operation_key, contract, configuration)
        self._request_by_op[operation_key] = request_sha
        return self._cache_handle(operation_key, submitted)

    def lookup(self, operation_key: str) -> JobHandle | None:
        if not isinstance(operation_key, str) or not operation_key.strip():
            return None
        if operation_key in self._handles_by_op:
            return self._handles_by_op[operation_key]
        found = self._backend.lookup_job(operation_key)
        if found is None:
            return None
        return self._cache_handle(operation_key, found)

    def cancel(self, handle: JobHandle) -> dict[str, Any] | None:
        op_key = self._operation_key_for_handle(handle)
        reply = self._backend.cancel_job(handle)
        if reply is None:
            return None
        self._verify_backend_attestation(reply, expected_op_key=op_key, expected_handle=handle, label="cancellation")
        state = reply.get("state")
        if not isinstance(state, str) or state not in _SETTLED_STATES:
            return None
        if not release_is_confirmed(reply):
            return None
        return {
            "handle": dict(reply["handle"]),
            "operation_key": str(reply["operation_key"]),
            "state": state,
            "cleanup_confirmed": True,
            "gpu_release_confirmed": True,
            "reconciliation_required": False,
        }

    def collect(self, handle: JobHandle, *, stop_requested: Callable[[], bool]) -> dict[str, Any] | None:
        op_key = self._operation_key_for_handle(handle)
        if stop_requested():
            return None
        observation = self._backend.poll_job(handle)
        if observation is None:
            return None
        self._verify_backend_attestation(observation, expected_op_key=op_key, expected_handle=handle, label="observation")
        receipt_raw = observation.get("receipt")
        if not isinstance(receipt_raw, Mapping):
            raise ValueError("Remote observation missing terminal measurement receipt")
        if receipt_raw.get("op_id") != op_key:
            raise ValueError("Remote receipt op_id differs from original operation_key")
        receipt = dict(receipt_raw)
        # Never treat missing GPU release or pending reconciliation as confirmed cleanup.
        receipt["cleanup_confirmed"] = release_is_confirmed(observation) and receipt.get("cleanup_confirmed") is True
        result: dict[str, Any] = {
            "handle": dict(observation["handle"]),
            "operation_key": str(observation["operation_key"]),
            "receipt": receipt,
            "gpu_release_confirmed": observation.get("gpu_release_confirmed") is True,
            "reconciliation_required": observation.get("reconciliation_required") is not False,
        }
        summary = observation.get("host_summary_markdown")
        if isinstance(summary, str):
            result["host_summary_markdown"] = summary
        return result
