"""Human checkpoint resolution, expiry, acceptance reports, and decision transitions."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ergora.agents import workflow_tools
from ergora.autopilot import (
    _agent_receipts,
    _events,
    _receipts,
    _store,
    benchmark,
    experiment_cards,
    profiles,
    tool_nodes,
)
from ergora.autopilot._rounds import revision_leaves
from ergora.autopilot._types import (
    AutopilotConflictError,
    CheckpointOptions,
    ClockFn,
    EventCallback,
    ExecContext,
    current_epoch,
    format_epoch,
)
from ergora.graph.loop import LoopNode
from ergora.storage.assets import canonical_sha256, decode_record, read_raw, write_immutable_record
from ergora.storage.state import now


def resolve_checkpoint_target(target: str, leaves: list[dict[str, Any]]) -> str:
    """Resolve a full leaf path, unique suffix (e.g. ``kernel/assess``), or ``final_accept``."""
    canonical = profiles.validate_checkpoint_target(target)
    if canonical == profiles.FINAL_ACCEPT_GATE:
        return canonical
    paths = [leaf["path"] for leaf in leaves]
    if canonical in paths:
        return canonical
    exact_short = [leaf["path"] for leaf in leaves if leaf["short_path"] == canonical]
    if len(exact_short) == 1:
        return exact_short[0]
    suffix_matches = [path for path in paths if path.endswith("/" + canonical)]
    if len(suffix_matches) == 1:
        return suffix_matches[0]
    if len(suffix_matches) > 1:
        raise ValueError(f"Ambiguous checkpoint target {target!r}; matches: {', '.join(suffix_matches)}")
    valid = ", ".join([*(leaf["short_path"] for leaf in leaves), profiles.FINAL_ACCEPT_GATE])
    raise ValueError(f"Unknown checkpoint target {target!r}; valid targets: {valid}")


def resolve_checkpoint_map(
    raw_checkpoints: dict[str, dict[str, str]],
    leaves: list[dict[str, Any]],
) -> dict[str, dict[str, str]]:
    resolved: dict[str, dict[str, str]] = {}
    origins: dict[str, str] = {}
    for target, spec in raw_checkpoints.items():
        canonical = resolve_checkpoint_target(target, leaves)
        normalized = dict(spec)
        if canonical in resolved and resolved[canonical] != normalized:
            raise ValueError(
                f"Conflicting checkpoint policies for {canonical!r} from {origins[canonical]!r} and {target!r}"
            )
        resolved[canonical] = normalized
        origins[canonical] = target
    return resolved


def gate_for_leaf(run: dict[str, Any], leaf_path: str) -> dict[str, str]:
    specific = run["checkpoints"].get(leaf_path)
    if specific is not None:
        return specific
    return {"mode": run["config"]["default_gate"], "when": "before"}


def external_action(run: dict, leaf: dict) -> bool:
    binding = run.get("admission", {}).get("tool_bindings", {}).get(leaf["path"])
    if not binding or workflow_tools.is_read_only_analyzer(binding["capability"]):
        return False
    permissions = leaf["permissions"]
    return bool(permissions["write"] or permissions["network"] or binding["intent"].get("shared_export"))


def action_digest(record: dict) -> str:
    return canonical_sha256({key: value for key, value in record.items() if key != "operation_id"})


def require_action_approval(run: dict, leaf: dict, record: dict) -> None:
    if external_action(run, leaf) and not any(
        entry["node"] == leaf["path"] and entry["round"] == run["round"] and entry["action"] == "approve"
        and entry.get("action_sha256") == action_digest(record) for entry in reversed(run["decision_history"])
    ):
        raise ValueError(f"{leaf['path']}: external action differs from the approved request")


def needs_before_checkpoint(run: dict[str, Any], leaf: dict[str, Any], nstate: dict[str, Any]) -> bool:
    gate = gate_for_leaf(run, leaf["path"])
    return (
        gate["mode"] == "human"
        and gate["when"] in ("before", "both")
        and int(nstate.get("before_approved_round", 0)) < int(run["round"])
    )


def needs_after_checkpoint(run: dict[str, Any], leaf: dict[str, Any], nstate: dict[str, Any]) -> bool:
    gate = gate_for_leaf(run, leaf["path"])
    completed_round = int(nstate.get("completed_round") or run["round"])
    return (
        gate["mode"] == "human"
        and gate["when"] in ("after", "both")
        and int(nstate.get("after_approved_round", 0)) < completed_round
    )


def sync_cursor(run: dict[str, Any]) -> int:
    """Advance run['cursor'] over the contiguous completed and after-approved prefix."""
    leaves = run["leaves"]
    cursor = max(0, int(run.get("cursor", 0)))
    while cursor < len(leaves):
        leaf = leaves[cursor]
        nstate = run["node_states"][leaf["path"]]
        if nstate["status"] != "completed" or needs_after_checkpoint(run, leaf, nstate):
            break
        cursor += 1
    run["cursor"] = cursor
    return cursor


def _select_carryover_blockers(
    run: dict[str, Any],
    carryover_ids: Sequence[str] | None,
) -> list[dict[str, Any]]:
    current = run.get("advisory_blocker_handoffs")
    items = [item for item in current if isinstance(item, dict)] if isinstance(current, list) else []
    if carryover_ids is None:
        return []
    requested = [str(item).strip() for item in carryover_ids if isinstance(item, str) and item.strip()]
    by_id = {str(item.get("id")): item for item in items if isinstance(item.get("id"), str)}
    unknown = [bid for bid in requested if bid not in by_id]
    if unknown:
        raise ValueError(f"Unknown advisory_blocker_handoffs ID(s) for carryover: {', '.join(unknown)}")
    selected: list[dict[str, Any]] = []
    seen: set[str] = set()
    for bid in requested:
        if bid in seen:
            continue
        seen.add(bid)
        selected.append({**by_id[bid], "authority_effect": "none", "source": "carryover"})
    return selected


def reviews_approved(review_verdicts: Sequence[dict[str, Any]]) -> bool:
    required_reviews = [item for item in review_verdicts if item.get("review_requirement", "required") == "required"]
    return bool(required_reviews) and all(item["verdict"] == "approve" for item in required_reviews)


def _acceptance_leaf_row(ctx: ExecContext, run: dict, leaf: dict) -> dict[str, Any]:
    path = leaf["path"]
    saved = run["node_states"].get(path)
    node = saved if isinstance(saved, dict) else {}
    row = {
        "node": path, "short_node": leaf["short_path"], "role": leaf["role"], "status": "completed",
        "agent_run_id": node.get("last_run_id"), "input_digest": node.get("last_input_digest"),
        "output_sha256": node.get("output_sha256"),
    }
    synthetic = _store.live_runner_outcome(ctx, run, path) if node.get("status") == "completed" else None
    if synthetic is not None:
        return {**row, "summary": synthetic.summary, "verdict": synthetic.verdict}
    try:
        receipt = _receipts.verify_leaf(ctx.state, run, leaf).receipt
    except (ValueError, OSError) as error:
        return {**row, "status": "unverified", "verdict": None, "summary": f"Original receipt verification failed for {path}: {error}"}
    return {**row, "summary": receipt["summary"], "verdict": receipt["verdict"]}


def _receipt_failure(report: dict) -> str | None:
    return next((row["summary"] for row in report["leaf_results"] if row["status"] != "completed"), None)


def _retained_rejections(run: dict, leaves: Sequence[dict], verdicts: list[dict]) -> list[str]:
    start = run.get("admission", {}).get("revise_from")
    rejected = {row["node"] for row in verdicts if row["review_requirement"] == "required" and row["verdict"] == "request-changes"}
    if not start or not rejected:
        return []
    reset = revision_leaves({leaf["path"]: leaf for leaf in leaves}, start)
    return [leaf["path"] for leaf in leaves if leaf["short_path"] in rejected and leaf["path"] not in reset]


def _has_revision_producer(run: dict[str, Any], leaves: Sequence[dict[str, Any]]) -> bool:
    """Return True if the revision scope includes a producer leaf or multi-stage dependency."""
    by_path = {leaf["path"]: leaf for leaf in leaves}
    start = run.get("admission", {}).get("revise_from")
    target_paths = revision_leaves(by_path, start) if start else set(by_path)
    return any(
        by_path[path]["role"] != "reviewer"
        or any(dep in target_paths for dep in by_path[path].get("depends_on", ()))
        for path in target_paths
        if path in by_path
    )


def build_acceptance_report(
    ctx: ExecContext, run: dict[str, Any], leaves: Sequence[dict], *, evidence_trust: dict[str, Any] | None = None,
) -> dict[str, Any]:
    leaf_rows = [_acceptance_leaf_row(ctx, run, leaf) for leaf in leaves]
    review_verdicts = [
        _receipts.review_row(row, leaf) for row, leaf in zip(leaf_rows, leaves, strict=True) if leaf["role"] == "reviewer"
    ]
    report: dict[str, Any] = {
        "schema_version": 1,
        "run_id": run["run_id"],
        "project": run["project"],
        "workflow": run["workflow"],
        "goal": run["initial_context"]["goal"],
        "round": run["round"],
        "max_rounds": run["config"]["budget"]["max_rounds"],
        "execution_elapsed_seconds": round(float(run["execution_elapsed_seconds"]), 3),
        "budget_wall_seconds": run["config"]["budget"]["wall_seconds"],
        "manifest_digest": run["manifest_digest"],
        "all_reviews_approved": all(row["status"] == "completed" for row in leaf_rows) and reviews_approved(review_verdicts),
        "review_verdicts": review_verdicts,
        "leaf_results": leaf_rows,
    }
    if retained := _retained_rejections(run, leaves, review_verdicts):
        report["retained_rejections"] = retained
    if evidence_trust is not None:
        report["review_stage"] = evidence_trust["review_stage"]
        report["evidence_trust_level"] = evidence_trust["evidence_trust_level"]
        report["verified_by_training_readback"] = bool(evidence_trust["verified_by_training_readback"])
        report["measured_adoption_eligible"] = bool(evidence_trust["measured_adoption_eligible"])
        report["measured_adoption_status"] = evidence_trust["measured_adoption_status"]
        report["evidence_trust"] = dict(evidence_trust)
    return report


def checkpoint_expiry(run: dict[str, Any], clock: ClockFn | None) -> tuple[float | None, str | None]:
    ttl = run["config"]["budget"].get("checkpoint_ttl_seconds")
    if ttl is None:
        return None, None
    deadline = current_epoch(clock) + float(ttl)
    return deadline, format_epoch(deadline)


def new_decision_id(run: dict[str, Any], node: str, phase: str) -> str:
    seq = len(run["decision_history"]) + 1
    seed = {"run_id": run["run_id"], "seq": seq, "round": run["round"], "node": node, "phase": phase}
    return canonical_sha256(seed)[:16]


class InvalidCheckpointExpiry(ValueError):
    """A saved expiry exists but cannot be interpreted as a deadline."""


def require_checkpoint_clock(run: dict, clock: ClockFn | None) -> None:
    if "owner_clock" in run and clock is not None:
        raise ValueError("Owner-backed Autopilot decisions require the authoritative clock")


def checkpoint_is_due(run: dict, clock: ClockFn | None) -> bool:
    require_checkpoint_clock(run, clock)
    pending = run.get("pending_decision")
    deadline = pending.get("expires_at_epoch") if isinstance(pending, dict) else None
    if deadline is None:
        return False
    if type(deadline) is not int and (type(deadline) is not float or not math.isfinite(deadline)):
        raise InvalidCheckpointExpiry("Saved Autopilot checkpoint expires_at_epoch must be a finite number or null")
    return current_epoch(clock) > deadline


def expire_if_past_deadline(
    run_dir: Path,
    run: dict[str, Any],
    clock: ClockFn | None,
    *,
    on_event: EventCallback | None = None,
) -> bool:
    if not checkpoint_is_due(run, clock):
        return False
    pending = run["pending_decision"]
    run["status"] = "expired"
    run["stop_reason"] = f"Checkpoint {pending['short_node']} ({pending['phase']}) expired at {pending['expires_at']}"
    run["pending_decision"] = None
    run["finished_at"] = now()
    _events.append_event(
        run_dir,
        "run_expired",
        {"decision_id": pending["decision_id"], "node": pending["node"], "short_node": pending["short_node"]},
        on_event=on_event,
    )
    return True


def _archive_round(run: dict, *, revised_node: str | None = None) -> None:
    entry = {
        "round": run["round"], "partial": revised_node is not None, "completed_at": now(),
        "node_states": {path: dict(node) for path, node in run["node_states"].items()},
    }
    if revised_node is not None:
        entry["revised_node"] = revised_node
    elif "loop_feedback" in run:
        entry["loop_feedback"] = run["loop_feedback"]
    for field in ("benchmark_sha256", "artifact_handles"):
        if field in run:
            entry[field] = run.pop(field)
    if run.get("advisory_blocker_handoffs"):
        entry["advisory_blocker_handoffs"] = [dict(item) for item in run["advisory_blocker_handoffs"]]
    if run.get("host_check_receipts"):
        entry["host_check_receipts"] = [dict(item) for item in run["host_check_receipts"]]
    run["round_history"].append(entry)


def begin_next_round(
    run: dict[str, Any],
    *,
    source: str,
    note: str,
    carryover_blockers: Sequence[str] | None = None,
) -> dict[str, Any]:
    leaves = [leaf["path"] for leaf in run["leaves"]]
    reset = set(leaves)
    preserved = []
    if (start := run.get("admission", {}).get("revise_from")) and source in ("loop-feedback", "independent-reviewer"):
        reset = revision_leaves({leaf["path"]: leaf for leaf in run["leaves"]}, start)
        preserved = [path for path in leaves if path not in reset]
        if any(run["node_states"][path]["status"] != "completed" for path in preserved):
            raise ValueError("Selective revision requires an admitted target and completed preserved leaves")
    carried = _select_carryover_blockers(run, carryover_blockers)
    _archive_round(run)
    run["round"] += 1
    run["cursor"] = next(index for index, path in enumerate(leaves) if path in reset)
    run["acceptance_report"] = None
    run["advisory_blocker_handoffs"] = carried
    if "host_check_receipts" in run:
        run["host_check_receipts"] = []
    run["feedback_notes"].append({"round": run["round"], "source": source, "note": note})
    for path in reset:
        node = run["node_states"][path]
        _store.reset_node_outcome(node)
        node.pop("timeout_grant", None)
    return {**_round_started_details(run, source, note), "preserved_leaves": preserved,
            "reset_leaves": [path for path in leaves if path in reset]}


def _round_started_details(run: dict[str, Any], source: str, note: str) -> dict[str, Any]:
    return {"round": run["round"], "max_rounds": run["config"]["budget"]["max_rounds"], "source": source, "note": note}


def finalize_stopped(
    run_dir: Path,
    run: dict[str, Any],
    reason: str,
    *,
    extra_event: dict[str, Any] | None = None,
    on_event: EventCallback | None = None,
) -> dict[str, Any]:
    run["status"] = "stopped"
    run["stop_reason"] = reason
    run["pending_decision"] = None
    _store.set_in_flight_leaves(run, [])
    run["finished_at"] = now()
    event_data: dict[str, Any] = {"run_id": run["run_id"], "round": run["round"], "reason": reason}
    if extra_event:
        event_data.update(extra_event)
    _events.append_event(run_dir, "run_stopped", event_data, on_event=on_event)
    return _store.save_run_state(run_dir, run)


def _benchmark_verdict(state, run, leaves, previous):
    rule = run["config"]["loop"]
    receipts = {leaf["path"]: _receipts.verify_leaf(state, run, leaf, require_policy=True)
                for leaf in leaves if leaf["path"] in (benchmark.JOB, benchmark.DESIGN, benchmark.REVIEW)}
    if any(original.dispatch_round != run["round"] for original in receipts.values()):
        raise ValueError("Benchmark verdict requires receipts from the current round")
    reviewer = receipts[benchmark.REVIEW]
    required = next(leaf for leaf in leaves if leaf["path"] == benchmark.REVIEW)["review_requirement"] == "required"
    design = _agent_receipts.benchmark_response(receipts[benchmark.DESIGN])
    review = _agent_receipts.benchmark_response(reviewer)
    observed = _agent_receipts.benchmark_response(receipts[benchmark.JOB])
    responses = benchmark.RoundReview(design, review, required and reviewer.receipt["verdict"] == "approve",
                                      receipts[benchmark.DESIGN].task, reviewer.task)
    result = benchmark.verdict(rule, run["round"], previous, observed, responses)
    loop = LoopNode(run["config"]["budget"]["max_rounds"], rule["metric"], rule["comparison"], rule["target"])
    best = result["current_best"]
    if result["decision_card"]:
        reason = "ceiling_reached"
    elif result["next_candidate"] is None:
        reason = result["reason"]
    elif not best:
        reason = "no_incumbent"
    else:
        reason = None
    result["decision"] = loop.decide(run["round"], stopped=False, repeat=True,
                                     metrics={rule["metric"]: best["value"]} if best else {},
                                     verified_stop_reason=reason)
    if result["decision"] != "continue":
        result["next_candidate"] = None
    detail = result.pop("review_error", None)
    return {**result, "round": run["round"], "run_id": run["run_id"],
            "sources": {path: orig.receipt["result_sha256"] for path, orig in receipts.items()}}, detail


def verify_benchmark_history(state, directory, run):
    """Verify published decisions from original measurements on cold readback."""
    tool_nodes.verify_grant(directory, run)
    if "benchmark" not in run.get("config", {}).get("loop", {}):
        if "decision_card" in run or run.get("loop_stop_reason") == "ceiling_reached":
            raise ValueError("Ceiling decision lacks its original benchmark grant")
        return
    if len(run["round_history"]) != run["round"] - 1:
        raise ValueError("Benchmark history is incomplete")
    if run["status"] in ("completed", "awaiting_acceptance") and "benchmark_sha256" not in run:
        raise ValueError("Benchmark final status lacks a committed verdict")
    previous = _replay_benchmark_rounds(state, directory, _store.resolve_round_history(directory, run))
    if previous and (canonical_sha256(run.get("current_best")) != canonical_sha256(previous["current_best"])
                     or run.get("decision_card") != previous["decision_card"]
                     or run.get("committed_loop_round", previous["round"]) != previous["round"]
                     or run.get("loop_stop_reason") != previous["decision"]):
        raise ValueError("Benchmark status differs from its committed round")
    return previous["round"] if previous else None


def _replay_benchmark_rounds(state, directory, run):
    previous = None
    for number, snapshot in enumerate([*run["round_history"], run], 1):
        unpublished = snapshot is run and "benchmark_sha256" not in run
        path = directory / "benchmark" / f"round-{number}.json"
        if unpublished and not path.exists():
            break
        if snapshot["round"] != number:
            raise ValueError("Benchmark round order changed")
        saved = decode_record(read_raw(path, 65_536)) if unpublished else benchmark.read_round(directory, run, number)
        expected, _ = _benchmark_verdict(state, {**run, **snapshot}, run["leaves"], previous)
        _schedule_diagnostic(run, expected, saved["available_seconds"], previous)
        if canonical_sha256(saved) != canonical_sha256(expected):
            raise ValueError("Benchmark history differs from its original job and decision receipts")
        if snapshot is not run and saved["decision"] != "continue":
            raise ValueError("Benchmark history extends a terminal grant")
        if not unpublished:
            previous = saved
    return previous


def _schedule_diagnostic(run, verdict, available, previous):
    diag = run["config"]["loop"]["benchmark"].get("diagnostic")
    limit = run["admission"].get("diagnostic_rounds")
    verdict["available_seconds"] = available
    spent = limit is not None and previous and (previous["next_diagnostic"] or previous.get("diagnostic_spent"))
    if spent:
        verdict["diagnostic_spent"] = True
    verdict["next_diagnostic"] = bool(verdict["stall"] and not spent and diag and limit != 0
                                      and available >= 180 and verdict["decision"] == "continue")
    if verdict["stall"] and not verdict["next_diagnostic"]:
        verdict["missing_evidence"] = "Diagnostic authorization, time or rounds exhausted"
        if limit is not None and verdict["decision"] == "continue":
            verdict.update(decision="recurring_stall", next_candidate=None)


def _commit_benchmark(ctx, run, leaves):
    number = run["round"]
    rule = run["config"]["loop"]
    previous = benchmark.read_round(ctx.run_dir, run, number - 1) if number > 1 else None
    verdict, detail = _benchmark_verdict(ctx.state, run, leaves, previous)
    path = ctx.run_dir / "benchmark" / f"round-{number}.json"
    available = tool_nodes.remaining_budget(run)
    cap = run["config"]["budget"]["leaf_timeout_seconds"]
    if cap is not None:
        available = min(available, cap)
    if path.exists():
        saved = decode_record(read_raw(path, 65_536))
        available = saved["available_seconds"]
    _schedule_diagnostic(run, verdict, max(0, int(available)), previous)
    seed = benchmark.read_round(ctx.run_dir, run, 1) if previous else verdict
    write_immutable_record(path, verdict)
    run["benchmark_sha256"] = canonical_sha256(verdict)
    run["loop_stop_reason"] = verdict["decision"]
    run["committed_loop_round"] = number
    run["current_best"] = verdict["current_best"]
    if verdict["decision_card"]:
        run["decision_card"] = verdict["decision_card"]
    run["loop_feedback"] = {
        **{k: verdict[k] for k in ("round", "reason", "receipt", "experiment_cards", "falsified_constraints")},
        **({"missing_evidence": verdict["missing_evidence"]} if "missing_evidence" in verdict else {}),
        **({"review_error": detail} if detail else {}),
        **benchmark.seed_reference(rule, seed),
    }
    return verdict["decision"], "See the committed benchmark round " + run["benchmark_sha256"]


def _round_decision(ctx, run, leaves, report, rejected):
    if "benchmark" in run["config"].get("loop", {}):
        if failure := _receipt_failure(report):
            raise ValueError(failure)
        return _commit_benchmark(ctx, run, leaves)
    if _receipt_failure(report):
        return "unverified", ""
    rule = run["config"].get("loop", {})
    loop = LoopNode(run["config"]["budget"]["max_rounds"], rule.get("metric"), rule.get("comparison", "at_least"), rule.get("target"))
    if "feedback_node" not in rule:
        return loop.decide(run["round"], stopped=False, repeat=rejected), ""
    leaf = next(item for item in leaves if item["path"] == rule["feedback_node"])
    custom = _store.live_runner_outcome(ctx, run, leaf["path"])
    response = (custom.response_excerpt if custom else
                _agent_receipts.response_text(_receipts.verify_leaf(ctx.state, run, leaf).document))
    feedback, carried = loop.feedback(response, experiment_cards.parse_loop_feedback)
    decision = loop.decide(run["round"], stopped=False, repeat=True, metrics=feedback["metrics"])
    run["loop_feedback"] = {"round": run["round"], **feedback}
    run["loop_stop_reason"] = decision
    run["committed_loop_round"] = run["round"]
    return decision, carried


def _end_failed_round(ctx, run, reason):
    run.update(status="failed", stop_reason=reason, finished_at=now())
    _events.append_event(ctx.run_dir, "run_failed", {"reason": reason}, on_event=ctx.on_event)
    return _store.save_run_state(ctx.run_dir, run)


_MAX_REVIEWER_FEEDBACK_EXCERPT_CHARS = 8_000
_MAX_TOTAL_REVIEWER_FEEDBACK_CHARS = 16_384


def _verified_reviewer_excerpt(ctx: ExecContext, run: dict[str, Any], leaf: dict[str, Any]) -> str | None:
    path = leaf["path"]
    node = run["node_states"].get(path)
    if isinstance(node, dict) and node.get("status") == "completed":
        synthetic = _store.live_runner_outcome(ctx, run, path)
        if synthetic is not None:
            return synthetic.response_excerpt
    try:
        verified = _receipts.verify_leaf(ctx.state, run, leaf)
    except (ValueError, OSError):
        return None
    _, _, excerpt = _agent_receipts.extract_structured_fields(verified.document, leaf["role"])
    return excerpt


def _clip_feedback_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    marker = "\n[truncated]"
    if limit <= len(marker):
        return text[:limit]
    return text[: limit - len(marker)] + marker


def _reviewer_rejection_notes(
    ctx: ExecContext,
    run: dict[str, Any],
    leaves: Sequence[dict[str, Any]],
    report: dict[str, Any],
    rejected: set[str],
) -> str:
    items: list[tuple[str, str | None]] = []
    for row, leaf in zip(report["leaf_results"], leaves, strict=True):
        if row["short_node"] not in rejected:
            continue
        summary = str(row.get("summary") or "").strip()
        run_id = row.get("agent_run_id")
        sha = row.get("output_sha256")
        ref = f" [run={run_id} sha256={str(sha)[:12]}]" if run_id and sha else ""
        header = f"{row['short_node']}{ref}: {summary}"
        excerpt = _verified_reviewer_excerpt(ctx, run, leaf)
        cleaned = excerpt.strip() if isinstance(excerpt, str) and excerpt.strip() and excerpt.strip() != summary else None
        items.append((header, cleaned))
    with_excerpts = sum(1 for _, exc in items if exc is not None)
    separator = "\n\n" if with_excerpts else "; "
    header_chars = sum(len(header) for header, _ in items) + len(separator) * max(0, len(items) - 1)
    excerpt_prefix = "\nFindings excerpt:\n"
    remaining_for_excerpts = max(0, _MAX_TOTAL_REVIEWER_FEEDBACK_CHARS - header_chars - with_excerpts * len(excerpt_prefix))
    per_excerpt = (
        min(_MAX_REVIEWER_FEEDBACK_EXCERPT_CHARS, remaining_for_excerpts // with_excerpts)
        if with_excerpts
        else 0
    )
    entries = [
        f"{header}{excerpt_prefix}{_clip_feedback_text(cleaned, per_excerpt)}"
        if cleaned is not None and per_excerpt > 0
        else header
        for header, cleaned in items
    ]
    return _clip_feedback_text(separator.join(entries), _MAX_TOTAL_REVIEWER_FEEDBACK_CHARS)


def _can_auto_accept(
    run: dict[str, Any],
    leaves: Sequence[dict[str, Any]],
    report: dict[str, Any],
    evidence_trust: dict[str, Any] | None,
) -> bool:
    if report["all_reviews_approved"]:
        return True
    if not leaves or report["review_verdicts"] or evidence_trust is not None or "benchmark" in run["config"].get("loop", {}):
        return False
    return (
        all(row["status"] == "completed" for row in report["leaf_results"])
        and all("capability" not in leaf and bool(leaf.get("readonly_safe")) for leaf in leaves)
    )


def finish_round_or_loop(ctx: ExecContext, run: dict[str, Any]) -> dict[str, Any]:
    """Persist a new auto-revision round or the final acceptance state."""
    leaves = _store.bind_frozen_review_requirements(ctx.run_dir, run, complete=True)
    evidence_trust = _store.evaluate_run_evidence_trust(run)
    report = build_acceptance_report(ctx, run, leaves, evidence_trust=evidence_trust)
    rejected = {row["node"] for row in report["review_verdicts"]
                if row["review_requirement"] == "required" and row["verdict"] == "request-changes"}
    stop = _store.read_stop_reason(ctx.run_dir, run)
    if stop is not None:
        return finalize_stopped(ctx.run_dir, run, stop, on_event=ctx.on_event)
    try:
        decision, carried = _round_decision(ctx, run, leaves, report, bool(rejected))
    except (OSError, ValueError, RecursionError) as error:
        return _end_failed_round(ctx, run, f"Invalid loop feedback: {error}")
    if ("benchmark" in run["config"].get("loop", {}) and decision not in
            {"continue", "target", "max_rounds", "ceiling_reached", "recurring_stall"}):
        detail = run["loop_feedback"].get("review_error")
        return _end_failed_round(ctx, run, f"{decision}: {detail}" if detail else decision)
    metric_loop = "feedback_node" in run["config"].get("loop", {})
    review_only_no_producer = not metric_loop and bool(rejected) and not _has_revision_producer(run, leaves)
    if decision == "continue" and not report.get("retained_rejections") and not review_only_no_producer:
        notes = carried if metric_loop else _reviewer_rejection_notes(ctx, run, leaves, report, rejected)
        details = begin_next_round(run, source="loop-feedback" if metric_loop else "independent-reviewer", note=notes)
        persisted = _store.save_run_state(ctx.run_dir, run)
        _events.append_event(ctx.run_dir, "round_started", details, on_event=ctx.on_event)
        return persisted
    final_gate = run["checkpoints"].get(profiles.FINAL_ACCEPT_GATE, {"mode": "human", "when": "after"})
    run["acceptance_report"] = report
    adoption_blocked = evidence_trust is not None and not evidence_trust["measured_adoption_eligible"]
    if decision in ("max_rounds", "recurring_stall"):
        run["loop_stop_reason"] = decision
    if (final_gate["mode"] == "human" or rejected or not _can_auto_accept(run, leaves, report, evidence_trust)
            or adoption_blocked or decision in ("max_rounds", "recurring_stall")):
        _pause_final_acceptance(ctx, run, report, rejected=bool(rejected), evidence_trust=evidence_trust)
        return _store.save_run_state(ctx.run_dir, run)
    run["status"] = "completed"
    run["pending_decision"] = None
    run["finished_at"] = now()
    persisted = _store.save_run_state(ctx.run_dir, run)
    _events.append_event(ctx.run_dir, "run_completed", {"round": run["round"], "auto_accepted": True}, on_event=ctx.on_event)
    return persisted


def _rejected_acceptance_reason(run: dict[str, Any], at_max: bool) -> str:
    if "feedback_node" not in run["config"].get("loop", {}) and not _has_revision_producer(run, run["leaves"]):
        return (
            "Independent review requested changes on a review-only workflow "
            "(no producer leaf to revise the candidate). Operator decision required."
        )
    limit = " and max_rounds was reached" if at_max else ""
    return f"Independent review requested changes{limit}. Operator decision required."


def _final_acceptance_reason_and_options(
    run: dict[str, Any],
    report: dict[str, Any],
    *,
    rejected: bool,
    evidence_trust: dict[str, Any] | None,
) -> tuple[str, list[str]]:
    at_max = "benchmark_sha256" in run or run["round"] >= run["config"]["budget"]["max_rounds"]
    failure = _receipt_failure(report)
    if evidence_trust is not None and not evidence_trust["measured_adoption_eligible"]:
        reason = (
            f"Measured-adoption review retained evidence_trust_level={evidence_trust['evidence_trust_level']} "
            f"(measured_adoption_eligible=false); {evidence_trust['reason']}"
        )
        return (f"{failure}. {reason}" if failure else reason), (["abort"] if at_max else ["revise", "abort"])
    if failure is not None:
        return failure, (["abort"] if at_max else ["revise", "abort"])
    if evidence_trust is not None and not report["all_reviews_approved"]:
        reason = "Measured-adoption acceptance requires independent reviewer approval."
        return reason, (["abort"] if at_max else ["revise", "abort"])
    if run.get("loop_stop_reason") == "recurring_stall":
        return "Verified stall. Diagnostic authorization or time is exhausted. Further work needs a fresh grant.", ["approve", "abort"]
    if run.get("loop_stop_reason") == "max_rounds" and not rejected:
        return "Round budget exhausted. Review the completed evidence. Further work needs a fresh grant.", ["approve", "abort"]
    if retained := report.get("retained_rejections"):
        reason = f"Required review requested changes outside the revision scope: {', '.join(retained)}. Operator decision required."
    elif rejected:
        reason = _rejected_acceptance_reason(run, at_max)
    elif not report["all_reviews_approved"]:
        if not report["review_verdicts"]:
            reason = "All workflow nodes completed (no reviewer leaf declared); ready for operator acceptance."
        else:
            reason = "Required reviewer approval is missing. Operator acceptance required."
    else:
        reason = "All workflow nodes completed; ready for final human acceptance."
    options = ["approve", "abort"] if at_max else ["approve", "revise", "abort"]
    return reason, options


def _pause_final_acceptance(
    ctx: ExecContext,
    run: dict[str, Any],
    report: dict[str, Any],
    *,
    rejected: bool,
    evidence_trust: dict[str, Any] | None = None,
) -> None:
    run["status"] = "awaiting_acceptance"
    reason, options = _final_acceptance_reason_and_options(
        run, report, rejected=rejected, evidence_trust=evidence_trust
    )
    expires_epoch, expires_iso = checkpoint_expiry(run, ctx.clock)
    decision_id = new_decision_id(run, profiles.FINAL_ACCEPT_GATE, "after")
    pending: dict[str, Any] = {
        "decision_id": decision_id,
        "kind": "final_acceptance",
        "node": profiles.FINAL_ACCEPT_GATE,
        "short_node": profiles.FINAL_ACCEPT_GATE,
        "phase": "after",
        "round": run["round"],
        "role": "operator",
        "summary": reason,
        "all_reviews_approved": report["all_reviews_approved"],
        "expires_at": expires_iso,
        "expires_at_epoch": expires_epoch,
        "options": options,
    }
    if evidence_trust is not None:
        pending["review_stage"] = evidence_trust["review_stage"]
        pending["evidence_trust_level"] = evidence_trust["evidence_trust_level"]
        pending["measured_adoption_eligible"] = bool(evidence_trust["measured_adoption_eligible"])
        pending["measured_adoption_status"] = evidence_trust["measured_adoption_status"]
    run["pending_decision"] = pending
    _events.append_event(
        ctx.run_dir,
        "checkpoint_waiting",
        {
            "kind": "final_acceptance",
            "node": profiles.FINAL_ACCEPT_GATE,
            "short_node": profiles.FINAL_ACCEPT_GATE,
            "phase": "after",
            "round": run["round"],
            "decision_id": decision_id,
            "all_reviews_approved": report["all_reviews_approved"],
            "options": options,
            "summary": reason,
        },
        on_event=ctx.on_event,
    )


def pause_at_leaf(
    ctx: ExecContext,
    run: dict[str, Any],
    leaf: dict[str, Any],
    *,
    kind: str,
    phase: str,
) -> None:
    nstate = run["node_states"][leaf["path"]]
    run["status"] = "awaiting_decision"
    if kind == "workspace_handoff_required":
        summary = (
            f"Leaf {leaf['short_path']} (role={leaf['role']}) requests workspace write/shell/network permissions "
            "beyond read-only Autopilot execution. Abort this run and obtain authorization through the project's "
            "development workflow before executing that leaf."
        )
        options = ["abort"]
    elif kind == "budget_exhausted":
        summary = f"{run['stop_reason']}. Further work requires a fresh wall grant."
        options = ["abort"]
    elif kind == "external_action":
        summary = f"Approve the external action by {leaf['path']} for round {run['round']}."
        options = ["approve", "abort"]
    elif phase == "before":
        summary = f"Human checkpoint before node {leaf['short_path']} (role={leaf['role']}, round {run['round']})."
        options = ["approve", "revise", "abort"]
    else:
        summary = f"Human checkpoint after node {leaf['short_path']}: {nstate.get('summary') or '(completed)'}"
        options = ["approve", "abort"] if run["round"] >= run["config"]["budget"]["max_rounds"] else ["approve", "revise", "abort"]
    expires_epoch, expires_iso = checkpoint_expiry(run, ctx.clock)
    decision_id = new_decision_id(run, leaf["path"], phase)
    action_fields = {}
    if kind == "external_action":
        action = tool_nodes.request(ctx.state, run, leaf, decision_id)
        action_fields = {"action": action["binding"]["request"], "action_sha256": action_digest(action)}
        decision_id = canonical_sha256([decision_id, action_fields["action_sha256"]])[:16]
    if phase == "after" and "benchmark" in run["config"].get("loop", {}):
        options = [v for v in options if v != "revise"]
    run["pending_decision"] = {
        "decision_id": decision_id,
        "kind": kind,
        "node": leaf["path"],
        "short_node": leaf["short_path"],
        "phase": phase,
        "round": run["round"],
        "role": leaf["role"],
        "summary": summary,
        "verdict": nstate.get("verdict"),
        **action_fields,
        "agent_run_id": nstate.get("last_run_id"),
        "input_digest": nstate.get("last_input_digest"),
        "expires_at": expires_iso,
        "expires_at_epoch": expires_epoch,
        "options": options,
    }
    _events.append_event(
        ctx.run_dir,
        "checkpoint_waiting",
        {
            "kind": kind,
            "node": leaf["path"],
            "short_node": leaf["short_path"],
            "phase": phase,
            "round": run["round"],
            "decision_id": decision_id,
            "options": options,
            "summary": summary,
        },
        on_event=ctx.on_event,
    )


def checkpoint_still_gates_pending(pending: dict[str, Any], spec: dict[str, str]) -> bool:
    if spec["mode"] != "human":
        return False
    if pending["kind"] == "final_acceptance":
        return True
    return spec["when"] in (pending["phase"], "both")


def _completed_node_checkpoint_scope(
    run: dict[str, Any],
    canonical: str,
    node_state: dict[str, Any],
    spec: dict[str, str],
) -> str:
    pending = run.get("pending_decision")
    if isinstance(pending, dict) and pending.get("node") == canonical and pending.get("phase") == "after":
        return "current_round"
    completed_round = int(node_state.get("completed_round") or run["round"])
    if int(node_state.get("after_approved_round", 0)) >= completed_round:
        return "next_round"
    if spec["when"] in ("after", "both"):
        cursor = int(run.get("cursor", 0))
        leaf_idx = next((idx for idx, item in enumerate(run["leaves"]) if item["path"] == canonical), -1)
        if leaf_idx >= cursor:
            return "current_round"
    return "next_round"


def checkpoint_scope(run: dict[str, Any], canonical: str, spec: dict[str, str]) -> str:
    if canonical == profiles.FINAL_ACCEPT_GATE:
        return "current_round"
    node_state = run["node_states"][canonical]
    node_status = node_state["status"]
    if node_status == "dispatched":
        return "next_round" if spec["when"] == "before" else "current_round"
    if node_status == "completed":
        return _completed_node_checkpoint_scope(run, canonical, node_state, spec)
    return "current_round"


def _approve_node_checkpoint(ctx: ExecContext, run: dict) -> None:
    pending = run["pending_decision"]
    path = pending["node"]
    node = run["node_states"][path]
    if pending["phase"] == "before":
        node["before_approved_round"] = run["round"]
    else:
        leaf = next((item for item in run["leaves"] if item["path"] == path), None)
        if leaf is None:
            raise ValueError(f"Checkpoint leaf {path} is missing from the admitted run")
        result = _acceptance_leaf_row(ctx, run, leaf)
        if result["status"] != "completed":
            raise ValueError(result["summary"])
        node["after_approved_round"] = int(node.get("completed_round") or run["round"])
        sync_cursor(run)
    run["pending_decision"] = None
    run["status"] = "running"


def release_pending_checkpoint_if_unblocked(
    ctx: ExecContext, run: dict[str, Any], canonical: str, spec: dict[str, str], edit: CheckpointOptions,
) -> bool:
    leaves = _store.bind_frozen_review_requirements(ctx.run_dir, run, complete=canonical == profiles.FINAL_ACCEPT_GATE)
    pending = run.get("pending_decision")
    if (
        not isinstance(pending, dict)
        or pending.get("kind") not in ("node_checkpoint", "final_acceptance")
        or pending.get("node") != canonical
        or checkpoint_still_gates_pending(pending, spec)
    ):
        return False
    def require_release_id():
        if edit.require_release_id and edit.expected_decision_id != pending["decision_id"]:
            raise AutopilotConflictError(
                f"Review the current decision card and append its decision_id {pending['decision_id']} to the edit"
            )

    if pending["kind"] == "node_checkpoint":
        require_release_id()
        _approve_node_checkpoint(ctx, run)
        return True
    evidence_trust = _store.evaluate_run_evidence_trust(run)
    report = build_acceptance_report(ctx, run, leaves, evidence_trust=evidence_trust)
    run["acceptance_report"] = report
    adoption_blocked = evidence_trust is not None and not evidence_trust["measured_adoption_eligible"]
    exhausted = run.get("loop_stop_reason") in ("max_rounds", "recurring_stall")
    if _can_auto_accept(run, leaves, report, evidence_trust) and not adoption_blocked and not exhausted:
        require_release_id()
        run["pending_decision"] = None
        run["status"] = "running"
        return True
    rejected = any(
        row["review_requirement"] == "required" and row["verdict"] == "request-changes"
        for row in report["review_verdicts"]
    )
    reason, options = _final_acceptance_reason_and_options(
        run, report, rejected=rejected, evidence_trust=evidence_trust
    )
    pending.update(summary=reason, options=options, all_reviews_approved=report["all_reviews_approved"])
    return False


@dataclass(frozen=True)
class DecisionRequest:
    action: str
    note: str | None
    carryover_blockers: tuple[str, ...]

    @classmethod
    def normalized(cls, action: str, note: str | None, blockers: Sequence[str] | None) -> DecisionRequest:
        if action not in ("approve", "revise", "abort"):
            raise ValueError("Decision action must be 'approve', 'revise', or 'abort'")
        cleaned = (note.strip() or None) if isinstance(note, str) else None
        if cleaned and len(cleaned) > 16_384:
            raise ValueError("Decision note exceeds 16384 characters")
        ids = tuple(sorted({item.strip() for item in blockers or () if isinstance(item, str) and item.strip()}))
        if len(ids) > profiles.MAX_CARRYOVER_BLOCKERS or any(len(item) > 256 for item in ids):
            raise ValueError("Decision carryover blocker IDs exceed their count or length limit")
        return cls(action, cleaned, ids)

    def require_match(self, entry: dict) -> None:
        conflict = f"Conflicting request for committed decision_id {entry['decision_id']!r}"
        if entry["action"] == "revise" and "carryover_blockers" not in entry:
            raise ValueError(f"{conflict}. The original revision has no recorded carryover selection")
        if (self.action, self.note, list(self.carryover_blockers)) != (
            entry["action"], entry.get("note"), entry.get("carryover_blockers", []),
        ):
            raise ValueError(conflict)


def apply_final_decision(ctx: ExecContext, run: dict, request: DecisionRequest, leaves: Sequence[dict]) -> tuple[str, dict]:
    action, note = request.action, request.note
    if action == "approve":
        evidence_trust = _store.evaluate_run_evidence_trust(run)
        report = build_acceptance_report(ctx, run, leaves, evidence_trust=evidence_trust)
        failure = _receipt_failure(report)
        if evidence_trust is not None and not evidence_trust["measured_adoption_eligible"]:
            reason = (
                f"Cannot approve measured-adoption acceptance (tier={evidence_trust['tier']}, "
                f"evidence_trust_level={evidence_trust['evidence_trust_level']!r}, "
                f"measured_adoption_eligible=false, status={evidence_trust['measured_adoption_status']!r}): "
                f"{evidence_trust['reason']}"
            )
            raise ValueError(f"{failure}. {reason}" if failure else reason)
        if failure is not None:
            raise ValueError(failure)
        if evidence_trust is not None and not report["all_reviews_approved"]:
            raise ValueError("Cannot approve measured-adoption acceptance without independent reviewer approval")
        run["acceptance_report"] = report
        run["status"] = "completed"
        run["acceptance_note"] = note
        run["pending_decision"] = None
        run["finished_at"] = now()
        return "run_completed", {"round": run["round"], "auto_accepted": False, "note": note}
    if note is None:
        raise ValueError("Action 'revise' requires a non-empty --note describing what to change")
    if run["round"] >= run["config"]["budget"]["max_rounds"]:
        raise ValueError("Cannot start another revision round: budget.max_rounds reached")
    run["pending_decision"] = None
    run["status"] = "running"
    details = begin_next_round(
        run,
        source="operator-acceptance",
        note=note,
        carryover_blockers=request.carryover_blockers,
    )
    return "round_started", details


def apply_node_decision(ctx: ExecContext, run: dict, request: DecisionRequest) -> tuple[str, dict[str, Any]] | None:
    pending = run["pending_decision"]
    target_path = pending["node"]
    nstate = run["node_states"][target_path]
    note = request.note
    if request.action == "approve":
        if pending["kind"] == "external_action":
            leaf = next(item for item in run["leaves"] if item["path"] == target_path)
            tool_nodes.verify_grant(ctx.run_dir, run)
            action = tool_nodes.request(ctx.state, run, leaf, pending["decision_id"])
            if action_digest(action) != pending["action_sha256"] or action["binding"]["request"] != pending["action"]:
                raise ValueError("External action differs from the displayed decision")
        _approve_node_checkpoint(ctx, run)
        if note is not None:
            run["feedback_notes"].append({"round": run["round"], "source": "operator-checkpoint", "note": note})
        return None
    if note is None:
        raise ValueError("Action 'revise' requires a non-empty --note describing what to adjust")
    source = f"operator-revise:{pending['short_node']}"
    event = None
    if pending["phase"] == "before":
        run["feedback_notes"].append({"round": run["round"], "source": source, "note": note})
        nstate["before_approved_round"] = run["round"]
    else:
        if run["round"] >= run["config"]["budget"]["max_rounds"]:
            raise ValueError("Cannot re-run node after revision: budget.max_rounds reached")
        carried = _select_carryover_blockers(run, request.carryover_blockers)
        _archive_round(run, revised_node=pending["short_node"])
        run["round"] += 1
        run["acceptance_report"] = None
        run["host_check_receipts"] = []
        run["advisory_blocker_handoffs"] = carried
        run["feedback_notes"].append({"round": run["round"], "source": source, "note": note})
        _store.reset_node_outcome(nstate)
        nstate["before_approved_round"] = run["round"]
        target_idx = next((idx for idx, item in enumerate(run["leaves"]) if item["path"] == target_path), 0)
        run["cursor"] = min(int(run.get("cursor", 0)), target_idx)
        event = "round_started", _round_started_details(run, source, note)
    run["pending_decision"] = None
    run["status"] = "running"
    return event


def _apply_transition(ctx: ExecContext, run: dict, request: DecisionRequest) -> tuple[str, dict] | None:
    final = run["pending_decision"]["kind"] == "final_acceptance"
    leaves = _store.bind_frozen_review_requirements(ctx.run_dir, run, complete=final and request.action == "approve")
    if request.action == "revise" and "benchmark" in run["config"].get("loop", {}) and (
        final or run["pending_decision"]["phase"] == "after"
    ):
        raise ValueError("A benchmark round requires its committed design and review before another job")
    if request.action == "abort":
        run["status"] = "aborted"
        run["stop_reason"] = request.note or "aborted by operator"
        run["pending_decision"] = None
        run["finished_at"] = now()
        return "run_aborted", {"reason": run["stop_reason"], "round": run["round"]}
    if run["pending_decision"]["kind"] == "budget_exhausted":
        raise ValueError("Further execution requires a fresh wall grant")
    if run["pending_decision"]["kind"] == "external_action" and request.action != "approve":
        raise ValueError("The external action requires approval of the displayed decision ID")
    if run["pending_decision"]["kind"] == "workspace_handoff_required":
        raise ValueError("Abort this Autopilot run. The leaf requires formal workspace authorization through the project's development workflow.")
    if final:
        return apply_final_decision(ctx, run, request, leaves)
    return apply_node_decision(ctx, run, request)


def apply_decision(ctx: ExecContext, run: dict, request: DecisionRequest) -> dict[str, Any]:
    if request.carryover_blockers and request.action != "revise":
        raise ValueError("carryover_blockers is only supported with action='revise'")
    pending = run["pending_decision"]
    entry = {
        "decision_id": pending["decision_id"], "recorded_at": now(), "action": request.action,
        "node": pending["node"], "short_node": pending["short_node"], "phase": pending["phase"],
        "round": run["round"], "note": request.note, "carryover_blockers": list(request.carryover_blockers),
    }
    if "action_sha256" in pending:
        entry["action_sha256"] = pending["action_sha256"]
    event = _apply_transition(ctx, run, request)
    planned: list[dict[str, Any]] = [{"event": "decision_recorded"}]
    if event is not None:
        name, details = event
        planned.insert(1 if request.action == "abort" else 0, {"event": name, "details": details})
    entry["planned_events"] = planned
    run["decision_history"].append(entry)
    return entry


def publish_decision_events(ctx: ExecContext, entry: dict[str, Any]) -> None:
    for slot, plan in enumerate(entry.get("planned_events", ())):
        if plan["event"] == "decision_recorded":
            details = {key: value for key, value in entry.items() if key not in ("planned_events", "carryover_blockers")}
        else:
            details = plan["details"]
        _events.append_event(ctx.run_dir, plan["event"], details, on_event=ctx.on_event,
                             decision_slot=(entry["decision_id"], slot))
