"""Admit a frozen local GPU lease and verify release against the original guard."""

import hashlib
import os
from pathlib import Path

from ergora.runtime import budget_clock
from ergora.runtime.gpu import gpu_pool
from ergora.runtime.jobs.contract import resource_name
from ergora.runtime.process import process_identity
from ergora.storage.assets import canonical_sha256, decode_record, read_raw, write_immutable_record

_RESULT_LIMIT = 1_048_576


def selected_pool(selection):
    gpu_pool.validate_lease_selection(selection)
    pool = gpu_pool.LocalGpuPool.connect(selection["configuration"], session_id=selection["session_id"])
    pool.verify_runtime(selection["runtime_sha256"])
    if selection["runtime_sha256"] != gpu_pool.runtime_source_sha256():
        raise ValueError("Local GPU guard differs from the selected pool runtime")
    observation = pool.inspect()["availability"]["nvml"]
    if not observation["available"]:
        raise ValueError(f"Physical GPU inventory unavailable: {observation['errors']}")
    return pool


def _ref(path):
    raw = read_raw(path, _RESULT_LIMIT)
    return {"root": str(path.parent), "relative_path": path.name, "raw_sha256": hashlib.sha256(raw).hexdigest(),
            "semantic_sha256": None}


def lease(state, identity, attempt, stop_requested, spec):
    folder, marker = attempt
    intent = identity["intent"]
    selection = intent["gpu_pool_selection"]
    wall = spec.timeout_seconds
    # This clock covers the original submission, including time spent waiting for a device.
    auth = {"clock": budget_clock.authorize(wall), "wall_seconds": wall, "cleanup_reserve_seconds": min(2, wall - 1),
            "identity_sha256": canonical_sha256(identity)}
    write_immutable_record(folder / "gpu-authorization.json", auth)
    pool = selected_pool(selection)
    devices = tuple(selection["ordered_device_uuids"])
    attempt_ref = _ref(folder / "intent.json")
    config = folder / "gpu-config.json"
    write_immutable_record(config, intent)
    config_ref = {**_ref(config), "semantic_sha256": canonical_sha256(intent)}
    source_refs = [_ref(Path(__file__).with_name("job_tool.py")), _ref(Path(__file__)), _ref(Path(gpu_pool.__file__))]
    guard_refs = [_ref(path) for path in gpu_pool.GUARD_SOURCES]
    origin = {"kind": "supervised-command", "operation_id": spec.job_id, "attempt_ref": attempt_ref,
              "owner_identity": process_identity.identity(os.getpid()), "source_sha256": canonical_sha256(source_refs),
              "config_sha256": canonical_sha256(intent), "authorization_ref": _ref(folder / "gpu-authorization.json"),
              **{k: auth[k] for k in ("clock", "wall_seconds", "cleanup_reserve_seconds")}}
    def authorize(current):
        if (origin != current or state.project(identity["project"])["revision"] != identity["project_revision"]
                or read_raw(folder / "submit-attempt.json", 4096) != marker):
            raise ValueError("Local GPU execution authority changed")
    from ergora.runtime.jobs.local import GpuLease

    return GpuLease(spec.run_id, spec.command, Path(intent["working_directory"]).resolve(),
                    {"CUDA_VISIBLE_DEVICES": ",".join(devices)}, pool, devices, origin, source_refs,
                    config_ref, guard_refs, authorize, stop_requested)


class UnverifiedGpuRelease(ValueError):
    pass


def verify_release(folder, identity, handle, status):
    try:
        return _gpu_release(folder, identity, handle, status)
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise UnverifiedGpuRelease("Cannot verify the original GPU release") from error


def _verify_unsent(native, handle, status):
    unsent = decode_record(read_raw(native / "gpu-unsent.json", 4096))
    if unsent != {"status": status, "uid": handle.uid} or status not in ("cancelled", "timed_out"):
        raise ValueError("GPU job lacks its original request")
    if (native / "gpu-request.json").exists():
        receipt = decode_record(read_raw(native / "gpu-guard.json", _RESULT_LIMIT))
        if (receipt["resource"] is not None or receipt["process_result"] is not None
                or receipt["request_id"] is not None or receipt["guard_returncode"] != 0):
            raise ValueError("GPU unsent marker conflicts with its original guard")


def _gpu_release(folder, identity, handle, status):
    native = folder / resource_name(handle.run_id, handle.job_id)
    selection = identity["intent"]["gpu_pool_selection"]
    if (native / "gpu-unsent.json").exists():
        _verify_unsent(native, handle, status)
        return {"status": "not_requested", "session_id": selection["session_id"]}
    request = decode_record(read_raw(native / "gpu-request.json", _RESULT_LIMIT))
    guard = decode_record(read_raw(native / "gpu-guard.json", _RESULT_LIMIT))
    resource = guard["resource"]
    if not isinstance(resource, dict):
        raise ValueError("GPU guard lacks its original lease resource")
    original = gpu_pool.observe_lease(selection["configuration"], selection["session_id"], request["lease_id"])
    if (original["attempt_sha256"] != _ref(folder / "intent.json")["raw_sha256"]
            or any(original.get(k) != resource.get(k) for k in ("status", "request_id", "lease_id", "request_sha256", "release_ref"))
            or original["request_id"] != guard["request_id"] or request["session_id"] != selection["session_id"]
            or request["request"]["ordered_device_uuids"] != selection["ordered_device_uuids"]):
        raise ValueError("Original GPU lease or release proof changed")
    release = {k: original[k] for k in ("status", "session_id", "lease_id", "request_id", "request_sha256", "release_ref")}
    if original["status"] in {"cancelled", "expired", "rejected"} and guard["process_result"] is None and status != "succeeded":
        return release
    if original["status"] != "released" or not original.get("release_ref") or guard["process_result"] is None:
        raise ValueError("GPU job lacks its original release and process proof")
    proof_path = Path(request["output"]).parent / "stopped.json"
    raw = read_raw(proof_path, _RESULT_LIMIT)
    proof = decode_record(raw)
    native_result = decode_record(read_raw(native / "result.json", 4096))
    process = proof["process_result"]
    if (native_result["returncode"] != process["returncode"]
            or (native_result["output"] != process["output"] and not (process["status"] == "cancelled" and native_result["output"] is None))
            or process["output"] != request["output"]):
        raise ValueError("Native GPU output differs from the original process proof")
    if (hashlib.sha256(raw).hexdigest() != original["release_ref"]["proof_ref"]["raw_sha256"]
            or proof["process_result"] != guard["process_result"] or proof["spawn_closed"] is not True
            or (proof["process_result"]["status"] != status and (proof["process_result"]["status"], status) != ("cancelled", "timed_out"))):
        raise ValueError("GPU job differs from its original stopped process proof")
    return release
