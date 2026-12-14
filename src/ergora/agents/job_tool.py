"""Operator-selected JobRunner operations for frozen workflow tool nodes."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
import time
from contextlib import suppress
from copy import deepcopy
from dataclasses import asdict
from functools import partial
from pathlib import Path

from ergora.graph.kernel import WorkflowTool
from ergora.runtime import budget_clock, gpu_guard, gpu_pool, landlock, processes
from ergora.runtime.isolation import probe_blackbox_isolation
from ergora.runtime.jobs import JobHandle, JobSpec, get_job_runner
from ergora.runtime.jobs.contract import BLACKBOX_KIND, DeclaredOutput, JobPreparationStopped, resource_name
from ergora.storage.artifacts import LocalReadOnlyArtifactStore
from ergora.storage.assets import (
    canonical_json_bytes,
    canonical_sha256,
    check_input_path,
    decode_record,
    fixed_directory,
    fixed_file,
    fsync_directory,
    read_raw,
    relative_path,
    rename_exclusive,
    write_atomic_bytes,
    write_immutable_record,
)

TERMINAL = ("succeeded", "failed", "cancelled", "timed_out", "unknown", "missing", "cancelling", "not_dispatched")
_RESULT_LIMIT = 1_048_576
_BLACKBOX_FIELDS = {"kind", "executable_sha256", "driver_arg", "driver_sha256", "env_allowlist", "inputs",
                    "declared_outputs", "derived_index", "isolation", "authority", "shared_export", "trusted_host_command"}


def is_blackbox(request):
    return bool(_BLACKBOX_FIELDS.intersection(request))


def blackbox_identity(record: dict) -> dict:
    """Bind a checkpointed Job attempt to its host-owned run, round and leaf."""
    return {**{k: record[k] for k in ("project", "project_revision", "run_id", "round", "instance", "operation_id")},
            **({"parent_operation_id": record["parent_operation_id"]} if "parent_operation_id" in record else {}),
            "intent": record["binding"]["intent"]}


def attempt_bytes(identity: dict) -> bytes:
    """Encode the original send marker, binding black-box authority to the frozen host intent."""
    intent = identity["intent"]
    if not is_blackbox(intent):
        return identity["operation_id"].encode("ascii")
    return canonical_json_bytes({"kind": BLACKBOX_KIND, "operation_id": identity["operation_id"],
                                 "authority": intent.get("authority", "official"), "intent_sha256": canonical_sha256(identity)})


def _selected_pool(selection):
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


def _lease(state, identity, folder, stop_requested, spec):
    intent = identity["intent"]
    selection = intent["gpu_pool_selection"]
    wall = spec.timeout_seconds
    # This clock covers the original submission, including time spent waiting for a device.
    auth = {"clock": budget_clock.authorize(wall), "wall_seconds": wall, "cleanup_reserve_seconds": min(2, wall - 1),
            "identity_sha256": canonical_sha256(identity)}
    write_immutable_record(folder / "gpu-authorization.json", auth)
    pool = _selected_pool(selection)
    devices = tuple(selection["ordered_device_uuids"])
    attempt = _ref(folder / "intent.json")
    config = folder / "gpu-config.json"
    write_immutable_record(config, intent)
    config_ref = {**_ref(config), "semantic_sha256": canonical_sha256(intent)}
    source_refs = [_ref(Path(__file__)), _ref(Path(gpu_pool.__file__))]
    guard_refs = [_ref(Path(filename)) for filename in (gpu_guard.__file__, processes.__file__)]
    origin = {"kind": "supervised-command", "operation_id": spec.job_id, "attempt_ref": attempt,
              "owner_identity": processes.identity(os.getpid()), "source_sha256": canonical_sha256(source_refs),
              "config_sha256": canonical_sha256(intent), "authorization_ref": _ref(folder / "gpu-authorization.json"),
              **{k: auth[k] for k in ("clock", "wall_seconds", "cleanup_reserve_seconds")}}
    def authorize(current):
        if (origin != current or state.project(identity["project"])["revision"] != identity["project_revision"]
                or read_raw(folder / "submit-attempt.json", 4096) != attempt_bytes(identity)):
            raise ValueError("Local GPU execution authority changed")
    from ergora.runtime.jobs.local import GpuLease

    return GpuLease(spec.run_id, spec.command, Path(intent["working_directory"]).resolve(),
                    {"CUDA_VISIBLE_DEVICES": ",".join(devices)}, pool, devices, origin, source_refs,
                    config_ref, guard_refs, authorize, stop_requested)


def _validate_declarations(intent):
    paths = set()
    for row in intent.get("inputs", []):
        if (not isinstance(row, dict) or row.keys() not in ({"rel_path", "sha256"}, {"rel_path", "sha256", "operation_id", "name"})
                or not isinstance(row["sha256"], str) or not re.fullmatch("[a-f0-9]{64}", row["sha256"])):
            raise ValueError("Invalid frozen file or producer output selection")
        path = relative_path(row["rel_path"], "Job input")
        if path in paths:
            raise ValueError("Duplicate job input")
        paths.add(path)
    outputs = intent.get("declared_outputs", [])
    for row in outputs:
        relative_path(row["rel_path"], "Job output")
    if "derived_index" in intent:
        index = intent["derived_index"]
        names = {row["name"] for row in outputs}
        if (not isinstance(index, dict) or index.keys() != {"source", "index", "indexer_id", "indexer_version"}
                or not all(isinstance(v, str) and v for v in index.values())
                or not {index["source"], index["index"]} <= names or index["source"] == index["index"]):
            raise ValueError("Invalid derived index declaration")



def prepare(provider, state, project_id, revision, request, *, deadline=None):
    project = state.project(project_id)
    if project["revision"] != revision:
        raise ValueError("Project revision changed before job admission")
    if not isinstance(request, dict) or not isinstance(request.get("command"), list):
        raise ValueError("A job request requires a literal command argument list")
    fields = {"command", "timeout_seconds"}
    if provider == "k8s":
        fields |= {"image", "namespace", "context"}
    optional = _BLACKBOX_FIELDS | {"gpu_count"} | ({"backoff_limit", "working_directory"} if provider == "k8s" else {"gpu_pool_selection"})
    if not fields <= request.keys() or request.keys() - fields - optional:
        raise ValueError(f"Job request requires {sorted(fields)} and supports optional {sorted(optional)}")
    if "kind" in request and request["kind"] != BLACKBOX_KIND:
        raise ValueError("Invalid black-box contract kind")
    if "authority" in request and request["authority"] not in ("official", "exploratory"):
        raise ValueError("Invalid black-box authority")
    intent = {**deepcopy(request), "provider": provider}
    if provider == "local":
        intent["working_directory"] = project["repo"]
    spec = _spec(intent, "admission", request["timeout_seconds"])
    _validate_declarations(intent)
    if provider == "local":
        if spec.blackbox and spec.isolation == "isolated_env":
            intent["qualified_cpu_profile"] = "isolated_env"
        elif spec.blackbox:
            limit = time.monotonic() + min(spec.timeout_seconds, 5)
            qualified = probe_blackbox_isolation(spec.isolation, min(deadline, limit) if deadline is not None else limit)
            intent["qualified_cpu_profile"] = qualified["effective_isolation"]
        if bool(spec.gpu_count) != ("gpu_pool_selection" in intent):
            raise ValueError("Local GPU count requires an admitted pool selection")
        if spec.gpu_count:
            pool = intent["gpu_pool_selection"]
            _selected_pool(pool)
            if spec.gpu_count != len(pool["ordered_device_uuids"]):
                raise ValueError("Local GPU count differs from the ordered selection")
        if "shared_export" in intent:
            raise ValueError("A shared export volume requires Kubernetes")
    if provider == "k8s":
        if intent.get("inputs"):
            raise ValueError("Kubernetes file inputs require a qualified input mount")
        from ergora.runtime.jobs.k8s import render_manifest

        if not isinstance(request["context"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,255}", request["context"]):
            raise ValueError("Kubernetes job requires an explicit context")
        render_manifest(spec, request["namespace"])
        if spec.shared_export:
            export_root = Path(spec.shared_export["host_root"])
            with fixed_directory(export_root, "Shared Kubernetes export"):
                if not os.access(export_root, os.R_OK | os.X_OK):
                    raise ValueError("Shared Kubernetes export is inaccessible on this host")
        if shutil.which("kubectl") is None:
            raise ValueError("Kubernetes job dispatch requires kubectl on PATH")
    return intent


def _spec(intent, operation_id, timeout):
    options = {}
    if is_blackbox(intent):
        options = {k: intent[k] for k in ("executable_sha256", "driver_sha256", "driver_arg",
                   "isolation", "authority", "shared_export", "trusted_host_command") if k in intent}
        options["kind"] = intent.get("kind", BLACKBOX_KIND)
        options["staged_inputs"] = bool(intent.get("inputs"))
        for k in ("env_allowlist", "declared_outputs", "inputs"):
            if k in intent and not isinstance(intent[k], list):
                raise ValueError(f"Job {k} must be a list")
        if "env_allowlist" in intent:
            options["env_allowlist"] = tuple(intent["env_allowlist"])
        try:
            options["declared_outputs"] = tuple(DeclaredOutput(**row) for row in intent.get("declared_outputs", []))
        except TypeError as exc:
            raise ValueError("Invalid declared output fields") from exc
    return JobSpec(operation_id, "job", tuple(intent["command"]), timeout,
                   image=intent.get("image"), working_directory=intent.get("working_directory"),
                   gpu_count=intent.get("gpu_count", 0), backoff_limit=intent.get("backoff_limit", 0), **options)


def _directory(state, operation_id) -> Path:
    if not isinstance(operation_id, str) or re.fullmatch("[0-9a-f]{32}", operation_id) is None:
        raise ValueError("Invalid graph job operation ID")
    return check_input_path(state.root / "graph-jobs" / operation_id, state.root)


def _runner(intent, folder, *, gpu_lease=None, stop_requested=None):
    provider = intent["provider"]
    options = ({"directory": folder} if provider == "local"
               else {"namespace": intent["namespace"], "context": intent["context"]})
    if provider == "local" and is_blackbox(intent) and stop_requested is not None:
        options["stop_requested"] = stop_requested
    if gpu_lease is not None:
        options["gpu_lease"] = gpu_lease
    return get_job_runner(provider, **options)


def artifact_grant_paths(state, handle: dict) -> tuple[Path, Path]:
    """Return the original Job UID's artifact grant root and packed block-table directory."""
    folder = _directory(state, handle["run_id"])
    if not isinstance(handle["uid"], str) or not re.fullmatch("[a-zA-Z0-9-]{1,63}", handle["uid"]):
        raise ValueError("Invalid Job UID for artifact registration")
    publication = check_input_path(folder / "published" / handle["uid"], folder)
    return publication / "files", publication / "blocks"


def _provenance(identity, result):
    handle = result["handle"]
    return {**{k: v for k, v in identity.items() if k != "intent"},
            **({"verifier_sha256": result["verifier_sha256"]} if "verifier_sha256" in result else {}),
            "job_run_id": handle["run_id"], "authority": identity["intent"].get("authority", "official"),
            "job_uid": handle["uid"], "handle_sha256": canonical_sha256(handle), "attempt_sha256": canonical_sha256(identity)}


def verify_blackbox_output(state, identity, result, *, selected=None):
    """Reopen the provider controls and verify the declared outputs against their producer."""
    handle = result["handle"]
    intent = identity["intent"]
    if handle["run_id"] != identity["operation_id"] or handle["runner"] != intent["provider"] or handle["job_id"] != "job":
        raise ValueError("Output handle belongs to another job")
    if "qualified_cpu_profile" in intent or "confinement_enforced" in result or "verifier_sha256" in result:
        _verify_execution_controls(_directory(state, identity["operation_id"]), intent, JobHandle(**handle), result)
    root, tables = artifact_grant_paths(state, handle)
    handles = result["artifact_handles"]
    outputs = intent.get("declared_outputs", [])
    if not isinstance(handles, dict) or set(handles) != {o["name"] for o in outputs}:
        raise ValueError("Registered outputs differ from their declarations")
    provenance = _provenance(identity, result)
    index = intent.get("derived_index")
    for row in outputs:
        h = handles[row["name"]]
        derived = None
        if index and row["name"] == index["source"]:
            derived = {"source_sha256": h["sha256"], "index_handle": handles[index["index"]],
                       "indexer_id": index["indexer_id"], "indexer_version": index["indexer_version"]}
        if (h["locator"] != row["name"] or h["media_type"] != row["media_type"] or h["format_hint"] != row.get("format_hint")
                or h["provenance"] != provenance or h["sealed_readonly"] is not True or h["size_bytes"] > row["max_bytes"]
                or h.get("derived_index") != derived):
            raise ValueError("Registered output differs from its original grant")
        if selected is None or selected == row["name"]:
            LocalReadOnlyArtifactStore().verify(h, grant_root=root, block_table_dir=tables, verify_all_blocks=selected is None)


def _copy_file(source, relative, destination, *, max_bytes=None, digest=None, check=None):
    with fixed_file(source, relative, "Job file") as (stream, before), destination.open("xb") as out:
        if max_bytes is not None and before.st_size > max_bytes:
            raise ValueError("Declared output exceeds its byte limit")
        remaining = before.st_size
        h = hashlib.sha256()
        while remaining:
            if check is not None:
                check()
            chunk = stream.read(min(remaining, 1_048_576))
            if not chunk:
                raise ValueError("Job file was truncated")
            remaining -= len(chunk)
            out.write(chunk)
            h.update(chunk)
        after = os.fstat(stream.fileno())
        if stream.read(1) or (before.st_mtime_ns, before.st_ctime_ns) != (after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError("Job file changed while copying")
        if digest is not None and h.hexdigest() != digest:
            raise ValueError("Job input digest differs from its frozen selection")
        out.flush()
        destination.chmod(0o444)
        os.fsync(out.fileno())


def _publish_outputs(state, identity, result):
    intent, handle = identity["intent"], result["handle"]
    root, tables = artifact_grant_paths(state, handle)
    publication = root.parent
    if intent["provider"] == "local":
        source = _directory(state, identity["operation_id"]) / resource_name(handle["run_id"], "job") / "declared-outputs"
    else:
        source = Path(intent["shared_export"]["host_root"]) / handle["uid"]
    if not publication.exists():
        publication.parent.mkdir(mode=0o700, exist_ok=True)
        fsync_directory(publication.parent.parent)
        stage = Path(tempfile.mkdtemp(dir=publication.parent))
        files, blocks = stage / root.name, stage / tables.name
        try:
            files.mkdir(mode=0o700)
            handles = {}
            for row in intent["declared_outputs"]:
                name = row["name"]
                _copy_file(source, row["rel_path"], files / name, max_bytes=row["max_bytes"])
                handles[name] = LocalReadOnlyArtifactStore().register(files, name, media_type=row["media_type"],
                    format_hint=row.get("format_hint"), provenance=_provenance(identity, result),
                    block_table_dir=blocks, sealed_readonly=True)
            if index := intent.get("derived_index"):
                raw = handles[index["source"]]
                raw["derived_index"] = {"source_sha256": raw["sha256"], "index_handle": handles[index["index"]],
                                        "indexer_id": index["indexer_id"], "indexer_version": index["indexer_version"]}
            output = {**result, "artifact_handles": handles}
            write_immutable_record(stage / "receipt.json", {"output": output, "sha256": canonical_sha256(output)})
            fsync_directory(files)
            with suppress(FileExistsError):
                rename_exclusive(stage, publication)
            fsync_directory(publication.parent)
        finally:
            if stage.exists():
                # Only ordinary files created in this unpublished, owned stage are sealed.
                if os.name == "nt" and files.is_dir():
                    for path in files.iterdir():
                        path.chmod(0o600)
                shutil.rmtree(stage)
    return _published_output(publication / "receipt.json")


def _published_output(path):
    receipt = decode_record(read_raw(path, _RESULT_LIMIT * 8))
    if canonical_sha256(receipt["output"]) != receipt["sha256"]:
        raise ValueError("Published Job output digest differs from its original receipt")
    return receipt["output"]


def original_output(state, project: str, revision: int, operation_id: str, name: str) -> tuple[dict, dict, Path, Path]:
    """Resolve one original attested handle and its roots for a store-verified read or copy."""
    folder = _directory(state, operation_id)
    identity = decode_record(read_raw(folder / "intent.json", _RESULT_LIMIT))
    if (identity["project"], identity["project_revision"], identity["operation_id"]) != (project, revision, operation_id):
        raise ValueError("Producer belongs to another project revision or operation")
    terminal = decode_record(read_raw(folder / "terminal.json", 4096))
    if terminal["operation_id"] != operation_id:
        raise ValueError("Producer terminal operation changed")
    output = _read_result(state, terminal, selected=name)
    if name not in output.get("artifact_handles", {}):
        raise ValueError("Producer has no such registered output")
    root, tables = artifact_grant_paths(state, output["handle"])
    return identity, output["artifact_handles"][name], root, tables


def _stage_inputs(state, folder, identity, check):
    intent = identity["intent"]
    for row in intent.get("inputs", []):
        check()
        relative = relative_path(row["rel_path"], "Job input")
        path = folder / "inputs" / relative
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if "operation_id" not in row:
            _copy_file(Path(intent["working_directory"]), row["rel_path"], path, digest=row["sha256"], check=check)
        else:
            _, h, root, _ = original_output(state, identity["project"], identity["project_revision"], row["operation_id"], row["name"])
            if (h["sha256"] != row["sha256"] or (intent.get("authority", "official") == "official"
                    and h["provenance"]["authority"] != "official")):
                raise ValueError("Job input digest or authority differs from producer")
            # The registered whole-file digest pins the copy after the producer's block verification.
            _copy_file(root, h["locator"], path, max_bytes=h["size_bytes"], digest=h["sha256"], check=check)


def _cancel_cause(folder, handle):
    try:
        raw = read_raw(folder / "cancel-attempt.json", 1024)
    except FileNotFoundError:
        return None
    if raw == handle.uid.encode("ascii"):
        return "unspecified"  # Earlier attempts recorded only the original UID.
    attempt = decode_record(raw)
    if attempt.get("uid") != handle.uid or attempt.get("cause") not in ("stop", "deadline", "cleanup"):
        raise ValueError("Invalid cancellation attempt for the original Job UID")
    return attempt["cause"]


def _cancel_original(runner, folder, handle, cause):
    # The first sender owns the cause. The original reservation binds "deadline" to leaf or wall.
    attempt = canonical_json_bytes({"uid": handle.uid, "cause": cause})
    try:
        write_atomic_bytes(folder / "cancel-attempt.json", attempt, exclusive=True)
    except FileExistsError:
        if _cancel_cause(folder, handle) is None:
            raise ValueError("Original Job cancellation attempt disappeared") from None
        return runner.observe(handle, cancellation_requested=True)
    return runner.cancel(handle)


def _submit_timeout(folder, intent_seconds, timeout, deadline):
    # Persist the binding constraint before send. Recording it can consume wall time
    # and change the winner from the intent to the outer deadline, but never back.
    marker = folder / "timeout-source"
    if intent_seconds <= min(timeout, deadline - time.monotonic()):
        write_atomic_bytes(marker, b"intent.timeout_seconds", exclusive=True)
        if intent_seconds <= min(timeout, deadline - time.monotonic()):
            return intent_seconds
    write_atomic_bytes(marker, b"deadline")
    return int(min(intent_seconds, timeout, deadline - time.monotonic()))


def _request_from_intent(intent):
    return {k: v for k, v in intent.items() if k not in ("provider", "qualified_cpu_profile")
               and not (intent["provider"] == "local" and k == "working_directory")}


def run(state, identity, timeout, stop_requested, *, deadline):
    identity = deepcopy(identity)
    operation_id, intent = identity["operation_id"], identity["intent"]
    folder = _directory(state, operation_id)
    folder.mkdir(parents=True, exist_ok=False, mode=0o700)
    write_immutable_record(folder / "intent.json", identity)
    authority = {"authority": intent.get("authority", "official")} if is_blackbox(intent) else {}
    def unsent(stopped):
        terminal = {"operation_id": operation_id, "status": "not_dispatched", **authority}
        if not stopped:
            terminal["timeout_source"] = "deadline"
        write_immutable_record(folder / "terminal.json", terminal)
        return terminal

    stopped = stop_requested()
    if stopped or deadline - time.monotonic() < 1:
        return unsent(stopped)
    request = _request_from_intent(intent)
    try:
        admitted = prepare(intent["provider"], state, identity["project"], identity["project_revision"], request,
                           deadline=deadline)
    except JobPreparationStopped:
        stopped = stop_requested()
        if stopped or deadline - time.monotonic() < 1:
            return unsent(stopped)
        raise
    if admitted != intent:
        raise ValueError("Graph job differs from its frozen admission")
    stopped = stop_requested()
    if stopped or deadline - time.monotonic() < 1:
        return unsent(stopped)
    lease = partial(_lease, state, identity, folder, stop_requested) if "gpu_pool_selection" in intent else None
    runner = _runner(intent, folder, gpu_lease=lease, stop_requested=stop_requested)
    def check_preparation():
        if stop_requested() or time.monotonic() >= deadline:
            raise InterruptedError("Job preparation stopped before submission")

    try:
        _stage_inputs(state, folder, identity, check_preparation)
    except InterruptedError:
        return unsent(stop_requested())
    write_atomic_bytes(folder / "submit-attempt.json", attempt_bytes(identity), exclusive=True)
    remaining = _submit_timeout(folder, intent["timeout_seconds"], timeout, deadline)
    stopped = stop_requested()
    if stopped or remaining < 1:
        return unsent(stopped)
    try:
        handle = runner.submit(_spec(intent, operation_id, remaining))
    except JobPreparationStopped:
        return unsent(stop_requested())
    try:
        write_immutable_record(folder / "handle.json", asdict(handle))
        observation = runner.observe(handle)
        while observation.state in {"pending", "running"}:
            stopped = stop_requested()
            if stopped or time.monotonic() >= deadline:
                observation = _cancel_original(runner, folder, handle, "stop" if stopped else "deadline")
                while observation.state in {"pending", "running", "cancelling"} and time.monotonic() < deadline:
                    time.sleep(.025)
                    observation = runner.observe(handle, cancellation_requested=True)
                break
            time.sleep(.025)
            observation = runner.observe(handle)
    except BaseException:
        # A provider call can fail after STOP or the original deadline became binding.
        cause = "cleanup"
        try:
            if stop_requested():
                cause = "stop"
        finally:
            if cause == "cleanup" and time.monotonic() >= deadline:
                cause = "deadline"
            _cancel_original(runner, folder, handle, cause)
        raise
    return _terminal(state, identity, runner, folder, handle, observation)


def _terminal(state, identity, runner, folder, handle, observation):
    if observation.state in {"pending", "running", "cancelling", "missing", "unknown"}:
        raise ValueError(f"Original job has no confirmed terminal receipt: {observation.state}")
    terminal = {"operation_id": handle.run_id, "status": observation.state}
    intent = identity["intent"]
    if is_blackbox(intent):
        terminal["authority"] = intent.get("authority", "official")
    if "gpu_pool_selection" in intent:
        terminal["gpu_release"] = _verify_gpu_release(folder, identity, handle, observation.state)
    if observation.state == "timed_out" and (folder / "timeout-source").exists():
        terminal["timeout_source"] = read_raw(folder / "timeout-source", 64).decode("ascii")
    if observation.state == "cancelled" and _cancel_cause(folder, handle) == "deadline":
        terminal["timeout_source"] = "deadline"
    if observation.state == "succeeded":
        artifacts = runner.fetch_artifacts(handle)
        result = {"handle": asdict(handle), "observation": asdict(observation), "artifacts": {}}
        if "gpu_release" in terminal:
            result["gpu_release"] = terminal["gpu_release"]
        for name, raw in artifacts.files:
            entry = {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}
            if name == "stdout.txt" or name.startswith("logs/"):
                if len(raw) > _RESULT_LIMIT:
                    raise ValueError("Job output exceeds graph result capacity")
                entry["text"] = raw.decode("utf-8")
            result["artifacts"][name] = entry
        if is_blackbox(intent):
            name = "pods.json" if handle.runner == "k8s" else "isolation.json"
            raw = dict(artifacts.files).get(name)
            controls = _execution_controls(intent, handle, raw)
            if handle.runner == "k8s" and raw is not None:
                # Concurrent terminal readers can fetch different resource versions of the same Pod.
                with suppress(FileExistsError):
                    write_atomic_bytes(folder / f"pods-{result['artifacts'][name]['sha256']}.json", raw, exclusive=True)
            result.update(kind=BLACKBOX_KIND, authority=terminal["authority"], attempt_sha256=canonical_sha256(identity),
                          artifact_handles={}, **controls)
            if intent.get("declared_outputs"):
                result = _publish_outputs(state, identity, result)
            return _complete_output(state, folder, identity, handle, result)
        write_immutable_record(folder / "output.json", result)
        terminal["output_sha256"] = canonical_sha256(result)
    write_immutable_record(folder / "terminal.json", terminal)
    return terminal


def _execution_controls(intent, handle, raw):
    if intent["provider"] == "k8s":
        from ergora.runtime.jobs.k8s import verified_image_digest

        if raw is None:
            raise ValueError("Kubernetes Job lacks its Pod execution receipt")
        return {"effective_isolation": "kubernetes", "confinement_enforced": True,
                "verifier_sha256": verified_image_digest(decode_record(raw), handle, intent["image"], list(intent["command"]))}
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
    return {key: controls[key] for key in ("effective_isolation", "confinement_enforced", "verifier_sha256",
                                           "network_isolated", "device_control")}


def _verify_execution_controls(folder, intent, handle, output):
    name = "pods.json" if handle.runner == "k8s" else "isolation.json"
    digest = output["artifacts"].get(name, {}).get("sha256")
    if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError(f"Original Job lacks its {name} receipt")
    if handle.runner == "k8s":
        try:
            raw = read_raw(folder / f"pods-{digest}.json", 4 * 1024 * 1024)
        except FileNotFoundError as error:
            raise ValueError("Original Kubernetes Pod receipt is missing") from error
    else:
        raw = read_raw(folder / resource_name(handle.run_id, "job") / name, 4096)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError(f"Original Job {name} receipt changed")
    controls = _execution_controls(intent, handle, raw)
    # Original local outputs projected only the isolation and verifier. Always
    # authenticate and validate the complete raw controls before comparing them.
    details = {"network_isolated", "device_control"}
    if "qualified_cpu_profile" not in intent and details.isdisjoint(output):
        controls = {key: value for key, value in controls.items() if key not in details}
    if any(key not in output or output[key] != value for key, value in controls.items()):
        raise ValueError("Recorded Job execution differs from its original provider receipt")


def _complete_output(state, folder, identity, handle, output):
    if output["handle"] != asdict(handle) or output["observation"]["state"] != "succeeded":
        raise ValueError("Saved black-box output differs from its successful original Job")
    terminal = {"operation_id": handle.run_id, "status": "succeeded", "output_sha256": canonical_sha256(output),
                "authority": identity["intent"].get("authority", "official")}
    if "gpu_pool_selection" in identity["intent"]:
        terminal["gpu_release"] = output.get("gpu_release")
    _verify_result(state, folder, terminal, output, selected=None)
    write_immutable_record(folder / "output.json", output)
    write_immutable_record(folder / "terminal.json", terminal)
    return terminal


class _UnverifiedGpuRelease(ValueError):
    pass


def _verify_gpu_release(folder, identity, handle, status):
    try:
        return _gpu_release(folder, identity, handle, status)
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise _UnverifiedGpuRelease("Cannot verify the original GPU release") from error


def _gpu_release(folder, identity, handle, status):
    native = folder / resource_name(handle.run_id, handle.job_id)
    selection = identity["intent"]["gpu_pool_selection"]
    if (native / "gpu-unsent.json").exists():
        unsent = decode_record(read_raw(native / "gpu-unsent.json", 4096))
        if unsent == {"status": status, "uid": handle.uid} and status in ("cancelled", "timed_out"):
            if (native / "gpu-request.json").exists():
                receipt = decode_record(read_raw(native / "gpu-guard.json", _RESULT_LIMIT))
                if (receipt["resource"] is not None or receipt["process_result"] is not None
                        or receipt["request_id"] is not None or receipt["guard_returncode"] != 0):
                    raise ValueError("GPU unsent marker conflicts with its original guard")
            return {"status": "not_requested", "session_id": selection["session_id"]}
        raise ValueError("GPU job lacks its original request")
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


def result(state, terminal) -> dict:
    return _read_result(state, terminal, selected=None)


def _read_result(state, terminal, *, selected):
    if terminal["status"] != "succeeded":
        raise ValueError(f"Job ended with {terminal['status']}")
    folder = _directory(state, terminal["operation_id"])
    output = decode_record(read_raw(folder / "output.json", _RESULT_LIMIT * 8))
    _verify_result(state, folder, terminal, output, selected=selected)
    return output


def _verify_result(state, folder, terminal, output, *, selected):
    if canonical_sha256(output) != terminal["output_sha256"]:
        raise ValueError("Original job output digest differs from terminal receipt")
    if "gpu_release" in terminal or "gpu_release" in output:
        identity = decode_record(read_raw(folder / "intent.json", _RESULT_LIMIT))
        proof = _verify_gpu_release(folder, identity, JobHandle(**output["handle"]), terminal["status"])
        if terminal.get("gpu_release") != proof or output.get("gpu_release") != proof:
            raise _UnverifiedGpuRelease("Job result differs from its original GPU release")
    if "authority" in terminal or output.get("kind") == BLACKBOX_KIND:
        identity = decode_record(read_raw(folder / "intent.json", _RESULT_LIMIT))
        authority = identity["intent"].get("authority", "official")
        if (terminal.get("authority") != authority or output.get("authority") != authority
                or output.get("attempt_sha256") != canonical_sha256(identity)
                or read_raw(folder / "submit-attempt.json", 4096) != attempt_bytes(identity)
                or output["handle"] != decode_record(read_raw(folder / "handle.json", 4096))):
            raise ValueError("Job result differs from its original black-box attempt")
        verify_blackbox_output(state, identity, output, selected=selected)


def observe(state, identity, request) -> dict:
    folder = _directory(state, identity["operation_id"])
    intent = _request_from_intent(identity["intent"])
    if canonical_sha256(intent) != canonical_sha256(request):
        raise ValueError("Job selection differs from its frozen input")
    try:
        saved = decode_record(read_raw(folder / "intent.json", _RESULT_LIMIT))
    except FileNotFoundError:
        return {"native_status": "unconfirmed"}
    if canonical_sha256(saved) != canonical_sha256(identity):
        raise ValueError("Job receipt differs from the original graph operation")
    try:
        terminal = decode_record(read_raw(folder / "terminal.json", 4096))
    except FileNotFoundError:
        return {"native_status": "unknown"}
    if terminal["operation_id"] != identity["operation_id"] or terminal["status"] not in TERMINAL:
        raise ValueError("Invalid original graph job terminal receipt")
    if is_blackbox(identity["intent"]) and terminal.get("authority") != identity["intent"].get("authority", "official"):
        raise ValueError("Job terminal authority changed")
    if "gpu_pool_selection" in identity["intent"] and terminal["status"] != "not_dispatched":
        try:
            handle = JobHandle(**decode_record(read_raw(folder / "handle.json", 4096)))
            if _verify_gpu_release(folder, identity, handle, terminal["status"]) != terminal.get("gpu_release"):
                return {"native_status": "unknown"}
        except (OSError, KeyError, ValueError):
            return {"native_status": "unknown"}
    answer: dict = {"native_status": terminal["status"]}
    if terminal.get("timeout_source"):
        answer["timeout_source"] = terminal["timeout_source"]
    if terminal["status"] == "succeeded":
        answer["result"] = result(state, terminal)
    return answer


def reconcile(state, identity, request, *, cancel=False) -> dict:
    """Re-read the original provider UID when submission returned but final publication was interrupted."""
    observed = observe(state, identity, request)
    folder = _directory(state, identity["operation_id"])
    if observed["native_status"] == "unconfirmed" and not (folder / "submit-attempt.json").exists():
        return {"native_status": "not_dispatched"}
    if observed["native_status"] != "unknown":
        return observed
    try:
        handle_raw = read_raw(folder / "handle.json", 4096)
    except FileNotFoundError:
        if not (folder / "submit-attempt.json").exists():
            return {"native_status": "not_dispatched"}
        if identity["intent"]["provider"] != "local":
            return {"native_status": "unknown"}
        native = folder / resource_name(identity["operation_id"], "job")
        try:
            handle_raw = read_raw(native / "handle.json", 4096)
        except FileNotFoundError:
            return {"native_status": "unknown"}
    handle = JobHandle(**decode_record(handle_raw))
    if handle.run_id != identity["operation_id"] or handle.job_id != "job" or handle.runner != identity["intent"]["provider"]:
        raise ValueError("Saved Job handle differs from the original graph attempt")
    saved = None
    if identity["intent"].get("declared_outputs"):
        root, _ = artifact_grant_paths(state, asdict(handle))
        if (root.parent / "receipt.json").exists():
            saved = _published_output(root.parent / "receipt.json")
    if saved is None and is_blackbox(identity["intent"]) and (folder / "output.json").exists():
        saved = decode_record(read_raw(folder / "output.json", _RESULT_LIMIT * 8))
    if saved is not None:
        try:
            _complete_output(state, folder, identity, handle, saved)
        except _UnverifiedGpuRelease:
            return {"native_status": "unknown"}
        return {"native_status": "succeeded", "result": saved}
    runner = _runner(identity["intent"], folder)
    observation = (_cancel_original(runner, folder, handle, "stop") if cancel else
                   runner.observe(handle, cancellation_requested=_cancel_cause(folder, handle) is not None))
    if observation.state in {"succeeded", "failed", "timed_out", "cancelled"}:
        write_immutable_record(folder / "handle.json", asdict(handle))
        try:
            _terminal(state, identity, runner, folder, handle, observation)
        except _UnverifiedGpuRelease:
            return {"native_status": "unknown"}
        return observe(state, identity, request)
    return {"native_status": observation.state}


def registration(provider):
    node = {"capability": f"job.{provider}", "label": f"Run a {provider} job", "label_zh": f"运行 {provider} 作业",
            "input": "request", "output": "result", "authorization": "selected_command", "stop": "original_job"}
    return WorkflowTool(provider, node, partial(prepare, provider), run, result, observe,
                        terminal_statuses=TERMINAL, result_status="succeeded", reconcile=reconcile, requires_shell=True)
