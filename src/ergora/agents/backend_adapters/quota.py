"""Narrow explicit provider quota / rate-limit and content-policy refusal classifiers."""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ergora.storage.assets import is_link

if TYPE_CHECKING:
    from ergora.agents.backend_adapters.base import AgentBackend, Invocation

PROVIDER_QUOTA_EXHAUSTED = "provider_quota_exhausted"
PROVIDER_CONTENT_POLICY_REJECTED = "provider_content_policy_rejected"
PROVIDER_FALLBACK_FAILURE_KINDS = frozenset({
    PROVIDER_QUOTA_EXHAUSTED,
    PROVIDER_CONTENT_POLICY_REJECTED,
})

_MAX_SCAN_BYTES = 262_144
_MAX_ARTIFACT_BYTES = 8 * 1024 * 1024
_MAX_EXCERPT_CHARS = 240
_MAX_JSON_DEPTH = 6

_STATUS_KEYS = ("status", "status_code", "http_status", "statusCode", "code")
_CODE_KEYS = ("code", "error_code", "type", "reason", "status", "grpc_status", "errorType", "subtype")
_MESSAGE_KEYS = ("message", "detail", "result", "text", "description", "error")
_NESTED_KEYS = ("error", "cause", "details", "errors", "reason", "result", "data", "payload")

_EXACT_QUOTA_CODES: dict[str, str] = {
    "insufficient_quota": "quota_exceeded",
    "quota_exceeded": "quota_exceeded",
    "quotaexceeded": "quota_exceeded",
    "billing_hard_limit_reached": "quota_exceeded",
    "resource_exhausted": "resource_exhausted",
    "rate_limit_exceeded": "rate_limit_exceeded",
    "rate_limit_error": "rate_limit_exceeded",
    "ratelimitexceeded": "rate_limit_exceeded",
    "too_many_requests": "rate_limit_exceeded",
    "usage_limit_reached": "usage_limit",
    "usage_limit_exceeded": "usage_limit",
}

_AUTH_ERROR_CODES = frozenset({
    "authentication_error",
    "forbidden",
    "invalid_api_key",
    "permission_denied",
    "permission_error",
    "unauthorized",
})

_PROVIDER_TRACEBACK_EXCEPTIONS = frozenset({
    "APIStatusError",
    "ClientResponseError",
    "HTTPStatusError",
    "QuotaExceededError",
    "RateLimitError",
    "ResourceExhausted",
    "ResourceExhaustedError",
    "TooManyRequestsError",
})

_CONTENT_POLICY_TRACEBACK_EXCEPTIONS = _PROVIDER_TRACEBACK_EXCEPTIONS | frozenset({
    "BadRequestError",
})

_EXACT_CONTENT_POLICY_CODES: dict[str, str] = {
    "content_policy_violation": "content_policy_violation",
    "content_filter": "content_filter",
    "content_filtered": "content_filter",
    "content_blocked": "content_filter",
    "prohibited_content": "content_filter",
    "safety_policy": "safety_policy",
    "safety_policy_violation": "safety_policy",
    "safety_violation": "safety_policy",
    "safety_filter": "safety_policy",
    "safety_block": "safety_policy",
    "usage_policy_violation": "content_policy_violation",
    "policy_violation": "content_policy_violation",
    "responsible_ai_policy_violation": "safety_policy",
    "cybersecurity_policy_violation": "cybersecurity",
    "cybersecurity_violation": "cybersecurity",
    "cybersecurity_block": "cybersecurity",
}

_CONTENT_POLICY_TEXT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "content_policy_violation",
        re.compile(
            r"\bcontent\s+policy\s+violation\b"
            r"|\bviolat(?:es?|ed|ing)\s+(?:our\s+|the\s+)?(?:content|usage|safety|acceptable\s+use)\s+polic(?:y|ies)\b"
            r"|\b(?:rejected|blocked|refused|flagged|denied)\s+(?:by|due\s+to|under|for|as\s+a\s+result\s+of)\s+"
            r"(?:our\s+|the\s+)?(?:content|usage|safety)\s+polic(?:y|ies)\b"
            r"|\b(?:(?:error_)?code|reason)\s*[:=]\s*['\"]?(?:content_policy_violation|usage_policy_violation)['\"]?(?![\w./-])",
            re.IGNORECASE,
        ),
    ),
    (
        "content_filter",
        re.compile(
            r"\b(?:content|prompt|request|response|output|message)\s+(?:was\s+|has\s+been\s+)?(?:flagged|filtered|blocked)\b"
            r"[^.\n]{0,64}\b(?:policy|policies|safety|moderation|cybersecurity|content\s+filter|safety\s+filter|harmful|abuse|prohibited)\b"
            r"|\b(?:content|prompt)\s+(?:was\s+|has\s+been\s+)?flagged\b"
            r"|\bblocked\s+by\s+(?:our\s+|the\s+)?(?:content|safety)\s+filter\b"
            r"|\btriggered\s+(?:our\s+|the\s+)?(?:content|safety)\s+filter\b"
            r"|\b(?:(?:error_)?code|reason)\s*[:=]\s*['\"]?(?:content_filter|content_filtered|prohibited_content)['\"]?(?![\w./-])",
            re.IGNORECASE,
        ),
    ),
    (
        "cybersecurity",
        re.compile(
            r"\b(?:rejected|blocked|refused|flagged|limited|restricted|denied)\b[^.\n]{0,80}\bcybersecurity\b"
            r"|\bcybersecurity\b[^.\n]{0,80}\b(?:rejected|blocked|refused|flagged|limited|restricted|denied|refusal|safeguards?\s+(?:triggered|blocked|rejected))\b"
            r"|\b(?:(?:error_)?code|reason)\s*[:=]\s*['\"]?(?:cybersecurity_policy_violation|cybersecurity_violation|cybersecurity_block)['\"]?(?![\w./-])",
            re.IGNORECASE,
        ),
    ),
    (
        "safety_policy",
        re.compile(
            r"\b(?:rejected|blocked|refused|limited|flagged|denied)\b[^.\n]{0,64}\b(?:safety\s+(?:system|reasons?|policy|policies|filter|guidelines|safeguards?))\b"
            r"|\b(?:safety\s+(?:system|filter|policy|policies|safeguards?))\b[^.\n]{0,64}\b(?:rejected|blocked|refused|flagged|triggered|denied)\b"
            r"|\b(?:(?:error_)?code|reason)\s*[:=]\s*['\"]?(?:safety_policy|safety_policy_violation|responsible_ai_policy_violation)['\"]?(?![\w./-])",
            re.IGNORECASE,
        ),
    ),
)

_TRACEBACK_LINE_RE = re.compile(r'^\s*File "[^"]+", line \d+', re.MULTILINE)
_COL0_EXCEPTION_LINE_RE = re.compile(r"^(?:[A-Za-z_][A-Za-z0-9_.]*\.)?([A-Za-z_][A-Za-z0-9_]*)(?::|\s|$)")
_PYTEST_FAILURE_RE = re.compile(
    r"^\s*(?:FAILED\s+\S+|E\s+(?:assert\b|[A-Za-z_][A-Za-z0-9_.]*Error\b)|=+\s*FAILURES\s*=+)"
    r"|^\s*AssertionError(?::|\s|$)",
    re.MULTILINE,
)
_DISK_QUOTA_RE = re.compile(
    r"\b(?:disk|file\s*system|filesystem|storage|inode|user|group|project)\s+quota\b"
    r"|\bquota\s+exceeded\s+on\s+(?:disk|filesystem|volume|device)\b"
    r"|\berrno\s*122\b"
    r"|\bedquot\b",
    re.IGNORECASE,
)
_EXIT_CODE_429_RE = re.compile(
    r"\b(?:exit(?:ed)?(?:\s+with)?(?:\s+(?:status|code))?|return(?:ed)?(?:\s+(?:status|code))?|"
    r"terminated\s+with(?:\s+exit)?(?:\s+(?:status|code))?)\s*[:=]?\s*429\b",
    re.IGNORECASE,
)
_AUTH_ERROR_RE = re.compile(
    r"\bhttp(?:/\d(?:\.\d)?)?\s+(?:401|403)\b"
    r"|\b(?:401\s+unauthorized|403\s+forbidden)\b"
    r"|\b(?:http[\s_]+status|status(?:[\s_]+code)?|error(?:[\s_]+code)?|code)[\s:=]+(?:401|403)\b"
    r"|\binvalid_api_key\b"
    r"|\bauthentication[_ ](?:failed|error)\b"
    r"|\bpermission[_ ]denied\b",
    re.IGNORECASE,
)

_DIAGNOSTIC_PAYLOAD_KEYS = (
    "error",
    "message",
    "detail",
    "details",
    "errors",
    "reason",
    "cause",
    "data",
    "payload",
    "description",
    "type",
    "code",
    "status_code",
    "error_code",
    "http_status",
    "statusCode",
    "grpc_status",
    "errorType",
    "subtype",
)

_QUOTA_TEXT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "usage_limit",
        re.compile(
            r"\byou(?:'|\u2019)?ve hit (?:your |the )?(?:usage|rate|plan|weekly|daily|hourly) limit\b"
            r"|\bhit (?:your |the )?(?:usage|rate|plan|weekly|daily|hourly) limit\b"
            r"|\b(?:have\s+)?reached (?:your |the )?(?:current )?"
            r"(?:usage|rate|plan|monthly|weekly|daily|hourly|spending|credit|billing)\s+limit\b"
            r"|\b(?:have\s+)?reached (?:your |the )?(?:current )?"
            r"(?:usage|rate|plan|monthly|weekly|daily|hourly|spending|credit|billing)"
            r"(?:\s+(?!storage\b|disk\b|drive\b|file\b|filesystem\b|inode\b)[A-Za-z0-9._-]+){0,4}\s+allowance\b"
            r"|\b(?:usage|spending|credit|billing|plan|token|request|message) limit "
            r"(?:has been )?(?:reached|exceeded|hit|exhausted)\b"
            r"|\bexceeded (?:your |the )?(?:current )?(?:usage|rate|token|spending|plan) limit\b",
            re.IGNORECASE,
        ),
    ),
    (
        "quota_exceeded",
        re.compile(
            r"\binsufficient_quota\b"
            r"|\bquota[_ ]exceeded\b"
            r"|\bexceeded (?:your |the )?(?:current )?quota\b"
            r"|\bexhausted (?:your |the )?(?:current )?quota\b"
            r"|\bquota (?:has been )?(?:exhausted|depleted|reached|exceeded)\b"
            r"|\bout of quota\b"
            r"|\bno quota remaining\b"
            r"|\bbilling_hard_limit_reached\b"
            r"|\bcredit balance is too low\b"
            r"|\b(?:http(?:/\d(?:\.\d)?)?\s+)?402\b[^.\n]{0,80}\b(?:quota|credits?|prepayment|billing|payment required)\b"
            r"|\bprepayment credits (?:are |have been )?(?:depleted|exhausted)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "resource_exhausted",
        re.compile(r"\bresource_exhausted\b", re.IGNORECASE),
    ),
    (
        "rate_limit_exceeded",
        re.compile(
            r"\brate_limit_(?:exceeded|error)\b"
            r"|\brate limits? (?:has been |have been )?(?:reached|exceeded|hit)\b"
            r"|\btoo many requests\b",
            re.IGNORECASE,
        ),
    ),
    (
        "http_429",
        re.compile(
            r"(?:\bhttp(?:/\d(?:\.\d)?)?\s+|\bstatus(?:\s+code)?[\s:=]+|\berror(?:\s+code)?[\s:=]+|\bcode[\s:=]+)429\b"
            r"|\b429\s+(?:too many requests|rate[_ ]limit|resource_exhausted|quota)\b",
            re.IGNORECASE,
        ),
    ),
)


def sanitize_excerpt(raw: str) -> str:
    cleaned = " ".join(raw.split())
    if len(cleaned) <= _MAX_EXCERPT_CHARS:
        return cleaned
    return cleaned[: _MAX_EXCERPT_CHARS - 3].rstrip() + "..."


def _open_regular_readonly(path: Path) -> tuple[int, os.stat_result] | None:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        if is_link(path):
            return None
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return None
        return fd, st
    except OSError:
        os.close(fd)
        return None


def read_bounded_tail(path: Path, max_bytes: int = _MAX_SCAN_BYTES) -> bytes | None:
    """Safely read up to the trailing ``max_bytes`` of a regular non-link file."""
    opened = _open_regular_readonly(path)
    if opened is None:
        return None
    fd, st = opened
    try:
        with os.fdopen(fd, "rb") as stream:
            truncated = st.st_size > max_bytes
            if truncated:
                stream.seek(st.st_size - max_bytes)
            raw = stream.read(max_bytes)
    except OSError:
        return None
    if truncated:
        newline = raw.find(b"\n")
        return raw[newline + 1 :] if newline >= 0 else raw
    return raw


def read_bounded_file(path: Path, max_bytes: int = _MAX_ARTIFACT_BYTES) -> bytes | None:
    """Safely read an entire regular non-link file up to ``max_bytes`` from byte 0."""
    opened = _open_regular_readonly(path)
    if opened is None:
        return None
    fd, st = opened
    try:
        with os.fdopen(fd, "rb") as stream:
            if st.st_size > max_bytes:
                return None
            raw = stream.read(max_bytes + 1)
    except OSError:
        return None
    return None if len(raw) > max_bytes else raw


def iter_json_lines(raw: bytes) -> list[dict[str, Any]]:
    """Decode newline-delimited JSON objects, ignoring non-JSON or malformed lines."""
    events: list[dict[str, Any]] = []
    for line in raw.splitlines():
        text = line.decode("utf-8", errors="replace").strip()
        if not text.startswith("{"):
            continue
        try:
            parsed = json.loads(text)
        except (ValueError, RecursionError):
            continue
        if isinstance(parsed, dict):
            events.append(parsed)
    return events


_MAX_EXCEPTION_CONTINUATION_LINES = 8


def _extract_traceback_exception_block(text: str) -> tuple[str, str] | None:
    lines = text.splitlines()
    last_anchor = -1
    for idx, line in enumerate(lines):
        if "Traceback (most recent call last):" in line or _TRACEBACK_LINE_RE.match(line):
            last_anchor = idx
    if last_anchor < 0:
        return None
    for start, line in enumerate(lines[last_anchor + 1 :], start=last_anchor + 1):
        if not line.strip() or line[0].isspace():
            continue
        block = [line]
        for cont in lines[start + 1 : start + 1 + _MAX_EXCEPTION_CONTINUATION_LINES]:
            if not cont.strip() or "Traceback (most recent call last):" in cont or _TRACEBACK_LINE_RE.match(cont):
                break
            block.append(cont)
        return line, "\n".join(block)
    return None


def _filter_non_provider_text(text: str) -> str:
    kept: list[str] = []
    for line in text.splitlines():
        if _DISK_QUOTA_RE.search(line):
            continue
        kept.append(_EXIT_CODE_429_RE.sub("", line))
    return "\n".join(kept)


def _matched_line(text: str, start: int) -> str:
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", start)
    segment = text[line_start:] if line_end < 0 else text[line_start:line_end]
    return sanitize_excerpt(segment) or sanitize_excerpt(text)


def match_quota_text(text: str) -> tuple[str, str] | None:
    """Match an explicit provider quota/usage-limit/rate-limit signal in error text."""
    filtered = _filter_non_provider_text(text)
    if not filtered.strip() or _AUTH_ERROR_RE.search(filtered):
        return None
    for signal, pattern in _QUOTA_TEXT_PATTERNS:
        found = pattern.search(filtered)
        if found is not None:
            return signal, _matched_line(filtered, found.start())
    return None


def match_content_policy_text(text: str) -> tuple[str, str] | None:
    """Match an explicit provider content-policy or safety-filter refusal signal in error text."""
    if not text.strip() or _AUTH_ERROR_RE.search(text):
        return None
    for signal, pattern in _CONTENT_POLICY_TEXT_PATTERNS:
        found = pattern.search(text)
        if found is not None:
            return signal, _matched_line(text, found.start())
    return None


def _extract_record_message(record: dict[str, Any]) -> str:
    for key in _MESSAGE_KEYS:
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return sanitize_excerpt(value)
    return sanitize_excerpt(json.dumps(record, ensure_ascii=False, sort_keys=True))


def _has_nonempty_value(value: object) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return value not in (None, [], {})


def has_diagnostic_payload(record: dict[str, Any]) -> bool:
    """Return True when a terminal result/reason envelope carries concrete error diagnostic fields."""
    if any(_has_nonempty_value(record.get(key)) for key in _DIAGNOSTIC_PAYLOAD_KEYS):
        return True
    if any(isinstance(record.get(key), str) and record[key].strip() for key in ("response", "text")):
        return True
    status = record.get("status")
    if type(status) is int:
        return True
    return (
        match_quota_record(record) is not None
        or match_content_policy_record(record) is not None
        or has_auth_error_record(record)
    )


def _is_auth_error_record(record: dict[str, Any]) -> bool:
    for key in _STATUS_KEYS:
        raw = record.get(key)
        if (type(raw) is int and raw in (401, 403)) or (isinstance(raw, str) and raw.strip() in ("401", "403")):
            return True
    for key in _CODE_KEYS:
        raw = record.get(key)
        if isinstance(raw, str) and raw.strip().lower() in _AUTH_ERROR_CODES:
            return True
    return any(
        isinstance(raw, str) and bool(_AUTH_ERROR_RE.search(raw))
        for key in _MESSAGE_KEYS
        if (raw := record.get(key)) is not None
    )


def has_auth_error_record(record: object, depth: int = 0) -> bool:
    if depth > _MAX_JSON_DEPTH or record is None:
        return False
    if isinstance(record, list):
        return any(has_auth_error_record(item, depth + 1) for item in record)
    if not isinstance(record, dict):
        return False
    if _is_auth_error_record(record):
        return True
    return any(
        has_auth_error_record(record.get(key), depth + 1)
        for key in _NESTED_KEYS
        if isinstance(record.get(key), dict | list)
    )


_BILLING_OR_QUOTA_HINT_RE = re.compile(
    r"\b(?:quota|credits?|prepayment|billing|payment required)\b",
    re.IGNORECASE,
)


def _match_structured_fields(record: dict[str, Any]) -> tuple[str, str] | None:
    for key in _CODE_KEYS:
        raw = record.get(key)
        if isinstance(raw, str):
            signal = _EXACT_QUOTA_CODES.get(raw.strip().lower())
            if signal is not None:
                return signal, _extract_record_message(record)
    for key in _STATUS_KEYS:
        raw = record.get(key)
        if (type(raw) is int and raw == 429) or (isinstance(raw, str) and raw.strip() == "429"):
            return "http_429", _extract_record_message(record)
        if (type(raw) is int and raw == 402) or (isinstance(raw, str) and raw.strip() == "402"):
            message = _extract_record_message(record)
            if not message or _BILLING_OR_QUOTA_HINT_RE.search(message):
                return "quota_exceeded", message
    return None


def _match_dict_record(record: dict[str, Any], depth: int) -> tuple[str, str] | None:
    if has_auth_error_record(record, depth):
        return None
    direct = _match_structured_fields(record)
    if direct is not None:
        return direct
    for key in _MESSAGE_KEYS:
        value = record.get(key)
        if isinstance(value, str):
            found = match_quota_text(value)
            if found is not None:
                return found
    for key in _NESTED_KEYS:
        nested = record.get(key)
        if isinstance(nested, dict | list):
            found = match_quota_record(nested, _depth=depth + 1)
            if found is not None:
                return found
    return None


def match_quota_record(record: object, *, _depth: int = 0) -> tuple[str, str] | None:
    """Match an explicit provider quota signal inside a structured error record."""
    if _depth > _MAX_JSON_DEPTH or record is None:
        return None
    if isinstance(record, str):
        return match_quota_text(record)
    if isinstance(record, list):
        for item in record:
            found = match_quota_record(item, _depth=_depth + 1)
            if found is not None:
                return found
        return None
    if isinstance(record, dict):
        return _match_dict_record(record, _depth)
    return None


def _match_content_policy_structured_fields(record: dict[str, Any]) -> tuple[str, str] | None:
    for key in _CODE_KEYS:
        raw = record.get(key)
        if isinstance(raw, str):
            signal = _EXACT_CONTENT_POLICY_CODES.get(raw.strip().lower())
            if signal is not None:
                return signal, _extract_record_message(record)
    return None


def _match_content_policy_dict(record: dict[str, Any], depth: int) -> tuple[str, str] | None:
    if has_auth_error_record(record, depth):
        return None
    direct = _match_content_policy_structured_fields(record)
    if direct is not None:
        return direct
    for key in _MESSAGE_KEYS:
        value = record.get(key)
        if isinstance(value, str):
            found = match_content_policy_text(value)
            if found is not None:
                return found
    for key in _NESTED_KEYS:
        nested = record.get(key)
        if isinstance(nested, dict | list):
            found = match_content_policy_record(nested, _depth=depth + 1)
            if found is not None:
                return found
    return None


def match_content_policy_record(record: object, *, _depth: int = 0) -> tuple[str, str] | None:
    """Match an explicit provider content-policy refusal signal inside a structured error record."""
    if _depth > _MAX_JSON_DEPTH or record is None:
        return None
    if isinstance(record, str):
        return match_content_policy_text(record)
    if isinstance(record, list):
        for item in record:
            found = match_content_policy_record(item, _depth=_depth + 1)
            if found is not None:
                return found
        return None
    if isinstance(record, dict):
        return _match_content_policy_dict(record, _depth)
    return None


def _build_diagnostic(
    backend: AgentBackend,
    signal: str,
    source: str,
    excerpt: str,
    *,
    kind: str = PROVIDER_QUOTA_EXHAUSTED,
) -> dict[str, Any]:
    raw_model = backend.binding.get("model")
    model = raw_model if isinstance(raw_model, str) and raw_model.strip() else None
    return {
        "kind": kind,
        "backend": str(backend.binding["tool"]),
        "model": model,
        "signal": signal,
        "source": source,
        "excerpt": sanitize_excerpt(excerpt),
    }


def _classify_stderr(output: Path) -> tuple[str, str] | None:
    raw = read_bounded_tail(output / "stderr.txt")
    if not raw:
        return None
    text = raw.decode("utf-8", errors="replace")
    if not text.strip() or _PYTEST_FAILURE_RE.search(text):
        return None
    if "Traceback (most recent call last):" in text or _TRACEBACK_LINE_RE.search(text):
        extracted = _extract_traceback_exception_block(text)
        if extracted is None:
            return None
        header_line, block_text = extracted
        match = _COL0_EXCEPTION_LINE_RE.match(header_line)
        if match is None or match.group(1) not in _PROVIDER_TRACEBACK_EXCEPTIONS:
            return None
        return match_quota_text(block_text)
    return match_quota_text(text)


def _classify_content_policy_stderr(output: Path) -> tuple[str, str] | None:
    raw = read_bounded_tail(output / "stderr.txt")
    if not raw:
        return None
    text = raw.decode("utf-8", errors="replace")
    if not text.strip() or _PYTEST_FAILURE_RE.search(text):
        return None
    if "Traceback (most recent call last):" in text or _TRACEBACK_LINE_RE.search(text):
        extracted = _extract_traceback_exception_block(text)
        if extracted is None:
            return None
        header_line, block_text = extracted
        match = _COL0_EXCEPTION_LINE_RE.match(header_line)
        if match is None or match.group(1) not in _CONTENT_POLICY_TRACEBACK_EXCEPTIONS:
            return None
        return match_content_policy_text(block_text)
    return match_content_policy_text(text)


def _match_protocol_records(records: list[dict[str, Any]]) -> tuple[str, str] | None:
    if any(has_auth_error_record(record) for record in records):
        return None
    for record in records:
        matched = match_quota_record(record)
        if matched is not None:
            return matched
    return None


def _match_content_policy_protocol_records(records: list[dict[str, Any]]) -> tuple[str, str] | None:
    if any(has_auth_error_record(record) for record in records):
        return None
    for record in records:
        matched = match_content_policy_record(record)
        if matched is not None:
            return matched
    return None


def classify_provider_quota_failure(
    backend: AgentBackend,
    document: dict[str, Any],
    output: Path,
    request: Invocation,
    *,
    eligible: bool = True,
) -> dict[str, Any] | None:
    """Return structured quota diagnostics only for explicit provider quota/rate-limit failures."""
    if not eligible or document.get("status") != "failed" or document.get("returncode") is None:
        return None
    if backend.provider_completed_turn(output, request):
        return None
    terminal = backend.provider_terminal_error_records(output, request)
    if terminal:
        matched = _match_protocol_records(terminal)
        return _build_diagnostic(backend, matched[0], "protocol", matched[1]) if matched is not None else None
    protocol_records = backend.provider_error_records(output, request)
    if any(has_auth_error_record(record) for record in protocol_records):
        return None
    matched = _match_protocol_records(protocol_records)
    if matched is not None:
        return _build_diagnostic(backend, matched[0], "protocol", matched[1])
    stderr_match = _classify_stderr(output)
    if stderr_match is not None:
        return _build_diagnostic(backend, stderr_match[0], "stderr", stderr_match[1])
    return None


def classify_provider_content_policy_failure(
    backend: AgentBackend,
    document: dict[str, Any],
    output: Path,
    request: Invocation,
    *,
    eligible: bool = True,
) -> dict[str, Any] | None:
    """Return structured diagnostics only for explicit provider-channel content-policy refusals."""
    if not eligible or document.get("status") != "failed" or document.get("returncode") is None:
        return None
    if backend.provider_completed_turn(output, request):
        return None
    terminal = backend.provider_terminal_error_records(output, request)
    if terminal:
        matched = _match_content_policy_protocol_records(terminal)
        if matched is None:
            return None
        return _build_diagnostic(
            backend, matched[0], "protocol", matched[1], kind=PROVIDER_CONTENT_POLICY_REJECTED,
        )
    protocol_records = backend.provider_error_records(output, request)
    if any(has_auth_error_record(record) for record in protocol_records):
        return None
    matched = _match_content_policy_protocol_records(protocol_records)
    if matched is not None:
        return _build_diagnostic(
            backend, matched[0], "protocol", matched[1], kind=PROVIDER_CONTENT_POLICY_REJECTED,
        )
    stderr_match = _classify_content_policy_stderr(output)
    if stderr_match is not None:
        return _build_diagnostic(
            backend, stderr_match[0], "stderr", stderr_match[1], kind=PROVIDER_CONTENT_POLICY_REJECTED,
        )
    return None
