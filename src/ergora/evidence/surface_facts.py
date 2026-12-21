"""Host-private disposable numeric observations for passive full-surface telemetry.

All records contain bounded identifiers, numeric counters, and closed enums ONLY —
zero raw task text, completions, queries, commands, user paths, or secrets.
Every write and read is strictly best-effort and non-blocking: missing, unwritable,
corrupt, or oversized sidecars degrade optional telemetry coverage only and never
affect dispatch, execution, billing, authorization, or core replay.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ergora.identity import canonical_json_bytes, sha256
from ergora.storage import assets

SCHEMA_VERSION = 1
MAX_FACT_BYTES = 65_536
_MAX_POINTERS = 32
_MAX_SECTIONS = 32
_MAX_SKILLS = 64
_MAX_STANDALONE_NODES = 128

ORIGINS = frozenset({"autopilot", "standalone_graph", "standalone_agent"})
RENDER_PATHS = frozenset({"ordinary", "shared_prefix", "shared_prefix_compact", "workflow_port"})
PROMPT_SECTIONS = (
    "workflow_instructions",
    "agent_instructions",
    "inline_skills",
    "indexed_skills",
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

_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}$")
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_NODE_PATH_RE = re.compile(r"^root(?:/[A-Za-z0-9][A-Za-z0-9_-]{0,63}){0,15}$")
_MATCH_REASON_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def project_digest(project: str) -> str:
    if not isinstance(project, str) or not project:
        raise ValueError("Project identifier must be a non-empty string")
    return hashlib.sha256(project.encode("utf-8")).hexdigest()[:16]


def _safe_segment(value: str, label: str) -> str:
    if not isinstance(value, str) or _SAFE_SEGMENT_RE.fullmatch(value) is None:
        raise ValueError(f"Invalid {label}")
    return value


def _bounded_slug(value: object, label: str, *, allow_none: bool = False) -> str | None:
    if value is None and allow_none:
        return None
    if not isinstance(value, str) or _SLUG_RE.fullmatch(value) is None:
        raise ValueError(f"Invalid {label}")
    return value


def _bounded_node(value: object, *, allow_none: bool = False) -> str | None:
    if value is None and allow_none:
        return None
    if not isinstance(value, str) or _NODE_PATH_RE.fullmatch(value) is None:
        raise ValueError("Invalid leaf node path")
    return value


def _nonneg_int(value: object, label: str, *, allow_none: bool = False) -> int | None:
    if value is None and allow_none:
        return None
    if type(value) is not int or value < 0:
        raise ValueError(f"Invalid {label}")
    return value


def _opt_sha256(value: object, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not sha256(value):
        raise ValueError(f"Invalid {label}")
    return value


def _unit_float(value: object, label: str) -> float:
    if not isinstance(value, int | float) or isinstance(value, bool):
        raise ValueError(f"Invalid {label}")
    num = float(value)
    if not math.isfinite(num) or not 0.0 <= num <= 1.0001:
        raise ValueError(f"Invalid {label}")
    return round(num, 6)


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
    items = raw.get("sections")
    if not isinstance(items, list) or len(items) > _MAX_SECTIONS:
        raise ValueError("Invalid prompt sections list")
    cleaned: list[dict[str, Any]] = []
    for row in items:
        if not isinstance(row, dict):
            raise ValueError("Invalid prompt section row")
        sec = row.get("section")
        if sec not in _PROMPT_SECTION_SET:
            raise ValueError(f"Unknown prompt section {sec!r}")
        cleaned.append({
            "section": sec,
            "order": _nonneg_int(row.get("order"), "section order"),
            "utf8_bytes": _nonneg_int(row.get("utf8_bytes"), "section utf8_bytes"),
            "share": _unit_float(row.get("share", 0.0), "section share"),
            "repeats": _nonneg_int(row.get("repeats", 1), "section repeats"),
            "source_bytes": _nonneg_int(row.get("source_bytes"), "section source_bytes", allow_none=True),
        })
    return {
        "render_path": render_path,
        "total_utf8_bytes": total_bytes,
        "unattributed_bytes": unattributed,
        "spilled_bytes": spilled,
        "sections": cleaned,
    }


def _sanitize_knowledge(raw: object) -> dict[str, Any] | None:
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
            "id": _bounded_slug(item.get("id"), "knowledge id"),
            "revision": _nonneg_int(item.get("revision"), "knowledge revision"),
            "sha256": _opt_sha256(item.get("sha256"), "knowledge sha256"),
            "match_reason": match_reason,
        })
    return {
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
        cleaned.append({
            "name": _bounded_slug(item.get("name"), "skill name"),
            "digest": _opt_sha256(item.get("digest"), "skill digest"),
            "delivery": delivery,
            "files": _nonneg_int(item.get("files"), "skill files", allow_none=True),
            "headings": _nonneg_int(item.get("headings"), "skill headings", allow_none=True),
            "source_bytes": _nonneg_int(item.get("source_bytes"), "skill source_bytes", allow_none=True),
            "rendered_bytes": _nonneg_int(item.get("rendered_bytes", 0), "skill rendered_bytes"),
            "duplicated_bytes": _nonneg_int(item.get("duplicated_bytes", 0), "skill duplicated_bytes"),
        })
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
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "origin": origin,
        "project_digest": project_digest(project),
        "run_id": _safe_segment(run_id, "run_id"),
        "attempt_id": _safe_segment(attempt_id, "attempt_id"),
        "node": _bounded_node(payload.get("node"), allow_none=True),
        "round": _nonneg_int(payload.get("round"), "round", allow_none=True),
        "workflow_id": _bounded_slug(payload.get("workflow_id"), "workflow_id", allow_none=True),
        "workflow_version": _bounded_slug(payload.get("workflow_version"), "workflow_version", allow_none=True),
        "manifest_digest": _opt_sha256(payload.get("manifest_digest"), "manifest_digest"),
        "input_digest": _opt_sha256(payload.get("input_digest"), "input_digest"),
        "prompt_sha256": _opt_sha256(payload.get("prompt_sha256"), "prompt_sha256"),
        "prompt_bytes": _nonneg_int(payload.get("prompt_bytes"), "prompt_bytes", allow_none=True),
        "recorded_at": payload.get("recorded_at") if isinstance(payload.get("recorded_at"), str) and len(payload["recorded_at"]) <= 64 else datetime.now(UTC).isoformat(),
    }
    if (sections := _sanitize_prompt_sections(payload.get("prompt_sections"))) is not None:
        record["prompt_sections"] = sections
    if (knowledge := _sanitize_knowledge(payload.get("knowledge"))) is not None:
        record["knowledge"] = knowledge
    if (skills := _sanitize_skills(payload.get("skills"))) is not None:
        record["skills"] = skills
    return record


def _safe_ensure_dir(base: Path, target_dir: Path) -> bool:
    for ancestor in (base, *target_dir.parents):
        if ancestor == base.parent:
            break
        try:
            if assets.is_link(ancestor):
                return False
        except FileNotFoundError:
            continue
    target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return not assets.is_link(target_dir)


def _write_json_best_effort(state_root: Path, path: Path, record: dict[str, Any]) -> bool:
    try:
        raw = canonical_json_bytes(record)
        if len(raw) > MAX_FACT_BYTES:
            return False
        root = _surfaces_root(state_root)
        if not _safe_ensure_dir(root, path.parent):
            return False
        if os.path.lexists(path) and assets.is_link(path):
            return False
        assets.write_atomic_bytes(path, raw, mode=0o600)
        return True
    except (OSError, ValueError, TypeError, RecursionError):
        return False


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
        target = attempt_fact_path(state_root, project=project, run_id=run_id, attempt_id=attempt_id)
        return _write_json_best_effort(state_root, target, record)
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
        cleaned = _sanitize_knowledge(knowledge)
        if cleaned is None:
            return False
        record = {
            "schema_version": SCHEMA_VERSION,
            "project_digest": project_digest(project),
            "run_id": _safe_segment(run_id, "run_id"),
            "knowledge": cleaned,
            "recorded_at": datetime.now(UTC).isoformat(),
        }
        target = run_knowledge_path(state_root, project=project, run_id=run_id)
        return _write_json_best_effort(state_root, target, record)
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
        status = payload.get("status", "unknown")
        if not isinstance(status, str) or _MATCH_REASON_RE.fullmatch(status) is None:
            status = "unknown"
        nodes_raw = payload.get("nodes") or []
        if not isinstance(nodes_raw, list) or len(nodes_raw) > _MAX_STANDALONE_NODES:
            return False
        nodes: list[dict[str, Any]] = []
        for row in nodes_raw:
            if not isinstance(row, dict):
                return False
            nodes.append({
                "node": _bounded_node(row.get("node")),
                "role": _bounded_slug(row.get("role", "agent"), "node role"),
                "kind": _bounded_slug(row.get("kind", "agent"), "node kind"),
                "status": _bounded_slug(row.get("status", "unknown"), "node status"),
                "attempt_id": _safe_segment(row["attempt_id"], "attempt_id") if row.get("attempt_id") else None,
            })
        tool_runs_raw = payload.get("tool_runs") or []
        if not isinstance(tool_runs_raw, list) or len(tool_runs_raw) > _MAX_STANDALONE_NODES:
            return False
        tool_runs: list[dict[str, Any]] = []
        for row in tool_runs_raw:
            if not isinstance(row, dict):
                return False
            tool_runs.append({
                "node": _bounded_node(row.get("node"), allow_none=True),
                "capability": _bounded_slug(row.get("capability"), "tool capability"),
                "status": _bounded_slug(row.get("status", "unknown"), "tool status"),
            })
        leaf_ids_raw = payload.get("leaf_run_ids") or []
        if not isinstance(leaf_ids_raw, list) or len(leaf_ids_raw) > _MAX_STANDALONE_NODES:
            return False
        leaf_ids = [_safe_segment(aid, "leaf_run_id") for aid in leaf_ids_raw]
        record: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "origin": "standalone_graph" if kind == "graph" else "standalone_agent",
            "kind": kind,
            "project_digest": project_digest(project),
            "project_id_slug": _bounded_slug(project, "project", allow_none=True),
            "run_id": _safe_segment(run_id, "run_id"),
            "workflow_id": _bounded_slug(payload.get("workflow_id"), "workflow_id", allow_none=True),
            "workflow_version": _bounded_slug(payload.get("workflow_version"), "workflow_version", allow_none=True),
            "manifest_digest": _opt_sha256(payload.get("manifest_digest"), "manifest_digest"),
            "status": status,
            "nodes": nodes,
            "tool_runs": tool_runs,
            "leaf_run_ids": leaf_ids,
            "recorded_at": payload.get("recorded_at") if isinstance(payload.get("recorded_at"), str) and len(payload["recorded_at"]) <= 64 else datetime.now(UTC).isoformat(),
        }
        target = standalone_fact_path(state_root, project=project, kind=kind, run_id=run_id)
        return _write_json_best_effort(state_root, target, record)
    except (OSError, ValueError, TypeError, RecursionError):
        return False


def _read_json_best_effort(path: Path) -> dict[str, Any] | None:
    try:
        raw = assets.read_regular_bytes(path, max_bytes=MAX_FACT_BYTES, reject_symlink_ancestors=True)
        parsed = assets.parse_json(raw.decode("utf-8"), "Surface observation", finite=True, bounded=True)
        if not isinstance(parsed, dict) or parsed.get("schema_version") != SCHEMA_VERSION:
            return None
        return parsed
    except (OSError, ValueError, TypeError, UnicodeDecodeError, RecursionError):
        return None


def read_attempt_fact(
    state_root: Path,
    *,
    project: str,
    run_id: str,
    attempt_id: str,
    expected_input_digest: str | None = None,
    expected_prompt_sha256: str | None = None,
) -> dict[str, Any] | None:
    """Read and validate one optional per-attempt surface observation. Never raises."""
    try:
        target = attempt_fact_path(state_root, project=project, run_id=run_id, attempt_id=attempt_id)
        parsed = _read_json_best_effort(target)
        if parsed is None:
            return None
        validated = _sanitize_attempt_fact(project=project, run_id=run_id, attempt_id=attempt_id, payload=parsed)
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


def read_run_knowledge_fact(state_root: Path, *, project: str, run_id: str) -> dict[str, Any] | None:
    """Read and validate optional run-level pre-truncation knowledge counts. Never raises."""
    try:
        target = run_knowledge_path(state_root, project=project, run_id=run_id)
        parsed = _read_json_best_effort(target)
        if parsed is None:
            return None
        expected_digest = project_digest(project)
        if parsed.get("project_digest") != expected_digest or parsed.get("run_id") != run_id:
            return None
        cleaned = _sanitize_knowledge(parsed.get("knowledge"))
        if cleaned is None:
            return None
        return {**parsed, "knowledge": cleaned}
    except (OSError, ValueError, TypeError, RecursionError):
        return None


def iter_standalone_facts(
    state_root: Path,
    *,
    project: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Read bounded standalone graph/agent observations cleanly, ignoring corrupt entries."""
    results: list[dict[str, Any]] = []
    try:
        base = _surfaces_root(state_root) / "_standalone"
        if not base.exists() or assets.is_link(base) or not base.is_dir():
            return results
        if project is not None:
            dirs = [base / project_digest(project)]
        else:
            dirs = sorted(p for p in base.iterdir() if p.is_dir() and not assets.is_link(p))
        for pdir in dirs:
            if not pdir.exists() or assets.is_link(pdir) or not pdir.is_dir():
                continue
            for entry in sorted(pdir.iterdir()):
                if len(results) >= limit:
                    return results
                if not entry.name.endswith(".json") or assets.is_link(entry):
                    continue
                parsed = _read_json_best_effort(entry)
                if parsed is None:
                    continue
                if parsed.get("kind") not in STANDALONE_KINDS or parsed.get("origin") not in ORIGINS:
                    continue
                results.append(parsed)
    except (OSError, ValueError, TypeError, RecursionError):
        return results
    return results
