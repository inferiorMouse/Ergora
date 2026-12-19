"""Agent capabilities and native invocations, independent of workflow templates."""

import hashlib
import json
import os
import stat
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import ergora.agents.backend_adapters.registry as agent_backends
from ergora.agents.backend_adapters.antigravity import ReadonlyToolAudit
from ergora.agents.backend_adapters.base import (
    AgentBackend,
    Invocation,
    MalformedResultJSON,
    ProgressEvent,
    ProgressKind,
    TerminationReason,
)
from ergora.agents.backend_adapters.pi import TASK_PREFIX as _PI_TASK_PREFIX
from ergora.agents.backend_adapters.quota import PROVIDER_QUOTA_EXHAUSTED, classify_provider_quota_failure
from ergora.configuration import bindings as layer_bindings
from ergora.configuration import catalog as components
from ergora.configuration.catalog import (
    CHOICES as CHOICES,
)
from ergora.configuration.catalog import (
    GENERAL_CAPABILITIES as GENERAL_CAPABILITIES,
)
from ergora.configuration.catalog import (
    ROLE_CAPABILITIES,
)
from ergora.configuration.catalog import (
    TOOL_CAPABILITIES as TOOL_CAPABILITIES,
)
from ergora.definitions import agents as agent_definitions
from ergora.evidence import agent_sources
from ergora.runtime.budget_clock import LeafClock
from ergora.runtime.process import processes
from ergora.storage.assets import is_link, write_atomic_bytes

STAGE_TIMING_SCHEMA_VERSION = 1
STAGE_TIMING_KIND = "agent-stage-timing"
STAGE_TIMING_KEYS = frozenset(
    {"startup", "first_model_event", "last_successful_read", "last_output", "structured_result"}
)
_STAGE_TIMING_TOP_KEYS = frozenset({
    "schema_version", "kind", "timing_source", "stage_durations_available", "backend", "mode",
    "status", "returncode", "started_at", "finished_at", "duration_seconds", "silent_tail_seconds",
    "terminal_stage", "terminal_error", "error_reference", "stages", "events",
})
_STAGE_TIMING_SOURCES = frozenset({"live_stream", "post_run_fallback", "pre_launch"})
_PROTOCOL_BACKENDS = frozenset({"codex", "claude-code", "antigravity-cli", "deepseek-cli", "pi"})
_MAX_EVENT_LINE_BYTES = 1_048_576
_MAX_TOKEN_CHARS = 128
_MAX_TRACKED_READS = 1024
_CLEANUP_WARNING = "Agent invocation scratch cleanup is unconfirmed"
INVALID_RESULT_JSON = "invalid_result_json"
_CODEX_READ_TOOLS = frozenset({"read", "read_mcp_resource", "read_file"})
_CODEX_ROUTING_FAILURE = "workspace routing discovery failed"
_CLAUDE_READ_TOOLS = frozenset({"mcp__ergora_task__read", "Read"})
_ANTIGRAVITY_READ_TOOLS = frozenset({
    "read_file", "view_file", "mcp_ergora_task_read", "mcp_ergora_task_grep",
    "mcp_ergora_task_outline", "mcp_ergora_task_read_symbol",
})
_Stamp = tuple[str | None, float | None]


def _reject_nonfinite(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant: {token}")


def _safe_token(value: Any, *, max_len: int = _MAX_TOKEN_CHARS) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())
    return cleaned[:max_len] if cleaned else None


def _open_regular_readonly(path: Path) -> Any | None:
    try:
        if path.is_symlink():
            return None
        if hasattr(os, "O_NOFOLLOW"):
            flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
            fd = os.open(path, flags)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    os.close(fd)
                    return None
            except BaseException:
                os.close(fd)
                raise
            return os.fdopen(fd, "rb")
        if not path.is_file():
            return None
        return path.open("rb")
    except OSError:
        return None


def _build_error_summary(
    stage: str,
    event_type: str,
    output_files: list[str],
    *,
    returncode: int | None = None,
    error_kind: str | None = None,
    known_diagnostic: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Summarize failure metadata and recognized diagnostics with original output references."""
    ref: dict[str, Any] = {"stage": stage, "event_type": event_type, "output_files": output_files}
    detail = f"{stage}: event {event_type}"
    if returncode is not None:
        ref["returncode"] = returncode
        detail += f" rc={returncode}"
    if error_kind is not None:
        ref["error_kind"] = error_kind
        detail += f" ({error_kind})"
    if known_diagnostic is not None:
        detail += f": {known_diagnostic}"
    if output_files:
        detail += f" (see {', '.join(output_files)})"
    return detail, ref


def _is_mcp_tool_error(item: dict[str, Any]) -> bool:
    if item.get("error") is not None or item.get("status") != "completed":
        return True
    result = item.get("result")
    return isinstance(result, dict) and (result.get("isError") is True or result.get("is_error") is True)


def _validate_stage_timing_header(document: dict[str, Any]) -> None:
    if (
        type(document["schema_version"]) is not int
        or document["schema_version"] != STAGE_TIMING_SCHEMA_VERSION
        or document["kind"] != STAGE_TIMING_KIND
        or document["timing_source"] not in _STAGE_TIMING_SOURCES
    ):
        raise ValueError("Unsupported stage timing schema or kind")
    if type(document["stage_durations_available"]) is not bool or not isinstance(document["events"], dict):
        raise ValueError("Stage timing lacks canonical metadata")


def validate_stage_timing(document: Any) -> dict[str, Any]:
    """Validate canonical stage-timing artifact shape offline."""
    if not isinstance(document, dict) or set(document) != _STAGE_TIMING_TOP_KEYS:
        raise ValueError("Invalid stage timing document")
    _validate_stage_timing_header(document)
    stages = document["stages"]
    if not isinstance(stages, dict) or set(stages) != STAGE_TIMING_KEYS:
        raise ValueError("Stage timing lacks required stage anchors")
    startup = stages["startup"]
    if not isinstance(startup, dict) or type(startup.get("process_launched")) is not bool:
        raise ValueError("Stage timing startup anchor is invalid")
    if not isinstance(document["terminal_stage"], str) or not document["terminal_stage"]:
        raise ValueError("Stage timing lacks terminal_stage")
    return document


def write_stage_timing(output: Path, timing: dict[str, Any]) -> str:
    """Atomically write the immutable stage-timing sidecar and return its SHA-256 digest."""
    encoded = json.dumps(timing, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")
    write_atomic_bytes(output / "stage-timing.json", encoded, mode=0o600, exclusive=True)
    return hashlib.sha256(encoded).hexdigest()


def build_pre_launch_stage_timing(
    backend: str,
    mode: str,
    status: str,
    started_at: str | None = None,
    error_kind: str | None = None,
) -> dict[str, Any]:
    """Build a canonical stage-timing record when a run ends before launching the native process."""
    finished_at = datetime.now(UTC).isoformat()
    start_iso = started_at or finished_at
    terminal_stage = "cancelled_before_launch" if status == "cancelled" else (
        "timed_out_before_launch" if status == "timed_out" else "startup_failed"
    )
    terminal_error: str | None = None
    error_reference: dict[str, Any] | None = None
    if status == "failed":
        terminal_error, error_reference = _build_error_summary(
            terminal_stage, "pre_launch", [], error_kind=error_kind
        )
    return {
        "schema_version": STAGE_TIMING_SCHEMA_VERSION,
        "kind": STAGE_TIMING_KIND,
        "timing_source": "pre_launch",
        "stage_durations_available": False,
        "backend": backend,
        "mode": mode,
        "status": status,
        "returncode": None,
        "started_at": start_iso,
        "finished_at": finished_at,
        "duration_seconds": None,
        "silent_tail_seconds": None,
        "terminal_stage": terminal_stage,
        "terminal_error": terminal_error,
        "error_reference": error_reference,
        "stages": {
            "startup": {
                "at": start_iso,
                "offset_seconds": None,
                "process_launched": False,
                "process_launched_at": None,
                "process_launched_offset_seconds": None,
            },
            "first_model_event": None,
            "last_successful_read": None,
            "last_output": None,
            "structured_result": None,
        },
        "events": {
            "stdout_lines": 0, "json_events": 0, "non_error_model_items": 0,
            "successful_reads": 0, "successful_lists": 0, "failed_reads": 0,
            "in_progress_reads": 0, "terminal_event": None,
        },
    }


def _backfill_stage_timing(tracker: "_StageTimingTracker", output: Path, document: dict[str, Any]) -> None:
    """Safely backfill post-run counts when live streaming was unavailable."""
    if tracker.live_observed:
        return
    try:
        if output.is_dir() and not output.is_symlink():
            tracker.backfill_from_output(output, document)
    except (OSError, ValueError, TypeError, RecursionError):
        return


def _publish_stage_timing(document: dict[str, Any], output: Path, tracker: "_StageTimingTracker") -> None:
    """Publish diagnostic stage timing without ever altering original run outcome or result."""
    try:
        stage_timing = tracker.finalize(document)
        telemetry = document.get("telemetry", {})
        if telemetry.get("source") == "antigravity-cli" and telemetry.get("evidence_state") == "observed":
            stage_timing["events"].update(usage=telemetry["usage"], total_tokens=telemetry["total_tokens"])
        if output.is_dir() and not output.is_symlink():
            digest = write_stage_timing(output, stage_timing)
            document["stage_timing"] = stage_timing
            document["stage_timing_sha256"] = digest
        else:
            document["stage_timing"] = stage_timing
    except (OSError, ValueError, TypeError, RecursionError) as error:
        document["stage_timing"] = {
            "available": False,
            "state": "write_failed",
            "error": f"Stage timing sidecar unavailable ({type(error).__name__})",
        }
        document.pop("stage_timing_sha256", None)


class _LiveProgress:
    def __init__(self, output: Path, backend: AgentBackend, on_progress: Callable[[ProgressEvent], None] | None):
        self.attempt_id = output.name
        self.backend = backend
        self.on_progress = on_progress
        self.counts = (0, 0, 0)
        self.reader = backend.progress_reader(output.with_name(output.name + ".protocol"))

    def emit(self, kind: ProgressKind, timestamp: float) -> None:
        if self.on_progress is not None:
            # A diagnostic subscriber must not disable the stream policy audit.
            with suppress(Exception):
                self.on_progress({"attempt_id": self.attempt_id, "monotonic_seconds": timestamp,
                                  "source": self.backend.binding["tool"], "kind": kind,
                                  "successful_reads": self.counts[0], "successful_lists": self.counts[1],
                                  "failed_reads": self.counts[2]})

    def provider_event(self, event: dict, counts: tuple[int, int, int]) -> None:
        if self.on_progress is not None:
            kind = self.backend.progress_kind(event)
            if kind is not None or counts != self.counts:
                self.counts = counts
                self.emit(kind or "provider_progress", time.monotonic())

    def poll(self) -> float | None:
        kind = self.reader() if self.reader else None
        if kind not in ("provider_progress", "provider_heartbeat"):
            return None
        timestamp = time.monotonic()
        self.emit(kind, timestamp)
        return timestamp


class _StageTimingTracker:
    """Streaming O(1)-memory observer for invocation stages and receive timestamps."""

    def __init__(self, backend: str, mode: str, progress: _LiveProgress | None = None, *,
                 task_tools: tuple[str, ...] | list[str] = ()) -> None:
        self._antigravity_tool_audit = (ReadonlyToolAudit(mode, task_tools)
                                        if backend == "antigravity-cli" and mode == "task-mcp" else None)
        self.progress = progress
        self.backend = backend
        self.mode = mode
        self.wall_start = datetime.now(UTC)
        self.mono_start = time.monotonic()
        self.started_at = self.wall_start.isoformat()
        self.live_observed = False
        self.pre_launch_terminated = False
        self.process_launched = False
        self._last_offset = 0.0
        self._last_stream_stamp: dict[str, _Stamp | None] = {"stdout": None, "stderr": None}
        self.launched_offset: float | None = None
        self.exited_offset: float | None = None
        self.stdout_bytes = self.stderr_bytes = self.stdout_lines = 0
        self.json_events = self.event_sequence = self.non_error_model_items = 0
        self.successful_reads = self.successful_lists = self.failed_reads = 0
        self._in_progress_reads: set[str] = set()
        self._terminal_lists: set[int] = set()
        self._list_floor = -1
        self._pending_claude_tools: dict[str, str] = {}
        self._buffers: dict[str, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}
        self._oversized: dict[str, bool] = {"stdout": False, "stderr": False}
        self.first_model_event: dict[str, Any] | None = None
        self.last_successful_read: dict[str, Any] | None = None
        self.last_output: dict[str, Any] | None = None
        self.terminal_event: dict[str, Any] | None = None
        self.terminal_error_event: str | None = None
        self.terminal_error_diagnostic: str | None = None
        self.last_stream_error_event: str | None = None
        self.disallowed_tool_error: str | None = None
        self.structured_result: dict[str, Any] | None = None
        self.structured_result_error_kind: str | None = None

    def _stamp(self, mono_ts: float) -> tuple[str, float]:
        offset = max(self._last_offset, round(mono_ts - self.mono_start, 6))
        self._last_offset = offset
        return (self.wall_start + timedelta(seconds=offset)).isoformat(), offset

    def on_launch(self, mono_ts: float) -> None:
        self.live_observed = True
        self.process_launched = True
        _, self.launched_offset = self._stamp(mono_ts)

    def on_output(self, stream: str, chunk: bytes, mono_ts: float) -> None:
        if not chunk or stream not in self._buffers:
            return
        self.live_observed = True
        if self.progress:
            self.progress.emit(cast(ProgressKind, stream), mono_ts)
        self._record_chunk(stream, chunk, self._stamp(mono_ts))

    def on_exit(self, mono_ts: float) -> None:
        self.live_observed = True
        stamp = self._stamp(mono_ts)
        self._flush_buffers(stamp)
        self.exited_offset = stamp[1]

    def backfill_from_output(self, output: Path, document: dict[str, Any]) -> None:
        """Reconstruct provable event order post-run without fabricating stage timestamps."""
        if document.get("returncode") is None and document.get("status") in ("cancelled", "timed_out"):
            self.pre_launch_terminated = True
            self.process_launched = False
            return
        unknown_stamp: _Stamp = (None, None)
        self.process_launched = True
        for name in ("stdout", "stderr"):
            handle = _open_regular_readonly(output / f"{name}.txt")
            if handle is None:
                continue
            with handle:
                while True:
                    try:
                        chunk = handle.read(65536)
                    except OSError:
                        break
                    if not chunk:
                        break
                    self._record_chunk(name, chunk, unknown_stamp)
        self._flush_buffers(unknown_stamp)

    def record_structured_result(
        self,
        valid: bool,
        *,
        result_bytes: int | None = None,
        result_sha256: str | None = None,
        error_kind: str | None = None,
    ) -> None:
        at, offset = self._stamp(time.monotonic()) if self.live_observed else (None, None)
        entry: dict[str, Any] = {"at": at, "offset_seconds": offset, "valid": valid}
        if valid:
            entry["bytes"] = result_bytes
            entry["sha256"] = result_sha256
        else:
            entry["error_kind"] = error_kind
            self.structured_result_error_kind = error_kind
        self.structured_result = entry

    def _record_chunk(self, stream: str, chunk: bytes, stamp: _Stamp) -> None:
        if stream == "stdout":
            self.stdout_bytes += len(chunk)
        else:
            self.stderr_bytes += len(chunk)
        self._last_stream_stamp[stream] = stamp
        at, offset = stamp
        if (
            self.last_output is None
            or offset is None
            or self.last_output["offset_seconds"] is None
            or offset >= self.last_output["offset_seconds"]
        ):
            self.last_output = {
                "at": at,
                "offset_seconds": offset,
                "stream": stream,
                "event_type": None,
                "sequence_index": self.event_sequence,
                "stdout_bytes": self.stdout_bytes,
                "stderr_bytes": self.stderr_bytes,
            }
        else:
            self.last_output["stdout_bytes"] = self.stdout_bytes
            self.last_output["stderr_bytes"] = self.stderr_bytes
        self._consume_bytes(stream, chunk, stamp)

    def _consume_bytes(self, stream: str, chunk: bytes, stamp: _Stamp) -> None:
        buf = self._buffers[stream]
        start = 0
        while True:
            newline = chunk.find(b"\n", start)
            if newline == -1:
                self._append_fragment(stream, chunk[start:])
                return
            self._append_fragment(stream, chunk[start:newline])
            if self._oversized[stream]:
                if stream == "stdout":
                    self.stdout_lines += 1
                self._oversized[stream] = False
            else:
                self._handle_line(stream, bytes(buf), stamp)
            buf.clear()
            start = newline + 1

    def _append_fragment(self, stream: str, fragment: bytes) -> None:
        if self._oversized[stream] or not fragment:
            return
        buf = self._buffers[stream]
        if len(buf) + len(fragment) > _MAX_EVENT_LINE_BYTES:
            buf.clear()
            self._oversized[stream] = True
            return
        buf.extend(fragment)

    def _flush_buffers(self, fallback_stamp: _Stamp) -> None:
        for stream, buf in self._buffers.items():
            if self._oversized[stream]:
                if stream == "stdout":
                    self.stdout_lines += 1
                self._oversized[stream] = False
            elif buf:
                stream_stamp = self._last_stream_stamp[stream] or fallback_stamp
                self._handle_line(stream, bytes(buf), stream_stamp)
            buf.clear()
        self._check_unresolved_antigravity_tools()

    def _handle_line(self, stream: str, raw_line: bytes, stamp: _Stamp) -> None:
        if stream == "stderr":
            return
        self.stdout_lines += 1
        text = raw_line.decode("utf-8", errors="replace").strip()
        if not text.startswith("{"):
            return
        try:
            event = json.loads(text, parse_constant=_reject_nonfinite)
        except (ValueError, RecursionError):
            return
        if isinstance(event, dict):
            self._observe_event(event, stamp)

    def _observe_event(self, event: dict[str, Any], stamp: _Stamp) -> None:
        self.json_events += 1
        self.event_sequence += 1
        if self.backend not in _PROTOCOL_BACKENDS:
            return
        event_name = _safe_token(event.get("type")) or _safe_token(event.get("event"))
        if self.last_output is not None and event_name is not None:
            prev_offset = self.last_output["offset_seconds"]
            if stamp[1] is None or prev_offset is None or stamp[1] >= prev_offset:
                self.last_output["event_type"] = event_name
                self.last_output["sequence_index"] = self.event_sequence
        if self.backend == "codex":
            self._observe_codex_event(event, stamp)
        elif self.backend == "claude-code":
            self._observe_claude_event(event, stamp)
        elif self.backend == "antigravity-cli":
            self._observe_antigravity_event(event, stamp)
        elif self.backend == "deepseek-cli":
            self._observe_deepseek_event(event, stamp)
        elif self.backend == "pi":
            self._observe_pi_event(event, stamp)
        if self.progress and stamp[1] is not None:
            self.progress.provider_event(event, (self.successful_reads, self.successful_lists, self.failed_reads))

    def _record_first_model_event(
        self,
        event_type: str,
        stamp: _Stamp,
        *,
        turn_started: bool = False,
    ) -> None:
        at, offset = stamp
        if self.first_model_event is None:
            self.first_model_event = {
                "at": at,
                "offset_seconds": offset,
                "stream": "stdout",
                "event_type": event_type,
                "sequence_index": self.event_sequence,
            }
        if turn_started and "turn_started_sequence_index" not in self.first_model_event:
            self.first_model_event["turn_started_at"] = at
            self.first_model_event["turn_started_offset_seconds"] = offset
            self.first_model_event["turn_started_sequence_index"] = self.event_sequence

    def _record_read_completion(self, details: dict[str, Any], stamp: _Stamp) -> None:
        self.successful_reads += 1
        at, offset = stamp
        self.last_successful_read = {
            "at": at,
            "offset_seconds": offset,
            "stream": "stdout",
            "sequence_index": self.event_sequence,
            **details,
            "successful_reads": self.successful_reads,
        }

    def _observe_codex_event(self, event: dict[str, Any], stamp: _Stamp) -> None:
        kind = _safe_token(event.get("type"))
        if kind == "thread.started":
            self._record_first_model_event("thread.started", stamp)
        elif kind == "turn.started":
            self._record_first_model_event("turn.started", stamp, turn_started=True)
        elif kind in ("item.started", "item.updated", "item.completed"):
            item = event.get("item")
            if isinstance(item, dict):
                self._observe_codex_item(kind, item, stamp)
        elif kind == "turn.completed":
            self._record_first_model_event("turn.completed", stamp)
            self.terminal_event = {
                "type": "turn.completed",
                "at": stamp[0],
                "offset_seconds": stamp[1],
                "sequence_index": self.event_sequence,
            }
        elif kind == "turn.failed":
            self.terminal_event = {
                "type": "turn.failed",
                "at": stamp[0],
                "offset_seconds": stamp[1],
                "sequence_index": self.event_sequence,
            }
            self.terminal_error_event = "turn.failed"
            error = event.get("error")
            # Match the complete message and project only a fixed diagnostic into the receipt.
            self.terminal_error_diagnostic = (
                _CODEX_ROUTING_FAILURE
                if isinstance(error, dict) and error.get("message") == _CODEX_ROUTING_FAILURE
                else None
            )
        elif kind == "error":
            self.last_stream_error_event = "error"

    def _observe_codex_item(self, event_type: str, item: dict[str, Any], stamp: _Stamp) -> None:
        item_type = _safe_token(item.get("type"))
        if item_type != "error":
            self.non_error_model_items += 1
            self._record_first_model_event(event_type, stamp)
        if item_type != "mcp_tool_call":
            return
        server = _safe_token(item.get("server"))
        tool = _safe_token(item.get("tool"))
        item_id = _safe_token(item.get("id"))
        is_read = (server == "ergora_task" and tool == "read") or (tool is not None and tool in _CODEX_READ_TOOLS)
        is_list = server == "ergora_task" and tool == "list"
        if event_type == "item.started" and is_read and item_id is not None and len(self._in_progress_reads) < _MAX_TRACKED_READS:
            self._in_progress_reads.add(item_id)
        if event_type != "item.completed":
            return
        if item_id is not None:
            self._in_progress_reads.discard(item_id)
        failed = _is_mcp_tool_error(item)
        if is_list and not failed:
            self.successful_lists += 1
        if is_read:
            if failed:
                self.failed_reads += 1
            else:
                self._record_read_completion({"server": server, "tool": tool, "item_id": item_id}, stamp)

    def _observe_pi_event(self, event: dict[str, Any], stamp: _Stamp) -> None:
        kind = event.get("type")
        if kind in ("agent_start", "turn_start"):
            self._record_first_model_event(kind, stamp, turn_started=kind == "turn_start")
        elif kind == "message_end":
            message = event.get("message")
            if isinstance(message, dict) and message.get("role") == "assistant":
                if message.get("stopReason") in ("stop", "toolUse"):
                    self.non_error_model_items += 1
                    self.terminal_error_event = None
                else:
                    self.terminal_error_event = "message_end"
        elif kind == "agent_settled":
            self.terminal_event = {"type": kind, "at": stamp[0], "offset_seconds": stamp[1],
                                   "sequence_index": self.event_sequence}
            if event.get("aborted") is not False:
                self.terminal_error_event = kind
        elif kind in ("tool_execution_start", "tool_execution_end") and self.mode != "text-only":
            name, call = event.get("toolName"), _safe_token(event.get("toolCallId"))
            task = self.mode == "task-mcp"
            if call is None:
                return
            if task and name == _PI_TASK_PREFIX + "list" and kind == "tool_execution_end" and event.get("isError") is False:
                self.successful_lists += 1
            if name != (_PI_TASK_PREFIX + "read" if task else "read"):
                return
            if kind == "tool_execution_start":
                if len(self._in_progress_reads) < _MAX_TRACKED_READS:
                    self._in_progress_reads.add(call)
            else:
                self._in_progress_reads.discard(call)
                if event.get("isError") is False:
                    server = "ergora_task" if task else "pi"
                    self._record_read_completion({"server": server, "tool": "read", "item_id": call}, stamp)
                else:
                    self.failed_reads += 1

    def _observe_claude_event(self, event: dict[str, Any], stamp: _Stamp) -> None:
        kind = _safe_token(event.get("type"))
        if kind == "system":
            subtype = _safe_token(event.get("subtype"))
            label = f"system.{subtype}" if subtype is not None else "system"
            self._record_first_model_event(label, stamp)
        elif kind == "assistant":
            self.non_error_model_items += 1
            self._record_first_model_event("assistant", stamp)
            self._track_claude_tool_uses(event)
        elif kind == "user":
            self._track_claude_tool_results(event, stamp)
        elif kind == "result":
            self._record_first_model_event("result", stamp)
            self.terminal_event = {
                "type": "result",
                "at": stamp[0],
                "offset_seconds": stamp[1],
                "sequence_index": self.event_sequence,
            }
            if event.get("is_error"):
                self.terminal_error_event = "result"
            else:
                self.non_error_model_items += 1

    def _track_claude_tool_uses(self, event: dict[str, Any]) -> None:
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            return
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            call_id = _safe_token(block.get("id"))
            name = _safe_token(block.get("name"))
            if call_id is not None and name is not None and len(self._pending_claude_tools) < _MAX_TRACKED_READS:
                self._pending_claude_tools[call_id] = name
                if name in _CLAUDE_READ_TOOLS and len(self._in_progress_reads) < _MAX_TRACKED_READS:
                    self._in_progress_reads.add(call_id)

    def _track_claude_tool_results(self, event: dict[str, Any], stamp: _Stamp) -> None:
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            return
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            call_id = _safe_token(block.get("tool_use_id"))
            if call_id is None:
                continue
            self._in_progress_reads.discard(call_id)
            tool_name = self._pending_claude_tools.pop(call_id, None)
            if tool_name is None:
                continue
            failed = bool(block.get("is_error"))
            if tool_name == "mcp__ergora_task__list" and not failed:
                self.successful_lists += 1
            elif tool_name in _CLAUDE_READ_TOOLS:
                if failed:
                    self.failed_reads += 1
                else:
                    server = "ergora_task" if tool_name.startswith("mcp__ergora_task__") else "claude-code"
                    short_tool = "read" if tool_name == "mcp__ergora_task__read" else tool_name
                    self._record_read_completion({"server": server, "tool": short_tool, "item_id": call_id}, stamp)

    def _check_unresolved_antigravity_tools(self) -> None:
        if self._antigravity_tool_audit and self.disallowed_tool_error is None:
            self.disallowed_tool_error = self._antigravity_tool_audit.unresolved_error()
            if self.disallowed_tool_error is not None:
                self.last_stream_error_event = "step_update"

    def _observe_antigravity_event(self, event: dict[str, Any], stamp: _Stamp) -> None:
        kind = _safe_token(event.get("event"))
        if kind == "init":
            self._record_first_model_event("init", stamp)
        elif kind == "step_update":
            step = event.get("step_update")
            if isinstance(step, dict):
                self._observe_antigravity_step(step, stamp)
        elif kind == "result":
            self._check_unresolved_antigravity_tools()
            self.terminal_event = {
                "type": "result",
                "at": stamp[0],
                "offset_seconds": stamp[1],
                "sequence_index": self.event_sequence,
            }
            result = event.get("result")
            if isinstance(result, dict) and result.get("status") != "SUCCESS":
                self.terminal_error_event = "result"

    def _antigravity_disallowed_step_error(self, step_type: str | None, step: dict[str, Any]) -> str | None:
        if self.mode == "text-only" and step_type in ("tool", "subagent"):
            return "Antigravity text-only call executed disallowed step"
        if self._antigravity_tool_audit:
            if step_type == "subagent":
                return f"Antigravity {self.mode} call attempted disallowed step: subagent"
            try:
                self._antigravity_tool_audit.observe(step)
            except ValueError as error:
                return str(error)
        return None

    def _observe_antigravity_step(self, step: dict[str, Any], stamp: _Stamp) -> None:
        state = _safe_token(step.get("state"))
        if state != "ERROR":
            self.non_error_model_items += 1
            self._record_first_model_event("step_update", stamp)
        step_type = _safe_token(step.get("step_type"))
        if self.disallowed_tool_error is None:
            self.disallowed_tool_error = self._antigravity_disallowed_step_error(step_type, step)
        if self.disallowed_tool_error is not None:
            self.last_stream_error_event = "step_update"
        if step_type == "tool":
            self._track_antigravity_read(step, state, stamp)

    def _track_antigravity_read(self, step: dict[str, Any], state: str | None, stamp: _Stamp) -> None:
        tool_name, index = step.get("tool_name"), step.get("step_index")
        info = step.get("tool_info")
        failed = state == "ERROR" or (isinstance(info, dict) and info.get("error") is not None)
        if tool_name == "mcp_ergora_task_list":
            if step.get("state") in ("DONE", "ERROR") and self._first_terminal_list(index) and not failed:
                self.successful_lists += 1
            return
        if not isinstance(tool_name, str) or tool_name not in _ANTIGRAVITY_READ_TOOLS:
            return
        step_key = f"step_{index}" if type(index) is int else None
        if state in ("DONE", "ERROR"):
            if step_key is not None:
                self._in_progress_reads.discard(step_key)
            if failed:
                self.failed_reads += 1
            else:
                self._record_read_completion({"server": "antigravity-cli", "tool": tool_name, "item_id": step_key}, stamp)
        elif step_key is not None and len(self._in_progress_reads) < _MAX_TRACKED_READS:
            self._in_progress_reads.add(step_key)

    def _first_terminal_list(self, index: Any) -> bool:
        if type(index) is not int or index <= self._list_floor or index in self._terminal_lists:
            return False
        # Retire old indices without allowing delayed duplicate notifications to regain credit.
        self._terminal_lists.add(index)
        if len(self._terminal_lists) > _MAX_TRACKED_READS:
            self._list_floor = min(self._terminal_lists)
            self._terminal_lists.remove(self._list_floor)
        return True

    def _observe_deepseek_event(self, event: dict[str, Any], stamp: _Stamp) -> None:
        kind = _safe_token(event.get("type"))
        if kind == "session":
            self._record_first_model_event("session", stamp)
        elif kind == "status" and _safe_token(event.get("phase")) == "turn_start":
            self._record_first_model_event("status.turn_start", stamp, turn_started=True)
        elif kind in ("text", "tool", "assistant"):
            self.non_error_model_items += 1
            self._record_first_model_event(kind, stamp)
        elif kind == "error":
            self.last_stream_error_event = "error"
        elif kind == "final":
            self.terminal_event = {
                "type": "final",
                "at": stamp[0],
                "offset_seconds": stamp[1],
                "sequence_index": self.event_sequence,
            }
            reason = event.get("reason")
            if isinstance(reason, dict) and reason.get("kind") == "completed":
                self.non_error_model_items += 1
            elif isinstance(reason, dict):
                self.terminal_error_event = "final"

    def _classify_terminal_stage(self, status: str) -> str:
        if status == "succeeded":
            stage = "completed"
        elif status == "cancelled":
            stage = "cancelled" if self.process_launched else "cancelled_before_launch"
        elif status == "timed_out":
            if not self.process_launched:
                stage = "timed_out_before_launch"
            elif self.last_successful_read is not None:
                stage = "timed_out_after_reads"
            elif self.first_model_event is not None:
                stage = "timed_out_after_model_event"
            else:
                stage = "timed_out_before_first_event"
        elif self.structured_result is not None and not self.structured_result["valid"]:
            stage = "invalid_structured_result"
        elif not self.process_launched or self.non_error_model_items == 0:
            stage = "startup_failed"
        elif self.last_successful_read is not None:
            stage = "failed_after_reads"
        else:
            stage = "failed_after_model_event"
        return stage

    def _output_references(self) -> list[str]:
        files: list[str] = []
        if self.stdout_bytes > 0:
            files.append("stdout.txt")
        if self.stderr_bytes > 0:
            files.append("stderr.txt")
        return files

    def _finalize_error(
        self,
        status: str,
        stage: str,
        returncode: int | None,
    ) -> tuple[str | None, dict[str, Any] | None]:
        output_files = self._output_references()
        if stage == "invalid_structured_result":
            return _build_error_summary(
                stage, "structured_result", output_files, error_kind=self.structured_result_error_kind
            )
        if self.terminal_error_event is not None:
            return _build_error_summary(
                stage, self.terminal_error_event, output_files,
                known_diagnostic=self.terminal_error_diagnostic if status == "failed" else None,
            )
        if status != "failed":
            return None, None
        if self.last_stream_error_event is not None:
            return _build_error_summary(stage, self.last_stream_error_event, output_files)
        event_type = "process_exit" if self.process_launched else "pre_launch"
        return _build_error_summary(stage, event_type, output_files, returncode=returncode)

    def _compute_silent_tail(self, duration_seconds: float) -> float | None:
        if not self.live_observed or not self.process_launched:
            return None
        exit_offset = self.exited_offset if self.exited_offset is not None else duration_seconds
        if self.last_output is not None and self.last_output["offset_seconds"] is not None:
            return max(0.0, round(exit_offset - self.last_output["offset_seconds"], 6))
        return max(0.0, round(exit_offset - (self.launched_offset or 0.0), 6))

    def finalize(self, document: dict[str, Any]) -> dict[str, Any]:
        finished_at, live_duration = self._stamp(time.monotonic())
        status = str(document.get("status", "failed"))
        stage = self._classify_terminal_stage(status)
        raw_rc = document.get("returncode")
        returncode = raw_rc if type(raw_rc) is int else None
        terminal_error, error_reference = self._finalize_error(status, stage, returncode)
        launched_at = (
            (self.wall_start + timedelta(seconds=self.launched_offset)).isoformat()
            if self.live_observed and self.launched_offset is not None else None
        )
        timing_source = (
            "live_stream"
            if self.live_observed
            else ("pre_launch" if self.pre_launch_terminated else "post_run_fallback")
        )
        return {
            "schema_version": STAGE_TIMING_SCHEMA_VERSION,
            "kind": STAGE_TIMING_KIND,
            "timing_source": timing_source,
            "stage_durations_available": self.live_observed,
            "backend": self.backend,
            "mode": self.mode,
            "status": status,
            "returncode": returncode,
            "started_at": self.started_at,
            "finished_at": finished_at,
            "duration_seconds": live_duration if self.live_observed else None,
            "silent_tail_seconds": self._compute_silent_tail(live_duration),
            "terminal_stage": stage,
            "terminal_error": terminal_error,
            "error_reference": error_reference,
            "stages": {
                "startup": {
                    "at": self.started_at,
                    "offset_seconds": 0.0 if self.live_observed else None,
                    "process_launched": self.process_launched,
                    "process_launched_at": launched_at,
                    "process_launched_offset_seconds": self.launched_offset if self.live_observed else None,
                },
                "first_model_event": self.first_model_event,
                "last_successful_read": self.last_successful_read,
                "last_output": self.last_output,
                "structured_result": self.structured_result,
            },
            "events": {
                "stdout_lines": self.stdout_lines,
                "json_events": self.json_events,
                "non_error_model_items": self.non_error_model_items,
                "successful_reads": self.successful_reads,
                "successful_lists": self.successful_lists,
                "failed_reads": self.failed_reads,
                "in_progress_reads": len(self._in_progress_reads),
                "terminal_event": self.terminal_event,
            },
        }


def binding_for(project: dict, role: str) -> dict:
    if role not in ROLE_CAPABILITIES:
        raise ValueError(f"Unknown agent role: {role}")
    return components.resolve_binding(project, role)["binding"]


def validate_binding(role: str, binding: dict, *, formal: bool = False) -> None:
    layer_bindings.validate_agent_binding(role, binding, formal=formal)


def executable(binding: dict) -> str:
    return agent_backends.for_binding(binding).executable()


def available(binding: dict, cwd: Path) -> bool:
    return agent_backends.for_binding(binding).available(cwd)


def invocation_error(error: BaseException) -> str:
    """Keep our cleanup warning in the receipt without copying arbitrary exception notes."""
    if _CLEANUP_WARNING in getattr(error, "__notes__", ()):
        return f"{error}\n{_CLEANUP_WARNING}"
    return str(error)


def _cleanup_invocation(backend: AgentBackend, request: Invocation, outcome: dict | None) -> None:
    escaping = sys.exception()
    try:
        backend.cleanup_invocation(request)
    except Exception:
        # Keep the provider outcome and any original exception. Scratch can contain credentials.
        if outcome is not None:
            if outcome["status"] == "succeeded":
                outcome["status"] = "unknown"
            previous = outcome.get("error")
            outcome["error"] = f"{previous}\n{_CLEANUP_WARNING}" if previous else _CLEANUP_WARNING
        elif escaping is not None:
            escaping.add_note(_CLEANUP_WARNING)


def _apply_quota_classification(
    document: dict[str, Any],
    backend: AgentBackend,
    output: Path,
    request: Invocation,
    *,
    eligible: bool,
) -> None:
    diagnostic = classify_provider_quota_failure(backend, document, output, request, eligible=eligible)
    if diagnostic is None:
        return
    document["failure_kind"] = PROVIDER_QUOTA_EXHAUSTED
    document["failure_diagnostic"] = diagnostic
    document["error"] = (
        f"Provider quota exhausted ({diagnostic['backend']}, {diagnostic['signal']}): {diagnostic['excerpt']}"
    )


def invoke(binding: dict, role: str, prompt: str, cwd: Path, output: Path, timeout: float | None,
           schema: dict | None = None, *, env: dict | None = None,
           codex_options: list[str] | None = None, codex_bin: str = "codex", supervised: bool = False,
           codex_config: str | Path | None = None, mode: str = "native", task_mcp: dict | None = None,
           lock_fd: int | None = None, leaf_clock: LeafClock | None = None,
           session: dict | None = None, stop_requested=None, record_lifecycle: bool = False,
           deadline: float | None = None, on_start=None, observe_direct_child_start: bool = False,
           launch_prefix: list[str] | None = None, payload_executable: tuple[int, int] | None = None,
           allow_omitted_response: bool = False, inactivity_timeout: float | None = None,
           on_progress: Callable[[ProgressEvent], None] | None = None) -> dict:
    """Invoke the selected backend. Live progress subscribers run synchronously and must return promptly."""
    validate_binding(role, binding, formal=bool(schema))
    backend = agent_backends.for_binding(binding, {
        "codex": {"arguments": codex_options, "executable": codex_bin, "config": codex_config},
        "antigravity-cli": {"env": env},
        "pi": {"env": env},
    })
    if session is None:
        backend.check_invocation()
    else:
        backend.validate_session_configuration(session['configuration'], cwd)
    backend.check_mode(mode)
    if (mode in ("task-mcp", "workspace-task-mcp")) != (task_mcp is not None):
        raise ValueError("Task MCP mode requires its explicit per-call server configuration")
    protocol = output.with_name(output.name + ".protocol")
    protocol.mkdir(parents=True, exist_ok=False, mode=0o700)
    (protocol / "prompt.txt").write_text(prompt, encoding="utf-8", newline="\n")
    if schema:
        (protocol / "schema.json").write_text(json.dumps(schema), encoding="utf-8", newline="\n")
    if binding.get("reasoning_effort") == "persistent" and inactivity_timeout is None and not supervised:
        inactivity_timeout = timeout
    request = Invocation(role, prompt, cwd, protocol, timeout, schema, mode, task_mcp, session, leaf_clock)
    outcome = None
    try:
        outcome = _invoke_body(
            binding,
            backend,
            request,
            (
                output, env, supervised, lock_fd, stop_requested, record_lifecycle,
                deadline, on_start, observe_direct_child_start, launch_prefix,
                payload_executable, allow_omitted_response, inactivity_timeout, on_progress,
            ),
        )
        return outcome
    finally:
        _cleanup_invocation(backend, request, outcome)


def _termination_reason(document: dict, policy_stop: bool) -> TerminationReason:
    if document["status"] == "timed_out":
        return "timeout_inactivity" if document.get("timeout_reason") == "inactivity" else "timeout_wall"
    if policy_stop:
        return "policy_failed"
    if document["status"] == "succeeded":
        return "completed"
    return "cancelled" if document["status"] == "cancelled" else "failed"


def record_telemetry(document: dict, output: Path, backend: AgentBackend, *, policy_stop: bool = False) -> dict:
    reason = _termination_reason(document, policy_stop)
    receipt = asdict(backend.telemetry(output, reason, time.monotonic(), source=backend.binding["tool"]))
    document["telemetry"] = receipt
    try:
        raw = agent_sources.encode(receipt)
        protocol = output.with_name(output.name + ".protocol")
        if is_link(protocol):
            raise ValueError("Telemetry requires the original ordinary protocol directory")
        write_atomic_bytes(protocol / "telemetry.json", raw, mode=0o600, exclusive=True)
        document["telemetry_sha256"] = hashlib.sha256(raw).hexdigest()
    except (OSError, ValueError):
        # inspect_run reports the missing evidence separately from the process outcome.
        pass
    return document


def _validate_structured_result_flagged(
    result: Any,
    schema: dict[str, Any],
    *,
    allow_omitted_response: bool,
    failed_flag: list[bool],
) -> None:
    try:
        agent_definitions.validate_result(result, schema, allow_omitted_response=allow_omitted_response)
    except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
        failed_flag[0] = True
        raise


def result_json_diagnostic(error: json.JSONDecodeError) -> dict:
    return {"field": "result", "reason": "invalid_json", "line": error.lineno, "column": error.colno}


def _retain_rejected_json(protocol: Path, document: dict, error: MalformedResultJSON) -> None:
    """Keep bounded rejected bytes separate from any authorizing result.json."""
    with suppress(OSError, ValueError):
        raw = error.doc.encode()
        if len(raw) <= agent_definitions.MAX_RESULT_BYTES:
            write_atomic_bytes(protocol / "rejected-result.txt", raw, mode=0o600, exclusive=True)
            document.update(failure_kind=INVALID_RESULT_JSON, failure_diagnostic=result_json_diagnostic(error),
                            rejected_result_sha256=hashlib.sha256(raw).hexdigest())


def _invoke_body(
    binding: dict,
    backend: AgentBackend,
    request: Invocation,
    options: tuple[Any, ...],
) -> dict:
    protocol, timeout, schema, mode, session = (
        request.protocol, request.timeout, request.schema, request.mode, request.session,
    )
    (
        output, env, supervised, lock_fd, stop_requested, record_lifecycle,
        deadline, on_start, observe_direct_child_start, launch_prefix,
        payload_executable, allow_omitted_response, inactivity_timeout, on_progress,
    ) = options
    argv, stdin = backend.command(request)
    cwd = backend.invocation_cwd(request)
    if launch_prefix is not None:
        if session is None or on_start is None or payload_executable is None:
            raise ValueError('Protected launch requires one original native continuation and its payload witness')
        argv = [*launch_prefix, *argv]
    if stop_requested is not None and stop_requested():
        timing = build_pre_launch_stage_timing(binding["tool"], mode, "cancelled")
        return record_telemetry({
            'status': 'cancelled',
            'returncode': None,
            'error': 'Parent stopped before native spawn',
            'stage_timing': timing,
        }, output, backend)
    progress = _LiveProgress(output, backend, on_progress)
    tracker = _StageTimingTracker(binding["tool"], mode, progress, task_tools=request.task_tools)
    run_kwargs: dict[str, Any] = {
        "supervised": supervised,
        "command_record": protocol / "command.json" if mode != "native" or session is not None else None,
        "stream_observer": tracker,
    }
    optional = {
        "deadline": deadline, "inactivity_timeout": inactivity_timeout, "on_start": on_start,
        "payload_executable": payload_executable, "lock_fd": lock_fd,
        "poll_progress": progress.poll if progress.reader is not None else None,
    }
    run_kwargs.update((key, value) for key, value in optional.items() if value is not None)
    if observe_direct_child_start:
        run_kwargs["observe_direct_child_start"] = True
    if mode == "workspace-task-mcp" and not supervised and sys.platform == "linux":
        run_kwargs["record_leader"] = True
    policy_stop = False

    def stop_disallowed_tool_activity() -> bool:
        nonlocal policy_stop
        operator_stopped = stop_requested is not None and stop_requested()
        policy_stop = not operator_stopped and tracker.disallowed_tool_error is not None
        return bool(operator_stopped or policy_stop)

    if binding["tool"] == "antigravity-cli" and mode in ("text-only", "task-mcp"):
        run_kwargs["stop_requested"] = stop_disallowed_tool_activity
    elif stop_requested is not None:
        run_kwargs["stop_requested"] = stop_requested
    if record_lifecycle:
        run_kwargs["record_lifecycle"] = True
    document = processes.run(argv, cwd, output, timeout, stdin, env, **run_kwargs)
    _backfill_stage_timing(tracker, output, document)
    if document["status"] in ("succeeded", "failed") and tracker.disallowed_tool_error:
        policy_stop = True
    if policy_stop and document["status"] != "timed_out":
        document.update(status="failed", error=f"{tracker.disallowed_tool_error}. See native stdout.txt.")
    process_succeeded = document["status"] == "succeeded"
    schema_validation_failed = [False]
    if process_succeeded and schema:
        try:
            if stop_requested is not None and stop_requested():
                raise ValueError('Parent stopped before structured result synchronization')
            result = backend.read_result(output, request)
            _validate_structured_result_flagged(
                result,
                schema,
                allow_omitted_response=allow_omitted_response,
                failed_flag=schema_validation_failed,
            )
            content = json.dumps(result, ensure_ascii=False, sort_keys=True).encode()
            write_atomic_bytes(output / "result.json", content)
            if stop_requested is not None and stop_requested():
                raise ValueError('Parent stopped during structured result synchronization')
            result_digest = hashlib.sha256(content).hexdigest()
            document.update(result=str(output / "result.json"), result_sha256=result_digest)
            tracker.record_structured_result(True, result_bytes=len(content), result_sha256=result_digest)
        except (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError) as error:
            document.update(status="failed", error=f"Invalid structured agent result: {error}")
            tracker.record_structured_result(False, error_kind=type(error).__name__)
            if isinstance(error, MalformedResultJSON) and mode in ("text-only", "task-mcp"):
                _retain_rejected_json(protocol, document, error)
    elif process_succeeded and session is None:
        try:
            backend.validate_native_completion(output, request)
        except (OSError, ValueError, RecursionError) as error:
            document.update(status="failed", error=f"Invalid native agent result: {error}")
    if session is not None:
        try:
            document['native_session'] = backend.session_result(output, request, completed=document['status'] == 'succeeded')
            if document['status'] == 'succeeded' and schema is None:
                raw = (protocol / 'result.txt').read_bytes()
                if not raw.strip() or len(raw) > 8_388_608:
                    raise ValueError('Native session final message is empty or exceeds 8 MiB')
                raw.decode('utf-8')
                write_atomic_bytes(output / 'result.txt', raw)
                document.update(result=str(output / 'result.txt'), result_sha256=hashlib.sha256(raw).hexdigest())
        except (OSError, ValueError, TypeError, KeyError) as error:
            document['native_observation_error'] = str(error)
            if document['status'] == 'succeeded':
                document.update(status='failed', error=f'Invalid native session result: {error}')
    if process_succeeded:
        try:
            usage = backend.native_usage(protocol, mode)
        except (OSError, ValueError, RecursionError) as error:
            usage = {"available": False, **agent_sources.observation_failure(error)}
        if usage is not None:
            document["native_usage"] = usage
    _apply_quota_classification(
        document, backend, output, request,
        eligible=not policy_stop and not schema_validation_failed[0],
    )
    record_telemetry(document, output, backend, policy_stop=policy_stop)
    _publish_stage_timing(document, output, tracker)
    return document
