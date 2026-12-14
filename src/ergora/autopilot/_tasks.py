"""Compose leaf tasks and validate projected sections during reservation recovery."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import ergora.definitions.workflows as workflow_definitions
from ergora.autopilot import _grants, _projections, _routing, _task_context, _views, benchmark
from ergora.autopilot._rounds import incumbent_at, trial_slots
from ergora.autopilot.workspace import drops as ws_drops
from ergora.autopilot.workspace import identity as ws_identity

UPSTREAM_HEADING = "Completed Upstream Evidence:"
_WORKSPACE_ENV_HEADING = "Workspace Execution Environment:"


def _workspace_env_prefix_lines(run: dict[str, Any], leaf: dict[str, Any], dispatch_round: int) -> list[str]:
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
    experiment = []
    if slots := trial_slots(run):
        head, _ = incumbent_at(run, dispatch_round, slots)
        experiment = [
            f"- Working incumbent HEAD: {head}",
            "- Optionally put up to two brief planner leads in the JSON response array advisory_observations.",
        ]
        node = _task_context._round_node_states(run, dispatch_round).get(leaf["path"], {})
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
            f"{ws_drops.MAX_EVIDENCE_FILES} files / 8 MiB): {round_evidence_dir}"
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
    projection = _projections.effective_run_projection(run, leaf)
    opening = _task_context._opening_task(run, leaf, run["round"], live_dispatch=True)
    if projection.mode == _projections.PROJECTION_BLIND_PROBLEM_BRIEF:
        if "benchmark" in (run.get("config", {}).get("loop") or {}):
            raise ValueError(f"Projection mode 'blind_problem_brief' is incompatible with benchmark loop leaf {leaf['path']}")
        return opening
    lines = list(upstream or ())
    lines.extend(_workspace_task_lines(run, leaf, round_evidence_dir))
    if projection.mode == _projections.PROJECTION_REVIEWER_FACTUAL:
        lines.extend(_projections.render_factual_tail_lines(run, leaf))
        return _routing.LeafTask(opening.content + _task_context._task_bytes(lines), opening.shared_size, compact_sources=opening.compact_sources) if lines else opening
    advisories: list[dict[str, Any]] = list(run.get("advisory_blocker_handoffs") or ())
    if projection.strip_upstream_narrative:
        advisories = [item for item in advisories if _projections.feedback_note_visible_for_reviewer(item, run=run)]
    lines.extend(_projections.render_advisory_blocker_lines(advisories))
    notes = _projections.dispatch_notes(run, leaf)
    receipt_backed = "benchmark" in run.get("config", {}).get("loop", {})
    if receipt_backed:
        lines.extend(_benchmark_feedback_lines(run, diagnostic))
        notes = [note for note in notes if note["source"] != "loop-feedback"][-1:]
    if notes:
        lines.extend(["", _projections.FEEDBACK_HEADING])
        if guard := _projections.reviewer_feedback_guard(leaf, notes, run["round"], receipt_backed, run=run):
            lines.append(guard)
        lines.extend(f"- [round {note['round']} / {note['source']}] {note['note']}" for note in notes)
    if receipt_backed:
        lines.append(benchmark.trial_response_contract(leaf["role"]).decode())
    return _routing.LeafTask(opening.content + _task_context._task_bytes(lines), opening.shared_size, compact_sources=opening.compact_sources) if lines else opening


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
    opening = _task_context._opening_task(run, leaf, dispatch_round, attempt_run_id=attempt_run_id)
    if run["initial_context"].get("recalled_lessons") and not task.startswith(opening.content):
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
        )
        or _projections.has_attachment_exclusions(run, leaf_projection)
    )
    if (
        not run["initial_context"].get("evidence_files")
        and not _grants.spilled_evidence(run["initial_context"])
        and ("owner_clock" not in run or (isinstance(attempt, OpeningAttempt) and attempt.context_bound))
        and not needs_projection_opening
        and not _views.is_round_planner(run, leaf)
    ):
        return
    dispatch_round, attempt_run_id = _unpack_opening_attempt(attempt)
    opening = _dispatched_opening(task, run, leaf, dispatch_round, attempt_run_id=attempt_run_id)
    if leaf_projection.mode == _projections.PROJECTION_BLIND_PROBLEM_BRIEF:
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
    opening = _dispatched_opening(task, run, leaf, dispatch_round, attempt_run_id=attempt_run_id)
    if isinstance(attempt, OpeningAttempt) and attempt.shared_size is not None and attempt.shared_size != opening.shared_size:
        raise ValueError(f"Leaf {leaf['path']} frozen task differs from its opening header or operator evidence")
    expected_opening = opening.content
    projection = _projections.effective_run_projection(run, leaf)
    if projection.mode == _projections.PROJECTION_BLIND_PROBLEM_BRIEF:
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
) -> _routing.LeafTask:
    upstream, diagnostic, round_evidence_dir = context
    limit = run["config"]["budget"]["max_prompt_bytes"]
    path = leaf["path"]
    candidate_run = run
    task = build_leaf_task(
        candidate_run, leaf, upstream=upstream, diagnostic=diagnostic, round_evidence_dir=round_evidence_dir,
    )
    if candidate_run["initial_context"].get("recalled_lessons"):
        try:
            _routing._check_compiled_prompt_capacity(candidate_run, composition, path, (task, limit), run_dir=run_dir)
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
    while len(notes) > 1 and not _views.is_round_planner(run, leaf):
        try:
            _routing._check_compiled_prompt_capacity(candidate_run, composition, path, (task, limit), run_dir=run_dir)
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
        _routing._check_compiled_prompt_capacity(candidate_run, composition, path, (task, limit), run_dir=run_dir)
    except workflow_definitions.PromptCapacityError as error:
        actual_bytes = _routing._compiled_prompt_bytes(composition, path, task)
        eff_limit = _routing._effective_compiled_limit(run, path, run_dir=run_dir)
        sources = ", ".join(f"{dep} (Run {run['node_states'][dep]['last_run_id']})" for dep in leaf["depends_on"])
        detail = f" including upstream evidence from {sources}" if sources else ""
        if _views.is_round_planner(run, leaf):
            detail = " including the protected Experiment Ledger"
        raise workflow_definitions.PromptCapacityError(
            f"Autopilot leaf {path} cannot fit its complete prompt{detail} "
            f"(compiled {actual_bytes} UTF-8 bytes > {eff_limit} limit, shortfall {max(0, actual_bytes - eff_limit)} bytes): {error}"
        ) from error
    return _with_factual_tail_digest(candidate_run, leaf, task)
