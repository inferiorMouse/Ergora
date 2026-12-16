"""Verify local worker execution controls against the admitted isolation grant."""

import hashlib

from ergora.runtime import landlock
from ergora.runtime.jobs.contract import resource_name
from ergora.storage.assets import decode_record, read_raw


def local(intent, raw):
    if raw is None:
        raise ValueError("Local Job lacks its execution controls receipt")
    controls = decode_record(raw)
    mode = controls.get("effective_isolation")
    if "verifier_sha256" not in controls or "confinement_enforced" not in controls:
        raise ValueError("Incomplete local Job controls")
    if mode == "landlock":
        abi, mask = controls.get("abi_version"), controls.get("handled_access_fs")
        if type(abi) is not int or abi < 3 or type(mask) is not int or mask < 0 or not mask & landlock.FS_TRUNCATE:
            raise ValueError("Local Job requires Landlock ABI 3 with truncation control")
    permitted = {"landlock", "bwrap"}
    if intent.get("isolation") == "landlock":
        permitted = {"landlock"}
    elif intent.get("isolation") == "isolated_env" and intent.get("trusted_host_command") is True:
        permitted = {"isolated_env"}
    enforced = mode != "isolated_env"
    if mode not in permitted or controls["confinement_enforced"] is not enforced:
        raise ValueError("Local Job execution differs from its isolation grant")
    expected_device = "CUDA_VISIBLE_DEVICES" if intent.get("gpu_count") else "host"
    if controls.get("network_isolated") is not (mode == "bwrap") or controls.get("device_control") != expected_device:
        raise ValueError("Local Job network or device controls differ from its execution profile")
    fields = {"effective_isolation", "confinement_enforced", "verifier_sha256", "network_isolated", "device_control", "abi_version"}
    return {key: controls[key] for key in fields.intersection(controls)}


def failure(folder, intent, terminal):
    """A failed command may have stopped before the worker could establish isolation."""
    if terminal["status"] not in ("failed", "timed_out", "cancelled") or "qualified_cpu_profile" not in intent:
        return {}
    path = folder / resource_name(terminal["operation_id"], "job") / "isolation.json"
    try:
        raw = read_raw(path, 4096)
        controls = local(intent, raw)
    except (OSError, ValueError):
        return {}
    return {"execution_controls": controls, "isolation_sha256": hashlib.sha256(raw).hexdigest()}


def reopen(folder, intent, terminal):
    if "execution_controls" not in terminal and "isolation_sha256" not in terminal:
        return {}
    verified = failure(folder, intent, terminal)
    if not verified or any(terminal.get(k) != v for k, v in verified.items()):
        raise ValueError("Failed Job execution controls differ from the original worker receipt")
    return {"execution_controls": verified["execution_controls"]}
