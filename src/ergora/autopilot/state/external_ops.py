"""Durable submission, fencing, and resolution of external operations."""

from __future__ import annotations

import json
import math
import re
import shlex
import sqlite3
import subprocess
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any, Literal, TypedDict, Unpack

from ergora.autopilot.policy import trial_custody
from ergora.autopilot.state import _events
from ergora.definitions.agents import MAX_RESULT_BYTES
from ergora.identity import nonblank_text, sha256
from ergora.runtime.jobs import JobHandle, JobObservation
from ergora.storage import blobs
from ergora.storage.assets import canonical_json_bytes, canonical_sha256, decode_record, parse_json
from ergora.storage.state import State, now
from ergora.storage.state import owner_epoch as current_owner

WAITING = "waiting_external"
RUNNING = "running_external"
UNKNOWN = "unknown_resolution_required"
SETTLED = frozenset({"succeeded", "failed", "cancelled", "timed_out"})
AGENT_EXTERNAL_WAIT_KIND = "agent_external_wait"
EXTERNAL_WAIT_RESOLVED = "external_wait_resolved"
INVALID_EXTERNAL_WAIT = "invalid_external_wait"
INLINE_CONTINUATION_BYTES = 32_768
_MAX_HOST_SUMMARY_BYTES = 16 * 1024
_MAX_WAIT_ERROR_CHARS = 500
_PROVIDER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ASCII_UNICODE_ESCAPE_RE = re.compile(r"\\u00([0-7][0-9a-fA-F])")
_WAIT_KEY_COLON_RE = re.compile(r'"external_wait"\s*:')
_WAIT_KEYS = frozenset({"provider", "external_handle", "operation_key", "summary", "resume_hint"})


class ExternalWaitStoppedError(RuntimeError):
    """Raised inside an atomic pause transaction when STOP beat external_wait registration."""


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
    rows = state.read_query(lambda db: db.execute(
        "SELECT * FROM external_operations WHERE run_id=? AND attempt_id=? LIMIT 2", (run_id, attempt_id),
    ).fetchall())
    if len(rows) > 1:
        raise ValueError("Ambiguous external operation for this attempt")
    return _operation(rows[0]) if rows else None


def verified_cleanup_readback(
    state: State,
    db: sqlite3.Connection,
    row: sqlite3.Row | dict[str, Any],
    *,
    pending: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], str | None] | None:
    """Return (contract, observed, summary_ref) iff a RUNNING remote measurement row has authenticated cleanup_confirmed=True."""
    if (
        row["op_id"] != row["operation_key"]
        or row["state"] != RUNNING
        or not row["external_handle"]
        or row["provider"] == "pinned_local_verifier"
    ):
        return None
    raw_doc = row["result_document"]
    if isinstance(raw_doc, str):
        try:
            doc = json.loads(raw_doc)
        except ValueError:
            return None
    elif isinstance(raw_doc, dict):
        doc = raw_doc
    else:
        return None
    if not isinstance(doc, dict) or doc.get("kind") != "measurement_observed":
        return None
    ref = doc.get("measurement_ref")
    if not isinstance(ref, str) or not sha256(ref):
        return None
    run_row = db.execute("SELECT document FROM autopilot_runs WHERE run_id=?", (row["run_id"],)).fetchone()
    if run_row is None or not isinstance(run_row[0], str):
        return None
    try:
        run_doc = json.loads(run_row[0])
    except ValueError:
        return None
    if not isinstance(run_doc, dict):
        return None
    stored_pending = run_doc.get("pending_measurement")
    if not isinstance(stored_pending, dict):
        return None
    if pending is not None and pending != stored_pending:
        return None
    pending = stored_pending
    if (
        pending.get("op_id") != row["op_id"]
        or pending.get("attempt_id") != row["attempt_id"]
        or pending.get("provider") != row["provider"]
        or pending.get("request_sha256") != row["request_digest"]
    ):
        return None
    grant = run_doc.get("revised_contract") or (run_doc.get("admission") or {}).get("measurement_contract")
    if not isinstance(grant, dict) or not grant:
        return None
    contract_ref = pending.get("contract_ref")
    if not isinstance(contract_ref, str) or not sha256(contract_ref):
        return None
    try:
        contract = decode_record(blobs.get_blob(state, contract_ref, db=db))
        if canonical_sha256(contract) != contract_ref:
            return None
        if (
            contract.get("run_id") != row["run_id"]
            or contract.get("op_id") != row["op_id"]
            or contract.get("operation_key") != row["operation_key"]
            or contract.get("request_sha256") != row["request_digest"]
            or contract.get("producer_kind") != "host_collector_verified"
            or contract.get("contract_sha256") != canonical_sha256(grant)
        ):
            return None
        round_num = contract.get("round")
        ordinal = contract.get("ordinal")
        config_sha = contract.get("configuration_sha256")
        if type(round_num) is not int or type(ordinal) is not int or not isinstance(config_sha, str):
            return None
        intent = trial_custody.validate_measure_request(
            {k: contract.get(k) for k in ("candidate_commit", "configuration_ref", "purpose")},
            run_id=row["run_id"],
            round=round_num,
            ordinal=ordinal,
            configuration_sha256=config_sha,
        )
        if intent["operation_key"] != row["operation_key"] or intent["request_sha256"] != row["request_digest"]:
            return None
        observed = decode_record(blobs.get_blob(state, ref, db=db))
        if trial_custody.canonical_receipt_digest(observed) != ref:
            return None
    except (OSError, ValueError, TypeError, KeyError, UnicodeDecodeError, RecursionError, sqlite3.Error):
        return None
    bound = {**contract, "authenticated_receipts": {contract["op_id"]: ref}}
    if (
        observed.get("producer_kind") != "host_collector_verified"
        or observed.get("cleanup_confirmed") is not True
        or not trial_custody.authenticated_measurement(observed, admitted_contract=bound)
    ):
        return None
    summary_ref = doc.get("host_summary_ref")
    if summary_ref is not None:
        if not isinstance(summary_ref, str):
            return None
        try:
            read_host_summary(state, summary_ref, db=db)
        except (OSError, ValueError, sqlite3.Error):
            return None
    return contract, observed, summary_ref


def has_unresolved_submission(state: State, run_id: str, attempt_id: str) -> bool:
    """Fail-closed status check. Never invokes a provider or waits for a lock."""
    db_file = state.root / "ergora.sqlite3"
    if not db_file.exists() and not db_file.is_symlink():
        # Only treat an absent database as empty when no persisted run/state store exists.
        run_dir = state.root / "autopilot" / "runs" / run_id
        return (
            run_dir.exists()
            or run_dir.is_symlink()
            or (state.root / "autopilot").exists()
            or (state.root / "runs").exists()
        )
    try:
        ro = State(state.root, read_only=True)

        def query(db: sqlite3.Connection) -> bool:
            rows = db.execute(
                "SELECT op_id, run_id, attempt_id, operation_key, request_digest, provider, state, external_handle, result_document "
                "FROM external_operations WHERE run_id=? AND attempt_id=? AND state IN (?,?,?) "
                "AND provider != 'pinned_local_verifier'",
                (run_id, attempt_id, WAITING, RUNNING, UNKNOWN),
            ).fetchall()
            return any(verified_cleanup_readback(ro, db, row) is None for row in rows)

        return ro.read_query(query, timeout=0)
    except (OSError, ValueError, sqlite3.Error):
        return True


def measurement_journal(db: sqlite3.Connection, run_id: str) -> dict[str, dict]:
    """All measurement reservations carry deterministic IDs equal to their operation keys."""
    rows = db.execute("SELECT * FROM external_operations WHERE run_id=? AND op_id=operation_key", (run_id,))
    return {row["op_id"]: _operation(row) for row in rows}


class ExternalRequest(TypedDict):
    run_id: str
    leaf_path: str
    attempt_id: str
    operation_key: str
    request_digest: str
    provider: str


def _begin(state, request: ExternalRequest, owner_epoch, fencing_epoch) -> tuple[dict, bool]:
    with state.transaction() as db:
        return begin_external_operation_tx(db, request, owner_epoch, fencing_epoch)


def begin_external_operation_tx(db: sqlite3.Connection, request: ExternalRequest, owner_epoch, fencing_epoch,
                                *, op_id: str | None = None) -> tuple[dict, bool]:
    """Insert an intent in the caller's transaction. Only an inserting owner may dispatch after commit."""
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
    if op_id is not None:
        if op_id != request["operation_key"] or tuple(owner_epoch) != tuple(current_owner()):
            raise ValueError("Mismatched measurement identity or owner")
        _require_unused_attempt(db, request)
        row = db.execute("SELECT owner_epoch,document FROM autopilot_runs WHERE run_id=?", (run_id,)).fetchone()
        document = json.loads(row["document"])
        node = document["node_states"][request["leaf_path"]]
        pending = document["pending_measurement"]
        if (tuple(json.loads(row["owner_epoch"])) != tuple(owner_epoch)
                or node["last_run_id"] != request["attempt_id"] or node["status"] != "dispatched"
                or pending["op_id"] != op_id or pending["request_sha256"] != request["request_digest"]
                or pending["provider"] != request["provider"] or pending["attempt_id"] != request["attempt_id"]):
            raise ValueError("Measurement differs from the original dispatched attempt")
    op_id, stamp = op_id or uuid.uuid4().hex, now()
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
        "UPDATE external_operations SET state=?, external_handle=coalesce(?,external_handle), "
        "result_document=coalesce(?,result_document), "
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


def host_summary_bytes(markdown: str) -> bytes:
    if not isinstance(markdown, str) or len(markdown) > _MAX_HOST_SUMMARY_BYTES or not nonblank_text(markdown):
        raise ValueError("Invalid host_summary_markdown")
    raw = markdown.encode("utf-8")
    if len(raw) > _MAX_HOST_SUMMARY_BYTES:
        raise ValueError("host_summary_markdown exceeds 16 KiB")
    return raw


def read_host_summary(state: State, ref: str, *, db: sqlite3.Connection | None = None) -> bytes:
    if not sha256(ref):
        raise ValueError("Invalid host summary reference")
    return host_summary_bytes(blobs.get_blob(state, ref, db=db).decode("utf-8"))


def record_measurement_readback(state: State, op: dict, observed: dict, *, host_summary_markdown: str | None = None) -> dict:
    """Pin the original terminal observations before running an offline verifier."""
    raw = canonical_json_bytes(observed)
    summary = host_summary_bytes(host_summary_markdown) if host_summary_markdown is not None else None
    with state.transaction() as db:
        current = _read(db, op["op_id"])
        if (current["state"] != RUNNING or current["external_handle"] != op["external_handle"]
                or current["operation_key"] != observed["op_id"] or current["request_digest"] != observed["request_sha256"]):
            raise ValueError("Measurement readback differs from the original job")
        ref = blobs.put_blob(state, raw, "application/json", db=db)
        witness = {"kind": "measurement_observed", "measurement_ref": ref}
        if summary is not None:
            witness["host_summary_ref"] = blobs.put_blob(state, summary, "text/markdown; charset=utf-8", db=db)
        if current.get("result_document") is not None:
            if current["result_document"] != witness:
                raise ValueError("Conflicting terminal measurement")
            return current
        return _change(db, current, RUNNING, result=witness)


def record_measurement_stop(state: State, op: dict, terminal: str) -> None:
    """Keep any original readback when STOP closes a shot without a scientific settlement."""
    with state.transaction() as db:
        current = _read(db, op["op_id"])
        if (op["operation_key"] != op["op_id"] or terminal not in SETTLED
                or not db.execute("SELECT 1 FROM autopilot_events WHERE run_id=? AND event='stop_requested' LIMIT 1",
                                  (op["run_id"],)).fetchone()):
            raise ValueError("Measurement cleanup requires the original STOP")
        if current["state"] == "cancelled" and current["external_handle"] == op["external_handle"]:
            return
        if current != op or op["state"] not in (WAITING, RUNNING):
            raise ValueError("Original measurement changed while confirming STOP")
        result = {"kind": "measurement_cancelled", "cleanup_confirmed": True, "terminal": terminal}
        if op.get("result_document"):
            result["measurement_ref"] = op["result_document"]["measurement_ref"]
            if "host_summary_ref" in op["result_document"]:
                result["host_summary_ref"] = op["result_document"]["host_summary_ref"]
        _change(db, op, "cancelled", result=result)
        _events.insert(db, op["run_id"], "measurement_cancelled", {
            "op_id": op["op_id"], "external_handle": op["external_handle"], **result,
        })


def require_measurement_stop_tx(db: sqlite3.Connection, pending: dict) -> None:
    op = _read(db, pending["op_id"])
    if (op["state"] != "cancelled" or op["attempt_id"] != pending["attempt_id"]
            or op["request_digest"] != pending["request_sha256"] or op["provider"] != pending["provider"]
            or (op.get("result_document") or {}).get("cleanup_confirmed") is not True):
        raise ValueError("Original measurement cleanup is unconfirmed")


def settle_measurement_tx(db: sqlite3.Connection, pending: dict, digest: str, result: dict) -> None:
    """Close the original journal entry in the same commit as the sprint ledger."""
    op = _read(db, pending["op_id"])
    if (op["attempt_id"] != pending["attempt_id"] or op["provider"] != pending["provider"]
            or op["operation_key"] != pending["op_id"] or op["request_digest"] != pending["request_sha256"]):
        raise ValueError("Measurement journal differs from its original request")
    if result.get("measurement_ref") != digest or any(result.get(key) != value for key, value in pending.items()):
        raise ValueError("Conflicting terminal measurement")
    terminal = {"kind": "measurement", **result}
    if op["state"] in SETTLED:
        if op["result_document"] != terminal:
            raise ValueError("Conflicting terminal measurement")
        return
    if op["state"] != RUNNING or not op["external_handle"]:
        raise ValueError("Measurement lacks its original provider handle")
    witness = {"kind": "measurement_observed", "measurement_ref": digest}
    if "host_summary_ref" in result:
        if op["provider"] == "pinned_local_verifier" or not sha256(result["host_summary_ref"]):
            raise ValueError("Invalid host summary reference")
        witness["host_summary_ref"] = result["host_summary_ref"]
    if op["provider"] != "pinned_local_verifier" and op.get("result_document") != witness:
        raise ValueError("Conflicting terminal measurement")
    _change(db, op, "succeeded", result=terminal)


def terminate_measurement_tx(
    db: sqlite3.Connection,
    pending: dict,
    *,
    terminal_state: str,
    digest: str,
    result: dict,
) -> None:
    """Close a measurement whose host capture terminated after explicitly confirmed remote cleanup."""
    if terminal_state not in ("timed_out", "failed", "cancelled"):
        raise ValueError(f"Invalid terminated measurement state: {terminal_state!r}")
    op = _read(db, pending["op_id"])
    if (op["attempt_id"] != pending["attempt_id"] or op["provider"] != pending["provider"]
            or op["operation_key"] != pending["op_id"] or op["request_digest"] != pending["request_sha256"]):
        raise ValueError("Measurement journal differs from its original request")
    if (result.get("measurement_ref") != digest or result.get("cleanup_confirmed") is not True
            or any(result.get(key) != value for key, value in pending.items())):
        raise ValueError("Conflicting or unconfirmed terminated measurement")
    terminal = {"kind": "measurement_terminated", **result}
    if op["state"] in SETTLED:
        if op["state"] != terminal_state or op["result_document"] != terminal:
            raise ValueError("Conflicting terminal measurement")
        return
    if op["state"] != RUNNING or not op["external_handle"] or op["provider"] == "pinned_local_verifier":
        raise ValueError("Terminated measurement lacks a confirmed remote handle")
    witness = {"kind": "measurement_observed", "measurement_ref": digest}
    if "host_summary_ref" in result:
        if not sha256(result["host_summary_ref"]):
            raise ValueError("Invalid host summary reference")
        witness["host_summary_ref"] = result["host_summary_ref"]
    if op.get("result_document") != witness:
        raise ValueError("Conflicting terminal measurement")
    _change(db, op, terminal_state, result=terminal)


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


def _measurement_reconcile_hint(op: dict[str, Any]) -> str:
    run_id_q = shlex.quote(str(op["run_id"]))
    if op.get("provider") == "pinned_local_verifier":
        return (
            "A measurement must be reconciled with its original sprint and verifier. "
            f"Inspect run state with `ergora session next {run_id_q} --json` (inspection only) "
            f"and check the original local attempt {op['attempt_id']!r} and verifier cleanup records "
            "(reconcile before retrying; never auto-resend)."
        )
    return (
        "A measurement must be reconciled with its original sprint and verifier. "
        f"Inspect the external job queue for operation_key {op['operation_key']!r} and inspect run state "
        f"with `ergora session next {run_id_q} --json` (inspection only; reconcile before retrying, never auto-resend)."
    )


def reconcile_external_operation(state: State, op_id: str, runner, *, lookup_attempts=3,
                                 lookup_interval_seconds=0.05) -> dict:
    """Recover by key or by UID. A missing reply never authorizes a new send."""
    with state.connect() as db:
        op = _read(db, op_id)
    if op["op_id"] == op["operation_key"]:
        raise ValueError(_measurement_reconcile_hint(op))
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


def _clean_single_line(value: Any, *, field: str, max_len: int, required: bool = True, reject_control: bool = False) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"Invalid external_wait.{field}: expected string")
    if "\0" in value or (reject_control and any(ord(ch) < 32 or ord(ch) == 127 for ch in value)):
        raise ValueError(f"Invalid external_wait.{field}: control characters are not allowed")
    cleaned = " ".join(value.splitlines()).strip()
    if required and not cleaned:
        raise ValueError(f"Invalid external_wait.{field}: must be nonempty")
    if len(cleaned) > max_len:
        raise ValueError(f"Invalid external_wait.{field}: exceeds {max_len} characters")
    return cleaned


def format_external_wait_error(error: BaseException) -> str:
    """Sanitize lone surrogates and bound external_wait validation errors identically across live and replay paths."""
    safe = str(error).encode("utf-8", errors="backslashreplace").decode("utf-8")
    return safe[:_MAX_WAIT_ERROR_CHARS]


def _looks_like_external_wait(raw: str) -> bool:
    if not raw.lstrip().startswith("{"):
        return False
    if _WAIT_KEY_COLON_RE.search(raw):
        return True
    if "\\u00" not in raw:
        return False
    unescaped = _ASCII_UNICODE_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), raw)
    return bool(_WAIT_KEY_COLON_RE.search(unescaped))


def _parse_wait_response_json(raw: str) -> dict[str, Any] | None:
    looks_like_wait = _looks_like_external_wait(raw)
    try:
        raw_bytes = raw.encode("utf-8")
    except UnicodeEncodeError as error:
        if looks_like_wait:
            raise ValueError("Invalid external_wait handoff: invalid UTF-8 string") from error
        return None
    if len(raw_bytes) > MAX_RESULT_BYTES:
        if looks_like_wait:
            raise ValueError(f"Invalid external_wait handoff: response exceeds {MAX_RESULT_BYTES} bytes")
        return None
    try:
        payload = parse_json(raw, "Agent response", bounded=True, finite=True)
    except (ValueError, RecursionError) as error:
        if looks_like_wait:
            raise ValueError(f"Invalid external_wait JSON: {error}") from error
        return None
    return payload if isinstance(payload, dict) and "external_wait" in payload else None


def _validate_wait_handoff(handoff: Any) -> dict[str, str]:
    if not isinstance(handoff, dict):
        raise ValueError("Invalid external_wait handoff: expected JSON object")
    if extra := sorted(set(handoff) - _WAIT_KEYS):
        raise ValueError(f"Invalid external_wait handoff: unknown key(s) {', '.join(extra)}")
    provider = _clean_single_line(handoff.get("provider"), field="provider", max_len=64, reject_control=True)
    if _PROVIDER_RE.fullmatch(provider) is None:
        raise ValueError("Invalid external_wait.provider: expected slug [A-Za-z0-9][A-Za-z0-9._-]{0,63}")
    handle = _clean_single_line(handoff.get("external_handle"), field="external_handle", max_len=256, reject_control=True)
    if handle.startswith(("{", "[", '"')) or handle == "null":
        raise ValueError("Invalid external_wait.external_handle: expected plain job identifier string")
    raw_op_key = handoff.get("operation_key")
    op_key = _clean_single_line(
        canonical_sha256([provider, handle]) if raw_op_key is None else raw_op_key,
        field="operation_key", max_len=128, reject_control=True,
    )
    summary = _clean_single_line(handoff.get("summary"), field="summary", max_len=2000)
    # The full response already has a byte bound. Preserve structured multiline continuation material.
    resume_hint = handoff.get("resume_hint", "")
    if not isinstance(resume_hint, str) or "\0" in resume_hint:
        raise ValueError("Invalid external_wait.resume_hint: expected text")
    cleaned = {
        "provider": provider,
        "external_handle": handle,
        "operation_key": op_key,
        "summary": summary,
        **({"resume_hint": resume_hint} if resume_hint else {}),
    }
    try:
        json.dumps(cleaned, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError as error:
        raise ValueError("Invalid external_wait handoff: invalid UTF-8 string") from error
    return cleaned


def extract_agent_external_wait(document: dict[str, Any] | None) -> dict[str, str] | None:
    """Parse and strictly validate an optional external_wait handoff inside artifacts.response JSON."""
    if not isinstance(document, dict):
        return None
    artifacts = document.get("artifacts")
    raw = artifacts.get("response") if isinstance(artifacts, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return None
    payload = _parse_wait_response_json(raw)
    if payload is not None and "measure_request" in payload:
        raise ValueError("An external_wait cannot also request a new measurement")
    return _validate_wait_handoff(payload["external_wait"]) if payload is not None else None


def compact_wait_handoff(state: State, handoff: dict[str, str]) -> dict[str, str]:
    """Keep the full handoff digest while bounding what enters the run and event documents."""
    raw = handoff.get("resume_hint", "").encode("utf-8")
    if len(raw) <= INLINE_CONTINUATION_BYTES:
        return handoff
    compact = dict(handoff)
    del compact["resume_hint"]
    compact["resume_hint_ref"] = blobs.put_blob(state, raw, "text/plain")
    return compact


def original_resume_hint(state: State, document: dict) -> dict[str, str]:
    """Reopen a stored hint for identity checks and authorized Task MCP delivery."""
    if "resume_hint_ref" in document:
        ref = document["resume_hint_ref"]
        if "resume_hint" in document or not sha256(ref):
            raise ValueError("Invalid external_wait resume reference")
        hint = blobs.get_blob(state, ref).decode("utf-8")
    elif "resume_hint" in document:
        hint = document["resume_hint"]
    else:
        return {}
    if not isinstance(hint, str) or not hint or "\0" in hint:
        raise ValueError("Invalid external_wait resume hint")
    return {"resume_hint": hint}


def _require_unused_attempt(db: sqlite3.Connection, request: ExternalRequest) -> None:
    if db.execute("SELECT 1 FROM external_operations WHERE run_id=? AND attempt_id=? LIMIT 1",
                  (request["run_id"], request["attempt_id"])).fetchone():
        raise ValueError("This writer attempt already has an external operation")


def verify_agent_external_wait_rejection(
    document: dict[str, Any], *, allow_external_wait: bool,
) -> tuple[str, dict[str, str]]:
    """Reproduce an invalid_external_wait host-validation rejection from a persisted result document."""
    if not allow_external_wait:
        raise ValueError("Missing workspace external_wait authorization")
    try:
        extract_agent_external_wait(document)
    except ValueError as error:
        msg = format_external_wait_error(error)
        return msg, {"error": msg}
    raise ValueError("Valid external_wait contradicts recorded failure")


def is_agent_external_wait(op: dict[str, Any] | None) -> bool:
    return (
        isinstance(op, dict)
        and isinstance(op.get("result_document"), dict)
        and op["result_document"].get("kind") == AGENT_EXTERNAL_WAIT_KIND
    )


@dataclass(frozen=True)
class AgentWaitRegistration:
    op_id: str
    request: ExternalRequest
    external_handle: str
    fencing_epoch: int
    result_document: dict[str, Any]


def upsert_agent_external_wait_tx(
    db: sqlite3.Connection,
    registration: AgentWaitRegistration,
) -> dict[str, Any]:
    """Atomically register an agent external_wait row in running_external inside the caller's transaction."""
    request = registration.request
    run_id = request["run_id"]
    if db.execute(
        "SELECT 1 FROM autopilot_events WHERE run_id=? AND event='stop_requested' LIMIT 1",
        (run_id,),
    ).fetchone():
        raise ExternalWaitStoppedError("External wait registration blocked by STOP")
    existing = db.execute(
        "SELECT * FROM external_operations WHERE operation_key=?",
        (request["operation_key"],),
    ).fetchone()
    if existing:
        if existing["request_digest"] != request["request_digest"]:
            raise ValueError("External operation key has a different request digest")
        if (existing["run_id"], existing["leaf_path"], existing["attempt_id"], existing["provider"]) != (
            run_id, request["leaf_path"], request["attempt_id"], request["provider"],
        ):
            raise ValueError("External operation key belongs to a different attempt")
        return _operation(existing)
    _require_unused_attempt(db, request)
    stamp = now()
    encoded_handle = _encode_handle(registration.external_handle, request["provider"])
    encoded_result = canonical_json_bytes(registration.result_document).decode()
    db.execute(
        "INSERT INTO external_operations(op_id,run_id,leaf_path,attempt_id,operation_key,request_digest,"
        "provider,external_handle,state,result_document,owner_epoch,fencing_epoch,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            registration.op_id, run_id, request["leaf_path"], request["attempt_id"], request["operation_key"],
            request["request_digest"], request["provider"], encoded_handle, RUNNING, encoded_result,
            json.dumps(current_owner()), registration.fencing_epoch, stamp, stamp,
        ),
    )
    return _read(db, registration.op_id)


def operation_state_key(state: State, run_id: str, attempt_id: str) -> tuple[str, int] | None:
    op = operation_for_attempt(state, run_id, attempt_id)
    return (op["state"], op["fencing_epoch"]) if op is not None else None


def completed_wait_attempts(
    state: State, run_id: str, path: str, round_num: int, *, before_attempt: str | None = None,
) -> list[str]:
    """Verify the wait history available when the specified original writer was dispatched."""
    def history(db):
        cutoff = None
        if before_attempt is not None:
            dispatch = db.execute(
                "SELECT seq FROM autopilot_events WHERE run_id=? AND event='leaf_dispatched' "
                "AND json_extract(document,'$.details.node')=? AND json_extract(document,'$.details.round')=? "
                "AND json_extract(document,'$.details.agent_run_id')=?", (run_id, path, round_num, before_attempt),
            ).fetchall()
            if len(dispatch) != 1:
                raise ValueError("Missing original writer dispatch for resolved wait history")
            cutoff = dispatch[0][0]
        pauses = db.execute(
            "SELECT document FROM autopilot_events WHERE run_id=? AND event='external_wait_recorded' "
            "AND json_extract(document,'$.details.node')=? AND json_extract(document,'$.details.round')=? "
            "AND (? IS NULL OR seq < ?) ORDER BY seq", (run_id, path, round_num, cutoff, cutoff),
        ).fetchall()
        resolved = db.execute(
            "SELECT op.attempt_id, op.op_id, op.provider, op.external_handle, op.result_document, ev.document "
            "FROM external_operations op "
            "LEFT JOIN autopilot_events ev ON ev.run_id=op.run_id AND ev.event='external_operation_resolved' "
            "AND json_extract(ev.document, '$.details.op_id')=op.op_id "
            "AND json_extract(ev.document, '$.details.action')='complete' "
            "AND json_extract(ev.document, '$.details.state')='succeeded' "
            "WHERE op.run_id=? AND op.leaf_path=? AND op.state='succeeded' "
            "AND json_extract(op.result_document, '$.kind')=? AND json_extract(op.result_document, '$.round')=? "
            "AND (? IS NULL OR ev.seq < ?) ORDER BY ev.seq", (run_id, path, AGENT_EXTERNAL_WAIT_KIND, round_num, cutoff, cutoff),
        ).fetchall()
        return pauses, resolved

    pauses, resolved = state.read_query(history)
    if len(pauses) != len(resolved):
        raise ValueError("Incomplete external wait history for the suspended round")
    attempts = []
    for (pause,), row in zip(pauses, resolved, strict=True):
        attempt, op_id, provider, handle, result, event = row
        original = json.loads(pause)["details"]
        handoff = {key: original[key] for key in _WAIT_KEYS if key in original}
        handoff.update(original_resume_hint(state, original))
        doc = json.loads(result)
        resolution = json.loads(event)["details"] if event else {}
        note = resolution.get("note")
        if (attempt in attempts or original.get("agent_run_id") != attempt or original.get("op_id") != op_id
                or original.get("provider") != provider or original.get("external_handle") != handle
                or canonical_sha256(handoff) != doc.get("handoff_sha256")
                or any(original.get(key) != doc.get(key) for key in ("summary", "resume_hint", "resume_hint_ref"))
                or (not resolution.get("_truncated") and doc.get("resolved_note") != (note if note and note.strip() else None))
                or resolution.get("result_sha256") != canonical_sha256(doc)):
            raise ValueError("Wait resolution differs from its original operator event")
        attempts.append(attempt)
    return attempts


def has_completed_resolution_event(state: State, run_id: str, op_id: str) -> bool:
    """Confirm a durable external_operation_resolved(complete/succeeded) audit event exists for op_id."""
    row = state.read_query(
        lambda db: db.execute(
            "SELECT 1 FROM autopilot_events WHERE run_id=? AND event='external_operation_resolved' "
            "AND json_extract(document,'$.details.op_id')=? AND json_extract(document,'$.details.action')='complete' "
            "AND json_extract(document,'$.details.state')='succeeded' LIMIT 1",
            (run_id, op_id),
        ).fetchone()
    )
    return row is not None


def resolve_external_operation(state: State, op_id: str, *, action: Literal["attach", "confirm_absent", "abandon", "complete"],
                               handle: str | None = None, note: str | None = None) -> dict:
    statuses = {"attach": RUNNING, "confirm_absent": "confirmed_absent", "abandon": "abandoned", "complete": "succeeded"}
    if action not in statuses or (action != "attach" and handle is not None):
        raise ValueError("Expected attach with a handle, confirm_absent, abandon or complete")
    with state.transaction() as db:
        op = _read(db, op_id)
        if op["op_id"] == op["operation_key"]:
            raise ValueError(_measurement_reconcile_hint(op))
        agent_wait = is_agent_external_wait(op)
        if action == "complete":
            if not agent_wait:
                raise ValueError(f"Cannot complete external operation {op_id}: only agent external waits support --complete")
            if op["state"] != RUNNING:
                raise ValueError(f"Cannot complete external operation {op_id} in state {op['state']}")
            if db.execute(
                "SELECT 1 FROM autopilot_events WHERE run_id=? AND event='stop_requested' LIMIT 1",
                (op["run_id"],),
            ).fetchone():
                raise ValueError(f"Cannot complete external operation {op_id}: Autopilot run {op['run_id']} has been stopped")
            result = {**op["result_document"], "resolved_at": now()}
            if note is not None:
                if not isinstance(note, str) or "\0" in note:
                    raise ValueError("Invalid external wait resolution text")
                raw = note.encode("utf-8")
                if len(raw) > INLINE_CONTINUATION_BYTES:
                    # Store the complete resolution outside bounded events and the run document.
                    result["resolved_note_ref"] = blobs.put_blob(state, raw, "text/plain", db=db)
                    note = None
                elif note.strip():
                    result["resolved_note"] = note
            updated = _change(db, op, statuses[action], result=result)
        else:
            if op["state"] != UNKNOWN and not (action == "abandon" and op["state"] in (WAITING, RUNNING)):
                raise ValueError(f"Cannot {action} external operation {op_id} in state {op['state']}")
            raw = _attachment(db, op, handle) if action == "attach" else None
            updated = _change(db, op, statuses[action], handle=raw)
        cleanup = (
            "operator_managed" if agent_wait else ("pending" if updated["external_handle"] else "unconfirmed")
        )
        _events.insert(db, op["run_id"], "external_operation_resolved", {
            "op_id": op_id, "action": action, "previous_state": op["state"], "state": updated["state"],
            "external_handle": updated["external_handle"], "note": note,
            **({"result_sha256": canonical_sha256(updated["result_document"])} if action == "complete" else {}),
            **({"cleanup": cleanup} if action == "abandon" else {}),
        })
        return updated
