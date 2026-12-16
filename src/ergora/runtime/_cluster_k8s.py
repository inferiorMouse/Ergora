"""Read Kubernetes Job, Pod and namespace quota observations."""

from __future__ import annotations

import json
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

_K8S_NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")
_K8S_CONTEXT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,255}$")
_K8S_TERMINAL_PHASES = frozenset({"Succeeded", "Failed"})
_K8S_ACTIVE_PHASES = frozenset({"Pending", "Running"})


def _safe_nonneg_int(value: Any) -> int | None:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _k8s_job_terminal_condition(conditions: list[Any]) -> str | None:
    for item in conditions:
        if not isinstance(item, dict):
            continue
        cond_type = item.get("type")
        if cond_type in ("Complete", "Failed") and str(item.get("status", "")).lower() == "true":
            return str(cond_type)
    return None


def _inspect_k8s_pods(pods_doc: dict[str, Any]) -> tuple[list[str], bool]:
    raw_pods = pods_doc.get("items")
    raw_items: list[Any] = raw_pods if isinstance(raw_pods, list) else []
    pod_phases: list[str] = []
    terminating_pod = False
    for pod in raw_items:
        if not isinstance(pod, dict):
            pod_phases.append("Unknown")
            continue
        raw_st = pod.get("status")
        raw_meta = pod.get("metadata")
        st: dict[str, Any] = raw_st if isinstance(raw_st, dict) else {}
        meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        phase = str(st.get("phase", "Unknown"))
        pod_phases.append(phase)
        if meta.get("deletionTimestamp") and phase not in _K8S_TERMINAL_PHASES:
            terminating_pod = True
    return pod_phases, terminating_pod


def _k8s_verdict(
    counters: dict[str, int],
    terminal_cond: str | None,
    pod_phases: list[str],
    terminating_pod: bool,
) -> tuple[ReleaseVerdict, str]:
    if (
        counters["active"] > 0
        or counters["terminating"] > 0
        or terminating_pod
        or any(p in _K8S_ACTIVE_PHASES for p in pod_phases)
    ):
        return "active", "Kubernetes Job or one or more Pods remain active or terminating"
    if any(phase not in _K8S_TERMINAL_PHASES for phase in pod_phases):
        return "unknown", "One or more Kubernetes Pods report non-terminal/unknown phase"
    if terminal_cond is None:
        return "unknown", "Kubernetes Job has not reported a Complete or Failed condition"
    if not pod_phases and counters["succeeded"] == 0 and counters["failed"] == 0:
        return "not_allocated", f"Kubernetes Job ended ({terminal_cond}) with zero scheduled Pods"
    return (
        "released",
        f"Kubernetes Job reached {terminal_cond} with active=0, terminating=0, and all Pods terminal or deleted",
    )


def _classify_k8s_release(
    job_doc: dict[str, Any],
    pods_doc: dict[str, Any],
) -> tuple[str, ReleaseVerdict, str, dict[str, Any]]:
    raw_status = job_doc.get("status")
    if not isinstance(raw_status, dict):
        return "MALFORMED", "unknown", "Kubernetes Job status object is missing or malformed", {}
    if not isinstance(pods_doc.get("items"), list):
        return "MALFORMED", "unknown", "Kubernetes PodList items field is missing or malformed", {}
    counters: dict[str, int] = {}
    for key in ("active", "terminating", "succeeded", "failed"):
        parsed = _safe_nonneg_int(raw_status.get(key))
        if parsed is None:
            return "MALFORMED", "unknown", "Kubernetes Job status counters contain invalid non-integer values", {}
        counters[key] = parsed

    raw_conditions = raw_status.get("conditions")
    conditions: list[Any] = raw_conditions if isinstance(raw_conditions, list) else []
    terminal_cond = _k8s_job_terminal_condition(conditions)
    pod_phases, terminating_pod = _inspect_k8s_pods(pods_doc)
    details = {**counters, "terminal_condition": terminal_cond, "pod_phases": pod_phases}
    job_state = terminal_cond or (
        "Terminating" if counters["terminating"] > 0 else ("Active" if counters["active"] > 0 else "Pending")
    )
    verdict, reason = _k8s_verdict(counters, terminal_cond, pod_phases, terminating_pod)
    return job_state, verdict, reason, details


class KubernetesAllocator(ClusterAllocator):
    """Read-only Kubernetes Job release and ResourceQuota observer via kubectl."""

    name = "k8s"
    description = "Read-only Kubernetes batch/v1 Job release and ResourceQuota observer (kubectl)."

    def __init__(
        self,
        *,
        context: str | None = None,
        runner: CommandRunner = _default_run_command,
    ) -> None:
        self._context = _validate_identifier(context, _K8S_CONTEXT_RE, "kubectl context") if context else None
        self._runner = runner

    def _base_argv(self, namespace: str) -> list[str]:
        argv = ["kubectl"]
        if self._context:
            argv.extend(["--context", self._context])
        argv.extend(["-n", namespace])
        return argv

    def probe(self) -> dict[str, Any]:
        kubectl = shutil.which("kubectl")
        return {
            "allocator": self.name,
            "available": bool(kubectl),
            "executables": {"kubectl": kubectl},
            "context": self._context,
        }

    def _fetch_k8s_object(
        self,
        argv: list[str],
        limit: float,
        target: tuple[str, str, str | None],
        unavailable_state: str,
    ) -> tuple[dict[str, Any] | None, bytes, JobReleaseObservation | None]:
        proc, err = _run_safely(self._runner, argv, limit)
        if err is not None or proc is None:
            return None, b"", _unknown_observation(target, unavailable_state, err or "kubectl unavailable")
        if proc.returncode != 0:
            return (
                None,
                proc.stderr or proc.stdout,
                _unknown_observation(
                    target,
                    unavailable_state,
                    f"kubectl failed with exit code {proc.returncode}",
                    proc.stderr or proc.stdout,
                    {"returncode": proc.returncode},
                ),
            )
        try:
            doc = json.loads(proc.stdout.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            return (
                None,
                proc.stdout,
                _unknown_observation(target, "MALFORMED", f"Malformed JSON from kubectl: {error}", proc.stdout),
            )
        if not isinstance(doc, dict):
            return (
                None,
                proc.stdout,
                _unknown_observation(target, "MALFORMED", "kubectl output must be a JSON object", proc.stdout),
            )
        return doc, proc.stdout, None

    def observe_job_release(
        self,
        job_id: str,
        *,
        scope: str | None = None,
        timeout: float = 30.0,
    ) -> JobReleaseObservation:
        valid_job = _validate_identifier(job_id, _K8S_NAME_RE, "Kubernetes Job name")
        namespace = _validate_identifier(scope or "default", _K8S_NAME_RE, "Kubernetes namespace")
        limit = _validate_timeout(timeout)
        target = (self.name, valid_job, namespace)

        job_doc, job_raw, job_failure = self._fetch_k8s_object(
            [*self._base_argv(namespace), "get", "job", valid_job, "-o", "json"],
            limit,
            target,
            "UNAVAILABLE",
        )
        if job_failure is not None or job_doc is None:
            return job_failure or _unknown_observation(target, "UNAVAILABLE", "kubectl job fetch failed")

        pods_doc, pods_raw, pods_failure = self._fetch_k8s_object(
            [*self._base_argv(namespace), "get", "pods", "-l", f"job-name={valid_job}", "-o", "json"],
            limit,
            target,
            "PODS_UNAVAILABLE",
        )
        if pods_failure is not None or pods_doc is None:
            return pods_failure or _unknown_observation(target, "PODS_UNAVAILABLE", "kubectl pods fetch failed")

        job_state, verdict, reason, details = _classify_k8s_release(job_doc, pods_doc)
        return JobReleaseObservation(
            allocator=self.name,
            job_id=valid_job,
            scope=namespace,
            job_state=job_state,
            release_verdict=verdict,
            safe_to_reuse_conflicting_allocation=verdict in ("released", "not_allocated"),
            observed_at=_utc_now(),
            raw_sha256=_sha256_bytes(job_raw + b"\n" + pods_raw),
            reason=reason,
            details=details,
        )

    def observe_quota(
        self,
        *,
        scope: str | None = None,
        timeout: float = 30.0,
    ) -> QuotaSnapshot:
        namespace = _validate_identifier(scope or "default", _K8S_NAME_RE, "Kubernetes namespace")
        limit = _validate_timeout(timeout)
        proc, err = _run_safely(
            self._runner, [*self._base_argv(namespace), "get", "resourcequota", "-o", "json"], limit
        )
        if err is not None or proc is None:
            raise ValueError(err or "kubectl unavailable")
        if proc.returncode != 0:
            raise ValueError(f"kubectl get resourcequota failed with exit code {proc.returncode}")
        try:
            payload = json.loads(proc.stdout.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError(f"Malformed JSON from kubectl get resourcequota: {error}") from None
        raw_items = payload.get("items") if isinstance(payload, dict) else None
        items: list[Any] = raw_items if isinstance(raw_items, list) else []
        quotas = []
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_meta = item.get("metadata")
            raw_st = item.get("status")
            meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
            st: dict[str, Any] = raw_st if isinstance(raw_st, dict) else {}
            quotas.append({"name": meta.get("name"), "hard": st.get("hard", {}), "used": st.get("used", {})})
        return QuotaSnapshot(
            allocator=self.name,
            scope=namespace,
            observed_at=_utc_now(),
            raw_sha256=_sha256_bytes(proc.stdout),
            resources={"resource_quotas": quotas},
            note="Namespace-level ResourceQuota from kubectl; does not attest lease-specific release.",
        )
