"""Compose leaf tasks and validate projected sections during reservation recovery."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import ergora.definitions.workflows as workflow_definitions
from ergora.autopilot.attempts import _agent_receipts, _routing
from ergora.autopilot.inputs import _grants, _views
from ergora.autopilot.policy import benchmark
from ergora.autopilot.prompts import _task_context
from ergora.autopilot.state import _projections, external_ops
from ergora.autopilot.state._rounds import incumbent_at, trial_slots
from ergora.autopilot.workspace.execution import drops as ws_drops
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.execution import capabilities

UPSTREAM_HEADING = "Completed Upstream Evidence:"
_WORKSPACE_ENV_HEADING = "Workspace Execution Environment:"
_RETRY_DIAGNOSTIC_HEADING = "Retry Failure Diagnostic:"
_RETRY_DIAGNOSTIC_PREFIX = "- Retry Diagnostic: "
_MAX_RETRY_REASON_CHARS = 200


def _uses_workspace_shell(run: dict, leaf: dict) -> bool:
    # Only workspace launchers inherit the writer's environment. Isolated
    # Antigravity task-mcp resets PATH and has no authorized shell.
    route = _routing._selected_route(run, leaf["path"]) or {}
    return (_projections.mode_b_actor(run, leaf)
            and route.get("mode", "workspace-task-mcp") == "workspace-task-mcp")


def freeze_host_workbench(run: dict, leaf: dict) -> None:
    """Probe only for a shell-authorized actor, before initial sizing and dispatch."""
    if not _uses_workspace_shell(run, leaf):
        return
    admission = run["admission"]
    if "host_workbench" not in admission:
        admission["host_workbench"] = capabilities.probe_host_workbench(
            run["config"]["workspace_dir"], os.environ.get("TMPDIR"), launcher_path=os.pathsep.join(os.get_exec_path()),
        )


def _workspace_env_prefix_lines(run: dict[str, Any], leaf: dict[str, Any], dispatch_round: int) -> list[str]:
    # A factual input projection can restrict history without revoking the writer's grant.
    if not ws_identity.workspace_authorized(run["config"], leaf):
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
    workbench = run.get("admission", {}).get("host_workbench") if _uses_workspace_shell(run, leaf) else None
    experiment = []
    if slots := trial_slots(run):
        head, _ = incumbent_at(run, dispatch_round, slots)
        command = (run.get("admission") or {}).get("acceptance_command") or {}
        experiment = [
            f"- Working incumbent HEAD: {head}",
            ("- The pinned verifier must confirm a matched gain for independent review."
             if "verifier_sha256" in command else
             "- No pinned measurement verifier is admitted. Results are unverified and cannot advance the incumbent."),
        ]
        if run["admission"].get("measurement_contract"):
            experiment.append(
                '- To spend a shot, return in artifacts.response {"measure_request":{"candidate_commit":"<full HEAD>",'
                '"configuration_ref":"<frozen key>","purpose":"trial"}}. A trial returns to you. Use "milestone" for blind review. '
                'Finish exploration by returning normally on the clean incumbent.'
            )
    node = _task_context._round_node_states(run, dispatch_round).get(leaf["path"], {})
    if sample := node.get("campaign_time"):
        parts.extend(f"{key}={sample[key]:.3f}" for key in sorted(sample))
    return [
        "",
        _WORKSPACE_ENV_HEADING,
        f"- Workspace Directory: {ws}",
        f"- Baseline Git HEAD: {base_head or '(not a git repository)'}",
        f"- Execution Budget: {', '.join(parts)}",
        '- To pause for an existing external job, return artifacts.response JSON '
        '{"external_wait":{"provider":"<slug>","external_handle":"<job id>","summary":"<status>",'
        '"resume_hint":"<optional hypothesis and ruled-out paths>"}}. This records a known handle only. '
        'Obtain authorization and record intent before sending a new operation.',
        *experiment,
        *(capabilities.render_host_workbench_lines(workbench) if workbench else []),
    ]


def _active_retry_context(run: dict[str, Any], leaf: dict[str, Any]) -> tuple[dict[str, Any], str, str] | None:
    node = (run.get("node_states") or {}).get(leaf["path"])
    retry_ctx = node.get("retry_context") if isinstance(node, dict) else None
    if not isinstance(retry_ctx, dict) or retry_ctx.get("round") != run.get("round"):
        return None
    prev_id = str(retry_ctx.get("previous_run_id") or "unknown")
    reason = " ".join(str(retry_ctx.get("reason") or "failed").splitlines()).strip()[:_MAX_RETRY_REASON_CHARS]
    return retry_ctx, prev_id, reason


def _workspace_retry_context_line(run: dict[str, Any], leaf: dict[str, Any]) -> str | None:
    active = _active_retry_context(run, leaf)
    if active is None:
        return None
    retry_ctx, prev_id, reason = active
    prev_head = retry_ctx.get("previous_start_head") or "(unborn)"
    curr_head = retry_ctx.get("current_head") or "(unborn)"
    is_wait = retry_ctx.get("failure_kind") == external_ops.EXTERNAL_WAIT_RESOLVED
    noun = "external wait attempt" if is_wait else "failed attempt"
    changed = f" [HEAD CHANGED since {noun} started]" if retry_ctx.get("head_changed") else ""
    return (
        f"- Retry Context: resuming round {run['round']} after {noun} {prev_id} "
        f"({reason}; previous_start_head={prev_head}, current_head={curr_head}{changed}); "
        "inspect git status, git diff, and existing workspace WIP before editing to preserve valid progress."
    )


def _continuation_line(run, leaf, context, *, compact=False):
    diag = context["failure_diagnostic"]
    node = run["node_states"][leaf["path"]]
    admission = run.get("admission") or {}
    inputs = node.get("verifier_inputs") or {}
    contract = (inputs.get("contract") or run.get("revised_contract") or admission.get("measurement_contract")
                or admission.get("acceptance_command"))
    latest = inputs.get("receipt") or next((
        ref for row in (run, *reversed(run.get("round_history", ())))
        if (ref := (row["trial_measurements"][-1]["measurement_ref"] if row.get("trial_measurements")
                    else (row.get("settlement") or {}).get("measurement_sha256")))
    ), None)
    data = {
        "op_id": diag.get("op_id"), "operation": f"{diag.get('provider')}:{diag.get('external_handle')}",
        "previous_attempt": context.get("previous_run_id"), "paused_head": diag.get("paused_head"),
        "active_contract": contract, "latest_measurement": latest, "budget": node.get("campaign_time"),
        **{key: diag[key] for key in ("resume_hint", "resume_hint_ref", "note", "active_hypothesis", "ruled_out") if key in diag},
    }
    if resume := node.get("resume_handle"):
        if prior := (node.get("wait_evidence") or {}).get("prior_resolutions"):
            data["prior_resolutions"] = prior
        data["resume_ref"] = {"uri": "continuation/resume.json", "sha256": resume["sha256"], "size": resume["size_bytes"]}
        if diag.get("note_sha256"):
            data["operator_resolution_sha256"] = diag["note_sha256"]
        if compact:
            # Operator resolutions remain inline. The complete original hint, including
            # structured hypotheses and ruled-out directions, stays addressable by digest.
            data.pop("resume_hint", None)
    if catalog := node.get("experiment_catalog"):
        data["evidence_ref"] = {"uri": "experiments", "sha256": catalog["sha256"]}
    if context.get("failure_kind") != external_ops.EXTERNAL_WAIT_RESOLVED:
        data["failure_kind"] = context.get("failure_kind")
    return _RETRY_DIAGNOSTIC_PREFIX + json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _retry_diagnostic_line(run: dict[str, Any], leaf: dict[str, Any]) -> str | None:
    active = _active_retry_context(run, leaf)
    if active is None:
        return None
    retry_ctx, prev_id, reason = active
    kind = retry_ctx.get("failure_kind")
    diag = retry_ctx.get("failure_diagnostic")
    if ws_identity.workspace_authorized(run["config"], leaf) and not kind and not diag:
        return None
    if isinstance(diag, dict) and (kind == external_ops.EXTERNAL_WAIT_RESOLVED or (diag.get("op_id") and diag.get("paused_head"))):
        return _continuation_line(run, leaf, retry_ctx)
    if kind in _agent_receipts.FORMAT_FAILURE_KINDS and isinstance(diag, dict):
        parts = [f"{k}={diag[k]}" for k in ("field", "reason", "line", "column", "limit", "actual") if diag.get(k) is not None]
        detail = ", ".join(parts) if parts else reason
        text = f"previous attempt {prev_id} failed {kind} ({detail})"
    elif isinstance(kind, str) and kind:
        text = f"previous attempt {prev_id} failed {kind} ({reason})"
    else:
        text = f"retrying round {run['round']} after failed attempt {prev_id} ({reason})"
    return _RETRY_DIAGNOSTIC_PREFIX + " ".join(text.splitlines()).strip()


def _compact_retry_line(run, leaf):
    active = _active_retry_context(run, leaf)
    if active is None or active[1] == "unknown":
        raise _routing.LeafPromptCapacityError(leaf["path"], "Cannot bind compact retry to a previous attempt")
    context, previous, reason = active
    kind = context.get("failure_kind") or "failed"
    diagnostic = context.get("failure_diagnostic") or {}
    if kind == external_ops.EXTERNAL_WAIT_RESOLVED or (diagnostic.get("op_id") and diagnostic.get("paused_head")):
        return _continuation_line(run, leaf, context, compact=True)
    prefix = f"{_RETRY_DIAGNOSTIC_PREFIX}attempt={previous} failure_kind={kind} "
    detail = reason.encode()[:24].decode(errors="ignore")
    if kind in _agent_receipts.FORMAT_FAILURE_KINDS:
        detail = " ".join(str(diagnostic[k]) for k in ("field", "reason") if k in diagnostic)
        if "line" in diagnostic and "column" in diagnostic:
            detail += f" at {diagnostic['line']}:{diagnostic['column']}"
    line = prefix + detail
    if len(_task_context._task_bytes(["", _RETRY_DIAGNOSTIC_HEADING, line])) > 256 or len(line.splitlines()) != 1:
        raise _routing.LeafPromptCapacityError(leaf["path"], "Invalid or oversized retry identity")
    return line


def _retry_diagnostic_lines(run: dict[str, Any], leaf: dict[str, Any]) -> list[str]:
    line = _retry_diagnostic_line(run, leaf)
    return ["", _RETRY_DIAGNOSTIC_HEADING, line] if line else []


def _workspace_task_lines(run: dict[str, Any], leaf: dict[str, Any], round_evidence_dir: Path | None) -> list[str]:
    ws_lines = _workspace_env_prefix_lines(run, leaf, run["round"])
    if not ws_lines:
        return []
    if round_evidence_dir is not None:
        ws_lines.append(
            f"- Round Evidence Drop Directory (raw results here, commentary in notes/, "
            f"up to {ws_drops.MAX_EVIDENCE_FILES} files / 8 MiB): {round_evidence_dir}"
        )
    if retry_line := _workspace_retry_context_line(run, leaf):
        ws_lines.append(retry_line)
    return ws_lines


def _benchmark_feedback_lines(run: dict[str, Any], diagnostic: dict | None) -> list[str]:
    lines = ["", _projections.FEEDBACK_HEADING, _task_context._benchmark_context(run, diagnostic or {})]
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
) -> _routing.LeafTask:
    return _compose_leaf_task(run, leaf, (upstream, diagnostic, round_evidence_dir), compact=False)


def _spilled_input_bytes(run: dict[str, Any], leaf: dict[str, Any]) -> int:
    ctx = run.get("initial_context") or {}
    projection = _projections.effective_run_projection(run, leaf)
    total = 0
    for item in _grants.spilled_context(ctx, leaf):
        if _projections.attachment_entry_visible_for_leaf(run, leaf, item, projection=projection):
            total += int((item.get("handle") or {}).get("size_bytes") or 0)
    for item in _grants.spilled_evidence(ctx):
        if _projections.attachment_entry_visible_for_leaf(run, leaf, item, projection=projection):
            total += int(item.get("size") or (item.get("handle") or {}).get("size_bytes") or 0)
    return total


def _compose_leaf_task(run, leaf, context, *, compact) -> _routing.LeafTask:
    upstream, diagnostic, round_evidence_dir = context
    projection = _projections.effective_run_projection(run, leaf)
    opening = _task_context._opening_task(run, leaf, run["round"], live_dispatch=True)
    spilled = _spilled_input_bytes(run, leaf)
    if projection.mode in _projections._BLIND_PROJECTION_MODES:
        if "benchmark" in (run.get("config", {}).get("loop") or {}):
            raise ValueError(f"Projection mode {projection.mode!r} is incompatible with benchmark loop leaf {leaf['path']}")
        return replace(opening, spilled_bytes=spilled)
    lines: list[str] = []
    tail_spans: list[tuple[str, int]] = []
    has_prior = False

    def emit(section: str, chunk: list[str]) -> None:
        nonlocal has_prior
        has_prior = _task_context._append_section_lines(lines, tail_spans, section, chunk, has_prior=has_prior)

    emit("evidence", list(upstream or ()))
    emit("workbench", _workspace_task_lines(run, leaf, round_evidence_dir))
    diag_lines = ["", _RETRY_DIAGNOSTIC_HEADING, _compact_retry_line(run, leaf)] if compact else _retry_diagnostic_lines(run, leaf)
    diag_sha = hashlib.sha256(_task_context._task_bytes(diag_lines)).hexdigest() if diag_lines else None
    emit("retry", diag_lines)
    if projection.mode == _projections.PROJECTION_REVIEWER_FACTUAL:
        emit("projection_checklist", list(_projections.render_factual_tail_lines(run, leaf)))
        if not lines:
            return replace(opening, spilled_bytes=spilled)
        tail_spans.append(("framing", 1))
        return _routing.LeafTask(
            opening.content + _task_context._task_bytes(lines),
            opening.shared_size,
            compact_sources=opening.compact_sources,
            retry_diagnostic_sha256=diag_sha,
            section_spans=(*opening.section_spans, *tail_spans),
            spilled_bytes=spilled,
        )
    advisories: list[dict[str, Any]] = list(run.get("advisory_blocker_handoffs") or ())
    if projection.strip_upstream_narrative:
        advisories = [item for item in advisories if _projections.feedback_note_visible_for_reviewer(item, run=run)]
    emit("feedback", list(_projections.render_advisory_blocker_lines(advisories)))
    notes = _projections.dispatch_notes(run, leaf)
    receipt_backed = ("benchmark" in run.get("config", {}).get("loop", {})
                      and leaf["path"] in {item["path"] for item in benchmark.run_slots(run)[1:]})
    if receipt_backed:
        emit("feedback", _benchmark_feedback_lines(run, diagnostic))
        notes = [note for note in notes if note["source"] != "loop-feedback" or _projections.binding_note(note)]
    if notes:
        emit("feedback", ["", _projections.FEEDBACK_HEADING, *(f"- [round {note['round']} / {note['source']}] {note['note']}" for note in notes)])
    if receipt_backed:
        emit("feedback", [benchmark.trial_response_contract(leaf["role"]).decode()])
    if not lines:
        return replace(opening, spilled_bytes=spilled)
    tail_spans.append(("framing", 1))
    return _routing.LeafTask(
        opening.content + _task_context._task_bytes(lines),
        opening.shared_size,
        compact_sources=opening.compact_sources,
        retry_diagnostic_sha256=diag_sha,
        section_spans=(*opening.section_spans, *tail_spans),
        spilled_bytes=spilled,
    )


def _without_lessons(run):
    return {**run, "_omit_optional_advice": True}


def _without_retry_diagnostic(run: dict[str, Any], leaf_path: str) -> dict[str, Any]:
    states = dict(run.get("node_states") or {})
    node = dict(states.get(leaf_path) or {})
    retry_ctx = node.get("retry_context")
    if isinstance(retry_ctx, dict):
        cleaned = {k: v for k, v in retry_ctx.items() if k not in ("failure_kind", "failure_diagnostic")}
        node["retry_context"] = cleaned
        states[leaf_path] = node
    return {**run, "node_states": states}


def _dispatched_opening(
    task,
    run,
    leaf,
    dispatch_round,
    *,
    attempt_run_id: str | None = None,
):
    opening = _task_context._opening_task(run, leaf, dispatch_round, attempt_run_id=attempt_run_id)
    if _projections.mode_b_actor(run, leaf) and not task.startswith(opening.content):
        # Optional advice can be omitted when the original upstream receipts fill the prompt.
        return _task_context._opening_task(_without_lessons(run), leaf, dispatch_round, attempt_run_id=attempt_run_id)
    return opening


@dataclass(frozen=True, slots=True)
class OpeningAttempt:
    """Identifies a dispatched round and optional attempt run_id for host-projected opening verification."""

    dispatch_round: int
    attempt_run_id: str | None = None
    shared_size: int | None = None
    context_bound: bool = False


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
    leaf_projection = _projections.effective_run_projection(run, leaf)
    needs_projection_opening = (
        leaf_projection.mode in (
            _projections.PROJECTION_REVIEWER_FACTUAL,
            _projections.PROJECTION_BLIND_PROBLEM_BRIEF,
            _projections.PROJECTION_FACT_RICH_NARRATIVE_BLIND,
        )
        or _projections.has_attachment_exclusions(run, leaf_projection)
    )
    if (
        not run["initial_context"].get("evidence_files")
        and not _grants.spilled_evidence(run["initial_context"])
        and ("owner_clock" not in run or (isinstance(attempt, OpeningAttempt) and attempt.context_bound))
        and not needs_projection_opening
        and not _projections.admitted_problem_brief(run)
        and not _projections.leaf_acceptance_checklist(run, leaf)
        and not _views.receives_trial_ledger(run, leaf)
        and not _views.is_pre_writer_workspace_reader(run, leaf)
    ):
        return
    dispatch_round, attempt_run_id = _unpack_opening_attempt(attempt)
    opening = _dispatched_opening(task, run, leaf, dispatch_round, attempt_run_id=attempt_run_id)
    if leaf_projection.mode in _projections._BLIND_PROJECTION_MODES:
        if request.get("shared_task_bytes") != opening.shared_size or task != opening.content:
            raise ValueError(f"Leaf {leaf['path']} blind frozen task differs from its host-projected opening brief")
        return
    if request.get("shared_task_bytes") != opening.shared_size or (
        task != opening.content and not task.startswith(opening.content + b"\n")
    ):
        raise ValueError(f"Leaf {leaf['path']} frozen task differs from its opening header or operator evidence")


def _strip_retry_diagnostic_prefix(
    tail: bytes, run: dict[str, Any], leaf: dict[str, Any], dispatch_round: int, attempt_run_id: str | None,
) -> bytes:
    diag_prefix = _task_context._task_bytes(["", _RETRY_DIAGNOSTIC_HEADING])
    has_block = tail.startswith(diag_prefix + _RETRY_DIAGNOSTIC_PREFIX.encode("utf-8"))
    if isinstance(attempt_run_id, str) and attempt_run_id:
        by_attempt = run.get("dispatched_retry_diagnostics_by_attempt")
        if "dispatched_retry_diagnostics_by_attempt" in run and not isinstance(by_attempt, dict):
            raise ValueError(f"Leaf {leaf['path']} has corrupted dispatched_retry_diagnostics_by_attempt map")
        expected_sha = by_attempt.get(attempt_run_id) if isinstance(by_attempt, dict) else None
        if expected_sha is None:
            return tail
        if not has_block or not isinstance(expected_sha, str):
            raise ValueError(f"Leaf {leaf['path']} frozen retry diagnostic differs from its recorded attempt binding")
        line, sep, rest = tail[len(diag_prefix):].partition(b"\n")
        if not sep or hashlib.sha256(diag_prefix + line + b"\n").hexdigest() != expected_sha:
            raise ValueError(f"Leaf {leaf['path']} frozen retry diagnostic differs from its recorded attempt binding")
        return rest
    if not has_block or dispatch_round != run.get("round"):
        return tail
    expected_diag = _retry_diagnostic_line(run, leaf)
    if expected_diag is None:
        return tail
    expected_block = _task_context._task_bytes(["", _RETRY_DIAGNOSTIC_HEADING, expected_diag])
    if tail.startswith(expected_block):
        return tail[len(expected_block):]
    # The compact continuation also has a structured JSON body. Compare the
    # complete reconstruction, including its authenticated overflow reference.
    compact = _task_context._task_bytes(["", _RETRY_DIAGNOSTIC_HEADING, _compact_retry_line(run, leaf)])
    return tail[len(compact):] if tail.startswith(compact) else tail


def verify_leaf_task_prefix(
    task: bytes,
    run: dict[str, Any],
    leaf: dict[str, Any],
    attempt: int | OpeningAttempt,
    upstream: list[str],
) -> None:
    """Check the generated bytes at their original position, leaving round notes opaque."""
    dispatch_round, attempt_run_id = _unpack_opening_attempt(attempt)
    opening = _dispatched_opening(task, run, leaf, dispatch_round, attempt_run_id=attempt_run_id)
    if isinstance(attempt, OpeningAttempt) and attempt.shared_size is not None and attempt.shared_size != opening.shared_size:
        raise ValueError(f"Leaf {leaf['path']} frozen task differs from its opening header or operator evidence")
    expected_opening = opening.content
    projection = _projections.effective_run_projection(run, leaf)
    if projection.mode in _projections._BLIND_PROJECTION_MODES:
        if upstream or task != expected_opening:
            raise ValueError(f"Leaf {leaf['path']} blind frozen task differs from its host-projected opening brief")
        return
    expected = expected_opening + (_task_context._task_bytes(upstream) if upstream else b"")
    ws_lines = _workspace_env_prefix_lines(run, leaf, dispatch_round)
    if ws_lines:
        expected += _task_context._task_bytes(ws_lines)
    if not task.startswith(expected):
        raise ValueError(f"Leaf {leaf['path']} frozen task differs from its generated parameters or upstream evidence")
    tail = task[len(expected):]
    if ws_lines and tail.startswith(b"- Round Evidence Drop Directory ("):
        _, _, tail = tail.partition(b"\n")
    if ws_lines and tail.startswith(b"- Retry Context: "):
        _, _, tail = tail.partition(b"\n")
    tail = _strip_retry_diagnostic_prefix(tail, run, leaf, dispatch_round, attempt_run_id)
    if tail and not tail.startswith((_task_context._task_bytes(["", _projections.ADVISORY_HEADING]), _task_context._task_bytes(["", _projections.FEEDBACK_HEADING]))):
        raise ValueError(f"Leaf {leaf['path']} frozen task differs from its generated parameters or upstream evidence")
    if projection.mode == _projections.PROJECTION_REVIEWER_FACTUAL:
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


def _with_factual_tail_digest(candidate_run: dict[str, Any], leaf: dict[str, Any], task: _routing.LeafTask) -> _routing.LeafTask:
    projection = _projections.effective_run_projection(candidate_run, leaf)
    delivered = _task_context._delivered_lesson_handles(candidate_run, leaf, projection)
    if projection.mode != _projections.PROJECTION_REVIEWER_FACTUAL:
        return replace(task, delivered_lessons=delivered)
    return replace(task, factual_tail_sha256=_projections.factual_tail_sha256(candidate_run, leaf), delivered_lessons=delivered)


def _fit_retry_diagnostic(run, composition, leaf, context, sizing):
    """Use identical attempt-bound bytes when sizing evidence and staging the final task."""
    task, limit = sizing
    path = leaf["path"]
    retry = (run.get("node_states") or {}).get(path, {}).get("retry_context") or {}
    if not task.retry_diagnostic_sha256 or _routing._compiled_prompt_bytes(composition, path, task) <= limit:
        return run, task
    compact = _compose_leaf_task(run, leaf, context, compact=True)
    diagnostic = retry.get("failure_diagnostic") or {}
    if retry.get("failure_kind") == external_ops.EXTERNAL_WAIT_RESOLVED or (diagnostic.get("op_id") and diagnostic.get("paused_head")):
        return run, compact
    # Only a workspace retry has another independently bound attempt identity.
    origin = run["node_states"][path].get("retry_origin") or {}
    if (ws_identity.workspace_authorized(run["config"], leaf) and origin.get("last_run_id") == retry["previous_run_id"]
            and _routing._compiled_prompt_bytes(composition, path, compact) > limit):
        trimmed = _without_retry_diagnostic(run, path)
        return trimmed, _compose_leaf_task(trimmed, leaf, context, compact=False)
    return run, compact


def _fit_leaf_task(
    run: dict[str, Any],
    composition: dict[str, Any],
    leaf: dict[str, Any],
    context: tuple[list[str], dict[str, Any], Path | None],
    *,
    run_dir: Path | None = None,
) -> _routing.LeafTask:
    upstream, diagnostic, round_evidence_dir = context
    limit = run["config"]["budget"]["max_prompt_bytes"]
    path = leaf["path"]
    dropped: list[str] = []
    nstate = run["node_states"].get(path)
    if isinstance(nstate, dict):
        nstate.pop("prompt_drops", None)

    def _finish(fitted_run: dict[str, Any], fitted_task: _routing.LeafTask) -> _routing.LeafTask:
        if dropped and isinstance(nstate, dict):
            nstate["prompt_drops"] = sorted(set(dropped))
        return _with_factual_tail_digest(fitted_run, leaf, fitted_task)

    candidate_run = run
    task = build_leaf_task(
        candidate_run, leaf, upstream=upstream, diagnostic=diagnostic, round_evidence_dir=round_evidence_dir,
    )
    if _projections.mode_b_actor(candidate_run, leaf):
        try:
            _routing._check_compiled_prompt_capacity(candidate_run, composition, path, (task, limit), run_dir=run_dir)
            return _finish(candidate_run, task)
        except workflow_definitions.PromptCapacityError:
            if isinstance(nstate, dict) and nstate.pop("sibling_pointers", None) is not None:
                dropped.append("sibling_pointers")
            dropped.append("lessons")
            candidate_run = _without_lessons(candidate_run)
            task = build_leaf_task(
                candidate_run,
                leaf,
                upstream=upstream,
                diagnostic=diagnostic,
                round_evidence_dir=round_evidence_dir,
            )
    for reduced in _projections.reduced_feedback(candidate_run, leaf):
        try:
            _routing._check_compiled_prompt_capacity(candidate_run, composition, path, (task, limit), run_dir=run_dir)
            return _finish(candidate_run, task)
        except workflow_definitions.PromptCapacityError:
            if "feedback" not in dropped:
                dropped.append("feedback")
            candidate_run = reduced
            task = build_leaf_task(
                candidate_run,
                leaf,
                upstream=upstream,
                diagnostic=diagnostic,
                round_evidence_dir=round_evidence_dir,
            )
    eff_limit = _routing._effective_compiled_limit(run, path, run_dir=run_dir)
    before_retry_run = candidate_run
    candidate_run, task = _fit_retry_diagnostic(
        candidate_run, composition, leaf, context, (task, eff_limit),
    )
    if candidate_run is not before_retry_run:
        dropped.append("retry_diagnostic")
    try:
        _routing._check_compiled_prompt_capacity(candidate_run, composition, path, (task, limit), run_dir=run_dir)
    except workflow_definitions.PromptCapacityError as error:
        actual_bytes = _routing._compiled_prompt_bytes(composition, path, task)
        sources = ", ".join(f"{dep} (Run {run['node_states'][dep]['last_run_id']})" for dep in leaf["depends_on"])
        detail = f" including upstream evidence from {sources}" if sources else ""
        if _views.receives_trial_ledger(run, leaf):
            detail = " including the protected Experiment Ledger"
        if any(_projections.binding_note(note) for note in _projections.dispatch_notes(candidate_run, leaf)):
            detail += " including binding guidance or unresolved blockers"
        raise _routing.LeafPromptCapacityError(
            path,
            f"Autopilot leaf {path} cannot fit its complete prompt{detail} "
            f"(compiled {actual_bytes} UTF-8 bytes > {eff_limit} limit, shortfall {max(0, actual_bytes - eff_limit)} bytes): {error}",
            measured_bytes=actual_bytes,
            limit_bytes=eff_limit,
        ) from error
    return _finish(candidate_run, task)
