"""Search-Path trajectory projection and strict static HTML dashboard rendering."""

from __future__ import annotations

import errno
import html
import os
import stat
from collections import Counter
from pathlib import Path
from typing import Any

from ergora.definitions import evidence_report
from ergora.operations import surface_telemetry
from ergora.storage import assets

_OPEN_EXTERNAL_STATES = frozenset({"waiting_external", "running_external", "unknown_resolution_required"})
_MAX_ITEMS = 24
_MAX_TEXT_CHARS = 320

_DASHBOARD_CSS = """
:root{--bg:#0f1117;--card:#171b24;--border:#2b3242;--text:#e6edf3;--muted:#9aa5b1;--ok:#3fb950;--warn:#d29922;--bad:#f85149;--accent:#58a6ff}
body{background:var(--bg);color:var(--text);max-width:78rem;padding:1.25rem}
h1,h2,h3{margin:0 0 .5rem 0;line-height:1.3}
h1{font-size:1.45rem}h2{font-size:1.15rem;margin-top:1.25rem}h3{font-size:1rem;margin-top:.9rem}
.meta{color:var(--muted);font-size:.9rem;margin-bottom:.75rem}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(11rem,1fr));gap:.65rem;margin:.75rem 0 1rem}
.stat,.card{background:var(--card);border:1px solid var(--border);border-radius:.45rem;padding:.75rem .9rem}
.card{margin:1rem 0}
.stat-label{color:var(--muted);font-size:.8rem;text-transform:uppercase;letter-spacing:.03em}
.stat-value{font-size:1.25rem;font-weight:600;margin-top:.2rem}
.badges{display:flex;flex-wrap:wrap;gap:.4rem;margin:.35rem 0 .6rem}
.badge{display:inline-block;padding:.15rem .5rem;border-radius:999px;font-size:.78rem;border:1px solid var(--border);background:#1f2533}
.badge-ok{border-color:var(--ok);color:var(--ok)}.badge-warn{border-color:var(--warn);color:var(--warn)}.badge-bad{border-color:var(--bad);color:var(--bad)}
table{width:100%;margin:.45rem 0 .75rem;border-collapse:collapse}
th,td{border:1px solid var(--border);padding:.4rem .55rem;font-size:.86rem;vertical-align:top}
th{background:#1c2230;color:var(--text)}
code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:.85em;background:#1f2533;padding:.05rem .3rem;border-radius:.25rem}
.empty{color:var(--muted);font-style:italic;font-size:.88rem}
""".strip()


def _clip(value: Any, limit: int = _MAX_TEXT_CHARS) -> str:
    if value is None:
        return ""
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _e(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _int_or_none(value: Any) -> int | None:
    return value if type(value) is int else None


def _float_or_none(value: Any) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    return None


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _extract_lineage(run: dict[str, Any]) -> dict[str, Any]:
    initial_context = _as_dict(run.get("initial_context"))
    config = _as_dict(run.get("config"))
    raw_rollbacks = _as_list(run.get("rollback_history"))
    rollbacks: list[dict[str, Any]] = []
    rollback_by_new_round: dict[int, int] = {}
    for item in raw_rollbacks[:_MAX_ITEMS]:
        if not isinstance(item, dict):
            continue
        new_round = _int_or_none(item.get("new_round"))
        to_round = _int_or_none(item.get("to_round"))
        if new_round is not None and to_round is not None:
            rollback_by_new_round[new_round] = to_round
        rollbacks.append(
            {
                "from_round": _int_or_none(item.get("from_round")),
                "to_round": to_round,
                "new_round": new_round,
                "target_head": item.get("target_head"),
                "decision_id": item.get("decision_id"),
            }
        )

    steps: list[dict[str, Any]] = []
    prev_round: int | None = None
    prev_attempt: str | None = None
    raw_parent_attempt = run.get("parent_attempt")
    latest_parent_attempt: str | None = (
        raw_parent_attempt if isinstance(raw_parent_attempt, str) and raw_parent_attempt else None
    )

    history = _as_list(run.get("round_history"))
    for entry in (*history, run):
        if not isinstance(entry, dict):
            continue
        rnum = _int_or_none(entry.get("round"))
        raw_settlement = entry.get("settlement")
        settlement = raw_settlement if isinstance(raw_settlement, dict) else None
        nodes = _as_dict(entry.get("node_states"))

        step_parent_round = rollback_by_new_round.get(rnum) if rnum is not None else None
        if step_parent_round is None and settlement and _int_or_none(settlement.get("parent_round")) is not None:
            step_parent_round = _int_or_none(settlement.get("parent_round"))
        if step_parent_round is None:
            step_parent_round = prev_round

        step_parent_attempt: str | None = None
        current_attempt: str | None = None
        for node in nodes.values():
            if not isinstance(node, dict):
                continue
            raw_retry_ctx = node.get("retry_context")
            retry_ctx = raw_retry_ctx if isinstance(raw_retry_ctx, dict) else None
            if retry_ctx and isinstance(retry_ctx.get("previous_run_id"), str) and retry_ctx["previous_run_id"]:
                step_parent_attempt = retry_ctx["previous_run_id"]
            elif isinstance(node.get("parent_attempt"), str) and node["parent_attempt"]:
                step_parent_attempt = node["parent_attempt"]
            if isinstance(node.get("last_run_id"), str) and node["last_run_id"]:
                current_attempt = node["last_run_id"]
        if step_parent_attempt is None and settlement and isinstance(settlement.get("parent_attempt"), str):
            step_parent_attempt = settlement["parent_attempt"]
        if step_parent_attempt is None:
            step_parent_attempt = prev_attempt
        if step_parent_attempt:
            latest_parent_attempt = step_parent_attempt

        if settlement is not None or entry is run or rnum is not None:
            step: dict[str, Any] = {
                "round": rnum,
                "parent_round": step_parent_round,
                "parent_attempt": step_parent_attempt,
                "attempt": current_attempt,
            }
            if settlement is not None:
                for key in (
                    "candidate_disposition",
                    "measured_candidate",
                    "comparator_commit",
                    "measured_delta_summary",
                    "outcome_reason",
                    "verdict",
                    "measurement_sha256",
                ):
                    if settlement.get(key) is not None:
                        step[key] = _clip(settlement[key]) if isinstance(settlement[key], str) else settlement[key]
            steps.append(step)

        if rnum is not None:
            prev_round = rnum
        if current_attempt is not None:
            prev_attempt = current_attempt

    current_round = _int_or_none(run.get("round"))
    explicit_parent_round = _int_or_none(run.get("parent_round"))
    if explicit_parent_round is not None:
        parent_round: int | None = explicit_parent_round
    elif current_round is not None and current_round in rollback_by_new_round:
        parent_round = rollback_by_new_round[current_round]
    elif current_round is not None and current_round > 1:
        parent_round = current_round - 1
    else:
        parent_round = None

    prior_review = initial_context.get("prior_review_run_id") or config.get("prior_review")
    return {
        "parent_round": parent_round,
        "parent_attempt": latest_parent_attempt,
        "baseline_head": initial_context.get("workspace_baseline_head"),
        "working_incumbent_head": run.get("working_incumbent_head"),
        "prior_review_run_id": str(prior_review) if isinstance(prior_review, str) and prior_review else None,
        "rollbacks": rollbacks,
        "steps": steps[-_MAX_ITEMS:],
    }


def _extract_alternatives(run: dict[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []

    def add(source: str, label: Any, reason: Any = None, *, round_num: int | None = None, options: Any = None) -> None:
        if len(items) >= _MAX_ITEMS:
            return
        clean_label = _clip(label)
        clean_reason = _clip(reason)
        if not clean_label and not clean_reason:
            return
        entry: dict[str, Any] = {"source": source, "label": clean_label, "reason": clean_reason or None}
        if round_num is not None:
            entry["round"] = round_num
        if isinstance(options, list) and options:
            entry["options"] = [_clip(opt, 64) for opt in options[:12]]
        items.append(entry)

    initial_context = _as_dict(run.get("initial_context"))
    extra = _as_dict(initial_context.get("extra"))
    raw_alts = extra.get("alternatives")
    if isinstance(raw_alts, list):
        for alt in raw_alts:
            if isinstance(alt, dict):
                add(
                    "evidence",
                    alt.get("label") or alt.get("name") or alt.get("candidate") or alt.get("option"),
                    alt.get("reason") or alt.get("rationale") or alt.get("summary"),
                    round_num=_int_or_none(alt.get("round")),
                )
            elif isinstance(alt, str):
                add("evidence", alt)

    for brief_owner in (initial_context, extra):
        brief = brief_owner.get("problem_brief")
        if isinstance(brief, dict) and isinstance(brief.get("falsified_leads"), list):
            for lead in brief["falsified_leads"]:
                if isinstance(lead, dict):
                    add(
                        "falsified_lead",
                        lead.get("lead") or lead.get("label") or lead.get("name"),
                        lead.get("reason") or lead.get("evidence"),
                    )
                elif isinstance(lead, str):
                    add("falsified_lead", lead, "falsified_lead")

    for entry in _as_list(run.get("decision_history")):
        if not isinstance(entry, dict):
            continue
        node = entry.get("short_node") or entry.get("node") or "gate"
        action = entry.get("action") or "decision"
        add(
            "decision",
            f"{node}: {action}",
            entry.get("note") or entry.get("reason") or entry.get("summary"),
            round_num=_int_or_none(entry.get("round")),
            options=entry.get("options"),
        )

    pending = run.get("pending_decision")
    if isinstance(pending, dict):
        add(
            "pending_gate",
            pending.get("short_node") or pending.get("node") or "gate",
            pending.get("summary"),
            round_num=_int_or_none(pending.get("round")),
            options=pending.get("options"),
        )

    for handoff in _as_list(run.get("advisory_blocker_handoffs")):
        if not isinstance(handoff, dict):
            continue
        add(
            "advisory_blocker",
            handoff.get("suggested_direction") or handoff.get("producer_leaf") or "blocker",
            handoff.get("blocker"),
            round_num=_int_or_none(handoff.get("round")),
        )

    for rev in _as_list(run.get("contract_revisions")):
        if not isinstance(rev, dict):
            continue
        add(
            "contract_revision",
            rev.get("rule_id") or rev.get("decision_id") or "amend_contract",
            rev.get("reason") or rev.get("note") or rev.get("action"),
            round_num=_int_or_none(rev.get("round")),
        )

    return items


def _extract_rejected_candidates(run: dict[str, Any]) -> list[dict[str, Any]]:
    rejected: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()

    def add(
        *,
        round_num: int | None,
        candidate: Any,
        disposition: Any,
        reason: Any,
        leaf: Any = None,
        abandoned_ref: Any = None,
        falsified_constraints: Any = None,
    ) -> None:
        if len(rejected) >= _MAX_ITEMS:
            return
        cand_s = _clip(candidate, 128) or "unknown"
        disp_s = _clip(disposition, 64) or "rejected"
        reason_s = _clip(reason)
        key = (round_num, cand_s, disp_s, reason_s)
        if key in seen:
            return
        seen.add(key)
        entry: dict[str, Any] = {
            "round": round_num,
            "candidate": cand_s,
            "disposition": disp_s,
            "reason": reason_s or None,
        }
        if leaf:
            entry["leaf"] = _clip(leaf, 128)
        if isinstance(abandoned_ref, str) and abandoned_ref:
            entry["abandoned_ref"] = _clip(abandoned_ref, 160)
        if isinstance(falsified_constraints, list) and falsified_constraints:
            entry["falsified_constraints"] = [_clip(c, 120) for c in falsified_constraints[:8]]
        rejected.append(entry)

    history = _as_list(run.get("round_history"))
    for entry in (*history, run):
        if not isinstance(entry, dict):
            continue
        rnum = _int_or_none(entry.get("round"))
        raw_settlement = entry.get("settlement")
        settlement = raw_settlement if isinstance(raw_settlement, dict) else None
        if settlement is not None:
            disp = settlement.get("candidate_disposition")
            verdict = settlement.get("verdict")
            falsified = settlement.get("falsified_constraints")
            downgrade = settlement.get("downgrade_reason")
            if disp == "discard_to_incumbent" or verdict == "request-changes" or downgrade or falsified:
                add(
                    round_num=rnum,
                    candidate=settlement.get("measured_candidate")
                    or settlement.get("artifact_sha256")
                    or f"round-{rnum}",
                    disposition=disp or verdict or "rejected",
                    reason=settlement.get("outcome_reason") or downgrade or settlement.get("review_summary") or verdict,
                    abandoned_ref=settlement.get("abandoned_ref"),
                    falsified_constraints=falsified,
                )

        nodes = _as_dict(entry.get("node_states"))
        for path, node in nodes.items():
            if not isinstance(node, dict):
                continue
            status = node.get("status")
            verdict = node.get("verdict")
            if status == "failed" or verdict == "request-changes":
                raw_diag = node.get("failure_diagnostic")
                diag = raw_diag if isinstance(raw_diag, dict) else None
                reason = (
                    node.get("failure_kind")
                    or (diag.get("reason") if diag else None)
                    or node.get("error")
                    or node.get("summary")
                    or verdict
                    or status
                )
                add(
                    round_num=rnum,
                    candidate=node.get("last_run_id") or path,
                    disposition=verdict if verdict == "request-changes" else status,
                    reason=reason,
                    leaf=path,
                )

    for measurement in _as_list(run.get("measurements")):
        if not isinstance(measurement, dict):
            continue
        status = measurement.get("status")
        if (
            status in {"failed", "rejected", "timed_out", "cancelled"}
            or measurement.get("quality_passed") is False
            or measurement.get("rejection_reason")
        ):
            add(
                round_num=_int_or_none(measurement.get("round")),
                candidate=measurement.get("candidate_commit") or measurement.get("op_id") or "measurement",
                disposition=status or "rejected_measurement",
                reason=measurement.get("rejection_reason") or measurement.get("error") or status,
            )

    initial_context = _as_dict(run.get("initial_context"))
    extra = _as_dict(initial_context.get("extra"))
    for source_list in (run.get("rejected_candidates"), extra.get("rejected_candidates")):
        if not isinstance(source_list, list):
            continue
        for item in source_list:
            if isinstance(item, dict):
                add(
                    round_num=_int_or_none(item.get("round")),
                    candidate=item.get("candidate") or item.get("label") or item.get("id"),
                    disposition=item.get("disposition") or "rejected",
                    reason=item.get("reason") or item.get("rejection_reason"),
                )
            elif isinstance(item, str):
                add(round_num=None, candidate=item, disposition="rejected", reason=None)

    return rejected


def _extract_open_attempts(run: dict[str, Any]) -> list[dict[str, Any]]:
    open_items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    raw_in_flight = run.get("in_flight_leaves")
    entries: list[dict[str, Any]] = []
    if isinstance(raw_in_flight, list):
        entries.extend(item for item in raw_in_flight if isinstance(item, dict))
    else:
        single = run.get("in_flight")
        if isinstance(single, dict):
            entries.append(single)

    for item in entries:
        node = str(item.get("node") or "")
        aid = str(item.get("agent_run_id") or "")
        if not node and not aid:
            continue
        key = (node, aid)
        if key in seen:
            continue
        seen.add(key)
        open_items.append(
            {
                "node": node,
                "agent_run_id": aid or None,
                "round": _int_or_none(item.get("round")) or _int_or_none(run.get("round")),
                "status": "in_flight",
            }
        )

    nodes = _as_dict(run.get("node_states"))
    for path, node in nodes.items():
        if not isinstance(node, dict) or node.get("status") != "dispatched":
            continue
        aid = str(node.get("last_run_id") or "")
        key = (str(path), aid)
        if key in seen:
            continue
        seen.add(key)
        open_items.append(
            {
                "node": str(path),
                "agent_run_id": aid or None,
                "round": _int_or_none(run.get("round")),
                "status": "dispatched",
            }
        )

    return open_items[:_MAX_ITEMS]


def _extract_debits(run: dict[str, Any]) -> dict[str, Any]:
    config = _as_dict(run.get("config"))
    budget = _as_dict(config.get("budget"))
    admission = _as_dict(run.get("admission"))
    revised = run.get("revised_contract")
    contract_dict = _as_dict(revised if isinstance(revised, dict) else admission.get("measurement_contract"))

    shot_limit = _int_or_none(contract_dict.get("shot_limit"))
    raw_shots_spent = _int_or_none(run.get("shots_spent"))
    if raw_shots_spent is None and shot_limit is not None:
        raw_shots_spent = len(_as_list(run.get("measurements")))
    shots_remaining = (
        max(0, shot_limit - raw_shots_spent) if shot_limit is not None and raw_shots_spent is not None else None
    )

    wall_limit = _float_or_none(budget.get("wall_seconds"))
    wall_elapsed = _float_or_none(run.get("execution_elapsed_seconds"))
    wall_remaining = (
        max(0.0, round(wall_limit - wall_elapsed, 3)) if wall_limit is not None and wall_elapsed is not None else None
    )

    rounds_current = _int_or_none(run.get("round"))
    rounds_limit = _int_or_none(budget.get("max_rounds"))
    rounds_remaining = (
        max(0, rounds_limit - rounds_current) if rounds_limit is not None and rounds_current is not None else None
    )

    return {
        "shots_spent": raw_shots_spent,
        "shot_limit": shot_limit,
        "shots_remaining": shots_remaining,
        "wall_seconds_elapsed": wall_elapsed,
        "wall_seconds_limit": wall_limit,
        "wall_seconds_remaining": wall_remaining,
        "rounds_current": rounds_current,
        "rounds_limit": rounds_limit,
        "rounds_remaining": rounds_remaining,
    }


def _extract_outcomes(run: dict[str, Any], snap: dict[str, Any], review: dict[str, Any]) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    history = _as_list(run.get("round_history"))
    for entry in (*history, run):
        if not isinstance(entry, dict):
            continue
        rnum = _int_or_none(entry.get("round"))
        for check in _as_list(entry.get("host_check_receipts")):
            if not isinstance(check, dict):
                continue
            checks.append(
                {
                    "round": rnum,
                    "check_id": _clip(check.get("check_id"), 96),
                    "status": _clip(check.get("status"), 64),
                    "certifies_candidate": check.get("certifies_candidate")
                    if isinstance(check.get("certifies_candidate"), bool)
                    else None,
                }
            )

    report = _as_dict(run.get("acceptance_report"))
    admission = _as_dict(run.get("admission"))
    trust = _as_dict(admission.get("evidence_trust"))
    status = str(snap.get("status") or run.get("status") or "unknown")
    landed = bool(status == "completed" and (review.get("all_reviews_approved") is not False or bool(report)))

    return {
        "run_status": status,
        "review_outcome": review.get("review_outcome"),
        "all_reviews_approved": review.get("all_reviews_approved"),
        "unresolved_blockers": review.get("unresolved_blockers") if review.get("review_outcome") else None,
        "acceptance_source": review.get("acceptance_source"),
        "verification_checks": checks[-_MAX_ITEMS:],
        "landing": {
            "landed": landed,
            "acceptance_status": report.get("status") or status,
            "working_incumbent_head": run.get("working_incumbent_head"),
            "committed_loop_round": _int_or_none(run.get("committed_loop_round")),
            "loop_stop_reason": run.get("loop_stop_reason"),
            "stop_reason": _clip(run.get("stop_reason")) or None,
            "evidence_trust_level": report.get("evidence_trust_level") or trust.get("evidence_trust_level"),
            "measured_adoption_eligible": (
                report.get("measured_adoption_eligible")
                if isinstance(report.get("measured_adoption_eligible"), bool)
                else None
            ),
        },
    }


def summarize_surface_coverage(surfaces: dict[str, Any], *, reconstruction_warnings: int = 0) -> dict[str, Any]:
    """Project a compact coverage & missingness summary from SurfaceFold.summarize()."""
    skills = surfaces.get("skills") or ()
    nodes = surfaces.get("nodes") or ()
    knowledge = surfaces.get("knowledge") or ()
    tools = surfaces.get("tools") or ()
    sections = surfaces.get("prompt_sections") or ()
    prompt_summary = surfaces.get("prompt_sections_summary") or {}
    knowledge_summary = surfaces.get("knowledge_summary") or {}
    coverage = surfaces.get("coverage") or {}

    compaction_unknown_nodes = sum(1 for n in nodes if (n.get("compaction") or {}).get("status") == "unknown")
    clipped_audits = sum(int((t.get("coverage") or {}).get("clipped_audits") or 0) for t in tools)
    incomplete_attempts = int(coverage.get("incomplete_attempts") or 0)
    sidecar_missing = int(prompt_summary.get("missing_sidecar_attempts") or 0)
    missing_pre_trunc = int(knowledge_summary.get("missing_pre_truncation_runs") or 0)
    missing_lesson_proof = int(knowledge_summary.get("missing_lesson_proof_attempts") or 0)

    return {
        "skills": {
            "count": len(skills),
            "body_read_skills": sum(1 for s in skills if int(s.get("body_read_runs") or 0) > 0),
            "incomplete_attempts": sum(int((s.get("coverage") or {}).get("incomplete_attempts") or 0) for s in skills),
        },
        "nodes": {
            "count": len(nodes),
            "dispatched_attempts": sum(int(n.get("dispatched_attempts") or 0) for n in nodes),
            "incomplete_attempts": sum(int(n.get("incomplete_attempts") or 0) for n in nodes),
            "compaction_unknown_nodes": compaction_unknown_nodes,
        },
        "knowledge": {
            "count": len(knowledge),
            "voluntary_resolved_citations": sum(int(k.get("voluntary_resolved_citations") or 0) for k in knowledge),
            "missing_pre_truncation_runs": missing_pre_trunc,
            "missing_lesson_proof_attempts": missing_lesson_proof,
        },
        "tools": {
            "count": len(tools),
            "observed_tools": sum(1 for t in tools if int(t.get("observed_runs") or 0) > 0),
            "failures": sum(int(t.get("failures") or 0) for t in tools),
            "denials": sum(int(t.get("denials") or 0) for t in tools),
            "clipped_audits": clipped_audits,
        },
        "prompt_sections": {
            "count": len(sections),
            "observed_attempts": int(prompt_summary.get("observed_attempts") or 0),
            "missing_sidecar_attempts": sidecar_missing,
            "spilled_bytes_total": int(prompt_summary.get("spilled_bytes_total") or 0),
        },
        "missingness": {
            "incomplete_attempts": incomplete_attempts,
            "sidecar_missing_attempts": sidecar_missing,
            "missing_pre_truncation_runs": missing_pre_trunc,
            "missing_lesson_proof_attempts": missing_lesson_proof,
            "compaction_unknown_nodes": compaction_unknown_nodes,
            "clipped_audits": clipped_audits,
            "reconstruction_warnings": int(reconstruction_warnings),
            "has_missing_data": any(
                v > 0
                for v in (
                    incomplete_attempts,
                    sidecar_missing,
                    missing_pre_trunc,
                    missing_lesson_proof,
                    clipped_audits,
                    reconstruction_warnings,
                )
            ),
        },
    }


def build_run_search_path(
    *,
    run: dict[str, Any],
    snap: dict[str, Any],
    classification: surface_telemetry.DispatchClassification,
    review: dict[str, Any],
    counts: Counter[str],
    external_ops: list[dict[str, Any]],
    surfaces: dict[str, Any],
) -> dict[str, Any]:
    """Assemble unified read-only Search-Path facts for a single run."""
    open_ops = [
        {
            "op_id": str(op["op_id"]),
            "leaf_path": str(op["leaf_path"]),
            "attempt_id": str(op["attempt_id"]),
            "provider": str(op["provider"]),
            "state": str(op["state"]),
            "fencing_epoch": _int_or_none(op.get("fencing_epoch")),
            "updated_at": op.get("updated_at"),
        }
        for op in external_ops
        if op.get("state") in _OPEN_EXTERNAL_STATES
    ][:_MAX_ITEMS]

    dispatch_causes = {cause: int(counts[f"cause:{cause}"]) for cause in surface_telemetry.DISPATCH_CAUSES}
    exploration = dispatch_causes["trial_continuation"] + dispatch_causes["amendment_remeasurement"]

    return {
        "lineage": _extract_lineage(run),
        "alternatives": _extract_alternatives(run),
        "rejected_candidates": _extract_rejected_candidates(run),
        "open_attempts": _extract_open_attempts(run),
        "waits": {
            "open_external_operations": open_ops,
            "external_operations_total": len(external_ops),
            "external_wait_events": int(classification.waits.total()),
            "by_leaf": dict(classification.waits),
        },
        "debits": _extract_debits(run),
        "retry_vs_exploration": {
            "retries": int(counts["retries"]),
            "exploration": exploration,
            "initial_dispatches": dispatch_causes["initial"],
            "wait_resumes": dispatch_causes["wait_resume"],
            "raw_excess_dispatches": int(counts["raw_excess_dispatches"]),
            "dispatch_causes": dispatch_causes,
        },
        "outcomes": _extract_outcomes(run, snap, review),
        "surface_coverage": summarize_surface_coverage(
            surfaces,
            reconstruction_warnings=int(counts["reconstruction_warnings"]),
        ),
    }


def _status_badge_class(status: str) -> str:
    if status in {"completed", "approved", "succeeded"}:
        return "badge badge-ok"
    if status in {"running", "awaiting_decision", "awaiting_acceptance", "waiting_external", "stopping"}:
        return "badge badge-warn"
    if status in {"failed", "expired", "aborted", "stopped", "needs_reconciliation"}:
        return "badge badge-bad"
    return "badge"


def _render_table(headers: list[str], rows: list[list[str]], empty_text: str) -> str:
    if not rows:
        return f'<p class="empty">{_e(empty_text)}</p>'
    head_html = "".join(f"<th>{_e(h)}</th>" for h in headers)
    body_rows = []
    for r in rows:
        cells = "".join(f"<td>{_e(cell)}</td>" for cell in r)
        body_rows.append(f"<tr>{cells}</tr>")
    return f"<table><thead><tr>{head_html}</tr></thead><tbody>{''.join(body_rows)}</tbody></table>"


def _render_run_card(row: dict[str, Any]) -> str:
    sp = _as_dict(row.get("search_path"))
    lineage = _as_dict(sp.get("lineage"))
    rve = _as_dict(sp.get("retry_vs_exploration"))
    debits = _as_dict(sp.get("debits"))
    waits = _as_dict(sp.get("waits"))
    outcomes = _as_dict(sp.get("outcomes"))
    landing = _as_dict(outcomes.get("landing"))
    surf = _as_dict(sp.get("surface_coverage"))
    miss = _as_dict(surf.get("missingness"))

    status = str(row.get("status") or "unknown")
    wall_s = row.get("wall_s")
    wall_text = f"{wall_s:.2f}s" if isinstance(wall_s, int | float) and not isinstance(wall_s, bool) else "n/a"
    shots_text = (
        f"{debits.get('shots_spent')}/{debits.get('shot_limit')}" if debits.get("shot_limit") is not None else "n/a"
    )

    badges = [
        f'<span class="{_status_badge_class(status)}">{_e(status)}</span>',
        f'<span class="badge">workflow: {_e(row.get("workflow_id"))}</span>',
        f'<span class="badge">scale: {_e(row.get("scale_bucket"))}</span>',
        f'<span class="badge">rounds: {_e(row.get("rounds"))}</span>',
        f'<span class="badge">wall: {_e(wall_text)}</span>',
        f'<span class="badge">retries: {_e(rve.get("retries", row.get("retries", 0)))}</span>',
        f'<span class="badge">exploration: {_e(rve.get("exploration", 0))}</span>',
        f'<span class="badge">shots: {_e(shots_text)}</span>',
    ]

    lineage_rows = [
        [
            str(step.get("round") if step.get("round") is not None else "—"),
            str(step.get("parent_round") if step.get("parent_round") is not None else "—"),
            str(step.get("parent_attempt") or "—"),
            str(step.get("attempt") or "—"),
            str(step.get("candidate_disposition") or step.get("verdict") or "—"),
            str(step.get("outcome_reason") or step.get("measured_delta_summary") or "—"),
        ]
        for step in (lineage.get("steps") or ())
        if isinstance(step, dict)
    ]

    alt_rows = [
        [
            str(alt.get("source") or "—"),
            str(alt.get("round") if alt.get("round") is not None else "—"),
            str(alt.get("label") or "—"),
            ", ".join(str(o) for o in (alt.get("options") or ())) or "—",
            str(alt.get("reason") or "—"),
        ]
        for alt in (sp.get("alternatives") or ())
        if isinstance(alt, dict)
    ]

    rej_rows = [
        [
            str(rej.get("round") if rej.get("round") is not None else "—"),
            str(rej.get("candidate") or "—"),
            str(rej.get("disposition") or "—"),
            str(rej.get("reason") or "—"),
            str(rej.get("abandoned_ref") or "—"),
        ]
        for rej in (sp.get("rejected_candidates") or ())
        if isinstance(rej, dict)
    ]

    open_rows = [
        [
            str(op.get("node") or "—"),
            str(op.get("agent_run_id") or "—"),
            str(op.get("round") if op.get("round") is not None else "—"),
            str(op.get("status") or "—"),
        ]
        for op in (sp.get("open_attempts") or ())
        if isinstance(op, dict)
    ]

    wait_rows = [
        [
            str(w.get("op_id") or "—"),
            str(w.get("leaf_path") or "—"),
            str(w.get("provider") or "—"),
            str(w.get("state") or "—"),
            str(w.get("fencing_epoch") if w.get("fencing_epoch") is not None else "—"),
        ]
        for w in (waits.get("open_external_operations") or ())
        if isinstance(w, dict)
    ]

    check_rows = [
        [
            str(c.get("round") if c.get("round") is not None else "—"),
            str(c.get("check_id") or "—"),
            str(c.get("status") or "—"),
            str(c.get("certifies_candidate") if c.get("certifies_candidate") is not None else "—"),
        ]
        for c in (outcomes.get("verification_checks") or ())
        if isinstance(c, dict)
    ]

    surface_rows = [
        [
            "skills",
            str((surf.get("skills") or {}).get("count", 0)),
            f"body_read={(surf.get('skills') or {}).get('body_read_skills', 0)}",
            f"incomplete={(surf.get('skills') or {}).get('incomplete_attempts', 0)}",
        ],
        [
            "nodes",
            str((surf.get("nodes") or {}).get("count", 0)),
            f"dispatched={(surf.get('nodes') or {}).get('dispatched_attempts', 0)}",
            f"compaction_unknown={(surf.get('nodes') or {}).get('compaction_unknown_nodes', 0)}",
        ],
        [
            "knowledge",
            str((surf.get("knowledge") or {}).get("count", 0)),
            f"citations={(surf.get('knowledge') or {}).get('voluntary_resolved_citations', 0)}",
            f"missing_pre_trunc={(surf.get('knowledge') or {}).get('missing_pre_truncation_runs', 0)}",
        ],
        [
            "tools",
            str((surf.get("tools") or {}).get("count", 0)),
            f"observed={(surf.get('tools') or {}).get('observed_tools', 0)}, failures={(surf.get('tools') or {}).get('failures', 0)}",
            f"clipped_audits={(surf.get('tools') or {}).get('clipped_audits', 0)}",
        ],
        [
            "prompt_sections",
            str((surf.get("prompt_sections") or {}).get("count", 0)),
            f"observed_attempts={(surf.get('prompt_sections') or {}).get('observed_attempts', 0)}",
            f"missing_sidecars={miss.get('sidecar_missing_attempts', 0)}",
        ],
    ]

    meta_parts = [
        f"project={row.get('project')}",
        f"parent_round={lineage.get('parent_round')}",
        f"parent_attempt={lineage.get('parent_attempt')}",
        f"incumbent={lineage.get('working_incumbent_head')}",
        f"review_outcome={outcomes.get('review_outcome')}",
        f"landed={landing.get('landed')}",
    ]

    return "".join(
        [
            '<section class="card">',
            f'<h2>Run <code>{_e(row.get("run_id"))}</code></h2>',
            f'<div class="badges">{"".join(badges)}</div>',
            f'<div class="meta">{_e(" · ".join(meta_parts))}</div>',
            "<h3>Lineage &amp; Parent Linkage</h3>",
            _render_table(
                ["Round", "Parent Round", "Parent Attempt", "Attempt", "Disposition / Verdict", "Reason / Delta"],
                lineage_rows,
                "No lineage entries recorded.",
            ),
            "<h3>Alternatives &amp; Decisions</h3>",
            _render_table(
                ["Source", "Round", "Label", "Options", "Reason"], alt_rows, "No alternatives or decision records."
            ),
            "<h3>Rejected Candidates</h3>",
            _render_table(
                ["Round", "Candidate", "Disposition", "Reason", "Abandoned Ref"],
                rej_rows,
                "No rejected candidates recorded.",
            ),
            "<h3>Open Attempts &amp; External Waits</h3>",
            _render_table(["Node", "Attempt", "Round", "State"], open_rows, "No open attempts."),
            _render_table(["Operation ID", "Leaf", "Provider", "State", "Fence"], wait_rows, "No open external waits."),
            "<h3>Verification, Review &amp; Landing Outcomes</h3>",
            f'<p class="meta">status={_e(outcomes.get("run_status"))} · review_outcome={_e(outcomes.get("review_outcome"))} · '
            f'unresolved_blockers={_e(outcomes.get("unresolved_blockers"))} · landed={_e(landing.get("landed"))} · '
            f'stop_reason={_e(landing.get("stop_reason"))}</p>',
            _render_table(
                ["Round", "Check ID", "Status", "Certifies"], check_rows, "No host verification checks recorded."
            ),
            "<h3>Surface Coverage &amp; Missingness</h3>",
            _render_table(
                ["Surface", "Items", "Coverage", "Missingness"], surface_rows, "No surface coverage summary."
            ),
            "</section>",
        ]
    )


def render_trajectories_html(
    payload: dict[str, Any],
    *,
    title: str = "Ergora Search-Path Trajectory Dashboard",
) -> str:
    """Render a strict static escaped HTML dashboard for trajectory_view() output."""
    trajectories = _as_list(payload.get("trajectories"))
    total_runs = len(trajectories)
    total_retries = sum(int(r.get("retries") or 0) for r in trajectories if isinstance(r, dict))
    total_exploration = sum(
        int(((r.get("search_path") or {}).get("retry_vs_exploration") or {}).get("exploration") or 0)
        for r in trajectories
        if isinstance(r, dict)
    )
    total_rejected = sum(
        len((r.get("search_path") or {}).get("rejected_candidates") or ()) for r in trajectories if isinstance(r, dict)
    )
    total_open_attempts = sum(
        len((r.get("search_path") or {}).get("open_attempts") or ()) for r in trajectories if isinstance(r, dict)
    )
    total_open_waits = sum(
        len(((r.get("search_path") or {}).get("waits") or {}).get("open_external_operations") or ())
        for r in trajectories
        if isinstance(r, dict)
    )
    missing_runs = sum(
        1
        for r in trajectories
        if isinstance(r, dict)
        and bool(
            (((r.get("search_path") or {}).get("surface_coverage") or {}).get("missingness") or {}).get(
                "has_missing_data"
            )
        )
    )

    stats = [
        ("Runs", str(total_runs)),
        ("Exploration Dispatches", str(total_exploration)),
        ("Error Retries", str(total_retries)),
        ("Rejected Candidates", str(total_rejected)),
        ("Open Attempts / Waits", f"{total_open_attempts} / {total_open_waits}"),
        ("Runs With Missingness", str(missing_runs)),
    ]
    stats_html = "".join(
        f'<div class="stat"><div class="stat-label">{_e(label)}</div><div class="stat-value">{_e(val)}</div></div>'
        for label, val in stats
    )

    cards_html = (
        "".join(_render_run_card(row) for row in trajectories if isinstance(row, dict))
        if trajectories
        else '<p class="empty">No matching trajectories in window.</p>'
    )
    body = "".join(
        [
            f"<h1>{_e(title)}</h1>",
            '<p class="meta">Read-only Search-Path projection (<code>execution_authorized=false</code>). Static offline HTML with zero scripts or network fetches.</p>',
            f'<div class="grid">{stats_html}</div>',
            cards_html,
        ]
    )
    return evidence_report.render_static_html_document(title, body, extra_css=_DASHBOARD_CSS)


def _reject_symlink_target(target: Path, dir_fd: int | None) -> None:
    try:
        details = os.lstat(target.name, dir_fd=dir_fd) if dir_fd is not None else target.lstat()
    except FileNotFoundError:
        return
    except OSError as error:
        if error.errno == errno.ENOENT:
            return
        raise
    if stat.S_ISLNK(details.st_mode) or bool(
        getattr(details, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    ):
        raise ValueError("HTML export target cannot be a symlink or reparse point")
    if stat.S_ISDIR(details.st_mode):
        raise ValueError("HTML export target cannot be an existing directory")


def write_static_html(path: Path | str, html_content: str) -> Path:
    """Atomically write static HTML while rejecting symlinked targets or parent directories."""
    raw_text = str(path)
    if not raw_text or "\x00" in raw_text:
        raise ValueError("HTML export path must be a non-empty path without NUL bytes")
    target = Path(path)
    if not target.name or target.name in {".", ".."}:
        raise ValueError("HTML export path must name a regular file")
    if ".." in target.parts:
        raise ValueError("HTML export path cannot contain parent traversal segments")
    absolute = target.absolute()
    encoded = html_content.encode("utf-8")
    try:
        with assets.fixed_directory(absolute.parent, "HTML export", create=True) as fd:
            _reject_symlink_target(absolute, fd)
            assets.write_atomic_bytes(absolute, encoded, mode=0o600, exclusive=False)
    except OSError as error:
        if error.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise ValueError("HTML export requires real non-symlink directories") from error
        raise
    return absolute
