"""Durable submission and recovery of provider-owned Jobs."""

from __future__ import annotations

import json
import math
import re
import subprocess
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict
from typing import Literal, TypedDict, Unpack

from ergora.autopilot import _events
from ergora.runtime.jobs import JobHandle, JobObservation
from ergora.storage.assets import canonical_json_bytes
from ergora.storage.state import State, now
from ergora.storage.state import owner_epoch as current_owner

WAITING = "waiting_external"
RUNNING = "running_external"
UNKNOWN = "unknown_resolution_required"
SETTLED = frozenset({"succeeded", "failed", "cancelled", "timed_out"})


def _operation(row) -> dict:
    op = dict(row)
    if op["result_document"] is not None:
        op["result_document"] = json.loads(op["result_document"])
    op["owner_epoch"] = tuple(json.loads(op["owner_epoch"]))
    return op


def _read(db, op_id: str) -> dict:
    row = db.execute("SELECT * FROM external_operations WHERE op_id=?", (op_id,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown external operation {op_id}")
    return _operation(row)


def operation_for_attempt(state: State, run_id: str, attempt_id: str) -> dict | None:
    with state.connect() as db:
        rows = db.execute("SELECT * FROM external_operations WHERE run_id=? AND attempt_id=? LIMIT 2",
                          (run_id, attempt_id)).fetchall()
    if len(rows) > 1:
        raise ValueError("Ambiguous external operation for this attempt")
    return _operation(rows[0]) if rows else None


class ExternalRequest(TypedDict):
    run_id: str
    leaf_path: str
    attempt_id: str
    operation_key: str
    request_digest: str
    provider: str


def _begin(state, request: ExternalRequest, owner_epoch, fencing_epoch) -> tuple[dict, bool]:
    run_id = request["run_id"]
    identity = (run_id, request["leaf_path"], request["attempt_id"], request["operation_key"],
                request["request_digest"], request["provider"])
    if not all(isinstance(value, str) and value.strip() for value in identity):
        raise ValueError("External operation identity and digest must be nonempty")
    if (not isinstance(owner_epoch, tuple | list) or len(owner_epoch) != 3
            or not all(type(n) is int and n > 0 for n in owner_epoch[:2])
            or not isinstance(owner_epoch[2], str) or not owner_epoch[2]):
        raise ValueError("Invalid external operation owner epoch")
    if type(fencing_epoch) is not int or fencing_epoch < 1:
        raise ValueError("Invalid external operation fencing epoch")
    with state.transaction() as db:
        existing = db.execute("SELECT * FROM external_operations WHERE operation_key=?", (request["operation_key"],)).fetchone()
        if existing:
            if existing["request_digest"] != request["request_digest"]:
                raise ValueError("External operation key has a different request digest")
            if (existing["run_id"], existing["leaf_path"], existing["attempt_id"], existing["provider"]) != (
                    run_id, request["leaf_path"], request["attempt_id"], request["provider"]):
                raise ValueError("External operation key belongs to a different attempt")
            return _operation(existing), False
        run = db.execute("SELECT fencing_epoch, status FROM autopilot_runs WHERE run_id=?", (run_id,)).fetchone()
        if not run or run["fencing_epoch"] != fencing_epoch or run["status"] != "running":
            raise ValueError("Unknown, inactive or stale Autopilot run for external submission")
        if db.execute("SELECT 1 FROM autopilot_events WHERE run_id=? AND event='stop_requested' LIMIT 1",
                      (run_id,)).fetchone():
            raise ValueError("External submission blocked by STOP")
        op_id, stamp = uuid.uuid4().hex, now()
        db.execute("INSERT INTO external_operations(op_id,run_id,leaf_path,attempt_id,operation_key,request_digest,"
                   "provider,state,owner_epoch,fencing_epoch,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                   (op_id, *identity, WAITING, json.dumps(owner_epoch), fencing_epoch, stamp, stamp))
        return _read(db, op_id), True


def begin_external_operation(state: State, *, owner_epoch, fencing_epoch, **request: Unpack[ExternalRequest]) -> dict:
    """Commit the send intent. Only the inserting caller may send."""
    op, _ = _begin(state, request, owner_epoch, fencing_epoch)
    return op


def _encode_handle(handle, provider: str) -> str:
    if isinstance(handle, str):
        handle = handle.strip()
        if not handle or len(handle) > 4096 or "\0" in handle:
            raise ValueError("Expected a nonempty external handle of at most 4096 characters")
        if handle.startswith(("{", "[", '"')) or handle == "null":
            try:
                handle = json.loads(handle)
            except (ValueError, RecursionError) as error:
                raise ValueError("Invalid external handle JSON") from error
        if isinstance(handle, str) and handle.strip() and "\0" not in handle and not handle.startswith("{"):
            return handle.strip()
    if isinstance(handle, dict):
        try:
            handle = JobHandle(**handle)
        except TypeError as error:
            raise ValueError("Invalid Job handle JSON") from error
    if (not isinstance(handle, JobHandle) or handle.runner != provider
            or not all(isinstance(v, str) and v.strip() for v in (handle.run_id, handle.job_id, handle.uid))):
        raise ValueError("Invalid external handle or provider")
    return canonical_json_bytes(asdict(handle)).decode()


def job_handle(op: dict) -> JobHandle | str:
    raw = op["external_handle"]
    return JobHandle(**json.loads(raw)) if raw.startswith("{") else raw


def _change(db, op, status, *, handle=None, result=None) -> dict:
    """Fence late provider replies, including replies racing operator intervention."""
    raw = canonical_json_bytes(result).decode() if result is not None else None
    updated = db.execute(
        "UPDATE external_operations SET state=?, external_handle=coalesce(?,external_handle), result_document=?, "
        "updated_at=?, owner_epoch=?, fencing_epoch=fencing_epoch+1 WHERE op_id=? AND state=? AND fencing_epoch=?",
        (status, handle, raw, now(), json.dumps(current_owner()), op["op_id"], op["state"], op["fencing_epoch"]),
    )
    if not updated.rowcount:
        raise ValueError("Stale external operation fencing epoch")
    return _read(db, op["op_id"])


def bind_external_handle(state: State, op_id: str, *, external_handle, fencing_epoch: int) -> dict:
    with state.transaction() as db:
        op = _read(db, op_id)
        if type(fencing_epoch) is not int or op["fencing_epoch"] != fencing_epoch:
            raise ValueError("Stale external operation fencing epoch")
        if op["state"] != WAITING or op["external_handle"] is not None:
            raise ValueError(f"Cannot bind operation in state {op['state']}")
        return _change(db, op, RUNNING, handle=_encode_handle(external_handle, op["provider"]))


def job_submit(state: State, *, fencing_epoch, submit: Callable[[str], JobHandle | dict],
               **request: Unpack[ExternalRequest]) -> dict:
    """Call the admitted host submitter at most once, with no open database transaction."""
    op, inserted = _begin(state, request, current_owner(), fencing_epoch)
    if not inserted:
        return op
    handle = submit(request["operation_key"])
    if isinstance(handle, dict) and handle.get("status") == "not_dispatched":
        status = "timed_out" if handle.get("timeout_source") else "cancelled"
        with state.transaction() as db:
            return _change(db, op, status, result={"state": status, "reason": "not_dispatched"})
    try:
        return bind_external_handle(state, op["op_id"], external_handle=handle, fencing_epoch=fencing_epoch)
    except ValueError:
        # An explicit abandonment can race a live send. Keep the late UID for cleanup only.
        with state.transaction() as db:
            latest = _read(db, op["op_id"])
            if latest["state"] != "abandoned" or latest["external_handle"] is not None:
                raise
            return _change(db, latest, "abandoned", handle=_encode_handle(handle, latest["provider"]))


def _lookup(op, runner, attempts, interval):
    if type(attempts) is not int or attempts < 1 or not math.isfinite(interval) or interval < 0:
        raise ValueError("Expected a positive lookup count and finite nonnegative interval")
    lookup = getattr(runner, "lookup", None)
    if not callable(lookup):
        return None
    for index in range(attempts):
        if index:
            time.sleep(interval)
        try:
            found = lookup(op["operation_key"])
            if found is not None:
                return _encode_handle(found, op["provider"])
        except NotImplementedError:
            break
        except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired, KeyError, TypeError):
            continue
    return None


def reconcile_external_operation(state: State, op_id: str, runner, *, lookup_attempts=3,
                                 lookup_interval_seconds=0.05) -> dict:
    """Recover by key or by UID. A missing reply never authorizes a new send."""
    with state.connect() as db:
        op = _read(db, op_id)
    if op["state"] == WAITING:
        handle = _lookup(op, runner, lookup_attempts, lookup_interval_seconds)
        with state.transaction() as db:
            op = _change(db, op, RUNNING if handle else UNKNOWN, handle=handle)
    if op["state"] != RUNNING:
        return op
    original = job_handle(op)
    observed = runner.observe(original)
    result = asdict(observed) if isinstance(observed, JobObservation) else observed
    if result["state"] in ("missing", "unknown"):
        uid = original.uid if isinstance(original, JobHandle) else original
        reason = result.get("reason") or "No terminal receipt"
        raise ValueError(f"Job {uid} is {result['state']}. Cleanup unconfirmed. {reason}")
    if result["state"] not in SETTLED:
        return op
    with state.transaction() as db:
        return _change(db, op, result["state"], result=result)


def _attachment(db, op, handle):
    raw = _encode_handle(handle, op["provider"])
    binding = db.execute(
        "SELECT json_extract(document, '$.admission.tool_bindings') FROM autopilot_runs WHERE run_id=?",
        (op["run_id"],),
    ).fetchone()[0]
    intent = (json.loads(binding) if binding else {}).get(op["leaf_path"], {}).get("intent", {})
    if not intent.get("detached"):
        return raw
    # A UID alone uses the frozen provider scope. A full handle must match that same scope.
    candidate = job_handle({"external_handle": raw})
    scope = (intent.get("namespace", ""), intent.get("context", ""))
    if isinstance(candidate, str):
        selector = "batch.kubernetes.io/controller-uid" if op["provider"] == "k8s" else ""
        candidate = JobHandle(op["provider"], op["attempt_id"], "job", candidate, *scope, selector)
    if (candidate.run_id != op["attempt_id"] or candidate.job_id != "job"
            or (candidate.namespace, candidate.context) != scope
            or not re.fullmatch(r"[A-Za-z0-9-]{1,63}", candidate.uid)
            or (op["provider"] == "k8s" and candidate.controller_label not in
                ("batch.kubernetes.io/controller-uid", "controller-uid"))):
        raise ValueError("Job handle differs from the original attempt or provider scope")
    return _encode_handle(candidate, op["provider"])


def resolve_external_operation(state: State, op_id: str, *, action: Literal["attach", "confirm_absent", "abandon"],
                               handle: str | None = None, note: str | None = None) -> dict:
    statuses = {"attach": RUNNING, "confirm_absent": "confirmed_absent", "abandon": "abandoned"}
    if action not in statuses or (action != "attach" and handle is not None):
        raise ValueError("Expected attach with a handle, confirm_absent or abandon")
    with state.transaction() as db:
        op = _read(db, op_id)
        if op["state"] != UNKNOWN and not (action == "abandon" and op["state"] in (WAITING, RUNNING)):
            raise ValueError(f"Cannot {action} external operation {op_id} in state {op['state']}")
        raw = _attachment(db, op, handle) if action == "attach" else None
        updated = _change(db, op, statuses[action], handle=raw)
        _events.insert(db, op["run_id"], "external_operation_resolved", {
            "op_id": op_id, "action": action, "previous_state": op["state"], "state": updated["state"],
            "external_handle": updated["external_handle"], "note": note,
            **({"cleanup": "pending" if updated["external_handle"] else "unconfirmed"} if action == "abandon" else {}),
        })
        return updated
