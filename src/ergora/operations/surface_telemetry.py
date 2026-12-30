"""Automatic passive full-surface telemetry fold across Autopilot and standalone runs.

Covers five surfaces read-only and in-memory:
1. skills          (declared, offered, inline, indexed, body reads, unique/repeated/unverified bytes, structure)
2. nodes           (workflow version, role, dispatch causes, rework, waits, timing, tokens, compaction)
3. knowledge       (lessons & shared cases: pre-truncation eligible, offered L0, delivered body/L1,
                    full-URI revision-matched voluntary citations, run-level outcome correlation)
4. tools           (native/mcp/workflow: closed allowlisted scopes & tool names, calls, failures, denials, unioned reads)
5. prompt_sections (disjoint UTF-8 spans from final rendering, order, share, repeats, spill, missingness)

All outputs are strictly advisory (`execution_authorized=False`, `anti_goodhart` metadata attached).
Deleting or corrupting optional sidecars under `observations/surfaces/` degrades coverage only.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from typing import Any

from ergora.agents import run_inspection
from ergora.agents.attempts import run_delivery
from ergora.agents.backend_adapters import registry as agent_backends
from ergora.agents.mcp import audit as mcp_audit
from ergora.agents.tools import workflow_tools
from ergora.autopilot.coordination import observer_input
from ergora.definitions import bundles as definition_bundles
from ergora.definitions import skills as skill_definitions
from ergora.evidence import mcp_cleanup, surface_facts
from ergora.identity import canonical_json_bytes
from ergora.operations._attempt_diagnostics import DENIED, RECEIPT_ERRORS, SHELL_TOOLS, Diagnostics
from ergora.storage import assets
from ergora.storage.state import State

DISPATCH_CAUSES = (
    "initial",
    "trial_continuation",
    "amendment_remeasurement",
    "review_replacement",
    "failure_retry",
    "wait_resume",
    "unknown",
)

ANTI_GOODHART_METADATA: dict[str, bool] = {
    "advisory_only": True,
    "auto_prune_forbidden": True,
    "rare_guard_immunity": True,
    "missingness_explicit": True,
}

HIGH_BYTE_ALWAYS_ON_BYTES = 4_096
HIGH_BYTE_ALWAYS_ON_SHARE = 0.15
ALWAYS_ON_MIN_INLINE_RUNS = 2
OFFERED_ZERO_CITATION_MIN_RUNS = 3
ELEVATED_FAILURE_RETRY_MIN_TOTAL = 2
ELEVATED_FAILURE_RETRY_RUN_RATE = 0.5
MIN_BOUNDED_SURFACE_BYTES = 384
TRIAGE_QUADRANT_KEYS: tuple[str, ...] = (
    "rare_guard_exempt",
    "high_byte_always_on_candidates",
    "offered_zero_citation_candidates",
    "high_failure_or_escape_correlated",
)
_SAFETY_GUARD_RE = re.compile(
    r"(?:^|[-_/:.])(safety|security|guard|guards|isolation|custody|cleanup|rollback|sandbox|fence|fencing|quarantine|containment|recovery|blind)(?:$|[-_/:.])",
    re.IGNORECASE,
)
_OPAQUE_HEX_ID_RE = re.compile(r"^[0-9a-f]{16,64}$", re.IGNORECASE)
_WAIT_ID_FIELDS: tuple[str, ...] = ("op_id", "operation_key", "measurement_id", "request_sha256")
_EXPLICIT_COMPONENT_ROLES = frozenset({"safety_guard", "always_on_guidance", "ondemand_knowledge", "unclassified"})
_ROLE_META_KEYS: tuple[str, ...] = ("component_role", "role", "category", "title", "tags", "guard")
_SURFACE_LIST_KEYS: tuple[str, ...] = ("skills", "nodes", "knowledge", "tools", "prompt_sections")
_STANDALONE_TOKEN_MAP: tuple[tuple[str, str], ...] = (
    ("input_tokens", "total_input_tokens"),
    ("total_input_tokens", "total_input_tokens"),
    ("uncached_input_tokens", "uncached_input_tokens"),
    ("cached_input_tokens", "cache_read_tokens"),
    ("cache_write_tokens", "cache_write_tokens"),
    ("output_tokens", "output_tokens"),
    ("visible_output_tokens", "visible_output_tokens"),
    ("reasoning_tokens", "reasoning_tokens"),
    ("total_tokens", "total_tokens"),
    ("normalized_total", "normalized_total"),
)
TOKEN_FIELDS: tuple[str, ...] = tuple(dst for dst, _ in _STANDALONE_TOKEN_MAP)
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)

_AUTO_FAILURE_REOPENS = frozenset({
    "transport_retry",
    "response_contract_retried",
    "quota_retry_approved",
    "provider_fallback_approved",
    "budget_extended",
})
_SHARED_CASE_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_/-])(?:shared-case://|advisory/shared-cases/)([a-z0-9]+(?:-[a-z0-9]+)*)/([1-9][0-9]{0,8})(?:\.md)?(?![0-9A-Za-z_/-])",
)
_LESSON_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_/-])memory://([^/\s\"'`,;)]+)/([^/\s\"'`,;)]+)/([1-9][0-9]{0,8})(?![0-9A-Za-z_/-])",
)
_SKILL_URI_RE = re.compile(r"^definitions/shared-skills/([^/]+)/([0-9a-f]{64})/")

_NATIVE_TOOL_MAP: dict[str, str] = {
    "command_execution": "shell",
    "run_command": "shell",
    "Bash": "shell",
    "bash": "shell",
    "shell": "shell",
    "read_file": "read_file",
    "Read": "read_file",
    "read": "read_file",
    "write_file": "write_file",
    "Write": "write_file",
    "write": "write_file",
    "edit_file": "edit_file",
    "Edit": "edit_file",
    "edit": "edit_file",
    "file_change": "file_change",
    "web_search": "web_search",
    "list_dir": "list_dir",
    "grep": "grep",
    "Grep": "grep",
    "glob": "glob",
    "Glob": "glob",
    "outline": "outline",
    "StructuredOutput": "structured_output",
}
_ALLOWED_MCP_TOOLS = frozenset({"list", "read", "grep", "outline", "query", "web_search"})


def _normalize_permission_scope(kind: str, value: object) -> str:
    text = str(value or "")
    if kind == "write":
        return "write:workspace" if text == "workspace" or text.startswith("workspace/") else "write:other"
    if kind == "network":
        return "network:web_search" if text == "web_search" else "network:other"
    return "other"


def _normalize_native_tool(name: object) -> str:
    if not isinstance(name, str):
        return "other"
    if name in SHELL_TOOLS:
        return "shell"
    return _NATIVE_TOOL_MAP.get(name, "other")


def _normalize_mcp_tool(name: object) -> str:
    return name if isinstance(name, str) and name in _ALLOWED_MCP_TOOLS else "other"


def _normalize_workflow_tool(capability: object) -> str:
    if not isinstance(capability, str):
        return "other"
    try:
        workflow_tools.resolve(capability)
        return capability
    except (ValueError, KeyError):
        return "other"


def _timestamp_key(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(UTC) if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    except (TypeError, ValueError, OverflowError):
        return None


def _p95(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[math.ceil(0.95 * len(ordered)) - 1]


def datetime_to_us(dt: datetime) -> int:
    """Convert an aware UTC datetime into exact integer microseconds since the Unix epoch."""
    delta = dt.astimezone(UTC) - _EPOCH_UTC
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def merge_us_intervals(intervals: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge valid (start < end) integer-microsecond intervals into sorted disjoint intervals."""
    valid = sorted((start, end) for start, end in intervals if end > start)
    if not valid:
        return []
    merged: list[tuple[int, int]] = []
    cur_start, cur_end = valid[0]
    for start, end in valid[1:]:
        if start <= cur_end:
            if end > cur_end:
                cur_end = end
        else:
            merged.append((cur_start, cur_end))
            cur_start, cur_end = start, end
    merged.append((cur_start, cur_end))
    return merged


def us_intervals_duration(intervals: Iterable[tuple[int, int]]) -> int:
    """Return total non-overlapping integer microseconds covered by valid intervals."""
    return sum(end - start for start, end in merge_us_intervals(intervals))


def subtract_us_intervals(
    base: Iterable[tuple[int, int]],
    subtract: Iterable[tuple[int, int]],
) -> list[tuple[int, int]]:
    """Return disjoint integer-microsecond intervals representing union(base) \\ union(subtract)."""
    base_merged = merge_us_intervals(base)
    if not base_merged:
        return []
    sub_merged = merge_us_intervals(subtract)
    if not sub_merged:
        return base_merged
    result: list[tuple[int, int]] = []
    for bs, be in base_merged:
        cursor = bs
        for ss, se in sub_merged:
            if se <= cursor:
                continue
            if ss >= be:
                break
            if ss > cursor:
                result.append((cursor, ss))
            cursor = max(cursor, se)
            if cursor >= be:
                break
        if cursor < be:
            result.append((cursor, be))
    return result


def intersect_us_intervals(
    first: Iterable[tuple[int, int]],
    second: Iterable[tuple[int, int]],
) -> list[tuple[int, int]]:
    """Return disjoint integer-microsecond intervals representing union(first) & union(second)."""
    a = merge_us_intervals(first)
    b = merge_us_intervals(second)
    if not a or not b:
        return []
    result: list[tuple[int, int]] = []
    i = j = 0
    while i < len(a) and j < len(b):
        start = max(a[i][0], b[j][0])
        end = min(a[i][1], b[j][1])
        if end > start:
            result.append((start, end))
        if a[i][1] <= b[j][1]:
            i += 1
        else:
            j += 1
    return result


def _metadata_role_texts(metadata: Mapping[str, Any] | None) -> tuple[str | None, bool, list[str]]:
    if not isinstance(metadata, Mapping):
        return None, False, []
    explicit = metadata.get("component_role")
    if explicit not in _EXPLICIT_COMPONENT_ROLES:
        role_val = metadata.get("role")
        explicit = role_val if role_val in _EXPLICIT_COMPONENT_ROLES else None
    valid_explicit = str(explicit) if explicit is not None else None
    is_guard_flag = metadata.get("guard") is True
    texts: list[str] = []
    for key in ("role", "category", "kind", "title", "match_reason", "keyword"):
        val = metadata.get(key)
        if isinstance(val, str) and val.strip():
            texts.append(val.strip())
    raw_tags = metadata.get("tags")
    if isinstance(raw_tags, list | tuple | set):
        texts.extend(tag.strip() for tag in raw_tags if isinstance(tag, str) and tag.strip())
    return valid_explicit, is_guard_flag, texts


def classify_component_role(
    identifier: str,
    *,
    kind: str = "skill",
    inline_runs: int = 0,
    indexed_runs: int = 0,
    metadata: Mapping[str, Any] | None = None,
) -> str:
    """Classify a skill or knowledge component using trusted role metadata and identifier signals."""
    explicit, is_guard_flag, meta_texts = _metadata_role_texts(metadata)
    if explicit == "safety_guard" or is_guard_flag:
        return "safety_guard"
    if _SAFETY_GUARD_RE.search(identifier) or any(_SAFETY_GUARD_RE.search(text) for text in meta_texts):
        return "safety_guard"
    if explicit is not None:
        return explicit
    if kind != "skill":
        # Generic memory categories (e.g. failure_signature, workaround, invariant) do not assign a
        # component role; keep opaque generated hex lesson IDs unclassified absent explicit role metadata.
        if _OPAQUE_HEX_ID_RE.fullmatch(identifier):
            return "unclassified"
        return "ondemand_knowledge"
    if inline_runs >= ALWAYS_ON_MIN_INLINE_RUNS:
        return "always_on_guidance"
    if inline_runs > 0 and indexed_runs == 0:
        return "inline_observed"
    if indexed_runs > 0:
        return "ondemand_knowledge"
    return "unclassified"


def _amendment_targets(details: dict[str, Any], leaves: dict[str, dict[str, Any]], run: dict[str, Any] | None, current_round: int) -> tuple[int, list[str]]:
    revision = None
    if isinstance(run, dict):
        for item in run.get("contract_revisions") or ():
            if (
                isinstance(item, dict)
                and item.get("revision_sha256") == details.get("revision_sha256")
                and item.get("decision_id") == details.get("decision_id")
                and item.get("challenge_sha256") == details.get("challenge_sha256")
            ):
                revision = item
                break
    round_num = int(revision["round"]) if isinstance(revision, dict) and type(revision.get("round")) is int else int(details.get("round") or current_round)
    needs_remeasure = (
        bool((revision.get("grade") or {}).get("needs_remeasurement"))
        if isinstance(revision, dict)
        else bool(details.get("needs_remeasurement"))
    )
    explicit = details.get("reopened_leaves")
    if isinstance(explicit, list) and all(isinstance(p, str) for p in explicit):
        return round_num, list(explicit)
    trial_roles = ((run or {}).get("admission") or {}).get("trial_roles")
    if isinstance(trial_roles, dict) and isinstance(trial_roles.get("reviewer"), str):
        targets = [trial_roles["reviewer"]]
        if needs_remeasure and isinstance(trial_roles.get("writer"), str):
            targets.append(trial_roles["writer"])
        return round_num, targets
    if isinstance(details.get("node"), str):
        return round_num, [details["node"]]
    reviewer = next((p for p, spec in leaves.items() if spec.get("role") == "reviewer"), None)
    writer = next((p for p, spec in leaves.items() if spec.get("role") != "reviewer" and "capability" not in spec), None)
    targets = []
    if reviewer:
        targets.append(reviewer)
    if needs_remeasure and writer:
        targets.append(writer)
    return round_num, targets


_TIMEOUT_FAILURE_CODES = frozenset({
    "timeout",
    "timed_out",
    "wall_timeout",
    "leaf_timeout",
    "budget_exhausted",
    "budget_timeout",
    "wall_seconds_timeout",
})
_TIMEOUT_DIAGNOSTIC_MARKERS = (
    "timed out",
    "timed_out",
    "wall_seconds budget timeout",
    "wall_timeout",
)


def _is_timeout_leaf_failure(details: Mapping[str, Any]) -> bool:
    if details.get("status") == "timed_out":
        return True
    for key in ("failure_kind", "error_code", "timeout_reason"):
        raw = details.get(key)
        if isinstance(raw, str) and raw.strip().lower() in _TIMEOUT_FAILURE_CODES:
            return True
    for key in ("error", "message"):
        raw = details.get(key)
        if isinstance(raw, str):
            lowered = raw.lower()
            if any(marker in lowered for marker in _TIMEOUT_DIAGNOSTIC_MARKERS):
                return True
    return False


@dataclass
class DispatchClassification:
    dispatches: dict[str, dict[str, Any]] = field(default_factory=dict)
    attempt_causes: dict[str, str] = field(default_factory=dict)
    dispatch_causes: dict[str, int] = field(default_factory=lambda: dict.fromkeys(DISPATCH_CAUSES, 0))
    leaf_causes: dict[str, Counter[str]] = field(default_factory=lambda: defaultdict(Counter))
    reads: Counter[str] = field(default_factory=Counter)
    waits: Counter[str] = field(default_factory=Counter)
    completed_attempts: Counter[str] = field(default_factory=Counter)
    failed_attempts: Counter[str] = field(default_factory=Counter)
    timeout_attempts: Counter[str] = field(default_factory=Counter)
    attempt_active_durations: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))
    attempt_wall_durations: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))
    attempt_resolved_durations: dict[str, list[float | None]] = field(default_factory=lambda: defaultdict(list))
    agent_active_intervals: list[tuple[datetime, datetime]] = field(default_factory=list)
    tool_active_intervals: list[tuple[datetime, datetime]] = field(default_factory=list)
    leaf_intervals: dict[str, list[tuple[datetime, datetime]]] = field(default_factory=lambda: defaultdict(list))
    observed_agent_attempts: int = 0
    observed_tool_attempts: int = 0
    unplaced_agent_attempts: int = 0
    unplaced_tool_attempts: int = 0
    open_agent_attempts: int = 0
    open_tool_attempts: int = 0
    wait_intervals: list[tuple[datetime, datetime]] = field(default_factory=list)
    unplaced_waits: int = 0
    observed_wait_events: int = 0
    unresolved_waits: int = 0
    reviewer_rejections: Counter[str] = field(default_factory=Counter)
    revisions: set[str] = field(default_factory=set)
    denials: Counter[str] = field(default_factory=Counter)
    capability_used: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    capability_errors: Counter[str] = field(default_factory=Counter)
    last_completed_at: str | None = None

    @property
    def raw_excess_dispatches(self) -> int:
        return sum(count for cause, count in self.dispatch_causes.items() if cause != "initial")

    @property
    def retries(self) -> int:
        # Productive Mode-B trial continuations, contract amendment remeasurements,
        # and external wait resumes are NEVER miscounted as error retries.
        return (
            self.dispatch_causes["failure_retry"]
            + self.dispatch_causes["review_replacement"]
            + self.dispatch_causes["unknown"]
        )


def _finite_nonneg_seconds(value: object) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        val = float(value)
        if math.isfinite(val) and val >= 0:
            return val
    return None


def _wait_identities(details: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    idents: list[tuple[str, str]] = []
    for field_name in _WAIT_ID_FIELDS:
        val = details.get(field_name)
        if isinstance(val, str) and val.strip():
            idents.append((field_name, val.strip()))
    return tuple(idents)


def _record_attempt_timing(
    out: DispatchClassification,
    path: str,
    aid: str | None,
    details: dict[str, Any],
    event_ts: datetime | None,
    dispatch_ts: dict[str, datetime | None],
    *,
    is_tool: bool,
) -> None:
    if is_tool:
        out.observed_tool_attempts += 1
    else:
        out.observed_agent_attempts += 1
    elapsed_f = _finite_nonneg_seconds(details.get("elapsed_seconds"))
    start_ts = dispatch_ts.get(aid) if aid else None
    wall_delta = (event_ts - start_ts).total_seconds() if (event_ts is not None and start_ts is not None) else None
    if elapsed_f is not None:
        out.attempt_active_durations[path].append(elapsed_f)
    if wall_delta is not None and wall_delta > 0:
        out.attempt_wall_durations[path].append(wall_delta)
    resolved_dur = (
        elapsed_f
        if elapsed_f is not None
        else (wall_delta if wall_delta is not None and wall_delta > 0 else None)
    )
    out.attempt_resolved_durations[path].append(resolved_dur)

    placed = (
        elapsed_f is not None
        and start_ts is not None
        and event_ts is not None
        and wall_delta is not None
        and wall_delta >= 0
        and not (wall_delta == 0 and elapsed_f > 0)
        and elapsed_f <= wall_delta + 1e-3
    )
    if placed and start_ts is not None and event_ts is not None:
        target = out.tool_active_intervals if is_tool else out.agent_active_intervals
        target.append((start_ts, event_ts))
        out.leaf_intervals[path].append((start_ts, event_ts))
    elif is_tool:
        out.unplaced_tool_attempts += 1
    else:
        out.unplaced_agent_attempts += 1


def classify_run_events(
    events: Any,
    leaves: dict[str, dict[str, Any]],
    *,
    run: dict[str, Any] | None = None,
) -> DispatchClassification:
    """Classify every dispatch cause from ordered run events without miscounting Mode-B exploration."""
    out = DispatchClassification()
    slot_dispatches: Counter[tuple[int, str]] = Counter()
    pending: dict[tuple[int, str], str] = {}
    dispatch_ts: dict[str, datetime | None] = {}
    closed_attempts: set[str] = set()
    open_ext_waits: dict[tuple[str, str], dict[str, Any]] = {}
    open_anon_ext_waits: dict[str, list[datetime | None]] = defaultdict(list)
    open_meas_waits: dict[tuple[str, str], dict[str, Any]] = {}
    open_anon_meas_waits: list[datetime | None] = []
    current_round = 1
    last_completed_dt: datetime | None = None

    def _pop_keyed_wait(
        store: dict[tuple[str, str], dict[str, Any]],
        idents: tuple[tuple[str, str], ...],
    ) -> tuple[dict[str, Any] | None, bool]:
        matches = {id(store[ident]): store[ident] for ident in idents if ident in store}
        if not matches:
            return None, False
        if len(matches) > 1:
            return None, True
        entry = next(iter(matches.values()))
        incoming_map = dict(idents)
        existing_map = entry["ident_map"]
        # Every shared identity field between reservation and completion must agree.
        for field_name, existing_val in existing_map.items():
            if field_name in incoming_map and incoming_map[field_name] != existing_val:
                return None, True
        for key in entry["idents"]:
            store.pop(key, None)
        return entry, False

    def _close_wait_interval(wait_start: datetime | None, event_ts: datetime | None) -> None:
        if wait_start is not None and event_ts is not None and event_ts >= wait_start:
            out.wait_intervals.append((wait_start, event_ts))
        else:
            out.unresolved_waits += 1

    def _has_keyed_ext_for_node(node_path: str) -> bool:
        return any(entry.get("node") == node_path for entry in open_ext_waits.values())

    def _event_round(details: dict[str, Any]) -> int:
        return int(details["round"]) if type(details.get("round")) is int else current_round

    def _open_wait(
        details: dict[str, Any],
        event_ts: datetime | None,
        store: dict[tuple[str, str], dict[str, Any]],
        anon_sink: list[datetime | None],
        *,
        node: str | None = None,
    ) -> None:
        out.observed_wait_events += 1
        idents = _wait_identities(details)
        if event_ts is None and _finite_nonneg_seconds(details.get("wait_seconds")) is not None:
            out.unplaced_waits += 1
        elif idents:
            if any(ident in store for ident in idents):
                out.unresolved_waits += 1
            entry: dict[str, Any] = {"start": event_ts, "idents": idents, "ident_map": dict(idents)}
            if node is not None:
                entry["node"] = node
            for ident in idents:
                store[ident] = entry
        else:
            anon_sink.append(event_ts)

    def _resolve_keyed_wait(
        idents: tuple[tuple[str, str], ...],
        event_ts: datetime | None,
        *stores: dict[tuple[str, str], dict[str, Any]],
    ) -> None:
        entry: dict[str, Any] | None = None
        conflict = False
        for store in stores:
            entry, conflict = _pop_keyed_wait(store, idents)
            if entry is not None or conflict:
                break
        if conflict or entry is None:
            out.unresolved_waits += 1
        else:
            _close_wait_interval(entry["start"], event_ts)

    for event in events:
        name, details = event["event"], event["details"]
        path = details.get("node")
        aid = details.get("agent_run_id")
        event_ts = _timestamp_key(event.get("timestamp"))
        is_tool = bool(isinstance(path, str) and leaves.get(path, {}).get("capability"))

        if name == "round_started":
            current_round = int(details["round"]) if type(details.get("round")) is int else current_round + 1
        elif name == "trial_writer_reopened":
            if isinstance(path, str):
                pending[(_event_round(details), path)] = "trial_continuation"
        elif name == "challenge_resolved" and details.get("action") == "amend_contract":
            rnum, targets = _amendment_targets(details, leaves, run, current_round)
            for target in targets:
                pending[(rnum, target)] = "amendment_remeasurement"
        elif name == "review_contract_retried":
            rnum = _event_round(details)
            raw_targets = details.get("reopened_leaves") or list((details.get("previous_attempts") or {}).keys())
            for target in raw_targets:
                if isinstance(target, str):
                    pending[(rnum, target)] = "review_replacement"
        elif name == "failed_leaves_retried":
            rnum = _event_round(details)
            for target in details.get("retried_leaves") or ():
                if isinstance(target, str):
                    pending[(rnum, target)] = "failure_retry"
        elif name in _AUTO_FAILURE_REOPENS:
            rnum = _event_round(details)
            raw_targets = details.get("reopened_leaves")
            targets = raw_targets if isinstance(raw_targets, list) else ([path] if isinstance(path, str) else [])
            for target in targets:
                if isinstance(target, str):
                    pending[(rnum, target)] = "failure_retry"
        elif name == "external_wait_recorded":
            _open_wait(
                details,
                event_ts,
                open_ext_waits,
                open_anon_ext_waits[str(path or "")],
                node=path if isinstance(path, str) else None,
            )
            if aid in out.dispatches:
                closed_attempts.add(str(aid))
                if isinstance(path, str):
                    pending[(_event_round(details), path)] = "wait_resume"
                    out.waits[path] += 1
                    _record_attempt_timing(out, path, aid, details, event_ts, dispatch_ts, is_tool=is_tool)
        elif name == "external_operation_resolved":
            out.observed_wait_events += 1
            if idents := _wait_identities(details):
                _resolve_keyed_wait(idents, event_ts, open_ext_waits, open_meas_waits)
            elif (
                isinstance(path, str)
                and len(open_anon_ext_waits.get(path, ())) == 1
                and not _has_keyed_ext_for_node(path)
            ):
                _close_wait_interval(open_anon_ext_waits.pop(path)[0], event_ts)
            else:
                out.unresolved_waits += 1
        elif name == "measurement_reserved":
            _open_wait(details, event_ts, open_meas_waits, open_anon_meas_waits)
        elif name in ("measurement_settled", "measurement_cancelled"):
            out.observed_wait_events += 1
            if idents := _wait_identities(details):
                _resolve_keyed_wait(idents, event_ts, open_meas_waits)
            elif len(open_anon_meas_waits) == 1 and not open_meas_waits:
                _close_wait_interval(open_anon_meas_waits.pop(0), event_ts)
            else:
                out.unresolved_waits += 1
        elif name == "leaf_dispatched" and aid:
            if aid in out.dispatches:
                raise ValueError("Duplicate dispatch in run")
            out.dispatches[aid] = details
            dispatch_ts[aid] = event_ts
            slot = (_event_round(details), str(path))
            prior = slot_dispatches[slot]
            slot_dispatches[slot] = prior + 1
            # Honor explicit reopen/replacement causes (including cross-round review replacements) before defaulting to initial.
            cause = pending.pop(slot) if slot in pending else ("initial" if prior == 0 else "unknown")
            out.attempt_causes[aid] = cause
            out.dispatch_causes[cause] += 1
            if isinstance(path, str):
                out.leaf_causes[path][cause] += 1
                if (
                    cause == "wait_resume"
                    and len(open_anon_ext_waits.get(path, ())) == 1
                    and not _has_keyed_ext_for_node(path)
                ):
                    _close_wait_interval(open_anon_ext_waits.pop(path)[0], event_ts)
        elif name == "leaf_heartbeat" and aid in out.dispatches:
            out.reads[aid] = max(out.reads[aid], int(details.get("failed_reads", 0) or 0))
        elif name == "leaf_completed":
            ts = event.get("timestamp")
            if event_ts is not None and (last_completed_dt is None or event_ts > last_completed_dt):
                last_completed_dt = event_ts
                out.last_completed_at = ts
            if isinstance(aid, str) and aid in out.dispatches:
                closed_attempts.add(aid)
            if isinstance(path, str):
                out.completed_attempts[path] += 1
                _record_attempt_timing(
                    out, path, aid if isinstance(aid, str) else None, details, event_ts, dispatch_ts, is_tool=is_tool,
                )
                if capability := leaves.get(path, {}).get("capability"):
                    out.capability_used[path].add(f"capability:{capability}")
                    if leaves[path].get("permissions", {}).get("shell") and workflow_tools.resolve(capability).requires_shell:
                        out.capability_used[path].add("shell")
            if details.get("verdict") == "request-changes" and aid in out.dispatches and isinstance(path, str):
                spec = leaves.get(path, {})
                if spec.get("role") == "reviewer" and spec.get("review_requirement", "required") == "required":
                    out.revisions.add(aid)
                    out.reviewer_rejections[path] += 1
        elif name == "leaf_failed" and isinstance(path, str):
            if isinstance(aid, str) and aid in out.dispatches:
                closed_attempts.add(aid)
            out.failed_attempts[path] += 1
            if _is_timeout_leaf_failure(details):
                out.timeout_attempts[path] += 1
            _record_attempt_timing(
                out, path, aid if isinstance(aid, str) else None, details, event_ts, dispatch_ts, is_tool=is_tool,
            )
            if aid in out.dispatches:
                pending.setdefault((_event_round(details), path), "failure_retry")
            if leaves.get(path, {}).get("capability"):
                out.capability_errors[path] += 1

        if isinstance(path, str) and any(
            DENIED.search(str(value).replace("_", " "))
            for value in (name, details.get("failure_kind"), details.get("error"))
            if value
        ):
            out.denials[path] += 1

    for aid, dispatch in out.dispatches.items():
        if aid not in closed_attempts:
            dpath = str(dispatch.get("node") or "")
            if leaves.get(dpath, {}).get("capability"):
                out.open_tool_attempts += 1
            else:
                out.open_agent_attempts += 1

    unmatched_ext = len({id(entry) for entry in open_ext_waits.values()}) + sum(len(v) for v in open_anon_ext_waits.values())
    unmatched_meas = len({id(entry) for entry in open_meas_waits.values()}) + len(open_anon_meas_waits)
    out.unresolved_waits += unmatched_ext + unmatched_meas
    return out


def _extract_result_citations(result_doc: object) -> tuple[set[tuple[str, int]], set[tuple[str, str, int]]]:
    """Extract voluntary references to shared cases and full-URI project lessons."""
    shared_refs: set[tuple[str, int]] = set()
    lesson_refs: set[tuple[str, str, int]] = set()
    if result_doc is None:
        return shared_refs, lesson_refs
    try:
        serialized = json.dumps(result_doc, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return shared_refs, lesson_refs
    for case_id, rev_str in _SHARED_CASE_REF_RE.findall(serialized):
        shared_refs.add((case_id, int(rev_str)))
    for proj, lesson_id, rev_str in _LESSON_REF_RE.findall(serialized):
        lesson_refs.add((proj, lesson_id, int(rev_str)))
    return shared_refs, lesson_refs


def _token_sum(values: list[int | None]) -> int | None:
    present = [v for v in values if v is not None]
    return sum(present) if present else None


def _valid_token(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def normalized_usage(telemetry: Mapping[str, Any]) -> dict[str, int]:
    """Extract validated non-negative integer token counters without fabricating missing denominators."""
    norm = telemetry.get("normalized_tokens")
    if isinstance(norm, Mapping) and "total_input_tokens" in norm:
        values = {dst: _valid_token(norm.get(src)) for dst, src in _STANDALONE_TOKEN_MAP}
        return {key: value for key, value in values.items() if value is not None}

    raw_usage = telemetry.get("usage")
    usage: Mapping[str, Any] = raw_usage if isinstance(raw_usage, Mapping) else {}
    norm_map: Mapping[str, Any] = norm if isinstance(norm, Mapping) else {}
    raw_input = _valid_token(usage.get("input_tokens"))
    cache_read = _valid_token(
        norm_map.get("cache_read_tokens") if "cache_read_tokens" in norm_map else usage.get("cached_input_tokens")
    )
    cache_write = _valid_token(norm_map.get("cache_write_tokens"))
    output = _valid_token(norm_map.get("output_tokens") if "output_tokens" in norm_map else usage.get("output_tokens"))
    visible_output = _valid_token(norm_map.get("visible_output_tokens"))
    reasoning = _valid_token(norm_map.get("reasoning_tokens"))
    total = _valid_token(
        norm_map.get("total_tokens") if "total_tokens" in norm_map else telemetry.get("total_tokens")
    )
    normalized_total = _valid_token(norm_map.get("normalized_total"))
    cache_included = usage.get("cache_included_in_input")
    uncached = _valid_token(norm_map.get("uncached_input_tokens"))
    total_input: int | None = None
    if cache_included is True:
        total_input = raw_input
        if uncached is None and raw_input is not None and cache_read is not None and cache_read <= raw_input:
            uncached = raw_input - cache_read
    elif cache_included is False:
        if uncached is None:
            uncached = raw_input
        # Require all exclusive components before summing so unreported cache writes/reads never bias denominators.
        if raw_input is not None and cache_read is not None and cache_write is not None:
            total_input = raw_input + cache_read + cache_write
    elif cache_included is None and cache_read is None and cache_write is None:
        total_input = raw_input
    values = {
        "input_tokens": total_input,
        "total_input_tokens": total_input,
        "uncached_input_tokens": uncached,
        "cached_input_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "output_tokens": output,
        "visible_output_tokens": visible_output,
        "reasoning_tokens": reasoning,
        "total_tokens": total,
        "normalized_total": normalized_total,
    }
    return {key: value for key, value in values.items() if value is not None}


def _cache_ratio_bucket(
    observations: list[Mapping[str, Any]],
    numerator_key: str,
    *,
    applicable_attempts: int | None = None,
    complete_override: bool | None = None,
    include_zero_count: bool = False,
) -> dict[str, Any]:
    observed = 0
    eligible = 0
    zero_obs = 0
    num_total = 0
    den_total = 0
    for obs in observations:
        total_in = _valid_token(obs.get("total_input_tokens"))
        num = _valid_token(obs.get(numerator_key))
        if total_in is None or num is None:
            continue
        # Exclude incompatible rows rather than clamping or distorting denominators.
        read = _valid_token(obs.get("cached_input_tokens"))
        write = _valid_token(obs.get("cache_write_tokens"))
        if num > total_in or (read is not None and write is not None and read + write > total_in):
            continue
        observed += 1
        if total_in > 0:
            eligible += 1
            num_total += num
            den_total += total_in
            if include_zero_count and num == 0:
                zero_obs += 1
    applicable = len(observations) if applicable_attempts is None else applicable_attempts
    rate = round(num_total / den_total, 6) if eligible > 0 and den_total > 0 else None
    complete = applicable > 0 and eligible == applicable
    if complete_override is False:
        complete = False
    result: dict[str, Any] = {
        "rate": rate,
        "numerator_tokens": num_total if eligible > 0 else None,
        "denominator_tokens": den_total if eligible > 0 else None,
        "observed_attempts": observed,
        "eligible_attempts": eligible,
        "applicable_attempts": applicable,
        "complete": complete,
    }
    if include_zero_count:
        result["zero_read_observations"] = zero_obs
    return result


def cache_token_summary(
    observations: Iterable[Mapping[str, Any]],
    *,
    applicable_attempts: int | None = None,
    complete_override: bool | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute token-weighted cache read/write rates strictly over compatible observations.

    Missing numerator or denominator counters are excluded (never coerced to 0.0).
    zero_read_observations counts reported cached_input_tokens == 0 rows descriptively only.
    """
    rows = list(observations)
    return {
        "cache_hit_rate": _cache_ratio_bucket(
            rows,
            "cached_input_tokens",
            applicable_attempts=applicable_attempts,
            complete_override=complete_override,
            include_zero_count=True,
        ),
        "cache_write_rate": _cache_ratio_bucket(
            rows,
            "cache_write_tokens",
            applicable_attempts=applicable_attempts,
            complete_override=complete_override,
            include_zero_count=False,
        ),
    }


@dataclass
class _SkillBucket:
    skill_id: str
    revision: str | None
    source_kind: str
    declared_runs: set[tuple[str, str]] = field(default_factory=set)
    offered_runs: set[tuple[str, str]] = field(default_factory=set)
    inline_runs: set[tuple[str, str]] = field(default_factory=set)
    indexed_runs: set[tuple[str, str]] = field(default_factory=set)
    body_read_runs: set[tuple[str, str]] = field(default_factory=set)
    body_read_calls: int = 0
    unique_bytes: int = 0
    repeated_bytes: int = 0
    unverified_bytes: int = 0
    files: int | None = None
    headings: int | None = None
    size_bytes: int | None = None
    duplicated_rendered_bytes: int = 0
    inline_rendered_bytes_samples: list[int] = field(default_factory=list)
    inline_prompt_share_samples: list[float] = field(default_factory=list)
    read_coverage_observed_runs: set[tuple[str, str]] = field(default_factory=set)
    complete_attempts: int = 0
    incomplete_attempts: int = 0
    native_delivery_known_attempts: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class _NodeBucket:
    workflow_id: str
    workflow_version: str | None
    node: str
    role: str
    origin: str
    active_runs: set[tuple[str, str]] = field(default_factory=set)
    skipped_runs: set[tuple[str, str]] = field(default_factory=set)
    carried_runs: set[tuple[str, str]] = field(default_factory=set)
    dispatched_attempts: int = 0
    completed_attempts: int = 0
    failed_attempts: int = 0
    incomplete_attempts: int = 0
    dispatches_by_cause: Counter[str] = field(default_factory=Counter)
    waits: int = 0
    reviewer_rejections: int = 0
    wall_samples: list[float] = field(default_factory=list)
    active_samples: list[float] = field(default_factory=list)
    tokens: dict[str, list[int | None]] = field(default_factory=lambda: {k: [] for k in TOKEN_FIELDS})
    applicable_token_attempts: int = 0
    run_incomplete: bool = False
    compaction_observed_events: int = 0
    compaction_supported_attempts: int = 0
    compaction_unknown_attempts: int = 0


@dataclass
class _KnowledgeBucket:
    kind: str
    item_id: str
    revision: int
    digest: str | None
    eligible_before_limit_sum: int = 0
    eligible_samples: int = 0
    offered_l0: int = 0
    delivered_l1_or_body: int = 0
    delivered_bytes: int = 0
    voluntary_resolved_citations: int = 0
    exposed_runs: dict[tuple[str, str], str] = field(default_factory=dict)
    citation_checked_runs: set[tuple[str, str]] = field(default_factory=set)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class _ToolBucket:
    tool_kind: str
    tool_name: str
    declared_runs: set[tuple[str, str]] = field(default_factory=set)
    effective_runs: set[tuple[str, str]] = field(default_factory=set)
    observed_runs: set[tuple[str, str]] = field(default_factory=set)
    calls: int = 0
    failures: int = 0
    denials: int = 0
    result_bytes: int = 0
    unique_read_bytes: int = 0
    repeated_read_bytes: int = 0
    unverified_read_bytes: int = 0
    complete_attempts: int = 0
    incomplete_attempts: int = 0
    clipped_audits: int = 0


@dataclass
class _SectionBucket:
    section: str
    order_min: int | None = None
    order_max: int | None = None
    render_paths: set[str] = field(default_factory=set)
    utf8_bytes_samples: list[int] = field(default_factory=list)
    share_samples: list[float] = field(default_factory=list)
    repeats_total: int = 0
    source_bytes_total: int = 0
    source_bytes_samples: int = 0


class SurfaceFold:
    """In-memory read-only fold over all five passive telemetry surfaces."""

    def __init__(self) -> None:
        self._skills: dict[tuple[str, str | None], _SkillBucket] = {}
        self._nodes: dict[tuple[str, str | None, str, str, str], _NodeBucket] = {}
        self._knowledge: dict[tuple[str, str, int, str | None], _KnowledgeBucket] = {}
        self._tools: dict[tuple[str, str], _ToolBucket] = {}
        self._sections: dict[str, _SectionBucket] = {}

        self._seen_autopilot_runs: set[tuple[str, str]] = set()
        self._run_outcomes: dict[tuple[str, str], dict[str, Any]] = {}
        self._seen_agent_attempts: set[tuple[str, str]] = set()
        self._seen_standalone_graphs: set[tuple[str, str]] = set()
        self._seen_standalone_agents: set[tuple[str, str]] = set()
        self._homes_seen: set[Path] = set()

        self._sidecar_observed_attempts = 0
        self._sidecar_missing_attempts = 0
        self._digest_matched_attempts = 0
        self._unattributed_bytes_total = 0
        self._spilled_bytes_total = 0
        self._incomplete_attempts = 0
        self._knowledge_eligible_total = 0
        self._knowledge_eligible_samples = 0
        self._knowledge_missing_pre_trunc_runs = 0
        self._knowledge_missing_lesson_proof_attempts = 0
        self._flushed_facts = False
        self._skill_meta_cache: dict[tuple[Path, str, str], dict[str, Any]] = {}
        self._bundled_skill_meta_cache: dict[str, tuple[str, dict[str, Any]]] | None = None

    def _ensure_facts_flushed(self) -> None:
        if not self._flushed_facts:
            surface_facts.flush_pending()
            self._flushed_facts = True

    def _bundled_skill_metadata(self, skill_id: str, digest: str | None) -> dict[str, Any]:
        if self._bundled_skill_meta_cache is None:
            cache: dict[str, tuple[str, dict[str, Any]]] = {}
            library = Path(__file__).resolve().parent.parent / "data" / "presets" / "skills"
            try:
                sources = definition_bundles.shared_skill_sources(library)
            except (OSError, ValueError):
                sources = {}
            for name, directory in sources.items():
                try:
                    meta = skill_definitions.metadata(directory).get("metadata")
                    if isinstance(meta, Mapping) and meta:
                        tree_digest = assets.digest_tree(directory)[0]
                        cache[name] = (tree_digest, dict(meta))
                except (OSError, ValueError):
                    continue
            self._bundled_skill_meta_cache = cache
        entry = self._bundled_skill_meta_cache.get(skill_id)
        if entry is None:
            return {}
        bundled_digest, meta = entry
        if isinstance(digest, str) and digest and bundled_digest != digest:
            return {}
        return meta

    def _lookup_skill_metadata(
        self,
        state: State,
        project: str,
        skill_id: str,
        digest: str | None,
        source_kind: str = "unknown",
    ) -> dict[str, Any]:
        if isinstance(digest, str) and digest and source_kind in ("project", "unknown"):
            cache_key = (state.root, project, digest)
            cached = self._skill_meta_cache.get(cache_key)
            if cached is not None:
                if cached:
                    return cached
            else:
                found: dict[str, Any] = {}
                try:
                    row = state.read_query(
                        lambda db, _p=project, _d=digest: db.execute(
                            "SELECT document FROM skill_versions WHERE project=? AND digest=?",
                            (_p, _d),
                        ).fetchone(),
                        timeout=0.05,
                    )
                    if row and isinstance(row[0], str):
                        doc = json.loads(row[0])
                        if isinstance(doc, Mapping):
                            raw_meta = doc.get("metadata")
                            if isinstance(raw_meta, Mapping) and raw_meta:
                                found = dict(raw_meta)
                            elif isinstance(doc.get("path"), str) and doc["path"]:
                                skill_dir = Path(doc["path"])
                                if skill_dir.is_dir():
                                    parsed_meta = skill_definitions.metadata(skill_dir).get("metadata")
                                    if isinstance(parsed_meta, Mapping) and parsed_meta:
                                        found = dict(parsed_meta)
                except (sqlite3.Error, OSError, ValueError, TypeError):
                    found = {}
                self._skill_meta_cache[cache_key] = found
                if found:
                    return found
        if source_kind == "bundled":
            return self._bundled_skill_metadata(skill_id, digest)
        return {}

    def load_skill_directory_metadata(
        self,
        directory: Path,
        *,
        revision: str | None = None,
        source_kind: str = "unknown",
    ) -> dict[str, Any]:
        """Inspect a skill directory via skills.metadata() and attach its frontmatter metadata."""
        parsed = skill_definitions.metadata(directory)
        meta = parsed.get("metadata")
        meta_dict = dict(meta) if isinstance(meta, Mapping) else {}
        if meta_dict:
            self._skill(str(parsed["name"]), revision, source_kind, metadata=meta_dict)
        return meta_dict

    def _skill(
        self,
        skill_id: str,
        revision: str | None,
        source_kind: str = "unknown",
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> _SkillBucket:
        key = (skill_id, revision)
        bucket = self._skills.get(key)
        if bucket is None:
            bucket = _SkillBucket(skill_id=skill_id, revision=revision, source_kind=source_kind)
            self._skills[key] = bucket
        elif bucket.source_kind == "unknown" and source_kind != "unknown":
            bucket.source_kind = source_kind
        if isinstance(metadata, Mapping):
            for mkey, mval in metadata.items():
                if isinstance(mkey, str) and mval is not None:
                    bucket.metadata.setdefault(mkey, mval)
        return bucket

    def _node(self, wf_id: str, wf_ver: str | None, node_path: str, role: str, origin: str) -> _NodeBucket:
        key = (wf_id, wf_ver, node_path, role, origin)
        return self._nodes.setdefault(key, _NodeBucket(wf_id, wf_ver, node_path, role, origin))

    def _knowledge_item(self, kind: str, item_id: str, revision: int, digest: str | None) -> _KnowledgeBucket:
        key = (kind, item_id, revision, digest)
        return self._knowledge.setdefault(key, _KnowledgeBucket(kind, item_id, revision, digest))

    def _tool(self, tool_kind: str, tool_name: str) -> _ToolBucket:
        return self._tools.setdefault((tool_kind, tool_name), _ToolBucket(tool_kind, tool_name))

    def _declare_tool(self, tool_kind: str, tool_name: str, run_key: tuple[str, str]) -> _ToolBucket:
        tb = self._tool(tool_kind, tool_name)
        tb.declared_runs.add(run_key)
        tb.effective_runs.add(run_key)
        return tb

    def _register_skill(
        self,
        name: str,
        digest: str | None,
        source_kind: str,
        run_key: tuple[str, str],
        *,
        offered: bool,
        indexed: bool = False,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        sb = self._skill(name, digest, source_kind, metadata=metadata)
        sb.declared_runs.add(run_key)
        if offered:
            sb.offered_runs.add(run_key)
            if indexed:
                sb.indexed_runs.add(run_key)

    def _section(self, name: str) -> _SectionBucket:
        return self._sections.setdefault(name, _SectionBucket(name))

    def _observe_prompt_fact(self, fact: dict[str, Any] | None, *, digest_matched: bool) -> None:
        if fact is None or "prompt_sections" not in fact:
            self._sidecar_missing_attempts += 1
            return
        self._sidecar_observed_attempts += 1
        if digest_matched:
            self._digest_matched_attempts += 1
        ps = fact["prompt_sections"]
        render_path = ps["render_path"]
        self._unattributed_bytes_total += int(ps.get("unattributed_bytes") or 0)
        self._spilled_bytes_total += int(ps.get("spilled_bytes") or 0)
        for row in ps.get("sections", ()):
            bucket = self._section(row["section"])
            order = int(row["order"])
            bucket.order_min = order if bucket.order_min is None else min(bucket.order_min, order)
            bucket.order_max = order if bucket.order_max is None else max(bucket.order_max, order)
            bucket.render_paths.add(render_path)
            bucket.utf8_bytes_samples.append(int(row["utf8_bytes"]))
            bucket.share_samples.append(float(row["share"]))
            bucket.repeats_total += int(row.get("repeats") or 1)
            if row.get("source_bytes") is not None:
                bucket.source_bytes_total += int(row["source_bytes"])
                bucket.source_bytes_samples += 1

    def _observe_skill_structures(
        self,
        run_key: tuple[str, str],
        skills_list: list[dict[str, Any]] | None,
        *,
        source_map: dict[str, str] | None = None,
        total_prompt_bytes: int | None = None,
        state: State | None = None,
        project: str | None = None,
    ) -> None:
        if not skills_list:
            return
        for row in skills_list:
            name = str(row["name"])
            digest = row.get("digest")
            src_kind = (source_map or {}).get(name, "unknown")
            row_meta: dict[str, Any] = {}
            if isinstance(row.get("metadata"), Mapping):
                row_meta.update(row["metadata"])
            for mkey in _ROLE_META_KEYS:
                if mkey in row and row[mkey] is not None:
                    row_meta.setdefault(mkey, row[mkey])
            if not row_meta and state is not None and project is not None:
                row_meta = self._lookup_skill_metadata(state, project, name, digest, src_kind)
            bucket = self._skill(name, digest, src_kind, metadata=row_meta or None)
            bucket.declared_runs.add(run_key)
            bucket.offered_runs.add(run_key)
            delivery = row.get("delivery")
            if delivery in ("inline", "inline_and_indexed"):
                bucket.inline_runs.add(run_key)
                raw_bytes = row.get("rendered_bytes") if row.get("rendered_bytes") is not None else row.get("source_bytes")
                if type(raw_bytes) is int and raw_bytes >= 0:
                    bucket.inline_rendered_bytes_samples.append(raw_bytes)
                    if type(total_prompt_bytes) is int and total_prompt_bytes > 0:
                        bucket.inline_prompt_share_samples.append(round(raw_bytes / total_prompt_bytes, 6))
            if delivery in ("indexed", "inline_and_indexed"):
                bucket.indexed_runs.add(run_key)
            if row.get("files") is not None:
                bucket.files = int(row["files"])
            if row.get("headings") is not None:
                bucket.headings = int(row["headings"])
            if row.get("source_bytes") is not None:
                bucket.size_bytes = int(row["source_bytes"])
            bucket.duplicated_rendered_bytes += int(row.get("duplicated_bytes") or 0)

    def _observe_compaction(
        self,
        node_bucket: _NodeBucket,
        *,
        compaction_events: int,
        compaction_observable: bool,
        diagnostics_ok: bool,
    ) -> None:
        if diagnostics_ok and (compaction_events > 0 or compaction_observable):
            node_bucket.compaction_supported_attempts += 1
            node_bucket.compaction_observed_events += compaction_events
        else:
            node_bucket.compaction_unknown_attempts += 1

    def _observe_mcp_coverage_for_attempt(
        self,
        state: State,
        run_key: tuple[str, str],
        project: str,
        parent_run_id: str | None,
        dispatch: dict[str, Any],
        observed: dict[str, Any],
        *,
        project_skill_index: dict[str, list[dict[str, Any]]] | None = None,
        sibling_pointers: list[dict[str, Any]] | None = None,
    ) -> tuple[dict[tuple[str, int], tuple[str, int]], bool]:
        """Fold verified MCP read coverage into tools, skills, and verified shared-case delivery."""
        delivered_cases: dict[tuple[str, int], tuple[str, int]] = {}
        clipped = False
        prepared = observed.get("input") or {}
        if not prepared.get("available"):
            return delivered_cases, clipped
        original = observed["run"]
        try:
            scope_path, scope, _ = run_delivery.verified_input_scope(state, original, prepared, dispatch.get("grant_sha256"))
            audit_path = scope_path.with_name(original["id"] + ".mcp-native.jsonl")
            raw = mcp_audit.read_audit(audit_path)
            task_mcp = original["task_mcp"]
            receipt = mcp_audit.native_receipt(raw, audit_path, task_mcp["scope"]["sha256"], expected_tools=scope["tools"])
            if not mcp_audit.same_receipt(task_mcp["native"], receipt, audit_path):
                return delivered_cases, True
        except RECEIPT_ERRORS:
            return delivered_cases, True

        clipped = bool(receipt.get("audit_capacity_reached", False))
        for raw_tool_name in scope.get("tools", ()):
            tb = self._declare_tool("mcp", _normalize_mcp_tool(raw_tool_name), run_key)
            if clipped:
                tb.clipped_audits += 1

        # Evaluate per-resource native delivery spans independently:
        # - server-audit-only (native_matched_covered_bytes is None) NEVER earns verified credit
        # - a resource with native_matched_covered_bytes > 0 keeps its verified credit even if a sibling URI lacks corroboration
        native_corroboration_error = False
        cov: dict[str, Any] = {}
        if parent_run_id is not None and dispatch.get("mode") in ("task-mcp", "workspace-task-mcp"):
            try:
                cov = run_delivery.observed_read_coverage(state, project, parent_run_id, dispatch)
            except RECEIPT_ERRORS:
                native_corroboration_error = True
                try:
                    cov = mcp_audit.summarize_read_coverage(scope, raw, delivered_output_digests=None)
                except RECEIPT_ERRORS:
                    cov = {}
        else:
            delivered_digests: frozenset[str] | None = None
            binding = original.get("binding")
            if isinstance(binding, dict):
                try:
                    adapter = agent_backends.for_binding(binding)
                    expected_sha = (original.get("telemetry") or {}).get("source_sha256")
                    delivered_digests = adapter.delivered_task_mcp_read_digests(
                        state.root / "runs" / original["id"], scope, expected_sha256=expected_sha,
                    )
                except RECEIPT_ERRORS:
                    native_corroboration_error = True
                    delivered_digests = None
            try:
                cov = mcp_audit.summarize_read_coverage(scope, raw, delivered_output_digests=delivered_digests)
            except RECEIPT_ERRORS:
                native_corroboration_error = True
                cov = {}

        # Count raw calls & failures per MCP tool from authenticated audit events
        events = mcp_cleanup.parse_audit_events(raw, "Surface telemetry MCP audit")
        for call in events:
            if call.get("method") != "tools/call":
                continue
            tool_name = _normalize_mcp_tool(call.get("tool"))
            tb = self._tool("mcp", tool_name)
            tb.observed_runs.add(run_key)
            tb.calls += 1
            if call.get("success") is False:
                tb.failures += 1
                if DENIED.search(str(call.get("error") or "")):
                    tb.denials += 1
            elif call.get("success") is True and tool_name == "query":
                qrec = call.get("receipt") or {}
                if type(qrec.get("output_bytes")) is int and qrec["output_bytes"] >= 0:
                    tb.result_bytes += qrec["output_bytes"]

        # Map each read URI AT MOST ONCE to a skill (avoid double-counting indexed skills)
        leaf_path = dispatch.get("node")
        indexed_entries = (project_skill_index or {}).get(str(leaf_path), ()) if leaf_path else ()
        pointer_by_uri: dict[str, dict[str, Any]] = {}
        for ptr in sibling_pointers or ():
            cid, rev = ptr.get("case_id"), ptr.get("revision")
            if isinstance(cid, str) and type(rev) is int:
                pointer_by_uri[f"advisory/shared-cases/{cid}/{rev}.md"] = ptr

        verified_read_total = 0
        unverified_read_total = 0
        any_unverified_resource = False
        touched_skills: dict[tuple[str, str | None], bool] = {}
        for uri, row in (cov.get("resources") or {}).items():
            issued_u = int(row.get("server_issued_covered_bytes") or 0)
            native_u = row.get("native_matched_covered_bytes")
            resource_native_known = (not native_corroboration_error) and type(native_u) is int and native_u >= 0
            verified_u = min(issued_u, int(native_u)) if resource_native_known and native_u is not None else 0
            unverified_u = max(0, issued_u - verified_u)
            if unverified_u > 0:
                any_unverified_resource = True
            verified_read_total += verified_u
            unverified_read_total += unverified_u
            rep = int(row.get("repeated_read_bytes") or 0)
            calls = int(row.get("read_calls") or 0)
            if issued_u <= 0 and calls <= 0:
                continue

            # Resolve skill owner once per URI (prefer admitted project_skill_index match, else shared-skills regex).
            skill_target: tuple[str, str | None, str] | None = None
            for entry in indexed_entries:
                prefix = str(entry.get("uri_prefix", "")) + "/"
                if uri.startswith(prefix):
                    skill_target = (str(entry["name"]), entry.get("digest"), "project")
                    break
            if skill_target is None and (match := _SKILL_URI_RE.match(uri)):
                skill_target = (match.group(1), match.group(2), "unknown")

            if skill_target is not None:
                sname, sdig, skind = skill_target
                sb = self._skill(sname, sdig, skind)
                if verified_u > 0:
                    sb.body_read_runs.add(run_key)
                sb.body_read_calls += calls
                sb.unique_bytes += verified_u
                sb.unverified_bytes += unverified_u
                sb.repeated_bytes += rep
                skey = (sname, sdig)
                touched_skills[skey] = touched_skills.get(skey, True) and resource_native_known

            # Shared-case delivery credit requires per-resource native-matched bytes (never server-audit-only).
            if uri in pointer_by_uri and verified_u > 0:
                ptr = pointer_by_uri[uri]
                if row.get("sha256") == ptr.get("sha256"):
                    delivered_cases[(str(ptr["case_id"]), int(ptr["revision"]))] = (str(ptr["sha256"]), verified_u)

        # Interval-unioned read bytes from summarize_read_coverage (never double-counted!)
        read_tb = self._tool("mcp", "read")
        issued_total = int(cov.get("server_issued_covered_bytes") or 0)
        repeated_total = int(cov.get("repeated_read_bytes") or 0)
        if issued_total > 0 or repeated_total > 0:
            read_tb.observed_runs.add(run_key)
            read_tb.unique_read_bytes += verified_read_total
            read_tb.unverified_read_bytes += unverified_read_total
            read_tb.repeated_read_bytes += repeated_total
            read_tb.result_bytes += issued_total + repeated_total
        attempt_ok = not clipped and not native_corroboration_error and not any_unverified_resource
        read_tb.complete_attempts += int(attempt_ok)
        read_tb.incomplete_attempts += int(not attempt_ok)

        for (sname, sdig), skill_native_known in touched_skills.items():
            sb = self._skill(sname, sdig)
            sb.complete_attempts += int(attempt_ok)
            sb.incomplete_attempts += int(not attempt_ok)
            sb.native_delivery_known_attempts += int(skill_native_known)

        return delivered_cases, clipped or native_corroboration_error or any_unverified_resource

    def _observe_native_tools_for_attempt(
        self,
        state: State,
        run_key: tuple[str, str],
        telemetry: dict[str, Any],
        *,
        has_mcp_audit: bool,
    ) -> tuple[int, bool, bool]:
        """Observe native tool calls and compaction observability without double-counting audited MCP calls."""
        diag = Diagnostics()

        def on_tool_origin(name: str, failed: object, diagnostic: object, is_mcp: bool) -> None:
            if is_mcp and has_mcp_audit:
                return  # Already counted under tool_kind='mcp' from the authenticated Task MCP audit.
            is_failed = bool(failed)
            is_denied = bool(is_failed and DENIED.search(str(diagnostic)))
            kind = "mcp" if is_mcp else "native"
            tname = _normalize_mcp_tool(name) if is_mcp else _normalize_native_tool(name)
            tb = self._tool(kind, tname)
            tb.observed_runs.add(run_key)
            tb.calls += 1
            if is_failed:
                tb.failures += 1
            if is_denied:
                tb.denials += 1
            if isinstance(diagnostic, str):
                tb.result_bytes += len(diagnostic.encode("utf-8"))

        try:
            diag.observe(state, telemetry, on_tool_origin=on_tool_origin)
            return diag.compactions, diag.compaction_observable, True
        except RECEIPT_ERRORS:
            return 0, False, False

    def observe_autopilot_run(
        self,
        state: State,
        snap: dict[str, Any],
        run: dict[str, Any],
        *,
        complete: bool,
        leaves: dict[str, dict[str, Any]],
        classification: DispatchClassification,
        observed_attempts: dict[str, dict[str, Any]],
        attempt_tokens: dict[str, dict[str, int]],
        attempt_incomplete: dict[str, bool],
        quality_escapes: int | None = None,
    ) -> None:
        """Fold one deduplicated Autopilot run across all 5 surfaces."""
        project = str(snap["project"])
        run_id = str(snap["run_id"])
        run_key = (project, run_id)
        if run_key in self._seen_autopilot_runs:
            return
        self._seen_autopilot_runs.add(run_key)
        self._homes_seen.add(state.root)

        wf = run.get("workflow") if isinstance(run.get("workflow"), dict) else {}
        wf_id = str(snap.get("workflow_id") or (wf or {}).get("id") or "unknown")
        wf_ver = (wf or {}).get("version")
        run_status = str(snap.get("status") or "unknown")
        self._run_outcomes[run_key] = {
            "status": run_status,
            "failure_retries": int(classification.dispatch_causes.get("failure_retry", 0)),
            "quality_escapes": quality_escapes,
        }

        proj_skill_digests: dict[str, dict[str, str]] = {}
        proj_skill_sources: dict[str, dict[str, str]] = {}
        proj_indexed_unread: dict[str, dict[str, str]] = {}
        try:
            proj = observer_input.read_incident_projection(state, run_id, project=project)
            proj_skill_digests = proj.get("skill_digests") or {}
            proj_skill_sources = proj.get("skill_sources") or {}
            proj_indexed_unread = proj.get("indexed_skills_unread") or {}
        except RECEIPT_ERRORS:
            pass

        project_skill_index = (run.get("admission") or {}).get("project_skill_index") or {}
        dispatched_leaves = {str(d.get("node") or "") for d in classification.dispatches.values()}
        for leaf_path, entries in project_skill_index.items():
            offered = leaf_path in dispatched_leaves
            for entry in entries or ():
                sname = str(entry["name"])
                sdig = entry.get("digest")
                smeta = self._lookup_skill_metadata(state, project, sname, sdig, "project")
                self._register_skill(sname, sdig, "project", run_key, offered=offered, indexed=True, metadata=smeta or None)
        for leaf_path, smap in proj_skill_digests.items():
            srcs = proj_skill_sources.get(leaf_path) or {}
            offered = leaf_path in dispatched_leaves
            for sname, sdig in smap.items():
                skind = srcs.get(sname, "unknown")
                smeta = self._lookup_skill_metadata(state, project, sname, sdig, skind)
                self._register_skill(sname, sdig, skind, run_key, offered=offered, metadata=smeta or None)
        for leaf_path, umap in proj_indexed_unread.items():
            offered = leaf_path in dispatched_leaves
            for sname, sdig in umap.items():
                smeta = self._lookup_skill_metadata(state, project, sname, sdig, "project")
                self._register_skill(sname, sdig, "project", run_key, offered=offered, indexed=True, metadata=smeta or None)

        recalled_meta_by_key: dict[tuple[str, int, str | None], dict[str, Any]] = {}
        recalled_handles = ((run.get("initial_context") or {}).get("recalled_lessons") or {}).get("handles") or ()
        for handle in recalled_handles:
            if not isinstance(handle, dict):
                continue
            uri = str(handle.get("uri") or "")
            hid = uri.split("/")[-2] if "/" in uri else str(handle.get("id") or "")
            hrev = handle.get("revision")
            hdig = handle.get("sha256")
            if hid and type(hrev) is int:
                meta_fields = {k: handle[k] for k in _ROLE_META_KEYS if k in handle and handle[k] is not None}
                if meta_fields:
                    recalled_meta_by_key[(hid, hrev, hdig if isinstance(hdig, str) else None)] = meta_fields
                    recalled_meta_by_key[(hid, hrev, None)] = meta_fields

        # Run-level pre-truncation knowledge sidecar (optional)
        self._ensure_facts_flushed()
        run_k_fact = surface_facts.read_run_knowledge_fact(state.root, project=project, run_id=run_id, flush=False)
        run_lessons_eligible: int | None = None
        if run_k_fact and isinstance(run_k_fact.get("knowledge"), dict):
            elig = run_k_fact["knowledge"].get("lessons_eligible_before_limit")
            if type(elig) is int:
                run_lessons_eligible = elig
                self._knowledge_eligible_total += elig
                self._knowledge_eligible_samples += 1
        elif (run.get("initial_context") or {}).get("recalled_lessons"):
            self._knowledge_missing_pre_trunc_runs += 1

        # Nodes surface: declared leaves (active / skipped / carried) + closed permission classes
        raw_node_states = run.get("node_states")
        node_states: dict[str, Any] = raw_node_states if isinstance(raw_node_states, dict) else {}
        current_round = run.get("round")
        for path, leaf in leaves.items():
            role = str(leaf.get("role") or ("tool" if "capability" in leaf else "agent"))
            nb = self._node(wf_id, wf_ver, path, role, "autopilot")
            raw_nstate = node_states.get(path)
            nstate: dict[str, Any] = raw_nstate if isinstance(raw_nstate, dict) else {}
            status = nstate.get("status")
            if status == "skipped":
                nb.skipped_runs.add(run_key)
            else:
                nb.active_runs.add(run_key)
            completed_round = nstate.get("completed_round")
            if status == "carried" or (
                status == "completed"
                and type(current_round) is int
                and type(completed_round) is int
                and int(completed_round) < current_round
            ):
                nb.carried_runs.add(run_key)
            nb.completed_attempts += classification.completed_attempts.get(path, 0)
            nb.failed_attempts += classification.failed_attempts.get(path, 0)
            nb.waits += classification.waits.get(path, 0)
            nb.reviewer_rejections += classification.reviewer_rejections.get(path, 0)
            for cause, count in classification.leaf_causes.get(path, {}).items():
                nb.dispatches_by_cause[cause] += count
                nb.dispatched_attempts += count
            nb.active_samples.extend(classification.attempt_active_durations.get(path, ()))
            nb.wall_samples.extend(classification.attempt_wall_durations.get(path, ()))

            perms = leaf.get("permissions") or {}
            if perms.get("shell"):
                self._declare_tool("native", "shell", run_key)
            for kind_name in ("write", "network"):
                for val in perms.get(kind_name) or ():
                    self._declare_tool("native", _normalize_permission_scope(kind_name, val), run_key)
            if capability := leaf.get("capability"):
                tb = self._declare_tool("workflow", _normalize_workflow_tool(capability), run_key)
                launched_calls = sum(classification.leaf_causes.get(path, {}).values())
                comp_calls = classification.completed_attempts.get(path, 0)
                fail_calls = classification.failed_attempts.get(path, 0)
                cerr = classification.capability_errors.get(path, 0)
                total_failures = max(cerr, fail_calls)
                total_calls = max(launched_calls, comp_calls + total_failures)
                if total_calls > 0 or f"capability:{capability}" in classification.capability_used.get(path, set()):
                    tb.observed_runs.add(run_key)
                    tb.calls += max(1, total_calls)
                if total_failures > 0:
                    tb.failures += total_failures

        # Per-attempt folding
        raw_siblings_by_attempt = run.get("dispatched_siblings_by_attempt")
        siblings_by_attempt: dict[str, Any] = raw_siblings_by_attempt if isinstance(raw_siblings_by_attempt, dict) else {}
        lesson_eligible_credited: set[tuple[str, str, int, str | None]] = set()
        for aid, dispatch in classification.dispatches.items():
            self._seen_agent_attempts.add((project, aid))
            path = str(dispatch.get("node") or "")
            leaf = leaves.get(path, {})
            role = str(leaf.get("role") or dispatch.get("role") or ("tool" if "capability" in leaf else "agent"))
            nb = self._node(wf_id, wf_ver, path, role, "autopilot")
            is_incomplete = bool(attempt_incomplete.get(aid)) or not complete
            if is_incomplete:
                nb.incomplete_attempts += 1
                self._incomplete_attempts += 1
            if not complete:
                nb.run_incomplete = True

            if "capability" not in leaf:
                nb.applicable_token_attempts += 1
                toks = attempt_tokens.get(aid) or {}
                for key in TOKEN_FIELDS:
                    nb.tokens[key].append(toks.get(key))

            observed = observed_attempts.get(aid)
            telemetry = (observed or {}).get("telemetry") if isinstance(observed, dict) else None
            has_mcp_audit = bool(
                isinstance(observed, dict)
                and dispatch.get("mode") in ("task-mcp", "workspace-task-mcp")
                and (observed.get("input") or {}).get("available")
            )

            # Native tools + compaction observability
            compactions, comp_observable, diag_ok = 0, False, False
            if isinstance(telemetry, dict) and telemetry.get("available"):
                compactions, comp_observable, diag_ok = self._observe_native_tools_for_attempt(
                    state, run_key, telemetry, has_mcp_audit=has_mcp_audit,
                )
                if not diag_ok:
                    nb.incomplete_attempts += 1
            self._observe_compaction(
                nb, compaction_events=compactions, compaction_observable=comp_observable, diagnostics_ok=diag_ok,
            )

            # Prompt sections & knowledge observations
            if "capability" not in leaf:
                expected_prompt_sha = ((observed or {}).get("prompt") or {}).get("sha256") if isinstance(observed, dict) else None
                fact = surface_facts.read_attempt_fact(
                    state.root,
                    project=project,
                    run_id=run_id,
                    attempt_id=aid,
                    expected_input_digest=dispatch.get("input_digest"),
                    expected_prompt_sha256=expected_prompt_sha,
                    flush=False,
                )
                self._observe_prompt_fact(fact, digest_matched=bool(fact and expected_prompt_sha))
                if fact:
                    total_prompt_bytes = (fact.get("prompt_sections") or {}).get("total_utf8_bytes")
                    self._observe_skill_structures(
                        run_key,
                        fact.get("skills"),
                        source_map=proj_skill_sources.get(path),
                        total_prompt_bytes=total_prompt_bytes,
                        state=state,
                        project=project,
                    )

                raw_node = node_states.get(path)
                nstate = raw_node if isinstance(raw_node, dict) else {}
                attempt_siblings = (
                    siblings_by_attempt.get(aid)
                    if aid in siblings_by_attempt
                    else (nstate.get("sibling_pointers") if nstate.get("last_run_id") == aid else [])
                )
                attempt_siblings = attempt_siblings if isinstance(attempt_siblings, list) else []
                fact_k = (fact or {}).get("knowledge") if isinstance(fact, dict) else None
                sib_elig = fact_k.get("sibling_eligible_before_limit") if isinstance(fact_k, dict) else None
                if type(sib_elig) is int:
                    self._knowledge_eligible_total += sib_elig
                    self._knowledge_eligible_samples += 1
                elif attempt_siblings:
                    self._knowledge_missing_pre_trunc_runs += 1

                # Verified MCP read coverage -> tools, skills, and verified shared-case delivery
                delivered_cases: dict[tuple[str, int], tuple[str, int]] = {}
                mcp_incomplete = False
                if has_mcp_audit and isinstance(observed, dict):
                    delivered_cases, mcp_incomplete = self._observe_mcp_coverage_for_attempt(
                        state,
                        run_key,
                        project,
                        run_id,
                        dispatch,
                        observed,
                        project_skill_index=project_skill_index,
                        sibling_pointers=attempt_siblings,
                    )
                if has_mcp_audit and not is_incomplete and not mcp_incomplete:
                    for entry in project_skill_index.get(path) or ():
                        self._skill(str(entry["name"]), entry.get("digest"), "project").read_coverage_observed_runs.add(run_key)
                    if fact:
                        for srow in fact.get("skills") or ():
                            if srow.get("delivery") in ("indexed", "inline_and_indexed"):
                                self._skill(str(srow["name"]), srow.get("digest")).read_coverage_observed_runs.add(run_key)

                result_doc = ((observed or {}).get("result") or {}).get("document") if isinstance(observed, dict) else None
                cited_cases, cited_lessons = _extract_result_citations(result_doc)

                # Fold shared-case pointers (offered vs verified delivered vs exact revision-matched cited)
                for ptr in attempt_siblings:
                    cid = ptr.get("case_id")
                    rev = ptr.get("revision")
                    dig = ptr.get("sha256")
                    if not isinstance(cid, str) or type(rev) is not int:
                        continue
                    kb = self._knowledge_item("shared_case", cid, rev, dig)
                    for mkey in (*_ROLE_META_KEYS, "keyword"):
                        if mkey in ptr and ptr[mkey] is not None:
                            kb.metadata.setdefault(mkey, ptr[mkey])
                    kb.offered_l0 += 1
                    kb.exposed_runs[run_key] = run_status
                    if result_doc is not None and not is_incomplete:
                        kb.citation_checked_runs.add(run_key)
                    if type(sib_elig) is int:
                        kb.eligible_before_limit_sum += sib_elig
                        kb.eligible_samples += 1
                    if (cid, rev) in delivered_cases:
                        deliv_sha, deliv_bytes = delivered_cases[(cid, rev)]
                        if dig is None or deliv_sha == dig:
                            kb.delivered_l1_or_body += 1
                            kb.delivered_bytes += deliv_bytes
                            if (cid, rev) in cited_cases:
                                kb.voluntary_resolved_citations += 1

                # Fold lessons ONLY when attempt-specific post-trimming proof is present; never reconstruct from recall.
                if isinstance(fact_k, dict) and isinstance(fact_k.get("delivered_lessons"), list):
                    delivered_lessons = fact_k["delivered_lessons"]
                else:
                    delivered_lessons = []
                    if (run.get("initial_context") or {}).get("recalled_lessons"):
                        self._knowledge_missing_lesson_proof_attempts += 1
                for item in delivered_lessons:
                    kind = str(item.get("kind") or "lesson")
                    item_id = str(item.get("id") or "")
                    rev = int(item.get("revision") or 1)
                    dig = item.get("sha256")
                    uri = str(item.get("uri") or "")
                    span_bytes = max(0, int(item.get("bytes") or 0))
                    if not item_id:
                        continue
                    kb = self._knowledge_item(kind, item_id, rev, dig)
                    recalled_meta = (
                        recalled_meta_by_key.get((item_id, rev, dig if isinstance(dig, str) else None))
                        or recalled_meta_by_key.get((item_id, rev, None))
                        or {}
                    )
                    for mkey, mval in recalled_meta.items():
                        kb.metadata.setdefault(mkey, mval)
                    for mkey in _ROLE_META_KEYS:
                        if mkey in item and item[mkey] is not None:
                            kb.metadata.setdefault(mkey, item[mkey])
                    kb.offered_l0 += 1
                    kb.delivered_l1_or_body += 1
                    kb.delivered_bytes += span_bytes
                    kb.exposed_runs[run_key] = run_status
                    if result_doc is not None and not is_incomplete:
                        kb.citation_checked_runs.add(run_key)
                    ckey = (kind, item_id, rev, dig)
                    if run_lessons_eligible is not None and ckey not in lesson_eligible_credited:
                        kb.eligible_before_limit_sum += run_lessons_eligible
                        kb.eligible_samples += 1
                        lesson_eligible_credited.add(ckey)
                    if kind == "lesson":
                        # Match full URI including exact project and terminal revision boundary.
                        expected_proj = uri.removeprefix("memory://").split("/", 1)[0] if uri.startswith("memory://") else project
                        if (expected_proj, item_id, rev) in cited_lessons:
                            kb.voluntary_resolved_citations += 1
                    elif (item_id, rev) in cited_cases:
                        kb.voluntary_resolved_citations += 1

    def _autopilot_child_attempts(self, readers: dict[Path, State]) -> set[tuple[str, str]]:
        """Collect all agent_run_ids dispatched by Autopilot across homes, independent of window."""
        children: set[tuple[str, str]] = set()
        for reader in readers.values():
            try:
                rows = reader.read_query(lambda db: db.execute(
                    """SELECT r.project, json_extract(e.document, '$.details.agent_run_id') AS aid
                       FROM autopilot_events e
                       JOIN autopilot_runs r ON r.run_id = e.run_id
                       WHERE e.event = 'leaf_dispatched' AND aid IS NOT NULL""",
                ).fetchall(), timeout=0.05)
            except Exception:
                continue
            for owner, aid in rows:
                if isinstance(owner, str) and isinstance(aid, str):
                    children.add((owner, aid))
        return children

    def _fold_standalone_agent_record(
        self,
        reader: State,
        owner: str,
        aid: str,
        doc: dict[str, Any],
        *,
        in_graph: bool,
    ) -> None:
        try:
            observed = run_inspection.inspect_run(reader, owner, aid)
        except RECEIPT_ERRORS:
            return
        prepared = observed.get("input") or {}
        envelope = prepared.get("leaf_envelope") if prepared.get("available") else None
        if isinstance(envelope, dict) and envelope.get("parent_run_id"):
            return
        raw_req = doc.get("input_request")
        req: dict[str, Any] = raw_req if isinstance(raw_req, dict) else {}
        raw_root = req.get("root")
        root_ref: dict[str, Any] = raw_root if isinstance(raw_root, dict) else {}
        wf_id = str(root_ref.get("id") or "standalone-agent")
        wf_ver = root_ref.get("version")
        node_path = str(req.get("instance") or "root/agent")
        role = str(doc.get("role") or "agent")
        origin = "standalone_graph" if in_graph or req.get("input_origin") == "workflow-port" else "standalone_agent"
        run_key = (owner, aid)
        if not in_graph:
            self._seen_standalone_agents.add(run_key)
            nb = self._node(wf_id, wf_ver, node_path, role, origin)
            nb.active_runs.add(run_key)
            nb.dispatched_attempts += 1
            nb.applicable_token_attempts += 1
            nb.dispatches_by_cause["initial"] += 1
            if doc.get("status") == "succeeded":
                nb.completed_attempts += 1
            elif doc.get("status") in ("failed", "timed_out", "cancelled"):
                nb.failed_attempts += 1
        else:
            nb = self._node(wf_id, wf_ver, node_path, role, "standalone_graph")

        # Telemetry, tokens, compaction observability
        raw_policy = doc.get("policy")
        policy: dict[str, Any] = raw_policy if isinstance(raw_policy, dict) else {}
        has_mcp = policy.get("mode") in ("task-mcp", "workspace-task-mcp") and bool(prepared.get("available"))
        telemetry = observed.get("telemetry") if isinstance(observed.get("telemetry"), dict) else None
        compactions, comp_observable, diag_ok = 0, False, False
        toks: dict[str, int] = {}
        if isinstance(telemetry, dict) and telemetry.get("available"):
            compactions, comp_observable, diag_ok = self._observe_native_tools_for_attempt(
                reader, run_key, telemetry, has_mcp_audit=has_mcp,
            )
            if not diag_ok:
                nb.incomplete_attempts += 1
            toks = normalized_usage(telemetry)
        else:
            nb.incomplete_attempts += 1
            self._incomplete_attempts += 1
        for key in TOKEN_FIELDS:
            nb.tokens[key].append(toks.get(key))
        self._observe_compaction(
            nb, compaction_events=compactions, compaction_observable=comp_observable, diagnostics_ok=diag_ok,
        )

        expected_prompt_sha = (observed.get("prompt") or {}).get("sha256")
        fact = surface_facts.read_attempt_fact(
            reader.root,
            project=owner,
            run_id=aid,
            attempt_id=aid,
            expected_input_digest=doc.get("input_digest"),
            expected_prompt_sha256=expected_prompt_sha,
            flush=False,
        )
        self._observe_prompt_fact(fact, digest_matched=bool(fact and expected_prompt_sha))
        if fact:
            total_prompt_bytes = (fact.get("prompt_sections") or {}).get("total_utf8_bytes")
            self._observe_skill_structures(
                run_key, fact.get("skills"), total_prompt_bytes=total_prompt_bytes, state=reader, project=owner,
            )

        if has_mcp:
            self._observe_mcp_coverage_for_attempt(
                reader,
                run_key,
                owner,
                None,
                {"agent_run_id": aid, "node": node_path, "mode": policy.get("mode"), "grant_sha256": doc.get("scope_grant_sha256")},
                observed,
            )

    def _collect_agent_runs(
        self,
        readers: dict[Path, State],
        query: Callable[[Any], list[Any]],
        *,
        label: str,
        exclude_pairs: set[tuple[str, str]],
        exclude_ids: set[str] | frozenset[str] = frozenset(),
    ) -> dict[tuple[str, str], tuple[str, str, dict[str, Any], State]]:
        selected: dict[tuple[str, str], tuple[str, str, dict[str, Any], State]] = {}
        for reader in readers.values():
            try:
                rows = reader.read_query(query, timeout=0.05)
            except Exception:
                continue
            for owner, aid, raw_doc in rows:
                if (owner, aid) in exclude_pairs or aid in exclude_ids:
                    continue
                try:
                    doc = assets.parse_json(raw_doc, label, finite=True, bounded=True)
                except ValueError:
                    continue
                if not isinstance(doc, dict) or doc.get("kind") != "composition-agent-run":
                    continue
                stamp = str(doc.get("finished") or doc.get("started") or "")
                key = (str(owner), str(aid))
                if key not in selected or stamp > selected[key][0]:
                    selected[key] = (stamp, str(aid), doc, reader)
        return selected

    def observe_standalone_runs(
        self,
        primary: State,
        *,
        project: str | None = None,
        workflow: str | None = None,
        extra_homes: tuple[Path, ...] | list[Path] = (),
        limit: int = 200,
    ) -> None:
        """Fold standalone graph and direct composition-agent runs across deduplicated homes."""
        self._ensure_facts_flushed()
        readers: dict[Path, State] = {primary.root: State(primary.root, read_only=True)}
        for home in extra_homes:
            reader = State(home, read_only=True)
            readers.setdefault(reader.root, reader)

        autopilot_children = self._seen_agent_attempts | self._autopilot_child_attempts(readers)

        # 1. Standalone graph facts: filter by project & workflow BEFORE capping, deduplicate globally, then window
        selected_graphs: dict[tuple[str, str], tuple[str, str, dict[str, Any], State]] = {}
        all_graph_child_attempts: set[str] = set()
        for reader in readers.values():
            self._homes_seen.add(reader.root)
            for fact in surface_facts.iter_standalone_facts(
                reader.root, project=project, kind="graph", workflow=workflow, limit=None, flush=False,
            ):
                for aid in fact.get("leaf_run_ids") or ():
                    if isinstance(aid, str):
                        all_graph_child_attempts.add(aid)
                key = (str(fact["project_digest"]), str(fact["run_id"]))
                stamp = str(fact.get("recorded_at") or "")
                if key not in selected_graphs or stamp > selected_graphs[key][0]:
                    selected_graphs[key] = (stamp, key[1], fact, reader)

        ordered_graphs = sorted(selected_graphs.values(), key=lambda item: (item[0], item[1]), reverse=True)[:limit]
        selected_graph_children: set[str] = set()
        for _, graph_run_id, fact, _reader in ordered_graphs:
            gkey = (str(fact["project_digest"]), graph_run_id)
            if gkey in self._seen_standalone_graphs:
                continue
            self._seen_standalone_graphs.add(gkey)
            wf_id = str(fact.get("workflow_id") or "standalone-graph")
            wf_ver = fact.get("workflow_version")
            for aid in fact.get("leaf_run_ids") or ():
                if isinstance(aid, str):
                    selected_graph_children.add(aid)
            for node in fact.get("nodes") or ():
                nb = self._node(wf_id, wf_ver, str(node["node"]), str(node.get("role") or "agent"), "standalone_graph")
                if node.get("status") == "not_recorded":
                    nb.skipped_runs.add(gkey)
                else:
                    nb.active_runs.add(gkey)
                    nb.dispatched_attempts += 1
                    nb.applicable_token_attempts += 1
                    nb.dispatches_by_cause["initial"] += 1
                    if node.get("status") == "succeeded":
                        nb.completed_attempts += 1
                    elif node.get("status") in ("failed", "timed_out", "cancelled"):
                        nb.failed_attempts += 1
            for tool in fact.get("tool_runs") or ():
                tb = self._declare_tool("workflow", _normalize_workflow_tool(tool.get("capability")), gkey)
                tb.observed_runs.add(gkey)
                tb.calls += 1
                if tool.get("status") in ("failed", "timed_out", "cancelled"):
                    tb.failures += 1

        # 2. Load ALL child attempts of the selected graphs independently of the standalone-agent window limit
        if selected_graph_children:
            child_ids_json = json.dumps(sorted(selected_graph_children))
            child_records = self._collect_agent_runs(
                readers,
                lambda db: db.execute(
                    """SELECT project, id, document FROM agent_runs
                       WHERE (? IS NULL OR project=?)
                         AND id IN (SELECT value FROM json_each(?))""",
                    (project, project, child_ids_json),
                ).fetchall(),
                label="Standalone graph child run",
                exclude_pairs=autopilot_children,
            )
            for (owner, aid), (_, _, doc, reader) in sorted(child_records.items()):
                self._fold_standalone_agent_record(reader, owner, aid, doc, in_graph=True)

        # 3. Direct standalone composition-agent runs: filter project & workflow in SQL FIRST, deduplicate, then window
        selected_agents = self._collect_agent_runs(
            readers,
            lambda db: db.execute(
                """SELECT project, id, document FROM agent_runs
                   WHERE (? IS NULL OR project=?)
                     AND json_extract(document, '$.kind') = 'composition-agent-run'
                     AND (? IS NULL OR COALESCE(json_extract(document, '$.input_request.root.id'), 'standalone-agent') = ?)
                   ORDER BY rowid DESC""",
                (project, project, workflow, workflow),
            ).fetchall(),
            label="Standalone agent run",
            exclude_pairs=autopilot_children,
            exclude_ids=all_graph_child_attempts,
        )
        ordered_agents = sorted(selected_agents.values(), key=lambda item: (item[0], item[1]), reverse=True)[:limit]
        for _, aid, doc, reader in ordered_agents:
            owner = str(doc.get("project") or "")
            self._fold_standalone_agent_record(reader, owner, aid, doc, in_graph=False)

    def _correlation_stats(self, run_keys: set[tuple[str, str]]) -> tuple[int, int, int, int | None, int]:
        """Return (exposed_with_outcome, failure_retries_total, failure_retry_runs, quality_escapes_total_or_none, unknown_feedback_runs)."""
        exposed = 0
        retry_total = 0
        retry_runs = 0
        escapes_total = 0
        feedback_observed_runs = 0
        unknown_feedback_runs = 0
        for rkey in run_keys:
            outcome = self._run_outcomes.get(rkey)
            if outcome is None:
                continue
            exposed += 1
            retries = int(outcome.get("failure_retries") or 0)
            retry_total += retries
            if retries > 0:
                retry_runs += 1
            escapes = outcome.get("quality_escapes")
            if type(escapes) is int:
                feedback_observed_runs += 1
                if escapes > 0:
                    escapes_total += escapes
            else:
                unknown_feedback_runs += 1
        escapes_out: int | None = escapes_total if feedback_observed_runs > 0 else None
        return exposed, retry_total, retry_runs, escapes_out, unknown_feedback_runs

    def _build_triage_advisories(self) -> dict[str, Any]:
        """Build strictly read-only, anti-Goodhart 4-quadrant triage advisories."""
        rare_guard_exempt: list[dict[str, Any]] = []
        high_byte_always_on: list[dict[str, Any]] = []
        offered_zero_citation: list[dict[str, Any]] = []
        high_failure_or_escape: list[dict[str, Any]] = []

        def _record_rare_guard(base: dict[str, Any], offered_runs: int, verified_hits: int) -> None:
            rare_guard_exempt.append({
                **base,
                "offered_runs": offered_runs,
                "verified_hits": verified_hits,
                "reason": "rare_guard_immunity",
                "advisory_only": True,
            })

        def _record_zero_citation(base: dict[str, Any], offered_runs: int) -> None:
            offered_zero_citation.append({
                **base,
                "offered_runs": offered_runs,
                "verified_hits": 0,
                "recommendation": "inspect_indexing_or_relevance",
                "auto_prune_forbidden": True,
                "advisory_only": True,
            })

        def _maybe_record_correlated(base: dict[str, Any], run_keys: set[tuple[str, str]]) -> None:
            exposed, retry_total, retry_runs, escapes_total, unknown_fb = self._correlation_stats(run_keys)
            has_escape = escapes_total is not None and escapes_total > 0
            if exposed > 0 and (
                has_escape
                or (retry_total >= ELEVATED_FAILURE_RETRY_MIN_TOTAL and retry_runs / exposed >= ELEVATED_FAILURE_RETRY_RUN_RATE)
            ):
                high_failure_or_escape.append({
                    **base,
                    "exposed_runs": exposed,
                    "failure_retries_total": retry_total,
                    "quality_escapes_total": escapes_total,
                    "unknown_feedback_runs": unknown_fb,
                    "label": "correlation_only_requires_paired_eval",
                    "advisory_only": True,
                })

        for b in sorted(self._skills.values(), key=lambda x: (x.skill_id, x.revision or "")):
            role = classify_component_role(
                b.skill_id,
                kind="skill",
                inline_runs=len(b.inline_runs),
                indexed_runs=len(b.indexed_runs),
                metadata=b.metadata or None,
            )
            skill_base: dict[str, Any] = {
                "surface": "skill",
                "id": b.skill_id,
                "revision": b.revision,
                "component_role": role,
            }
            offered = len(b.offered_runs)
            body_reads = len(b.body_read_runs)
            if role == "safety_guard" and (body_reads == 0 or offered < OFFERED_ZERO_CITATION_MIN_RUNS):
                _record_rare_guard(skill_base, offered, body_reads)
            elif role == "always_on_guidance":
                med_bytes: float | None = (
                    float(median(b.inline_rendered_bytes_samples))
                    if b.inline_rendered_bytes_samples
                    else (float(b.size_bytes) if b.size_bytes is not None else None)
                )
                med_share: float | None = (
                    round(float(median(b.inline_prompt_share_samples)), 6)
                    if b.inline_prompt_share_samples
                    else None
                )
                if (med_bytes is not None and med_bytes >= HIGH_BYTE_ALWAYS_ON_BYTES) or (
                    med_share is not None and med_share >= HIGH_BYTE_ALWAYS_ON_SHARE
                ):
                    high_byte_always_on.append({
                        **skill_base,
                        "inline_runs": len(b.inline_runs),
                        "median_bytes": med_bytes,
                        "median_prompt_share": med_share,
                        "recommendation": "paired_ab_ablation",
                        "auto_prune_forbidden": True,
                        "advisory_only": True,
                    })
            elif (
                role == "ondemand_knowledge"
                and len(b.indexed_runs) >= OFFERED_ZERO_CITATION_MIN_RUNS
                and len(b.read_coverage_observed_runs & b.indexed_runs) >= OFFERED_ZERO_CITATION_MIN_RUNS
                and body_reads == 0
                and b.unverified_bytes == 0
            ):
                _record_zero_citation(
                    {"surface": "skill", "kind": "indexed_skill", "id": b.skill_id, "revision": b.revision, "component_role": role},
                    len(b.indexed_runs),
                )
            _maybe_record_correlated(skill_base, b.offered_runs)

        for kb in sorted(self._knowledge.values(), key=lambda x: (x.kind, x.item_id, x.revision, x.digest or "")):
            role = classify_component_role(kb.item_id, kind=kb.kind, metadata=kb.metadata)
            knowledge_base: dict[str, Any] = {
                "surface": "knowledge",
                "kind": kb.kind,
                "id": kb.item_id,
                "revision": kb.revision,
                "digest": kb.digest,
                "component_role": role,
            }
            exposed_runs = len(kb.exposed_runs)
            checked_runs = len(kb.citation_checked_runs)
            if role == "safety_guard" and (
                kb.voluntary_resolved_citations == 0 or exposed_runs < OFFERED_ZERO_CITATION_MIN_RUNS
            ):
                _record_rare_guard(knowledge_base, exposed_runs, kb.voluntary_resolved_citations)
            elif (
                role == "ondemand_knowledge"
                and exposed_runs >= OFFERED_ZERO_CITATION_MIN_RUNS
                and checked_runs >= OFFERED_ZERO_CITATION_MIN_RUNS
                and kb.voluntary_resolved_citations == 0
            ):
                _record_zero_citation(knowledge_base, exposed_runs)
            _maybe_record_correlated(knowledge_base, set(kb.exposed_runs))

        return {
            "execution_authorized": False,
            "advisory_only": True,
            "auto_prune_forbidden": True,
            "rare_guard_immunity": True,
            "thresholds": {
                "high_byte_always_on_bytes": HIGH_BYTE_ALWAYS_ON_BYTES,
                "high_byte_always_on_share": HIGH_BYTE_ALWAYS_ON_SHARE,
                "always_on_min_inline_runs": ALWAYS_ON_MIN_INLINE_RUNS,
                "offered_zero_citation_min_runs": OFFERED_ZERO_CITATION_MIN_RUNS,
                "elevated_failure_retry_min_total": ELEVATED_FAILURE_RETRY_MIN_TOTAL,
                "elevated_failure_retry_run_rate": ELEVATED_FAILURE_RETRY_RUN_RATE,
            },
            "rare_guard_exempt": rare_guard_exempt,
            "high_byte_always_on_candidates": high_byte_always_on,
            "offered_zero_citation_candidates": offered_zero_citation,
            "high_failure_or_escape_correlated": high_failure_or_escape,
        }

    def summarize(self) -> dict[str, Any]:
        skills_rows = [
            {
                "skill_id": b.skill_id,
                "revision": b.revision,
                "source_kind": b.source_kind,
                "component_role": classify_component_role(
                    b.skill_id,
                    kind="skill",
                    inline_runs=len(b.inline_runs),
                    indexed_runs=len(b.indexed_runs),
                    metadata=b.metadata or None,
                ),
                "declared_runs": len(b.declared_runs),
                "offered_runs": len(b.offered_runs),
                "inline_runs": len(b.inline_runs),
                "indexed_runs": len(b.indexed_runs),
                "body_read_runs": len(b.body_read_runs),
                "body_read_calls": b.body_read_calls,
                "unique_bytes": b.unique_bytes,
                "repeated_bytes": b.repeated_bytes,
                "unverified_bytes": b.unverified_bytes,
                "structural": {
                    "files": b.files,
                    "headings": b.headings,
                    "size_bytes": b.size_bytes,
                    "duplicated_rendered_bytes": b.duplicated_rendered_bytes,
                },
                "coverage": {
                    "complete_attempts": b.complete_attempts,
                    "incomplete_attempts": b.incomplete_attempts,
                    "native_delivery_known_attempts": b.native_delivery_known_attempts,
                },
            }
            for b in sorted(self._skills.values(), key=lambda x: (x.skill_id, x.revision or ""))
        ]

        nodes_rows = []
        for b in sorted(self._nodes.values(), key=lambda x: (x.origin, x.workflow_id, x.node, x.role)):
            causes = {c: b.dispatches_by_cause.get(c, 0) for c in DISPATCH_CAUSES}
            comp_status = "observed" if b.compaction_supported_attempts > 0 else "unknown"
            cache_rows = (
                {
                    "total_input_tokens": b.tokens["total_input_tokens"][idx],
                    "cached_input_tokens": b.tokens["cached_input_tokens"][idx],
                    "cache_write_tokens": b.tokens["cache_write_tokens"][idx],
                }
                for idx in range(len(b.tokens["total_input_tokens"]))
            )
            nodes_rows.append({
                "workflow_id": b.workflow_id,
                "workflow_version": b.workflow_version,
                "node": b.node,
                "role": b.role,
                "origin": b.origin,
                "active_runs": len(b.active_runs),
                "skipped_runs": len(b.skipped_runs),
                "carried_runs": len(b.carried_runs),
                "dispatched_attempts": b.dispatched_attempts,
                "completed_attempts": b.completed_attempts,
                "failed_attempts": b.failed_attempts,
                "incomplete_attempts": b.incomplete_attempts,
                "dispatches_by_cause": causes,
                "rework_dispatches": causes["failure_retry"] + causes["review_replacement"],
                "waits": b.waits,
                "reviewer_rejections": b.reviewer_rejections,
                "wall_s": {
                    "samples": len(b.wall_samples),
                    "median": median(b.wall_samples) if b.wall_samples else None,
                    "p95": _p95(b.wall_samples),
                },
                "active_s": {
                    "samples": len(b.active_samples),
                    "total": round(sum(b.active_samples), 6) if b.active_samples else None,
                    "median": median(b.active_samples) if b.active_samples else None,
                },
                "tokens": {k: _token_sum(b.tokens[k]) for k in TOKEN_FIELDS},
                "cache_metrics": cache_token_summary(
                    cache_rows,
                    applicable_attempts=max(b.applicable_token_attempts, len(b.tokens["total_input_tokens"])),
                    complete_override=False if b.run_incomplete else None,
                ),
                "compaction": {
                    "status": comp_status,
                    "observed_events": b.compaction_observed_events if comp_status == "observed" else None,
                    "supported_attempts": b.compaction_supported_attempts,
                    "unknown_attempts": b.compaction_unknown_attempts,
                },
            })

        knowledge_rows = []
        for b in sorted(self._knowledge.values(), key=lambda x: (x.kind, x.item_id, x.revision, x.digest or "")):
            exposed = len(b.exposed_runs)
            completed = sum(1 for st in b.exposed_runs.values() if st == "completed")
            failed = sum(1 for st in b.exposed_runs.values() if st in ("failed", "expired"))
            knowledge_rows.append({
                "kind": b.kind,
                "id": b.item_id,
                "revision": b.revision,
                "digest": b.digest,
                "component_role": classify_component_role(b.item_id, kind=b.kind, metadata=b.metadata),
                "eligible_before_limit": b.eligible_before_limit_sum if b.eligible_samples > 0 else None,
                "offered_l0": b.offered_l0,
                "delivered_l1_or_body": b.delivered_l1_or_body,
                "delivered_bytes": b.delivered_bytes,
                "voluntary_resolved_citations": b.voluntary_resolved_citations,
                "outcome_correlation": {
                    "exposed_runs": exposed,
                    "completed_runs": completed,
                    "failed_runs": failed,
                    "completion_rate": round(completed / exposed, 6) if exposed > 0 else None,
                    "advisory_only": True,
                    "denominator": "distinct_exposed_runs",
                },
            })

        tools_rows = [
            {
                "tool_kind": b.tool_kind,
                "tool_name": b.tool_name,
                "declared_runs": len(b.declared_runs),
                "effective_runs": len(b.effective_runs),
                "observed_runs": len(b.observed_runs),
                "calls": b.calls,
                "failures": b.failures,
                "denials": b.denials,
                "result_bytes": b.result_bytes,
                "unique_read_bytes": b.unique_read_bytes,
                "repeated_read_bytes": b.repeated_read_bytes,
                "unverified_read_bytes": b.unverified_read_bytes,
                "coverage": {
                    "complete_attempts": b.complete_attempts,
                    "incomplete_attempts": b.incomplete_attempts,
                    "clipped_audits": b.clipped_audits,
                },
            }
            for b in sorted(self._tools.values(), key=lambda x: (x.tool_kind, x.tool_name))
        ]

        sections_rows = [
            {
                "section": b.section,
                "order_min": b.order_min,
                "order_max": b.order_max,
                "render_paths": sorted(b.render_paths),
                "attempts": len(b.utf8_bytes_samples),
                "utf8_bytes_total": sum(b.utf8_bytes_samples),
                "utf8_bytes_median": median(b.utf8_bytes_samples) if b.utf8_bytes_samples else None,
                "utf8_bytes_p95": _p95([float(v) for v in b.utf8_bytes_samples]),
                "share_median": round(float(median(b.share_samples)), 6) if b.share_samples else None,
                "repeats_total": b.repeats_total,
                "source_bytes_total": b.source_bytes_total if b.source_bytes_samples > 0 else None,
            }
            for b in sorted(self._sections.values(), key=lambda x: (x.order_min if x.order_min is not None else 999, x.section))
        ]

        return {
            "skills": skills_rows,
            "nodes": nodes_rows,
            "knowledge": knowledge_rows,
            "tools": tools_rows,
            "prompt_sections": sections_rows,
            "prompt_sections_summary": {
                "observed_attempts": self._sidecar_observed_attempts,
                "missing_sidecar_attempts": self._sidecar_missing_attempts,
                "digest_matched_attempts": self._digest_matched_attempts,
                "unattributed_bytes_total": self._unattributed_bytes_total,
                "spilled_bytes_total": self._spilled_bytes_total,
            },
            "knowledge_summary": {
                "eligible_before_limit_total": self._knowledge_eligible_total if self._knowledge_eligible_samples > 0 else None,
                "missing_pre_truncation_runs": self._knowledge_missing_pre_trunc_runs,
                "missing_lesson_proof_attempts": self._knowledge_missing_lesson_proof_attempts,
            },
            "coverage": {
                "autopilot_runs": len(self._seen_autopilot_runs),
                "standalone_graphs": len(self._seen_standalone_graphs),
                "standalone_agents": len(self._seen_standalone_agents),
                "sidecar_observed_attempts": self._sidecar_observed_attempts,
                "sidecar_missing_attempts": self._sidecar_missing_attempts,
                "incomplete_attempts": self._incomplete_attempts,
                "deduplicated_homes": len(self._homes_seen),
            },
            "triage_advisories": self._build_triage_advisories(),
        }

    def contributing_run_ids(self) -> dict[str, dict[str, list[str]]]:
        """Return deduplicated Autopilot run IDs that contributed to each component or tool."""
        skills_inline: dict[str, set[str]] = defaultdict(set)
        skills_indexed: dict[str, set[str]] = defaultdict(set)
        knowledge_offered: dict[str, set[str]] = defaultdict(set)
        tools_observed: dict[str, set[str]] = defaultdict(set)
        for b in self._skills.values():
            for rk in b.inline_runs:
                if rk in self._seen_autopilot_runs:
                    skills_inline[b.skill_id].add(rk[1])
            for rk in b.indexed_runs:
                if rk in self._seen_autopilot_runs:
                    skills_indexed[b.skill_id].add(rk[1])
        for kb in self._knowledge.values():
            for rk in kb.exposed_runs:
                if rk in self._seen_autopilot_runs:
                    knowledge_offered[kb.item_id].add(rk[1])
        for (tk, tn), tb in self._tools.items():
            tkey = f"{tk}:{tn}"
            for rk in tb.observed_runs:
                if rk in self._seen_autopilot_runs:
                    tools_observed[tkey].add(rk[1])
        return {
            "skills_inline": {k: sorted(v) for k, v in skills_inline.items()},
            "skills_indexed": {k: sorted(v) for k, v in skills_indexed.items()},
            "knowledge_offered": {k: sorted(v) for k, v in knowledge_offered.items()},
            "tools": {k: sorted(v) for k, v in tools_observed.items()},
        }


def _empty_triage_skeleton(raw: object, *, compact: bool = False) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    if compact:
        return {
            "execution_authorized": False,
            "advisory_only": True,
            "auto_prune_forbidden": True,
            "rare_guard_immunity": True,
            **{k: [] for k in TRIAGE_QUADRANT_KEYS},
        }
    return {**raw, **{k: [] for k in TRIAGE_QUADRANT_KEYS}}


def surfaces_skeleton(surfaces: dict[str, Any]) -> dict[str, Any]:
    """Return the fixed empty-lists skeleton used to reserve byte budget before sizing buckets."""
    skeleton = {**surfaces, **{k: [] for k in _SURFACE_LIST_KEYS}, "truncated": True}
    if (triage := _empty_triage_skeleton(surfaces.get("triage_advisories"))) is not None:
        skeleton["triage_advisories"] = triage
    return skeleton


def bound_surfaces(surfaces: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    """Keep all five surface keys and triage safety flags present while fitting strictly inside max_bytes."""
    if type(max_bytes) is not int or max_bytes < MIN_BOUNDED_SURFACE_BYTES:
        raise ValueError(f"max_bytes must be an integer >= {MIN_BOUNDED_SURFACE_BYTES}, got {max_bytes!r}")
    skeleton = {**surfaces, **{k: [] for k in _SURFACE_LIST_KEYS}}
    triage_src = surfaces.get("triage_advisories")
    if (triage_skel := _empty_triage_skeleton(triage_src)) is not None:
        skeleton["triage_advisories"] = triage_skel

    # Trim optional metadata progressively on tight budgets while preserving safety flags and surface keys.
    truncated = False
    if len(canonical_json_bytes({**skeleton, "truncated": True})) > max_bytes:
        truncated = True
        if (compact_triage := _empty_triage_skeleton(triage_src, compact=True)) is not None:
            skeleton["triage_advisories"] = compact_triage
        for optional_key in ("prompt_sections_summary", "knowledge_summary", "coverage"):
            if len(canonical_json_bytes({**skeleton, "truncated": True})) <= max_bytes:
                break
            skeleton.pop(optional_key, None)

    min_size = len(canonical_json_bytes({**skeleton, "truncated": True}))
    if min_size > max_bytes:
        raise ValueError(f"Compact surface skeleton ({min_size} bytes) exceeds max_bytes ({max_bytes})")

    def _pack(dest: list[Any], items: Iterable[Any]) -> None:
        nonlocal truncated
        for row in items:
            dest.append(row)
            if len(canonical_json_bytes({**skeleton, "truncated": True})) > max_bytes:
                dest.pop()
                truncated = True
                break

    for key in _SURFACE_LIST_KEYS:
        _pack(skeleton[key], surfaces.get(key, ()))
    if isinstance(triage_src, dict) and isinstance(skeleton.get("triage_advisories"), dict):
        for qkey in TRIAGE_QUADRANT_KEYS:
            _pack(skeleton["triage_advisories"][qkey], triage_src.get(qkey, ()))
    if truncated:
        skeleton["truncated"] = True
    return skeleton
