"""Ordered, bounded progress events committed to the run database."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any, TypedDict

from ergora.autopilot.policy._types import (
    DEFAULT_EVENT_READ_LIMIT,
    MAX_EVENT_LINE_BYTES,
    MAX_EVENT_READ_LIMIT,
    AutopilotNotFoundError,
    EventCallback,
)
from ergora.autopilot.state import _records
from ergora.graph import kernel
from ergora.review import tiering
from ergora.storage.assets import canonical_json_bytes
from ergora.storage.state import now

_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_ANSI_ESC_RE = re.compile(r"\x1b[@-Z\\-_]")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _truncate_strings_recursively(value: Any, max_chars: int) -> Any:
    if isinstance(value, str):
        return value if len(value) <= max_chars else value[:max_chars] + "..."
    if isinstance(value, dict):
        return {str(k): _truncate_strings_recursively(v, max_chars) for k, v in value.items()}
    if isinstance(value, list):
        return [_truncate_strings_recursively(item, max_chars) for item in value[:64]]
    return value


def _encode_bounded_event(entry: dict[str, Any]) -> tuple[dict[str, Any], bytes]:
    line = canonical_json_bytes(entry)
    if len(line) <= MAX_EVENT_LINE_BYTES:
        return entry, line
    original_bytes = len(line)
    for limit in (4096, 512, 128):
        shrunk_details = _truncate_strings_recursively(entry.get("details"), limit)
        if isinstance(shrunk_details, dict):
            shrunk_details = {**shrunk_details, "_truncated": True, "_original_bytes": original_bytes}
        candidate = {**entry, "details": shrunk_details}
        encoded = canonical_json_bytes(candidate)
        if len(encoded) <= MAX_EVENT_LINE_BYTES:
            return candidate, encoded
    minimal = {
        **entry,
        "details": {"_truncated": True, "_original_bytes": original_bytes},
    }
    return minimal, canonical_json_bytes(minimal)


def leaf_resource_meter(run: dict, path: str) -> dict[str, int | None]:
    node = run["node_states"][path]
    size = node.get("prompt_bytes")
    budget = run.get("admission", {}).get("prompt_budgets", {}).get(path, {})
    limit = budget.get("effective_limit_bytes", run["config"]["budget"]["max_prompt_bytes"])
    elapsed = node.get("elapsed_seconds")
    return kernel.resource_meter(elapsed, size, limit, node["completed_round"])


def _latest(db: sqlite3.Connection, run_id: str) -> int:
    return db.execute("SELECT coalesce(max(seq),0) FROM autopilot_events WHERE run_id=?", (run_id,)).fetchone()[0]


def generation(directory: Path) -> str:
    """Hash the ordered journal in one SQLite snapshot, including in-place edits."""
    def digest(db: sqlite3.Connection) -> str:
        checksum = hashlib.sha256()
        for seq, document in db.execute("SELECT seq, document FROM autopilot_events WHERE run_id=? ORDER BY seq", (directory.name,)):
            checksum.update(canonical_json_bytes([seq, json.loads(document)]))
        return checksum.hexdigest()

    return _records.database(directory).read_query(digest)


def insert(db: sqlite3.Connection, run_id: str, event: str, details: dict, **extra) -> dict:
    entry, encoded = _encode_bounded_event({
        "seq": _latest(db, run_id) + 1, "timestamp": now(), "run_id": run_id,
        "event": event, "details": details, **extra,
    })
    if len(encoded) > MAX_EVENT_LINE_BYTES:
        raise ValueError("Autopilot event exceeds its byte limit")
    db.execute("INSERT INTO autopilot_events VALUES (?, ?, ?, ?, ?)",
               (run_id, entry["seq"], event, entry["timestamp"], encoded.decode()))
    return entry


def notify(callback: EventCallback | None, *events: dict) -> None:
    if callback is not None:
        for event in events:
            with suppress(Exception):
                callback(event)


def append_event(run_dir: Path, event_type: str, details: dict[str, Any], *, on_event: EventCallback | None = None) -> dict[str, Any]:
    return _append(run_dir, event_type, details, on_event)


def _append(run_dir: Path, event_type: str, details: dict, on_event: EventCallback | None, **extra) -> dict:
    key, args = "", ()
    if "retry_id" in extra:
        key, args = "event=? AND json_extract(document,'$.retry_id')=?", (event_type, extra["retry_id"])
    elif event_type == "leaf_completed" and details.get("agent_run_id"):
        key = "event=? AND json_extract(document,'$.details.agent_run_id')=?"
        args = (event_type, details["agent_run_id"])
    with _records.database(run_dir, write=True).transaction() as db:
        if key:
            row = db.execute(f"SELECT document FROM autopilot_events WHERE run_id=? AND {key} LIMIT 1",
                             (run_dir.name, *args)).fetchone()
            if row:
                return json.loads(row[0])
        entry = insert(db, run_dir.name, event_type, details, **extra)
    notify(on_event, entry)
    return entry


def append_retry_event(run_dir: Path, details: dict, *, retry_id: str, on_event: EventCallback | None = None) -> dict:
    return _append(run_dir, "failed_leaves_retried", details, on_event, retry_id=retry_id)


def first_event(directory: Path) -> dict[str, Any] | None:
    row = _records.database(directory).read_query(lambda db: db.execute(
        "SELECT document FROM autopilot_events WHERE run_id=? ORDER BY seq ASC LIMIT 1", (directory.name,),
    ).fetchone())
    return json.loads(row[0]) if row else None


def _iter_events(directory: Path, *, expected_epoch: int | None = None) -> Iterator[dict[str, Any]]:
    """Pin the append-only sequence and optional run epoch in the same read transaction."""
    state = _records.database(directory)
    page_size = 256
    after_seq = 0
    snapshot_seq: int | None = None

    def page(db: sqlite3.Connection) -> tuple[int, list[sqlite3.Row]]:
        db.execute("BEGIN")
        if snapshot_seq is None and expected_epoch is not None:
            row = db.execute("SELECT fencing_epoch FROM autopilot_runs WHERE run_id=?", (directory.name,)).fetchone()
            if row is None or row[0] != expected_epoch:
                raise _records.StaleEpochError()
        end = _latest(db, directory.name) if snapshot_seq is None else snapshot_seq
        rows = db.execute(
            "SELECT seq, document FROM autopilot_events WHERE run_id=? AND seq>? AND seq<=? ORDER BY seq ASC LIMIT ?",
            (directory.name, after_seq, end, page_size),
        ).fetchall()
        return end, rows

    while snapshot_seq is None or after_seq < snapshot_seq:
        snapshot_seq, rows = state.read_query(page)
        if not rows:
            if snapshot_seq > after_seq:
                raise ValueError("Event stream truncated before snapshot_seq")
            return
        after_seq = rows[-1][0]
        for _, document in rows:
            yield json.loads(document)


def settled_leaf_times(directory: Path) -> dict[tuple[str, str], int]:
    times = {}
    for event in _iter_events(directory):
        if event.get("run_id", directory.name) != directory.name or event["event"] not in (
            "leaf_completed", "leaf_failed", "external_wait_recorded",
        ):
            continue
        details = event.get("details")
        if not isinstance(details, dict):
            continue
        node, attempt, elapsed = (details.get(key) for key in ("node", "agent_run_id", "elapsed_seconds"))
        if (isinstance(node, str) and isinstance(attempt, str) and attempt
                and isinstance(elapsed, int | float) and not isinstance(elapsed, bool) and elapsed >= 0):
            try:
                times[node, attempt] = round(elapsed * 1000)
            except OverflowError:
                continue
    return times


def _validate_read_bounds(after_seq: int, limit: int) -> None:
    if type(after_seq) is not int or after_seq < 0:
        raise ValueError("after_seq must be a non-negative integer")
    if type(limit) is not int or not (1 <= limit <= MAX_EVENT_READ_LIMIT):
        raise ValueError(f"limit must be an integer between 1 and {MAX_EVENT_READ_LIMIT}")


def _page_header(db: sqlite3.Connection, run_dir: Path, after_seq: int, limit: int) -> dict[str, Any]:
    db.execute("BEGIN")
    latest = _latest(db, run_dir.name)
    if not latest and not db.execute("SELECT 1 FROM autopilot_runs WHERE run_id=?", (run_dir.name,)).fetchone():
        raise AutopilotNotFoundError(f"Unknown Autopilot run: {run_dir.name}")
    return {"schema_version": 1, "run_id": run_dir.name, "after_seq": after_seq,
            "limit": limit, "latest_seq": latest}


def read_run_events(
    run_dir: Path,
    after_seq: int = 0,
    limit: int = DEFAULT_EVENT_READ_LIMIT,
) -> dict[str, Any]:
    _validate_read_bounds(after_seq, limit)

    def _query(db: sqlite3.Connection) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        page = _page_header(db, run_dir, after_seq, limit)
        latest: int = page["latest_seq"]
        if after_seq:
            rows = db.execute("SELECT document FROM autopilot_events WHERE run_id=? AND seq>? ORDER BY seq LIMIT ?",
                              (run_dir.name, min(after_seq, latest), limit))
        else:
            rows = db.execute("SELECT document FROM autopilot_events WHERE run_id=? ORDER BY seq DESC LIMIT ?",
                              (run_dir.name, limit))
        return page, [json.loads(row[0]) for row in rows]

    page, events = _records.database(run_dir).read_query(_query)
    if not after_seq:
        events.reverse()
    last = events[-1]["seq"] if events else after_seq
    latest = page["latest_seq"]
    return {**page, "last_seq": last, "total_events": latest,
            "truncated": not after_seq and latest > limit, "has_more": bool(after_seq and last < latest),
            "events": events}


class EventRangeBounds(TypedDict, total=False):
    after_seq: int
    before_seq: int | None
    snapshot_seq: int | None
    limit: int


def _validate_range_bounds(after_seq: int, before_seq: int | None, snapshot_seq: int | None, limit: int) -> None:
    _validate_read_bounds(after_seq, limit)
    if before_seq is not None and (type(before_seq) is not int or before_seq <= after_seq):
        raise ValueError("before_seq must be an integer greater than after_seq")
    if snapshot_seq is not None and (type(snapshot_seq) is not int or snapshot_seq < after_seq):
        raise ValueError("snapshot_seq must be an integer at least as large as after_seq")


def read_run_events_range(
    run_dir: Path, *, after_seq: int = 0, before_seq: int | None = None,
    snapshot_seq: int | None = None, limit: int = DEFAULT_EVENT_READ_LIMIT,
) -> dict[str, Any]:
    """Read in ascending order between exclusive cursors, through the inclusive snapshot."""
    _validate_range_bounds(after_seq, before_seq, snapshot_seq, limit)

    def _query(db: sqlite3.Connection) -> tuple[dict[str, Any], int, list[tuple[str]]]:
        page = _page_header(db, run_dir, after_seq, limit)
        latest: int = page["latest_seq"]
        snap = latest if snapshot_seq is None else snapshot_seq
        if snap > latest or after_seq > snap:
            raise ValueError("Event range exceeds the latest sequence")
        end = snap if before_seq is None else min(snap, before_seq - 1)
        rows = db.execute(
            "SELECT document FROM autopilot_events WHERE run_id=? AND seq>? AND seq<=? ORDER BY seq ASC LIMIT ?",
            (run_dir.name, after_seq, end, limit + 1),
        ).fetchall()
        return page, snap, rows

    page, snap, rows = _records.database(run_dir).read_query(_query)
    events = [json.loads(row[0]) for row in rows[:limit]]
    return {**page, "before_seq": before_seq, "snapshot_seq": snap, "has_more": len(rows) > limit,
            "last_seq": events[-1]["seq"] if events else after_seq, "events": events}


def read_recent_events(run_dir: Path, limit: int) -> list[dict[str, Any]]:
    """Bound the console detail response by bytes as well as rows."""
    _validate_read_bounds(0, limit)

    def _query(db: sqlite3.Connection) -> list[dict[str, Any]]:
        remaining = 524_288
        events = []
        for (raw,) in db.execute("SELECT CAST(document AS BLOB) FROM autopilot_events "
                                 "WHERE run_id=? ORDER BY seq DESC LIMIT ?", (run_dir.name, limit)):
            if len(raw) > remaining:
                break
            events.append(json.loads(raw))
            remaining -= len(raw)
        if not events and not db.execute("SELECT 1 FROM autopilot_runs WHERE run_id=?", (run_dir.name,)).fetchone():
            raise AutopilotNotFoundError(f"Unknown Autopilot run: {run_dir.name}")
        return events

    return _records.database(run_dir).read_query(_query)[::-1]


def _sanitize_inline_text(raw: Any, *, max_len: int | None = None) -> str:
    text = str(raw)
    text = _ANSI_OSC_RE.sub("", text)
    text = _ANSI_CSI_RE.sub("", text)
    text = _ANSI_ESC_RE.sub("", text)
    text = _CONTROL_CHARS_RE.sub(" ", text)
    cleaned = " ".join(text.split())
    return cleaned[:max_len] if max_len is not None else cleaned


def _event_node_label(details: dict[str, Any]) -> str | None:
    node = details.get("short_node") or details.get("node")
    if isinstance(node, str) and node:
        cleaned = _sanitize_inline_text(node.removeprefix("root/"), max_len=128)
        return cleaned or None
    return None


_DETAIL_FIELD_SPECS: tuple[tuple[str, str], ...] = (
    ("phase", "phase"),
    ("timeout_reason", "timeout"),
    ("verdict", "verdict"),
    ("action", "action"),
)


def _rollback_event_fields(details: dict[str, Any]) -> list[str]:
    parts: list[str] = []
    if details.get("from_round") is not None and details.get("to_round") is not None:
        parts.append(f"rollback=r{details['from_round']}->r{details['to_round']}")
    if details.get("new_round") is not None:
        parts.append(f"new_round={details['new_round']}")
    if isinstance(details.get("target_head"), str) and details["target_head"]:
        parts.append(f"target={_sanitize_inline_text(details['target_head'], max_len=12)}")
    if isinstance(details.get("abandoned_ref"), str) and details["abandoned_ref"]:
        parts.append(f"abandoned_ref={_sanitize_inline_text(details['abandoned_ref'], max_len=128)}")
    return parts


def _external_wait_event_fields(event_type: str, details: dict[str, Any]) -> list[str]:
    if event_type != "external_wait_recorded":
        return []
    return [
        f"{key}={_sanitize_inline_text(details[key], max_len=64)}"
        for key in ("op_id", "provider", "external_handle")
        if details.get(key)
    ]


def _event_extra_fields(event_type: str, details: dict[str, Any]) -> list[str]:
    parts: list[str] = _rollback_event_fields(details) if event_type == "run_rolled_back" else []
    if details.get("round") is not None:
        max_r = details.get("max_rounds")
        parts.append(f"round={details['round']}/{max_r}" if max_r is not None else f"round={details['round']}")
    node = _event_node_label(details)
    if node:
        parts.append(f"node={node}")
    if details.get("status") and event_type == "leaf_failed":
        parts.append(f"status={_sanitize_inline_text(details['status'], max_len=64)}")
    if warning := details.get("active_external_submission_warning"):
        parts.append(_sanitize_inline_text(warning, max_len=256))
    for key, label in _DETAIL_FIELD_SPECS:
        if details.get(key):
            parts.append(f"{label}={_sanitize_inline_text(details[key], max_len=64)}")
    parts.extend(_external_wait_event_fields(event_type, details))
    if details.get("elapsed_seconds") is not None:
        parts.append(f"elapsed={details['elapsed_seconds']}s")
    if details.get("decision_id"):
        parts.append(f"decision={_sanitize_inline_text(details['decision_id'], max_len=16)}")
    if details.get("reason") and event_type in ("run_stopped", "stop_requested", "run_aborted"):
        parts.append(f"reason={_sanitize_inline_text(details['reason'], max_len=80)}")
    return parts


def format_event_line(entry: dict[str, Any]) -> str:
    """Format one structured progress event into a clean ANSI-free single line."""
    seq = entry.get("seq", "?")
    event_type = _sanitize_inline_text(entry.get("event", "event"), max_len=64) or "event"
    raw_details = entry.get("details")
    details: dict[str, Any] = raw_details if isinstance(raw_details, dict) else {}
    parts = [f"[#{seq}] {event_type}"]
    if event_type == "run_started":
        wf = details.get("workflow")
        wf_name = tiering.workflow_label(wf) if isinstance(wf, dict) else wf
        if wf_name:
            parts.append(f"workflow={_sanitize_inline_text(wf_name, max_len=128)}")
        if details.get("mode"):
            parts.append(f"mode={_sanitize_inline_text(details['mode'], max_len=32)}")
        if details.get("max_concurrency") is not None:
            parts.append(f"max_concurrency={details['max_concurrency']}")
    if event_type.startswith("review_triage_") and details.get("message"):
        parts.append(_sanitize_inline_text(details["message"]))
    parts.extend(_event_extra_fields(event_type, details))
    if event_type == "checkpoint_waiting" and details.get("node") == "final_accept" and details.get("summary"):
        reason = _sanitize_inline_text(details["summary"])
        if reason:
            parts.append("reason=" + (reason if len(reason) <= 240 else reason[:237].rstrip() + "..."))
    return _sanitize_inline_text(" ".join(parts))
