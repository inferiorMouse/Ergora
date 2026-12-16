"""Resolve producer receipts and fit direct, spilled and transitive evidence."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import ergora.definitions.workflows as workflow_definitions
from ergora.agents import mcp_resources
from ergora.autopilot import (
    _agent_receipts,
    _feedback,
    _grants,
    _patches,
    _projections,
    _routing,
    _store,
    _task_context,
    _tasks,
    _views,
    benchmark,
)
from ergora.autopilot._types import ExecContext
from ergora.autopilot.workspace import capture as ws_capture
from ergora.autopilot.workspace import seal as ws_seal
from ergora.storage.assets import canonical_sha256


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
            _feedback._validate_required_flow_map_response(run, leaf, producer_leaf, nstate, ({}, None))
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
    original, reference = _feedback._original_upstream_evidence(
        ctx.state, run, producer_leaf, nstate, leaf["path"],
    )
    if required_flow_producer == path:
        task_digest = original.supplied_input["request"].get("task_sha256")
        _feedback._validate_required_flow_map_response(run, leaf, producer_leaf, nstate, (original.document, task_digest))
    rendered = (
        _projections.render_factual_upstream_entry(reference, path, run_id) if projection.strip_upstream_narrative
        else render_original_upstream(reference, original.document, producer_leaf["role"])
    )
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
        task = _tasks.build_leaf_task(_tasks._without_lessons(run), leaf, upstream=lines, diagnostic=diagnostic)
        return _routing._compiled_prompt_bytes(composition, leaf["path"], task)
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
    effective_limit = _routing._effective_compiled_limit(run, leaf["path"], run_dir=run_dir)
    shortfall = actual_bytes - effective_limit
    backend_detail = _routing._backend_overflow_detail(run, leaf["path"], actual_bytes, run_dir=run_dir)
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
    lines = ["", _tasks.UPSTREAM_HEADING]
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
            or not 0 < entry.response_bytes <= _grants.MAX_SPILLED_UPSTREAM_BYTES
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
    lines = ["", _tasks.UPSTREAM_HEADING]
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
    final_lines = ["", _tasks.UPSTREAM_HEADING]
    for idx, entry in enumerate(entries):
        if idx in spilled_indices:
            if entry.reference is None or entry.original is None or entry.response_text is None:
                raise RuntimeError("Spilled upstream entry requires reference, original record, and response text")
            spilled = _grants.register_spilled_upstream(ctx.run_dir, entry.reference, entry.response_text)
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
    effective_limit = _routing._effective_compiled_limit(run, leaf["path"], run_dir=ctx.run_dir)
    inline_lines = ["", _tasks.UPSTREAM_HEADING, *(line for entry in entries for line in entry.inline_lines)]
    if _compiled_upstream_bytes(run, leaf, inline_lines, diagnostic, composition) <= effective_limit:
        return inline_lines, []
    projection = _projections.effective_run_projection(run, leaf)
    can_spill = (
        not projection.strip_upstream_narrative
        and _agent_receipts.effective_leaf_mode(run["config"], leaf["path"], run=run) in ("task-mcp", "workspace-task-mcp")
        and ctx.leaf_runner is None
    )
    if not can_spill:
        actual, producer = _first_overflow_producer(run, leaf, entries, sizing, effective_limit)
        _raise_upstream_capacity_error(run, leaf, actual, producer, run_dir=ctx.run_dir)
    existing_external, _ = _views.leaf_read_grants(ctx.run_dir, run, leaf)
    max_new = mcp_resources.remaining_external_slots(existing_external or {})
    spilled_indices: set[int] = set()
    spilled_bytes = 0
    actual = _compiled_upstream_bytes(run, leaf, inline_lines, diagnostic, composition)
    for idx in _eligible_spill_candidates(entries):
        if len(spilled_indices) >= max_new:
            break
        if spilled_bytes + entries[idx].response_bytes > _grants.MAX_SPILLED_UPSTREAM_BYTES:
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
        ws_seal.verify_saved_workspace_capture_matches(
            f"upstream workspace capture for {producer_path}",
            nstate.get("workspace_receipt"),
            nstate.get("workspace_artifact"),
            ws_receipt,
            ws_artifact,
        )
    except ValueError as error:
        raise _routing.LeafAdmissionRejectionError(leaf_path, str(error)) from error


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
        raise _routing.LeafAdmissionRejectionError(leaf["path"], f"upstream workspace leaf {path} lacks last_run_id")
    saved_art = nstate.get("workspace_artifact")
    settled_sha = saved_art.get("sha256") if isinstance(saved_art, dict) else None
    if not isinstance(settled_sha, str) or not settled_sha:
        raise _routing.LeafAdmissionRejectionError(
            leaf["path"], f"upstream workspace artifact for {path} is missing its verified sha256 digest",
        )
    try:
        ws_receipt, ws_artifact = ws_seal.load_verified_round_capture(
            ctx.run_dir,
            instance=path,
            agent_run_id=producer_run_id,
            expected_round=nstate.get("completed_round"),
            expected_artifact_sha256=settled_sha,
        )
    except (OSError, ValueError) as error:
        raise _routing.LeafAdmissionRejectionError(
            leaf["path"], f"upstream workspace capture from {path} failed verification: {error}",
        ) from error
    _verify_node_workspace_receipt_matches(leaf["path"], path, nstate, ws_receipt, ws_artifact)
    projection = _projections.effective_run_projection(run, leaf)
    try:
        _patches.check_workspace_capture_exclusions_for_receipt(run, leaf, ws_receipt, projection)
    except ValueError as error:
        raise _routing.LeafAdmissionRejectionError(leaf["path"], str(error)) from error
    grant = (
        ws_artifact
        if _agent_receipts.effective_leaf_mode(run["config"], leaf["path"], run=run) in ("task-mcp", "workspace-task-mcp") and ctx.leaf_runner is None
        else None
    )
    return ws_capture.render_workspace_receipt_lines(
        ws_receipt, strip_commit_subjects=projection.strip_upstream_narrative,
    ), grant


def _attach_transitive_workspace_grants(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    by_path: dict[str, dict[str, Any]],
    accum: tuple[list[dict[str, str]], list[dict[str, Any]]],
) -> None:
    references, workspace_artifacts = accum
    seen_refs = {item["instance"] for item in references}
    for ancestor in _task_context._transitive_workspace_ancestors(run, leaf, by_path):
        anc_path = ancestor["path"]
        nstate = run["node_states"].get(anc_path)
        if nstate is None or nstate["status"] != "completed":
            raise _routing.LeafAdmissionRejectionError(leaf["path"], f"has no completed upstream workspace evidence from {anc_path}")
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
        raise _routing.LeafAdmissionRejectionError(leaf["path"], f"has no completed upstream evidence from {path}")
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


def _benchmark_diagnostics(ctx, run, leaf, benchmark_receipts):
    if "benchmark" in run["config"].get("loop", {}):
        for producer in benchmark.diagnostic_producers(run, leaf["path"]):
            path = producer["path"]
            if path not in benchmark_receipts:
                benchmark_receipts[path], _ = _feedback._original_upstream_evidence(
                    ctx.state, run, producer, run["node_states"][path], leaf["path"],
                )
    return _task_context._benchmark_diagnostic_context(run, leaf["path"], benchmark_receipts)


def format_upstream_evidence(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    *,
    composition: dict[str, Any] | None = None,
) -> tuple[list[str], list[dict[str, str]], dict, list[dict[str, Any]], list[dict[str, Any]]]:
    projection = _projections.effective_run_projection(run, leaf)
    by_path = {item["path"]: item for item in run["leaves"]}
    required_flow_producer = _feedback._check_required_flow_map_producer(run, leaf, by_path)
    dependencies: list[str] = list(leaf.get("depends_on", ()))
    if required_flow_producer is not None and required_flow_producer not in dependencies:
        raise _feedback.FlowMapBlockError(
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
            raise _routing.LeafAdmissionRejectionError(leaf["path"], f"has no completed upstream evidence from {path}")
        entry, ws_grant = _collect_direct_upstream_entry(
            ctx, run, leaf, by_path[path], (projection, required_flow_producer),
        )
        entries.append(entry)
        if ws_grant is not None:
            workspace_artifacts.append(ws_grant)
        validated_flow_map = validated_flow_map or required_flow_producer == path
        if entry.reference is not None:
            references.append(entry.reference)
        if entry.original is not None:
            benchmark_receipts[path] = entry.original
    if required_flow_producer is not None and not validated_flow_map:
        raise _feedback.FlowMapBlockError(
            f"Autopilot leaf {leaf['path']} did not verify required FlowMap producer {required_flow_producer}",
            reason="unverified-producer",
            producer=None,
        )
    if projection.mode == _projections.PROJECTION_BLIND_PROBLEM_BRIEF:
        if "benchmark" in (run.get("config", {}).get("loop") or {}):
            raise ValueError(f"Projection mode 'blind_problem_brief' is incompatible with benchmark loop leaf {leaf['path']}")
        return [], references, {}, [], []
    _attach_transitive_workspace_grants(ctx, run, leaf, by_path, (references, workspace_artifacts))
    diagnostic = _benchmark_diagnostics(ctx, run, leaf, benchmark_receipts)
    lines, spilled = _fit_upstream_entries(ctx, run, leaf, entries, (diagnostic, composition))
    return lines, references, diagnostic, spilled, workspace_artifacts
