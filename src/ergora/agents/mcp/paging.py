"""Fit byte and line reads to the serialized response budget without splitting UTF-8."""

import base64
import json
from bisect import bisect_left
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypedDict

from ergora.agents.repository import git_blobs
from ergora.configuration import validation as contracts
from ergora.storage.assets import decode_utf8_prefix

_MAX_UNREAD_RANGES = 16


class ReadOptions(TypedDict, total=False):
    start_line: int | None
    end_line: int | None
    symbol: str | None


def evidence_labels(details: dict) -> dict:
    """Keep producer trust visible on both raw reads and derived query results."""
    return {k: details[k] for k in ("clipped", "provenance", "authority_effect", "untrusted_writer_submission") if k in details}


def _serialized_response_bytes(payload: dict) -> int:
    """Upper bound on MCP JSON tool-output UTF-8 byte length (matches compact wire format)."""
    return len(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def merge_byte_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not spans:
        return []
    merged = [min(spans)]
    for start, finish in sorted(spans)[1:]:
        prev_start, prev_finish = merged[-1]
        if start <= prev_finish:
            merged[-1] = (prev_start, max(prev_finish, finish))
        else:
            merged.append((start, finish))
    return merged


def _first_unread_offset(size: int, spans: list[tuple[int, int]]) -> int | None:
    if size == 0:
        return None if spans else 0
    cursor = 0
    for start, finish in spans:
        if start > cursor:
            return cursor
        cursor = max(cursor, finish)
    return cursor if cursor < size else None


def uncovered_spans(spans: list[tuple[int, int]], covered: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Subtract a merged subset of byte ranges from its merged superset."""
    remaining = iter(covered)
    current = next(remaining, None)
    missing = []
    for start, end in spans:
        while current is not None and current[0] < end:
            if current[0] > start:
                missing.append((start, current[0]))
            start = max(start, current[1])
            current = next(remaining, None)
        if start < end:
            missing.append((start, end))
    return missing


def bounded_unread(ranges: list[list[int]]) -> list[list[int]]:
    if len(ranges) > _MAX_UNREAD_RANGES:
        return [*ranges[:_MAX_UNREAD_RANGES - 1], [ranges[_MAX_UNREAD_RANGES - 1][0], ranges[-1][1]]]
    return ranges


def _unread_line_ranges(
    size: int,
    spans: list[tuple[int, int]],
    line_index: git_blobs._LineIndex,
    read_block: Callable[[int, int], bytes],
) -> list[list[int]]:
    missing = uncovered_spans([(0, size)], spans)
    if not missing:
        return []
    merged: list[list[int]] = []
    for start, finish in missing:
        first_line = line_index.line_at_offset(start, read_block)
        last_line = line_index.line_at_offset(finish - 1, read_block)
        if merged and first_line <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], last_line)
        else:
            merged.append([first_line, last_line])
    return bounded_unread(merged)


def _chunk_ends_line(chunk: bytes, end: int, size: int, next_byte: bytes) -> bool:
    return end == size or chunk.endswith(b"\n") or (chunk.endswith(b"\r") and next_byte != b"\n")


def _complete_line_ends(valid_bytes: bytes, offset: int, size: int, next_byte: bytes) -> list[int]:
    total = len(valid_bytes)
    ends = [
        match.end()
        for match in git_blobs._LINE_BREAK_RE.finditer(valid_bytes)
        if not (match.end() == total and valid_bytes.endswith(b"\r") and offset + total < size and next_byte == b"\n")
    ]
    if offset + total == size and (not ends or ends[-1] != total):
        ends.append(total)
    return ends


@dataclass(slots=True)
class _ReadContext:
    uri: str
    details: dict
    offset: int
    size: int
    window: bytes
    window_truncated: bool
    range_end: int | None
    peek_byte: bytes
    limit: int
    enforce_limit: bool
    snap_lines: bool
    line_index: git_blobs._LineIndex | None
    start_line_at_offset: int | None
    prior_spans: list[tuple[int, int]] | None
    read_block: Callable[[int, int], bytes]
    global_required_hint: Callable[[list[tuple[int, int]]], tuple[int, dict[str, Any] | None]] | None = None


def _read_payload(ctx: _ReadContext, chunk: bytes, *, binary: bool = False, line_truncated: bool = False) -> dict:
    end = ctx.offset + len(chunk)
    eof = end == ctx.size
    payload: dict[str, Any] = {
        "uri": ctx.uri,
        "sha256": ctx.details["sha256"],
        "size": ctx.size,
        **({k: ctx.details[k] for k in ("commit", "packet_sha256") if k in ctx.details}
           if ctx.details.get("kind") == "packet_file" else {}),
        **evidence_labels(ctx.details),
        "offset": ctx.offset,
        "encoding": "base64" if binary else "utf-8",
        "content": base64.b64encode(chunk).decode("ascii") if binary else chunk.decode("utf-8"),
        "next_offset": end if end < ctx.size else None,
        "start_line": None,
        "end_line": None,
        "total_lines": None,
        "next_line": None,
        "eof": eof,
    }
    if ctx.range_end is not None:
        payload["truncated"] = end < ctx.range_end
    if ctx.prior_spans is not None and ctx.line_index is not None:
        spans = merge_byte_spans([*ctx.prior_spans, (ctx.offset, end)])
        unread = _unread_line_ranges(ctx.size, spans, ctx.line_index, ctx.read_block)
        payload["unread_ranges"] = unread
        if ctx.global_required_hint is not None and (eof or not unread):
            remaining, next_req = ctx.global_required_hint(spans)
            payload["required_remaining"] = remaining
            payload["next_required"] = next_req
    if binary:
        return payload
    payload["total_lines"] = ctx.line_index.total_lines if ctx.line_index is not None else (0 if ctx.size == 0 else None)
    if chunk:
        start_line = ctx.start_line_at_offset
        end_line = (start_line + git_blobs.line_break_count(chunk[:-1], chunk[-1:])) if start_line is not None else None
        next_byte = ctx.window[len(chunk):len(chunk) + 1] if len(chunk) < len(ctx.window) else ctx.peek_byte
        ended_line = _chunk_ends_line(chunk, end, ctx.size, next_byte)
        payload["start_line"] = start_line
        payload["end_line"] = end_line
        if not eof and not line_truncated and ended_line and end_line is not None and ctx.line_index is not None:
            payload["next_line"] = end_line + 1
    if line_truncated:
        payload["line_truncated"] = True
    return payload


def _is_incomplete_utf8_start(window: bytes, lookahead: bytes = b"") -> bool:
    try:
        window.decode("utf-8")
    except UnicodeDecodeError as exc:
        if exc.reason != "unexpected end of data" or exc.start != 0 or exc.end != len(window):
            return False
        if not lookahead:
            return True
        combined = window + lookahead
        try:
            combined.decode("utf-8")
            return True
        except UnicodeDecodeError as next_exc:
            return next_exc.start > 0
    return False


def _promote_coverage_transition(ctx: _ReadContext, valid_bytes: bytes, line_ends: list[int], best_idx: int) -> int:
    if not ctx.prior_spans:
        return best_idx

    def fits(k: int) -> bool:
        return _serialized_response_bytes(_read_payload(ctx, valid_bytes[:line_ends[k - 1]])) <= ctx.limit

    for prior_start, _ in ctx.prior_spans:
        if prior_start <= ctx.offset:
            continue
        k = bisect_left(line_ends, prior_start - ctx.offset) + 1
        if best_idx < k <= len(line_ends) and fits(k):
            best_idx = k + _max_fitting(len(line_ends) - k, lambda delta, base=k: fits(base + delta))
    return best_idx


def _fit_utf8_chars(ctx: _ReadContext, text: str, *, line_truncated: bool) -> dict:
    lo = _max_fitting(
        len(text),
        lambda mid: _serialized_response_bytes(
            _read_payload(ctx, text[:mid].encode("utf-8"), line_truncated=line_truncated)
        ) <= ctx.limit,
    )
    if lo > 1 and lo < len(text) and text[lo - 1] == "\r" and text[lo] == "\n":
        lo -= 1
    fitted = _read_payload(ctx, text[:lo].encode("utf-8"), line_truncated=line_truncated)
    if (text and lo == 0) or _serialized_response_bytes(fitted) > ctx.limit:
        raise ValueError("Task MCP read response metadata exceeds response byte limit")
    return fitted


def _fit_snapped_utf8(ctx: _ReadContext, text: str, *, bounded: bool) -> dict:
    valid_bytes = text.encode("utf-8")
    tail_next = ctx.window[len(valid_bytes):len(valid_bytes) + 1] if len(valid_bytes) < len(ctx.window) else ctx.peek_byte
    line_ends = _complete_line_ends(valid_bytes, ctx.offset, ctx.size, tail_next)
    if line_ends:
        full_complete = _read_payload(ctx, valid_bytes[:line_ends[-1]])
        if not bounded or _serialized_response_bytes(full_complete) <= ctx.limit:
            return full_complete
        best_idx = _max_fitting(
            len(line_ends),
            lambda k: _serialized_response_bytes(_read_payload(ctx, valid_bytes[:line_ends[k - 1]])) <= ctx.limit,
        )
        best_idx = _promote_coverage_transition(ctx, valid_bytes, line_ends, best_idx)
        if best_idx > 0:
            return _read_payload(ctx, valid_bytes[:line_ends[best_idx - 1]])
    single_line = valid_bytes[:line_ends[0]] if line_ends else valid_bytes
    if len(single_line) > 1 and single_line.endswith(b"\r") and ctx.offset + len(single_line) < ctx.size:
        after = ctx.window[len(single_line):len(single_line) + 1] if len(single_line) < len(ctx.window) else ctx.peek_byte
        if after == b"\n":
            single_line = single_line[:-1]
    if not bounded:
        return _read_payload(ctx, single_line, line_truncated=True)
    return _fit_utf8_chars(ctx, single_line.decode("utf-8"), line_truncated=True)


def _fit_unsnapped_utf8(ctx: _ReadContext, *, bounded: bool, allow_trim: bool) -> dict | None:
    exact_text = decode_utf8_prefix(ctx.window, allow_tail_trim=False)
    if exact_text is not None:
        payload = _read_payload(ctx, ctx.window)
        if not bounded or _serialized_response_bytes(payload) <= ctx.limit:
            return payload
        return _fit_utf8_chars(ctx, exact_text, line_truncated=False)
    if bounded and _serialized_response_bytes(_read_payload(ctx, ctx.window, binary=True)) > ctx.limit:
        trimmed_text = decode_utf8_prefix(ctx.window, allow_tail_trim=allow_trim)
        if trimmed_text is not None:
            return _fit_utf8_chars(ctx, trimmed_text, line_truncated=False)
    return None


def _fit_binary_payload(ctx: _ReadContext, *, bounded: bool) -> dict:
    binary = _read_payload(ctx, ctx.window, binary=True)
    if not bounded or _serialized_response_bytes(binary) <= ctx.limit:
        return binary
    lo = _max_fitting(
        len(ctx.window),
        lambda mid: _serialized_response_bytes(_read_payload(ctx, ctx.window[:mid], binary=True)) <= ctx.limit,
    )
    fitted = _read_payload(ctx, ctx.window[:lo], binary=True)
    if (ctx.window and lo == 0) or _serialized_response_bytes(fitted) > ctx.limit:
        raise ValueError("Task MCP read response metadata exceeds response byte limit")
    return fitted


def _fit_read_payload(ctx: _ReadContext) -> dict:
    bounded = ctx.enforce_limit
    if not ctx.window:
        payload = _read_payload(ctx, b"")
        if bounded and _serialized_response_bytes(payload) > ctx.limit:
            raise ValueError("Task MCP read response metadata exceeds response byte limit")
        return payload
    allow_trim = ctx.window_truncated and (ctx.offset + len(ctx.window) < ctx.size)
    if ctx.snap_lines:
        text = decode_utf8_prefix(ctx.window, allow_tail_trim=allow_trim)
        if text is not None:
            return _fit_snapped_utf8(ctx, text, bounded=bounded)
    elif (fitted := _fit_unsnapped_utf8(ctx, bounded=bounded, allow_trim=allow_trim)) is not None:
        return fitted
    return _fit_binary_payload(ctx, bounded=bounded)


def _max_fitting(hi: int, pred) -> int:
    lo = 0
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if pred(mid):
            lo = mid
        else:
            hi = mid - 1
    return lo


def _resolve_line_range(
    line_index: git_blobs._LineIndex | None,
    start_line: int | None,
    end_line: int | None,
    read_block: Callable[[int, int], bytes],
) -> tuple[int, int, int | None]:
    if line_index is None:
        raise ValueError(
            "Line-addressed read is limited to resources up to 10 MiB; "
            "use offset/max_bytes or query() for larger external artifacts"
        )
    effective_start = 1 if start_line is None else start_line
    if line_index.total_lines == 0:
        if effective_start > 1:
            raise ValueError(f"Read start_line {effective_start} exceeds file line count (0)")
        return 0, 0, None
    if effective_start > line_index.total_lines:
        raise ValueError(f"Read start_line {effective_start} exceeds file line count ({line_index.total_lines})")
    byte_start = line_index.line_start_offset(effective_start, read_block)
    requested_end = (
        line_index.size
        if (end_line is None or end_line >= line_index.total_lines)
        else line_index.line_start_offset(end_line + 1, read_block)
    )
    return byte_start, requested_end, effective_start if requested_end > byte_start else None


def _validate_line_bounds(start_line: int | None, end_line: int | None) -> None:
    if start_line is not None:
        contracts.validate(start_line, {"type": "integer", "minimum": 1}, "Read start_line")
    if end_line is not None:
        contracts.validate(end_line, {"type": "integer", "minimum": 1}, "Read end_line")
    effective_start = 1 if start_line is None else start_line
    if end_line is not None and end_line < effective_start:
        raise ValueError(
            "Read end_line must be greater than or equal to start_line "
            f"(got start_line={effective_start}, end_line={end_line}; "
            "end_line is an inclusive 1-based ending line number, not a line count)"
        )


def _start_line_for_byte_offset(
    byte_start: int,
    size: int,
    line_index: git_blobs._LineIndex | None,
    read_block: Callable[[int, int], bytes],
) -> int | None:
    if byte_start == size:
        return None
    if line_index is not None:
        return line_index.line_at_offset(byte_start, read_block)
    return 1 if byte_start == 0 else None
