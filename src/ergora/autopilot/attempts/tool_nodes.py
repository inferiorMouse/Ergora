"""Frozen tool selections and exact-operation readback for checkpointed graphs."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from ergora.agents.tools import job_tool, workflow_tools
from ergora.autopilot.attempts import _agent_receipts, _routing
from ergora.autopilot.policy import _isolation_hints, benchmark
from ergora.autopilot.policy._types import DispatchTicket, LeafOutcome
from ergora.autopilot.state import _owner_receipts, _store, external_ops
from ergora.runtime import budget_clock
from ergora.runtime.jobs import JobHandle, JobObservation, get_job_runner
from ergora.storage.artifacts import LocalReadOnlyArtifactStore
from ergora.storage.assets import (
    canonical_json_bytes,
    canonical_sha256,
    check_input_path,
    decode_record,
    read_raw,
    write_atomic_bytes,
    write_immutable_record,
)


class ToolEnded(ValueError):
    def __init__(self, status: str, capability: str, timeout_source: str | None = None, warning: dict | None = None):
        self.warning = warning
        self.timeout_source = timeout_source
        cancellation = "timed_out" if timeout_source == "deadline" else "cancelled"
        self.status = {"not_dispatched": cancellation, "cancelled": cancellation}.get(status, status)
        super().__init__(f"{capability} ended with {status}")


def _require_result(status, record, receipt):
    if status in {"failed", "timed_out", "cancelled", "not_dispatched"}:
        warning = _isolation_hints.worker_warning(record, receipt.get("execution_controls", {}))
        raise ToolEnded(status, record["binding"]["capability"], receipt.get("timeout_source"), warning)


def grant_clock(seconds):
    if sys.platform == "linux":
        return budget_clock.authorize(seconds)
    return {"utc": time.time(), "monotonic": time.monotonic()}


def remaining_budget(run):
    clock = run["admission"]["tool_clock"]
    seconds = run["config"]["budget"]["wall_seconds"]
    if "boot_id" in clock:
        budget_clock.validate(clock, seconds)
        return budget_clock.remaining(clock, seconds)
    wall = time.time() - clock["utc"]
    elapsed = time.monotonic() - clock["monotonic"]
    if min(wall, elapsed) < 0 or abs(wall - elapsed) > 5:
        raise ValueError("Original graph job clock changed; its deadline cannot be renewed")
    return seconds - max(wall, elapsed)


def submit_exploratory_probe(state, run_id: str, parent_operation_id: str, arguments: list[str], *,
                             operation_id: str, stop_requested: Callable[[], bool], deadline: float) -> dict:
    """Append literal arguments within a live diagnosis leaf's frozen local Job grant."""
    if (operation_id == parent_operation_id or not isinstance(arguments, list)
            or not all(isinstance(arg, str) for arg in arguments)):
        raise ValueError("Probe requires a distinct operation and literal arguments")

    def reservation():
        directory, run = _store.load_run_projection(state, run_id)
        entries = [entry for entry in _store.active_in_flight_list(run) if entry["agent_run_id"] == parent_operation_id]
        if (run["status"] != "running" or _store.stop_flag_present(directory) or len(entries) != 1
                or entries[0]["round"] != run["round"] or entries[0]["role"] != "diagnosis"):
            raise ValueError("Probe requires a live diagnosis reservation")
        entry = entries[0]
        req = entry.get("probe_request")
        if not isinstance(req, dict) or req.get("authority") != "exploratory" or not req.get("executable_sha256"):
            raise ValueError("Diagnosis reservation lacks a pinned exploratory Job grant")
        if "tool_clock" not in run["admission"] or type(entry.get("window_deadline")) not in (int, float):
            raise ValueError("Diagnosis reservation lacks its original clock or deadline")
        now = time.monotonic()
        expires = min(entry["window_deadline"], now + remaining_budget(run))
        if time.monotonic() >= expires:
            raise ValueError("Original diagnosis deadline expired")
        identity = {"project": run["project"], "project_revision": run["project_revision"], "run_id": run_id,
                    "round": run["round"], "instance": entry["node"], "parent_operation_id": parent_operation_id}
        return identity, entry, expires

    identity, entry, expires = reservation()
    deadline = min(expires, deadline)

    def _reservation_lost() -> bool:
        try:
            live, current, _ = reservation()
            return live != identity or current != entry
        except (OSError, KeyError, ValueError):
            return True

    stopped = _store.make_throttled_poll(_reservation_lost, immediate=stop_requested)

    req = entry["probe_request"]
    request = {**req, "command": [*req["command"], *arguments]}
    intent = job_tool.prepare("local", state, identity["project"], identity["project_revision"], request, deadline=deadline)
    return job_tool.run(state, {**identity, "operation_id": operation_id, "intent": intent}, req["timeout_seconds"],
                        stopped, deadline=deadline)


def selection(run, leaf):
    binding = run["admission"]["tool_bindings"][leaf["path"]]
    if binding["capability"] != leaf["capability"]:
        raise ValueError("Tool reservation differs from frozen graph capability")
    return binding


def request(state, run, leaf, operation_id, *, round_number=None):
    snapshot = run if round_number is None else {**run, "round": round_number}
    return _round_request(state, snapshot, leaf, operation_id, cancel_dispatch=None)


def _round_request(state, run, leaf, operation_id, *, cancel_dispatch):
    number = run["round"]
    binding = selection(run, leaf)
    extra = {}
    rule = run["config"].get("loop", {})
    if "benchmark" in rule and leaf["path"] == benchmark.run_slots(run)[0]["path"]:
        directory = state.root / "autopilot" / "runs" / run["run_id"]
        previous = benchmark.read_round(directory, run, number - 1) if number > 1 else None
        if previous:
            # A sent job has its own original dispatch and provider identity for STOP.
            if cancel_dispatch is None:
                try:
                    _agent_receipts.verify_benchmark_successor(state, run, previous)
                except _agent_receipts.ReceiptVerificationError as error:
                    raise _routing.LeafAdmissionRejectionError(
                        leaf["path"],
                        f"cannot verify previous-round benchmark evidence from {error.leaf_path}: {error}",
                    ) from error
            extra["selection"] = previous["sources"]
            extra["round_sha256"] = canonical_sha256(previous)
        parameters = benchmark.data_argument(rule, previous)
        if "parity_oracle_sha256" in parameters:
            extra["parity_evidence"] = _parity_evidence(state, run, operation_id, parameters)
        extra["parameters"] = parameters
        binding = benchmark.effective_binding(binding, rule, parameters)
    record = {"project": run["project"], "project_revision": run["project_revision"], "run_id": run["run_id"],
            "manifest_digest": run["manifest_digest"], "instance": leaf["path"], "round": number,
            "operation_id": operation_id, "binding": binding, **extra,
            "upstream": [{"instance": dep, "run_id": run["node_states"][dep]["last_run_id"],
                          "input_digest": run["node_states"][dep]["last_input_digest"],
                          "result_sha256": run["node_states"][dep]["output_sha256"]} for dep in leaf["depends_on"]]}
    if cancel_dispatch is not None and canonical_sha256(cancel_dispatch) != canonical_sha256(dispatch_identity(record)):
        raise ValueError("Job cancellation differs from its original dispatch")
    return record


def _parity_evidence(state, run, operation_id, params):
    """Resolve the preselected verifier output before launching the measurement."""
    grant = run["config"]["loop"]["benchmark"]
    selected = grant.get("parity_verifier", {}).get("outputs", {}).get(params["candidate"])
    if not selected or selected["operation_id"] == operation_id:
        return None
    try:
        identity, handle, root, tables = job_tool.original_output(state, run["project"], run["project_revision"],
                                                                 selected["operation_id"], selected["name"])
        intent = identity["intent"]
        oracle = handle["provenance"].get("verifier_sha256")
        producer = intent.get("driver_sha256") or intent.get("executable_sha256") or oracle
        trial_driver = grant.get("driver_sha256") or grant["request"].get("image", "").partition("@sha256:")[2]
        origin = (identity.get("run_id"), identity.get("instance"))
        if (not all(isinstance(field, str) and field for field in origin) or type(identity.get("round")) is not int
                or identity["round"] < 1 or producer in (params["candidate"], trial_driver)
                or oracle in (params["candidate"], trial_driver) or identity.get("parent_operation_id") == operation_id
                or oracle != params["parity_oracle_sha256"] or handle["provenance"]["authority"] != "official"
                or handle["sha256"] != selected["sha256"] or handle["size_bytes"] > 16_384):
            return None
        raw = LocalReadOnlyArtifactStore().read_slice(handle, grant_root=root, block_table_dir=tables,
                                                     offset=0, max_bytes=16_384)
        return {"operation_id": selected["operation_id"], "sha256": handle["sha256"], "authority": "official",
                "receipt": decode_record(raw)}
    except (OSError, KeyError, ValueError):
        return None


def benchmark_grant(run):
    config = run.get("config", {})
    if "benchmark" in config.get("loop", {}):
        return {"benchmark_sha256": canonical_sha256({"loop": config["loop"], "budget": config["budget"]}),
                **{k: v for k, v in run["admission"].items() if k == "diagnostic_rounds"}}
    return {}


def verify_grant(directory, run):
    if not (run.get("admission") or {}).get("tool_bindings") and not (directory / "tool-grant.json").exists() and not benchmark_grant(run):
        return
    grant = decode_record(read_raw(directory / "tool-grant.json", 1_048_576))
    if not (run.get("admission") or {}).get("tool_bindings") or grant != {"run_id": run["run_id"], "manifest_digest": run["manifest_digest"],
                 "project_revision": run["project_revision"], "bindings": run["admission"]["tool_bindings"],
                 "clock": run["admission"]["tool_clock"], **benchmark_grant(run)}:
        raise ValueError("Tool admission differs from the original operator grant")


def verify_open_round(directory, run):
    verify_grant(directory, run)
    if "benchmark" in run["config"].get("loop", {}) and (directory / "benchmark" / f"round-{run['round']}.json").exists():
        raise ValueError("Benchmark round already has an immutable verdict")


def prepare(directory, record):
    write_immutable_record(directory / "tool.json", record)
    digest = canonical_sha256(record)
    return {"digest": digest, "request": {"task_sha256": digest, "prompt_bytes": 0}}


def original(directory, digest):
    record = decode_record(read_raw(Path(directory) / "tool.json", 1_048_576))
    if canonical_sha256(record) != digest:
        raise ValueError("Tool request differs from its reserved input digest")
    return record


def dispatch_identity(record):
    if record["binding"]["capability"] in ("job.local", "job.k8s") and job_tool.is_blackbox(record["binding"]["intent"]):
        return job_tool.blackbox_identity(record)
    return workflow_tools.operation_identity(record["project"], record["project_revision"],
                                             record["binding"]["intent"], record["operation_id"])


def document(record, result):
    if "parameters" in record:
        result = benchmark.measurement(record, result)
    return {"summary": record["binding"]["capability"], "artifacts": {
        "response": json.dumps(result, allow_nan=False, ensure_ascii=False, sort_keys=True)}}


def _parse_iso_timestamp(value: object) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _recover_tool_elapsed_seconds(state, record: dict, result: dict, entry: dict) -> float | None:
    """Recover non-negative elapsed_seconds from durable tool/job observation or dispatch/terminal timestamps."""
    containers = [result]
    obs = result.get("observation") if isinstance(result, dict) else None
    if isinstance(obs, dict):
        containers.append(obs)
    for box in containers:
        if not isinstance(box, dict):
            continue
        for key in ("elapsed_seconds", "duration_seconds"):
            val = box.get(key)
            if isinstance(val, int | float) and not isinstance(val, bool) and val >= 0.0:
                return round(float(val), 4)
        start_ts = _parse_iso_timestamp(box.get("started_at")) or _parse_iso_timestamp(box.get("created_at"))
        end_ts = _parse_iso_timestamp(box.get("finished_at")) or _parse_iso_timestamp(box.get("completed_at"))
        if start_ts is not None and end_ts is not None and end_ts >= start_ts:
            return round(end_ts - start_ts, 4)
    start_ts = _parse_iso_timestamp(entry.get("dispatched_at"))
    input_dir_raw = entry.get("input_dir")
    input_dir = Path(input_dir_raw) if isinstance(input_dir_raw, str) and input_dir_raw else None
    if start_ts is None and input_dir is not None:
        with suppress(OSError):
            start_ts = os.stat(input_dir / "dispatch.json").st_mtime
    if start_ts is None:
        return None
    end_ts: float | None = None
    op_id = record.get("operation_id") if isinstance(record, dict) else None
    candidates: list[Path] = []
    if isinstance(op_id, str) and op_id:
        candidates.append(state.root / "graph-jobs" / op_id / "terminal.json")
    if input_dir is not None:
        candidates.append(input_dir / "terminal.json")
    for cand in candidates:
        with suppress(OSError):
            end_ts = os.stat(cand).st_mtime
            break
    if end_ts is None:
        end_ts = time.time()
    return round(max(0.0, end_ts - start_ts), 4)


def _outcome(record, result, *, elapsed_seconds: float | None = None):
    doc = document(record, result)
    return LeafOutcome(
        "succeeded", doc["summary"], None, canonical_sha256(doc), doc["artifacts"]["response"][:8192],
        elapsed_seconds=elapsed_seconds, isolation_warning=_isolation_hints.worker_warning(record, result),
    )


def detached(run, path):
    binding = run.get("admission", {}).get("tool_bindings", {}).get(path, {})
    return binding.get("capability") in ("job.local", "job.k8s") and binding["intent"].get("detached") is True


class _PendingJob(Exception):
    def __init__(self, status, message):
        self.outcome = LeafOutcome(status, message, None, None, None,
                                   needs_reconciliation=status in (external_ops.WAITING, external_ops.UNKNOWN))


def _pending(op):
    op_id = op["op_id"]
    if op["state"] == external_ops.UNKNOWN:
        return _PendingJob(external_ops.UNKNOWN, f"Run ergora run resolve {op_id} --attach HANDLE | --confirm-absent | --abandon")
    return _PendingJob(external_ops.WAITING, f"Waiting for external operation {op_id}")


def _restore_handle(runner, op):
    handle = external_ops.job_handle(op)
    if not isinstance(handle, JobHandle) or handle.run_id != op["attempt_id"] or handle.job_id != "job":
        raise ValueError("Original external Job handle required")
    write_immutable_record(runner.folder / "handle.json", asdict(handle))
    return handle


def _abandon_job(state, record, runner, op):
    reason = f"External operation {op['op_id']} abandoned"
    if not op["external_handle"]:
        raise _PendingJob("abandoned", f"{reason}. No handle available, verify provider cleanup manually")
    handle = _restore_handle(runner, op)
    outcome = job_tool.reconcile(state, dispatch_identity(record), record["binding"]["request"], cancel=True)
    if outcome["native_status"] in ("unknown", "missing"):
        raise ValueError(f"{reason}. Job {handle.uid} is {outcome['native_status']}. Verify provider cleanup")
    if outcome["native_status"] not in external_ops.SETTLED:
        raise _PendingJob(external_ops.WAITING, f"{reason}. Waiting for original Job cleanup")
    raise _PendingJob("abandoned", f"{reason}. Provider confirmed {outcome['native_status']}")


def _recover_job(state, run, entry, record, dispatch, cancel):
    identity = dispatch_identity(record)
    op = external_ops.operation_for_attempt(state, run["run_id"], record["operation_id"])
    if op is None:
        # No committed intent means no provider call was authorized.
        raise _PendingJob("unsent", "Interrupted before external submission")
    if (op["leaf_path"] != record["instance"] or op["request_digest"] != entry["input_digest"]
            or op["provider"] != identity["intent"]["provider"]
            or decode_record(read_raw(dispatch, 1_048_576)) != identity):
        raise ValueError("External operation differs from its reserved dispatch")
    runner = job_tool.DetachedJob(state, identity, cancel=cancel)
    op = external_ops.reconcile_external_operation(state, op["op_id"], runner)
    if op["state"] == "abandoned":
        _abandon_job(state, record, runner, op)
    if op["state"] == "confirmed_absent":
        raise _PendingJob(op["state"], f"External operation {op['op_id']} {op['state']}")
    if op["state"] not in external_ops.SETTLED:
        raise _pending(op)
    if op["external_handle"] is not None:
        _restore_handle(runner, op)
    return job_tool.reconcile(state, identity, record["binding"]["request"],
                              observation=JobObservation(**op["result_document"]))


def inspect(state, run, leaf, entry, *, recover=False, cancel=False):
    directory = state.root / "autopilot" / "runs" / run["run_id"]
    source = check_input_path(Path(entry["input_dir"]), directory)
    if source.parent != directory / "inputs":
        raise ValueError("Tool receipt is outside its original run")
    verify_grant(directory, run)
    record = original(source, entry["input_digest"])
    snapshot = {**run, "round": entry["round"]}
    dispatch = source / "dispatch.json"
    sent = decode_record(read_raw(dispatch, 1_048_576)) if recover and cancel and dispatch.exists() else None
    if record != _round_request(state, snapshot, leaf, entry["agent_run_id"], cancel_dispatch=sent):
        raise ValueError("Tool attempt differs from its original round or binding")
    tool = workflow_tools.resolve(leaf["capability"])
    args = state, dispatch_identity(record), record["binding"]["request"]
    if recover and detached(run, leaf["path"]):
        observed = _recover_job(state, run, entry, record, dispatch, cancel)
    elif recover and not dispatch.exists():
        if tool.observe(*args)["native_status"] == "unconfirmed":
            raise ToolEnded("not_dispatched", leaf["capability"])
        raise ValueError("Provider has original evidence outside the recorded dispatch")
    else:
        observed = tool.reconcile(*args, cancel=cancel) if recover and tool.reconcile else tool.observe(*args)
    status = observed["native_status"]
    _require_result(status, record, observed)
    if status != tool.result_status or "result" not in observed:
        raise ValueError(f"Original {leaf['capability']} operation has status {status}")
    result = observed["result"]
    if "parameters" in record:
        if sent is not None and entry["round"] > 1:
            # Completion may race cancellation. A successful result still needs its original selection.
            previous = benchmark.read_round(directory, snapshot, entry["round"] - 1)
            _agent_receipts.verify_benchmark_successor(state, snapshot, previous)
        _verify_benchmark_result(state, record, result, source)
    return record, result


def _verify_benchmark_result(state, record, result, source):
    folder = state.root / "graph-jobs" / record["operation_id"]
    handle = JobHandle(**result["handle"])
    terminal = {"operation_id": record["operation_id"], "status": "succeeded", "output_sha256": canonical_sha256(result)}
    identity = dispatch_identity(record)
    if any(row.get("authority") == "exploratory" for row in (result, identity["intent"])):
        raise ValueError("Benchmark verification requires official Job authority")
    if "gpu_pool_selection" in identity["intent"]:
        terminal["gpu_release"] = result["gpu_release"]
    if job_tool.is_blackbox(identity["intent"]):
        terminal["authority"] = identity["intent"].get("authority", "official")
        intent = identity["intent"]
        if handle.runner == "local" and not intent.get("executable_sha256"):
            raise ValueError("Official benchmark execution requires a pinned executable")
        if ("confinement_enforced" not in result or result.get("authority") != "official"
                or result.get("attempt_sha256") != canonical_sha256(identity)):
            raise ValueError("Benchmark authority differs from its original host attempt")
        job_tool.verify_blackbox_output(state, identity, result)
    if (decode_record(read_raw(source / "dispatch.json", 1_048_576)) != identity
            or read_raw(folder / "submit-attempt.json", 4096) != job_tool.attempt_bytes(identity)
            or decode_record(read_raw(folder / "terminal.json", 4096)) != terminal
            or ((source / "terminal.json").exists() and decode_record(read_raw(source / "terminal.json", 4096)) != terminal)):
        raise ValueError("Benchmark differs from its original job dispatch and terminal receipt")
    if handle.runner == "local":
        artifacts = get_job_runner("local", directory=folder).fetch_artifacts(handle)
        names = {name for name, _ in artifacts.files}
        cleanup_proof = "gpu-guard.json" if "gpu_pool_selection" in identity["intent"] else "process-cleanup.json"
        if names != result["artifacts"].keys() or (sys.platform == "linux" and cleanup_proof not in names):
            raise ValueError("Local benchmark lacks original artifacts or cleanup")
        for name, data in artifacts.files:
            if result["artifacts"][name]["sha256"] != hashlib.sha256(data).hexdigest():
                raise ValueError("Local benchmark artifact changed after completion")
            if name == "process-cleanup.json":
                cleanup = decode_record(data)
                if cleanup.get("remaining_children") != [] or cleanup.get("model_waited") is not True:
                    raise ValueError("Local benchmark cleanup is incomplete")
    elif decode_record(read_raw(folder / "handle.json", 4096)) != result["handle"]:
        raise ValueError("Benchmark log belongs to a different Kubernetes Job")


def _ended_outcome(error: ToolEnded, sources: dict, path: str) -> LeafOutcome:
    reason = None
    detail = str(error)
    if error.status == "timed_out":
        if error.timeout_source == "intent.timeout_seconds":
            reason = "intent_timeout"
            detail += f" (tool_intent[{path!r}].timeout_seconds)"
        elif error.timeout_source == "deadline":
            reason = "leaf_timeout" if "leaf_timeout" in sources else "wall_timeout"
            if reason in sources:
                detail += f" ({sources[reason]})"
        else:
            reason = "tool_timeout"
    return LeafOutcome(error.status, detail, None, None, None, error=detail, timeout_reason=reason,
                       isolation_warning=error.warning)


def reconcile(state, run, leaf, entry, *, refresh=False, cancel=False):
    try:
        record, result = inspect(state, run, leaf, entry, recover=refresh, cancel=cancel)
        elapsed = _recover_tool_elapsed_seconds(state, record, result, entry)
        return _outcome(record, result, elapsed_seconds=elapsed)
    except _PendingJob as pending:
        return pending.outcome
    except ToolEnded as error:
        return _ended_outcome(error, entry.get("timeout_sources", {}), leaf["path"])
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        return LeafOutcome("unknown", str(error), None, None, None, needs_reconciliation=True)


def _submit_local_gpu(ctx, attempt: str, deadline: float) -> JobHandle | dict:
    """Wait only for the original submit acknowledgement. The guard outlives this CLI."""
    if sys.platform != "linux" or ctx.advance_fd is None:
        raise ValueError("Detached local GPU Jobs require the Linux driver lock")
    parent, child = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with parent, child:
        fd = child.fileno()
        worker = subprocess.Popen(
            [sys.executable, "-m", "ergora.autopilot.attempts.gpu_job_owner", str(ctx.run_dir), attempt, str(deadline),
             str(fd), str(ctx.advance_fd)],
            start_new_session=True, pass_fds=(fd, ctx.advance_fd), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        child.close()
        threading.Thread(target=worker.wait, daemon=True).start()
        parent.settimeout(max(0.01, deadline - time.monotonic()))
        reply = parent.recv(4096)
    if not reply:
        raise RuntimeError("Local GPU owner exited without a submission acknowledgement")
    payload = json.loads(reply)
    if "error" in payload:
        raise RuntimeError(payload["error"])
    return payload if "status" in payload else JobHandle(**payload)


def execute(ctx, ticket: DispatchTicket, stopped):
    deadline = time.monotonic() + ticket.hard_timeout_seconds
    if ctx.clock is None and ticket.window_deadline is not None:
        deadline = min(deadline, ticket.window_deadline)
    record = original(ticket.input_dir, ticket.input_digest)
    binding = record["binding"]
    if record["operation_id"] != ticket.agent_run_id or record["instance"] != ticket.leaf["path"]:
        raise ValueError("Tool dispatch identity differs from its reservation")
    if record["run_id"] != ticket.run_id or record["project"] != ticket.project or record["project_revision"] != ticket.expected_revision:
        raise ValueError("Tool dispatch differs from its original project or run")
    tool = workflow_tools.resolve(binding["capability"])
    diagnostic = record.get("parameters", {}).get("mode") == "diagnostic"
    handle = ctx.state.root / "graph-jobs" / ticket.agent_run_id / "handle.json"

    class _StopJob:
        def _eval(self, *, fresh: bool) -> bool:
            check = getattr(stopped, "fresh", stopped) if fresh else stopped
            if check():
                return True
            # job_tool checks this fence immediately before native submit and again while observing its UID.
            if diagnostic and deadline - time.monotonic() < 180 and not handle.exists():
                write_immutable_record(ticket.input_dir / "missing-evidence.json", {
                    "operation_id": ticket.agent_run_id, "reason": "Less than 180 seconds remain for the diagnostic",
                })
                return True
            return False

        def __call__(self) -> bool:
            return self._eval(fresh=False)

        def fresh(self) -> bool:
            return self._eval(fresh=True)

    stop_job = _StopJob()

    def record_terminal(terminal):
        write_immutable_record(ticket.input_dir / "terminal.json", terminal)
        _require_result(terminal["status"], record, terminal)

    try:
        if "parameters" in record:
            _, run = _store.load_run_state(ctx.state, ticket.run_id)
            verify_open_round(ctx.run_dir, run)
            if record != request(ctx.state, run, ticket.leaf, ticket.agent_run_id):
                raise ValueError("Benchmark launch differs from its confirmed original selection")
        _owner_receipts.require_ticket(ctx.run_dir, ticket)
        remaining = deadline - time.monotonic()
        if stop_job():
            raise ToolEnded("not_dispatched", binding["capability"])
        if remaining < 1:
            raise ToolEnded("timed_out", binding["capability"], "deadline")
        write_atomic_bytes(ticket.input_dir / "dispatch.json", canonical_json_bytes(dispatch_identity(record)), exclusive=True)
        if binding["capability"] in ("job.local", "job.k8s") and binding["intent"].get("detached"):
            _, run = _store.load_run_projection(ctx.state, ticket.run_id)
            def submit(key):
                if "gpu_pool_selection" in binding["intent"]:
                    return _submit_local_gpu(ctx, key, deadline)
                return job_tool.run(ctx.state, dispatch_identity(record), deadline - time.monotonic(), stop_job,
                                    deadline=deadline, operation_key=key)

            op = external_ops.job_submit(
                ctx.state, run_id=ticket.run_id, leaf_path=ticket.leaf["path"], attempt_id=ticket.agent_run_id,
                operation_key=ticket.agent_run_id, request_digest=ticket.input_digest, provider=tool.provider,
                fencing_epoch=run["fencing_epoch"], submit=submit,
            )
            return _pending(op).outcome
        terminal = tool.invoke(ctx.state, dispatch_identity(record), (deadline, deadline - time.monotonic()), stop_job)
        result = tool.finish(ctx.state, terminal, record_terminal)
        return _outcome(record, result)
    except (ToolEnded, InterruptedError) as error:
        if (ticket.input_dir / "missing-evidence.json").exists():
            message = "Benchmark diagnostic not dispatched: less than 180 seconds remain"
            return LeafOutcome("timed_out", message, None, None, None, error=message)
        if isinstance(error, InterruptedError):
            return LeafOutcome("unknown", str(error), None, None, None, needs_reconciliation=True)
        return _ended_outcome(error, ticket.timeout_sources, ticket.leaf["path"])
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        if binding["intent"].get("detached"):
            op = external_ops.operation_for_attempt(ctx.state, ticket.run_id, ticket.agent_run_id)
            if op and op["state"] == external_ops.WAITING:
                return _pending(op).outcome
        return LeafOutcome("unknown", str(error), None, None, None, needs_reconciliation=True)
