"""Leaf prompt compilation, timeout/inactivity enforcement, heartbeats, and result verification."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import ergora.agents.backends as agent_backends
import ergora.agents.runs as agent_runs
import ergora.definitions.workflows as workflow_definitions
import ergora.evidence.agent_sources as agent_sources
from ergora.agents import flow_map, graphs, mcp
from ergora.agents.backend_adapters.quota import PROVIDER_QUOTA_EXHAUSTED, iter_json_lines, read_bounded_tail
from ergora.autopilot import (
    _agent_receipts,
    _checkpoints,
    _events,
    _evidence,
    _owner_receipts,
    _projections,
    _provenance,
    _receipts,
    _store,
    _workspace,
    benchmark,
    profiles,
    tool_nodes,
)
from ergora.autopilot._types import (
    DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
    MAX_SUMMARY_CHARS,
    DispatchTicket,
    ExecContext,
    LeafOutcome,
    RunVerificationPolicy,
    current_epoch,
    measure_tick,
)
from ergora.configuration import catalog
from ergora.configuration import validation as contracts
from ergora.improvement import lessons
from ergora.storage.assets import canonical_json_bytes, canonical_sha256, decode_record, parse_json, read_raw
from ergora.storage.state import State, now

_SHA256_HEX_RE = re.compile(r"^[a-f0-9]{64}$")
_ADVISORY_OPEN_RE = re.compile(
    r"^```(advisory[-_]?blocker[-_]?handoffs|blocker[-_]?handoffs|json)[ \t]*\r?$",
    re.IGNORECASE | re.MULTILINE,
)
_ADVISORY_CLOSE_RE = re.compile(r"^```[ \t]*\r?$", re.MULTILINE)
_MAX_ADVISORY_BLOCK_BYTES = 16_384
_MAX_ADVISORY_ITEMS_PER_LEAF = 16
_REQUIRED_ADVISORY_KEYS = frozenset({"blocker", "suggested_direction", "evidence_ref"})
_EVIDENCE_REF_KEYS = frozenset({"producer_leaf", "leaf", "run", "run_id", "round", "local_id", "id"})
_MAX_EVIDENCE_REF_CHARS = 256
_MAX_EVIDENCE_REF_PART_CHARS = 128
_COMPOSITION_PROMPT_CEILING = contracts.COMPOSITION_INPUT["properties"]["max_prompt_bytes"]["maximum"]
_COMPILED_OVERFLOW_RE = re.compile(r"Complete composition prompt exceeds the input byte limit: (\d+) > \d+")
_CODEX_CONFIG_REMEDIATION = (
    "Pass --codex-config <path> or set routing.codex_config or routing.backend_configs.codex in the profile or config. "
    'To use the built-in provider, pass a minimal TOML file containing model_provider = "openai".'
)
UPSTREAM_HEADING = "Completed Upstream Evidence:"
_ADVISORY_HEADING = _projections.ADVISORY_HEADING
_FEEDBACK_HEADING = _projections.FEEDBACK_HEADING
_AUTHOR_REVISION_GUARD = _projections.AUTHOR_REVISION_GUARD
_REVIEWER_REVISION_GUARD = _projections.REVIEWER_REVISION_GUARD


@dataclass(frozen=True)
class LeafVerificationTarget:
    """Identity and policy expectations for inspecting a completed or reconciled agent run."""

    project_id: str
    agent_run_id: str
    expected_input_digest: str
    role: str
    policy: RunVerificationPolicy | None = None


effective_leaf_mode = _agent_receipts.effective_leaf_mode
_scoped_evidence = _agent_receipts.scoped_evidence
resolve_leaf_projection = _projections.resolve_leaf_projection
effective_run_projection = _projections.effective_run_projection
project_reviewer_factual_manifest = _projections.project_reviewer_factual_manifest
PROJECTION_DEFAULT = _projections.PROJECTION_DEFAULT
PROJECTION_REVIEWER_FACTUAL = _projections.PROJECTION_REVIEWER_FACTUAL
PROJECTION_BLIND_PROBLEM_BRIEF = _projections.PROJECTION_BLIND_PROBLEM_BRIEF
PROJECTION_LEAD_CALIBRATION = _projections.PROJECTION_LEAD_CALIBRATION


def verify_run_binding(state: State, run: dict[str, Any]) -> None:
    """Re-verify pinned project revision before dispatch/resume."""
    project = state.project(run["project"])
    expected_rev = run.get("project_revision")
    if expected_rev is not None and project.get("revision") != expected_rev:
        raise ValueError("Project revision changed before Autopilot leaf admission")


class LeafAdmissionRejectionError(ValueError):
    """A particular consumer cannot be admitted with its upstream evidence."""

    def __init__(self, leaf_path: str, reason: str) -> None:
        self.leaf_path = leaf_path
        self.reason = reason
        super().__init__(f"Autopilot leaf {leaf_path} {reason}")


def _original_upstream_evidence(
    state: State, run: dict[str, Any], leaf: dict[str, Any], nstate: dict[str, Any], consumer: str,
) -> tuple[_agent_receipts.VerifiedLeafReceipt, dict[str, str]]:
    run_id = nstate.get("last_run_id")
    detail = f"cannot verify upstream evidence from {leaf['path']} (Run {run_id})"
    try:
        original = _receipts.verify_leaf(state, run, leaf, require_policy=True)
    except _agent_receipts.ReceiptVerificationError as error:
        raise LeafAdmissionRejectionError(consumer, f"{detail}: {error}") from error
    ref = original.receipt
    return original, {
        "instance": ref["node"], "run_id": ref["agent_run_id"],
        "input_digest": ref["input_digest"], "result_sha256": ref["result_sha256"],
    }


def _original_upstream_document(
    state: State, run: dict[str, Any], leaf: dict[str, Any], nstate: dict[str, Any], consumer: str,
) -> dict[str, Any]:
    original, _ = _original_upstream_evidence(state, run, leaf, nstate, consumer)
    return original.document


def extract_flow_map_identities(initial_context: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """Extract canonical original baseline/source SHA identities required by ``required_flow_map``."""
    extra = initial_context.get("extra") if isinstance(initial_context, dict) else None
    if not isinstance(extra, dict):
        return None, "missing-original-identities"
    baseline = extra.get("baseline")
    source = extra.get("source")
    if not isinstance(baseline, dict) or not isinstance(source, dict):
        return None, "missing-original-identities"
    raw_sha = baseline.get("raw_sha256")
    source_sha = source.get("source_sha256")
    if (
        not isinstance(raw_sha, str)
        or _SHA256_HEX_RE.fullmatch(raw_sha) is None
        or not isinstance(source_sha, str)
        or _SHA256_HEX_RE.fullmatch(source_sha) is None
    ):
        return None, "missing-original-identities"
    return {"baseline": dict(baseline), "source": dict(source)}, None


class FlowMapBlockError(flow_map.FlowMapBlocked):
    """Autopilot pre-dispatch FlowMap block preserving canonical reason and producer metadata."""

    def __init__(self, message: str, *, reason: str, producer: dict[str, Any] | None = None) -> None:
        super().__init__(message, producer)
        self.reason = reason


def _validate_required_flow_map_response(
    run: dict[str, Any],
    leaf: dict[str, Any],
    producer_leaf: dict[str, Any],
    nstate: dict[str, Any],
    verified_payload: tuple[dict[str, Any], str | None],
) -> None:
    document, producer_task_sha256 = verified_payload
    producer = {
        "instance": producer_leaf["path"],
        "run_id": str(nstate.get("last_run_id") or ""),
        "input_digest": str(nstate.get("last_input_digest") or ""),
        "result_sha256": str(nstate.get("output_sha256") or ""),
    }
    expected_task_sha256 = str(nstate.get("last_task_sha256") or "")
    initial_context = run.get("initial_context")
    original: Any = initial_context.get("extra") if isinstance(initial_context, dict) else None
    try:
        flow_map.validate_flow_map_payload(
            original,
            document,
            expected_task_sha256=expected_task_sha256,
            producer_task_sha256=producer_task_sha256,
            producer=producer,
        )
    except flow_map.FlowMapBlocked as error:
        reason = str(error)
        run_label = producer["run_id"] or "custom-runner"
        raise FlowMapBlockError(
            f"Autopilot leaf {leaf['path']} FlowMap check blocked ({reason}) "
            f"from {producer_leaf['path']} (Run {run_label})",
            reason=reason,
            producer=producer,
        ) from error


def _check_required_flow_map_producer(run: dict[str, Any], leaf: dict[str, Any], by_path: dict[str, dict[str, Any]]) -> str | None:
    port = leaf.get("required_flow_map")
    if not isinstance(port, str) or not port:
        return None
    producer = leaf.get("flow_map_producer")
    dependencies = set(leaf.get("depends_on") or ())
    if not isinstance(producer, str) or producer not in by_path or producer not in dependencies:
        raise FlowMapBlockError(
            f"Autopilot leaf {leaf['path']} requires FlowMap port {port!r}, "
            "but no upstream FlowMap producer leaf exists in its depends_on graph",
            reason="unverified-producer",
            producer=None,
        )
    pstate = run["node_states"].get(producer)
    if pstate is None or pstate.get("status") != "completed":
        raise FlowMapBlockError(
            f"Autopilot leaf {leaf['path']} requires completed FlowMap producer {producer}",
            reason="unverified-producer",
            producer=None,
        )
    return producer


def _selected_route(run: dict[str, Any], path: str) -> dict[str, Any] | None:
    routes = (run.get("admission") or {}).get("routes", ())
    return next((route for route in routes if isinstance(route, dict) and route.get("path") == path), None)


def _effective_leaf_tool(run: dict[str, Any], path: str, *, run_dir: Path | None = None) -> str | None:
    override = _provenance.verified_leaf_fallback_decision(
        run, path, target_round=run.get("round"), run_dir=run_dir,
    )
    if override is not None:
        return str(override["backend"])
    selected = _selected_route(run, path)
    return str(selected["tool"]) if selected is not None else None


def _effective_compiled_limit(run: dict[str, Any], path: str, *, run_dir: Path | None = None) -> int:
    config_limit = int(run["config"]["budget"]["max_prompt_bytes"])
    tool = _effective_leaf_tool(run, path, run_dir=run_dir)
    if tool is None:
        return config_limit
    adapter = agent_backends.for_binding({"tool": tool})
    mode = effective_leaf_mode(run["config"], path, run=run)
    transport_limit = adapter.max_prompt_bytes(mode)
    limit = config_limit if transport_limit is None else min(config_limit, transport_limit)
    delivery = ((run.get("admission") or {}).get("packet_diff_delivery") or {}).get(path)
    if delivery and delivery["route"] == "inline":
        tools = _packet_prompt_tools(run, _leaf_by_path(run, path))
        limit = min(limit, profiles.DEFAULT_MAX_PROMPT_BYTES) - adapter.task_prompt_framing_bytes(mode, tools)
    return limit


@dataclass(frozen=True)
class LeafTask:
    content: bytes
    shared_size: int | None
    factual_tail_sha256: str | None = None
    compact_sources: bool = False


def _compiled_prompt_bytes(composition: dict[str, Any], path: str, task: LeafTask) -> int:
    if len(task.content) > _COMPOSITION_PROMPT_CEILING:
        # Measure the same resource framing with a short task when the original exceeds the parser ceiling.
        sample = LeafTask(b"xy", 1 if task.shared_size is not None else None, compact_sources=task.compact_sources)
        framing = _compiled_prompt_bytes(composition, path, sample) - len(sample.content)
        return framing + len(task.content.removeprefix(b"\xef\xbb\xbf"))
    try:
        request, _ = workflow_definitions.compile_input(
            composition, path, task.content, _COMPOSITION_PROMPT_CEILING, shared_task_bytes=task.shared_size, compact_sources=task.compact_sources,
        )
    except workflow_definitions.PromptCapacityError as error:
        overflow = _COMPILED_OVERFLOW_RE.fullmatch(str(error))
        if overflow is None:
            raise
        return int(overflow[1])
    return request["prompt_bytes"]


def _backend_overflow_detail(
    run: dict[str, Any], path: str, compiled_bytes: int, *, run_dir: Path | None = None,
) -> str:
    tool = _effective_leaf_tool(run, path, run_dir=run_dir)
    if tool is None:
        return ""
    adapter = agent_backends.for_binding({"tool": tool})
    try:
        adapter.check_prompt_size(effective_leaf_mode(run["config"], path, run=run), compiled_bytes)
    except ValueError as error:
        return f" ({error})"
    return ""


def compute_leaf_prompt_budget(
    run: dict[str, Any],
    composition: dict[str, Any],
    leaf: dict[str, Any],
) -> dict[str, int]:
    """Compute exact compiled prompt byte headroom available for upstream evidence on one leaf."""
    config_limit = int(run["config"]["budget"]["max_prompt_bytes"])
    effective_limit = _effective_compiled_limit(run, leaf["path"])
    base_bytes = _compiled_prompt_bytes(composition, leaf["path"], build_leaf_task(run, leaf))
    headroom = effective_limit - base_bytes
    budget = {
        "config_limit_bytes": config_limit,
        "effective_limit_bytes": effective_limit,
        "base_compiled_bytes": base_bytes,
        "remaining_upstream_bytes": max(0, headroom),
        "exact_base_bytes": base_bytes,
        "base_headroom_bytes": headroom,
    }
    upstream_count = len(leaf.get("depends_on", ()))
    if upstream_count > 1:
        budget.update(
            upstream_count=upstream_count,
            estimated_per_upstream_headroom_bytes=headroom // upstream_count,
        )
    return budget


# A spilled dependency still contributes its entire Unicode summary and a
# provenance/URI block. Writers also receive a drop path, retry and campaign timing.
_DEPENDENCY_RESERVE = 4 * MAX_SUMMARY_CHARS + 2048
_WORKSPACE_TAIL_RESERVE = 8192


def _packet_prompt_tools(run: dict, leaf: dict) -> list[str]:
    context = run["initial_context"]
    external = leaf.get("depends_on") or _store.spilled_evidence(context) or _store.spilled_context(context, leaf)
    repo = "repo_view" in context or _agent_receipts.requires_candidate_repo_view(run, leaf)
    return mcp.scope_tools({"query": True} if external else None, {} if repo else None)


def freeze_packet_diff_delivery_plan(run: dict[str, Any], composition: dict[str, Any]) -> None:
    """Freeze a per-leaf complete-patch inline vs paged delivery plan at admission under the effective prompt limit."""
    admission = run.get("admission")
    if not isinstance(admission, dict) or not _agent_receipts.uses_scoped_rendering(run):
        return
    found = _agent_receipts.packet_diff_entries(run)
    if found is None:
        admission.pop("packet_diff_delivery", None)
        return
    delivery: dict[str, dict[str, Any]] = {}
    for leaf in run["leaves"]:
        path = leaf["path"]
        if "capability" in leaf:
            continue
        mode = effective_leaf_mode(run["config"], path, run=run)
        if mode not in ("task-mcp", "workspace-task-mcp") or not found.visible(run, leaf):
            continue
        candidate = found.plan("inline")
        probe_run = {**run, "admission": {**admission, "packet_diff_delivery": {path: candidate}}}
        compiled = _compiled_prompt_bytes(composition, path, build_leaf_task(probe_run, leaf))
        limit = _effective_compiled_limit(probe_run, path)
        reserve = _DEPENDENCY_RESERVE * len(leaf.get("depends_on", ()))
        if mode == "workspace-task-mcp":
            reserve += _WORKSPACE_TAIL_RESERVE
        delivery[path] = candidate if compiled + reserve <= limit else found.plan("paged")
    if delivery:
        admission["packet_diff_delivery"] = delivery
    else:
        admission.pop("packet_diff_delivery", None)


def compute_initial_prompt_budgets(
    run: dict[str, Any],
    composition: dict[str, Any],
) -> dict[str, dict[str, int]]:
    """Compute dynamic compiled-byte upstream budgets for every admitted read-only leaf."""
    return {
        leaf["path"]: compute_leaf_prompt_budget(run, composition, leaf)
        for leaf in run["leaves"]
        if "capability" not in leaf and (
            leaf["readonly_safe"]
            or _workspace.workspace_authorized(run["config"], leaf)
            or leaf["path"] in run["config"].get("leaf_skills", {})
        )
    }


def prompt_headroom_diagnostics(budgets: dict[str, dict[str, int]]) -> list[dict[str, str]]:
    diagnostics = []
    for path, budget in budgets.items():
        estimate = budget.get("estimated_per_upstream_headroom_bytes")
        if estimate is None or (estimate >= 24 * 1024 and budget["base_headroom_bytes"] >= 48 * 1024):
            continue
        diagnostics.append({
            "code": "low_fan_in_prompt_headroom",
            "severity": "warning",
            "leaf_path": path,
            "message": (
                f"Leaf {path} has {budget['base_headroom_bytes']:,} bytes of base prompt headroom. "
                f"Pre-run estimate: {estimate:,} bytes per upstream leaf across {budget['upstream_count']} "
                "upstream leaves. Dispatch checks the complete prompt with actual upstream evidence."
            ),
        })
    return diagnostics


def render_upstream_for_leaf(
    projection: _projections.LeafProjection,
    reference: dict[str, str],
    document: dict[str, Any],
    producer_role: str,
    *,
    spilled: dict[str, Any] | None = None,
) -> list[str]:
    """Render one verified upstream entry honoring the consumer leaf's host projection."""
    if projection.strip_upstream_narrative:
        return _projections.render_factual_upstream_entry(reference, reference["instance"], reference["run_id"])
    if spilled is not None:
        return render_spilled_upstream(reference, document, producer_role, spilled)
    return render_original_upstream(reference, document, producer_role)


def _render_single_upstream_entry(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    producer_leaf: dict[str, Any],
    required_flow_producer: str | None,
) -> tuple[list[str], dict[str, str] | None, _agent_receipts.VerifiedLeafReceipt | None]:
    path = producer_leaf["path"]
    nstate = run["node_states"][path]
    run_id = nstate.get("last_run_id")
    projection = _projections.effective_run_projection(run, leaf)
    synthetic = _store.live_runner_outcome(ctx, run, path)
    if synthetic is not None:
        if required_flow_producer == path:
            _validate_required_flow_map_response(run, leaf, producer_leaf, nstate, ({}, None))
        if projection.strip_upstream_narrative:
            return _projections.render_factual_upstream_entry(None, path, run_id), None, None
        evidence = [
            f"- {path} [custom runner attempt={run_id}]",
            f"  Unverified Custom Runner Summary: {synthetic.summary or '(no summary)'}",
        ]
        excerpt = synthetic.response_excerpt
        if isinstance(excerpt, str) and excerpt.strip() not in ("", "null"):
            evidence.extend(["  Unverified Custom Runner Response Excerpt:", excerpt])
        return evidence, None, None
    original, reference = _original_upstream_evidence(
        ctx.state, run, producer_leaf, nstate, leaf["path"],
    )
    if required_flow_producer == path:
        task_digest = original.supplied_input["request"].get("task_sha256")
        _validate_required_flow_map_response(run, leaf, producer_leaf, nstate, (original.document, task_digest))
    rendered = render_upstream_for_leaf(projection, reference, original.document, producer_leaf["role"])
    return rendered, reference, original


def render_original_upstream(reference: dict[str, str], document: dict[str, Any], role: str) -> list[str]:
    summary, verdict, _ = _agent_receipts.extract_structured_fields(document, role)
    verdict_text = f" verdict={verdict}" if verdict is not None else ""
    evidence = [
        f"- {reference['instance']} [run={reference['run_id']} input_sha256={reference['input_digest']} "
        f"result_sha256={reference['result_sha256']}{verdict_text}]",
        f"  Verified Summary: {summary or '(no summary)'}",
    ]
    response = _agent_receipts.response_text(document)
    if response is None:
        evidence.append("  Structured Response Unavailable (original result has no response body).")
    else:
        evidence.extend(["  Verified Response (artifacts.response):", response, "  End Verified Response"])
    return evidence


@dataclass(frozen=True)
class _UpstreamEntry:
    producer_leaf: dict[str, Any]
    run_id: Any
    inline_lines: list[str]
    reference: dict[str, str] | None
    original: _agent_receipts.VerifiedLeafReceipt | None
    response_text: str | None
    response_bytes: int


def _spilled_upstream_lines(
    reference: dict[str, str],
    document: dict[str, Any],
    role: str,
    meta: dict[str, Any],
) -> list[str]:
    summary, verdict, _ = _agent_receipts.extract_structured_fields(document, role)
    verdict_text = f" verdict={verdict}" if verdict is not None else ""
    return [
        f"- {reference['instance']} [run={reference['run_id']} input_sha256={reference['input_digest']} "
        f"result_sha256={reference['result_sha256']}{verdict_text}]",
        f"  Verified Summary: {summary or '(no summary)'}",
        f"  Verified Response Spilled to Task MCP (read/query by URI via task-mcp): "
        f"uri={meta['uri']} bytes={meta['size']} sha256={meta['sha256']} (handle {meta['handle_digest']})",
    ]


def render_spilled_upstream(
    reference: dict[str, str], document: dict[str, Any], role: str, spilled: dict[str, Any],
) -> list[str]:
    return _spilled_upstream_lines(
        reference,
        document,
        role,
        {
            "uri": str(spilled["uri"]),
            "size": int(spilled["size"]),
            "sha256": str(spilled["sha256"]),
            "handle_digest": canonical_sha256(spilled["handle"]),
        },
    )


def _compiled_upstream_bytes(
    run: dict[str, Any],
    leaf: dict[str, Any],
    lines: list[str],
    diagnostic: dict[str, Any],
    composition: dict[str, Any] | None,
) -> int:
    if composition is not None:
        task = build_leaf_task(_without_lessons(run), leaf, upstream=lines, diagnostic=diagnostic)
        return _compiled_prompt_bytes(composition, leaf["path"], task)
    return sum(len(line.encode("utf-8")) + 1 for line in lines)


def _raise_upstream_capacity_error(
    run: dict[str, Any],
    leaf: dict[str, Any],
    actual_bytes: int,
    producer_info: tuple[str, Any],
    *,
    run_dir: Path | None = None,
) -> None:
    producer_path, run_id = producer_info
    effective_limit = _effective_compiled_limit(run, leaf["path"], run_dir=run_dir)
    shortfall = actual_bytes - effective_limit
    backend_detail = _backend_overflow_detail(run, leaf["path"], actual_bytes, run_dir=run_dir)
    raise workflow_definitions.PromptCapacityError(
        f"Autopilot leaf {leaf['path']} cannot fit its complete prompt and exceeds its {effective_limit} byte "
        f"prompt limit with upstream evidence from {producer_path} (Run {run_id}): "
        f"compiled {actual_bytes} UTF-8 bytes > {effective_limit} limit (shortfall {shortfall} bytes){backend_detail}"
    )


def _candidate_spilled_lines(entry: _UpstreamEntry) -> list[str]:
    if entry.reference is None or entry.original is None:
        raise RuntimeError("Spilled upstream entry requires reference and original record")
    uri = f"upstream/run-{entry.reference['run_id']}.md"
    return _spilled_upstream_lines(
        entry.reference,
        entry.original.document,
        entry.producer_leaf["role"],
        {
            "uri": uri,
            "size": entry.response_bytes,
            "sha256": "0" * 64,
            "handle_digest": "0" * 64,
        },
    )


def _render_candidate_upstream_lines(entries: list[_UpstreamEntry], spilled_indices: set[int]) -> list[str]:
    lines = ["", UPSTREAM_HEADING]
    for idx, entry in enumerate(entries):
        if idx in spilled_indices:
            lines.extend(_candidate_spilled_lines(entry))
        else:
            lines.extend(entry.inline_lines)
    return lines


def _eligible_spill_candidates(entries: list[_UpstreamEntry]) -> list[int]:
    scored: list[tuple[int, int]] = []
    for idx, entry in enumerate(entries):
        if (
            "capability" in entry.producer_leaf
            or entry.reference is None
            or entry.original is None
            or entry.response_text is None
            or not 0 < entry.response_bytes <= _store.MAX_SPILLED_UPSTREAM_BYTES
        ):
            continue
        inline_bytes = sum(len(line.encode("utf-8")) + 1 for line in entry.inline_lines)
        spilled_bytes = sum(len(line.encode("utf-8")) + 1 for line in _candidate_spilled_lines(entry))
        saved = inline_bytes - spilled_bytes
        if saved > 0:
            scored.append((-saved, idx))
    scored.sort()
    return [idx for _, idx in scored]


def _first_overflow_producer(
    run: dict[str, Any],
    leaf: dict[str, Any],
    entries: list[_UpstreamEntry],
    sizing: tuple[dict[str, Any], dict[str, Any] | None],
    effective_limit: int,
) -> tuple[int, tuple[str, Any]]:
    diagnostic, composition = sizing
    lines = ["", UPSTREAM_HEADING]
    actual = 0
    for entry in entries:
        lines.extend(entry.inline_lines)
        actual = _compiled_upstream_bytes(run, leaf, lines, diagnostic, composition)
        if actual > effective_limit:
            return actual, (entry.producer_leaf["path"], entry.run_id)
    last = entries[-1]
    return actual, (last.producer_leaf["path"], last.run_id)


def _materialize_spilled_upstream(
    ctx: ExecContext, entries: list[_UpstreamEntry], spilled_indices: set[int],
) -> tuple[list[str], list[dict[str, Any]]]:
    spilled_records: list[dict[str, Any]] = []
    final_lines = ["", UPSTREAM_HEADING]
    for idx, entry in enumerate(entries):
        if idx in spilled_indices:
            if entry.reference is None or entry.original is None or entry.response_text is None:
                raise RuntimeError("Spilled upstream entry requires reference, original record, and response text")
            spilled = _store.register_spilled_upstream(ctx.run_dir, entry.reference, entry.response_text)
            spilled_records.append(spilled)
            final_lines.extend(render_spilled_upstream(
                entry.reference, entry.original.document, entry.producer_leaf["role"], spilled,
            ))
        else:
            final_lines.extend(entry.inline_lines)
    return final_lines, spilled_records


def _fit_upstream_entries(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    entries: list[_UpstreamEntry],
    sizing: tuple[dict[str, Any], dict[str, Any] | None],
) -> tuple[list[str], list[dict[str, Any]]]:
    if not entries:
        return [], []
    diagnostic, composition = sizing
    effective_limit = _effective_compiled_limit(run, leaf["path"], run_dir=ctx.run_dir)
    inline_lines = ["", UPSTREAM_HEADING, *(line for entry in entries for line in entry.inline_lines)]
    if _compiled_upstream_bytes(run, leaf, inline_lines, diagnostic, composition) <= effective_limit:
        return inline_lines, []
    projection = _projections.effective_run_projection(run, leaf)
    can_spill = (
        not projection.strip_upstream_narrative
        and effective_leaf_mode(run["config"], leaf["path"], run=run) in ("task-mcp", "workspace-task-mcp")
        and ctx.leaf_runner is None
    )
    if not can_spill:
        actual, producer = _first_overflow_producer(run, leaf, entries, sizing, effective_limit)
        _raise_upstream_capacity_error(run, leaf, actual, producer, run_dir=ctx.run_dir)
    existing_external, _ = _store.leaf_read_grants(ctx.run_dir, run, leaf)
    max_new = mcp.remaining_external_slots(existing_external or {})
    spilled_indices: set[int] = set()
    spilled_bytes = 0
    actual = _compiled_upstream_bytes(run, leaf, inline_lines, diagnostic, composition)
    for idx in _eligible_spill_candidates(entries):
        if len(spilled_indices) >= max_new:
            break
        if spilled_bytes + entries[idx].response_bytes > _store.MAX_SPILLED_UPSTREAM_BYTES:
            continue
        spilled_indices.add(idx)
        spilled_bytes += entries[idx].response_bytes
        actual = _compiled_upstream_bytes(
            run, leaf, _render_candidate_upstream_lines(entries, spilled_indices), diagnostic, composition,
        )
        if actual <= effective_limit:
            break
    if actual > effective_limit:
        last = entries[-1]
        _raise_upstream_capacity_error(run, leaf, actual, (last.producer_leaf["path"], last.run_id), run_dir=ctx.run_dir)
    return _materialize_spilled_upstream(ctx, entries, spilled_indices)


def _verify_node_workspace_receipt_matches(
    leaf_path: str,
    producer_path: str,
    nstate: dict[str, Any],
    ws_receipt: dict[str, Any],
    ws_artifact: dict[str, Any],
) -> None:
    try:
        _workspace.verify_saved_workspace_capture_matches(
            f"upstream workspace capture for {producer_path}",
            nstate.get("workspace_receipt"),
            nstate.get("workspace_artifact"),
            ws_receipt,
            ws_artifact,
        )
    except ValueError as error:
        raise LeafAdmissionRejectionError(leaf_path, str(error)) from error


def _upstream_workspace_capture(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    producer_leaf: dict[str, Any],
) -> tuple[list[str], dict[str, Any] | None]:
    path = producer_leaf["path"]
    nstate = run["node_states"][path]
    if not _projections.is_workspace_producer_leaf(
        run, producer_leaf, nstate if isinstance(nstate, dict) else None,
    ):
        return [], None
    producer_run_id = nstate.get("last_run_id")
    if not isinstance(producer_run_id, str):
        raise LeafAdmissionRejectionError(leaf["path"], f"upstream workspace leaf {path} lacks last_run_id")
    saved_art = nstate.get("workspace_artifact")
    settled_sha = saved_art.get("sha256") if isinstance(saved_art, dict) else None
    if not isinstance(settled_sha, str) or not settled_sha:
        raise LeafAdmissionRejectionError(
            leaf["path"], f"upstream workspace artifact for {path} is missing its verified sha256 digest",
        )
    try:
        ws_receipt, ws_artifact = _workspace.load_verified_round_capture(
            ctx.run_dir,
            instance=path,
            agent_run_id=producer_run_id,
            expected_round=nstate.get("completed_round"),
            expected_artifact_sha256=settled_sha,
        )
    except (OSError, ValueError) as error:
        raise LeafAdmissionRejectionError(
            leaf["path"], f"upstream workspace capture from {path} failed verification: {error}",
        ) from error
    _verify_node_workspace_receipt_matches(leaf["path"], path, nstate, ws_receipt, ws_artifact)
    projection = _projections.effective_run_projection(run, leaf)
    try:
        _store.check_workspace_capture_exclusions_for_receipt(
            ctx.run_dir, run, leaf, (ws_receipt, ws_artifact), projection,
        )
    except ValueError as error:
        raise LeafAdmissionRejectionError(leaf["path"], str(error)) from error
    grant = (
        ws_artifact
        if effective_leaf_mode(run["config"], leaf["path"], run=run) in ("task-mcp", "workspace-task-mcp") and ctx.leaf_runner is None
        else None
    )
    return _workspace.render_workspace_receipt_lines(
        ws_receipt, strip_commit_subjects=projection.strip_upstream_narrative,
    ), grant


def _transitive_workspace_ancestors(
    run: dict[str, Any],
    leaf: dict[str, Any],
    by_path: dict[str, dict[str, Any]],
    *,
    node_states: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    direct_deps = leaf.get("leaf_depends_on", leaf.get("depends_on", ()))
    direct = set(direct_deps)
    states = run["node_states"] if node_states is None else node_states
    seen: set[str] = set()
    ordered: list[dict[str, Any]] = []

    def _visit(path: str) -> None:
        if path in seen or path not in by_path:
            return
        seen.add(path)
        node = by_path[path]
        for dep in node.get("leaf_depends_on", node.get("depends_on", ())):
            _visit(dep)
        nstate = states.get(path)
        if path not in direct and _projections.is_workspace_producer_leaf(
            run, node, nstate if isinstance(nstate, dict) else None,
        ):
            ordered.append(node)

    for dep in direct_deps:
        _visit(dep)
    return ordered


def _attach_transitive_workspace_grants(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    by_path: dict[str, dict[str, Any]],
    accum: tuple[list[dict[str, str]], list[dict[str, Any]]],
) -> None:
    references, workspace_artifacts = accum
    seen_refs = {item["instance"] for item in references}
    for ancestor in _transitive_workspace_ancestors(run, leaf, by_path):
        anc_path = ancestor["path"]
        nstate = run["node_states"].get(anc_path)
        if nstate is None or nstate["status"] != "completed":
            raise LeafAdmissionRejectionError(leaf["path"], f"has no completed upstream workspace evidence from {anc_path}")
        _, ws_grant = _upstream_workspace_capture(ctx, run, leaf, ancestor)
        if ws_grant is None:
            continue
        workspace_artifacts.append(ws_grant)
        if anc_path not in seen_refs:
            _, ref, _ = _render_single_upstream_entry(ctx, run, leaf, ancestor, None)
            if ref is not None:
                references.append(ref)
                seen_refs.add(anc_path)


def _upstream_response_payload(
    projection: _projections.LeafProjection,
    original: _agent_receipts.VerifiedLeafReceipt | None,
) -> tuple[str | None, int]:
    if projection.strip_upstream_narrative or original is None:
        return None, 0
    response = _agent_receipts.response_text(original.document)
    return response, len(response.encode("utf-8")) if response is not None else 0


def _collect_direct_upstream_entry(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    producer_leaf: dict[str, Any],
    flow_ctx: tuple[_projections.LeafProjection, str | None],
) -> tuple[_UpstreamEntry, dict[str, Any] | None]:
    projection, required_flow_producer = flow_ctx
    path = producer_leaf["path"]
    nstate = run["node_states"].get(path)
    if nstate is None or nstate["status"] != "completed":
        raise LeafAdmissionRejectionError(leaf["path"], f"has no completed upstream evidence from {path}")
    evidence, reference, original = _render_single_upstream_entry(
        ctx, run, leaf, producer_leaf, required_flow_producer,
    )
    ws_grant = None
    if projection.mode != _projections.PROJECTION_BLIND_PROBLEM_BRIEF:
        ws_lines, ws_grant = _upstream_workspace_capture(ctx, run, leaf, producer_leaf)
        if ws_lines:
            evidence = [*evidence, *ws_lines]
    response, response_bytes = _upstream_response_payload(projection, original)
    entry = _UpstreamEntry(
        producer_leaf=producer_leaf,
        run_id=nstate.get("last_run_id"),
        inline_lines=evidence,
        reference=reference,
        original=original,
        response_text=response,
        response_bytes=response_bytes,
    )
    return entry, ws_grant


def format_upstream_evidence(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    *,
    composition: dict[str, Any] | None = None,
) -> tuple[list[str], list[dict[str, str]], dict, list[dict[str, Any]], list[dict[str, Any]]]:
    projection = _projections.effective_run_projection(run, leaf)
    by_path = {item["path"]: item for item in run["leaves"]}
    required_flow_producer = _check_required_flow_map_producer(run, leaf, by_path)
    dependencies: list[str] = list(leaf.get("depends_on", ()))
    if required_flow_producer is not None and required_flow_producer not in dependencies:
        raise FlowMapBlockError(
            f"Autopilot leaf {leaf['path']} omits required FlowMap producer {required_flow_producer} from depends_on",
            reason="unverified-producer",
            producer=None,
        )
    entries: list[_UpstreamEntry] = []
    references: list[dict[str, str]] = []
    benchmark_receipts: dict[str, _agent_receipts.VerifiedLeafReceipt] = {}
    workspace_artifacts: list[dict[str, Any]] = []
    validated_flow_map = False
    for path in dependencies:
        if path not in by_path:
            raise LeafAdmissionRejectionError(leaf["path"], f"has no completed upstream evidence from {path}")
        entry, ws_grant = _collect_direct_upstream_entry(
            ctx, run, leaf, by_path[path], (projection, required_flow_producer),
        )
        entries.append(entry)
        if ws_grant is not None:
            workspace_artifacts.append(ws_grant)
        validated_flow_map = validated_flow_map or required_flow_producer == path
        if entry.reference is not None:
            references.append(entry.reference)
        if entry.original is not None and path in (benchmark.JOB, benchmark.DESIGN):
            benchmark_receipts[path] = entry.original
    if required_flow_producer is not None and not validated_flow_map:
        raise FlowMapBlockError(
            f"Autopilot leaf {leaf['path']} did not verify required FlowMap producer {required_flow_producer}",
            reason="unverified-producer",
            producer=None,
        )
    if projection.mode == _projections.PROJECTION_BLIND_PROBLEM_BRIEF:
        if "benchmark" in (run.get("config", {}).get("loop") or {}):
            raise ValueError(f"Projection mode 'blind_problem_brief' is incompatible with benchmark loop leaf {leaf['path']}")
        return [], references, {}, [], []
    _attach_transitive_workspace_grants(ctx, run, leaf, by_path, (references, workspace_artifacts))
    diagnostic = _benchmark_diagnostic_context(run, leaf["path"], benchmark_receipts)
    lines, spilled = _fit_upstream_entries(ctx, run, leaf, entries, (diagnostic, composition))
    return lines, references, diagnostic, spilled, workspace_artifacts


def _render_source_excerpt_lines(excerpts: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for item in excerpts:
        start = int(item["start_line"])
        end = int(item["end_line"])
        numbered = [f"{lineno}| {line}" for lineno, line in enumerate(str(item["text"]).split("\n"), start=start)]
        lines.extend([
            "",
            f"Source Excerpt ({item['path']} L{start}-L{end}):",
            f"Source-Commit: {item['source_commit']}",
            f"File-SHA-256: {item['file_sha256']}",
            *numbered,
            "End Source Excerpt",
        ])
    return lines


_render_advisory_blocker_lines = _projections.render_advisory_blocker_lines


def _leaf_by_path(run: dict[str, Any], path: str) -> dict[str, Any]:
    return next(item for item in run["leaves"] if item["path"] == path)


def _round_snapshot(run: dict[str, Any], dispatch_round: int | None) -> dict[str, Any]:
    if dispatch_round is None or dispatch_round == run.get("round"):
        return run
    for snapshot in run.get("round_history") or ():
        if isinstance(snapshot, dict) and snapshot.get("round") == dispatch_round and isinstance(
            snapshot.get("node_states"), dict
        ):
            return snapshot
    raise ValueError(f"Missing round_history snapshot for historical round {dispatch_round}")


def _round_node_states(run: dict[str, Any], dispatch_round: int | None) -> dict[str, Any]:
    raw = _round_snapshot(run, dispatch_round).get("node_states")
    return raw if isinstance(raw, dict) else {}


def _resolve_frozen_host_checks(run: dict[str, Any], attempt_id: str) -> list[dict[str, Any]] | None:
    if "dispatched_host_checks_by_attempt" in run and not isinstance(run["dispatched_host_checks_by_attempt"], dict):
        raise ValueError("Corrupted dispatched_host_checks_by_attempt map in run state")
    by_attempt = run.get("dispatched_host_checks_by_attempt")
    if not isinstance(by_attempt, dict) or attempt_id not in by_attempt:
        return None
    raw_frozen = by_attempt[attempt_id]
    if isinstance(raw_frozen, str):
        snapshots = run.get("host_check_snapshots")
        if not isinstance(snapshots, dict) or raw_frozen not in snapshots or not isinstance(snapshots[raw_frozen], list):
            raise ValueError(f"Missing or corrupted host_check_snapshots entry {raw_frozen!r} for attempt {attempt_id}")
        snap = snapshots[raw_frozen]
        if any(not isinstance(item, dict) for item in snap):
            raise ValueError(f"Corrupted host_check_snapshots entry {raw_frozen!r} for attempt {attempt_id}")
        if canonical_sha256(snap) != raw_frozen:
            raise ValueError(f"Corrupted host_check_snapshots digest for attempt {attempt_id}")
        return list(snap)
    if isinstance(raw_frozen, list) and not _projections.has_projection_policy(run):
        return [item for item in raw_frozen if isinstance(item, dict)]
    raise ValueError(f"Corrupted frozen host_check_receipts snapshot for attempt {attempt_id}")


def _round_host_check_receipts(
    run: dict[str, Any],
    leaf: dict[str, Any],
    dispatch_round: int | None,
    *,
    attempt_run_id: str | None = None,
    live_dispatch: bool = False,
) -> list[dict[str, Any]]:
    target_round = dispatch_round if dispatch_round is not None else run.get("round")
    if live_dispatch:
        raw_live = run.get("host_check_receipts")
        return [
            item for item in (raw_live or ())
            if isinstance(item, dict) and type(item.get("round")) is int and item.get("round") == target_round
        ] if isinstance(raw_live, list) else []
    snapshot = _round_snapshot(run, dispatch_round)
    resolved_attempt = attempt_run_id
    if resolved_attempt is None:
        node_states = snapshot.get("node_states")
        nstate = node_states.get(leaf["path"]) if isinstance(node_states, dict) else None
        if isinstance(nstate, dict) and isinstance(nstate.get("last_run_id"), str) and nstate["last_run_id"]:
            resolved_attempt = nstate["last_run_id"]
    if isinstance(resolved_attempt, str) and resolved_attempt:
        if (resolved := _resolve_frozen_host_checks(run, resolved_attempt)) is not None:
            return resolved
        if (
            _projections.has_projection_policy(run)
            and _projections.effective_run_projection(run, leaf).mode == _projections.PROJECTION_REVIEWER_FACTUAL
        ):
            raise ValueError(f"Missing frozen host_check_receipts snapshot for attempt {resolved_attempt}")
    raw_host = snapshot.get("host_check_receipts")
    return [
        item for item in (raw_host or ())
        if isinstance(item, dict) and (type(item.get("round")) is not int or item.get("round") == target_round)
    ] if isinstance(raw_host, list) else []


def _workspace_receipt_entry(dep: str, nstate: dict[str, Any]) -> dict[str, Any] | None:
    ws_rec = nstate.get("workspace_receipt")
    ws_art = nstate.get("workspace_artifact")
    if not isinstance(ws_rec, dict) and not isinstance(ws_art, dict):
        return None
    if not isinstance(ws_rec, dict) or not isinstance(ws_art, dict):
        raise ValueError(f"Partial workspace capture state for upstream producer {dep}")
    art_uri = ws_art.get("uri")
    art_sha = ws_art.get("sha256")
    if not isinstance(art_uri, str) or not art_uri or not isinstance(art_sha, str) or not art_sha:
        raise ValueError(f"Workspace capture artifact for upstream producer {dep} lacks required uri or sha256")
    rec_uri = ws_rec.get("artifact_uri")
    rec_sha = ws_rec.get("artifact_sha256")
    if (isinstance(rec_uri, str) and rec_uri != art_uri) or (isinstance(rec_sha, str) and rec_sha != art_sha):
        raise ValueError(f"Workspace capture artifact disagrees with receipt for upstream producer {dep}")
    entry: dict[str, Any] = {
        "instance": dep,
        "artifact_uri": art_uri,
        "artifact_sha256": art_sha,
    }
    entry.update({k: v for k, v in ws_rec.items() if k in ("round_end_head", "round_start_head")})
    if isinstance(ws_rec.get("workspace_repo_view"), dict):
        entry["workspace_repo_view"] = dict(ws_rec["workspace_repo_view"])
    entry["working_tree_dirty"] = not _workspace.verified_clean(ws_rec)
    return entry


def _ordered_workspace_producer_paths(
    run: dict[str, Any],
    leaf: dict[str, Any],
    *,
    node_states: dict[str, Any],
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    by_path = {item["path"]: item for item in run.get("leaves", ()) if isinstance(item, dict) and "path" in item}
    direct_deps = leaf.get("leaf_depends_on", leaf.get("depends_on", ()))
    ordered_paths = [
        *(anc["path"] for anc in _transitive_workspace_ancestors(run, leaf, by_path, node_states=node_states)),
        *direct_deps,
    ]
    return list(dict.fromkeys(ordered_paths)), by_path


def _settled_workspace_receipts_for_leaf(
    run: dict[str, Any],
    leaf: dict[str, Any],
    *,
    dispatch_round: int | None = None,
) -> list[dict[str, Any]]:
    node_states = _round_node_states(run, dispatch_round)
    ordered_paths, _ = _ordered_workspace_producer_paths(run, leaf, node_states=node_states)
    receipts: list[dict[str, Any]] = []
    for dep in ordered_paths:
        nstate = node_states.get(dep)
        if isinstance(nstate, dict) and (entry := _workspace_receipt_entry(dep, nstate)) is not None:
            receipts.append(entry)
    return receipts


def verify_settled_workspace_captures_for_leaf(
    run_dir: Path,
    run: dict[str, Any],
    leaf: dict[str, Any],
    *,
    dispatch_round: int | None = None,
) -> None:
    """Verify every direct and transitive workspace capture used for this leaf against its sidecar."""
    node_states = _round_node_states(run, dispatch_round)
    ordered_paths, by_path = _ordered_workspace_producer_paths(run, leaf, node_states=node_states)
    for dep in ordered_paths:
        nstate = node_states.get(dep)
        nstate_dict = nstate if isinstance(nstate, dict) else None
        dep_leaf = by_path.get(dep)
        if not _projections.is_workspace_producer_leaf(run, dep_leaf, nstate_dict):
            continue
        if nstate_dict is None:
            raise ValueError(f"Workspace-authorized upstream producer {dep} is missing its saved workspace capture")
        entry = _workspace_receipt_entry(dep, nstate_dict)
        if entry is None:
            raise ValueError(f"Workspace-authorized upstream producer {dep} is missing its saved workspace capture")
        producer_run_id = nstate_dict.get("last_run_id")
        if not isinstance(producer_run_id, str) or not producer_run_id:
            raise ValueError(f"Settled workspace capture for upstream producer {dep} lacks last_run_id")
        ws_receipt, loaded_art = _workspace.load_verified_round_capture(
            run_dir,
            instance=dep,
            agent_run_id=producer_run_id,
            expected_round=nstate_dict.get("completed_round"),
            expected_artifact_sha256=entry["artifact_sha256"],
        )
        _workspace.verify_saved_workspace_capture_matches(
            f"Settled workspace capture for {dep}",
            nstate_dict.get("workspace_receipt"),
            nstate_dict.get("workspace_artifact"),
            ws_receipt,
            loaded_art,
        )


def _operator_evidence_lines(
    run: dict,
    leaf_path: str,
    *,
    projection: _projections.LeafProjection | None = None,
) -> list[str]:
    leaf = _leaf_by_path(run, leaf_path)
    active = _projections.effective_run_projection(run, leaf) if projection is None else projection
    if active.strip_operator_evidence:
        return []
    lines: list[str] = []
    if inlined := _agent_receipts.inlined_packet_diff(run, leaf_path):
        for item in inlined:
            digest = hashlib.sha256(item.content).hexdigest()
            lines.extend([
                "",
                workflow_definitions.format_inlined_patch_block(item.name, digest, item.content.decode("utf-8")),
            ])
    if items := _scoped_evidence(run, leaf_path):
        index = workflow_definitions.operator_evidence_index(items)
        lines.extend(["", "Operator Evidence (read by URI through task-mcp):",
                      *(json.dumps(entry, separators=(",", ":")) for entry in index)])
    elif not inlined:
        for item in run["initial_context"].get("evidence_files", ()):
            if not _projections.attachment_entry_visible_for_leaf(run, leaf, item, projection=active):
                continue
            lines.extend(["", f"Operator Evidence ({item['name']}):", f"SHA-256: {item['sha256']}",
                          item["text"], "End Operator Evidence"])
    if spilled := [
        item for item in _store.spilled_evidence(run["initial_context"])
        if _projections.attachment_entry_visible_for_leaf(run, leaf, item, projection=active)
    ]:
        lines.extend(["", "Oversized Operator Evidence (read/query by URI through task-mcp):"])
        for item in spilled:
            lines.append(
                f"- {item['name']}: uri={item['uri']} bytes={item['size']} "
                f"sha256={item['handle']['sha256']} (handle {canonical_sha256(item['handle'])})"
            )
    return lines


def _context_file_lines(
    run: dict,
    path: str,
    *,
    projection: _projections.LeafProjection | None = None,
) -> list[str]:
    leaf = _leaf_by_path(run, path)
    active = _projections.effective_run_projection(run, leaf) if projection is None else projection
    if active.strip_context_files:
        return []
    ctx = run["initial_context"]
    lines = []
    scoped = _store.spilled_context(ctx, leaf) if _store.spilled_context(ctx) else ()
    for item in ctx["context_files"]:
        if not _projections.attachment_entry_visible_for_leaf(run, leaf, item, projection=active):
            continue
        if "handle" in item:
            if item not in scoped:
                continue
            lines.extend(["", f"Context File ({item['source']}), read via task-mcp: {item['uri']}",
                          f"SHA-256: {item['handle']['sha256']} (handle {canonical_sha256(item['handle'])})"])
            if "preview" in item:
                lines.append(f"{item['handle']['size_bytes']} bytes · read(start_line=...) {item['preview']}")
        else:
            lines.extend(["", f"Context File ({item['source']}):", item["text"]])
    return lines


def _projected_tail_context_lines(
    run: dict[str, Any],
    leaf: dict[str, Any],
    *,
    dispatch_round: int | None = None,
    attempt_run_id: str | None = None,
    live_dispatch: bool = False,
) -> list[str]:
    ctx = run["initial_context"]
    projection = _projections.effective_run_projection(run, leaf)
    lines: list[str] = []
    if not projection.strip_source_excerpts:
        visible_excerpts = [
            item for item in (ctx.get("source_excerpts") or ())
            if isinstance(item, dict)
            and _projections.attachment_visible_for_leaf(
                run, leaf, str(item.get("path") or item.get("source") or ""), projection=projection,
            )
        ]
        lines.extend(_render_source_excerpt_lines(visible_excerpts))
    if (leaf.get("role") == "reviewer" and projection.mode != _projections.PROJECTION_REVIEWER_FACTUAL
            and (bundle := _projections.reviewer_preflight(run, leaf, []))):
        lines.extend(["", "Unverified preflight:", json.dumps(bundle, ensure_ascii=False, sort_keys=True)])
    if _projections.should_render_reviewer_manifest(run, leaf, projection):
        effective_round = dispatch_round if type(dispatch_round) is int else int(run["round"])
        ws_receipts = _settled_workspace_receipts_for_leaf(run, leaf, dispatch_round=dispatch_round)
        host_checks = _round_host_check_receipts(
            run, leaf, dispatch_round, attempt_run_id=attempt_run_id, live_dispatch=live_dispatch,
        )
        lines.extend(
            _projections.render_reviewer_factual_manifest_lines(
                run,
                leaf,
                workspace_receipts=ws_receipts,
                dispatch_round=effective_round,
                host_check_receipts=host_checks,
            )
        )
    extra = _projections.sanitized_structured_extra(
        ctx["extra"], projection, legacy=not _projections.has_projection_policy(run),
    )
    if extra:
        lines.extend(["", "Structured Parameters:", json.dumps(extra, sort_keys=True, ensure_ascii=False)])
    return lines


def _context_lines(
    run: dict,
    path: str,
    *,
    dispatch_round: int | None = None,
    attempt_run_id: str | None = None,
    live_dispatch: bool = False,
) -> list[str]:
    ctx = run["initial_context"]
    leaf = _leaf_by_path(run, path)
    projection = _projections.effective_run_projection(run, leaf)
    lines: list[str] = []
    if (leaf.get("role") == "reviewer" and _projections.has_projection_policy(run)
            and projection.mode != _projections.PROJECTION_REVIEWER_FACTUAL and "review_scope" in ctx["extra"]):
        lines.extend(["", f"review_scope: {ctx['extra']['review_scope']}"])
    if projection.mode == _projections.PROJECTION_BLIND_PROBLEM_BRIEF:
        return [*lines, *_projections.render_blind_problem_brief_lines(run)]
    if ctx["goal"]:
        lines.extend(["", "Objective:", ctx["goal"]])
    if ctx["task_text"]:
        lines.extend(["", "Task Instructions:", ctx["task_text"]])
    if ctx["task_file"] and _projections.attachment_entry_visible_for_leaf(
        run, leaf, ctx["task_file"], projection=projection,
    ):
        lines.extend(["", f"Task File ({ctx['task_file']['source']}):", ctx["task_file"]["text"]])
    lines.extend(_context_file_lines(run, path, projection=projection))
    if _store.is_round_planner(run, leaf):
        lines.extend(_projections.planner_ledger_lines(run, leaf, dispatch_round or run["round"]))
    refreshed = _store.planning_inputs(run, leaf, dispatch_round).view_ref
    view = refreshed or (None if _store.is_candidate_reviewer(run, leaf) else ctx.get("repo_view"))
    if not projection.strip_repo_view and view and not _workspace.workspace_authorized(run["config"], leaf) and any(
        route.get("path") == path and (
            route.get("requested_mode") == "repo-ro" or route.get("repo_view_mode") == "repo-ro"
            or (refreshed and route.get("mode") == "task-mcp")
        )
        for route in run["admission"]["routes"]
    ):
        lines.extend(["", f"Frozen repository: repo/ at {view['commit']} (view {view['sha256']})"])
    if recalled := ctx.get("recalled_lessons"):
        route = _selected_route(run, path)
        if advice := lessons.text_for_backend(recalled, route["tool"] if route else None):
            lines.extend(["", advice])
    lines.extend(
        _projected_tail_context_lines(
            run,
            leaf,
            dispatch_round=dispatch_round,
            attempt_run_id=attempt_run_id,
            live_dispatch=live_dispatch,
        )
    )
    lines.extend(_operator_evidence_lines(run, path))
    return lines


def shared_task_prefix(
    run: dict,
    path: str,
    *,
    dispatch_round: int | None = None,
    attempt_run_id: str | None = None,
    live_dispatch: bool = False,
) -> bytes:
    if run.get("render_policy") != workflow_definitions.RENDER_POLICY_V3:
        return b""
    context = _context_lines(
        run, path, dispatch_round=dispatch_round, attempt_run_id=attempt_run_id, live_dispatch=live_dispatch,
    )
    return ("\n".join([f"Project: {run['project']}", *context]) + "\n\n").encode("utf-8")


def _opening_task(
    run: dict,
    leaf: dict,
    dispatch_round: int,
    *,
    attempt_run_id: str | None = None,
    live_dispatch: bool = False,
) -> LeafTask:
    if not live_dispatch and _store.is_optimization_loop(run):
        run = {**run, **_round_snapshot(run, dispatch_round)}
    budget = run["config"]["budget"] if live_dispatch else _agent_receipts._effective_budget_for_leaf(run, leaf)
    header = _agent_receipts.task_header(
        run, leaf, dispatch_round, max_rounds=int(budget["max_rounds"]),
    )
    shared = shared_task_prefix(
        run, leaf["path"], dispatch_round=dispatch_round, attempt_run_id=attempt_run_id, live_dispatch=live_dispatch,
    )
    if not shared:
        header.extend(
            _context_lines(
                run, leaf["path"], dispatch_round=dispatch_round, attempt_run_id=attempt_run_id, live_dispatch=live_dispatch,
            )
        )
    return LeafTask(shared + _task_bytes(header), len(shared) or None, compact_sources=bool((run.get("admission") or {}).get("ledger_window")))


def _task_bytes(lines: list[str]) -> bytes:
    return ("\n".join(lines) + "\n").encode("utf-8")


def _benchmark_diagnostic_context(run, path, receipts):
    rule = run["config"].get("loop", {})
    if "benchmark" not in rule or path not in (benchmark.DESIGN, benchmark.REVIEW):
        return {}
    required = (benchmark.JOB, benchmark.DESIGN) if path == benchmark.REVIEW else (benchmark.JOB,)
    if any(key not in receipts or receipts[key].dispatch_round != run["round"] for key in required):
        raise LeafAdmissionRejectionError(path, "benchmark context requires original receipts from the current round")
    observed = _agent_receipts.benchmark_response(receipts[benchmark.JOB])
    diagnostic = observed["trial"]["parameters"]["mode"] == "diagnostic"
    grant = rule["benchmark"]
    context = {}
    if diagnostic:
        context = {"diagnostic_stdout_sha256": observed["receipt"], "candidates_sha256": benchmark.candidates_sha256(grant)}
    if path == benchmark.REVIEW:
        original = receipts[benchmark.DESIGN]
        try:
            design = _agent_receipts.benchmark_response(original)
        except ValueError as error:
            raise LeafAdmissionRejectionError(path, f"invalid design artifacts.response: {error}") from error
        key_error = None if diagnostic else benchmark.trial_key_error(original.task, benchmark.DESIGN, design)
        if problem := key_error or benchmark.design_error(design, grant["candidates"]):
            raise LeafAdmissionRejectionError(path, problem)
        if diagnostic and "ceiling_reached" in design:
            _, context["diagnostic_card_verification"] = benchmark.diagnostic_card_verification(
                rule, run["current_best"], observed, design["ceiling_reached"],
            )
    return context


def _benchmark_context(run, diagnostic):
    rule = run["config"]["loop"]
    recent = run.get("loop_feedback")
    previous = [entry["loop_feedback"] for entry in run["round_history"]
                if entry.get("loop_feedback", {}).get("falsified_constraints") and entry["round"] != recent["round"]]
    return json.dumps({
        "candidates": rule["benchmark"]["candidates"], "metric": rule["metric"], "target": rule["target"],
        "scoring": "Mean of candidate values (second column of paired_samples). Empty metrics for unscored trials. "
                   "Compare the mean of the first column to the seed: "
                   "abs(paired_baseline_mean - reference_baseline) <= baseline_relative_tolerance * reference_baseline.",
        "comparison": rule["comparison"], "current_best": run.get("current_best"),
        "recent_trial": recent, "previous_falsifications": previous[-2:], **diagnostic,
    }, separators=(",", ":"))


_WORKSPACE_ENV_HEADING = "Workspace Execution Environment:"


def _sample_campaign_time(run: dict, ctx: ExecContext, leaf: dict, policy: dict, window_started: float | None) -> None:
    if not _store.is_optimization_loop(run) or leaf["path"] != "root/execute":
        return
    remaining = _remaining_wall_seconds(run, ctx, window_started)
    _, hard, _ = compute_leaf_timeouts({k: v["value"] for k, v in policy.items()}, remaining)
    node = run["node_states"][leaf["path"]]
    if (grant := node.get("timeout_grant")) and grant["round"] == run["round"]:
        hard = max(0.0, min(hard, grant["deadline"] - measure_tick(ctx.clock), grant["deadline_epoch"] - current_epoch(ctx.clock)))
    reserve = min(120.0, hard * 0.1)
    node["campaign_time"] = {
        "remaining_wall_seconds": round(remaining, 3), "effective_leaf_seconds": round(hard - reserve, 3),
        "capture_teardown_reserve_seconds": round(reserve, 3),
    }


def _workspace_env_prefix_lines(run: dict[str, Any], leaf: dict[str, Any], dispatch_round: int) -> list[str]:
    if not _workspace.workspace_authorized(run["config"], leaf):
        return []
    ws = run["config"]["workspace_dir"]
    base_head = run["initial_context"].get("workspace_baseline_head")
    budget = run["config"].get("budget") or {}
    resolved = (run.get("admission", {}).get("resolved_timeouts") or {}).get(leaf["path"]) or {}
    leaf_cap = (resolved.get("leaf_timeout_seconds") or {}).get("value")
    idle_cap = (resolved.get("inactivity_timeout_seconds") or {}).get("value")
    max_rounds = budget.get("max_rounds")
    parts = [f"round={dispatch_round}/{max_rounds}" if max_rounds else f"round={dispatch_round}"]
    if leaf_cap:
        parts.append(f"leaf_timeout_seconds={leaf_cap}")
    if idle_cap:
        parts.append(f"inactivity_timeout_seconds={idle_cap}")
    experiment = []
    if _store.is_optimization_loop(run):
        head, _ = _store.incumbent_at(run, dispatch_round)
        experiment = [
            f"- Working incumbent HEAD: {head}",
            "- Optionally put up to two brief planner leads in the JSON response array advisory_observations.",
        ]
        node = _round_node_states(run, dispatch_round).get(leaf["path"], {})
        if sample := node.get("campaign_time"):
            parts.extend(f"{key}={sample[key]}" for key in sorted(sample))
    return [
        "",
        _WORKSPACE_ENV_HEADING,
        f"- Workspace Directory: {ws}",
        f"- Baseline Git HEAD: {base_head or '(not a git repository)'}",
        f"- Execution Budget: {', '.join(parts)}",
        *experiment,
    ]


def _workspace_retry_context_line(run: dict[str, Any], leaf: dict[str, Any]) -> str | None:
    node = (run.get("node_states") or {}).get(leaf["path"])
    retry_ctx = node.get("retry_context") if isinstance(node, dict) else None
    if not isinstance(retry_ctx, dict) or retry_ctx.get("round") != run.get("round"):
        return None
    prev_id = str(retry_ctx.get("previous_run_id") or "unknown")
    reason = str(retry_ctx.get("reason") or "failed").replace("\n", " ").strip()[:200]
    prev_head = retry_ctx.get("previous_start_head") or "(unborn)"
    curr_head = retry_ctx.get("current_head") or "(unborn)"
    changed = " [HEAD CHANGED since failed attempt started]" if retry_ctx.get("head_changed") else ""
    return (
        f"- Retry Context: resuming round {run['round']} after failed attempt {prev_id} "
        f"({reason}; previous_start_head={prev_head}, current_head={curr_head}{changed}); "
        "inspect git status, git diff, and existing workspace WIP before editing to preserve valid progress."
    )


def _workspace_task_lines(run: dict[str, Any], leaf: dict[str, Any], round_evidence_dir: Path | None) -> list[str]:
    ws_lines = _workspace_env_prefix_lines(run, leaf, run["round"])
    if not ws_lines:
        return []
    if round_evidence_dir is not None:
        ws_lines.append(
            f"- Round Evidence Drop Directory (write consolidated verification, job, parity, benchmark, test, and "
            f"memory receipts here without dirtying git; keep temporary helper scripts in scratch and raw multi-MB "
            f"profiler traces in external storage — host capture prioritizes small receipts up to "
            f"{_workspace.MAX_EVIDENCE_FILES} files / 8 MiB): {round_evidence_dir}"
        )
    if retry_line := _workspace_retry_context_line(run, leaf):
        ws_lines.append(retry_line)
    return ws_lines


def _benchmark_feedback_lines(run: dict[str, Any], diagnostic: dict | None, *, response_contract: bool) -> list[str]:
    lines = ["", _FEEDBACK_HEADING, _benchmark_context(run, diagnostic or {})]
    if response_contract:
        lines.append(
            'Set artifacts.response to a JSON-encoded string containing one object with exactly the fields below. '
            'This benchmark contract overrides generic Skill card fields. Omit prose, fences and wrappers. '
            r'A trial design result looks like {"artifacts":{"response":"{\"candidate\":\"<64-hex-sha256>\"}"}}. '
            'Select the granted successor '
            'for the next Job. The review object is {"candidate":"<same successor>","metrics":{...}}. '
            'Score the Job that just ran under the configured metric. Use {} for unscored trials. '
            'In diagnostic mode use those same objects to continue. To report a ceiling, design supplies '
            '{"ceiling_reached":<decision card>} and review supplies {"metrics":{...},"verdict":"ceiling-reached",'
            '"ceiling_sha256":"<card digest>","evidence":"<raw stream digest>"}. Both may also include the same '
            'candidate as a fallback successor. The card contains current_best (copy the incumbent), '
            'physical_bottleneck (observed_bound, unit, model, evidence), and a nonempty relaxations array '
            '(constraint, proposed_change, expected_headroom, unit, assumptions, source per entry). '
            'The reviewer sets the outer decision to "approve" when the measurement, comparison and successor '
            'selection (or verified ceiling) are valid, including seed, OOM and regression rounds. '
            'Use "request-changes" for an invalid measurement, mismatched metric or invalid successor.'
        )
    if diagnostic:
        lines.append("Use diagnostic_stdout_sha256 (the host-verified SHA-256 of raw diagnostic stdout) for physical_bottleneck.evidence. "
                     "job_output_sha256 identifies the whole Job result. candidates_sha256 identifies the frozen sorted candidate list.")
    if diagnostic and "diagnostic_card_verification" in diagnostic:
        lines.append("Read diagnostic_card_verification as a read-only check. The host computed and verified these "
                     "cryptographic digests over the frozen grant, diagnostic "
                     "stdout stream, and designer's exact proposed card. Independently verify the physical assumptions, "
                     "bound value vs target, incumbent, candidate coverage, and falsified constraints. To certify the "
                     "ceiling, require a null card_validation_error and an independently warranted bound. Then set "
                     "decision='approve' and echo proposed_ceiling_sha256 as ceiling_sha256 and diagnostic_stdout_sha256 "
                     "as evidence. To approve only a valid measurement and confirmed fallback successor, set "
                     "decision='approve' with just candidate and metrics. Otherwise set decision='request-changes'. "
                     "A verified digest alone confers zero approval.")
    return lines


def build_leaf_task(
    run: dict[str, Any],
    leaf: dict[str, Any],
    *,
    upstream: list[str] | None = None,
    diagnostic: dict | None = None,
    round_evidence_dir: Path | None = None,
) -> LeafTask:
    projection = _projections.effective_run_projection(run, leaf)
    opening = _opening_task(run, leaf, run["round"], live_dispatch=True)
    if projection.mode == _projections.PROJECTION_BLIND_PROBLEM_BRIEF:
        if "benchmark" in (run.get("config", {}).get("loop") or {}):
            raise ValueError(f"Projection mode 'blind_problem_brief' is incompatible with benchmark loop leaf {leaf['path']}")
        return opening
    lines = list(upstream or ())
    lines.extend(_workspace_task_lines(run, leaf, round_evidence_dir))
    if projection.mode == _projections.PROJECTION_REVIEWER_FACTUAL:
        lines.extend(_projections.render_factual_tail_lines(run, leaf))
        return LeafTask(opening.content + _task_bytes(lines), opening.shared_size, compact_sources=opening.compact_sources) if lines else opening
    advisories: list[dict[str, Any]] = list(run.get("advisory_blocker_handoffs") or ())
    if projection.strip_upstream_narrative:
        advisories = [item for item in advisories if _projections.advisory_visible_for_reviewer(item, run=run)]
    lines.extend(_render_advisory_blocker_lines(advisories))
    notes = _projections.dispatch_notes(run, leaf)
    receipt_backed = "benchmark" in run.get("config", {}).get("loop", {})
    response_contract = receipt_backed and leaf["path"] in (benchmark.DESIGN, benchmark.REVIEW)
    if receipt_backed:
        lines.extend(_benchmark_feedback_lines(run, diagnostic, response_contract=response_contract))
        notes = [note for note in notes if note["source"] != "loop-feedback"][-1:]
    if notes:
        lines.extend(["", _FEEDBACK_HEADING])
        if guard := _reviewer_feedback_guard(leaf, notes, run["round"], receipt_backed, run=run):
            lines.append(guard)
        lines.extend(f"- [round {note['round']} / {note['source']}] {note['note']}" for note in notes)
    if response_contract:
        lines.append(benchmark.trial_response_contract(leaf["path"]).decode())
    return LeafTask(opening.content + _task_bytes(lines), opening.shared_size, compact_sources=opening.compact_sources) if lines else opening


_reviewer_feedback_guard = _projections.reviewer_feedback_guard


def _without_lessons(run):
    return {**run, "initial_context": {**run["initial_context"], "recalled_lessons": None}}


def _dispatched_opening(
    task,
    run,
    leaf,
    dispatch_round,
    *,
    attempt_run_id: str | None = None,
):
    opening = _opening_task(run, leaf, dispatch_round, attempt_run_id=attempt_run_id)
    if run["initial_context"].get("recalled_lessons") and not task.startswith(opening.content):
        # Optional advice can be omitted when the original upstream receipts fill the prompt.
        return _opening_task(_without_lessons(run), leaf, dispatch_round, attempt_run_id=attempt_run_id)
    return opening


@dataclass(frozen=True, slots=True)
class OpeningAttempt:
    """Identifies a dispatched round and optional attempt run_id for host-projected opening verification."""

    dispatch_round: int
    attempt_run_id: str | None = None


def _unpack_opening_attempt(attempt: int | OpeningAttempt) -> tuple[int, str | None]:
    if isinstance(attempt, OpeningAttempt):
        return attempt.dispatch_round, attempt.attempt_run_id
    return attempt, None


def verify_opening_rendering(
    task: bytes,
    run: dict,
    leaf: dict,
    attempt: int | OpeningAttempt,
    request: dict,
) -> None:
    """Check the frozen task and its sealed layout against the original opening."""
    if not _agent_receipts.uses_scoped_rendering(run):
        return
    # The receipt reader has already bound the header at the sealed byte offset.
    # Rebuild the opening when corroborating operator evidence, an owner reservation, or an active leaf projection.
    has_projection = _projections.has_projection_policy(run)
    leaf_projection = _projections.effective_run_projection(run, leaf) if has_projection else None
    needs_projection_opening = leaf_projection is not None and (
        leaf_projection.mode in (
            _projections.PROJECTION_REVIEWER_FACTUAL,
            _projections.PROJECTION_BLIND_PROBLEM_BRIEF,
        )
        or _projections.has_attachment_exclusions(run, leaf_projection)
    )
    if (
        not run["initial_context"].get("evidence_files")
        and not _store.spilled_evidence(run["initial_context"])
        and "owner_clock" not in run
        and not needs_projection_opening
        and not _store.is_round_planner(run, leaf)
    ):
        return
    dispatch_round, attempt_run_id = _unpack_opening_attempt(attempt)
    opening = _dispatched_opening(task, run, leaf, dispatch_round, attempt_run_id=attempt_run_id)
    if leaf_projection is not None and leaf_projection.mode == _projections.PROJECTION_BLIND_PROBLEM_BRIEF:
        if request.get("shared_task_bytes") != opening.shared_size or task != opening.content:
            raise ValueError(f"Leaf {leaf['path']} blind frozen task differs from its host-projected opening brief")
        return
    if request.get("shared_task_bytes") != opening.shared_size or (
        task != opening.content and not task.startswith(opening.content + b"\n")
    ):
        raise ValueError(f"Leaf {leaf['path']} frozen task differs from its opening header or operator evidence")


def verify_leaf_task_prefix(
    task: bytes,
    run: dict[str, Any],
    leaf: dict[str, Any],
    attempt: int | OpeningAttempt,
    upstream: list[str],
) -> None:
    """Check the generated bytes at their original position, leaving round notes opaque."""
    dispatch_round, attempt_run_id = _unpack_opening_attempt(attempt)
    expected_opening = _dispatched_opening(task, run, leaf, dispatch_round, attempt_run_id=attempt_run_id).content
    projection = _projections.effective_run_projection(run, leaf)
    if projection.mode == _projections.PROJECTION_BLIND_PROBLEM_BRIEF:
        if upstream or task != expected_opening:
            raise ValueError(f"Leaf {leaf['path']} blind frozen task differs from its host-projected opening brief")
        return
    expected = expected_opening + (_task_bytes(upstream) if upstream else b"")
    ws_lines = _workspace_env_prefix_lines(run, leaf, dispatch_round)
    if ws_lines:
        expected += _task_bytes(ws_lines)
    if not task.startswith(expected):
        raise ValueError(f"Leaf {leaf['path']} frozen task differs from its generated parameters or upstream evidence")
    tail = task[len(expected):]
    if ws_lines and tail.startswith(b"- Round Evidence Drop Directory ("):
        _, _, tail = tail.partition(b"\n")
    if ws_lines and tail.startswith(b"- Retry Context: "):
        _, _, tail = tail.partition(b"\n")
    if tail and not tail.startswith((_task_bytes(["", _ADVISORY_HEADING]), _task_bytes(["", _FEEDBACK_HEADING]))):
        raise ValueError(f"Leaf {leaf['path']} frozen task differs from its generated parameters or upstream evidence")
    if projection.mode == _projections.PROJECTION_REVIEWER_FACTUAL and _projections.has_projection_policy(run):
        _verify_factual_task_tail(tail, run, leaf, attempt_run_id)


def _verify_factual_task_tail(
    tail: bytes,
    run: dict[str, Any],
    leaf: dict[str, Any],
    attempt_run_id: str | None,
) -> None:
    tails_by_attempt = run.get("dispatched_factual_tails_by_attempt")
    if "dispatched_factual_tails_by_attempt" in run and not isinstance(tails_by_attempt, dict):
        raise ValueError(f"Leaf {leaf['path']} has corrupted dispatched_factual_tails_by_attempt map")
    if isinstance(attempt_run_id, str) and attempt_run_id:
        if not isinstance(tails_by_attempt, dict) or attempt_run_id not in tails_by_attempt:
            raise ValueError(f"Leaf {leaf['path']} missing frozen factual tail digest for attempt {attempt_run_id}")
        expected_sha = tails_by_attempt[attempt_run_id]
        if not isinstance(expected_sha, str) or hashlib.sha256(tail).hexdigest() != expected_sha:
            raise ValueError(f"Leaf {leaf['path']} frozen factual task tail differs from permitted feedback/advisories")
        return
    if tail != _projections.render_factual_tail_bytes(run, leaf):
        raise ValueError(f"Leaf {leaf['path']} frozen factual task tail differs from permitted feedback/advisories")


def _is_advisory_candidate_dict(item: object) -> bool:
    return isinstance(item, dict) and _REQUIRED_ADVISORY_KEYS.issubset(item)


def _advisory_candidates_from_parsed(parsed: Any, fence_tag: str) -> list[dict[str, Any]]:
    if isinstance(parsed, list):
        if fence_tag != "json":
            return [item for item in parsed if isinstance(item, dict)]
        if parsed and all(_is_advisory_candidate_dict(item) for item in parsed):
            return parsed
        return []
    if isinstance(parsed, dict):
        nested = parsed.get("advisory_blocker_handoffs")
        if not isinstance(nested, list):
            nested = parsed.get("blocker_handoffs")
        if isinstance(nested, list):
            return [item for item in nested if isinstance(item, dict)]
    return []


def _iter_advisory_fence_blocks(text: str) -> Iterator[tuple[str, str]]:
    pos = 0
    while True:
        opened = _ADVISORY_OPEN_RE.search(text, pos)
        if opened is None or not text.startswith("\n", opened.end()):
            return
        body_start = opened.end() + 1
        closed = _ADVISORY_CLOSE_RE.search(text, body_start)
        if closed is None:
            return
        yield opened.group(1), text[body_start:closed.start()]
        pos = closed.end()


def _extract_advisory_candidates_from_text(text: str | None) -> list[dict[str, Any]]:
    if not isinstance(text, str) or not text.strip():
        return []
    candidates: list[dict[str, Any]] = []
    for raw_tag, raw_body in _iter_advisory_fence_blocks(text):
        fence_tag = raw_tag.lower()
        raw_block = raw_body.strip()
        try:
            if not raw_block or len(raw_block.encode("utf-8")) > _MAX_ADVISORY_BLOCK_BYTES:
                continue
            parsed = parse_json(raw_block, "Advisory blocker handoffs", finite=True, bounded=True)
        except (ValueError, RecursionError):
            continue
        candidates.extend(_advisory_candidates_from_parsed(parsed, fence_tag))
    return candidates


def _has_ascii_control(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _extract_ref_str_field(raw_ref: dict[str, Any], primary: str, alias: str) -> str | None:
    has_primary, has_alias = primary in raw_ref, alias in raw_ref
    if not has_primary and not has_alias:
        return None
    if has_primary and has_alias and raw_ref[primary] != raw_ref[alias]:
        return None
    val = raw_ref[primary] if has_primary else raw_ref[alias]
    if not isinstance(val, str) or _has_ascii_control(val):
        return None
    cleaned = val.strip()
    if not cleaned or len(cleaned) > _MAX_EVIDENCE_REF_PART_CHARS:
        return None
    return cleaned


def _extract_ref_round_field(raw_ref: dict[str, Any]) -> str | None:
    if "round" not in raw_ref:
        return None
    val = raw_ref["round"]
    if type(val) is int:
        return str(val) if 1 <= val <= 10_000 else None
    if isinstance(val, str) and not _has_ascii_control(val):
        cleaned = val.strip()
        if cleaned and len(cleaned) <= 32 and cleaned.isascii() and cleaned.isdigit():
            parsed = int(cleaned)
            if 1 <= parsed <= 10_000:
                return str(parsed)
    return None


def _normalize_evidence_ref(raw_ref: object) -> str | None:
    if isinstance(raw_ref, str):
        if _has_ascii_control(raw_ref):
            return None
        cleaned = raw_ref.strip()
        return cleaned if cleaned and len(cleaned) <= _MAX_EVIDENCE_REF_CHARS else None
    if not isinstance(raw_ref, dict) or not raw_ref or not (raw_ref.keys() <= _EVIDENCE_REF_KEYS):
        return None
    producer = _extract_ref_str_field(raw_ref, "producer_leaf", "leaf")
    run_ref = _extract_ref_str_field(raw_ref, "run", "run_id")
    round_ref = _extract_ref_round_field(raw_ref)
    local_id = _extract_ref_str_field(raw_ref, "local_id", "id")
    if producer is None or run_ref is None or round_ref is None or local_id is None:
        return None
    canonical = f"{producer}@{run_ref}/{round_ref}:{local_id}"
    return canonical if len(canonical) <= _MAX_EVIDENCE_REF_CHARS else None


def _normalize_extracted_advisory_items(
    raw_items: list[dict[str, Any]],
    producer_leaf: str,
    attempt: int,
    round_num: int,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in raw_items:
        if len(result) >= _MAX_ADVISORY_ITEMS_PER_LEAF:
            break
        blocker = raw.get("blocker")
        direction = raw.get("suggested_direction")
        needed = raw.get("needed_result")
        if (
            not isinstance(blocker, str) or not blocker.strip() or "\x00" in blocker
            or not isinstance(direction, str) or not direction.strip() or "\x00" in direction
            or (needed is not None and (not isinstance(needed, str) or "\x00" in needed))
        ):
            continue
        evidence_ref = _normalize_evidence_ref(raw.get("evidence_ref"))
        if evidence_ref is None:
            continue
        item = _store.build_advisory_blocker_item(
            producer_leaf=producer_leaf,
            attempt=attempt,
            round_num=round_num,
            payload={**raw, "evidence_ref": evidence_ref},
            source="current_round",
        )
        if item is not None and item["id"] not in seen:
            seen.add(item["id"])
            result.append(item)
    return result


def extract_advisory_blockers_for_leaf(
    state: State,
    run: dict[str, Any],
    leaf: dict[str, Any],
    nstate: dict[str, Any],
) -> list[dict[str, Any]]:
    """Safely project optional read-only advisory blocker handoffs from a completed leaf result."""
    raw_items: list[dict[str, Any]] = []
    if nstate.get("used_custom_runner") is True:
        raw_items.extend(_extract_advisory_candidates_from_text(nstate.get("response_excerpt")))
    else:
        try:
            document = _original_upstream_document(state, run, leaf, nstate, leaf["path"])
        except (OSError, ValueError):
            return []
        direct = document.get("advisory_blocker_handoffs") or document.get("blocker_handoffs")
        if isinstance(direct, list):
            raw_items.extend(item for item in direct if isinstance(item, dict))
        raw_items.extend(_extract_advisory_candidates_from_text(_agent_receipts.response_text(document)))
    if not raw_items:
        return []
    attempt = max(1, int(nstate.get("attempts") or 1))
    return _normalize_extracted_advisory_items(raw_items, leaf["path"], attempt, int(run["round"]))


def _codex_config_path(routing: dict[str, Any]) -> str | None:
    return routing.get("backend_configs", {}).get("codex") or routing.get("codex_config")


def _apply_leaf_routing_override(
    backend: str | None,
    model: str | None,
    effort: str | None,
    role: str,
    override: dict[str, Any],
) -> tuple[str | None, str | None, str | None]:
    eff_backend = override.get("backend", backend)
    switched_backend = "backend" in override and eff_backend != backend
    if "model" in override:
        eff_model: str | None = override["model"]
    elif switched_backend:
        eff_model = None
    else:
        eff_model = model
    if "effort" in override:
        eff_effort: str | None = override["effort"]
    elif switched_backend:
        eff_effort = (
            profiles.antigravity_default_review_effort(eff_model)
            if eff_backend == "antigravity-cli" and role in ("reviewer", "supervisor")
            else None
        )
    elif "model" in override and eff_backend == "antigravity-cli" and eff_model != model:
        eff_effort = profiles.antigravity_fixed_effort(eff_model) or effort
    else:
        eff_effort = effort
    return eff_backend, eff_model, eff_effort


def routing_for_leaf(routing: dict[str, Any], role: str, *, leaf_path: str | None = None) -> dict[str, Any]:
    if role == "reviewer":
        backend = routing["review_backend"] or routing["backend"]
        same_backend = backend == routing["backend"]
        model = routing["review_model"] or (routing["model"] if same_backend else None)
        inherited_effort = routing["effort"] if same_backend else None
        effort = routing["review_effort"] or (
            profiles.antigravity_default_review_effort(model) if backend == "antigravity-cli" else inherited_effort
        )
    else:
        backend = routing["backend"]
        model = routing["model"]
        effort = routing["effort"]
        if effort is None and role == "supervisor" and backend == "antigravity-cli":
            effort = profiles.antigravity_default_review_effort(model)
    override = routing.get("node_overrides", {}).get(leaf_path, {}) if leaf_path is not None else {}
    eff_backend, eff_model, eff_effort = _apply_leaf_routing_override(backend, model, effort, role, override)
    explicit_node_switch = "model" in override or ("backend" in override and eff_backend != backend)
    explicit_review_switch = role == "reviewer" and (
        routing["review_model"] is not None
        or (routing["review_backend"] is not None and routing["review_backend"] != routing["backend"])
    )
    allow_switch = bool(routing["allow_provider_switch"] or explicit_node_switch or explicit_review_switch)
    backend_reason = routing["backend_reason"]
    if backend_reason is None and allow_switch:
        if explicit_node_switch:
            backend_reason = f"explicit routing.node_overrides[{leaf_path!r}]"
        elif explicit_review_switch:
            backend_reason = "explicit routing.review_backend/review_model"
    codex_cfg = _codex_config_path(routing)
    return {
        "backend": eff_backend,
        "model": eff_model,
        "effort": eff_effort,
        "use_project_bindings": routing["use_project_bindings"],
        "codex_config": Path(codex_cfg).expanduser() if codex_cfg else None,
        "allow_provider_switch": allow_switch,
        "backend_reason": backend_reason,
    }


def _check_compiled_prompt_capacity(
    run: dict[str, Any],
    composition: dict[str, Any],
    path: str,
    task_limit: tuple[LeafTask, int],
    *,
    run_dir: Path | None = None,
) -> None:
    task, limit = task_limit
    if (run.get("admission") or {}).get("packet_diff_delivery", {}).get(path, {}).get("route") == "inline":
        limit = min(limit, _effective_compiled_limit(run, path, run_dir=run_dir))
    request, _ = workflow_definitions.compile_input(
        composition,
        path,
        task.content,
        limit,
        shared_task_bytes=task.shared_size, compact_sources=task.compact_sources,
        inlined_evidence=_agent_receipts.inlined_packet_diff(run, path),
    )
    tool = _effective_leaf_tool(run, path, run_dir=run_dir)
    if tool is not None:
        adapter = agent_backends.for_binding({"tool": tool})
        try:
            adapter.check_prompt_size(effective_leaf_mode(run["config"], path, run=run), request["prompt_bytes"])
        except ValueError as error:
            raise workflow_definitions.PromptCapacityError(str(error)) from error


def check_initial_prompt_capacity(
    run: dict[str, Any], composition: dict[str, Any], budgets: dict[str, dict[str, int]],
) -> None:
    """Check the frozen task against each read-only leaf's initial prompt limit."""
    limit = run["config"]["budget"]["max_prompt_bytes"]
    for leaf in run["leaves"]:
        budget = budgets.get(leaf["path"])
        if budget is None or budget["base_headroom_bytes"] >= 0:
            continue
        try:
            _check_compiled_prompt_capacity(run, composition, leaf["path"], (build_leaf_task(run, leaf), limit))
        except workflow_definitions.PromptCapacityError as error:
            raise ValueError(
                f"Autopilot leaf {leaf['path']}: {error} (base_headroom_bytes={budget['base_headroom_bytes']})"
            ) from error


def validate_codex_routing(config: dict[str, Any], routes: list[dict[str, Any]]) -> None:
    path = _codex_config_path(config["routing"])
    codex_modes = dict.fromkeys(row["mode"] for row in routes if row["tool"] == "codex")
    for mode in codex_modes:
        routing = agent_backends.for_binding({"tool": "codex"}, {"codex": {"config": path}}).inference_routing(mode)
        if routing and routing.get("provider_table_missing"):
            raise ValueError("Selected Codex custom provider requires a model_providers table in --codex-config")
        if routing and routing.get("ambient_custom_provider_ignored"):
            ambient_path = "$CODEX_HOME/config.toml" if os.environ.get("CODEX_HOME", "").strip() else "~/.codex/config.toml"
            raise ValueError(
                f"Restricted Codex leaves ignore the ambient custom provider configured in {ambient_path}. "
                f"{_CODEX_CONFIG_REMEDIATION}"
            )


def _timeout_outcome_details(
    result_doc: dict[str, Any],
    *,
    inactivity_timeout: int | None = None,
    explicit_timeout: int | None = None,
    has_leaf_timeout_cap: bool = False,
) -> tuple[str, str]:
    raw_reason = result_doc.get("timeout_reason")
    reason = str(raw_reason).strip() if isinstance(raw_reason, str) and raw_reason.strip() else None
    raw_error = result_doc.get("error")
    err_text = str(raw_error).strip() if isinstance(raw_error, str) and raw_error.strip() else None
    if reason == "inactivity":
        suffix = f" after {inactivity_timeout}s without output" if inactivity_timeout is not None else ""
        return "inactivity", err_text or f"inactivity timeout{suffix}"
    if reason is not None:
        return reason, err_text or f"timed_out ({reason})"
    if has_leaf_timeout_cap:
        suffix = f" after {explicit_timeout}s" if explicit_timeout is not None else ""
        return "leaf_timeout", err_text or f"leaf timeout{suffix}"
    return "wall_timeout", err_text or "wall_seconds budget timeout"


def _typed_failure_fields(doc: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    kind = doc.get("failure_kind")
    if kind != PROVIDER_QUOTA_EXHAUSTED and kind not in _agent_receipts.HOST_VALIDATION_FAILURE_KINDS:
        return None, None
    raw_diag = doc.get("failure_diagnostic")
    return str(kind), dict(raw_diag) if isinstance(raw_diag, dict) else None


def _trial_review_validator(
    expected_candidate: str | None,
    expected_comparator: str | None,
) -> Callable[[dict[str, Any], dict[str, Any]], dict[str, Any] | None]:
    def _validate(_document: dict[str, Any], result_document: dict[str, Any]) -> dict[str, Any] | None:
        try:
            _agent_receipts.validate_trial_review_document(
                result_document,
                expected_candidate=expected_candidate,
                expected_comparator=expected_comparator,
            )
        except _agent_receipts.InvalidTrialFeedbackError as error:
            return {
                "failure_kind": _agent_receipts.INVALID_TRIAL_FEEDBACK,
                "error": str(error),
                "diagnostic": error.diagnostic(),
            }
        return None

    return _validate


def outcome_from_custom_runner(
    result_doc: dict[str, Any],
    role: str,
    *,
    inactivity_timeout: int | None = None,
    explicit_timeout: int | None = None,
    has_leaf_timeout_cap: bool = False,
) -> LeafOutcome:
    status = str(result_doc.get("status", "failed"))
    if status == "timed_out":
        timeout_reason, err = _timeout_outcome_details(
            result_doc,
            inactivity_timeout=inactivity_timeout,
            explicit_timeout=explicit_timeout,
            has_leaf_timeout_cap=has_leaf_timeout_cap,
        )
        return LeafOutcome(
            status="timed_out",
            summary=err,
            verdict=None,
            output_sha256=None,
            response_excerpt=None,
            error=err,
            timeout_reason=timeout_reason,
        )
    if status != "succeeded":
        err = str(result_doc.get("error") or status)
        failure_kind, failure_diag = _typed_failure_fields(result_doc) if status == "failed" else (None, None)
        return LeafOutcome(
            status=status,
            summary=err,
            verdict=None,
            output_sha256=None,
            response_excerpt=None,
            error=err,
            failure_kind=failure_kind,
            failure_diagnostic=failure_diag,
        )
    payload = result_doc.get("result")
    summary, verdict, excerpt = _agent_receipts.extract_structured_fields(payload, role)
    if not summary and isinstance(result_doc.get("summary"), str) and result_doc["summary"].strip():
        summary = result_doc["summary"].strip()[:MAX_SUMMARY_CHARS]
    if verdict in (None, "unknown"):
        direct_v = _agent_receipts.classify_verdict_token(result_doc.get("verdict") or result_doc.get("decision"))
        if direct_v is not None:
            verdict = direct_v
    sha = str(result_doc.get("result_sha256") or canonical_sha256({"summary": summary, "verdict": verdict}))
    return LeafOutcome(
        status="succeeded",
        summary=summary or "(completed)",
        verdict=verdict,
        output_sha256=sha,
        response_excerpt=excerpt,
    )


def _reconciliation_outcome(status: str, message: str) -> LeafOutcome:
    return LeafOutcome(
        status=status,
        summary=message,
        verdict=None,
        output_sha256=None,
        response_excerpt=None,
        needs_reconciliation=True,
        error=message,
    )


def _verified_result_document(observed: dict[str, Any], target: LeafVerificationTarget) -> dict[str, Any] | None:
    run_meta = observed.get("run") or {}
    result_obs = observed.get("result") or {}
    input_obs = observed.get("input") or {}
    prompt_obs = observed.get("prompt") or {}
    result_document = result_obs.get("document")
    if (
        not result_obs.get("available")
        or not isinstance(result_document, dict)
        or not input_obs.get("available")
        or not prompt_obs.get("available")
        or run_meta.get("input_digest") != target.expected_input_digest
        or result_obs.get("sha256") != run_meta.get("result_sha256")
        or not _agent_receipts.matches_policy(run_meta, target.policy)
    ):
        return None
    return result_document


def _extract_observed_elapsed_seconds(observed: dict[str, Any]) -> float | None:
    """Recover non-negative elapsed_seconds from verified stage_timing or native run timestamps."""
    timing = observed.get("stage_timing")
    if isinstance(timing, dict) and timing.get("available") is True:
        dur = timing.get("duration_seconds")
        if isinstance(dur, int | float) and not isinstance(dur, bool) and math.isfinite(float(dur)) and float(dur) >= 0:
            return round(float(dur), 4)
    run_meta = observed.get("run")
    if isinstance(run_meta, dict):
        started_raw = run_meta.get("started")
        finished_raw = run_meta.get("finished")
        if isinstance(started_raw, str) and isinstance(finished_raw, str):
            try:
                started_dt = datetime.fromisoformat(started_raw.replace("Z", "+00:00"))
                finished_dt = datetime.fromisoformat(finished_raw.replace("Z", "+00:00"))
                delta = (finished_dt - started_dt).total_seconds()
                if math.isfinite(delta) and delta >= 0:
                    return round(delta, 4)
            except ValueError:
                pass
    return None


def _verified_succeeded_outcome(observed: dict[str, Any], target: LeafVerificationTarget) -> LeafOutcome:
    result_document = _verified_result_document(observed, target)
    if result_document is None:
        msg = (
            f"Original agent run {target.agent_run_id} succeeded without verified structured result/input/policy receipt; "
            f"inspect via `ergora run graph leaf {target.project_id} {target.agent_run_id}`"
        )
        return _reconciliation_outcome("needs_reconciliation", msg)
    summary, verdict, excerpt = _agent_receipts.extract_structured_fields(result_document, target.role)
    return LeafOutcome(
        status="succeeded",
        summary=summary or "(completed)",
        verdict=verdict,
        output_sha256=str(observed["result"]["sha256"]),
        response_excerpt=excerpt,
        elapsed_seconds=_extract_observed_elapsed_seconds(observed),
    )


_TRANSPORT_DROP = re.compile(
    r"\b(?:SSE(?: stream)?[^\n]{0,64}?EOF|unexpected EOF|stream (?:disconnected|ended unexpectedly)|"
    r"connection (?:reset by peer|aborted|closed unexpectedly)|remote end closed connection)\b", re.I,
)


def transport_drop(message: str) -> bool:
    return bool(_TRANSPORT_DROP.search(message))


def _native_transport_drop(output: Path) -> bool:
    stderr = read_bounded_tail(output / "stderr.txt", 16384) or b""
    if transport_drop(stderr.decode(errors="replace")):
        return True
    events = iter_json_lines(read_bounded_tail(output / "stdout.txt", 16384) or b"")
    return any(transport_drop(str(e.get("error") or e.get("message") or e.get("result")))
               for e in events if (e.get("type") or e.get("event")) in ("error", "turn.failed", "result"))


def _verified_failed_outcome(
    observed: dict[str, Any], target: LeafVerificationTarget, *, state: State | None = None,
) -> LeafOutcome:
    run_meta = observed["run"]
    if run_meta.get("input_digest") != target.expected_input_digest or not _agent_receipts.matches_policy(run_meta, target.policy):
        return _reconciliation_outcome(
            "needs_reconciliation",
            f"Original agent run {target.agent_run_id} failure differs from its dispatched input or policy",
        )
    timing = observed.get("stage_timing") or {}
    try:
        _agent_receipts.verify_host_validation_receipt(state, observed, target.policy)
    except (OSError, ValueError) as error:
        return _reconciliation_outcome("needs_reconciliation", f"Original agent run {target.agent_run_id}: {error}")
    terminal = timing.get("terminal_error") if timing.get("state") == "available" and timing.get("available") else None
    summary = str(run_meta.get("error") or terminal or "failed")
    if run_meta.get("subtree_cleanup") == "unconfirmed":
        return _reconciliation_outcome("needs_reconciliation", "Native process cleanup unconfirmed")
    if (state and run_meta.get("returncode") and not run_meta.get("failure_kind")
            and _native_transport_drop(state.root / "runs" / target.agent_run_id)):
        summary = f"Stream disconnected. {summary}"
    routing = run_meta.get("inference_routing") or {}
    guidance = ""
    if routing.get("source") == "default-ignore-user-config" and (
        routing.get("ambient_custom_provider_ignored") or "workspace routing discovery failed" in summary
    ):
        guidance = f". {_CODEX_CONFIG_REMEDIATION}"
    summary = summary[:MAX_SUMMARY_CHARS - len(guidance)] + guidance
    failure_kind, failure_diag = _typed_failure_fields(run_meta)
    return LeafOutcome(
        status="failed",
        summary=summary,
        verdict=None,
        output_sha256=None,
        response_excerpt=None,
        error=summary,
        elapsed_seconds=_extract_observed_elapsed_seconds(observed),
        failure_kind=failure_kind,
        failure_diagnostic=failure_diag,
    )


def _inspected_timeout(run_meta: dict, target: LeafVerificationTarget) -> LeafOutcome:
    sources = run_meta.get("timeout_sources", {})
    has_cap = target.policy.has_leaf_timeout_cap if target.policy is not None else "leaf_timeout" in sources
    reason, message = _timeout_outcome_details(run_meta, inactivity_timeout=run_meta.get("inactivity_timeout"),
                                                has_leaf_timeout_cap=has_cap)
    if source := sources.get(reason):
        message = f"{message} ({source})"
    return LeafOutcome("timed_out", message, None, None, None, error=message, timeout_reason=reason)


def _verify_succeeded_with_mcp_reads(
    observed: dict[str, Any], target: LeafVerificationTarget, verified_mcp: dict[str, Any] | None,
) -> LeafOutcome:
    outcome = _verified_succeeded_outcome(observed, target)
    if outcome.status == "succeeded":
        ws_artifacts = ((observed.get("input") or {}).get("leaf_envelope") or {}).get("workspace_artifacts")
        require_repo_view = bool(target.policy and target.policy.require_repo_view)
        trial_review = bool(target.policy and target.policy.trial_review)
        if ws_artifacts or require_repo_view or trial_review:
            caps = ((observed.get("run") or {}).get("policy") or {}).get("capabilities") or {}
            repo_granted = (
                (caps.get("workspace_read") or {}).get("effective") == "repo-ro"
                or (caps.get("repo_view_read") or {}).get("effective") == "repo-ro"
            )
            try:
                validated_trial = (
                    _agent_receipts.validate_trial_review_document(
                        observed["result"]["document"],
                        expected_candidate=target.policy.expected_trial_candidate if target.policy else None,
                        expected_comparator=target.policy.expected_trial_comparator if target.policy else None,
                    )
                    if trial_review
                    else None
                )
                _agent_receipts.verify_workspace_artifact_reads(
                    verified_mcp,
                    ws_artifacts,
                    role=target.role,
                    verdict=outcome.verdict,
                    require_repo_view=require_repo_view,
                    repo_view_granted=repo_granted,
                    required_coverage=bool(target.policy and target.policy.required_coverage),
                    trial=validated_trial,
                )
            except ValueError as error:
                return _reconciliation_outcome("needs_reconciliation", str(error))
    return outcome


def inspect_verified_leaf_outcome(state: State, target: LeafVerificationTarget) -> LeafOutcome:
    """Inspect an original agent run against both input/result digests and admission policy."""
    verified_mcp: dict[str, Any] | None = None
    try:
        observed = agent_runs.inspect_run(state, target.project_id, target.agent_run_id)
        if target.policy and target.policy.mcp_identity and observed["run"]["status"] == "succeeded":
            verified_mcp = agent_runs.verify_task_mcp_receipt(state, target.project_id, target.agent_run_id,
                input_digest=target.expected_input_digest, **target.policy.mcp_identity)
    except (OSError, ValueError) as error:
        return _reconciliation_outcome(
            "needs_reconciliation",
            f"Original agent run {target.agent_run_id} could not be verified: {error}",
        )
    run_meta = observed.get("run") or {}
    status = str(run_meta.get("status", "unknown"))
    if status in ("preparing", "running", "unknown"):
        return _reconciliation_outcome(
            status,
            f"Original agent run {target.agent_run_id} is non-terminal (status={status}); "
            f"inspect via `ergora run graph leaf {target.project_id} {target.agent_run_id}`",
        )
    if status == "timed_out":
        return replace(_inspected_timeout(run_meta, target), elapsed_seconds=_extract_observed_elapsed_seconds(observed))
    if status == "failed":
        return _verified_failed_outcome(observed, target, state=state)
    if status != "succeeded":
        err = str(run_meta.get("error") or status)
        return LeafOutcome(status=status, summary=err, verdict=None, output_sha256=None, response_excerpt=None, error=err)
    return _verify_succeeded_with_mcp_reads(observed, target, verified_mcp)


def outcome_from_inspected_run(
    state: State,
    project_id: str,
    agent_run_id: str,
    expected_input_digest: str,
    role: str,
) -> LeafOutcome:
    """Backward-compatible wrapper around ``inspect_verified_leaf_outcome``."""
    return inspect_verified_leaf_outcome(
        state,
        LeafVerificationTarget(project_id, agent_run_id, expected_input_digest, role),
    )


def leaf_cap_is_binding(budget: dict[str, Any], remaining: float) -> bool:
    """Return True when an explicit per-leaf hard cap is at least as tight as remaining wall budget."""
    leaf_cap = budget.get("leaf_timeout_seconds")
    return leaf_cap is not None and float(leaf_cap) <= remaining


def compute_leaf_timeouts(budget: dict[str, Any], remaining: float) -> tuple[int | None, float, int]:
    """Return ``(explicit_timeout, hard_timeout_seconds, inactivity_timeout)`` for one leaf."""
    inactivity_timeout = int(budget.get("inactivity_timeout_seconds") or profiles.DEFAULT_INACTIVITY_TIMEOUT_SECONDS)
    leaf_cap = budget.get("leaf_timeout_seconds")
    if leaf_cap is None:
        return None, remaining, inactivity_timeout
    hard_cap = min(float(leaf_cap), remaining)
    explicit_timeout = min(int(leaf_cap), max(1, math.ceil(remaining)))
    return explicit_timeout, hard_cap, inactivity_timeout


def _merge_in_flight_entries(run: dict[str, Any], new_entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    new_nodes = {entry["node"] for entry in new_entries}
    existing = [entry for entry in _store.active_in_flight_list(run) if entry.get("node") not in new_nodes]
    return [*existing, *new_entries]


def _remaining_wall_seconds(
    run: dict[str, Any],
    ctx: ExecContext,
    window_started: float | None = None,
) -> float:
    wall_seconds = float(run["config"]["budget"]["wall_seconds"])
    active_elapsed = max(0.0, measure_tick(ctx.clock) - window_started) if window_started is not None else 0.0
    live_elapsed = float(run.get("execution_elapsed_seconds", 0.0)) + active_elapsed
    remaining = wall_seconds - live_elapsed
    if "tool_clock" in run.get("admission", {}):
        remaining = min(remaining, tool_nodes.remaining_budget(run))
    return max(0.0, remaining)


def _cleanup_staged_input_dirs(staged_dirs: list[Path], run: dict[str, Any], initial_input_seq: int) -> None:
    for directory in staged_dirs:
        shutil.rmtree(directory, ignore_errors=True)
    run["input_seq"] = initial_input_seq


def _with_factual_tail_digest(candidate_run: dict[str, Any], leaf: dict[str, Any], task: LeafTask) -> LeafTask:
    if _projections.effective_run_projection(candidate_run, leaf).mode != _projections.PROJECTION_REVIEWER_FACTUAL:
        return task
    return replace(task, factual_tail_sha256=_projections.factual_tail_sha256(candidate_run, leaf))


def _fit_leaf_task(
    run: dict[str, Any],
    composition: dict[str, Any],
    leaf: dict[str, Any],
    context: tuple[list[str], dict[str, Any], Path | None],
    *,
    run_dir: Path | None = None,
) -> LeafTask:
    upstream, diagnostic, round_evidence_dir = context
    limit = run["config"]["budget"]["max_prompt_bytes"]
    path = leaf["path"]
    candidate_run = run
    task = build_leaf_task(
        candidate_run, leaf, upstream=upstream, diagnostic=diagnostic, round_evidence_dir=round_evidence_dir,
    )
    if candidate_run["initial_context"].get("recalled_lessons"):
        try:
            _check_compiled_prompt_capacity(candidate_run, composition, path, (task, limit), run_dir=run_dir)
            return _with_factual_tail_digest(candidate_run, leaf, task)
        except workflow_definitions.PromptCapacityError:
            candidate_run = _without_lessons(candidate_run)
            task = build_leaf_task(
                candidate_run,
                leaf,
                upstream=upstream,
                diagnostic=diagnostic,
                round_evidence_dir=round_evidence_dir,
            )
    notes = _projections.dispatch_notes(candidate_run, leaf)
    while len(notes) > 1 and not _store.is_round_planner(run, leaf):
        try:
            _check_compiled_prompt_capacity(candidate_run, composition, path, (task, limit), run_dir=run_dir)
            return _with_factual_tail_digest(candidate_run, leaf, task)
        except workflow_definitions.PromptCapacityError:
            notes = notes[1:]
            candidate_run = {**candidate_run, "feedback_notes": notes}
            task = build_leaf_task(
                candidate_run,
                leaf,
                upstream=upstream,
                diagnostic=diagnostic,
                round_evidence_dir=round_evidence_dir,
            )
    try:
        _check_compiled_prompt_capacity(candidate_run, composition, path, (task, limit), run_dir=run_dir)
    except workflow_definitions.PromptCapacityError as error:
        actual_bytes = _compiled_prompt_bytes(composition, path, task)
        eff_limit = _effective_compiled_limit(run, path, run_dir=run_dir)
        sources = ", ".join(f"{dep} (Run {run['node_states'][dep]['last_run_id']})" for dep in leaf["depends_on"])
        detail = f" including upstream evidence from {sources}" if sources else ""
        if _store.is_round_planner(run, leaf):
            detail = " including the protected Experiment Ledger"
        raise workflow_definitions.PromptCapacityError(
            f"Autopilot leaf {path} cannot fit its complete prompt{detail} "
            f"(compiled {actual_bytes} UTF-8 bytes > {eff_limit} limit, shortfall {max(0, actual_bytes - eff_limit)} bytes): {error}"
        ) from error
    return _with_factual_tail_digest(candidate_run, leaf, task)


def _refresh_workspace_retry_context(
    run: dict[str, Any],
    leaf: dict[str, Any],
    workspace_snapshot: tuple[dict[str, Any], str | None] | None,
) -> None:
    retry_ctx = run["node_states"][leaf["path"]].get("retry_context")
    if not isinstance(retry_ctx, dict) or retry_ctx.get("round") != run["round"]:
        return
    ws_dir = Path(run["config"]["workspace_dir"])
    expected_ident = (run.get("initial_context") or {}).get("workspace_identity")
    if workspace_snapshot is not None:
        ws_ident, curr_head = workspace_snapshot
        _workspace.verify_workspace_identity(ws_dir, expected_ident, check_git_root=False)
        _workspace.verify_workspace_identity(ws_dir, ws_ident, check_git_root=False)
    elif _workspace.should_skip_candidate_git_for_acceptance(ws_dir, run["config"].get("acceptance_command")):
        _workspace.verify_workspace_identity(ws_dir, expected_ident, check_git_root=False)
        curr_head = None
    else:
        _workspace.verify_workspace_identity(ws_dir, expected_ident, check_git_root=True)
        curr_head = _workspace.git_head(ws_dir)
    retry_ctx["current_head"] = curr_head
    retry_ctx["head_changed"] = curr_head != retry_ctx.get("previous_start_head")


def _compile_leaf_tasks(
    ctx: ExecContext,
    run: dict[str, Any],
    leaves: list[dict[str, Any]],
    manifest: dict[str, Any],
    window_started: float | None = None,
) -> list[tuple[dict[str, Any], LeafTask, dict[str, Any] | None, str, tuple[Path, dict[str, Any]] | None]]:
    tasks: list[tuple[dict[str, Any], LeafTask, dict[str, Any] | None, str, tuple[Path, dict[str, Any]] | None]] = []
    composition = manifest["composition"]
    rule = run["config"].get("loop", {})
    if "benchmark" in rule and run["round"] > 1:
        seed = benchmark.read_round(ctx.run_dir, run, 1)
        run["loop_feedback"].update(benchmark.seed_reference(rule, seed))
    for leaf in leaves:
        policy = _frozen_timeout_policy(run, leaf["path"], run_dir=ctx.run_dir, manifest=manifest)
        _sample_campaign_time(run, ctx, leaf, policy, window_started)
        attempt_id = uuid.uuid4().hex
        if "capability" in leaf:
            for path in leaf["depends_on"]:
                if _store.live_runner_outcome(ctx, run, path) is None:
                    producer = next(item for item in run["leaves"] if item["path"] == path)
                    _receipts.verify_leaf(ctx.state, run, producer, require_policy=True)
            tasks.append((leaf, LeafTask(b"", None), None, attempt_id, None))
            continue
        upstream, references, diagnostic, spilled_upstream, workspace_artifacts = format_upstream_evidence(
            ctx, run, leaf, composition=composition,
        )
        drop_binding = None
        if _workspace.workspace_authorized(run["config"], leaf):
            _refresh_workspace_retry_context(run, leaf, ctx.workspace_snapshot)
            drop_binding = _workspace.create_round_evidence_dir(
                ctx.run_dir, run["round"], attempt_id, exclusive=True,
            )
        drop_dir = drop_binding[0] if drop_binding is not None else None
        task = _fit_leaf_task(run, composition, leaf, (upstream, diagnostic, drop_dir), run_dir=ctx.run_dir)
        envelope = None
        if (
            _agent_receipts.requires_leaf_envelope(run, leaf, dispatch_budget=run["config"]["budget"])
            or spilled_upstream
            or workspace_artifacts
        ):
            if "owner_clock" in run and len(references) != len(leaf.get("depends_on", ())):
                raise LeafAdmissionRejectionError(leaf["path"], "requires verified original upstream evidence")
            envelope = {
                "parent_run_id": run["run_id"],
                "instance": leaf["path"],
                "dispatch_round": run["round"],
                "inputs_extra": run["initial_context"]["extra"],
                "upstream": references,
                **({"spilled_upstream": spilled_upstream} if spilled_upstream else {}),
                **({"workspace_artifacts": workspace_artifacts} if workspace_artifacts else {}),
            }
        tasks.append((leaf, task, envelope, attempt_id, drop_binding))
    return tasks


def _stage_prepared_inputs(
    ctx: ExecContext,
    run: dict[str, Any],
    tasks: list[tuple[dict[str, Any], LeafTask, dict[str, Any] | None, str, tuple[Path, dict[str, Any]] | None]],
    manifest: dict[str, Any],
    window_started: float | None,
) -> tuple[
    list[tuple[dict[str, Any], Path, LeafTask, dict[str, Any], str, list[dict[str, Any]], list[dict[str, Any]], tuple[Path, dict[str, Any]] | None]],
    float,
] | None:
    limit = int(run["config"]["budget"]["max_prompt_bytes"])
    initial_input_seq = int(run.get("input_seq", 0))
    staged_dirs: list[Path] = []
    prepared_items: list[
        tuple[dict[str, Any], Path, LeafTask, dict[str, Any], str, list[dict[str, Any]], list[dict[str, Any]], tuple[Path, dict[str, Any]] | None]
    ] = []
    try:
        for leaf, task, envelope, attempt_id, drop_binding in tasks:
            if _remaining_wall_seconds(run, ctx, window_started) < 1.0:
                _cleanup_staged_input_dirs(staged_dirs, run, initial_input_seq)
                return None
            input_dir = _store.allocate_input_dir(ctx.run_dir, run, leaf)
            staged_dirs.append(input_dir)
            if "capability" in leaf:
                record = tool_nodes.request(ctx.state, run, leaf, attempt_id)
                _checkpoints.require_action_approval(run, leaf, record)
                prepared = tool_nodes.prepare(input_dir, record)
                prepared_items.append((leaf, input_dir, LeafTask(b"", None), prepared, attempt_id, [], [], None))
                continue
            local_files = (
                effective_leaf_mode(run["config"], leaf["path"], run=run) in ("task-mcp", "workspace-task-mcp")
                and _selected_route(run, leaf["path"]) is None
            )
            # Shared inputs recheck the run manifest before publication. A standalone copy verifies its own tree.
            checked = workflow_definitions.inspect_manifest(ctx.run_dir / "manifest", material=True) if local_files else manifest
            prepared = workflow_definitions.stage_manifest_input(
                checked,
                leaf["path"],
                task.content,
                input_dir,
                limit,
                manifest_digest=run["manifest_digest"],
                inventory_root=None if local_files else ctx.run_dir,
                leaf_envelope=envelope,
                shared_task_bytes=task.shared_size, compact_sources=task.compact_sources,
                operator_evidence=_scoped_evidence(run, leaf["path"]),
                inlined_evidence=_agent_receipts.inlined_packet_diff(run, leaf["path"]),
            )
            spilled: list[dict[str, Any]] = (
                list(envelope.get("spilled_upstream") or ()) if isinstance(envelope, dict) else []
            )
            ws_artifacts: list[dict[str, Any]] = (
                list(envelope.get("workspace_artifacts") or ()) if isinstance(envelope, dict) else []
            )
            prepared_items.append((leaf, input_dir, task, prepared, attempt_id, spilled, ws_artifacts, drop_binding))
        sampled_at = measure_tick(ctx.clock)
        remaining = _remaining_wall_seconds(run, ctx, window_started)
        if remaining < 1.0:
            _cleanup_staged_input_dirs(staged_dirs, run, initial_input_seq)
            return None
    except BaseException:
        _cleanup_staged_input_dirs(staged_dirs, run, initial_input_seq)
        raise
    return prepared_items, sampled_at + remaining


def _seal_completed_dependencies(run: dict[str, Any], leaf: dict[str, Any]) -> None:
    for dep_path in leaf.get("depends_on", ()):
        dep_state = run["node_states"].get(dep_path)
        if dep_state is not None and dep_state.get("status") == "completed":
            completed_round = int(dep_state.get("completed_round") or run["round"])
            dep_state["after_approved_round"] = max(
                int(dep_state.get("after_approved_round", 0)),
                completed_round,
            )


def _read_frozen_timeout_record(run: dict[str, Any], directory: Path) -> dict[str, Any] | None:
    record_path = directory / "timeout-policies.json"
    admission = run.get("admission")
    digest = admission.get("resolved_timeouts_sha256") if isinstance(admission, dict) else None
    if digest is None and not record_path.exists():
        return None  # Historical admissions created before immutable timeout-policies.json.
    record = decode_record(read_raw(record_path))
    if (
        not isinstance(record, dict)
        or canonical_sha256(record) != digest
        or type(record.get("schema_version")) is not int
        or record.get("schema_version") != 1
        or record.get("run_id") != run["run_id"]
        or record.get("manifest_digest") != run["manifest_digest"]
        or not isinstance(record.get("resolved_timeouts"), dict)
    ):
        raise ValueError("Autopilot timeout policies differ from the original admission")
    stored = admission.get("resolved_timeouts") if isinstance(admission, dict) else None
    if not isinstance(stored, dict) or canonical_json_bytes(record["resolved_timeouts"]) != canonical_json_bytes(stored):
        raise ValueError("Autopilot timeout policies differ from the original admission")
    return record


def _workflow_default_ancestor(path: str, source: str) -> str | None:
    for ancestor in profiles.leaf_lineage(path):
        if source == f"workflow_defaults[{ancestor!r}].leaf_timeout_seconds":
            return ancestor
    return None


def _verify_extended_default_grant(
    run: dict[str, Any],
    path: str,
    entry: dict[str, Any],
    *,
    manifest: dict[str, Any] | None,
    timeout_record: dict[str, Any] | None,
) -> None:
    value, source = entry["value"], entry["source"]
    if "leaf_timeout_seconds" in profiles.explicit_leaf_timeouts(run["config"], path):
        raise ValueError(f"Autopilot leaf {path} frozen leaf_timeout_seconds differs from declared timeout override")
    ancestor = _workflow_default_ancestor(path, source)
    if ancestor is None:
        raise ValueError(f"Autopilot leaf {path} frozen leaf_timeout_seconds has invalid workflow_defaults source")
    composition = manifest.get("composition") if isinstance(manifest, dict) else None
    if timeout_record is not None:
        manifest_meta = manifest.get("manifest") if isinstance(manifest, dict) else None
        if isinstance(manifest_meta, dict) and timeout_record.get("root") != manifest_meta.get("root"):
            raise ValueError(f"Autopilot leaf {path} timeout policy root differs from frozen manifest")
        if isinstance(composition, dict) and not any(
            item.get("kind") == "workflow" and item.get("path") == ancestor
            for item in composition.get("instances", ())
        ):
            raise ValueError(f"Autopilot leaf {path} workflow_defaults ancestor is absent from frozen manifest")
        recorded_entry = (timeout_record["resolved_timeouts"].get(path) or {}).get("leaf_timeout_seconds")
        if canonical_json_bytes(recorded_entry) != canonical_json_bytes(entry):
            raise ValueError(f"Autopilot leaf {path} extended timeout grant differs from frozen admission policy")
        return
    if not isinstance(composition, dict):
        raise ValueError(f"Autopilot leaf {path} historical extended timeout grant requires frozen manifest")
    expected = profiles.resolve_timeouts(
        run["config"],
        [{"path": path}],
        composition["instances"],
        {},
        include_historical=True,
    )[path]["leaf_timeout_seconds"]
    if expected.get("value") != value or expected.get("source") != source:
        raise ValueError(f"Autopilot leaf {path} extended timeout grant differs from frozen admission policy")


def _validate_frozen_timeout_entry(
    run: dict[str, Any],
    path: str,
    field: str,
    entry: Any,
    *,
    binding: tuple[dict[str, Any] | None, dict[str, Any] | None] = (None, None),
) -> None:
    if not isinstance(entry, dict) or "value" not in entry or not isinstance(entry.get("source"), str):
        raise ValueError(f"Autopilot leaf {path} frozen timeout policy is incomplete ({field})")
    value = entry["value"]
    explicit = profiles.explicit_leaf_timeouts(run["config"], path)
    if field in explicit and (
        type(value) is not type(explicit[field]["value"])
        or value != explicit[field]["value"]
        or entry["source"] != explicit[field]["source"]
    ):
        raise ValueError(f"Autopilot leaf {path} frozen {field} differs from declared timeout override")
    if field == "leaf_timeout_seconds":
        if value is None:
            return
        if type(value) is not int or value < 1:
            raise ValueError(f"Autopilot leaf {path} frozen {field} is invalid")
    elif type(value) is not int or value < 1:
        raise ValueError(f"Autopilot leaf {path} frozen {field} is invalid")
    declared_wall = profiles.declared_budget(run["config"]["budget"]).get("wall_seconds")
    declared_limit = declared_wall if type(declared_wall) is int else 0
    extended_default = field == "leaf_timeout_seconds" and value > max(3600, declared_limit)
    if extended_default:
        manifest, timeout_record = binding
        _verify_extended_default_grant(run, path, entry, manifest=manifest, timeout_record=timeout_record)
    ceiling = max(
        3600,
        declared_limit,
        _agent_receipts._MAX_WORKFLOW_DEFAULT_LEAF_TIMEOUT if extended_default else 0,
    )
    if value > ceiling:
        raise ValueError(f"Autopilot leaf {path} frozen {field} exceeds authorized ceiling ({ceiling})")


def _frozen_timeout_policy(
    run: dict,
    path: str,
    *,
    run_dir: Path | None = None,
    manifest: dict[str, Any] | None = None,
    composition: dict[str, Any] | None = None,
) -> dict:
    timeout_record = _read_frozen_timeout_record(run, run_dir) if run_dir is not None else None
    effective_manifest = manifest if manifest is not None else ({"composition": composition} if composition is not None else None)
    admission = run.get("admission")
    declared_wall = profiles.declared_budget(run["config"]["budget"]).get("wall_seconds")
    if isinstance(admission, dict) and "resolved_timeouts" in admission:
        resolved = admission["resolved_timeouts"]
        if not isinstance(resolved, dict) or path not in resolved or not isinstance(resolved[path], dict):
            raise ValueError(f"Autopilot leaf {path} is missing its frozen timeout policy")
        policy = resolved[path]
        for field in profiles.TIMEOUT_FIELDS:
            _validate_frozen_timeout_entry(
                run, path, field, policy.get(field), binding=(effective_manifest, timeout_record),
            )
        return policy
    explicit = profiles.explicit_leaf_timeouts(run["config"], path)
    if any(item["source"].startswith("routing.node_overrides[") for item in explicit.values()):
        raise ValueError(f"Autopilot leaf {path} is missing its frozen timeout policy")
    # Existing runs retain their recorded run-wide policy.
    budget = run["config"]["budget"]
    leaf_val = budget.get("leaf_timeout_seconds")
    if type(leaf_val) is int and leaf_val > max(3600, declared_wall if type(declared_wall) is int else 0):
        raise ValueError(f"Autopilot leaf {path} is missing its frozen timeout policy for extended leaf timeout")
    return {k: {"value": budget.get(k), "source": f"budget.{k}"} for k in profiles.TIMEOUT_FIELDS}


def _read_binding_pins(run, directory):
    return _store.read_admitted_leaf_bindings(directory, run)


def _apply_verified_fallback_routing(
    run: dict[str, Any], path: str, mode: str, resolved: dict[str, Any], *, run_dir: Path | None = None,
) -> dict[str, Any]:
    override = _provenance.verified_leaf_fallback_decision(
        run, path, target_round=run.get("round"), run_dir=run_dir,
    )
    if override is None:
        return resolved
    if override["mode"] != mode:
        raise ValueError(f"Autopilot fallback override mode differs from admitted mode for {path}")
    binding = dict(override["binding"])
    spec = catalog.tool_effort_spec(binding["tool"])
    return {
        **resolved,
        "binding_override": binding,
        "backend": binding["tool"],
        "model": binding.get("model"),
        "effort": binding.get(spec[0]) if spec else None,
        "allow_provider_switch": True,
        "backend_reason": override["reason"],
    }


def _ticket_routing(run, leaf, pins, *, run_dir: Path | None = None):
    path = leaf["path"]
    routing = routing_for_leaf(run["config"]["routing"], leaf["role"], leaf_path=path)
    if "capability" in leaf:
        return routing
    mode = effective_leaf_mode(run["config"], path, run=run)
    row = _selected_route(run, path)
    if pins is None:
        if not row:
            return _apply_verified_fallback_routing(run, path, mode, routing, run_dir=run_dir)
        if row["mode"] != mode:
            raise ValueError(f"Autopilot route differs from the admitted leaf binding: {path}")
        admitted_model = row.get("model")
        if admitted_model is None and graphs.effective_leaf_model({"tool": row["tool"]}, routing["codex_config"], mode) is not None:
            raise ValueError(f"Autopilot route differs from the admitted leaf binding: {path}")
        base = {**routing, "backend": row["tool"], "model": admitted_model,
                "backend_reason": routing["backend_reason"] or row["source"]}
        return _apply_verified_fallback_routing(run, path, mode, base, run_dir=run_dir)
    pin = pins[path]
    binding = pin["binding"]
    model = binding.get("model")
    if (not row or row["mode"] != mode or mode != pin["mode"] or row["tool"] != binding["tool"]
            or row.get("model") != model or graphs.effective_leaf_model(binding, routing["codex_config"], mode) != model):
        raise ValueError(f"Autopilot route differs from the admitted leaf binding: {path}")
    spec = catalog.tool_effort_spec(binding["tool"])
    base = {**routing, "binding_override": binding, "backend": binding["tool"], "model": binding.get("model"),
            "effort": binding.get(spec[0]) if spec else None, "backend_reason": routing["backend_reason"] or row["source"]}
    return _apply_verified_fallback_routing(run, path, mode, base, run_dir=run_dir)


def _manifest_if_needed(run: dict[str, Any], path: str, run_dir: Path) -> dict[str, Any] | None:
    admission = run.get("admission")
    resolved = admission.get("resolved_timeouts") if isinstance(admission, dict) else None
    entry = resolved.get(path, {}).get("leaf_timeout_seconds") if isinstance(resolved, dict) and isinstance(resolved.get(path), dict) else None
    declared_wall = profiles.declared_budget(run["config"]["budget"]).get("wall_seconds")
    declared_limit = declared_wall if type(declared_wall) is int else 0
    if not isinstance(entry, dict) or type(entry.get("value")) is not int or entry["value"] <= max(3600, declared_limit):
        return None
    manifest_dir = run_dir / "manifest"
    digest = run.get("manifest_digest")
    if not manifest_dir.is_dir() or not isinstance(digest, str):
        return None
    checked = workflow_definitions.inspect_manifest(manifest_dir, material=True)
    if checked["digest"] != digest:
        raise ValueError(f"Autopilot run {run['run_id']} frozen manifest digest mismatch on disk")
    return checked


def _dispatch_ticket(
    run: dict[str, Any],
    leaf: dict[str, Any],
    entry: dict[str, Any],
    payload: tuple[Any, ...],
    routing: dict,
) -> DispatchTicket:
    task, spilled_upstream, workspace_artifacts = payload[:3]
    workspace_snapshot: tuple[dict[str, Any], str | None] | None = payload[3] if len(payload) > 3 else None
    run_dir = Path(entry["input_dir"]).parent.parent
    policy = _frozen_timeout_policy(
        run, leaf["path"], run_dir=run_dir, manifest=_manifest_if_needed(run, leaf["path"], run_dir),
    )
    budget = {k: v["value"] for k, v in policy.items()}
    mode = effective_leaf_mode(run["config"], leaf["path"], run=run)
    remaining = entry["remaining_seconds"]
    timeout, hard_timeout, inactivity = compute_leaf_timeouts(budget, remaining)
    leaf_cap = leaf_cap_is_binding(budget, remaining)
    revision = run.get("project_revision")
    external, repo, grant = None, None, None
    if _agent_receipts.requires_mcp_receipt(run, leaf) or spilled_upstream or workspace_artifacts:
        external, repo = _store.leaf_read_grants(
            run_dir,
            run,
            leaf,
            extra_grants=(spilled_upstream, workspace_artifacts),
        )
        grant = agent_runs.task_mcp_grant_digest(external_artifacts=external, repo_view=repo)
    ws_dir: Path | None = None
    ws_identity: dict[str, Any] | None = None
    drop_dir: Path | None = None
    drop_identity: dict[str, Any] | None = None
    round_start_head: str | None = None
    baseline_head = (run.get("initial_context") or {}).get("workspace_baseline_head")
    if _workspace.workspace_authorized(run["config"], leaf):
        if "workspace_dir" in entry:
            ws_dir = Path(entry["workspace_dir"])
            ws_identity = entry.get("workspace_identity")
            drop_dir = Path(entry["round_evidence_dir"]) if entry.get("round_evidence_dir") else None
            drop_identity = entry.get("round_evidence_identity")
            round_start_head = entry.get("round_start_head")
            baseline_head = entry.get("workspace_baseline_head", baseline_head)
        else:
            ws_dir = Path(run["config"]["workspace_dir"])
            expected_ident = (run.get("initial_context") or {}).get("workspace_identity")
            if workspace_snapshot is not None:
                snap_ident, round_start_head = workspace_snapshot
                ws_identity = _workspace.verify_workspace_identity(ws_dir, expected_ident, check_git_root=False)
                _workspace.verify_workspace_identity(ws_dir, snap_ident, check_git_root=False)
            elif _workspace.should_skip_candidate_git_for_acceptance(ws_dir, run["config"].get("acceptance_command")):
                ws_identity = _workspace.verify_workspace_identity(ws_dir, expected_ident, check_git_root=False)
                round_start_head = None
            else:
                ws_identity = _workspace.verify_workspace_identity(ws_dir, expected_ident, check_git_root=True)
                round_start_head = _workspace.git_head(ws_dir)
            if "round_evidence_dir" in entry and "round_evidence_identity" in entry:
                drop_dir = Path(entry["round_evidence_dir"])
                drop_identity = entry["round_evidence_identity"]
            else:
                drop_dir, drop_identity = _workspace.create_round_evidence_dir(
                    run_dir, run["round"], entry["agent_run_id"], exclusive=True,
                )
            # Outcome resets (retry, quota fallback, wall extension) cannot reset the round delta.
            origin = run["node_states"][leaf["path"]].get("workspace_round") or {}
            if origin.get("round") == run["round"]:
                round_start_head = origin["start_head"]
            entry.update(
                workspace_dir=str(ws_dir),
                workspace_identity=ws_identity,
                round_evidence_dir=str(drop_dir),
                round_evidence_identity=drop_identity,
                round_start_head=round_start_head,
                workspace_baseline_head=baseline_head,
            )
    is_trial_review = _store.is_optimization_loop(run) and leaf["path"] == "root/review"
    expected_trial_candidate, expected_trial_comparator = _agent_receipts.expected_trial_review_commits(run, leaf)
    return DispatchTicket(
        external_artifacts=external, repo_view=repo, grant_sha256=grant,
        max_timeout_seconds=(
            profiles.declared_budget(run["config"]["budget"]).get("wall_seconds")
            or _agent_receipts.extended_wall_grant(run, leaf, dispatch_budget=run["config"]["budget"])
        ),
        leaf=leaf,
        agent_run_id=entry["agent_run_id"],
        input_dir=Path(entry["input_dir"]),
        input_digest=entry["input_digest"],
        task_text=task.decode("utf-8"),
        timeout=timeout,
        hard_timeout_seconds=hard_timeout,
        inactivity_timeout=inactivity,
        mode=mode,
        routing=routing,
        round_num=run["round"],
        project=run["project"],
        run_id=run["run_id"],
        expected_revision=revision if type(revision) is int else None,
        leaf_cap_enforced=leaf_cap,
        hard_timeout_source=policy["leaf_timeout_seconds"]["source"] if leaf_cap else "budget.wall_seconds",
        inactivity_timeout_source=policy["inactivity_timeout_seconds"]["source"],
        window_deadline=entry["window_deadline"],
        owner_manifest_digest=run["manifest_digest"] if "owner_clock" in run else None,
        leaf_skill_manifest_digest=run["manifest_digest"] if run.get("admission", {}).get("leaf_skills") else None,
        workspace_dir=ws_dir,
        workspace_identity=ws_identity,
        round_evidence_dir=drop_dir,
        round_evidence_identity=drop_identity,
        workspace_baseline_head=baseline_head,
        slice_policy=run.get("admission", {}).get("slice_policy"),
        round_start_head=round_start_head,
        require_repo_view=_agent_receipts.requires_candidate_repo_view(run, leaf),
        required_coverage=_agent_receipts.compaction_coverage(run, leaf),
        trial_review=is_trial_review,
        expected_trial_candidate=expected_trial_candidate,
        expected_trial_comparator=expected_trial_comparator,
        acceptance_command=_store.load_admitted_acceptance_command(run_dir, run),
        strip_commit_subjects=_projections.has_factual_reviewer_downstream(run, leaf),
        capture_reserve_seconds=entry.get("campaign_time", {}).get("capture_teardown_reserve_seconds", 0.0),
    )


def _mark_reserved_leaf(
    run: dict[str, Any],
    leaf: dict[str, Any],
    entry: dict[str, Any],
    task_sha: str,
    *,
    factual_tail_sha: str | None = None,
) -> None:
    _seal_completed_dependencies(run, leaf)
    node = run["node_states"][leaf["path"]]
    if "round_start_head" in entry:
        node["workspace_round"] = {"round": run["round"], "start_head": entry["round_start_head"]}
    node["status"] = "dispatched"
    node["attempts"] = int(node["attempts"]) + 1
    node["last_run_id"] = entry["agent_run_id"]
    node["last_input_digest"] = entry["input_digest"]
    if "campaign_time" in entry:
        node["campaign_time"] = entry["campaign_time"]
    node["last_input_dir"] = str(entry["input_dir"])
    node["last_task_sha256"] = task_sha
    budget = run.get("config", {}).get("budget")
    if isinstance(budget, dict) and "wall_seconds" in budget and "max_rounds" in budget:
        node["dispatch_budget"] = {
            "wall_seconds": int(budget["wall_seconds"]),
            "max_rounds": int(budget["max_rounds"]),
            "defaulted_fields": list(budget.get("defaulted_fields", ())),
        }
    node.pop("retry_origin", None)
    if "grant_sha256" in entry:
        node["grant_sha256"] = entry["grant_sha256"]
    if "prompt_bytes" in entry:
        node["prompt_bytes"] = entry["prompt_bytes"]
    node["used_custom_runner"] = entry["used_custom_runner"]
    node["timeout_reason"] = None
    if "timeout_sources" in entry:
        node["timeout_sources"] = entry["timeout_sources"]
    if "timeout_grant" in entry:
        node["timeout_grant"] = entry["timeout_grant"]
    if _projections.effective_run_projection(run, leaf).mode == _projections.PROJECTION_REVIEWER_FACTUAL:
        for key in ("host_check_snapshots", "dispatched_host_checks_by_attempt", "dispatched_factual_tails_by_attempt"):
            if key in run and not isinstance(run[key], dict):
                raise ValueError(f"Corrupted {key} field in Autopilot run state")
        live_checks = [
            dict(item) for item in _round_host_check_receipts(run, leaf, run.get("round"), live_dispatch=True)
        ]
        check_digest = canonical_sha256(live_checks)
        snapshots = run.setdefault("host_check_snapshots", {})
        snapshots[check_digest] = live_checks
        by_attempt = run.setdefault("dispatched_host_checks_by_attempt", {})
        by_attempt[entry["agent_run_id"]] = check_digest
        tails_by_attempt = run.setdefault("dispatched_factual_tails_by_attempt", {})
        tails_by_attempt[entry["agent_run_id"]] = (
            factual_tail_sha if isinstance(factual_tail_sha, str) else _projections.factual_tail_sha256(run, leaf)
        )


def _reserve_deadline(ticket: DispatchTicket, run: dict, booked: float, epoch: float) -> tuple[DispatchTicket, dict]:
    hard = ticket.hard_timeout_seconds
    source = ticket.hard_timeout_source
    capped = ticket.leaf_cap_enforced
    deadline = booked + hard
    if ticket.window_deadline is not None and ticket.window_deadline < deadline:
        deadline = ticket.window_deadline
        hard = max(0.0, deadline - booked)
        source, capped = "budget.wall_seconds", False
    grant = {"round": ticket.round_num, "booked_monotonic": booked, "booked_epoch": epoch,
             "deadline": deadline, "deadline_epoch": epoch + hard,
             "source": source, "has_leaf_timeout_cap": capped}
    previous = run["node_states"][ticket.leaf["path"]].get("timeout_grant")
    if previous and previous["round"] == ticket.round_num:
        # Both clocks bound the original reservation, even across a driver restart.
        if booked < previous["booked_monotonic"] or epoch < previous["booked_epoch"]:
            raise ValueError("Cannot retry the original leaf grant after its clock moved backwards")
        left = min(previous["deadline"] - booked, previous["deadline_epoch"] - epoch)
        if left <= hard:
            grant = previous
            deadline = min(deadline, previous["deadline"], booked + left)
            hard = max(0.0, left)
            source, capped = previous["source"], previous["has_leaf_timeout_cap"]
    return replace(ticket, window_deadline=deadline, hard_timeout_seconds=hard, hard_timeout_source=source,
                   leaf_cap_enforced=capped), grant


def _book_prepared_tickets(
    ctx: ExecContext,
    run: dict[str, Any],
    prepared_items: list[
        tuple[dict[str, Any], Path, LeafTask, dict[str, Any], str, list[dict[str, Any]], list[dict[str, Any]], tuple[Path, dict[str, Any]] | None]
    ],
    wall_deadline: float,
    routes: dict,
) -> list[DispatchTicket]:
    in_flight_entries: list[dict[str, Any]] = []
    tickets: list[DispatchTicket] = []
    dispatched_at = now()
    booked_at = measure_tick(ctx.clock)
    epoch = current_epoch(ctx.clock)
    remaining = max(0.0, wall_deadline - booked_at)
    for leaf, input_dir, task_obj, prepared, agent_run_id, spilled_upstream, ws_artifacts, drop_binding in prepared_items:
        entry = {
            "node": leaf["path"],
            "short_node": leaf["short_path"],
            "role": leaf["role"],
            "round": run["round"],
            "agent_run_id": agent_run_id,
            "input_digest": str(prepared["digest"]),
            "prompt_bytes": prepared["request"]["prompt_bytes"],
            "input_dir": str(input_dir),
            "dispatched_at": dispatched_at,
            "used_custom_runner": ctx.leaf_runner is not None and "capability" not in leaf,
            "remaining_seconds": remaining,
            "window_deadline": wall_deadline,
        }
        if sample := run["node_states"][leaf["path"]].get("campaign_time"):
            entry["campaign_time"] = sample
        if drop_binding is not None:
            entry["round_evidence_dir"] = str(drop_binding[0])
            entry["round_evidence_identity"] = drop_binding[1]
        ticket = _dispatch_ticket(
            run, leaf, entry, (task_obj.content, spilled_upstream, ws_artifacts, ctx.workspace_snapshot), routes[leaf["path"]],
        )
        if ticket.grant_sha256:
            entry["grant_sha256"] = ticket.grant_sha256
        ticket, grant = _reserve_deadline(ticket, run, booked_at, epoch)
        entry.update(window_deadline=ticket.window_deadline, hard_timeout_seconds=ticket.hard_timeout_seconds,
                     has_leaf_timeout_cap=ticket.leaf_cap_enforced, timeout_sources=ticket.timeout_sources)
        if "owner_clock" in run:
            entry.update(owner_clock=run["owner_clock"], booked_monotonic=booked_at,
                         task_sha256=prepared["request"]["task_sha256"])
        else:
            entry["timeout_grant"] = grant
        _mark_reserved_leaf(
            run, leaf, entry, str(prepared["request"]["task_sha256"]), factual_tail_sha=task_obj.factual_tail_sha256,
        )
        in_flight_entries.append(entry)
        tickets.append(ticket)
    merged_in_flight = _merge_in_flight_entries(run, in_flight_entries)
    _store.set_in_flight_leaves(run, merged_in_flight)
    active_short = [entry["short_node"] for entry in merged_in_flight]
    for ticket in tickets:
        _events.append_event(
            ctx.run_dir,
            "leaf_dispatched",
            {
                "node": ticket.leaf["path"],
                "short_node": ticket.leaf["short_path"],
                "round": ticket.round_num,
                "role": ticket.leaf["role"],
                "agent_run_id": ticket.agent_run_id,
                "input_digest": ticket.input_digest,
                "grant_sha256": ticket.grant_sha256,
                "mode": ticket.mode,
                "hard_timeout_seconds": ticket.hard_timeout_seconds,
                "inactivity_timeout_seconds": ticket.inactivity_timeout if "capability" not in ticket.leaf else None,
                "timeout_sources": ticket.timeout_sources,
                "batch_size": len(tickets),
                "active_leaves": active_short,
                "dispatch_budget": dict(run["node_states"][ticket.leaf["path"]]["dispatch_budget"]),
            },
            on_event=ctx.on_event,
        )
    _store.save_run_state(ctx.run_dir, run)
    return tickets


def _verify_frozen_flow_map_bindings(composition: dict[str, Any], leaves: list[dict[str, Any]]) -> None:
    """Match saved FlowMap declarations to the verified manifest before dispatch."""
    nodes = {node["path"]: node for node in composition["instances"]}
    producers = flow_map.flow_map_producers(nodes)
    for leaf in leaves:
        path = leaf["path"]
        frozen_leaf = nodes.get(path)
        if frozen_leaf and frozen_leaf["kind"] == "tool" and leaf.get("capability") == frozen_leaf["capability"]:
            continue
        if frozen_leaf is None or frozen_leaf["kind"] != "agent":
            raise FlowMapBlockError(
                f"Autopilot leaf {path} is not an Agent leaf in the frozen manifest",
                reason="unverified-producer",
            )
        frozen_port = frozen_leaf.get("required_flow_map")
        frozen_producer = producers.get(path)
        if (leaf.get("required_flow_map"), leaf.get("flow_map_producer")) != (frozen_port, frozen_producer):
            raise FlowMapBlockError(
                f"Autopilot leaf {path} FlowMap binding differs from the frozen manifest "
                f"(expected port {frozen_port!r}, producer {frozen_producer!r})",
                reason="unverified-producer",
            )


def _require_unsent_attempt(state: State, attempt: dict[str, Any]) -> None:
    ident = attempt.get("agent_run_id")
    if not isinstance(ident, str) or re.fullmatch(r"[a-f0-9]{32}", ident) is None:
        raise ValueError("Uncommitted Autopilot reservation lacks an original Agent ID")
    native_paths = agent_runs.attempt_artifact_paths(state, ident)
    if agent_sources.run_id_exists(state, ident) or any(os.path.lexists(path) for path in native_paths):
        raise ValueError(f"Uncommitted Autopilot reservation {ident} already has native Agent evidence")


def _pending_ticket(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    attempt: dict[str, Any],
    *,
    opening_run: dict[str, Any] | None = None,
) -> DispatchTicket:
    _require_unsent_attempt(ctx.state, attempt)
    if attempt.get("owner_clock") != run["owner_clock"]:
        raise ValueError("Cannot recover the original Autopilot deadline outside its recorded clock domain")
    return _pending_input_ticket(ctx, run, leaf, attempt, opening_run=opening_run)


def _reconstruct_pending_upstream_lines(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
) -> list[str]:
    dependencies = list(leaf.get("depends_on", ()))
    if not dependencies:
        return []
    by_path = {item["path"]: item for item in run["leaves"]}
    projection = _projections.effective_run_projection(run, leaf)
    required_flow_producer = _check_required_flow_map_producer(run, leaf, by_path)
    rendered = ["", UPSTREAM_HEADING]
    for dep in dependencies:
        if dep not in by_path:
            raise ValueError(f"Leaf {leaf['path']} recovered upstream producer {dep} is absent from run leaves")
        entry, _ = _collect_direct_upstream_entry(
            ctx, run, leaf, by_path[dep], (projection, required_flow_producer),
        )
        rendered.extend(entry.inline_lines)
    return rendered


def _pending_input_ticket(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    attempt: dict[str, Any],
    *,
    opening_run: dict[str, Any] | None = None,
) -> DispatchTicket:
    path = Path(attempt["input_dir"])
    if path.parent != ctx.run_dir / "inputs" or attempt["role"] != leaf["role"] or attempt["round"] != run["round"]:
        raise ValueError("Uncommitted Autopilot reservation differs from its original leaf or input location")
    if "capability" in leaf:
        record = tool_nodes.original(path, attempt["input_digest"])
        if record != tool_nodes.request(ctx.state, run, leaf, attempt["agent_run_id"]) or (path / "dispatch.json").exists():
            raise ValueError("Uncommitted tool reservation differs from its original pending attempt")
        return _pending_budget_ticket(run, leaf, attempt, (b"", None, None))
    prepared = workflow_definitions.inspect_input(
        path, material=True, expected_digest=attempt["input_digest"], expected_owner=str(ctx.run_dir),
    )
    request = prepared["request"]
    if (
        request["preview_sha256"] != run["preview_sha256"]
        or request["instance"] != leaf["path"] or prepared.get("leaf_envelope") is None
        or request["task_sha256"] != attempt.get("task_sha256")
    ):
        raise ValueError("Uncommitted Autopilot reservation differs from its original prepared input")
    _, task = _agent_receipts.read_bound_leaf_task(prepared, run, leaf, run["round"], ctx.run_dir)
    effective_opening_run = run if opening_run is None else opening_run
    opening_attempt = OpeningAttempt(run["round"], attempt["agent_run_id"])
    verify_opening_rendering(task, effective_opening_run, leaf, opening_attempt, request)
    envelope = prepared.get("leaf_envelope") or {}
    if (
        _projections.has_projection_policy(effective_opening_run)
        and _projections.effective_run_projection(effective_opening_run, leaf).mode
        == _projections.PROJECTION_REVIEWER_FACTUAL
    ):
        if envelope.get("spilled_upstream"):
            raise ValueError(f"Leaf {leaf['path']} recovered factual task cannot carry spilled upstream narrative")
        verify_settled_workspace_captures_for_leaf(
            ctx.run_dir, effective_opening_run, leaf, dispatch_round=run["round"],
        )
        upstream_lines = _reconstruct_pending_upstream_lines(ctx, run, leaf)
        verify_leaf_task_prefix(task, effective_opening_run, leaf, opening_attempt, upstream_lines)
    spilled = envelope.get("spilled_upstream")
    ws_artifacts = envelope.get("workspace_artifacts")
    return _pending_budget_ticket(run, leaf, attempt, (task, spilled, ws_artifacts))


def _pending_budget_ticket(
    run: dict[str, Any],
    leaf: dict[str, Any],
    attempt: dict[str, Any],
    payload: bytes | tuple[bytes, list[dict[str, Any]] | None, list[dict[str, Any]] | None],
) -> DispatchTicket:
    remaining = attempt.get("remaining_seconds")
    deadline = attempt.get("window_deadline")
    booked = attempt.get("booked_monotonic")
    if (
        not isinstance(remaining, int | float) or not isinstance(deadline, int | float)
        or not isinstance(booked, int | float) or any(type(item) is bool for item in (remaining, deadline, booked))
        or remaining <= 0 or deadline <= booked
        or remaining > float(run["config"]["budget"]["wall_seconds"]) - run["execution_elapsed_seconds"]
    ):
        raise ValueError("Uncommitted Autopilot reservation lacks its original bounded deadline")
    run_dir = Path(attempt["input_dir"]).parent.parent
    pins = _read_binding_pins(run, run_dir)
    normalized = (payload, None, None) if isinstance(payload, bytes) else payload
    ticket = _dispatch_ticket(
        run, leaf, attempt, normalized, _ticket_routing(run, leaf, pins, run_dir=run_dir),
    )
    if (
        ticket.grant_sha256 != attempt.get("grant_sha256")
        or deadline > booked + ticket.hard_timeout_seconds or ticket.hard_timeout_seconds != attempt["hard_timeout_seconds"]
        or ticket.leaf_cap_enforced is not attempt["has_leaf_timeout_cap"]
        or attempt.get("timeout_sources", ticket.timeout_sources) != ticket.timeout_sources
    ):
        raise ValueError("Uncommitted Autopilot reservation differs from its original budget policy")
    return ticket


def _verify_pending_projection(
    run: dict[str, Any], leaves: list[dict[str, Any]], pending: _owner_receipts.PendingReservation,
) -> None:
    expected = {
        **run,
        "node_states": {path: dict(node) for path, node in run["node_states"].items()},
        **{
            key: dict(run[key])
            for key in ("host_check_snapshots", "dispatched_host_checks_by_attempt", "dispatched_factual_tails_by_attempt")
            if isinstance(run.get(key), dict)
        },
    }
    _checkpoints.sync_cursor(expected)
    input_seq = run["input_seq"]
    for leaf, attempt in zip(leaves, pending.attempts, strict=True):
        if run["node_states"][leaf["path"]]["status"] != "pending" or attempt["round"] != run["round"]:
            raise ValueError("Uncommitted Autopilot reservation does not extend the original pending leaves")
        name = Path(attempt["input_dir"]).name
        sequence = re.match(r"s([0-9]+)-r", name)
        if sequence is None or int(sequence[1]) <= input_seq:
            raise ValueError("Uncommitted Autopilot reservation differs from its original input order")
        input_seq = int(sequence[1])
        pending_tails = pending.snapshot.get("dispatched_factual_tails_by_attempt")
        recorded_tail = pending_tails.get(attempt["agent_run_id"]) if isinstance(pending_tails, dict) else None
        allowed_tail = (
            recorded_tail
            if isinstance(recorded_tail, str) and recorded_tail in _projections.allowed_factual_tail_digests(run, leaf)
            else None
        )
        _mark_reserved_leaf(expected, leaf, attempt, attempt["task_sha256"], factual_tail_sha=allowed_tail)
        snap_node = pending.snapshot.get("node_states", {}).get(leaf["path"], {})
        if "last_input_dir" not in snap_node:
            expected["node_states"][leaf["path"]].pop("last_input_dir", None)
        if "dispatch_budget" not in snap_node:
            expected["node_states"][leaf["path"]].pop("dispatch_budget", None)
    expected["input_seq"] = input_seq
    _store.set_in_flight_leaves(expected, _merge_in_flight_entries(run, pending.attempts))
    if any(
        pending.snapshot.get(key) != expected.get(key)
        for key in (
            "cursor",
            "input_seq",
            "node_states",
            "in_flight",
            "in_flight_leaves",
            "host_check_snapshots",
            "dispatched_host_checks_by_attempt",
            "dispatched_factual_tails_by_attempt",
        )
    ):
        raise ValueError("Uncommitted Autopilot reservation changes state outside its original leaf batch")


def discard_uncommitted_backfill_locked(ctx: ExecContext, run: dict[str, Any]) -> None:
    pending = _owner_receipts.pending_reservation(ctx.run_dir, run)
    if pending is None:
        return
    leaves_by_path = {leaf["path"]: leaf for leaf in run["leaves"]}
    leaves: list[dict[str, Any]] = []
    for attempt in pending.attempts:
        _require_unsent_attempt(ctx.state, attempt)
        leaf = leaves_by_path.get(attempt["node"])
        if leaf is None:
            raise ValueError("Uncommitted Autopilot backfill references an unknown leaf")
        leaves.append(leaf)
    _verify_pending_projection(run, leaves, pending)
    _owner_receipts.discard_backfill(pending)


def _recover_reservation_locked(
    ctx: ExecContext, run: dict[str, Any], leaves: list[dict[str, Any]], pending: _owner_receipts.PendingReservation,
) -> list[DispatchTicket]:
    if [item["node"] for item in pending.attempts] != [leaf["path"] for leaf in leaves]:
        raise ValueError("Uncommitted Autopilot reservations differ from the original ready leaf batch")
    opening_run = _evidence.expand(ctx.run_dir, _store.resolve_round_history(ctx.run_dir, pending.snapshot))
    tickets = [
        _pending_ticket(ctx, run, leaf, attempt, opening_run=opening_run)
        for leaf, attempt in zip(leaves, pending.attempts, strict=True)
    ]
    _verify_pending_projection(run, leaves, pending)
    verify_run_binding(ctx.state, run)
    _owner_receipts.require_clock(run.get("owner_clock"))
    if _store.read_stop_reason(ctx.run_dir, run) is not None:
        raise ValueError("Cannot recover a stopped original Autopilot reservation")
    started = measure_tick(ctx.clock)
    if any(started < attempt["booked_monotonic"] for attempt in pending.attempts) or all(
        _ticket_at_launch(ticket, started) is None for ticket in tickets
    ):
        raise ValueError("The original Autopilot reservation deadline expired or its clock changed")
    # Recommit the exact original batch. Launch settles expired leaves individually.
    _store.recommit_run_reservation(ctx.run_dir, pending)
    return tickets


def prepare_tickets_locked(
    ctx: ExecContext,
    run: dict[str, Any],
    leaves: list[dict[str, Any]],
    *,
    verify_leaves: Callable[[dict[str, Any], dict[str, Any], list[dict[str, Any]]], list[dict[str, Any]]],
    window_started: float | None = None,
) -> list[DispatchTicket] | None:
    """Persist durable pre-dispatch identity under .state.lock for one or more independent leaves."""
    tool_nodes.verify_open_round(ctx.run_dir, run)
    if _remaining_wall_seconds(run, ctx, window_started) < 1.0:
        return None
    owner_recorded = "owner_clock" in run
    if owner_recorded:
        _require_owner_dispatch(ctx, run)
    verify_run_binding(ctx.state, run)
    manifest_dir = ctx.run_dir / "manifest"
    manifest = workflow_definitions.inspect_manifest(manifest_dir, material=True, include_inventory=True)
    if manifest["digest"] != run["manifest_digest"] or manifest.get("owner_run_id") != (
        run["run_id"] if owner_recorded else None
    ):
        raise ValueError("Frozen Autopilot manifest differs from the original admission")
    _store.verify_leaf_skill_bindings(manifest, run)
    verified_leaves = verify_leaves(manifest, run, leaves)
    composition = manifest["composition"]
    _verify_frozen_flow_map_bindings(composition, leaves)
    _projections.validate_manifest_projections(run, composition, manifest["manifest"]["root"])
    leaves = verified_leaves
    for leaf in leaves:
        if ctx.leaf_runner is not None and _agent_receipts.requires_mcp_receipt(run, leaf):
            raise ValueError(f"{leaf['path']}: frozen Task MCP resources require the native runner")
        if "capability" not in leaf:
            agent_runs.check_restricted_permissions(leaf["permissions"], effective_leaf_mode(run["config"], leaf["path"], run=run))
    pending = _owner_receipts.pending_reservation(ctx.run_dir, run) if owner_recorded else None
    if pending is not None:
        if window_started is not None:
            raise ValueError("Cannot recover an uncommitted Autopilot backfill inside an active window")
        return _recover_reservation_locked(ctx, run, leaves, pending)
    pins = _read_binding_pins(run, ctx.run_dir)
    routes = {leaf["path"]: _ticket_routing(run, leaf, pins, run_dir=ctx.run_dir) for leaf in leaves}
    tasks = _compile_leaf_tasks(ctx, run, leaves, manifest, window_started)
    staged = _stage_prepared_inputs(ctx, run, tasks, manifest, window_started)
    if staged is None:
        return None
    prepared_items, wall_deadline = staged
    return _book_prepared_tickets(ctx, run, prepared_items, wall_deadline, routes)


def _require_owner_dispatch(ctx: ExecContext, run: dict[str, Any]) -> None:
    if ctx.leaf_runner is not None or ctx.clock is not None:
        raise ValueError("Owner-backed dispatch requires its native runner and clock")
    _owner_receipts.require_clock(run.get("owner_clock"))


def _start_heartbeat_worker(
    ctx: ExecContext,
    ticket: DispatchTicket,
    started: float,
    stop_fn: Callable[[], bool],
) -> tuple[threading.Event, threading.Thread | None]:
    done = threading.Event()
    interval = (
        DEFAULT_HEARTBEAT_INTERVAL_SECONDS
        if ctx.heartbeat_interval_seconds is None
        else float(ctx.heartbeat_interval_seconds)
    )
    if interval <= 0:
        return done, None

    def _beat() -> None:
        while not done.wait(timeout=interval):
            if stop_fn():
                return
            elapsed = round(max(0.0, measure_tick(ctx.clock) - started), 2)
            _events.append_event(
                ctx.run_dir,
                "leaf_heartbeat",
                {
                    "node": ticket.leaf["path"],
                    "short_node": ticket.leaf["short_path"],
                    "round": ticket.round_num,
                    "agent_run_id": ticket.agent_run_id,
                    "elapsed_seconds": elapsed,
                    "inactivity_timeout_seconds": ticket.inactivity_timeout if "capability" not in ticket.leaf else None,
                    "hard_timeout_seconds": round(ticket.hard_timeout_seconds, 2),
                },
                on_event=ctx.on_event,
            )

    worker = threading.Thread(target=_beat, name=f"ergora-hb-{ticket.agent_run_id[:8]}", daemon=True)
    worker.start()
    return done, worker


def _invoke_custom_runner(
    ctx: ExecContext,
    ticket: DispatchTicket,
    stop_fn: Callable[[], bool],
) -> LeafOutcome:
    if ctx.leaf_runner is None:
        raise RuntimeError("Custom leaf execution requires a leaf_runner callable")
    try:
        result_doc = ctx.leaf_runner({
            "run_id": ticket.run_id,
            "agent_run_id": ticket.agent_run_id,
            "round": ticket.round_num,
            "project": ticket.project,
            "leaf": ticket.leaf,
            "input_dir": ticket.input_dir,
            "input_digest": ticket.input_digest,
            "task_text": ticket.task_text,
            "timeout": ticket.timeout,
            "hard_timeout_seconds": ticket.hard_timeout_seconds,
            "inactivity_timeout": ticket.inactivity_timeout,
            "mode": ticket.mode,
            "expected_revision": ticket.expected_revision,
            "routing": ticket.routing,
            "workspace_dir": ticket.workspace_dir,
            "round_evidence_dir": ticket.round_evidence_dir,
            "stop_requested": stop_fn,
        })
    except (OSError, ValueError, RuntimeError) as error:
        result_doc = {"status": "failed", "error": str(error)}
    outcome = outcome_from_custom_runner(
        result_doc,
        ticket.leaf["role"],
        inactivity_timeout=ticket.inactivity_timeout,
        explicit_timeout=ticket.timeout,
        has_leaf_timeout_cap=ticket.leaf_cap_enforced,
    )
    if ticket.trial_review and outcome.status == "succeeded":
        raw_payload = result_doc.get("result")
        trial_doc: dict[str, Any] = (
            dict(raw_payload)
            if isinstance(raw_payload, dict)
            else {"artifacts": {"response": raw_payload if isinstance(raw_payload, str) else ""}}
        )
        if outcome.verdict is not None and "decision" not in trial_doc and "verdict" not in trial_doc:
            trial_doc["decision"] = outcome.verdict
        try:
            trial = _agent_receipts.validate_trial_review_document(
                trial_doc,
                expected_candidate=ticket.expected_trial_candidate,
                expected_comparator=ticket.expected_trial_comparator,
            )
            outcome = replace(outcome, trial=trial)
        except _agent_receipts.InvalidTrialFeedbackError as error:
            msg = str(error)[:MAX_SUMMARY_CHARS]
            return LeafOutcome(
                status="failed",
                summary=msg,
                verdict=None,
                output_sha256=None,
                response_excerpt=outcome.response_excerpt,
                error=msg,
                failure_kind=_agent_receipts.INVALID_TRIAL_FEEDBACK,
                failure_diagnostic=error.diagnostic(),
            )
    if outcome.status == "succeeded":
        _store.remember_runner_outcome(ctx, ticket, outcome)
    return outcome


@contextmanager
def _native_codex_config(ticket):
    config = ticket.routing["codex_config"]
    binding = ticket.routing.get("binding_override", {})
    if config is None or binding.get("tool") != "codex" or "model" in binding:
        yield config
        return
    # The adapter reads the config again at command construction. Verify and use the same
    # private copy so an explicitly unselected model stays unselected through that read.
    with TemporaryDirectory() as directory:
        snapshot = Path(directory) / "config.toml"
        shutil.copyfile(config, snapshot)
        if graphs.effective_leaf_model(binding, snapshot, ticket.mode) is not None:
            raise ValueError("Codex configuration changed the originally admitted model")
        yield snapshot


def _invoke_agent_backend(
    ctx: ExecContext,
    ticket: DispatchTicket,
    stop_fn: Callable[[], bool],
) -> LeafOutcome:
    selectors = ("backend", "model", "effort", "use_project_bindings")
    extra_kwargs = ({"binding_override": ticket.routing["binding_override"]} if "binding_override" in ticket.routing else
                    {key: ticket.routing[key] for key in selectors})
    deadline = time.monotonic() + ticket.hard_timeout_seconds
    if ctx.clock is None and ticket.window_deadline is not None:
        deadline = min(deadline, ticket.window_deadline - ticket.capture_reserve_seconds)
    try:
        _owner_receipts.require_ticket(ctx.run_dir, ticket)
        needs_extended_wall = (
            ticket.max_timeout_seconds is not None
            and ticket.max_timeout_seconds > 3600
            and ((ticket.timeout is not None and ticket.timeout > 3600) or ticket.hard_timeout_seconds > 3600)
        )
        effective_max_timeout = (
            ticket.max_timeout_seconds
            if ticket.max_timeout_seconds is None or needs_extended_wall
            else min(ticket.max_timeout_seconds, 3600)
        )
        if needs_extended_wall:
            if ticket.max_timeout_seconds is None:
                raise RuntimeError("Extended wall reservation requires max_timeout_seconds")
            agent_runs.reserve_input_wall(
                ctx.state,
                ticket.project,
                ticket.agent_run_id,
                parent_run_id=ticket.run_id,
                dispatch_round=ticket.round_num,
                instance=ticket.leaf["path"],
                input_digest=ticket.input_digest,
                max_timeout_seconds=ticket.max_timeout_seconds,
                deadline=deadline,
            )
        with _native_codex_config(ticket) as config:
            run_env: dict[str, str] | None = None
            if ticket.workspace_dir is not None:
                run_env = {**os.environ, "ERGORA_WORKSPACE_DIR": str(ticket.workspace_dir)}
                if ticket.round_evidence_dir is not None:
                    run_env["ERGORA_ROUND_EVIDENCE_DIR"] = str(ticket.round_evidence_dir)
            post_validate = (
                _trial_review_validator(ticket.expected_trial_candidate, ticket.expected_trial_comparator)
                if ticket.trial_review
                else None
            )
            result_doc = agent_runs.run_input(
                ctx.state,
                ticket.project,
                ticket.input_dir,
                timeout=ticket.timeout,
                inactivity_timeout=ticket.inactivity_timeout,
                max_timeout_seconds=effective_max_timeout,
                external_artifacts=ticket.external_artifacts,
                repo_view=ticket.repo_view,
                timeout_sources=ticket.timeout_sources,
                reason=ticket.routing["backend_reason"],
                codex_config=config,
                mode=ticket.mode,
                allow_provider_switch=ticket.routing["allow_provider_switch"],
                input_digest=ticket.input_digest,
                run_id=ticket.agent_run_id,
                expected_revision=ticket.expected_revision,
                workspace=ticket.workspace_dir,
                workspace_identity=ticket.workspace_identity,
                workspace_lock_fd=ticket.workspace_lock_fd,
                env=run_env,
                stop_requested=stop_fn,
                deadline=deadline,
                post_validate=post_validate,
                **extra_kwargs,
            )
    except (OSError, ValueError, RuntimeError) as error:
        return LeafOutcome(
            status="failed",
            summary=str(error),
            verdict=None,
            output_sha256=None,
            response_excerpt=None,
            error=str(error),
        )
    status = str(result_doc.get("status", "failed"))
    if result_doc.get("subtree_cleanup") == "unconfirmed":
        return _reconciliation_outcome("needs_reconciliation", "Native process cleanup unconfirmed")
    if status == "timed_out":
        timeout_reason, err = _timeout_outcome_details(
            result_doc,
            inactivity_timeout=ticket.inactivity_timeout,
            explicit_timeout=ticket.timeout,
            has_leaf_timeout_cap=ticket.leaf_cap_enforced,
        )
        return LeafOutcome(
            status="timed_out",
            summary=err,
            verdict=None,
            output_sha256=None,
            response_excerpt=None,
            error=err,
            timeout_reason=timeout_reason,
        )
    has_failed_timing = status == "failed" and isinstance(result_doc.get("stage_timing_sha256"), str)
    if status != "succeeded" and not has_failed_timing:
        err = str(result_doc.get("error") or status)
        failure_kind, failure_diag = _typed_failure_fields(result_doc) if status == "failed" else (None, None)
        return LeafOutcome(
            status=status,
            summary=err,
            verdict=None,
            output_sha256=None,
            response_excerpt=None,
            needs_reconciliation=status in ("preparing", "running", "unknown"),
            error=err,
            failure_kind=failure_kind,
            failure_diagnostic=failure_diag,
        )
    return inspect_verified_leaf_outcome(
        ctx.state,
        LeafVerificationTarget(
            project_id=ticket.project,
            agent_run_id=ticket.agent_run_id,
            expected_input_digest=ticket.input_digest,
            role=ticket.leaf["role"],
            policy=RunVerificationPolicy(
                mode=ticket.mode,
                mcp_identity=_agent_receipts.mcp_identity(ticket.run_id, ticket.leaf["path"], ticket.round_num, ticket.grant_sha256),
                has_leaf_timeout_cap=ticket.leaf_cap_enforced,
                require_repo_view=ticket.require_repo_view,
                required_coverage=ticket.required_coverage,
                trial_review=ticket.trial_review,
                expected_trial_candidate=ticket.expected_trial_candidate,
                expected_trial_comparator=ticket.expected_trial_comparator,
            ),
        ),
    )


def _ticket_at_launch(ticket: DispatchTicket, started: float) -> DispatchTicket | None:
    if ticket.window_deadline is None:
        return ticket
    remaining = ticket.window_deadline - started
    if remaining <= 0:
        return None
    timeout = min(ticket.timeout, max(1, math.ceil(remaining))) if ticket.timeout is not None else None
    hard = min(remaining, ticket.hard_timeout_seconds)
    return replace(ticket, timeout=timeout, hard_timeout_seconds=hard,
                   inactivity_timeout=min(ticket.inactivity_timeout, max(1, math.ceil(hard))))


def _verify_launch_skills(ctx: ExecContext, ticket: DispatchTicket, stop_requested: Callable[[], bool]) -> None:
    if ticket.leaf_skill_manifest_digest is not None and not stop_requested():
        checked = workflow_definitions.inspect_manifest(ctx.run_dir / "manifest")
        if checked["digest"] != ticket.leaf_skill_manifest_digest:
            raise ValueError("Frozen shared Skill manifest differs from admission at launch")


def _capture_workspace_outcome(
    ctx: ExecContext,
    ticket: DispatchTicket,
    outcome: LeafOutcome,
    started: float,
    stop_fn: Callable[[], bool],
) -> LeafOutcome:
    interrupted = outcome.status != "succeeded"
    if ticket.workspace_dir is None or outcome.needs_reconciliation or outcome.status not in ("succeeded", "failed", "timed_out"):
        return outcome
    if interrupted and (stop_fn() or not outcome.launched):
        return outcome
    capture_deadline = time.monotonic() + max(0.0, ticket.hard_timeout_seconds - max(0.0, measure_tick(ctx.clock) - started))
    if ticket.window_deadline is not None and ctx.clock is None:
        capture_deadline = min(capture_deadline, ticket.window_deadline)
    if interrupted and capture_deadline <= time.monotonic():
        return outcome
    try:
        receipt, artifact = _workspace.capture_round_evidence(
            ctx.run_dir,
            ticket.workspace_dir,
            _workspace.CaptureRequest(
                instance=ticket.leaf["path"],
                agent_run_id=ticket.agent_run_id,
                round_num=ticket.round_num,
                baseline_head=ticket.workspace_baseline_head,
                slice_policy=ticket.slice_policy,
                round_start_head=ticket.round_start_head,
                evidence_drop_dir=ticket.round_evidence_dir,
                expected_identity=ticket.workspace_identity,
                expected_drop_identity=ticket.round_evidence_identity,
                deadline=capture_deadline,
                stop_requested=stop_fn,
                acceptance_command=None if interrupted else ticket.acceptance_command,
                interrupted_status=outcome.status if interrupted else None,
                strip_commit_subjects=ticket.strip_commit_subjects,
            ),
        )
        acc_check = receipt.get("acceptance_check")
        if isinstance(acc_check, dict) and acc_check.get("needs_reconciliation") is True:
            msg = f"Host acceptance_command cleanup is unconfirmed: {acc_check.get('reason')}"
            return LeafOutcome(
                status="failed", summary=msg, verdict=None, output_sha256=None,
                response_excerpt=None, needs_reconciliation=True, error=msg,
                workspace_receipt=receipt, workspace_artifact=artifact,
            )
        return replace(outcome, workspace_receipt=receipt, workspace_artifact=artifact)
    except _workspace.NoSurvivingWork:
        return outcome
    except _workspace.CaptureStoppedError as error:
        return LeafOutcome(
            status="cancelled", summary=str(error), verdict=None, output_sha256=None,
            response_excerpt=None, needs_reconciliation=True, error=str(error),
        )
    except _workspace.CaptureTimeoutError as error:
        reason = "leaf_timeout" if ticket.leaf_cap_enforced else "wall_timeout"
        return LeafOutcome(
            status="timed_out", summary=str(error), verdict=None, output_sha256=None,
            response_excerpt=None, needs_reconciliation=True, error=str(error), timeout_reason=reason,
        )
    except (OSError, ValueError) as error:
        msg = f"Host workspace capture failed after native completion: {error}"
        return LeafOutcome(
            status="failed", summary=msg, verdict=None, output_sha256=None,
            response_excerpt=None, needs_reconciliation=True, error=msg,
        )


def _dispatch_leaf_body(
    ctx: ExecContext,
    current_ticket: DispatchTicket,
    started: float,
    stop_fn: Callable[[], bool],
) -> LeafOutcome:
    if current_ticket.workspace_dir is not None:
        check_git = not _workspace.should_skip_candidate_git_for_acceptance(
            current_ticket.workspace_dir, current_ticket.acceptance_command,
        )
        try:
            _workspace.verify_workspace_identity(
                current_ticket.workspace_dir, current_ticket.workspace_identity, check_git_root=check_git,
            )
        except (OSError, ValueError) as error:
            return LeafOutcome(
                status="failed", summary=str(error), verdict=None, output_sha256=None,
                response_excerpt=None, error=str(error),
            )
    capture_ticket = current_ticket
    if current_ticket.capture_reserve_seconds:
        allowance = current_ticket.hard_timeout_seconds - current_ticket.capture_reserve_seconds
        if allowance <= 0:
            return LeafOutcome(status="timed_out", summary="No time left before workspace capture", verdict=None,
                               output_sha256=None, response_excerpt=None, timeout_reason="wall_timeout", launched=False)
        current_ticket = replace(
            current_ticket, hard_timeout_seconds=allowance, timeout=math.ceil(allowance),
            inactivity_timeout=min(current_ticket.inactivity_timeout, math.ceil(allowance)),
        )
    outcome = (
        tool_nodes.execute(ctx, current_ticket, stop_fn) if "capability" in current_ticket.leaf else
        _invoke_custom_runner(ctx, current_ticket, stop_fn)
        if ctx.leaf_runner is not None
        else _invoke_agent_backend(ctx, current_ticket, stop_fn)
    )
    return _capture_workspace_outcome(ctx, capture_ticket, outcome, started, stop_fn)


def execute_dispatch_unlocked(
    ctx: ExecContext,
    ticket: DispatchTicket,
    *,
    stop_requested: Callable[[], bool] | None = None,
) -> tuple[LeafOutcome, float]:
    """Run one pre-dispatched leaf OUTSIDE .state.lock so STOP and checkpoint edits never block."""

    def stop_fn() -> bool:
        return _store.stop_flag_present(ctx.run_dir) or (stop_requested is not None and stop_requested())

    try:
        _verify_launch_skills(ctx, ticket, stop_fn)
    except (OSError, ValueError) as error:
        return LeafOutcome(status="failed", summary=str(error), verdict=None, output_sha256=None,
                           response_excerpt=None, error=str(error)), 0.0
    if stop_fn():
        return (
            LeafOutcome(
                status="cancelled",
                summary="stopped before leaf dispatch",
                verdict=None,
                output_sha256=None,
                response_excerpt=None,
                error="stopped before leaf dispatch",
                launched=False,
            ),
            0.0,
        )
    started = measure_tick(ctx.clock)
    current_ticket = _ticket_at_launch(ticket, started)
    if current_ticket is None:
        reason = "leaf_timeout" if ticket.leaf_cap_enforced else "wall_timeout"
        error = f"Autopilot {ticket.hard_timeout_source} exhausted before leaf launch"
        return LeafOutcome(status="timed_out", summary=error, verdict=None, output_sha256=None,
                           response_excerpt=None, error=error, timeout_reason=reason, launched=False), 0.0
    hb_done, hb_worker = _start_heartbeat_worker(ctx, current_ticket, started, stop_fn)
    try:
        outcome = _dispatch_leaf_body(ctx, current_ticket, started, stop_fn)
    finally:
        hb_done.set()
        if hb_worker is not None:
            hb_worker.join(timeout=1.0)
    elapsed = max(0.0, measure_tick(ctx.clock) - started)
    if "capability" not in ticket.leaf and outcome.timeout_reason in ticket.timeout_sources:
        detail = f"{outcome.summary} ({ticket.timeout_sources[outcome.timeout_reason]})"
        outcome = replace(outcome, summary=detail, error=detail)
    return outcome, elapsed
