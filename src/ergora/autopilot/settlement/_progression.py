"""Archive rounds, schedule revisions and settle benchmark evidence."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ergora.autopilot.attempts import _agent_receipts, _completion, _receipts, tool_nodes
from ergora.autopilot.inputs import _admission
from ergora.autopilot.policy import _control_flow, benchmark, experiment_cards
from ergora.autopilot.policy._types import EventCallback, ExecContext
from ergora.autopilot.settlement import _acceptance
from ergora.autopilot.state import _projections, _store, external_ops
from ergora.autopilot.workspace.execution import rollback as ws_rollback
from ergora.definitions import graph_contracts
from ergora.graph.kernel import RoundPlan
from ergora.graph.loop import LoopNode
from ergora.storage.assets import canonical_sha256, decode_record, read_raw, write_immutable_record
from ergora.storage.state import now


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


def _archive_round(run: dict, *, revised_node: str | None = None, partial: bool | None = None) -> None:
    is_partial = (revised_node is not None) if partial is None else partial
    entry = {
        "round": run["round"], "partial": is_partial, "completed_at": now(),
        "node_states": {path: dict(node) for path, node in run["node_states"].items()},
    }
    if revised_node is not None:
        entry["revised_node"] = revised_node
    elif (
        not is_partial
        and isinstance(run.get("loop_feedback"), dict)
        and run["loop_feedback"].get("round") == run["round"]
    ):
        entry["loop_feedback"] = run["loop_feedback"]
    for field in (
        "benchmark_sha256", "artifact_handles", "settlement", "sprint_budget",
        "trial_measurements", "terminated_measurements", "terminated_attempts",
        "sprint_attempts", "review_skip", "sprint_challenge",
    ):
        if field in run:
            entry[field] = run.pop(field)
    if run.get("advisory_blocker_handoffs"):
        entry["advisory_blocker_handoffs"] = [dict(item) for item in run["advisory_blocker_handoffs"]]
    if run.get("host_check_receipts"):
        entry["host_check_receipts"] = [dict(item) for item in run["host_check_receipts"]]
    if isinstance(run.get("leaf_backend_overrides"), dict) and run["leaf_backend_overrides"]:
        entry["leaf_backend_overrides"] = {path: dict(val) for path, val in run["leaf_backend_overrides"].items()}
    run["round_history"].append(entry)


def begin_next_round(
    run: dict[str, Any],
    *,
    source: str,
    note: str,
    carryover_blockers: Sequence[str] | None = None,
    review_blockers: str = "",
    review_context: str = "",
    revision: dict | None = None,
) -> dict[str, Any]:
    leaves = [leaf["path"] for leaf in run["leaves"]]
    reset = set(leaves)
    preserved = []
    revision = revision or {}
    start = _control_flow.revision_target(run, revision)
    if start and source == "exploration" and start == run["admission"]["trial_roles"]["writer"]:
        # A clean exploration can skip review with other branches still pending.
        reset -= graph_contracts.ancestors_map(run["leaves"])[start]
    elif start and source in ("loop-feedback", "independent-reviewer", "operator-extend", "operator-acceptance"):
        reset = RoundPlan(run["leaves"]).affected(start)
    if len(reset) < len(leaves):
        if error := graph_contracts.host_check_revision_error(run["leaves"], reset):
            raise ValueError(error)
        preserved = [path for path in leaves if path not in reset]
        if any(run["node_states"][path]["status"] != "completed" for path in preserved):
            raise ValueError("Selective revision requires an admitted target and completed preserved leaves")
    carried = _select_carryover_blockers(run, carryover_blockers)
    _archive_round(run, partial=len(_completion.report_leaves(run, run["leaves"])) < len(leaves))
    run["round_history"][-1].update(revision)
    run["round"] += 1
    run["cursor"] = next(index for index, path in enumerate(leaves) if path in reset)
    run["acceptance_report"] = None
    run["stop_reason"] = None
    run["advisory_blocker_handoffs"] = carried
    if "host_check_receipts" in run:
        run["host_check_receipts"] = []
    if source == "independent-reviewer" or bool(review_blockers):
        run["feedback_notes"] = [
            {**existing, "status": "superseded"}
            if (existing.get("source") == "independent-reviewer"
                and _projections.binding_note(existing)
                and (existing.get("round") or 0) < run["round"])
            else existing
            for existing in run["feedback_notes"]
        ]
    if review_blockers:
        run["feedback_notes"].append({
            "round": run["round"], "source": "independent-reviewer", "note": review_blockers, "binding": True,
        })
    if review_context:
        run["feedback_notes"].append({"round": run["round"], "source": "independent-reviewer", "note": review_context})
    if note:
        run["feedback_notes"].append({"round": run["round"], "source": source, "note": note, **revision})
    overrides = run.get("leaf_backend_overrides")
    for path in reset:
        node = run["node_states"][path]
        _admission.reset_node_outcome(node)
        node.pop("timeout_grant", None)
        node.pop("sprint_budget", None)
        if isinstance(overrides, dict):
            overrides.pop(path, None)
    return {**_round_started_details(run, source, note), **revision, "preserved_leaves": preserved,
            "reset_leaves": [path for path in leaves if path in reset]}


def _round_started_details(run: dict[str, Any], source: str, note: str) -> dict[str, Any]:
    return {"round": run["round"], "max_rounds": run["config"]["budget"]["max_rounds"], "source": source, "note": note}


def finalize_stopped(
    run_dir: Path, run: dict[str, Any], reason: str, *,
    extra_event: dict[str, Any] | None = None, on_event: EventCallback | None = None,
) -> dict[str, Any]:
    pending = run.get("pending_decision")
    pending_id = pending.get("decision_id") if isinstance(pending, dict) else None
    run["status"] = "stopped"
    run["stop_reason"] = reason
    run["pending_decision"] = None
    _store.set_in_flight_leaves(run, [])
    run["finished_at"] = now()
    event_data: dict[str, Any] = {"run_id": run["run_id"], "round": run["round"], "reason": reason}
    if extra_event:
        event_data.update(extra_event)
    changes = [("run_stopped", event_data)]
    if shot := run.pop("pending_measurement", None):
        run["cancelled_measurement"] = shot
        persisted = _store.save_run_state_with_tx(
            run_dir, run, lambda db: external_ops.require_measurement_stop_tx(db, shot),
            changes=changes, on_event=on_event,
        )
    else:
        persisted = _store.save_run_state(run_dir, run, changes=changes, on_event=on_event)
    if isinstance(pending_id, str):
        ws_rollback.clear_rollback_intent(run_dir, pending_id)
    return persisted


def _benchmark_verdict(state, run, previous):
    rule = run["config"]["loop"]
    receipts = {leaf["path"]: _receipts.verify_leaf(state, run, leaf) for leaf in benchmark.run_slots(run)}
    if any(original.dispatch_round != run["round"] for original in receipts.values()):
        raise ValueError("Benchmark verdict requires receipts from the current round")
    job, planner, reviewer = receipts.values()
    observed, design, review = map(_agent_receipts.benchmark_response, (job, planner, reviewer))
    responses = benchmark.RoundReview(design, review, reviewer.receipt["verdict"] == "approve", planner.task, reviewer.task)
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
    previous = _replay_benchmark_rounds(state, directory, run)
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
        expected, _ = _benchmark_verdict(state, {**run, **snapshot}, previous)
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
            verdict["recurring_stall"] = True


def _commit_benchmark(ctx, run):
    number = run["round"]
    rule = run["config"]["loop"]
    previous = benchmark.read_round(ctx.run_dir, run, number - 1) if number > 1 else None
    verdict, detail = _benchmark_verdict(ctx.state, run, previous)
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
        if failure := _acceptance._receipt_failure(report):
            raise ValueError(failure)
        return _commit_benchmark(ctx, run)
    if _acceptance._receipt_failure(report):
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
    return _store.save_run_state(ctx.run_dir, run, changes=[("run_failed", {"reason": reason})], on_event=ctx.on_event)


_MAX_REVIEWER_FEEDBACK_EXCERPT_CHARS = 8_000
_MAX_TOTAL_REVIEWER_FEEDBACK_CHARS = 16_384


def _verified_reviewer_response(ctx: ExecContext, run: dict[str, Any], leaf: dict[str, Any]) -> str | None:
    path = leaf["path"]
    node = run["node_states"].get(path)
    if isinstance(node, dict) and node.get("status") == "completed":
        synthetic = _store.live_runner_outcome(ctx, run, path)
        if synthetic is not None:
            return synthetic.review_response
    verified = _receipts.verify_leaf(ctx.state, run, leaf)
    return _agent_receipts.response_text(verified.document)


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
    report: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Return optional narrative and binding findings from executed required reviewers."""
    items: list[tuple[str, str | None]] = []
    blockers = []
    rows = {row["node"]: row for row in report["leaf_results"]} if report is not None else {}
    for leaf in leaves:
        if leaf["role"] != "reviewer" or leaf.get("review_requirement", "required") != "required":
            continue
        if report is None:
            node = run["node_states"][leaf["path"]]
            if node.get("status") != "completed" or node.get("verdict") != "request-changes":
                continue
            row = _acceptance._acceptance_leaf_row(ctx, run, leaf)
        else:
            row = rows[leaf["path"]]
        if row["verdict"] != "request-changes":
            continue
        summary = str(row.get("summary") or "").strip()
        run_id = row.get("agent_run_id")
        sha = row.get("output_sha256")
        ref = f" [run={run_id} sha256={str(sha)[:12]}]" if run_id and sha else ""
        origin = f"{row['short_node']}{ref}"
        response = (_verified_reviewer_response(ctx, run, leaf) or "").strip()
        # An omitted summary may have been filled from a truncated response. Parse the complete source once.
        if response and response.startswith(summary):
            summary = ""
        required, response = _projections.split_reviewer_feedback(response)
        if required:
            blockers.append(f"{origin}: {required}")
        summary_blockers, summary = _projections.split_reviewer_feedback(summary)
        if summary_blockers and summary_blockers not in required:
            blockers.append(f"{origin}: {summary_blockers}")
        if summary or response:
            items.append((f"{origin}: {summary}".rstrip(), response if response and response != summary else None))
    protected = "\n\n".join(blockers)
    excerpt_prefix = "\nFindings excerpt:\n"
    if protected:
        available = run["config"]["budget"]["max_prompt_bytes"] - len(protected.encode())
        if available < 0:
            raise ValueError("Unresolved reviewer blockers exceed prompt capacity")
        # Keep complete sibling findings and limitations for the normal per-leaf prompt fitting pass.
        context = "\n\n".join(header + (excerpt_prefix + text if text else "") for header, text in items)
        if len(context.encode()) <= available:
            return context, protected
    with_excerpts = sum(1 for _, exc in items if exc is not None)
    separator = "\n\n" if with_excerpts else "; "
    header_chars = sum(len(header) for header, _ in items) + len(separator) * max(0, len(items) - 1)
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
    return _clip_feedback_text(separator.join(entries), _MAX_TOTAL_REVIEWER_FEEDBACK_CHARS), protected
