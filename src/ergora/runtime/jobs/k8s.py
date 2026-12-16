"""Kubernetes batch/v1 Jobs using an optional, explicitly scoped kubectl."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import Any

from ergora.runtime.jobs.contract import JobArtifacts, JobHandle, JobObservation, JobSpec, resource_name

_DNS_LABEL = r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?"
_COMPONENT = r"[a-z0-9]+(?:(?:[.]|__?|-+)[a-z0-9]+)*"
_IMAGE = (
    rf"(?:{_DNS_LABEL}(?:\.{_DNS_LABEL})*(?::[0-9]+)?/)?"
    rf"{_COMPONENT}(?:/{_COMPONENT})*(?::[\w][\w.-]{{0,127}})?(?:@sha256:[0-9a-f]{{64}})?"
)
_LOG_LIMIT = 16 * 1024 * 1024


def _namespace(value: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(_DNS_LABEL, value):
        raise ValueError("Invalid Kubernetes namespace")


def _operation_label(key: str) -> str:
    # Kubernetes label values allow at most 63 characters.
    return hashlib.sha256(key.encode()).hexdigest()[:56]


def _labels(run_id: str, job_id: str) -> dict[str, str]:
    return {"ergora.io/run-id": run_id, "ergora.io/job-id": job_id}


def _verifier_command(command) -> list[str]:
    # Kubelet substitutes $(VAR) and reduces $$ to $. Neither proves an exact literal argv.
    if any(re.search(r"\$\$|\$\([^)]*\)", arg) for arg in command):
        raise ValueError("Kubernetes verifier command requires literal arguments without kubelet expansion")
    return list(command)


def _configure_blackbox(spec: JobSpec, image: str, pod: dict, container: dict) -> None:
    if "@sha256:" not in image:
        raise ValueError("A black-box Kubernetes Job requires a digest-pinned image")
    if any(x is not None for x in (spec.isolation, spec.env_allowlist, spec.executable_sha256, spec.driver_sha256)):
        raise ValueError("Kubernetes cannot enforce local executable, environment or isolation policies")
    if spec.declared_outputs and spec.shared_export is None:
        raise ValueError("Kubernetes declared outputs require a shared export volume bound to the Job UID")
    if spec.shared_export is not None and spec.backoff_limit:
        raise ValueError("Kubernetes shared output requires zero retries")
    if spec.shared_export is not None:
        export = spec.shared_export
        if (not isinstance(export, dict) or export.keys() != {"claim", "host_root"}
                or not isinstance(export["claim"], str) or not re.fullmatch(_DNS_LABEL, export["claim"])
                or not isinstance(export["host_root"], str) or not Path(export["host_root"]).is_absolute()
                or ".." in Path(export["host_root"]).parts):
            raise ValueError("Shared export requires a PVC claim and its absolute host root")
        mount = "/ergora/outputs"
        pod["volumes"] = [{"name": "export", "persistentVolumeClaim": {"claimName": export["claim"]}}]
        container["env"] = [
            {"name": "JOB_UID", "valueFrom": {"fieldRef": {"fieldPath": "metadata.labels['batch.kubernetes.io/controller-uid']"}}},
            {"name": "ERGORA_OUTPUT_DIR", "value": mount},
        ]
        container["volumeMounts"] = [{"name": "export", "mountPath": mount, "subPathExpr": "$(JOB_UID)"}]


def render_manifest(spec: JobSpec, namespace: str = "default") -> dict:
    _namespace(namespace)
    if not isinstance(spec.image, str) or len(spec.image) > 512 or not re.fullmatch(_IMAGE, spec.image, re.ASCII):
        raise ValueError("Kubernetes Job requires a valid container image reference")
    labels = _labels(spec.run_id, spec.job_id)
    if spec.operation_key is not None:
        labels["ergora.operation_key"] = _operation_label(spec.operation_key)
    container: dict[str, Any] = {
        "name": "job",
        "image": spec.image,
        "command": _verifier_command(spec.command) if spec.blackbox else [s.replace("$", "$$") for s in spec.command],
    }
    if spec.working_directory is not None:
        if not PurePosixPath(spec.working_directory).is_absolute():
            raise ValueError("Container working directory must be absolute")
        container["workingDir"] = spec.working_directory
    if spec.gpu_count:
        quantity = {"nvidia.com/gpu": str(spec.gpu_count)}
        container["resources"] = {"limits": quantity.copy(), "requests": quantity}
    pod: dict = {"restartPolicy": "Never", "containers": [container]}
    if spec.blackbox:
        _configure_blackbox(spec, spec.image, pod, container)
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": resource_name(spec.run_id, spec.job_id), "namespace": namespace, "labels": labels},
        "spec": {
            "backoffLimit": spec.backoff_limit,
            "activeDeadlineSeconds": spec.timeout_seconds,
            "template": {
                "metadata": {"labels": labels.copy()},
                "spec": pod,
            },
        },
    }


def _identity(job: dict, run_id: str, job_id: str, namespace: str) -> str:
    metadata = job["metadata"]
    if (
        job.get("kind") != "Job"
        or job.get("apiVersion") != "batch/v1"
        or metadata.get("name") != resource_name(run_id, job_id)
        or metadata.get("namespace") != namespace
        or any(metadata.get("labels", {}).get(k) != v for k, v in _labels(run_id, job_id).items())
        or not isinstance(metadata.get("uid"), str)
        or not re.fullmatch(r"[A-Za-z0-9-]{1,63}", metadata["uid"])
    ):
        raise ValueError("Kubernetes Job response differs from its original identity")
    return metadata["uid"]


def _controller_label(job: dict, uid: str) -> str:
    selector = job["spec"].get("selector", {})
    labels = selector.get("matchLabels", {})
    for key in ("batch.kubernetes.io/controller-uid", "controller-uid"):
        if labels.get(key) == uid:
            return key
    raise ValueError("Kubernetes Job lacks a controller selector bound to its UID")


def _owned_pods(snapshot: dict, handle: JobHandle) -> list[dict]:
    items = snapshot.get("items")
    if not isinstance(items, list) or len(items) > 32 or snapshot.get("metadata", {}).get("continue"):
        raise ValueError("Kubernetes Pod inventory is incomplete or exceeds capacity")
    for pod in items:
        meta = pod["metadata"]
        name = meta["name"]
        if (
            not isinstance(name, str)
            or len(name) > 253
            or not all(re.fullmatch(_DNS_LABEL, s) for s in name.split("."))
            or meta.get("namespace") != handle.namespace
            or not meta.get("uid")
            or not any(
                owner.get("controller") is True and owner.get("kind") == "Job" and owner.get("uid") == handle.uid
                for owner in meta.get("ownerReferences", [])
            )
        ):
            raise ValueError("Pod differs from the original Kubernetes Job")
    return items


def verified_image_digest(snapshot: dict, handle: JobHandle, image: str, command: list[str]) -> str:
    """Bind the granted verifier to the successful container in the retained Pod inventory."""
    _, separator, digest = image.rpartition("@sha256:")
    if not separator or not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("Kubernetes Job requires a digest-pinned verifier image")
    try:
        succeeded = [pod for pod in _owned_pods(snapshot, handle) if pod.get("status", {}).get("phase") == "Succeeded"]
    except (AttributeError, KeyError, TypeError) as error:
        raise ValueError("Invalid Kubernetes Pod inventory") from error
    expected_command = _verifier_command(command)
    if not succeeded or not all(_matches_container(pod, image, expected_command, digest) for pod in succeeded):
        raise ValueError("Successful Kubernetes Pod execution differs from its verifier grant")
    return digest


def _matches_container(pod: dict, image: str, command: list[str], digest: str) -> bool:
    match pod:
        case {"spec": {"containers": [{"name": "job"} as container]} as spec,
              "status": {"containerStatuses": [{"name": "job", "imageID": str(image_id),
                                                "state": {"terminated": {"exitCode": code}}}]}}:
            return (container.get("image") == image and container.get("command") == command
                    and container.get("args", []) == [] and spec.get("initContainers", []) == []
                    and spec.get("ephemeralContainers", []) == [] and type(code) is int and code == 0
                    and image_id.endswith("@sha256:" + digest))
    return False


def _observation(job: dict) -> JobObservation:
    status = job.get("status", {})
    conditions = [row for row in status.get("conditions", []) if row["status"] == "True"]
    terminal = [row for row in conditions if row["type"] in ("Complete", "Failed")]
    if len(terminal) > 1:
        return JobObservation("unknown", reason="Conflicting terminal Job conditions")
    if terminal:
        row = terminal[0]
        if row["type"] == "Complete":
            return JobObservation("succeeded", reason=row.get("reason"))
        return JobObservation(
            "timed_out" if row.get("reason") == "DeadlineExceeded" else "failed", reason=row.get("reason")
        )
    if job["metadata"].get("deletionTimestamp"):
        return JobObservation("cancelling")
    if any(row["type"] in ("Suspended", "FailureTarget", "SuccessCriteriaMet") for row in conditions):
        return JobObservation("pending", reason=conditions[-1]["type"])
    active = status.get("active", 0)
    if type(active) is not int or active < 0:
        raise ValueError("Invalid Kubernetes active Pod count")
    return JobObservation("running" if active else "pending")


class KubernetesJobRunner:
    def __init__(self, *, namespace: str = "default", context: str | None = None, kubectl: str = "kubectl"):
        _namespace(namespace)
        self.namespace = namespace
        self.context = context
        self.kubectl = kubectl
        self._deleting: set[JobHandle] = set()

    def _command(self, args: list[str], *, body: dict | None = None, limit: int = 4 * 1024 * 1024) -> bytes:
        # Bound memory even for a large API response or a failing credential plugin.
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            proc = subprocess.run(
                [self.kubectl, "--request-timeout=10s", *args],
                input=b"" if body is None else json.dumps(body).encode(),
                stdout=output,
                stderr=errors,
                timeout=15,
            )
            if proc.returncode:
                errors.seek(0)
                raise RuntimeError(f"kubectl exited {proc.returncode}: " + errors.read(4096).decode(errors="replace"))
            if output.tell() > limit:
                raise ValueError("Kubernetes response exceeds artifact or metadata capacity")
            output.seek(0)
            return output.read()

    def _args(self, context: str) -> list[str]:
        if not isinstance(context, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,255}", context):
            raise ValueError("Invalid Kubernetes context")
        return ["--context", context, "--namespace", self.namespace]

    def _context(self) -> str:
        return self.context if self.context is not None else self._command(["config", "current-context"]).decode().strip()

    def lookup(self, operation_key: str) -> JobHandle | None:
        context, digest = self._context(), _operation_label(operation_key)
        args = [*self._args(context), "get", "jobs", "-l", f"ergora.operation_key={digest}", "-o", "json"]
        raw = self._command(args)
        try:
            snapshot = json.loads(raw)
            items = snapshot.get("items")
            if not isinstance(items, list) or len(items) != 1 or snapshot.get("metadata", {}).get("continue"):
                return None
            job = items[0]
            labels = job["metadata"]["labels"]
            if labels.get("ergora.operation_key") != digest:
                return None
            run_id, job_id = labels["ergora.io/run-id"], labels["ergora.io/job-id"]
            uid = _identity(job, run_id, job_id, self.namespace)
            return JobHandle("k8s", run_id, job_id, uid, self.namespace, context, _controller_label(job, uid))
        except (AttributeError, TypeError, KeyError, ValueError, RecursionError):
            # An incomplete API response cannot identify a unique controller.
            return None

    def submit(self, spec: JobSpec) -> JobHandle:
        manifest = render_manifest(spec, self.namespace)
        context = self._context()
        raw = self._command([*self._args(context), "create", "-f", "-", "-o", "json"], body=manifest)
        job = json.loads(raw)
        uid = _identity(job, spec.run_id, spec.job_id, self.namespace)
        return JobHandle("k8s", spec.run_id, spec.job_id, uid, self.namespace, context, _controller_label(job, uid))

    def _get(self, handle: JobHandle) -> dict | None:
        if (
            handle.runner != "k8s"
            or handle.namespace != self.namespace
            or (self.context is not None and handle.context != self.context)
        ):
            raise ValueError("Kubernetes handle differs from the selected runner")
        name = resource_name(handle.run_id, handle.job_id)
        raw = self._command([*self._args(handle.context), "get", "job", name, "--ignore-not-found", "-o", "json"])
        if not raw.strip():
            return None
        job = json.loads(raw)
        if _identity(job, handle.run_id, handle.job_id, self.namespace) != handle.uid:
            raise ValueError("Kubernetes Job UID changed")
        if _controller_label(job, handle.uid) != handle.controller_label:
            raise ValueError("Kubernetes Job controller selector changed")
        return job

    def _pods(self, handle: JobHandle) -> tuple[bytes, list[dict]]:
        selector = f"{handle.controller_label}={handle.uid}"
        raw = self._command([*self._args(handle.context), "get", "pods", "-l", selector, "-o", "json"])
        snapshot = json.loads(raw)
        return raw, _owned_pods(snapshot, handle)

    def _absent(self, handle: JobHandle, *, cancellation_requested: bool = False) -> JobObservation:
        if not cancellation_requested and handle not in self._deleting:
            return JobObservation("missing")
        _, pods = self._pods(handle)
        if pods:
            return JobObservation("cancelling", reason="Waiting for deletion of the original Pods")
        return JobObservation("cancelled", reason="Job and Pod deletion observed")

    def observe(self, handle: JobHandle, *, cancellation_requested: bool = False) -> JobObservation:
        job = self._get(handle)
        return self._absent(handle, cancellation_requested=cancellation_requested) if job is None else _observation(job)

    def cancel(self, handle: JobHandle) -> JobObservation:
        job = self._get(handle)
        if job is None:
            return self._absent(handle)
        observation = _observation(job)
        if observation.state in ("succeeded", "failed", "timed_out"):
            return observation
        name = job["metadata"]["name"]
        if observation.state != "cancelling":
            # A UID precondition closes the get/delete race with a replacement Job.
            uri = f"/apis/batch/v1/namespaces/{self.namespace}/jobs/{name}"
            self._command(
                [*self._args(handle.context), "delete", "--raw", uri, "-f", "-"],
                body={
                    "apiVersion": "v1",
                    "kind": "DeleteOptions",
                    "propagationPolicy": "Background",
                    "preconditions": {"uid": handle.uid},
                },
            )
        self._deleting.add(handle)
        deadline = time.monotonic() + 10
        while True:
            current = self._get(handle)
            if current is None:
                return self._absent(handle)
            if time.monotonic() >= deadline:
                return JobObservation("cancelling", reason="Job deletion still pending")
            time.sleep(0.1)

    def fetch_artifacts(self, handle: JobHandle) -> JobArtifacts:
        job = self._get(handle)
        if job is None:
            raise FileNotFoundError("Original Kubernetes Job is absent")
        args = self._args(handle.context)
        pod_list, items = self._pods(handle)
        files = [("job.json", json.dumps(job, sort_keys=True).encode()), ("pods.json", pod_list)]
        remaining = _LOG_LIMIT
        for pod in sorted(items, key=lambda item: item["metadata"]["name"]):
            meta = pod["metadata"]
            name = meta["name"]
            data = self._command(
                [*args, "logs", "pod/" + name, "-c", "job", f"--limit-bytes={remaining + 1}"], limit=remaining
            )
            current = json.loads(self._command([*args, "get", "pod", name, "-o", "json"]))
            if current["metadata"]["uid"] != meta["uid"]:
                raise ValueError("Pod UID changed during log collection")
            files.append((f"logs/{name}.txt", data))
            remaining -= len(data)
        return JobArtifacts(tuple(files))
