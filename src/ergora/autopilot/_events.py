"""Append-only structured progress event journal and bounded reader for Autopilot."""

from __future__ import annotations

import errno
import json
import os
import re
import stat
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, BinaryIO

from ergora.autopilot._types import (
    DEFAULT_EVENT_READ_LIMIT,
    MAX_EVENT_LINE_BYTES,
    MAX_EVENT_READ_LIMIT,
    RUN_ID_RE,
    EventCallback,
)
from ergora.graph import kernel
from ergora.storage.assets import canonical_json_bytes, fsync_directory, is_link, parse_json
from ergora.storage.state import file_lock, now

_TAIL_SCAN_BYTES = MAX_EVENT_LINE_BYTES + 4096
_RECENT_EVENT_BYTES = 524_288
_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_ANSI_ESC_RE = re.compile(r"\x1b[@-Z\\-_]")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _events_path(run_dir: Path) -> Path:
    return run_dir / "events.jsonl"


def _events_lock_path(run_dir: Path) -> Path:
    return run_dir / ".events.lock"


def _open_event_file(path: Path, *, writable: bool = False) -> int:
    if is_link(path):
        raise ValueError("Refusing symlink Autopilot event log")
    flags = (
        (os.O_RDWR if writable else os.O_RDONLY)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(path, flags)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError("Refusing symlink Autopilot event log") from error
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Autopilot event log must be a regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextmanager
def _open_event_stream(path: Path, *, writable: bool = False) -> Iterator[BinaryIO]:
    fd = _open_event_file(path, writable=writable)
    try:
        with os.fdopen(fd, "rb", closefd=False) as stream:
            yield stream
    finally:
        os.close(fd)


def _iter_bounded_lines(stream: Any) -> Iterator[bytes | None]:
    """Yield lines up to MAX_EVENT_LINE_BYTES without unbounded allocation; yield None for oversized lines."""
    limit = MAX_EVENT_LINE_BYTES + 1
    while True:
        chunk = stream.readline(limit)
        if not chunk:
            return
        if len(chunk) <= MAX_EVENT_LINE_BYTES or chunk.endswith(b"\n"):
            yield chunk
            continue
        while chunk and not chunk.endswith(b"\n"):
            chunk = stream.readline(limit)
        yield None


def _parse_event_line(raw_line: bytes | None, fallback_seq: int | None = None) -> dict[str, Any] | None:
    if raw_line is None:
        return None
    stripped = raw_line.strip()
    if not stripped or len(stripped) > MAX_EVENT_LINE_BYTES:
        return None
    try:
        parsed = parse_json(stripped.decode("utf-8"), "Autopilot event", finite=True, bounded=True)
    except (UnicodeError, json.JSONDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("event"), str):
        return None
    seq_val = parsed.get("seq")
    if fallback_seq is not None and (type(seq_val) is not int or seq_val < 1):
        parsed = {**parsed, "seq": fallback_seq}
    return parsed


def _read_fd_tail(fd: int, offset: int) -> bytes:
    os.lseek(fd, offset, os.SEEK_SET)
    chunks: list[bytes] = []
    while True:
        piece = os.read(fd, 16_384)
        if not piece:
            break
        chunks.append(piece)
    return b"".join(chunks)


def _scan_last_seq_from_start(fd: int) -> int:
    os.lseek(fd, 0, os.SEEK_SET)
    max_seq = 0
    line_count = 0
    with os.fdopen(fd, "rb", closefd=False) as stream:
        for raw_line in _iter_bounded_lines(stream):
            if raw_line is not None and not raw_line.strip():
                continue
            line_count += 1
            parsed = _parse_event_line(raw_line, line_count)
            if parsed is not None and type(parsed.get("seq")) is int and parsed["seq"] > max_seq:
                max_seq = int(parsed["seq"])
    return max(max_seq, line_count)


def _extract_seq_from_tail(tail: bytes, *, offset: int) -> int:
    if offset > 0:
        newline = tail.find(b"\n")
        if newline == -1:
            return 0
        tail = tail[newline + 1 :]
    lines = [line for line in tail.splitlines() if line.strip()]
    for raw_line in reversed(lines):
        parsed = _parse_event_line(raw_line, 0)
        if parsed is not None and type(parsed.get("seq")) is int and parsed["seq"] > 0:
            return int(parsed["seq"])
    return len(lines) if offset == 0 else 0


def _repair_torn_event_tail_fd(fd: int) -> int | None:
    """Repair an unterminated trailing line: preserve a complete sequential event or truncate a torn fragment."""
    action, pos = _inspect_torn_event_tail(fd)
    if action == "complete_missing_newline":
        os.lseek(fd, pos, os.SEEK_SET)
        written = os.write(fd, b"\n")
        if written != 1:
            raise OSError("Short write terminating Autopilot event log")
        os.fsync(fd)
        return pos + 1
    if action == "truncate":
        os.ftruncate(fd, pos)
        os.fsync(fd)
        return pos
    return None


def _peek_last_seq(path: Path, *, recover_torn_tail: bool = False) -> int:
    if not path.exists() and not path.is_symlink():
        return 0
    fd = _open_event_file(path, writable=recover_torn_tail)
    try:
        size = os.fstat(fd).st_size
        if size <= 0:
            return 0
        offset = max(0, size - _TAIL_SCAN_BYTES)
        tail = _read_fd_tail(fd, offset)
        if recover_torn_tail and tail and not tail.endswith(b"\n"):
            repaired_size = _repair_torn_event_tail_fd(fd)
            if repaired_size is not None:
                if repaired_size <= 0:
                    return 0
                offset = max(0, repaired_size - _TAIL_SCAN_BYTES)
                tail = _read_fd_tail(fd, offset)
        seq = _extract_seq_from_tail(tail, offset=offset)
        if seq > 0:
            return seq
        return _scan_last_seq_from_start(fd)
    finally:
        os.close(fd)


def _read_last_event_byte(fd: int, size: int) -> bytes:
    if hasattr(os, "pread"):
        return os.pread(fd, 1, size - 1)
    os.lseek(fd, -1, os.SEEK_END)
    return os.read(fd, 1)


def _inspect_torn_event_tail(fd: int) -> tuple[str, int]:
    """Classify an unterminated trailing line without discarding a complete sequential event."""
    os.lseek(fd, 0, os.SEEK_SET)
    valid_end = 0
    offset = 0
    last_seq = 0
    with os.fdopen(os.dup(fd), "rb", buffering=65_536) as stream:
        for raw_line in _iter_bounded_lines(stream):
            if raw_line is None:
                return "none", 0
            if raw_line.endswith(b"\n"):
                parsed = _parse_event_line(raw_line)
                if parsed is None:
                    return "none", 0
                seq = parsed.get("seq")
                if type(seq) is int and seq > last_seq:
                    last_seq = seq
                offset += len(raw_line)
                valid_end = offset
                continue
            if b"\n" in raw_line:
                return "none", 0
            # Unterminated final line: preserve it if it parses cleanly as the exact next sequential event.
            trailing = _parse_event_line(raw_line + b"\n")
            if (
                trailing is not None
                and type(trailing.get("seq")) is int
                and trailing["seq"] == last_seq + 1
                and isinstance(trailing.get("details"), dict)
            ):
                return "complete_missing_newline", offset + len(raw_line)
            return "truncate", valid_end
    return "truncate", valid_end


def _recover_torn_event_tail(path: Path) -> None:
    """Repair an unterminated trailing line by completing a valid event or truncating a torn fragment."""
    if not path.exists() and not path.is_symlink():
        return
    if is_link(path):
        raise ValueError("Refusing symlink Autopilot event log")
    flags = (
        os.O_RDWR
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(path, flags)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError("Refusing symlink Autopilot event log") from error
        raise
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError("Autopilot event log must be a regular file")
        if opened.st_size <= 0 or _read_last_event_byte(fd, opened.st_size) == b"\n":
            return
        _repair_torn_event_tail_fd(fd)
    finally:
        os.close(fd)


def _write_event_line(path: Path, line: bytes) -> None:
    if (path.exists() or path.is_symlink()) and is_link(path):
        raise ValueError("Refusing symlink Autopilot event log")
    flags = (
        os.O_RDWR
        | os.O_CREAT
        | os.O_APPEND
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError("Refusing symlink Autopilot event log") from error
        raise
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError("Autopilot event log must be a regular file")
        payload = line
        if opened.st_size > 0 and _read_last_event_byte(fd, opened.st_size) != b"\n":
            payload = b"\n" + line
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("Short write appending Autopilot event log")
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)


def _truncate_strings_recursively(value: Any, max_chars: int) -> Any:
    if isinstance(value, str):
        return value if len(value) <= max_chars else value[:max_chars] + "..."
    if isinstance(value, dict):
        return {str(k): _truncate_strings_recursively(v, max_chars) for k, v in value.items()}
    if isinstance(value, list):
        return [_truncate_strings_recursively(item, max_chars) for item in value[:64]]
    return value


def _encode_bounded_event(entry: dict[str, Any]) -> tuple[dict[str, Any], bytes]:
    line = canonical_json_bytes(entry) + b"\n"
    if len(line) <= MAX_EVENT_LINE_BYTES:
        return entry, line
    original_bytes = len(line)
    for limit in (4096, 512, 128):
        shrunk_details = _truncate_strings_recursively(entry.get("details"), limit)
        if isinstance(shrunk_details, dict):
            shrunk_details = {**shrunk_details, "_truncated": True, "_original_bytes": original_bytes}
        candidate = {**entry, "details": shrunk_details}
        encoded = canonical_json_bytes(candidate) + b"\n"
        if len(encoded) <= MAX_EVENT_LINE_BYTES:
            return candidate, encoded
    minimal = {
        **entry,
        "details": {"_truncated": True, "_original_bytes": original_bytes},
    }
    return minimal, canonical_json_bytes(minimal) + b"\n"


def _existing_decision_event(path: Path, run_id: str, key: tuple[str, int]) -> dict[str, Any] | None:
    decision_id, slot = key
    if not path.exists() and not path.is_symlink():
        return None
    with _open_event_stream(path, writable=True) as stream:
        for row in _stream_events(stream):
            if (row.get("run_id") == run_id and row.get("decision_id") == decision_id
                    and type(row.get("event_slot")) is int and row["event_slot"] == slot):
                os.fsync(stream.fileno())
                return row
    return None


def leaf_resource_meter(run: dict, path: str) -> dict[str, int | None]:
    node = run["node_states"][path]
    size = node.get("prompt_bytes")
    budget = run.get("admission", {}).get("prompt_budgets", {}).get(path, {})
    limit = budget.get("effective_limit_bytes", run["config"]["budget"]["max_prompt_bytes"])
    elapsed = node.get("elapsed_seconds")
    return kernel.resource_meter(elapsed, size, limit, node["completed_round"])


def _existing_keyed_event(
    path: Path, run_id: str, event_type: str, field: str, value: str,
) -> dict[str, Any] | None:
    if not path.exists() and not path.is_symlink():
        return None
    with _open_event_stream(path, writable=True) as stream:
        for row in _stream_events(stream):
            if (
                row.get("run_id", run_id) == run_id
                and row.get("event") == event_type
                and row.get(field) == value
            ):
                os.fsync(stream.fileno())
                return row
    return None


def _existing_leaf_completed_event(
    path: Path, run_id: str, agent_run_id: str,
) -> dict[str, Any] | None:
    if not path.exists() and not path.is_symlink():
        return None
    with _open_event_stream(path, writable=True) as stream:
        for row in _stream_events(stream):
            details = row.get("details")
            if (
                row.get("run_id", run_id) == run_id
                and row.get("event") == "leaf_completed"
                and isinstance(details, dict)
                and details.get("agent_run_id") == agent_run_id
            ):
                os.fsync(stream.fileno())
                return row
    return None


def append_leaf_completed_event(
    run_dir: Path,
    details: dict[str, Any],
    *,
    on_event: EventCallback | None = None,
) -> dict[str, Any]:
    """Append a leaf_completed event idempotently keyed by agent_run_id across live/cold crashes."""
    agent_run_id = details.get("agent_run_id")
    if not isinstance(agent_run_id, str) or not agent_run_id:
        return append_event(run_dir, "leaf_completed", details, on_event=on_event)
    path = _events_path(run_dir)
    with file_lock(_events_lock_path(run_dir)):
        _recover_torn_event_tail(path)
        existing = _existing_leaf_completed_event(path, run_dir.name, agent_run_id)
        if existing is not None:
            return existing
        entry = _write_sequenced_event(run_dir, "leaf_completed", details, durable=True)
    if on_event is not None:
        with suppress(Exception):
            on_event(entry)
    return entry


def _write_sequenced_event(
    run_dir: Path,
    event_type: str,
    details: dict[str, Any],
    *,
    extra_fields: dict[str, Any] | None = None,
    durable: bool = False,
) -> dict[str, Any]:
    path = _events_path(run_dir)
    next_seq = _peek_last_seq(path, recover_torn_tail=not durable) + 1
    entry: dict[str, Any] = {
        "seq": next_seq,
        "timestamp": now(),
        "event": event_type,
        "details": details,
    }
    if RUN_ID_RE.fullmatch(run_dir.name) is not None:
        entry["run_id"] = run_dir.name
    if extra_fields:
        entry.update(extra_fields)
    bounded_entry, line = _encode_bounded_event(entry)
    _write_event_line(path, line)
    if durable:
        fsync_directory(run_dir)
    return bounded_entry


def append_retry_event(
    run_dir: Path,
    details: dict[str, Any],
    *,
    retry_id: str,
    on_event: EventCallback | None = None,
) -> dict[str, Any]:
    """Append a failed_leaves_retried event idempotently by retry_id without touching decision_id."""
    path = _events_path(run_dir)
    with file_lock(_events_lock_path(run_dir)):
        _recover_torn_event_tail(path)
        existing = _existing_keyed_event(path, run_dir.name, "failed_leaves_retried", "retry_id", retry_id)
        if existing is not None:
            return existing
        bounded_entry = _write_sequenced_event(
            run_dir,
            "failed_leaves_retried",
            details,
            extra_fields={"retry_id": retry_id},
            durable=True,
        )
    if on_event is not None:
        with suppress(Exception):
            on_event(bounded_entry)
    return bounded_entry


def append_event(
    run_dir: Path,
    event_type: str,
    details: dict[str, Any],
    *,
    on_event: EventCallback | None = None,
    decision_slot: tuple[str, int] | None = None,
) -> dict[str, Any]:
    """Append one sequenced structured event atomically under .events.lock."""
    path = _events_path(run_dir)
    with file_lock(_events_lock_path(run_dir)):
        if decision_slot is not None:
            _recover_torn_event_tail(path)
            existing = _existing_decision_event(path, run_dir.name, decision_slot)
            if existing is not None:
                return existing
        extra = (
            {"decision_id": decision_slot[0], "event_slot": decision_slot[1]}
            if decision_slot is not None
            else None
        )
        bounded_entry = _write_sequenced_event(
            run_dir,
            event_type,
            details,
            extra_fields=extra,
            durable=decision_slot is not None,
        )
    if on_event is not None:
        with suppress(Exception):
            on_event(bounded_entry)
    return bounded_entry


def _iter_events(path: Path) -> Iterator[dict[str, Any]]:
    if not path.exists() and not path.is_symlink():
        return
    with _open_event_stream(path) as stream:
        yield from _stream_events(stream)


def settled_leaf_times(directory: Path) -> dict[tuple[str, str], int]:
    times = {}
    for event in _iter_events(_events_path(directory)):
        if event.get("run_id", directory.name) != directory.name or event["event"] not in ("leaf_completed", "leaf_failed"):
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


def _stream_events(stream: BinaryIO) -> Iterator[dict[str, Any]]:
    line_num = 0
    for raw_line in _iter_bounded_lines(stream):
        if raw_line is not None and not raw_line.strip():
            continue
        line_num += 1
        parsed = _parse_event_line(raw_line, line_num)
        if parsed is not None:
            yield parsed


def _validate_read_bounds(after_seq: int, limit: int) -> None:
    if type(after_seq) is not int or after_seq < 0:
        raise ValueError("after_seq must be a non-negative integer")
    if type(limit) is not int or not (1 <= limit <= MAX_EVENT_READ_LIMIT):
        raise ValueError(f"limit must be an integer between 1 and {MAX_EVENT_READ_LIMIT}")


def read_run_events(
    run_dir: Path,
    after_seq: int = 0,
    limit: int = DEFAULT_EVENT_READ_LIMIT,
) -> dict[str, Any]:
    """Read bounded structured progress events for an Autopilot run."""
    _validate_read_bounds(after_seq, limit)
    recent = after_seq == 0
    selected: deque[dict[str, Any]] = deque(maxlen=limit)
    total_events = matching = latest_seq = 0
    for event in _iter_events(_events_path(run_dir)):
        total_events += 1
        latest_seq = int(event["seq"])
        if latest_seq > after_seq:
            matching += 1
            if recent or len(selected) < limit:
                selected.append(event)
    last_seq = int(selected[-1]["seq"]) if selected else after_seq
    return {
        "schema_version": 1,
        "run_id": run_dir.name,
        "after_seq": after_seq,
        "limit": limit,
        "last_seq": last_seq,
        "latest_seq": latest_seq,
        "total_events": total_events,
        "truncated": recent and matching > limit,
        "has_more": not recent and matching > limit,
        "events": list(selected),
    }


def read_recent_events(run_dir: Path, limit: int) -> list[dict[str, Any]]:
    """Read the physical tail of a verified run's journal without synthesizing cursors."""
    _validate_read_bounds(0, limit)
    try:
        with _open_event_stream(_events_path(run_dir)) as stream:
            size = os.fstat(stream.fileno()).st_size
            offset = max(0, size - _RECENT_EVENT_BYTES)
            start = max(0, offset - 1)
            stream.seek(start)
            tail = stream.read(size - start)
    except (OSError, ValueError):
        return []
    if offset:
        # The preceding byte distinguishes a line boundary from a partial record.
        tail = tail.partition(b"\n")[2]
    events = []
    for line in reversed(tail.split(b"\n")):
        event = _parse_event_line(line)
        if event is None or event.get("run_id", run_dir.name) != run_dir.name:
            continue
        try:
            # JSON escapes can decode to unpaired surrogates that cannot be returned as UTF-8.
            canonical_json_bytes(event)
        except UnicodeError:
            continue
        events.append(event)
        if len(events) == limit:
            break
    return events[::-1]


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
    for key, label in _DETAIL_FIELD_SPECS:
        if details.get(key):
            parts.append(f"{label}={_sanitize_inline_text(details[key], max_len=64)}")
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
        wf_name = (wf.get("preset") or wf.get("id")) if isinstance(wf, dict) else wf
        if wf_name:
            parts.append(f"workflow={_sanitize_inline_text(wf_name, max_len=128)}")
        if details.get("mode"):
            parts.append(f"mode={_sanitize_inline_text(details['mode'], max_len=32)}")
        if details.get("max_concurrency") is not None:
            parts.append(f"max_concurrency={details['max_concurrency']}")
    parts.extend(_event_extra_fields(event_type, details))
    if event_type == "checkpoint_waiting" and details.get("node") == "final_accept" and details.get("summary"):
        reason = _sanitize_inline_text(details["summary"])
        if reason:
            parts.append("reason=" + (reason if len(reason) <= 240 else reason[:237].rstrip() + "..."))
    return " ".join(parts)
