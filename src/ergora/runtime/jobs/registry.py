"""Construct a supported job runner with its provider-specific options."""

from ergora.runtime.jobs.contract import RecoverableJobRunner


def get_job_runner(name: str, **options) -> RecoverableJobRunner:
    if name == "local":
        from ergora.runtime.jobs.local import LocalJobRunner

        return LocalJobRunner(**options)
    if name == "k8s":
        from ergora.runtime.jobs.k8s import KubernetesJobRunner

        return KubernetesJobRunner(**options)
    raise ValueError(f"Unknown job runner: {name!r}")
