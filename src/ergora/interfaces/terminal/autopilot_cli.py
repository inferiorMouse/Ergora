"""CLI subcommands for config-driven Autopilot runs, saved profiles, and Supervisor chat."""

from __future__ import annotations

import argparse
import json
import re
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ergora.autopilot import handoff, supervisor
from ergora.autopilot.coordination import engine
from ergora.autopilot.policy import profiles, slice_metrics
from ergora.definitions.workflows import presets_by_id
from ergora.interfaces.terminal.exp_cli import maybe_emit_advisory
from ergora.review import findings as review_findings
from ergora.review import ledger, tiering
from ergora.storage.assets import parse_json, read_raw, without_publication_recovery, write_atomic_text
from ergora.storage.state import State, resolve_home

_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_CONTROL_SPACE_RE = re.compile(r"[\x00-\x1f\x7f]+")
_MAX_STREAM_ERROR_CHARS = 240
_STREAM_ERROR_EVENTS = frozenset({"leaf_failed", "run_failed", "run_expired"})
_TERMINAL_FAILURE_STATUSES = frozenset({"failed", "expired"})


@dataclass(frozen=True)
class AdmissionFormatLimits:
    """Display truncation bounds for read-only ``run.admission`` summaries."""

    max_routes: int = 12
    max_context_files: int = 6
    max_evidence_files: int = 6
    max_diagnostics: int = 12


def _clean_inline(value: Any) -> str:
    stripped = _ANSI_ESCAPE_RE.sub("", value) if isinstance(value, str) else ""
    return " ".join(_CONTROL_SPACE_RE.sub(" ", stripped).split())


def _format_context_files(raw_files: Any, max_items: int) -> str:
    if not isinstance(raw_files, list):
        return "none"
    files = [cleaned for item in raw_files if isinstance(item, str) and (cleaned := _clean_inline(item))]
    if not files:
        return "none"
    shown = files[:max_items]
    extra = len(files) - len(shown)
    summary = ", ".join(shown)
    suffix = f", +{extra} more" if extra else ""
    return f"{len(files)} ({summary}{suffix})"


def _format_admission_header_lines(
    mode: str, context: dict[str, Any] | None, *, sub: str, max_context_files: int,
) -> list[str]:
    lines: list[str] = []
    access = _clean_inline(context.get("access")) if context is not None else ""
    mode_parts = [part for part in (f"mode={mode}" if mode else "", f"access={access}" if access else "") if part]
    if mode_parts:
        lines.append(f"{sub}Mode/Access : {' | '.join(mode_parts)}")
    if context is None:
        return lines
    material_parts: list[str] = []
    task_text = context.get("task_text_provided")
    if isinstance(task_text, bool):
        material_parts.append(f"task_text={'yes' if task_text else 'no'}")
    if "task_file" in context:
        task_file = _clean_inline(context.get("task_file"))
        material_parts.append(f"task_file={task_file or 'none'}")
    if "context_files" in context:
        material_parts.append(f"context_files={_format_context_files(context.get('context_files'), max_context_files)}")
    if material_parts:
        lines.append(f"{sub}Materials   : {' | '.join(material_parts)}")
    return lines


def _is_valid_byte_size(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _format_one_evidence_file(entry: dict[str, Any]) -> str:
    name = _clean_inline(entry.get("name")) or "?"
    meta: list[str] = []
    raw_size = entry.get("size")
    if _is_valid_byte_size(raw_size):
        meta.append(f"{raw_size} B")
    digest = _clean_inline(entry.get("sha256"))
    if digest:
        meta.append(f"sha256={digest[:12]}")
    return f"{name} ({', '.join(meta)})" if meta else name


def _format_admission_evidence_lines(
    context: dict[str, Any] | None,
    *,
    sub: str,
    max_evidence_files: int,
) -> list[str]:
    if context is None:
        return []
    raw_items = context.get("evidence_files")
    if not isinstance(raw_items, list):
        return []
    items = [
        item
        for item in raw_items
        if isinstance(item, dict)
        and (_clean_inline(item.get("name")) or _is_valid_byte_size(item.get("size")) or _clean_inline(item.get("sha256")))
    ]
    if not items:
        return []
    lines = [f"{sub}Evidence ({len(items)}):"]
    lines.extend(f"{sub}  - {_format_one_evidence_file(item)}" for item in items[:max_evidence_files])
    extra = len(items) - max_evidence_files
    if extra > 0:
        lines.append(f"{sub}  ... (+{extra} more evidence files)")
    return lines


def _format_one_route(route: dict[str, Any]) -> str:
    path = _clean_inline(route.get("path")) or "?"
    tool = _clean_inline(route.get("tool")) or "?"
    model = _clean_inline(route.get("model"))
    target = f"{tool}/{model}" if model else tool
    meta = [item for item in (_clean_inline(route.get("mode")), _clean_inline(route.get("source"))) if item]
    suffix = f" ({', '.join(meta)})" if meta else ""
    return f"{path} -> {target}{suffix}"


def _format_admission_route_lines(raw_routes: Any, *, sub: str, max_routes: int) -> list[str]:
    if not isinstance(raw_routes, list):
        return []
    routes = [item for item in raw_routes if isinstance(item, dict)]
    if not routes:
        return [f"{sub}Routes      : none"]
    lines = [f"{sub}Routes ({len(routes)})  :"]
    lines.extend(f"{sub}  - {_format_one_route(route)}" for route in routes[:max_routes])
    extra = len(routes) - max_routes
    if extra > 0:
        lines.append(f"{sub}  ... (+{extra} more routes)")
    return lines


def _format_admission_diagnostic_lines(raw_diags: Any, *, sub: str, max_diagnostics: int) -> list[str]:
    diagnostics = [item for item in raw_diags if isinstance(item, dict)] if isinstance(raw_diags, list) else []
    if not diagnostics:
        return []
    lines = [f"{sub}Diagnostics ({len(diagnostics)}):"]
    visible = diagnostics[:max_diagnostics]
    visible.extend(d for d in diagnostics[max_diagnostics:] if d.get("code") == "isolation_degraded"
                   or _clean_inline(d.get("code")).startswith(("review_triage_", "review_targeted_")))
    for diag in visible:
        severity = (_clean_inline(diag.get("severity")) or "info").upper()
        code = _clean_inline(diag.get("code")) or "diagnostic"
        message = _clean_inline(diag.get("message"))
        header = f"[{severity}] {code}: {message}" if message else f"[{severity}] {code}"
        lines.append(f"{sub}  - {header}")
        remediation = _clean_inline(diag.get("remediation"))
        if remediation:
            lines.append(f"{sub}    remediation: {remediation}")
    extra = len(diagnostics) - len(visible)
    if extra > 0:
        lines.append(f"{sub}  ... (+{extra} more diagnostics)")
    return lines


def _format_admission_coverage_lines(raw_coverage: Any, *, sub: str) -> list[str]:
    if not isinstance(raw_coverage, dict):
        return []
    status = _clean_inline(raw_coverage.get("coverage_status")) or _clean_inline(raw_coverage.get("kind"))
    if not status:
        return []
    parts = [f"status={status}"]
    declared = raw_coverage.get("declared_leaves")
    if status == "review-leaves" and isinstance(declared, list) and declared:
        parts.append(f"review_leaves={len(declared)}")
    return [f"{sub}Coverage    : {' | '.join(parts)}"]


def _format_admission_source_excerpt_lines(
    context: dict[str, Any] | None,
    *,
    sub: str,
    max_items: int,
) -> list[str]:
    if context is None or not isinstance(context.get("source_excerpts"), list):
        return []
    items = [item for item in context["source_excerpts"] if isinstance(item, dict) and _clean_inline(item.get("path"))]
    if not items:
        return []
    lines = [f"{sub}Source Excerpts ({len(items)}):"]
    for item in items[:max_items]:
        path = _clean_inline(item.get("path"))
        start = item.get("start_line")
        end = item.get("end_line")
        span = f" L{start}-L{end}" if _is_valid_byte_size(start) and _is_valid_byte_size(end) else ""
        meta = []
        commit = _clean_inline(item.get("source_commit"))
        if commit:
            meta.append(f"commit={commit[:12]}")
        sha = _clean_inline(item.get("file_sha256"))
        if sha:
            meta.append(f"sha256={sha[:12]}")
        suffix = f" ({', '.join(meta)})" if meta else ""
        lines.append(f"{sub}  - {path}{span}{suffix}")
    extra = len(items) - max_items
    if extra > 0:
        lines.append(f"{sub}  ... (+{extra} more source excerpts)")
    return lines


def _format_admission_flow_map_lines(raw_reqs: Any, *, sub: str) -> list[str]:
    if not isinstance(raw_reqs, list):
        return []
    items = [item for item in raw_reqs if isinstance(item, dict) and (_clean_inline(item.get("leaf")) or _clean_inline(item.get("short_leaf")))]
    if not items:
        return []
    lines = [f"{sub}FlowMap Requirements ({len(items)}):"]
    for item in items[:8]:
        leaf = _clean_inline(item.get("short_leaf")) or _clean_inline(item.get("leaf"))
        port = _clean_inline(item.get("port")) or "flow"
        producer = _clean_inline(item.get("producer")) or "none"
        status = _clean_inline(item.get("status")) or ("satisfied" if item.get("satisfied") else "incompatible")
        reason = _clean_inline(item.get("reason"))
        tag = f"{status}: {reason}" if reason and status != "satisfied" else status
        lines.append(f"{sub}  - {leaf} port={port} producer={producer} [{tag}]")
    return lines


def _format_admission_evidence_trust_lines(raw_trust: Any, *, sub: str) -> list[str]:
    if not isinstance(raw_trust, dict):
        return []
    level = _clean_inline(raw_trust.get("evidence_trust_level"))
    if not level:
        return []
    parts: list[str] = []
    stage = _clean_inline(raw_trust.get("review_stage"))
    if stage:
        parts.append(f"stage={stage}")
    parts.append(f"level={level}")
    eligible = raw_trust.get("measured_adoption_eligible")
    if isinstance(eligible, bool):
        parts.append(f"measured_adoption_eligible={'yes' if eligible else 'no'}")
    status = _clean_inline(raw_trust.get("measured_adoption_status"))
    if status:
        parts.append(f"status={status}")
    return [f"{sub}Evidence Trust: {' | '.join(parts)}"]


def format_advisory_blocker_lines(raw_blockers: Any, *, indent: str = "", max_items: int = 8) -> list[str]:
    """Render read-only ``advisory_blocker_handoffs`` entries without altering any authority state."""
    if not isinstance(raw_blockers, list):
        return []
    items = [item for item in raw_blockers if isinstance(item, dict) and _clean_inline(item.get("blocker"))]
    if not items:
        return []
    lines = [f"{indent}Advisory Blockers ({len(items)}) [read-only, authority_effect=none]:"]
    for item in items[:max_items]:
        source = _clean_inline(item.get("source")) or "current_round"
        producer = _clean_inline(item.get("producer_leaf")) or "?"
        direction = _clean_inline(item.get("suggested_direction")) or "?"
        blocker = _clean_inline(item.get("blocker"))
        ev_ref = _clean_inline(item.get("evidence_ref"))
        rnd = item.get("round")
        att = item.get("attempt")
        tag = f"r{rnd} a{att}" if _is_valid_byte_size(rnd) and _is_valid_byte_size(att) else "advisory"
        suffix = f" (ref={ev_ref})" if ev_ref else ""
        lines.append(f"{indent}  - [{source} {tag}] {producer} -> {direction}: {blocker}{suffix}")
    extra = len(items) - max_items
    if extra > 0:
        lines.append(f"{indent}  ... (+{extra} more advisory blockers)")
    return lines


def format_admission_lines(admission: Any, *, indent: str = "  ", limits: AdmissionFormatLimits | None = None) -> list[str]:
    """Render a read-only ``run.admission`` dict into compact plain-text display lines."""
    if not isinstance(admission, dict):
        return []
    cfg = limits or AdmissionFormatLimits()
    mode = _clean_inline(admission.get("mode"))
    raw_context = admission.get("context")
    context = raw_context if isinstance(raw_context, dict) else None
    sub = indent + "  "
    body = [
        *_format_admission_header_lines(mode, context, sub=sub, max_context_files=cfg.max_context_files),
        *_format_admission_coverage_lines(admission.get("coverage"), sub=sub),
        *_format_admission_source_excerpt_lines(context, sub=sub, max_items=cfg.max_evidence_files),
        *_format_admission_evidence_lines(context, sub=sub, max_evidence_files=cfg.max_evidence_files),
        *_format_admission_flow_map_lines(admission.get("flow_map_requirements"), sub=sub),
        *_format_admission_evidence_trust_lines(admission.get("evidence_trust"), sub=sub),
        *_format_admission_route_lines(admission.get("routes"), sub=sub, max_routes=cfg.max_routes),
        *_format_admission_diagnostic_lines(admission.get("diagnostics"), sub=sub, max_diagnostics=cfg.max_diagnostics),
    ]
    capabilities = admission.get("execution_capabilities")
    if isinstance(capabilities, dict):
        summaries = [f"{name}={row.get('effective') or row.get('status')}" for name, row in capabilities.items()
                     if isinstance(row, dict) and (row.get("effective") or row.get("status"))]
        if summaries:
            body.append(f"{sub}Execution: " + ", ".join(summaries[:cfg.max_routes]) +
                        (" …" if len(summaries) > cfg.max_routes else ""))
    for hit in admission.get("security_surface_touched", ()):
        body.append(f"{sub}security_surface_touched: {_clean_inline(hit['path'])} ({', '.join(hit['reasons'])})")
    if review_scope := _clean_inline(admission.get("review_scope")):
        body.append(f"{sub}Review scope: {review_scope}")
    return [f"{indent}Admission:", *body] if body else []


def _format_run_overview_lines(run: dict[str, Any]) -> list[str]:
    raw_workflow = run.get("workflow")
    workflow: dict[str, Any] = raw_workflow if isinstance(raw_workflow, dict) else {}
    workflow_name = _clean_inline(engine.workflow_label(workflow)) or "unknown"
    workflow_ver = _clean_inline(workflow.get("version"))
    workflow_label = f"{workflow_name}@{workflow_ver}" if workflow_ver else workflow_name
    raw_config = run.get("config")
    config: dict[str, Any] = raw_config if isinstance(raw_config, dict) else {}
    raw_budget = config.get("budget")
    budget: dict[str, Any] = raw_budget if isinstance(raw_budget, dict) else {}
    max_rounds = budget.get("max_rounds", 1)
    raw_node_states = run.get("node_states")
    node_states: dict[str, Any] = raw_node_states if isinstance(raw_node_states, dict) else {}
    completed = sum(1 for item in node_states.values() if isinstance(item, dict) and item.get("status") == "completed")
    raw_leaves = run.get("leaves")
    leaves: list[Any] = raw_leaves if isinstance(raw_leaves, list) else []
    return [
        f"Run {run.get('run_id', '?')} status={run.get('status', '?')} (round {run.get('round', 0)}/{max_rounds})",
        f"  Project  : {_clean_inline(run.get('project')) or 'unknown'}",
        f"  Workflow : {workflow_label}",
        f"  Progress : {completed}/{len(leaves)} leaves completed",
    ]


def _format_pending_decision_lines(run: dict[str, Any]) -> list[str]:
    pending = run.get("pending_decision")
    if run.get("status") not in ("awaiting_decision", "awaiting_acceptance") or not isinstance(pending, dict):
        return []
    node_label = _clean_inline(pending.get("short_node")) or _clean_inline(pending.get("node")) or "?"
    phase_label = _clean_inline(pending.get("phase")) or "before"
    options = ", ".join(str(opt) for opt in (pending.get("options") or ()))
    lines = [
        f"  Checkpoint : {node_label} ({phase_label}, round {pending.get('round', run.get('round', 0))})",
        f"  Decision ID: {_clean_inline(pending.get('decision_id'))}",
        f"  Summary    : {_clean_inline(pending.get('summary'))}",
        f"  Options    : {options}",
    ]
    if "action" in pending:
        lines.append(f"  Action     : {json.dumps(pending['action'], ensure_ascii=False)} ({pending['action_sha256']})")
    expires_at = _clean_inline(pending.get("expires_at"))
    if expires_at:
        suffix = " (overdue)" if run.get("checkpoint_overdue") else ""
        lines.append(f"  Expires At : {expires_at}{suffix}")
    return lines


_SEVERITY_RANK = {
    "p0": 0, "critical": 0, "blocker": 0,
    "p1": 1, "high": 1,
    "p2": 2, "medium": 2,
    "p3": 3, "low": 3, "info": 4,
}


def _finding_leaf_label(item: dict) -> str:
    leaf = _clean_inline(item.get("leaf", item.get("reviewer_instance")))
    axis = _clean_inline(item.get("axis"))
    return f"{leaf} [{axis}]" if leaf and axis and axis != leaf.rsplit("/", 1)[-1] and not re.search(r"[\ud800-\udfff]", axis) else leaf


def group_review_findings(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge only complete, verbatim matches. Keep the first report and all reporting sources."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    exact: dict[tuple, dict[str, Any]] = {}
    for item in findings:
        if not isinstance(item, dict):
            continue
        key = None
        if review_findings.displayable(item):
            key = (item["file"], item["line"], item["severity"], item["summary"], item["fix"], item.get("trigger"))
        entry = exact.get(key) if key is not None else None
        if entry is None:
            entry = {**item, "axes": [], "leaves": [], "leaf_labels": [], "agent_run_ids": [], "finding_sources": {}}
            if key is not None:
                exact[key] = entry
            file_key = _clean_inline(item.get("file")) or "(general)"
            grouped.setdefault(file_key, []).append(entry)
        label = _finding_leaf_label(item)
        if fid := _clean_inline(item.get("finding_id")):
            entry["finding_sources"][fid] = (label, _clean_inline(item.get("agent_run_id")))
        for value, sources in ((item.get("axis"), "axes"), (item.get("leaf"), "leaves"),
                               (item.get("agent_run_id"), "agent_run_ids"), (label, "leaf_labels")):
            if isinstance(value, str) and value and value not in entry[sources]:
                entry[sources].append(value)
    ordered: list[dict[str, Any]] = []
    for file_key in sorted(grouped, key=lambda key: (key == "(general)", key)):
        items = sorted(
            grouped[file_key],
            key=lambda row: (
                _SEVERITY_RANK.get(_clean_inline(row.get("severity")).lower(), 9),
                int(row["line"]) if isinstance(row.get("line"), int) and not isinstance(row.get("line"), bool) else 0,
                _clean_inline(row.get("leaf")),
                _clean_inline(row.get("agent_run_id")),
            ),
        )
        ordered.append({"file": file_key, "findings": items})
    return ordered


def _display_clusters(rows: list[dict]) -> list[list[dict]]:
    """Anchor each span at its first line, independent of severity ordering."""
    clusters: list[list[dict]] = []
    anchor = None
    for row in sorted(rows, key=lambda item: item["line"]):
        path, line = row["file"], row["line"]
        if not line or not path or path.startswith(("operator-evidence/", "review-packet-")) or not review_findings.valid_file(path, line):
            anchor = None
            clusters.append([row])
        elif anchor is None or path != anchor["file"] or line - anchor["line"] > 2:
            anchor = row
            clusters.append([row])
        else:
            clusters[-1].append(row)
    return clusters


@without_publication_recovery()
def _review_response(run: dict, node: dict, state: State | None) -> str:
    if not isinstance(excerpt := node.get("response_excerpt"), str):
        return ""
    truncated = excerpt.startswith("{") and "\n[Response excerpt. Original length " in excerpt
    run_id, output_sha, input_digest = node.get("last_run_id", ""), node.get("output_sha256"), node.get("last_input_digest")
    if (state is None or not (truncated or (run.get("acceptance_report") or {}).get("review_ledger"))
            or not all(isinstance(value, str) and value for value in (run_id, output_sha, input_digest))):
        return excerpt
    from ergora.agents import run_inspection

    try:
        observed = run_inspection.inspect_run(state, run["project"], run_id)
    except (OSError, ValueError):
        return excerpt
    if (result := observed["result"]).get("available") and result["sha256"] == output_sha and observed["run"]["input_digest"] == input_digest:
        return result["document"]["artifacts"]["response"]
    return excerpt


def _format_review_findings(run: dict, state: State | None) -> list[str]:
    findings, lines = [], []
    reviews, decisions, origins = {}, {}, {}
    if (run.get("acceptance_report") or {}).get("review_ledger") is not None or "prior_review" in (run.get("initial_context") or {}):
        try:
            if state is None:
                raise ValueError("Original receipts unavailable")
            reviews, decisions, origins = ledger.display_sources(*engine.verified_review_history(state, run))
        except (OSError, ValueError, KeyError, TypeError, IndexError, RecursionError):
            reviews = None
    reviewers = [leaf for leaf in run.get("leaves") or () if isinstance(leaf, dict) and leaf.get("role") == "reviewer"]
    for leaf in reviewers:
        node = (run.get("node_states") or {}).get(leaf.get("path"), {})
        if node.get("status") == "completed":
            path, run_id = leaf["path"], node.get("last_run_id")
            if (review := (reviews or {}).get((path, run_id))) is None:
                if reviews is None and not lines:
                    lines.append("  Warning: unverified review ledger, finding IDs omitted")
                response = _review_response(run, node, state)
                rows, malformed = (review_findings.interpret(response, axis=None) if reviews is None
                                   else review_findings.interpret_leaf(run, path, response, node.get("verdict")))
                if malformed:
                    lines.append(f"  Warning: malformed JSON findings from {_clean_inline(path)} ({_clean_inline(run_id)})")
                rows = [{**row, "finding_id": None} for row in rows]
            else:
                rows = review["findings"]
                source = f"({_clean_inline(path)} | {_clean_inline(run_id)})"
                for item in review["dispositions"]:
                    fid = item["finding_id"]
                    origin = origins[fid]
                    owner = _finding_leaf_label(origin)
                    attempt = origin["run_id"] if owner == path else f"{owner} | {origin['run_id']}"
                    label = _clean_inline(f"{origin['file']}:{origin['line']} {origin['summary']} ({attempt})")
                    disposition = _clean_inline(decisions.get(fid, item["state"]))
                    lines.append(f"  {source} finding_id={fid} {disposition} | {label}")
            findings.extend({**row, "leaf": path, "agent_run_id": run_id} for row in rows)
    return ["Review findings:", *lines, *_finding_lines(findings, decisions)] if lines or findings else []


def _finding_lines(findings: list[dict], decisions: dict) -> list[str]:
    lines = []
    for group in group_review_findings(findings):
        lines.append(f"  {group['file']}")
        for cluster in _display_clusters(group["findings"]):
            if len(cluster) > 1:
                lines.append(f"    Line {cluster[0]['line']}" if cluster[0]["line"] == cluster[-1]["line"] else f"    Lines {cluster[0]['line']}-{cluster[-1]['line']}")
            for row in cluster:
                severity, summary, fix = (_clean_inline(row[key]) for key in ("severity", "summary", "fix"))
                leaves = ", ".join(row["leaf_labels"])
                attempts = ", ".join(map(_clean_inline, row["agent_run_ids"]))
                lines.append(f"    {severity} line {row['line']} ({leaves} | {attempts}): {summary} | Fix: {fix}")
                for fid, (leaf, run_id) in row["finding_sources"].items():
                    lines.append(f"      ({leaf} | {run_id}) finding_id={fid} {_clean_inline(decisions.get(fid))}".rstrip())
                if row.get("trigger"):
                    lines.append(f"      Trigger: {_clean_inline(row['trigger'])}")
    return lines


def _format_single_leaf_row(leaf: dict[str, Any], nstate: dict[str, Any]) -> tuple[str, str]:
    status = _clean_inline(nstate.get("status")) or "pending"
    label = _clean_inline(leaf.get("short_path")) or _clean_inline(leaf.get("path")) or "?"
    parts = [f"status={status}"]
    for key, tag in (("verdict", "verdict"), ("last_run_id", "run"), ("timeout_reason", "timeout")):
        if value := _clean_inline(nstate.get(key)):
            parts.append(f"{tag}={value}")
    return status, f"  - {label}: {' | '.join(parts)}"


def _resolve_retry_hint_attempt(run: dict[str, Any], node: dict[str, Any]) -> tuple[Any, Any, bool]:
    attempt, digest = node.get("last_run_id"), node.get("last_input_digest")
    if attempt is None and digest is None:
        origin = node.get("retry_origin")
        if isinstance(origin, dict) and origin.get("round") == run.get("round"):
            return origin.get("last_run_id"), origin.get("last_input_digest"), False
        return None, None, node.get("output_sha256") is None
    return attempt, digest, False


def _node_has_retry_hint_attempt(
    run: dict[str, Any], node: dict[str, Any], state: State | None, *, leaf_path: str = "",
) -> bool:
    status = node.get("status")
    if status not in ("failed", "cancelled"):
        return False
    if state is not None and leaf_path:
        raw_nodes = run.get("node_states")
        merged_nodes = {**(raw_nodes if isinstance(raw_nodes, dict) else {}), leaf_path: node}
        return engine.is_retry_target_eligible(state, {**run, "node_states": merged_nodes}, leaf_path)
    attempt, digest, check_pre_dispatch = _resolve_retry_hint_attempt(run, node)
    if check_pre_dispatch:
        return False
    return isinstance(attempt, str) and bool(attempt) and isinstance(digest, str) and bool(digest)


def _format_leaf_summary_lines(run: dict[str, Any], state: State | None = None) -> list[str]:
    leaves = run.get("leaves")
    node_states = run.get("node_states")
    if not isinstance(leaves, list) or not isinstance(node_states, dict) or not leaves:
        return []
    rows: list[str] = []
    statuses: list[str] = []
    for leaf in leaves:
        if not isinstance(leaf, dict):
            continue
        nstate = node_states.get(str(leaf.get("path") or ""))
        if isinstance(nstate, dict):
            status, row = _format_single_leaf_row(leaf, nstate)
            statuses.append(status)
            rows.append(row)
    if not any(status != "pending" for status in statuses):
        return []
    completed = sum(1 for status in statuses if status == "completed")
    lines: list[str] = []
    if run.get("status") == "failed":
        if 0 < completed < len(leaves):
            lines.append(f"  Review   : incomplete ({completed}/{len(leaves)} leaves completed; never approved)")
        failed_pairs = [
            (leaf, node_states[str(leaf["path"])])
            for leaf in leaves
            if isinstance(leaf, dict)
            and isinstance(node_states.get(str(leaf.get("path") or "")), dict)
            and node_states[str(leaf["path"])].get("status") in ("failed", "cancelled")
        ]
        ws_dir = (run.get("config") or {}).get("workspace_dir") if isinstance(run.get("config"), dict) else None
        if state is not None:
            retry_eligible = engine.is_run_retry_eligible(state, run)
        else:
            retry_eligible = (
                bool(failed_pairs)
                and not run.get("reconciliation")
                and not run.get("stop_request")
                and not run.get("in_flight_leaves")
                and "owner_clock" not in run
                and all(
                    engine.is_leaf_retry_eligible(run, leaf)
                    and _node_has_retry_hint_attempt(run, node, None, leaf_path=str(leaf.get("path") or ""))
                    and (leaf.get("readonly_safe") or (isinstance(ws_dir, str) and Path(ws_dir).is_dir()))
                    for leaf, node in failed_pairs
                )
            )
        if retry_eligible and (rid := _clean_inline(run.get("run_id"))):
            lines.append(f"  Retry    : ergora workflow autopilot advance {rid} --retry-failed")
    return [*lines, "Leaves:", *rows]


def _review_coverage_lines(report: Any) -> list[str]:
    lines = []
    if isinstance(report, dict):
        for row in report.get("review_verdicts") or ():
            if isinstance(row, dict) and row.get("carried_from_round"):
                lines.append(_clean_inline(f"Carried {row.get('node')} approval from round {row['carried_from_round']} "
                                           f"(run {row.get('carried_from_run_id')})"))
        if skipped := report.get("skipped_by_triage"):
            lines.append("  Skipped by triage: " + ", ".join(map(_clean_inline, skipped)))
    return lines


def format_run_human(
    run: dict[str, Any],
    *,
    events: list[dict[str, Any]] | None = None,
    latest_event_seq: int | None = None,
    state: State | None = None,
) -> str:
    """Render a concise human-readable Autopilot run summary including optional ``run.admission``."""
    lines = _format_run_overview_lines(run)
    active = run.get("in_flight_leaves")
    if isinstance(active, list) and active:
        names = ", ".join(
            label
            for item in active
            if isinstance(item, dict) and (label := _clean_inline(item.get("short_node") or item.get("node")))
        )
        if names:
            lines.append(f"  Active   : {names}")
    lines.extend(_format_pending_decision_lines(run))
    if isinstance(advisory := run.get("compaction_advisory"), dict):
        lines.append(slice_metrics.format_advisory_line(advisory))
    stop_reason = _clean_inline(run.get("stop_reason"))
    if stop_reason:
        lines.append(f"  Reason   : {stop_reason}")
    report = run.get("acceptance_report")
    if isinstance(report, dict) and _clean_inline(report.get("evidence_trust_level")):
        stage = _clean_inline(report.get("review_stage")) or "measured-adoption"
        level = _clean_inline(report.get("evidence_trust_level"))
        elig = report.get("measured_adoption_eligible")
        elig_text = "yes" if elig is True else "no" if elig is False else "unknown"
        lines.append(f"  Trust    : stage={stage} | level={level} | measured_adoption_eligible={elig_text}")
    lines.extend(_review_coverage_lines(report))
    lines.extend(_format_leaf_summary_lines(run, state))
    lines.extend(_format_review_findings(run, state))
    lines.extend(format_admission_lines(run.get("admission"), indent=""))
    lines.extend(format_advisory_blocker_lines(run.get("advisory_blocker_handoffs"), indent=""))
    if "handoff_summary" in run:
        lines.append(supervisor.format_handoff_summary(run["handoff_summary"]))
    if events:
        seq_note = f" (latest seq #{latest_event_seq})" if latest_event_seq is not None else ""
        lines.append(f"Events{seq_note}:")
        lines.extend(f"  {format_stream_event_line(ev)}" for ev in events if isinstance(ev, dict))
    return "\n".join(lines)


def format_stream_event_line(entry: dict[str, Any]) -> str:
    """Format one human-readable stream line, projecting bounded sanitized failure errors."""
    line = engine.format_event_line(entry)
    if _clean_inline(entry.get("event")) not in _STREAM_ERROR_EVENTS:
        return line
    raw_details = entry.get("details")
    if not isinstance(raw_details, dict):
        return line
    error_text = _clean_inline(raw_details.get("error")) or _clean_inline(raw_details.get("reason"))
    if not error_text:
        return line
    if len(error_text) > _MAX_STREAM_ERROR_CHARS:
        error_text = error_text[: _MAX_STREAM_ERROR_CHARS - 3].rstrip() + "..."
    return f"{line} error={error_text}"


def _execution_exit_code(run: dict[str, Any]) -> int:
    return 1 if run.get("status") in _TERMINAL_FAILURE_STATUSES else 0


def _emit_json(payload: Any, code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def _frozen_input_handle(entry: Any) -> Any:
    if not isinstance(entry, dict) or not isinstance(entry.get("text"), str):
        return entry
    handle = {key: value for key, value in entry.items() if key != "text"}
    if "size" not in handle and "text_bytes" not in handle:
        handle["text_bytes"] = len(entry["text"].encode("utf-8"))
    return {**handle, "omitted": True, "identity_kind": "frozen_input"}


def _node_with_excerpt_pointer(node: Any) -> Any:
    if not isinstance(node, dict) or not isinstance(node.get("response_excerpt"), str):
        return node
    return {
        **node,
        "response_excerpt": {
            "omitted": True,
            "identity_kind": "display_excerpt",
            "excerpt_bytes": len(node["response_excerpt"].encode("utf-8")),
            "last_run_id": node.get("last_run_id"),
            "output_sha256": node.get("output_sha256"),
        },
    }


def _compact_run(run: dict[str, Any]) -> dict[str, Any]:
    """Project inline text for display while preserving the observed fencing epoch."""
    view = dict(run)
    context = run.get("initial_context")
    if isinstance(context, dict):
        view["initial_context"] = {
            **context,
            **{
                field: [_frozen_input_handle(entry) for entry in context[field]]
                for field in ("context_files", "source_excerpts", "evidence_files")
                if isinstance(context.get(field), list)
            },
        }
    nodes = run.get("node_states")
    if isinstance(nodes, dict):
        view["node_states"] = {path: _node_with_excerpt_pointer(node) for path, node in nodes.items()}
    return view


def _emit_run(args: Any, run: dict[str, Any], code: int = 0) -> int:
    if getattr(args, "output_format", "json") == "human":
        state = State(getattr(args, "home", None), read_only=True)
        print(format_run_human(run, state=state))
        if getattr(args, "operation", None) in {"start", "advance", "decide", "status"}:
            maybe_emit_advisory(state, run)
        return code
    return _emit_json(_compact_run(run) if getattr(args, "compact", False) else run, code)


def _format_human_stream_entry(entry: dict[str, Any]) -> str:
    line = format_stream_event_line(entry)
    details = entry.get("details")
    if entry.get("event") != "run_started" or not isinstance(details, dict):
        return line
    diagnostics = _format_admission_diagnostic_lines(
        details.get("diagnostics"), sub="  ", max_diagnostics=AdmissionFormatLimits().max_diagnostics,
    )
    return "\n".join([line, *diagnostics])


def _build_stream_callback(enabled: bool, stream_format: str) -> engine.EventCallback | None:
    if not enabled:
        return None
    lock = threading.Lock()

    def _emit_progress(entry: dict[str, Any]) -> None:
        line = (
            json.dumps(entry, ensure_ascii=False, sort_keys=True)
            if stream_format == "ndjson"
            else _format_human_stream_entry(entry)
        )
        with lock:
            sys.stderr.write(line + "\n")
            sys.stderr.flush()

    return _emit_progress


def _register_profile_parser(ops: Any) -> None:
    prof = ops.add_parser("profile", help="Save, list, inspect, or delete reusable Autopilot profiles")
    prof_ops = prof.add_subparsers(dest="profile_op", required=True)

    save_cmd = prof_ops.add_parser("save", help="Validate and save a YAML/TOML/JSON config as a reusable profile")
    save_cmd.add_argument("name", help="Profile name (e.g. train-opt)")
    save_cmd.add_argument("config", type=Path, help="Path to .yaml, .yml, .toml, or .json Autopilot config")
    save_cmd.add_argument("--no-overwrite", action="store_true", help="Fail if the profile already exists")

    prof_ops.add_parser("list", help="List saved Autopilot profiles")

    show_cmd = prof_ops.add_parser("show", help="Show a saved Autopilot profile")
    show_cmd.add_argument("name", help="Profile name")
    show_cmd.add_argument("--yaml", action="store_true", dest="as_yaml", help="Render profile as YAML")

    del_cmd = prof_ops.add_parser("delete", help="Delete a saved Autopilot profile")
    del_cmd.add_argument("name", help="Profile name")


def _register_handoff_parser(ops: Any) -> None:
    group = ops.add_parser("handoff", help="Export proposal handoffs and record operator-attested evidence")
    commands = group.add_subparsers(dest="handoff_op", required=True)

    export = commands.add_parser("export", help="Export a non-authorizing handoff from an accepted run")
    export.add_argument("run_id", help="Autopilot run ID")
    export.add_argument("--kind", choices=sorted(handoff.HANDOFF_KINDS), required=True)
    export.add_argument("--output-dir", type=Path, help="Also write a copy as handoff.json in this directory")
    export.add_argument("--notes", default="", help="Operator notes for the handoff")

    listing = commands.add_parser("list", help="List recorded handoffs for one run")
    listing.add_argument("run_id", help="Autopilot run ID")

    inspect = commands.add_parser("inspect", help="Read and validate a recorded handoff")
    inspect.add_argument("run_id", help="Autopilot run ID")
    inspect.add_argument("handoff_id", help="Recorded handoff ID")

    attach = commands.add_parser("attach-evidence", help="Attach evidence files with an explicit operator attestation")
    attach.add_argument("run_id", help="Autopilot run ID")
    attach.add_argument("handoff_id", help="Recorded handoff ID")
    attach.add_argument("--evidence-file", type=Path, action="append", required=True, help="Evidence file (repeatable)")
    attach.add_argument("--correctness", choices=("passed", "failed"), required=True, help="Operator-attested outcome")
    attach.add_argument("--metrics", type=Path, metavar="FILE", help="UTF-8 JSON object of operator-supplied metrics")
    attach.add_argument("--summary", default="", help="Operator summary of the evidence")

    verify = commands.add_parser("verify", help="Verify an operator-attested Autopilot JSON evidence packet and its referenced files")
    verify.add_argument("packet", type=Path, help="Path to the attested Autopilot JSON evidence packet")

    for parser in (export, listing, inspect, attach, verify):
        _add_output_format_argument(parser)


def _add_stream_arguments(parser: Any) -> None:
    parser.add_argument(
        "--stream",
        action="store_true",
        help="Stream live structured progress events to stderr while stdout stays clean JSON",
    )
    parser.add_argument(
        "--stream-format",
        choices=("human", "ndjson"),
        default="human",
        help="Format for --stream stderr progress output (default: human)",
    )


def _add_output_format_argument(parser: Any, *, default: str = "json") -> None:
    parser.add_argument(
        "--format", choices=("json", "human"), default=default, dest="output_format",
        help=f"Output format: json or human-readable summary (default: {default})",
    )


def _add_run_output_arguments(parser: Any) -> None:
    _add_output_format_argument(parser)
    parser.add_argument("--compact", action="store_true", help="Omit large inline text from JSON run output")


def _register_start_parser(ops: Any) -> None:
    start_cmd = ops.add_parser("start", help="Launch an Autopilot run from a config file or saved profile")
    start_cmd.add_argument("config", nargs="?", type=Path, help="Optional YAML/TOML/JSON config file")
    start_cmd.add_argument("--profile", help="Saved Autopilot profile name")
    start_cmd.add_argument("--json", action="store_true", help="Write JSON and use NDJSON for requested progress events")
    start_cmd.add_argument(
        "--codex-config", metavar="PATH",
        help="Inference settings only. Restricted Codex leaves pass --ignore-user-config and require an explicit "
             "config for a custom provider. Native tool and permission settings are ignored.",
    )
    start_cmd.add_argument("--project-skills", action=argparse.BooleanOptionalAction, default=None,
                           help="Enable or disable automatic project Skills while retaining explicit --leaf-skill selections")
    start_cmd.add_argument("--leaf-skill", action="append", metavar="LEAF=SELECTOR",
                           help="Attach a bundled <skill-id> or project:<name>@<sha256> to a full Agent leaf path (repeatable)")
    start_cmd.add_argument("--review-tier", choices=sorted(tiering.VALID_REVIEW_TIERS), help="Pair lenses on small packets or run all four axes")
    start_cmd.add_argument("--triage-prepass", choices=sorted(tiering.VALID_TRIAGE_MODES), help="Screen full reviews for blockers before specialist dispatch")
    start_cmd.add_argument("--re-review-mode", choices=sorted(tiering.VALID_RE_REVIEW_MODES), help="Reuse unaffected prior approvals or repeat all axes")
    start_cmd.add_argument("--prior-review", help="For a follow-up structured engineering-review run, supply a settled prior run ID and a new --review-packet")
    start_cmd.add_argument("--preflight", type=Path, help="Freeze a review preflight bundle alongside --review-packet")
    start_cmd.add_argument("--swap-review-models", action=argparse.BooleanOptionalAction, default=None,
                           help="Force or disable rotation among eligible reviewer families (automatic with --prior-review)")
    start_cmd.add_argument("--goal", help="Override or supply the run objective")
    start_cmd.add_argument("--context-file", action="append", metavar="PATH",
                           help="Add a repository-relative UTF-8 context file (repeatable, up to 8 MiB each)")
    start_cmd.add_argument("--evidence-file", type=Path, action="append", metavar="PATH",
                           help="Freeze a local UTF-8 evidence file for this run (repeatable)")
    start_cmd.add_argument("--review-packet", type=Path, metavar="DIR",
                           help="Verify and freeze a local review packet directory (created by ergora run review prepare/collect)")
    start_cmd.add_argument("--repo-view", nargs="?", const="packet-head", metavar="COMMIT",
                           help="Freeze a repository view at a full commit OID (defaults to the review packet head)")
    start_cmd.add_argument("--workspace-dir", type=Path, metavar="DIR",
                           help="Explicit isolated workspace directory authorizing controlled local write/shell leaves")
    start_cmd.add_argument("--acceptance-arg", action="append", metavar="ARG",
                           help="Immutable host acceptance command argv token (repeatable, requires --workspace-dir; "
                                "use --acceptance-arg=--flag for dash-prefixed tokens)")
    start_cmd.add_argument("--acceptance-isolation", choices=sorted(profiles.VALID_ACCEPTANCE_ISOLATIONS),
                           help="Isolation mode for host acceptance_command (workspace or detached-worktree)")
    start_cmd.add_argument("--acceptance-timeout", type=int, help="Timeout in seconds for host acceptance_command (1-3600)")
    start_cmd.add_argument("--mode", choices=sorted(profiles.VALID_MODES),
                           help="Override leaf execution mode (text-only or task-mcp)")
    start_cmd.add_argument("--human-gate", action="append", default=[], metavar="NODE",
                           help="Insert a manual checkpoint on a DAG node path/suffix (repeatable)")
    start_cmd.add_argument("--auto-accept", action="store_true", help="Auto-accept eligible results. A request-changes review verdict still pauses at awaiting_acceptance")
    start_cmd.add_argument("--wall-seconds", type=int, help="Override execution wall_seconds budget")
    start_cmd.add_argument("--inactivity-timeout", type=int, help="Override leaf idle inactivity timeout in seconds")
    start_cmd.add_argument("--max-concurrency", type=int, help="Override max concurrent independent DAG leaves (1-8)")
    start_cmd.add_argument("--allow-tool", action="append", default=[], help="Authorize a frozen tool capability")
    start_cmd.add_argument("--max-rounds", type=int, help="Override max proposal/review revision rounds")
    start_cmd.add_argument("--checkpoint-ttl", type=int, help="Optional checkpoint expiration window in seconds")
    start_cmd.add_argument("--no-advance", action="store_true", help="Freeze manifest and stop before advancing leaves")
    start_cmd.add_argument(
        "--owner-receipts", action="store_true",
        help="Record original owner receipts on Linux for text-only or audited Task MCP leaves and manual final acceptance",
    )
    _add_run_output_arguments(start_cmd)
    _add_stream_arguments(start_cmd)


def _register_run_parsers(ops: Any) -> None:
    _register_start_parser(ops)
    distill_cmd = ops.add_parser("distill", help="Inspect verified terminal evidence for one local lesson")
    distill_cmd.add_argument("run_id", help="Autopilot run ID")
    distill_cmd.add_argument("--backend", help="Opt-in backend for synthesizing an ambiguous terminal signal")
    distill_cmd.add_argument("--model", help="Optional model when --backend is set")
    distill_cmd.add_argument(
        "--effort",
        choices=sorted(profiles.VALID_EFFORTS),
        help="Optional reasoning effort when --backend is set",
    )
    distill_cmd.add_argument("--codex-config", help="Optional Codex config.toml path when --backend is codex")

    status_cmd = ops.add_parser("status", help="Inspect full state and pending decision card for an Autopilot run")
    status_cmd.add_argument("run_id", help="Autopilot run ID")
    status_cmd.add_argument("--events", action="store_true", help="Include recent structured progress events")
    status_cmd.add_argument("--events-limit", type=int, default=50, help="Max recent events when --events is set")
    _add_run_output_arguments(status_cmd)
    status_cmd.add_argument("--json", action="store_const", const="json", dest="output_format")

    events_cmd = ops.add_parser("events", help="Read structured progress events for an Autopilot run")
    events_cmd.add_argument("run_id", help="Autopilot run ID")
    events_cmd.add_argument("--after", type=int, default=0, help="Return events with seq strictly greater than SEQ")
    events_cmd.add_argument("--limit", type=int, default=200, help="Maximum number of events to return (1-1000)")
    events_cmd.add_argument("--ndjson", action="store_true", help="Emit one JSON event per line instead of an envelope")

    advance_cmd = ops.add_parser("advance", help="Continue a runnable (--no-advance) Autopilot run")
    advance_cmd.add_argument("run_id", help="Autopilot run ID")
    advance_cmd.add_argument(
        "--retry-failed",
        action="store_true",
        help="Retry failed read-only Agent leaves in a failed run while reusing verified completed siblings",
    )
    _add_run_output_arguments(advance_cmd)
    _add_stream_arguments(advance_cmd)

    runs_cmd = ops.add_parser("runs", help="List recorded Autopilot runs")
    runs_cmd.add_argument("--project", help="Filter runs by project ID")
    _add_output_format_argument(runs_cmd)


def register_autopilot_parser(commands: Any) -> None:
    """Register the ``ergora workflow autopilot`` single-command entry point."""
    ap = commands.add_parser(
        "autopilot",
        help="Run config-driven workflows automatically with pluggable checkpoints and Supervisor chat",
    )
    ap.set_defaults(command="autopilot")
    ops = ap.add_subparsers(dest="operation", required=True)

    _register_profile_parser(ops)
    _register_handoff_parser(ops)
    _register_run_parsers(ops)

    init_cmd = ops.add_parser("init", help="Write a starter Autopilot YAML config")
    init_cmd.add_argument("--workflow", default="training-optimization-loop",
                          help="Default %(default)s needs --workspace-dir at start.")
    init_cmd.add_argument("--out", type=Path, help="Create a new file instead of writing to stdout")

    decide_cmd = ops.add_parser("decide", help="Approve, revise, extend, rollback, retry, or abort a paused Autopilot checkpoint")
    decide_cmd.add_argument("run_id", help="Autopilot run ID")
    decide_cmd.add_argument("action", choices=("approve", "revise", "extend", "rollback", "retry", "abort"))
    decide_cmd.add_argument("--note", help="Operator feedback or acceptance note (required for revise)")
    decide_cmd.add_argument("--waive-slice-budget", metavar="REASON", help="Record an explicit slice budget waiver on final approval")
    decide_cmd.add_argument("--adjudicate", action="append", metavar="JSON",
                            help="Final P0/P1 approval with finding_id, disposition (dismissed or accepted-risk), "
                                 "reason, evidence_ref and optional actor (repeatable)")
    decide_cmd.add_argument("--adjudicate-file", type=Path, help="JSON array of finding adjudications for final approval")
    decide_cmd.add_argument("--decision-id", help="Expected pending decision_id to prevent duplicate approvals")
    decide_cmd.add_argument("--wall-seconds", type=int, help="New total budget.wall_seconds ceiling for action=extend")
    decide_cmd.add_argument("--max-rounds", type=int, help="New total budget.max_rounds ceiling for action=extend")
    decide_cmd.add_argument("--to-round", type=int, help="Historical round number to roll back to for action=rollback")
    decide_cmd.add_argument(
        "--fallback-backend",
        help="Explicit operator-approved fallback backend for action=retry on provider_quota_exhausted pauses",
    )
    decide_cmd.add_argument(
        "--fallback-model",
        help="Optional explicit model for --fallback-backend on provider_quota_exhausted pauses",
    )

    note_cmd = ops.add_parser("note", help="Append non-blocking operator guidance to an active or paused Autopilot run")
    note_cmd.add_argument("run_id", help="Autopilot run ID")
    note_cmd.add_argument("--note", help="Operator guidance text")
    note_cmd.add_argument("--note-file", type=Path, metavar="PATH", help="Read UTF-8 operator guidance from a file")
    note_cmd.add_argument("--source", default="operator-guidance", help="Guidance source label")
    _add_run_output_arguments(note_cmd)
    decide_cmd.add_argument(
        "--carryover-blocker",
        action="append",
        default=None,
        metavar="ID",
        help="Explicitly carry an advisory blocker handoff ID into the next revision round (repeatable)",
    )
    decide_cmd.add_argument("--no-advance", action="store_true", help="Record decision without auto-resuming")
    _add_run_output_arguments(decide_cmd)
    _add_stream_arguments(decide_cmd)

    stop_cmd = ops.add_parser("stop", help="Stop an active or paused Autopilot run immediately")
    stop_cmd.add_argument("run_id", help="Autopilot run ID")
    stop_cmd.add_argument("--reason", help="Explicit operator stop reason")
    _add_output_format_argument(stop_cmd)

    cp_cmd = ops.add_parser("checkpoint", help="Add or remove a human checkpoint on any DAG node of a run")
    cp_cmd.add_argument("run_id", help="Autopilot run ID")
    cp_cmd.add_argument("node", help="DAG node path, unique suffix (e.g. kernel/assess), or final_accept")
    cp_cmd.add_argument("--mode", choices=("human", "auto"), required=True)
    cp_cmd.add_argument("--when", choices=("before", "after", "both"), help="Pause timing relative to node execution")

    chat_cmd = ops.add_parser("chat", help="Converse with the persistent Template Supervisor")
    chat_cmd.add_argument("--session", dest="session_id", help="Resume or name a Supervisor session ID")
    chat_cmd.add_argument("--profile", help="Bind a saved Autopilot profile")
    chat_cmd.add_argument("--config", type=Path, help="Bind a YAML/TOML/JSON config file")
    chat_cmd.add_argument("--run", dest="run_id", help="Attach to an existing Autopilot run ID")
    chat_cmd.add_argument("-m", "--message", help="Send a single non-interactive Supervisor message")
    _add_output_format_argument(chat_cmd, default="human")
    chat_cmd.add_argument(
        "--json", action="store_const", const="json", dest="output_format", help="Alias for --format json",
    )


def _handle_init(args: Any) -> int:
    presets = presets_by_id()
    if args.workflow not in presets:
        raise ValueError(f"Unknown workflow preset {args.workflow!r}. Available presets: {', '.join(sorted(presets))}")
    config = f"project: demo\nworkflow: {args.workflow}\ngoal: Describe the outcome to achieve\n"
    if args.out is None:
        print(config, end="")
    else:
        try:
            write_atomic_text(args.out, config, exclusive=True)
        except FileExistsError as error:
            raise ValueError(f"Refusing to overwrite existing config: {args.out}") from error
    return 0


def _handle_profile(state: State, args: Any) -> int:
    op = args.profile_op
    if op == "save":
        cfg = profiles.read_config_document(args.config)
        saved = profiles.save_profile(state, args.name, cfg, overwrite=not bool(args.no_overwrite))
        return _emit_json(saved)
    if op == "list":
        return _emit_json({"schema_version": 1, "profiles": profiles.list_profiles(state)})
    if op == "show":
        record = profiles.load_profile(state, args.name)
        if args.as_yaml:
            print(profiles.export_profile_yaml(record), end="")
            return 0
        return _emit_json(record)
    if op == "delete":
        return _emit_json(profiles.delete_profile(state, args.name))
    raise ValueError(f"Unsupported autopilot profile operation: {op!r}")


def _attach_evidence(state: State, args: Any) -> dict[str, Any]:
    metrics = None
    if args.metrics is not None:
        raw = read_raw(args.metrics, handoff.MAX_METRICS_BYTES)
        metrics = parse_json(raw.decode("utf-8-sig"), "Evidence metrics", finite=True, bounded=True)
        if not isinstance(metrics, dict):
            raise ValueError("--metrics must contain a JSON object")
    submission = handoff.EvidenceSubmission(
        evidence_files=args.evidence_file,
        correctness_passed=args.correctness == "passed",
        metrics=metrics,
        summary=args.summary,
    )
    return handoff.attach_execution_evidence(state, args.run_id, args.handoff_id, submission)


def _format_handoff_result(op: str, result: dict[str, Any]) -> str:
    if op == "list":
        entries = result["handoffs"]
        return "\n".join([
            f"Recorded handoffs: {len(entries)}",
            *(f"  {_clean_inline(item['handoff_id'])} ({_clean_inline(item['handoff_kind'])})" for item in entries),
        ])
    if op == "verify":
        summary = (
            f"Attested Autopilot JSON evidence {_clean_inline(result['evidence_id'])}: {result['status']} "
            f"({result['verified_files']}/{result['file_count']} files verified)"
        )
        return "\n".join([summary, *(_clean_inline(error) for error in result.get("errors", []))])
    if op == "attach-evidence":
        return (
            f"Recorded evidence {_clean_inline(result['evidence_id'])} for handoff "
            f"{_clean_inline(result['handoff_id'])} ({len(result['evidence_files'])} files, operator attestation)"
            f"\n  {_clean_inline(result['path'])}"
        )
    path = result.get("exported_path", result["path"])
    return (
        f"Handoff {_clean_inline(result['handoff_id'])} ({_clean_inline(result['handoff_kind'])})"
        f"\n  {_clean_inline(path)}"
    )


def _emit_handoff(args: Any, result: dict[str, Any], code: int = 0) -> int:
    if getattr(args, "output_format", "json") == "human":
        print(_format_handoff_result(args.handoff_op, result))
        return code
    return _emit_json(result, code)


def _handle_handoff(args: Any) -> int:
    op = args.handoff_op
    if op == "verify":
        result = handoff.verify_evidence_packet(args.packet)
        return _emit_handoff(args, {**result, "handoff_format": "attested-autopilot-json"}, 0 if result["verified"] else 1)

    state = State(getattr(args, "home", None), read_only=op in ("inspect", "list"), existing_only=True)
    if op == "export":
        result = handoff.export_execution_handoff(state, args.run_id, kind=args.kind, output_dir=args.output_dir, notes=args.notes)
        if getattr(args, "output_format", "json") == "human":
            maybe_emit_advisory(state, {"run_id": args.run_id})
        return _emit_handoff(args, result)
    if op == "list":
        return _emit_handoff(args, {"schema_version": 1, "handoffs": handoff.list_handoffs(state, args.run_id)})
    if op == "inspect":
        return _emit_handoff(args, handoff.inspect_handoff(state, args.run_id, args.handoff_id))
    if op == "attach-evidence":
        return _emit_handoff(args, _attach_evidence(state, args))
    raise ValueError(f"Unsupported autopilot handoff operation: {op!r}")


def _handle_chat(state: State, args: Any) -> int:
    session = supervisor.open_session(
        state,
        supervisor.OpenSessionOptions(
            session_id=args.session_id,
            profile_name=args.profile,
            config_path=args.config,
            run_id=args.run_id,
        ),
    )
    session_id = session["session_id"]
    as_json = getattr(args, "output_format", "human") == "json"
    if args.message is not None:
        turn = supervisor.handle_message(state, session_id, args.message)
        if as_json:
            return _emit_json(turn)
        print(turn["reply"])
        return 0
    if as_json:
        return _emit_json(session)
    print(f"Supervisor session {session_id} ready. Type 'help' for commands or 'exit' to leave.")
    while True:
        if sys.stdin.isatty():
            sys.stdout.write("supervisor> ")
            sys.stdout.flush()
        raw = sys.stdin.readline()
        if raw == "":
            return 0
        line = raw.strip()
        if not line:
            continue
        if line.lower() in ("exit", "quit"):
            return 0
        try:
            turn = supervisor.handle_message(state, session_id, line)
            print(turn["reply"])
        except (ValueError, OSError) as error:
            print(f"Error: {error}")


def _parse_leaf_skills(values: list[str]) -> dict[str, str | list[str]]:
    bindings: dict[str, list[str]] = {}
    for value in values:
        path, separator, skill = value.partition("=")
        if not separator or not path or not skill or "=" in skill:
            raise ValueError("--leaf-skill requires LEAF=SELECTOR")
        bindings.setdefault(path, []).append(skill)
    return dict(bindings)


def _handle_start(state: State, args: Any) -> int:
    if bool(args.config is not None) == bool(args.profile is not None):
        raise ValueError("Provide either a config file path or --profile NAME (not both)")
    stream_enabled, stream_format = args.stream, args.stream_format
    on_event = _build_stream_callback(stream_enabled, stream_format)
    overrides = {key: getattr(args, key, None) for key in ("goal", "mode", "wall_seconds", "max_concurrency",
                                                            "max_rounds", "review_packet", "preflight", "prior_review", "repo_view", "owner_receipts", "swap_review_models", "project_skills",
                                                            "workspace_dir", "codex_config", *tiering.REVIEW_OPTIONS)}
    acceptance_args = getattr(args, "acceptance_arg", None)
    acceptance_iso = getattr(args, "acceptance_isolation", None)
    acceptance_timeout = getattr(args, "acceptance_timeout", None)
    acceptance_command: dict[str, Any] | None = None
    if acceptance_args is not None:
        acceptance_command = {"argv": list(acceptance_args)}
        if acceptance_iso is not None:
            acceptance_command["isolation"] = acceptance_iso
        if acceptance_timeout is not None:
            acceptance_command["timeout_seconds"] = acceptance_timeout
    elif acceptance_iso is not None or acceptance_timeout is not None:
        raise ValueError("--acceptance-isolation and --acceptance-timeout require --acceptance-arg")
    overrides.update(human_gates=args.human_gate, auto_accept=True if args.auto_accept else None,
                     inactivity_timeout_seconds=getattr(args, "inactivity_timeout", None),
                     checkpoint_ttl_seconds=args.checkpoint_ttl, evidence_files=args.evidence_file,
                     context_files=getattr(args, "context_file", None),
                     leaf_skills=_parse_leaf_skills(getattr(args, "leaf_skill", None) or []) or None,
                     allowed_tools=getattr(args, "allow_tool", None),
                     acceptance_command=acceptance_command)
    options = engine.bind_start_options(overrides, auto_advance=not args.no_advance, on_event=on_event)
    run = engine.start_run(state, profile_name=args.profile, config_path=args.config, options=options)
    code = _execution_exit_code(run)
    if getattr(args, "output_format", "json") == "human":
        return _emit_run(args, run, code)
    admission = run.get("admission")
    if stream_enabled and stream_format == "human" and isinstance(admission, dict):
        admission_lines = format_admission_lines({**admission, "diagnostics": []}, indent="")
        if admission_lines:
            sys.stderr.write("\n".join(admission_lines) + "\n")
            sys.stderr.flush()
    return _emit_run(args, run, code)


def _handle_status(state: State, args: Any) -> int:
    run = engine.inspect_run(state, args.run_id)
    summary = supervisor.summarize_run_handoffs(state, args.run_id)
    human = getattr(args, "output_format", "json") == "human"
    if human or summary["handoffs"] or summary["evidence"] or summary["truncated"]:
        run = {**run, "handoff_summary": summary}
    if getattr(args, "events", False):
        events_doc = engine.read_run_events(state, args.run_id, after_seq=0, limit=int(args.events_limit))
        if human:
            print(format_run_human(run, state=state, events=events_doc["events"], latest_event_seq=events_doc["latest_seq"]))
            maybe_emit_advisory(state, run)
            return 0
        run = {**run, "events": events_doc["events"], "latest_event_seq": events_doc["latest_seq"]}
    return _emit_run(args, run)


def _handle_events(state: State, args: Any) -> int:
    doc = engine.read_run_events(state, args.run_id, after_seq=int(args.after), limit=int(args.limit))
    if getattr(args, "ndjson", False):
        for entry in doc["events"]:
            print(json.dumps(entry, ensure_ascii=False, sort_keys=True))
        return 0
    return _emit_json(doc)


def _handle_advance(state: State, args: Any) -> int:
    on_event = _build_stream_callback(bool(getattr(args, "stream", False)), str(getattr(args, "stream_format", "human")))
    runner = engine.retry_failed_run if getattr(args, "retry_failed", False) else engine.advance_run
    run = runner(state, args.run_id, on_event=on_event)
    return _emit_run(args, run, _execution_exit_code(run))


def _handle_note(state: State, args: Any) -> int:
    if bool(args.note) == bool(args.note_file):
        raise ValueError("Provide either --note TEXT or --note-file PATH (not both)")
    text = args.note if args.note else read_raw(args.note_file, 16_384).decode("utf-8")
    run = engine.append_note(state, args.run_id, text, source=args.source)
    return _emit_run(args, run)


def _handle_decide(state: State, args: Any) -> int:
    on_event = _build_stream_callback(bool(getattr(args, "stream", False)), str(getattr(args, "stream_format", "human")))
    raw_carryover = getattr(args, "carryover_blocker", None)
    run = engine.decide_run(
        state,
        args.run_id,
        args.action,
        engine.DecisionOptions(
            note=args.note,
            expected_decision_id=args.decision_id,
            auto_advance=not bool(args.no_advance),
            on_event=on_event,
            wall_seconds=getattr(args, "wall_seconds", None),
            max_rounds=getattr(args, "max_rounds", None),
            to_round=getattr(args, "to_round", None),
            fallback_backend=getattr(args, "fallback_backend", None),
            fallback_model=getattr(args, "fallback_model", None),
            slice_budget_waiver=getattr(args, "waive_slice_budget", None),
            finding_adjudications=ledger.parse_adjudication_cli_args(args.adjudicate, args.adjudicate_file),
        ),
        carryover_blockers=list(raw_carryover) if raw_carryover else None,
    )
    return _emit_run(args, run, 0 if args.no_advance else _execution_exit_code(run))


def _handle_distill(state: State, args: Any) -> int:
    backend = getattr(args, "backend", None)
    model = getattr(args, "model", None)
    effort = getattr(args, "effort", None)
    codex_config = getattr(args, "codex_config", None)
    if backend is None and any(value is not None for value in (model, effort, codex_config)):
        raise ValueError("--model, --effort, and --codex-config require --backend")
    synthesis = (
        engine.DistillSynthesisOptions(
            backend=backend,
            model=model,
            effort=effort,
            codex_config=codex_config,
        )
        if backend is not None
        else None
    )
    return _emit_json(engine.distill_terminal_lessons(state, args.run_id, synthesis=synthesis))


def _handle_runs(state: State, args: Any) -> int:
    rows = engine.list_runs(state, project_id=args.project)
    if getattr(args, "output_format", "json") == "human":
        if not rows:
            print("(no autopilot runs)")
            return 0
        for row in rows:
            run_id = _clean_inline(row.get("run_id")) or "?"
            status = _clean_inline(row.get("status")) or "?"
            workflow = _clean_inline(row.get("workflow")) or "?"
            rnd = row.get("round")
            project = _clean_inline(row.get("project")) or "?"
            print(f"{run_id}  {status}  workflow={workflow}  round={rnd}  project={project}")
        return 0
    return _emit_json({"schema_version": 1, "runs": rows})


def handle_autopilot(args: Any) -> int:
    """Dispatch ``ergora workflow autopilot`` subcommands."""
    if args.operation == "start" and args.json:
        if args.output_format == "human":
            raise ValueError("--json conflicts with --format human")
        args.output_format, args.stream_format = "json", "ndjson"
    if args.operation == "handoff":
        return _handle_handoff(args)
    if args.operation == "init":
        return _handle_init(args)
    if getattr(args, "compact", False) and getattr(args, "output_format", "json") != "json":
        raise ValueError("--compact requires --format json")
    state = State(resolve_home(getattr(args, "home", None)), read_only=args.operation in ("status", "events", "runs"))
    handlers = {
        "profile": _handle_profile,
        "start": _handle_start,
        "distill": _handle_distill,
        "status": _handle_status,
        "events": _handle_events,
        "advance": _handle_advance,
        "runs": _handle_runs,
        "decide": _handle_decide,
        "note": _handle_note,
        "stop": lambda st, a: _emit_run(a, engine.stop_run(st, a.run_id, reason=a.reason)),
        "checkpoint": lambda st, a: _emit_json(
            engine.set_checkpoint(
                st,
                a.run_id,
                a.node,
                mode=a.mode,
                options=engine.CheckpointOptions(when=a.when),
            )
        ),
        "chat": _handle_chat,
    }
    handler = handlers.get(args.operation)
    if handler is None:
        raise ValueError(f"Unsupported autopilot operation: {args.operation!r}")
    return handler(state, args)
