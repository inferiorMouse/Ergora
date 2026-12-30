"""Host-private disposable numeric observations for passive full-surface telemetry.

All records contain bounded identifiers, numeric counters, and closed enums ONLY —
zero raw task text, completions, queries, commands, user paths, or secrets.
Every write and read walks descendants from the pinned state root via O_NOFOLLOW
directory descriptors (never following symlinks out of state home), uses non-fsync
disposable atomic publication, and provides a bounded non-blocking background handoff
so optional telemetry never stalls or expires a timed dispatch path.
"""

from __future__ import annotations

import atexit
import hashlib
import math
import os
import re
import stat
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ergora.configuration import catalog
from ergora.identity import canonical_json_bytes, sha256
from ergora.storage import assets

SCHEMA_VERSION = 1
MAX_FACT_BYTES = 65_536
_MAX_INT = 10**12
_MAX_POINTERS = 32
_MAX_SECTIONS = 32
_MAX_SKILLS = 64
_MAX_STANDALONE_NODES = 128
_ASYNC_QUEUE_MAX = 256

ORIGINS = frozenset({"autopilot", "standalone_graph", "standalone_agent"})
RENDER_PATHS = frozenset({"ordinary", "shared_prefix", "shared_prefix_compact", "workflow_port"})
PROMPT_SECTIONS = (
    "workflow_instructions",
    "agent_instructions",
    "inline_skills",
    "indexed_skills",
    "context",
    "shared_task",
    "projection_checklist",
    "evidence",
    "advice",
    "workbench",
    "retry",
    "feedback",
    "framing",
)
_PROMPT_SECTION_SET = frozenset(PROMPT_SECTIONS)
KNOWLEDGE_KINDS = frozenset({"lesson", "shared_case"})
SKILL_DELIVERIES = frozenset({"inline", "indexed", "inline_and_indexed"})
STANDALONE_KINDS = frozenset({"graph", "agent"})
_STANDALONE_STATUSES = frozenset({
    "succeeded", "failed", "timed_out", "cancelled", "incomplete",
    "awaiting_route", "awaiting_route_decision",
    "not_recorded", "not_dispatched", "attempted", "unknown", "running", "preparing",
})
_STANDALONE_NODE_KINDS = frozenset({
    "agent", "tool", "join", "choose-agent", "verify-fixed-check", "workflow",
})
_STANDALONE_ROLES = frozenset(catalog.ROLE_CAPABILITIES) | frozenset({
    "proposer", "supervisor", "analyst",
    "agent", "tool", "join", "choose-agent", "verify-fixed-check",
})

_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_HEX16_RE = re.compile(r"^[0-9a-f]{16}$")
_NODE_PATH_RE = re.compile(r"^root(?:/[A-Za-z0-9][A-Za-z0-9_-]{0,63}){0,15}$")
_MATCH_REASON_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_LESSON_URI_RE = re.compile(r"^memory://([A-Za-z0-9][A-Za-z0-9._:-]{0,63})/([A-Za-z0-9][A-Za-z0-9._:-]{0,127})/([1-9][0-9]{0,8})$")
_SHARED_CASE_URI_RE = re.compile(r"^shared-case://([a-z0-9]+(?:-[a-z0-9]+)*)/([1-9][0-9]{0,8})$")
_CAPABILITY_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")

_QUEUE_COND = threading.Condition()
_PENDING_ITEMS: deque[Callable[[], None]] = deque()
_IN_FLIGHT = 0
_WORKER_THREAD: threading.Thread | None = None
_ATEXIT_REGISTERED = False


def _start_worker_locked() -> None:
    global _WORKER_THREAD, _ATEXIT_REGISTERED
    if _WORKER_THREAD is not None and _WORKER_THREAD.is_alive():
        return

    def _loop() -> None:
        global _IN_FLIGHT
        while True:
            with _QUEUE_COND:
                while not _PENDING_ITEMS:
                    _QUEUE_COND.wait()
                task = _PENDING_ITEMS.popleft()
                _IN_FLIGHT += 1
            try:
                with suppress(Exception):
                    task()
            finally:
                with _QUEUE_COND:
                    _IN_FLIGHT -= 1
                    if not _PENDING_ITEMS and _IN_FLIGHT == 0:
                        _QUEUE_COND.notify_all()

    _WORKER_THREAD = threading.Thread(target=_loop, name="ergora-surface-facts", daemon=True)
    _WORKER_THREAD.start()
    if not _ATEXIT_REGISTERED:
        atexit.register(flush_pending, 0.5)
        _ATEXIT_REGISTERED = True


def has_queue_capacity() -> bool:
    """Fast non-blocking check before building optional observation snapshots."""
    with _QUEUE_COND:
        return len(_PENDING_ITEMS) < _ASYNC_QUEUE_MAX


def enqueue_best_effort(fn: Callable[[], None]) -> bool:
    """Enqueue optional observation work non-blockingly; drop cleanly under pressure."""
    try:
        with _QUEUE_COND:
            if len(_PENDING_ITEMS) >= _ASYNC_QUEUE_MAX:
                return False
            _PENDING_ITEMS.append(fn)
            _start_worker_locked()
            _QUEUE_COND.notify()
            return True
    except (RuntimeError, OSError):
        return False


def flush_pending(timeout: float = 0.5) -> bool:
    """Wait boundedly for already-enqueued disposable writes without spawning threads."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    with _QUEUE_COND:
        while _PENDING_ITEMS or _IN_FLIGHT > 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            _QUEUE_COND.wait(timeout=remaining)
        return True


def project_digest(project: str) -> str:
    if not isinstance(project, str) or not project:
        raise ValueError("Project identifier must be a non-empty string")
    return hashlib.sha256(project.encode("utf-8")).hexdigest()[:16]


def _safe_segment(value: object, label: str) -> str:
    if not isinstance(value, str) or _SAFE_SEGMENT_RE.fullmatch(value) is None:
        raise ValueError(f"Invalid {label}")
    return value


def _bounded_identifier(value: object, label: str, *, allow_none: bool = False) -> str | None:
    if value is None and allow_none:
        return None
    if not isinstance(value, str) or ".." in value or _IDENTIFIER_RE.fullmatch(value) is None:
        raise ValueError(f"Invalid {label}")
    return value


def _validate_knowledge_uri(
    kind: str,
    item_id: str,
    revision: int,
    uri: object,
    *,
    expected_project: str | None = None,
) -> str:
    if not isinstance(uri, str):
        raise ValueError("Invalid delivered lesson URI")
    if kind == "shared_case":
        match = _SHARED_CASE_URI_RE.fullmatch(uri)
        if match is None or match.group(1) != item_id or int(match.group(2)) != revision:
            raise ValueError("Delivered shared-case URI disagrees with id or revision")
        return uri
    match = _LESSON_URI_RE.fullmatch(uri)
    if (
        match is None
        or ".." in match.group(1)
        or ".." in match.group(2)
        or (expected_project is not None and match.group(1) != expected_project)
        or match.group(2) != item_id
        or int(match.group(3)) != revision
    ):
        raise ValueError("Delivered lesson URI disagrees with project, id or revision")
    return uri


def _bounded_node(value: object, *, allow_none: bool = False) -> str | None:
    if value is None and allow_none:
        return None
    if not isinstance(value, str) or _NODE_PATH_RE.fullmatch(value) is None:
        raise ValueError("Invalid leaf node path")
    return value


def _nonneg_int(value: object, label: str, *, allow_none: bool = False, maximum: int = _MAX_INT) -> int | None:
    if value is None and allow_none:
        return None
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError(f"Invalid {label}")
    return value


def _opt_sha256(value: object, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not sha256(value):
        raise ValueError(f"Invalid {label}")
    return value


def _unit_float(value: object, label: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"Invalid {label}")
    if isinstance(value, int):
        if not 0 <= value <= 1:
            raise ValueError(f"Invalid {label}")
        return float(value)
    if isinstance(value, float):
        if not math.isfinite(value) or not 0.0 <= value <= 1.0001:
            raise ValueError(f"Invalid {label}")
        return round(value, 6)
    raise ValueError(f"Invalid {label}")


def _surfaces_root(state_root: Path) -> Path:
    return Path(state_root) / "observations" / "surfaces"


def attempt_fact_path(state_root: Path, *, project: str, run_id: str, attempt_id: str) -> Path:
    return (
        _surfaces_root(state_root)
        / project_digest(project)
        / _safe_segment(run_id, "run_id")
        / f"{_safe_segment(attempt_id, 'attempt_id')}.json"
    )


def run_knowledge_path(state_root: Path, *, project: str, run_id: str) -> Path:
    return (
        _surfaces_root(state_root)
        / project_digest(project)
        / _safe_segment(run_id, "run_id")
        / "run-knowledge.json"
    )


def standalone_fact_path(state_root: Path, *, project: str, kind: str, run_id: str) -> Path:
    if kind not in STANDALONE_KINDS:
        raise ValueError("Invalid standalone observation kind")
    return (
        _surfaces_root(state_root)
        / "_standalone"
        / project_digest(project)
        / f"{kind}-{_safe_segment(run_id, 'run_id')}.json"
    )


def _open_descendant_dir_nofollow(state_root: Path, parts: tuple[str, ...], *, create: bool) -> int | None:
    """Pin state_root and step through every descendant directory with O_NOFOLLOW."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    cur_fd = -1
    try:
        cur_fd = os.open(state_root, flags)
        for part in parts:
            if create:
                with suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=cur_fd)
            next_fd = os.open(part, flags | nofollow, dir_fd=cur_fd)
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except OSError:
        if cur_fd >= 0:
            with suppress(OSError):
                os.close(cur_fd)
        return None


def _write_json_nofollow(state_root: Path, dir_parts: tuple[str, ...], filename: str, record: dict[str, Any]) -> bool:
    """Publish a bounded disposable JSON file via pinned O_NOFOLLOW directory descriptors (no fsync)."""
    parent_fd = -1
    tmp_name = f".tmp-{os.getpid()}-{uuid.uuid4().hex[:10]}"
    try:
        raw = canonical_json_bytes(record)
        if len(raw) > MAX_FACT_BYTES:
            return False
        if not os.path.isdir(state_root):
            return False
        parent_fd = _open_descendant_dir_nofollow(state_root, dir_parts, create=True)
        if parent_fd is None:
            return False
        # Reject replacing an existing symlink or non-regular entry at destination.
        try:
            existing = os.lstat(filename, dir_fd=parent_fd)
        except FileNotFoundError:
            existing = None
        if existing is not None and not stat.S_ISREG(existing.st_mode):
            return False
        open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        file_fd = os.open(tmp_name, open_flags, 0o600, dir_fd=parent_fd)
        try:
            view = memoryview(raw)
            written = 0
            while written < len(view):
                n = os.write(file_fd, view[written:])
                if n <= 0:
                    return False
                written += n
        finally:
            os.close(file_fd)
        os.replace(tmp_name, filename, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        return True
    except (OSError, ValueError, TypeError, RecursionError):
        if parent_fd is not None and parent_fd >= 0:
            with suppress(OSError):
                os.unlink(tmp_name, dir_fd=parent_fd)
        return False
    finally:
        if parent_fd is not None and parent_fd >= 0:
            with suppress(OSError):
                os.close(parent_fd)


def _read_json_nofollow(state_root: Path, dir_parts: tuple[str, ...], filename: str) -> dict[str, Any] | None:
    """Read a bounded regular JSON file strictly beneath pinned state_root without following symlinks."""
    parent_fd = _open_descendant_dir_nofollow(state_root, dir_parts, create=False)
    if parent_fd is None:
        return None
    file_fd = -1
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        file_fd = os.open(filename, flags, dir_fd=parent_fd)
        st = os.fstat(file_fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FACT_BYTES:
            return None
        chunks: list[bytes] = []
        remaining = MAX_FACT_BYTES + 1
        while remaining > 0:
            block = os.read(file_fd, min(16_384, remaining))
            if not block:
                break
            chunks.append(block)
            remaining -= len(block)
        raw = b"".join(chunks)
        if len(raw) > MAX_FACT_BYTES:
            return None
        parsed = assets.parse_json(raw.decode("utf-8"), "Surface observation", finite=True, bounded=True)
        if not isinstance(parsed, dict) or parsed.get("schema_version") != SCHEMA_VERSION:
            return None
        return parsed
    except (OSError, ValueError, TypeError, UnicodeDecodeError, RecursionError):
        return None
    finally:
        if file_fd >= 0:
            with suppress(OSError):
                os.close(file_fd)
        with suppress(OSError):
            os.close(parent_fd)


def _sanitize_prompt_sections(raw: object) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("Invalid prompt_sections mapping")
    render_path = raw.get("render_path")
    if render_path not in RENDER_PATHS:
        raise ValueError("Invalid prompt render_path")
    total_bytes = _nonneg_int(raw.get("total_utf8_bytes"), "total_utf8_bytes")
    if total_bytes is None:
        raise ValueError("Missing total_utf8_bytes")
    unattributed = _nonneg_int(raw.get("unattributed_bytes", 0), "unattributed_bytes")
    spilled = _nonneg_int(raw.get("spilled_bytes", 0), "spilled_bytes")
    if unattributed is None or spilled is None:
        raise ValueError("Invalid unattributed or spilled bytes")
    items = raw.get("sections")
    if not isinstance(items, list) or len(items) > _MAX_SECTIONS:
        raise ValueError("Invalid prompt sections list")
    cleaned: list[dict[str, Any]] = []
    seen_sections: set[str] = set()
    attributed_sum = 0
    for row in items:
        if not isinstance(row, dict):
            raise ValueError("Invalid prompt section row")
        sec = row.get("section")
        if sec not in _PROMPT_SECTION_SET or sec in seen_sections:
            raise ValueError(f"Unknown or duplicate prompt section {sec!r}")
        seen_sections.add(sec)
        sec_bytes = _nonneg_int(row.get("utf8_bytes"), "section utf8_bytes")
        order = _nonneg_int(row.get("order"), "section order", maximum=1024)
        repeats = _nonneg_int(row.get("repeats", 1), "section repeats", maximum=100_000)
        if sec_bytes is None or order is None or repeats is None:
            raise ValueError("Invalid prompt section counts")
        attributed_sum += sec_bytes
        cleaned.append({
            "section": sec,
            "order": order,
            "utf8_bytes": sec_bytes,
            "share": _unit_float(row.get("share", 0.0), "section share"),
            "repeats": repeats,
            "source_bytes": _nonneg_int(row.get("source_bytes"), "section source_bytes", allow_none=True),
        })
    if attributed_sum + unattributed != total_bytes:
        raise ValueError("Prompt section bytes do not reconcile to total_utf8_bytes")
    return {
        "render_path": render_path,
        "total_utf8_bytes": total_bytes,
        "unattributed_bytes": unattributed,
        "spilled_bytes": spilled,
        "sections": cleaned,
    }


def _sanitize_knowledge(raw: object, *, expected_project: str | None = None) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("Invalid knowledge observation")
    pointers_raw = raw.get("offered_pointers") or []
    if not isinstance(pointers_raw, list) or len(pointers_raw) > _MAX_POINTERS:
        raise ValueError("Invalid offered_pointers list")
    pointers: list[dict[str, Any]] = []
    for item in pointers_raw:
        if not isinstance(item, dict):
            raise ValueError("Invalid offered pointer entry")
        kind = item.get("kind")
        if kind not in KNOWLEDGE_KINDS:
            raise ValueError("Invalid knowledge kind")
        match_reason = item.get("match_reason", "unknown")
        if not isinstance(match_reason, str) or _MATCH_REASON_RE.fullmatch(match_reason) is None:
            match_reason = "unknown"
        pointers.append({
            "kind": kind,
            "id": _bounded_identifier(item.get("id"), "knowledge id"),
            "revision": _nonneg_int(item.get("revision"), "knowledge revision"),
            "sha256": _opt_sha256(item.get("sha256"), "knowledge sha256"),
            "match_reason": match_reason,
        })
    delivered_raw = raw.get("delivered_lessons")
    delivered: list[dict[str, Any]] | None = None
    if delivered_raw is not None:
        if not isinstance(delivered_raw, list) or len(delivered_raw) > _MAX_POINTERS:
            raise ValueError("Invalid delivered_lessons list")
        delivered = []
        for item in delivered_raw:
            if not isinstance(item, dict):
                raise ValueError("Invalid delivered lesson entry")
            kind = item.get("kind")
            if kind not in KNOWLEDGE_KINDS:
                raise ValueError("Invalid delivered lesson kind")
            item_id = _bounded_identifier(item.get("id"), "delivered lesson id")
            revision = _nonneg_int(item.get("revision"), "delivered lesson revision")
            if item_id is None or revision is None or revision < 1:
                raise ValueError("Invalid delivered lesson identity")
            uri = _validate_knowledge_uri(kind, item_id, revision, item.get("uri"), expected_project=expected_project)
            cleaned_item: dict[str, Any] = {
                "kind": kind,
                "id": item_id,
                "revision": revision,
                "sha256": _opt_sha256(item.get("sha256"), "delivered lesson sha256"),
                "uri": uri,
                "bytes": _nonneg_int(item.get("bytes", 0), "delivered lesson bytes"),
            }
            if isinstance(item.get("category"), str) and _MATCH_REASON_RE.fullmatch(item["category"]):
                cleaned_item["category"] = item["category"]
            if item.get("component_role") in ("safety_guard", "always_on_guidance", "ondemand_knowledge", "unclassified"):
                cleaned_item["component_role"] = item["component_role"]
            delivered.append(cleaned_item)
    result: dict[str, Any] = {
        "lessons_eligible_before_limit": _nonneg_int(
            raw.get("lessons_eligible_before_limit"), "lessons_eligible_before_limit", allow_none=True,
        ),
        "lessons_offered": _nonneg_int(raw.get("lessons_offered", 0), "lessons_offered"),
        "lessons_delivered_bytes": _nonneg_int(raw.get("lessons_delivered_bytes", 0), "lessons_delivered_bytes"),
        "sibling_eligible_before_limit": _nonneg_int(
            raw.get("sibling_eligible_before_limit"), "sibling_eligible_before_limit", allow_none=True,
        ),
        "sibling_offered": _nonneg_int(raw.get("sibling_offered", 0), "sibling_offered"),
        "offered_pointers": pointers,
    }
    if delivered is not None:
        result["delivered_lessons"] = delivered
    return result


def _sanitize_skills(raw: object) -> list[dict[str, Any]] | None:
    if raw is None:
        return None
    if not isinstance(raw, list) or len(raw) > _MAX_SKILLS:
        raise ValueError("Invalid skills list")
    cleaned: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("Invalid skill observation")
        delivery = item.get("delivery")
        if delivery not in SKILL_DELIVERIES:
            raise ValueError("Invalid skill delivery")
        cleaned_skill: dict[str, Any] = {
            "name": _bounded_identifier(item.get("name"), "skill name"),
            "digest": _opt_sha256(item.get("digest"), "skill digest"),
            "delivery": delivery,
            "files": _nonneg_int(item.get("files"), "skill files", allow_none=True),
            "headings": _nonneg_int(item.get("headings"), "skill headings", allow_none=True),
            "source_bytes": _nonneg_int(item.get("source_bytes"), "skill source_bytes", allow_none=True),
            "rendered_bytes": _nonneg_int(item.get("rendered_bytes", 0), "skill rendered_bytes"),
            "duplicated_bytes": _nonneg_int(item.get("duplicated_bytes", 0), "skill duplicated_bytes"),
        }
        if item.get("component_role") in ("safety_guard", "always_on_guidance", "ondemand_knowledge", "unclassified"):
            cleaned_skill["component_role"] = item["component_role"]
        if isinstance(item.get("guard"), bool):
            cleaned_skill["guard"] = item["guard"]
        cleaned.append(cleaned_skill)
    return cleaned


def _sanitize_attempt_fact(
    *,
    project: str,
    run_id: str,
    attempt_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    origin = payload.get("origin", "autopilot")
    if origin not in ORIGINS:
        raise ValueError("Invalid observation origin")
    prompt_bytes = _nonneg_int(payload.get("prompt_bytes"), "prompt_bytes", allow_none=True)
    sections = _sanitize_prompt_sections(payload.get("prompt_sections"))
    if prompt_bytes is not None and sections is not None and sections["total_utf8_bytes"] != prompt_bytes:
        raise ValueError("Prompt section total differs from prompt_bytes")
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "origin": origin,
        "project_digest": project_digest(project),
        "run_id": _safe_segment(run_id, "run_id"),
        "attempt_id": _safe_segment(attempt_id, "attempt_id"),
        "node": _bounded_node(payload.get("node"), allow_none=True),
        "round": _nonneg_int(payload.get("round"), "round", allow_none=True),
        "workflow_id": _bounded_identifier(payload.get("workflow_id"), "workflow_id", allow_none=True),
        "workflow_version": _bounded_identifier(payload.get("workflow_version"), "workflow_version", allow_none=True),
        "manifest_digest": _opt_sha256(payload.get("manifest_digest"), "manifest_digest"),
        "input_digest": _opt_sha256(payload.get("input_digest"), "input_digest"),
        "prompt_sha256": _opt_sha256(payload.get("prompt_sha256"), "prompt_sha256"),
        "prompt_bytes": prompt_bytes,
        "recorded_at": payload.get("recorded_at") if isinstance(payload.get("recorded_at"), str) and len(payload["recorded_at"]) <= 64 else datetime.now(UTC).isoformat(),
    }
    if sections is not None:
        record["prompt_sections"] = sections
    if (knowledge := _sanitize_knowledge(payload.get("knowledge"), expected_project=project)) is not None:
        record["knowledge"] = knowledge
    if (skills := _sanitize_skills(payload.get("skills"))) is not None:
        record["skills"] = skills
    return record


def _sanitize_standalone_fact(
    raw: dict[str, Any],
    *,
    expected_project_digest: str,
    expected_kind: str,
    expected_run_id: str,
) -> dict[str, Any]:
    if not isinstance(raw, dict) or raw.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("Invalid standalone fact schema")
    kind = raw.get("kind")
    if kind != expected_kind or kind not in STANDALONE_KINDS:
        raise ValueError("Mismatched standalone kind")
    expected_origin = "standalone_graph" if kind == "graph" else "standalone_agent"
    if raw.get("origin") != expected_origin:
        raise ValueError("Mismatched standalone origin")
    pdig = raw.get("project_digest")
    if not isinstance(pdig, str) or pdig != expected_project_digest or _HEX16_RE.fullmatch(pdig) is None:
        raise ValueError("Mismatched standalone project_digest")
    rid = _safe_segment(raw.get("run_id"), "run_id")
    if rid != expected_run_id:
        raise ValueError("Mismatched standalone run_id")
    status = raw.get("status")
    if status not in _STANDALONE_STATUSES:
        raise ValueError("Invalid standalone status")
    nodes_raw = raw.get("nodes")
    if not isinstance(nodes_raw, list) or len(nodes_raw) > _MAX_STANDALONE_NODES:
        raise ValueError("Invalid standalone nodes list")
    nodes: list[dict[str, Any]] = []
    for row in nodes_raw:
        if not isinstance(row, dict):
            raise ValueError("Invalid standalone node entry")
        node_path = _bounded_node(row.get("node"))
        node_kind = row.get("kind")
        node_role = row.get("role")
        node_status = row.get("status")
        if node_kind not in _STANDALONE_NODE_KINDS or node_status not in _STANDALONE_STATUSES:
            raise ValueError("Invalid standalone node kind or status")
        if not isinstance(node_role, str) or node_role not in _STANDALONE_ROLES:
            raise ValueError("Invalid standalone node role")
        aid_val = row.get("attempt_id")
        nodes.append({
            "node": node_path,
            "role": node_role,
            "kind": node_kind,
            "status": node_status,
            "attempt_id": _safe_segment(aid_val, "attempt_id") if aid_val is not None else None,
        })
    tool_runs_raw = raw.get("tool_runs")
    if not isinstance(tool_runs_raw, list) or len(tool_runs_raw) > _MAX_STANDALONE_NODES:
        raise ValueError("Invalid standalone tool_runs list")
    tool_runs: list[dict[str, Any]] = []
    for row in tool_runs_raw:
        if not isinstance(row, dict):
            raise ValueError("Invalid standalone tool run")
        cap = row.get("capability")
        tstatus = row.get("status")
        if not isinstance(cap, str) or _CAPABILITY_RE.fullmatch(cap) is None or tstatus not in _STANDALONE_STATUSES:
            raise ValueError("Invalid standalone tool capability or status")
        tool_runs.append({
            "node": _bounded_node(row.get("node"), allow_none=True),
            "capability": cap,
            "status": tstatus,
        })
    leaf_ids_raw = raw.get("leaf_run_ids")
    if not isinstance(leaf_ids_raw, list) or len(leaf_ids_raw) > _MAX_STANDALONE_NODES:
        raise ValueError("Invalid standalone leaf_run_ids")
    leaf_ids = [_safe_segment(aid, "leaf_run_id") for aid in leaf_ids_raw]
    recorded_at = raw.get("recorded_at")
    if not isinstance(recorded_at, str) or len(recorded_at) > 64:
        raise ValueError("Invalid standalone recorded_at")
    return {
        "schema_version": SCHEMA_VERSION,
        "origin": expected_origin,
        "kind": kind,
        "project_digest": pdig,
        "run_id": rid,
        "workflow_id": _bounded_identifier(raw.get("workflow_id"), "workflow_id", allow_none=True),
        "workflow_version": _bounded_identifier(raw.get("workflow_version"), "workflow_version", allow_none=True),
        "manifest_digest": _opt_sha256(raw.get("manifest_digest"), "manifest_digest"),
        "status": status,
        "nodes": nodes,
        "tool_runs": tool_runs,
        "leaf_run_ids": leaf_ids,
        "recorded_at": recorded_at,
    }


def write_attempt_fact(
    state_root: Path,
    *,
    project: str,
    run_id: str,
    attempt_id: str,
    payload: dict[str, Any],
) -> bool:
    """Persist a bounded per-attempt surface observation best-effort. Never raises."""
    try:
        record = _sanitize_attempt_fact(project=project, run_id=run_id, attempt_id=attempt_id, payload=payload)
        pdig = record["project_digest"]
        rid = record["run_id"]
        aid = record["attempt_id"]
        return _write_json_nofollow(state_root, ("observations", "surfaces", pdig, rid), f"{aid}.json", record)
    except (OSError, ValueError, TypeError, RecursionError):
        return False


def write_run_knowledge_fact(
    state_root: Path,
    *,
    project: str,
    run_id: str,
    knowledge: dict[str, Any],
) -> bool:
    """Persist pre-truncation run-level lesson recall counts best-effort. Never raises."""
    try:
        cleaned = _sanitize_knowledge(knowledge, expected_project=project)
        if cleaned is None:
            return False
        pdig = project_digest(project)
        rid = _safe_segment(run_id, "run_id")
        record = {
            "schema_version": SCHEMA_VERSION,
            "project_digest": pdig,
            "run_id": rid,
            "knowledge": cleaned,
            "recorded_at": datetime.now(UTC).isoformat(),
        }
        return _write_json_nofollow(state_root, ("observations", "surfaces", pdig, rid), "run-knowledge.json", record)
    except (OSError, ValueError, TypeError, RecursionError):
        return False


def write_standalone_fact(
    state_root: Path,
    *,
    project: str,
    kind: str,
    run_id: str,
    payload: dict[str, Any],
) -> bool:
    """Persist a bounded standalone graph or direct agent execution summary. Never raises."""
    try:
        if kind not in STANDALONE_KINDS:
            return False
        pdig = project_digest(project)
        rid = _safe_segment(run_id, "run_id")
        raw_status = payload.get("status", "unknown")
        status = raw_status if raw_status in _STANDALONE_STATUSES else "unknown"
        nodes_in = payload.get("nodes") or []
        norm_nodes = []
        for row in nodes_in:
            if not isinstance(row, dict):
                return False
            role = row.get("role", "agent")
            if role not in _STANDALONE_ROLES:
                role = "agent"
            nkind = row.get("kind", "agent")
            if nkind not in _STANDALONE_NODE_KINDS:
                nkind = "agent"
            nstatus = row.get("status", "unknown")
            if nstatus not in _STANDALONE_STATUSES:
                nstatus = "unknown"
            norm_nodes.append({
                "node": row.get("node"),
                "role": role,
                "kind": nkind,
                "status": nstatus,
                "attempt_id": row.get("attempt_id"),
            })
        candidate = {
            "schema_version": SCHEMA_VERSION,
            "origin": "standalone_graph" if kind == "graph" else "standalone_agent",
            "kind": kind,
            "project_digest": pdig,
            "run_id": rid,
            "workflow_id": payload.get("workflow_id"),
            "workflow_version": payload.get("workflow_version"),
            "manifest_digest": payload.get("manifest_digest"),
            "status": status,
            "nodes": norm_nodes,
            "tool_runs": payload.get("tool_runs") or [],
            "leaf_run_ids": payload.get("leaf_run_ids") or [],
            "recorded_at": payload.get("recorded_at") if isinstance(payload.get("recorded_at"), str) and len(payload["recorded_at"]) <= 64 else datetime.now(UTC).isoformat(),
        }
        record = _sanitize_standalone_fact(
            candidate, expected_project_digest=pdig, expected_kind=kind, expected_run_id=rid,
        )
        return _write_json_nofollow(
            state_root, ("observations", "surfaces", "_standalone", pdig), f"{kind}-{rid}.json", record,
        )
    except (OSError, ValueError, TypeError, RecursionError):
        return False


def read_attempt_fact(
    state_root: Path,
    *,
    project: str,
    run_id: str,
    attempt_id: str,
    expected_input_digest: str | None = None,
    expected_prompt_sha256: str | None = None,
    flush: bool = True,
) -> dict[str, Any] | None:
    """Read and validate one optional per-attempt surface observation. Never raises."""
    if flush:
        flush_pending()
    try:
        pdig = project_digest(project)
        rid = _safe_segment(run_id, "run_id")
        aid = _safe_segment(attempt_id, "attempt_id")
        parsed = _read_json_nofollow(state_root, ("observations", "surfaces", pdig, rid), f"{aid}.json")
        if parsed is None:
            return None
        validated = _sanitize_attempt_fact(project=project, run_id=rid, attempt_id=aid, payload=parsed)
        if (
            parsed.get("project_digest") != validated["project_digest"]
            or parsed.get("run_id") != validated["run_id"]
            or parsed.get("attempt_id") != validated["attempt_id"]
        ):
            return None
        if expected_input_digest is not None and validated["input_digest"] != expected_input_digest:
            return None
        if expected_prompt_sha256 is not None and validated["prompt_sha256"] != expected_prompt_sha256:
            return None
        return validated
    except (OSError, ValueError, TypeError, RecursionError):
        return None


def read_run_knowledge_fact(
    state_root: Path, *, project: str, run_id: str, flush: bool = True,
) -> dict[str, Any] | None:
    """Read and validate optional run-level pre-truncation knowledge counts. Never raises."""
    if flush:
        flush_pending()
    try:
        pdig = project_digest(project)
        rid = _safe_segment(run_id, "run_id")
        parsed = _read_json_nofollow(state_root, ("observations", "surfaces", pdig, rid), "run-knowledge.json")
        if parsed is None:
            return None
        if parsed.get("project_digest") != pdig or parsed.get("run_id") != rid:
            return None
        cleaned = _sanitize_knowledge(parsed.get("knowledge"), expected_project=project)
        if cleaned is None:
            return None
        return {**parsed, "knowledge": cleaned}
    except (OSError, ValueError, TypeError, RecursionError):
        return None


def iter_standalone_facts(
    state_root: Path,
    *,
    project: str | None = None,
    kind: str | None = None,
    workflow: str | None = None,
    limit: int | None = None,
    flush: bool = True,
) -> list[dict[str, Any]]:
    """Read and strictly validate bounded standalone observations via O_NOFOLLOW descriptors."""
    if flush:
        flush_pending()
    results: list[dict[str, Any]] = []
    standalone_fd = _open_descendant_dir_nofollow(state_root, ("observations", "surfaces", "_standalone"), create=False)
    if standalone_fd is None:
        return results
    try:
        if project is not None:
            pdirs = [project_digest(project)]
        else:
            pdirs = sorted(name for name in os.listdir(standalone_fd) if _HEX16_RE.fullmatch(name))
        for pdig in pdirs:
            pdir_fd = _open_descendant_dir_nofollow(state_root, ("observations", "surfaces", "_standalone", pdig), create=False)
            if pdir_fd is None:
                continue
            try:
                names = sorted(os.listdir(pdir_fd))
            finally:
                with suppress(OSError):
                    os.close(pdir_fd)
            for name in names:
                if limit is not None and len(results) >= limit:
                    return results
                if not name.endswith(".json") or "-" not in name:
                    continue
                stem = name[:-5]
                rec_kind, _, rid = stem.partition("-")
                if rec_kind not in STANDALONE_KINDS or _SAFE_SEGMENT_RE.fullmatch(rid) is None:
                    continue
                if kind is not None and rec_kind != kind:
                    continue
                parsed = _read_json_nofollow(state_root, ("observations", "surfaces", "_standalone", pdig), name)
                if parsed is None:
                    continue
                try:
                    validated = _sanitize_standalone_fact(
                        parsed, expected_project_digest=pdig, expected_kind=rec_kind, expected_run_id=rid,
                    )
                except (ValueError, TypeError):
                    continue
                if workflow is not None and validated.get("workflow_id") != workflow:
                    continue
                results.append(validated)
    except (OSError, ValueError, TypeError, RecursionError):
        return results
    finally:
        with suppress(OSError):
            os.close(standalone_fd)
    return results
