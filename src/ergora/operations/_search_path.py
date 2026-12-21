"""Search-Path trajectory projection and strict static HTML dashboard rendering."""

from __future__ import annotations

import errno
import html
import os
import stat
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ergora.autopilot.coordination import engine
from ergora.definitions import evidence_report
from ergora.operations import surface_telemetry
from ergora.storage import assets

_MAX_ITEMS = 24
_MAX_TEXT_CHARS = 320

_DASHBOARD_CSS = """
:root{--bg:#0f1117;--card:#171b24;--border:#2b3242;--text:#e6edf3;--muted:#9aa5b1;--ok:#3fb950;--warn:#d29922;--bad:#f85149;--accent:#58a6ff}
body{background:var(--bg);color:var(--text);max-width:78rem;padding:1.25rem}
h1,h2,h3{margin:0 0 .5rem 0;line-height:1.3}
h1{font-size:1.45rem}h2{font-size:1.15rem;margin-top:1.25rem}h3{font-size:1rem;margin-top:.9rem}
.meta{color:var(--muted);font-size:.9rem;margin-bottom:.75rem}
.notice-warn{background:#2a2112;border:1px solid var(--warn);color:#f3d28f;border-radius:.4rem;padding:.65rem .85rem;margin:.75rem 0;font-size:.9rem}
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


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _leaf_roles(run: dict[str, Any]) -> tuple[set[str], set[str], str | None]:
    """Identify writer paths, reviewer paths, and primary candidate writer path."""
    admission = _as_dict(run.get("admission"))
    trial_roles = _as_dict(admission.get("trial_roles"))
    primary_writer: str | None = (
        str(trial_roles["writer"]) if isinstance(trial_roles.get("writer"), str) and trial_roles["writer"] else None
    )
    writers: set[str] = {primary_writer} if primary_writer else set()
    reviewers: set[str] = set()
    if isinstance(trial_roles.get("reviewer"), str) and trial_roles["reviewer"]:
        reviewers.add(str(trial_roles["reviewer"]))

    for leaf in _as_list(run.get("leaves")):
        if not isinstance(leaf, dict) or not isinstance(leaf.get("path"), str):
            continue
        path = leaf["path"]
        role = str(leaf.get("role") or "")
        perms = _as_dict(leaf.get("permissions"))
        if role == "reviewer" or leaf.get("review_requirement") in {"required", "advisory"}:
            reviewers.add(path)
        elif perms.get("write") or role in {"implementer", "kernel-tuner", "experiment-planner"}:
            writers.add(path)
            if primary_writer is None:
                primary_writer = path
    if primary_writer is None:
        for leaf in _as_list(run.get("leaves")):
            if isinstance(leaf, dict):
                leaf_path = leaf.get("path")
                if isinstance(leaf_path, str) and leaf_path not in reviewers:
                    primary_writer = leaf_path
                    writers.add(leaf_path)
                    break
    return writers, reviewers, primary_writer


def _writer_attempt_for_entry(
    entry: dict[str, Any],
    *,
    primary_writer: str | None,
    writers: set[str],
    reviewers: set[str],
) -> tuple[str | None, str | None]:
    """Return `(writer_attempt_id, retry_previous_attempt_id)` using writer bindings only."""
    nodes = _as_dict(entry.get("node_states"))
    ordered_paths: list[str] = []
    if primary_writer and primary_writer in nodes:
        ordered_paths.append(primary_writer)
    ordered_paths.extend(p for p in sorted(writers) if p in nodes and p not in ordered_paths)
    if not ordered_paths:
        ordered_paths.extend(p for p in nodes if p not in reviewers)

    for path in ordered_paths:
        node = nodes.get(path)
        if not isinstance(node, dict):
            continue
        attempt = str(node["last_run_id"]) if isinstance(node.get("last_run_id"), str) and node["last_run_id"] else None
        retry_ctx = _as_dict(node.get("retry_context"))
        prev_retry = (
            str(retry_ctx["previous_run_id"])
            if isinstance(retry_ctx.get("previous_run_id"), str) and retry_ctx["previous_run_id"]
            else (
                str(node["parent_attempt"])
                if isinstance(node.get("parent_attempt"), str) and node["parent_attempt"]
                else None
            )
        )
        if attempt or prev_retry:
            return attempt, prev_retry
    return None, None


def _extract_lineage(run: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Build incumbent-aware lineage using writer/incumbent bindings (never reviewer attempts or discarded parents)."""
    initial_context = _as_dict(run.get("initial_context"))
    config = _as_dict(run.get("config"))
    writers, reviewers, primary_writer = _leaf_roles(run)

    raw_rollbacks = _as_list(run.get("rollback_history"))
    rollbacks: list[dict[str, Any]] = []
    rollback_by_new_round: dict[int, tuple[int, Any]] = {}
    for item in raw_rollbacks[:_MAX_ITEMS]:
        if not isinstance(item, dict):
            continue
        new_round = _int_or_none(item.get("new_round"))
        to_round = _int_or_none(item.get("to_round"))
        if new_round is not None and to_round is not None:
            rollback_by_new_round[new_round] = (to_round, item.get("target_head"))
        rollbacks.append(
            {
                "from_round": _int_or_none(item.get("from_round")),
                "to_round": to_round,
                "new_round": new_round,
                "target_head": item.get("target_head"),
                "decision_id": item.get("decision_id"),
            }
        )

    baseline_head = initial_context.get("workspace_baseline_head")
    surviving_round: int | None = None
    surviving_attempt: str | None = None
    surviving_head: Any = baseline_head
    round_attempts: dict[int, str | None] = {}
    slots = None
    try:
        slots = engine.trial_slots(run)
    except (KeyError, ValueError, TypeError):
        slots = None

    steps: list[dict[str, Any]] = []
    history = _as_list(run.get("round_history"))
    all_entries = [*history, run]

    for entry in all_entries:
        if not isinstance(entry, dict):
            continue
        rnum = _int_or_none(entry.get("round"))
        raw_settlement = entry.get("settlement")
        settlement = raw_settlement if isinstance(raw_settlement, dict) else None
        is_review_skip = isinstance(entry.get("review_skip"), dict)
        writer_attempt, retry_prev = _writer_attempt_for_entry(
            entry,
            primary_writer=primary_writer,
            writers=writers,
            reviewers=reviewers,
        )

        incumbent_from_owner: tuple[str | None, int | None] | None = None
        if slots is not None and rnum is not None:
            try:
                incumbent_from_owner = engine.incumbent_at(run, rnum, slots)
            except (KeyError, ValueError, TypeError):
                incumbent_from_owner = None

        # Parent linkage delegates to `_rounds.incumbent_at` when trial slots exist;
        # otherwise respects explicit rollbacks and surviving incumbent (never promoting skips or discarded rounds).
        if incumbent_from_owner is not None:
            owner_head, owner_source_round = incumbent_from_owner
            step_parent_round = owner_source_round
            step_parent_attempt = (
                retry_prev
                if retry_prev
                else (round_attempts.get(owner_source_round) if owner_source_round is not None else None)
            )
            step_comparator = (
                settlement.get("comparator_commit")
                if settlement and settlement.get("comparator_commit")
                else owner_head
            )
        elif rnum is not None and rnum in rollback_by_new_round:
            step_parent_round, rb_head = rollback_by_new_round[rnum]
            step_parent_attempt = round_attempts.get(step_parent_round)
            if rb_head is not None:
                surviving_head = rb_head
            step_comparator = (
                settlement.get("comparator_commit")
                if settlement and settlement.get("comparator_commit")
                else surviving_head
            )
        else:
            step_parent_round = (
                _int_or_none(settlement.get("parent_round"))
                if settlement and _int_or_none(settlement.get("parent_round")) is not None
                else surviving_round
            )
            if retry_prev:
                step_parent_attempt = retry_prev
            elif settlement and isinstance(settlement.get("parent_attempt"), str) and settlement["parent_attempt"]:
                step_parent_attempt = settlement["parent_attempt"]
            else:
                step_parent_attempt = surviving_attempt
            step_comparator = (
                settlement.get("comparator_commit")
                if settlement and settlement.get("comparator_commit")
                else surviving_head
            )

        candidate_id: Any = None
        if settlement is not None and settlement.get("measured_candidate"):
            candidate_id = settlement.get("measured_candidate")
        else:
            candidate_id = writer_attempt

        step: dict[str, Any] = {
            "round": rnum,
            "parent_round": step_parent_round,
            "parent_attempt": step_parent_attempt,
            "writer_attempt": writer_attempt,
            "candidate": candidate_id,
            "comparator_commit": step_comparator,
        }
        if is_review_skip:
            step["review_skip"] = True
            skip_reason = _as_dict(entry.get("review_skip")).get("reason")
            if isinstance(skip_reason, str) and skip_reason:
                step["outcome_reason"] = _clip(skip_reason)
        if settlement is not None:
            for key in (
                "candidate_disposition",
                "measured_candidate",
                "measured_delta_summary",
                "outcome_reason",
                "verdict",
                "measurement_sha256",
            ):
                if settlement.get(key) is not None:
                    step[key] = _clip(settlement[key]) if isinstance(settlement[key], str) else settlement[key]
        steps.append(step)

        if rnum is not None:
            round_attempts[rnum] = writer_attempt

        # Fallback incumbent tracking (for non-trial or unverified partial docs):
        # NEVER promote clean exploration skips, diagnostic_only, or discarded rounds as the next parent.
        if entry is not run:
            disposition = settlement.get("candidate_disposition") if settlement else None
            verdict = settlement.get("verdict") if settlement else None
            non_advancing_trial = (
                is_review_skip
                or (bool(entry.get("partial")) and settlement is None)
                or disposition in {"discard_to_incumbent", "diagnostic_only"}
                or (settlement is not None and verdict == "request-changes" and disposition != "advance_incumbent")
            )
            if not non_advancing_trial:
                surviving_round = rnum
                if writer_attempt:
                    surviving_attempt = writer_attempt
                if settlement and settlement.get("working_incumbent_head"):
                    surviving_head = settlement["working_incumbent_head"]
                elif settlement and settlement.get("measured_candidate") and disposition == "advance_incumbent":
                    surviving_head = settlement["measured_candidate"]

    current_step = steps[-1] if steps else {}
    explicit_parent_round = _int_or_none(run.get("parent_round"))
    parent_round = explicit_parent_round if explicit_parent_round is not None else current_step.get("parent_round")
    raw_parent_attempt = run.get("parent_attempt")
    parent_attempt = (
        raw_parent_attempt
        if isinstance(raw_parent_attempt, str) and raw_parent_attempt
        else current_step.get("parent_attempt")
    )

    prior_review = initial_context.get("prior_review_run_id") or config.get("prior_review")
    truncated = len(steps) > _MAX_ITEMS
    return (
        {
            "parent_round": parent_round,
            "parent_attempt": parent_attempt,
            "writer_leaf": primary_writer,
            "baseline_head": baseline_head,
            "working_incumbent_head": run.get("working_incumbent_head"),
            "prior_review_run_id": str(prior_review) if isinstance(prior_review, str) and prior_review else None,
            "rollbacks": rollbacks,
            "steps": steps[-_MAX_ITEMS:],
        },
        truncated,
    )


def _extract_alternatives(run: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    items: list[dict[str, Any]] = []
    truncated = False

    def add(source: str, label: Any, reason: Any = None, *, round_num: int | None = None, options: Any = None) -> None:
        nonlocal truncated
        clean_label = _clip(label)
        clean_reason = _clip(reason)
        if not clean_label and not clean_reason:
            return
        if len(items) >= _MAX_ITEMS:
            truncated = True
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
            entry.get("note") or entry.get("reason"),
            round_num=_int_or_none(entry.get("round")),
            options=entry.get("options"),
        )

    pending = run.get("pending_decision")
    if isinstance(pending, dict):
        add(
            "pending_gate",
            pending.get("short_node") or pending.get("node") or "gate",
            pending.get("kind") or "checkpoint",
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

    return items, truncated


def _extract_candidates_failures_and_verdicts(
    run: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, bool]]:
    """Separate rejected candidates (writer/measured identity), failed leaf attempts, and reviewer verdicts."""
    writers, reviewers, primary_writer = _leaf_roles(run)
    rejected: list[dict[str, Any]] = []
    rejected_keys: set[tuple[Any, str]] = set()
    failed_attempts: list[dict[str, Any]] = []
    failed_keys: set[tuple[Any, str, str]] = set()
    reviewer_verdicts: list[dict[str, Any]] = []
    verdict_keys: set[tuple[Any, str, str, str]] = set()
    truncated = {"rejected_candidates": False, "failed_attempts": False, "reviewer_verdicts": False}

    def add_rejected(
        *,
        round_num: int | None,
        candidate: Any,
        disposition: Any,
        reason: Any,
        abandoned_ref: Any = None,
        falsified_constraints: Any = None,
        candidate_commit: Any = None,
        shot_status: Any = None,
        op_id: Any = None,
        ordinal: int | None = None,
        source: str,
    ) -> None:
        cand_s = _clip(candidate, 128) or "unknown"
        commit_s = _clip(candidate_commit, 128) if isinstance(candidate_commit, str) and candidate_commit else None
        status_s = _clip(shot_status, 64) if isinstance(shot_status, str) and shot_status else None
        key = (round_num, cand_s)
        if key in rejected_keys:
            return
        rejected_keys.add(key)
        if len(rejected) >= _MAX_ITEMS:
            truncated["rejected_candidates"] = True
            return
        entry: dict[str, Any] = {
            "round": round_num,
            "candidate": cand_s,
            "disposition": _clip(disposition, 64) or "rejected",
            "reason": _clip(reason) or None,
            "source": source,
        }
        if commit_s:
            entry["candidate_commit"] = commit_s
        if status_s:
            entry["status"] = status_s
        if isinstance(op_id, str) and op_id:
            entry["op_id"] = _clip(op_id, 128)
        if ordinal is not None:
            entry["ordinal"] = ordinal
        if isinstance(abandoned_ref, str) and abandoned_ref:
            entry["abandoned_ref"] = _clip(abandoned_ref, 160)
        if isinstance(falsified_constraints, list) and falsified_constraints:
            entry["falsified_constraints"] = [_clip(c, 120) for c in falsified_constraints[:8]]
        rejected.append(entry)

    def add_failed(round_num: int | None, leaf: str, attempt: Any, reason: Any) -> None:
        att_s = _clip(attempt, 128) or leaf
        key = (round_num, leaf, att_s)
        if key in failed_keys:
            return
        failed_keys.add(key)
        if len(failed_attempts) >= _MAX_ITEMS:
            truncated["failed_attempts"] = True
            return
        failed_attempts.append(
            {
                "round": round_num,
                "leaf": _clip(leaf, 128),
                "attempt": att_s,
                "reason": _clip(reason) or "failed",
            }
        )

    def add_verdict(round_num: int | None, leaf: str, attempt: Any, verdict: str, constraints: Any = None) -> None:
        att_s = _clip(attempt, 128) or leaf
        key = (round_num, leaf, att_s, verdict)
        if key in verdict_keys:
            return
        verdict_keys.add(key)
        if len(reviewer_verdicts) >= _MAX_ITEMS:
            truncated["reviewer_verdicts"] = True
            return
        row: dict[str, Any] = {
            "round": round_num,
            "leaf": _clip(leaf, 128),
            "attempt": att_s,
            "verdict": _clip(verdict, 64),
        }
        if isinstance(constraints, list) and constraints:
            row["falsified_constraints"] = [_clip(c, 120) for c in constraints[:8]]
        reviewer_verdicts.append(row)

    history = _as_list(run.get("round_history"))
    for entry in (*history, run):
        if not isinstance(entry, dict):
            continue
        rnum = _int_or_none(entry.get("round"))
        writer_attempt, _ = _writer_attempt_for_entry(
            entry,
            primary_writer=primary_writer,
            writers=writers,
            reviewers=reviewers,
        )

        # 1. Trial settlements (authoritative measured candidate rejections).
        raw_settlement = entry.get("settlement")
        settlement = raw_settlement if isinstance(raw_settlement, dict) else None
        if settlement is not None:
            disp = settlement.get("candidate_disposition")
            verdict = settlement.get("verdict")
            falsified = settlement.get("falsified_constraints")
            downgrade = settlement.get("downgrade_reason")
            cand = settlement.get("measured_candidate") or writer_attempt or settlement.get("artifact_sha256")
            if disp == "discard_to_incumbent" or (
                verdict == "request-changes" and disp not in {"advance_incumbent", "diagnostic_only"}
            ):
                add_rejected(
                    round_num=rnum,
                    candidate=cand or f"round-{rnum}",
                    disposition=disp or verdict or "discard_to_incumbent",
                    reason=settlement.get("outcome_reason") or downgrade or settlement.get("review_summary") or verdict,
                    abandoned_ref=settlement.get("abandoned_ref"),
                    falsified_constraints=falsified,
                    source="settlement",
                )

        # 2. Per-round `trial_measurements` shot history (per _measurement_history.shots and trial_custody statuses).
        rejected_shot_statuses = {
            "oom",
            "numerical_rejected",
            "infra_failed",
            "timed_out",
            "incomplete",
            "failed",
            "rejected",
            "cancelled",
        }
        for shot in _as_list(entry.get("trial_measurements")):
            if not isinstance(shot, dict):
                continue
            status = shot.get("status")
            quality = shot.get("quality_passed")
            disposition = shot.get("disposition") or shot.get("candidate_disposition")
            non_measured_status = isinstance(status, str) and bool(status) and status != "measured"
            if (
                status in rejected_shot_statuses
                or non_measured_status
                or quality is False
                or disposition == "discard_to_incumbent"
                or shot.get("rejection_reason")
            ):
                commit = shot.get("candidate_commit") or shot.get("measured_candidate")
                add_rejected(
                    round_num=_int_or_none(shot.get("round")) or rnum,
                    candidate=commit or writer_attempt or shot.get("op_id"),
                    candidate_commit=commit,
                    shot_status=status,
                    op_id=shot.get("op_id"),
                    ordinal=_int_or_none(shot.get("ordinal")),
                    disposition=disposition or status or "rejected_measurement",
                    reason=shot.get("rejection_reason") or shot.get("error") or status or "quality_failed",
                    source="trial_measurement",
                )

        # 3. Node states -> separate failed leaf attempts and reviewer verdicts (NEVER mix reviewer IDs into rejected candidates!).
        nodes = _as_dict(entry.get("node_states"))
        for path, node in nodes.items():
            if not isinstance(node, dict):
                continue
            status = node.get("status")
            verdict = node.get("verdict")
            if status == "failed":
                raw_diag = node.get("failure_diagnostic")
                diag = raw_diag if isinstance(raw_diag, dict) else None
                reason = (
                    node.get("failure_kind") or (diag.get("reason") if diag else None) or node.get("error") or "failed"
                )
                add_failed(rnum, str(path), node.get("last_run_id"), reason)
            if str(path) in reviewers and isinstance(verdict, str) and verdict:
                add_verdict(rnum, str(path), node.get("last_run_id"), verdict)
                # If a non-trial round has a reviewer request-changes without a settlement, link rejection to writer candidate if present!
                if verdict == "request-changes" and settlement is None and writer_attempt is not None:
                    add_rejected(
                        round_num=rnum,
                        candidate=writer_attempt,
                        disposition="request-changes",
                        reason=f"reviewer {path} requested changes",
                        source="review_verdict",
                    )

    # 4. Explicit rejected_candidates evidence (e.g. operator/extra metadata).
    initial_context = _as_dict(run.get("initial_context"))
    extra = _as_dict(initial_context.get("extra"))
    for source_list in (run.get("rejected_candidates"), extra.get("rejected_candidates")):
        if not isinstance(source_list, list):
            continue
        for item in source_list:
            if isinstance(item, dict):
                add_rejected(
                    round_num=_int_or_none(item.get("round")),
                    candidate=item.get("candidate") or item.get("label") or item.get("id"),
                    disposition=item.get("disposition") or "rejected",
                    reason=item.get("reason") or item.get("rejection_reason"),
                    source="evidence",
                )
            elif isinstance(item, str):
                add_rejected(
                    round_num=None,
                    candidate=item,
                    disposition="rejected",
                    reason=None,
                    source="evidence",
                )

    return rejected, failed_attempts, reviewer_verdicts, truncated


def _extract_open_attempts(run: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    open_items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    truncated = False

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
        if len(open_items) >= _MAX_ITEMS:
            truncated = True
            continue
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
        if len(open_items) >= _MAX_ITEMS:
            truncated = True
            continue
        open_items.append(
            {
                "node": str(path),
                "agent_run_id": aid or None,
                "round": _int_or_none(run.get("round")),
                "status": "dispatched",
            }
        )

    return open_items, truncated


def _extract_debits(run: dict[str, Any]) -> dict[str, Any]:
    """Reuse Autopilot's live wall, tool-clock, sprint-budget, and shot accounting."""
    grants = engine.remaining_grant_balances(run)
    result: dict[str, Any] = {
        "shots_spent": grants["shots_spent"],
        "shot_limit": grants["shots_limit"],
        "shots_remaining": grants["shots_remaining"],
        "wall_seconds_elapsed": grants["wall_seconds_elapsed"],
        "pending_window_seconds": grants["pending_window_seconds"],
        "wall_seconds_effective_elapsed": grants["wall_seconds_effective_elapsed"],
        "wall_seconds_limit": grants["wall_seconds_total"],
        "wall_seconds_remaining": grants["wall_seconds_remaining"],
        "sprint_budget": grants["sprint_budget"],
        "rounds_current": grants["rounds_current"],
        "rounds_limit": grants["rounds_max"],
        "rounds_remaining": grants["rounds_remaining"],
    }
    if "tool_clock_status" in grants:
        result["tool_clock_status"] = grants["tool_clock_status"]
        result["tool_clock_remaining_seconds"] = grants["tool_clock_remaining_seconds"]
    return result


def _has_required_reviewer(run: dict[str, Any]) -> bool:
    for leaf in _as_list(run.get("leaves")):
        if not isinstance(leaf, dict):
            continue
        if leaf.get("role") == "reviewer" and leaf.get("review_requirement", "required") == "required":
            return True
    return False


def _extract_outcomes(
    run: dict[str, Any], snap: dict[str, Any], review: dict[str, Any], *, complete: bool
) -> dict[str, Any]:
    """Keep completion, acceptance, review approval, measured adoption, and landing strictly distinct."""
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
    completed = status == "completed"
    accepted = bool(complete and completed and bool(report))

    review_outcome = review.get("review_outcome") if complete else None
    all_approved = review.get("all_reviews_approved") if complete else None
    unresolved_blockers = review.get("unresolved_blockers") if (complete and review_outcome) else None
    acceptance_source = review.get("acceptance_source") if complete else None
    measured_eligible = (
        report.get("measured_adoption_eligible")
        if complete and isinstance(report.get("measured_adoption_eligible"), bool)
        else None
    )

    # Landing requires affirmative verified evidence independent of approval and manual acceptance:
    # - Incomplete receipts stay None (unknown).
    # - Trial/incumbent-tracked runs require an actual verified incumbent advancement (never diagnostic_only or unchanged baseline).
    initial_context = _as_dict(run.get("initial_context"))
    baseline_head = initial_context.get("workspace_baseline_head")
    incumbent_head = run.get("working_incumbent_head")
    settlement_raw = run.get("settlement")
    final_settlement = settlement_raw if isinstance(settlement_raw, dict) else None
    final_disposition = (final_settlement.get("candidate_disposition") if final_settlement else None) or (
        report.get("candidate_disposition") if complete else None
    )
    has_trial_slots = False
    try:
        has_trial_slots = engine.trial_slots(run) is not None
    except (KeyError, ValueError, TypeError):
        has_trial_slots = False
    is_trial_run = (
        has_trial_slots
        or final_settlement is not None
        or "working_incumbent_head" in run
        or final_disposition is not None
        or any(isinstance(e, dict) and isinstance(e.get("settlement"), dict) for e in history)
    )
    advanced_settlements = [
        e["settlement"]
        for e in (*history, run)
        if isinstance(e, dict)
        and isinstance(e.get("settlement"), dict)
        and e["settlement"].get("candidate_disposition") == "advance_incumbent"
        and not e["settlement"].get("abandoned_ref")
        and not e["settlement"].get("downgrade_reason")
    ]
    incumbent_advanced: bool | None = None
    if is_trial_run:
        if isinstance(incumbent_head, str) and incumbent_head and isinstance(baseline_head, str) and baseline_head:
            incumbent_advanced = incumbent_head != baseline_head and bool(advanced_settlements)
        elif isinstance(incumbent_head, str) and incumbent_head and advanced_settlements:
            incumbent_advanced = True
        else:
            incumbent_advanced = False

    landed: bool | None
    landing_evidence: str | None = None
    if not complete:
        landed = None
        landing_evidence = "receipts_incomplete"
    elif not completed or all_approved is False:
        landed = False
        landing_evidence = "unapproved" if all_approved is False else "not_completed"
    elif is_trial_run:
        if final_disposition in {"diagnostic_only", "discard_to_incumbent"}:
            landed = False
            landing_evidence = str(final_disposition)
        elif (
            incumbent_advanced is True
            and accepted
            and (all_approved is True or (all_approved is None and not _has_required_reviewer(run)))
        ):
            landed = True
            landing_evidence = "advance_incumbent"
        elif incumbent_advanced is False:
            landed = False
            landing_evidence = "incumbent_unchanged"
        else:
            landed = None
            landing_evidence = "unverified_trial_landing"
    elif (all_approved is True and accepted) or (all_approved is None and accepted and not _has_required_reviewer(run)):
        if measured_eligible is False:
            landed = False
            landing_evidence = "measured_adoption_ineligible"
        else:
            landed = True
            landing_evidence = "approved_acceptance"
    else:
        landed = None
        landing_evidence = "review_unknown"

    return {
        "run_status": status,
        "completed": completed,
        "receipts_complete": bool(complete),
        "accepted": accepted,
        "review_outcome": review_outcome,
        "all_reviews_approved": all_approved,
        "unresolved_blockers": unresolved_blockers,
        "acceptance_source": acceptance_source,
        "measured_adoption_eligible": measured_eligible,
        "manual_acceptance_unapproved": bool(complete and completed and all_approved is False),
        "verification_checks": checks[-_MAX_ITEMS:],
        "landing": {
            "landed": landed,
            "landing_evidence": landing_evidence,
            "candidate_disposition": final_disposition,
            "incumbent_advanced": incumbent_advanced,
            "acceptance_status": (report.get("status") if complete else None) or status,
            "working_incumbent_head": incumbent_head,
            "committed_loop_round": _int_or_none(run.get("committed_loop_round")),
            "loop_stop_reason": run.get("loop_stop_reason"),
            "stop_reason": _clip(run.get("stop_reason")) or None,
            "evidence_trust_level": (report.get("evidence_trust_level") if complete else None)
            or trust.get("evidence_trust_level"),
            "measured_adoption_eligible": measured_eligible,
        },
    }


def summarize_surface_coverage(
    surfaces: dict[str, Any],
    *,
    reconstruction_warnings: int = 0,
    external_ops_unavailable: bool = False,
) -> dict[str, Any]:
    """Project compact coverage and explicit missingness (including unknown compaction attempts)."""
    skills = surfaces.get("skills") or ()
    nodes = surfaces.get("nodes") or ()
    knowledge = surfaces.get("knowledge") or ()
    tools = surfaces.get("tools") or ()
    sections = surfaces.get("prompt_sections") or ()
    prompt_summary = surfaces.get("prompt_sections_summary") or {}
    knowledge_summary = surfaces.get("knowledge_summary") or {}
    coverage = surfaces.get("coverage") or {}

    compaction_unknown_nodes = sum(1 for n in nodes if (n.get("compaction") or {}).get("status") == "unknown")
    compaction_unknown_attempts = sum(int((n.get("compaction") or {}).get("unknown_attempts") or 0) for n in nodes)
    clipped_audits = sum(int((t.get("coverage") or {}).get("clipped_audits") or 0) for t in tools)
    incomplete_attempts = int(coverage.get("incomplete_attempts") or 0)
    sidecar_missing = int(prompt_summary.get("missing_sidecar_attempts") or 0)
    missing_pre_trunc = int(knowledge_summary.get("missing_pre_truncation_runs") or 0)
    missing_lesson_proof = int(knowledge_summary.get("missing_lesson_proof_attempts") or 0)

    reasons: list[str] = []
    if incomplete_attempts > 0:
        reasons.append("incomplete_attempts")
    if sidecar_missing > 0:
        reasons.append("sidecar_missing_attempts")
    if missing_pre_trunc > 0:
        reasons.append("missing_pre_truncation_runs")
    if missing_lesson_proof > 0:
        reasons.append("missing_lesson_proof_attempts")
    if clipped_audits > 0:
        reasons.append("clipped_audits")
    if reconstruction_warnings > 0:
        reasons.append("reconstruction_warnings")
    if external_ops_unavailable:
        reasons.append("external_ops_unavailable")
    if compaction_unknown_nodes > 0 or compaction_unknown_attempts > 0:
        reasons.append("compaction_unknown")

    surface_telemetry_complete = not any(
        v > 0
        for v in (
            incomplete_attempts,
            sidecar_missing,
            missing_pre_trunc,
            missing_lesson_proof,
            clipped_audits,
            reconstruction_warnings,
            int(external_ops_unavailable),
        )
    )
    compaction_complete = compaction_unknown_nodes == 0 and compaction_unknown_attempts == 0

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
            "compaction_unknown_attempts": compaction_unknown_attempts,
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
            "compaction_unknown_attempts": compaction_unknown_attempts,
            "clipped_audits": clipped_audits,
            "reconstruction_warnings": int(reconstruction_warnings),
            "external_ops_unavailable": bool(external_ops_unavailable),
            "surface_telemetry_complete": surface_telemetry_complete,
            "compaction_telemetry_complete": compaction_complete,
            "has_missing_data": not (surface_telemetry_complete and compaction_complete),
            "reasons": reasons,
        },
    }


def build_run_search_path(
    *,
    run: dict[str, Any],
    snap: dict[str, Any],
    complete: bool,
    classification: surface_telemetry.DispatchClassification,
    review: dict[str, Any],
    counts: Counter[str],
    external_ops_info: dict[str, Any],
    surfaces: dict[str, Any],
) -> dict[str, Any]:
    """Assemble unified read-only Search-Path facts for a single run."""
    ops_status = str(external_ops_info.get("status") or "available")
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
        for op in _as_list(external_ops_info.get("active"))
        if isinstance(op, dict)
    ]

    lineage, lineage_truncated = _extract_lineage(run)
    alternatives, alternatives_truncated = _extract_alternatives(run)
    rejected, failed_attempts, reviewer_verdicts, cand_truncated = _extract_candidates_failures_and_verdicts(run)
    open_attempts, open_attempts_truncated = _extract_open_attempts(run)

    dispatch_causes = {cause: int(counts[f"cause:{cause}"]) for cause in surface_telemetry.DISPATCH_CAUSES}
    exploration = dispatch_causes["trial_continuation"] + dispatch_causes["amendment_remeasurement"]

    truncation_flags = {
        "lineage": lineage_truncated,
        "alternatives": alternatives_truncated,
        "rejected_candidates": cand_truncated["rejected_candidates"],
        "failed_attempts": cand_truncated["failed_attempts"],
        "reviewer_verdicts": cand_truncated["reviewer_verdicts"],
        "open_attempts": open_attempts_truncated,
        "open_external_operations": bool(external_ops_info.get("truncated")),
    }

    return {
        "lineage": lineage,
        "alternatives": alternatives,
        "rejected_candidates": rejected,
        "failed_attempts": failed_attempts,
        "reviewer_verdicts": reviewer_verdicts,
        "open_attempts": open_attempts,
        "waits": {
            "status": ops_status,
            "open_external_operations": open_ops,
            "open_external_operations_total": external_ops_info.get("active_count"),
            "open_external_operations_truncated": bool(external_ops_info.get("truncated")),
            "external_operations_total": external_ops_info.get("total"),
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
        "outcomes": _extract_outcomes(run, snap, review, complete=complete),
        "surface_coverage": summarize_surface_coverage(
            surfaces,
            reconstruction_warnings=int(counts["reconstruction_warnings"]),
            external_ops_unavailable=(ops_status != "available"),
        ),
        "truncation": {**truncation_flags, "any_truncated": any(truncation_flags.values())},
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
    trunc = _as_dict(sp.get("truncation"))

    status = str(row.get("status") or "unknown")
    wall_s = row.get("wall_s")
    wall_text = f"{wall_s:.2f}s" if isinstance(wall_s, int | float) and not isinstance(wall_s, bool) else "n/a"
    shots_text = (
        f"{debits.get('shots_spent')}/{debits.get('shot_limit')}" if debits.get("shot_limit") is not None else "n/a"
    )
    sprint = _as_dict(debits.get("sprint_budget"))
    sprint_text = (
        f"{sprint.get('active_remaining_seconds')}s/{sprint.get('active_limit_seconds')}s"
        if sprint.get("active_limit_seconds") is not None
        else None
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
    if sprint_text is not None:
        badges.append(f'<span class="badge">sprint_left: {_e(sprint_text)}</span>')
    if trunc.get("any_truncated"):
        badges.append('<span class="badge badge-warn">partial lists clipped</span>')

    lineage_rows = [
        [
            str(step.get("round") if step.get("round") is not None else "—"),
            str(step.get("parent_round") if step.get("parent_round") is not None else "—"),
            str(step.get("parent_attempt") or "—"),
            str(step.get("writer_attempt") or "—"),
            str(step.get("candidate") or "—"),
            str(step.get("candidate_disposition") or step.get("verdict") or "—"),
            str(step.get("outcome_reason") or step.get("measured_delta_summary") or "—"),
        ]
        for step in _as_list(lineage.get("steps"))
        if isinstance(step, dict)
    ]

    alt_rows = [
        [
            str(alt.get("source") or "—"),
            str(alt.get("round") if alt.get("round") is not None else "—"),
            str(alt.get("label") or "—"),
            ", ".join(str(o) for o in _as_list(alt.get("options"))) or "—",
            str(alt.get("reason") or "—"),
        ]
        for alt in _as_list(sp.get("alternatives"))
        if isinstance(alt, dict)
    ]

    rej_rows = [
        [
            str(rej.get("round") if rej.get("round") is not None else "—"),
            str(rej.get("candidate") or "—"),
            str(rej.get("disposition") or "—"),
            str(rej.get("source") or "—"),
            str(rej.get("reason") or "—"),
            str(rej.get("abandoned_ref") or "—"),
        ]
        for rej in _as_list(sp.get("rejected_candidates"))
        if isinstance(rej, dict)
    ]

    failed_rows = [
        [
            str(f.get("round") if f.get("round") is not None else "—"),
            str(f.get("leaf") or "—"),
            str(f.get("attempt") or "—"),
            str(f.get("reason") or "—"),
        ]
        for f in _as_list(sp.get("failed_attempts"))
        if isinstance(f, dict)
    ]

    verdict_rows = [
        [
            str(v.get("round") if v.get("round") is not None else "—"),
            str(v.get("leaf") or "—"),
            str(v.get("attempt") or "—"),
            str(v.get("verdict") or "—"),
        ]
        for v in _as_list(sp.get("reviewer_verdicts"))
        if isinstance(v, dict)
    ]

    open_rows = [
        [
            str(op.get("node") or "—"),
            str(op.get("agent_run_id") or "—"),
            str(op.get("round") if op.get("round") is not None else "—"),
            str(op.get("status") or "—"),
        ]
        for op in _as_list(sp.get("open_attempts"))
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
        for w in _as_list(waits.get("open_external_operations"))
        if isinstance(w, dict)
    ]
    waits_empty = (
        "External operations query unavailable." if waits.get("status") != "available" else "No open external waits."
    )

    check_rows = [
        [
            str(c.get("round") if c.get("round") is not None else "—"),
            str(c.get("check_id") or "—"),
            str(c.get("status") or "—"),
            str(c.get("certifies_candidate") if c.get("certifies_candidate") is not None else "—"),
        ]
        for c in _as_list(outcomes.get("verification_checks"))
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
            f"compaction_unknown_nodes={(surf.get('nodes') or {}).get('compaction_unknown_nodes', 0)}, "
            f"unknown_attempts={(surf.get('nodes') or {}).get('compaction_unknown_attempts', 0)}",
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

    landed_val = landing.get("landed")
    landed_str = "unknown" if landed_val is None else str(landed_val).lower()
    meta_parts = [
        f"project={row.get('project')}",
        f"parent_round={lineage.get('parent_round')}",
        f"parent_attempt={lineage.get('parent_attempt')}",
        f"incumbent={lineage.get('working_incumbent_head')}",
        f"accepted={outcomes.get('accepted')}",
        f"review_outcome={outcomes.get('review_outcome')}",
        f"landed={landed_str}",
    ]

    return "".join(
        [
            '<section class="card">',
            f'<h2>Run <code>{_e(row.get("run_id"))}</code></h2>',
            f'<div class="badges">{"".join(badges)}</div>',
            f'<div class="meta">{_e(" · ".join(meta_parts))}</div>',
            "<h3>Lineage &amp; Parent Linkage</h3>",
            _render_table(
                [
                    "Round",
                    "Parent Round",
                    "Parent Attempt",
                    "Writer Attempt",
                    "Candidate",
                    "Disposition / Verdict",
                    "Reason / Delta",
                ],
                lineage_rows,
                "No lineage entries recorded.",
            ),
            "<h3>Alternatives &amp; Decisions</h3>",
            _render_table(
                ["Source", "Round", "Label", "Options", "Reason"], alt_rows, "No alternatives or decision records."
            ),
            "<h3>Rejected Candidates</h3>",
            _render_table(
                ["Round", "Candidate", "Disposition", "Source", "Reason", "Abandoned Ref"],
                rej_rows,
                "No rejected candidates recorded.",
            ),
            "<h3>Failed Leaf Attempts</h3>",
            _render_table(["Round", "Leaf", "Attempt", "Reason"], failed_rows, "No failed leaf attempts."),
            "<h3>Reviewer Verdicts</h3>",
            _render_table(["Round", "Leaf", "Attempt", "Verdict"], verdict_rows, "No reviewer verdicts recorded."),
            "<h3>Open Attempts &amp; External Waits</h3>",
            _render_table(["Node", "Attempt", "Round", "State"], open_rows, "No open attempts."),
            _render_table(["Operation ID", "Leaf", "Provider", "State", "Fence"], wait_rows, waits_empty),
            "<h3>Verification, Review &amp; Landing Outcomes</h3>",
            f'<p class="meta">status={_e(outcomes.get("run_status"))} · completed={_e(outcomes.get("completed"))} · '
            f'accepted={_e(outcomes.get("accepted"))} · receipts_complete={_e(outcomes.get("receipts_complete"))} · '
            f'review_outcome={_e(outcomes.get("review_outcome"))} · all_reviews_approved={_e(outcomes.get("all_reviews_approved"))} · '
            f'unresolved_blockers={_e(outcomes.get("unresolved_blockers"))} · landed={_e(landed_str)} · '
            f'stop_reason={_e(landing.get("stop_reason"))}</p>',
            _render_table(
                ["Round", "Check ID", "Status", "Certifies"], check_rows, "No host verification checks recorded."
            ),
            "<h3>Surface Coverage &amp; Missingness</h3>",
            f'<p class="meta">has_missing_data={_e(miss.get("has_missing_data"))} · reasons={_e(", ".join(miss.get("reasons") or ()) or "none")}</p>',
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
    """Render a strict static escaped HTML dashboard with explicit partial-window disclosure."""
    trajectories = _as_list(payload.get("trajectories"))
    coverage = _as_dict(payload.get("window_coverage"))
    is_truncated = bool(payload.get("truncated") or coverage.get("truncated"))
    returned_runs = len(trajectories)
    matched_runs = _int_or_none(coverage.get("matched_runs"))
    if matched_runs is not None and matched_runs > returned_runs:
        is_truncated = True

    any_item_clipped = any(
        bool(_as_dict(_as_dict(r.get("search_path")).get("truncation")).get("any_truncated"))
        for r in trajectories
        if isinstance(r, dict)
    )
    partial = is_truncated or any_item_clipped

    total_retries = sum(int(r.get("retries") or 0) for r in trajectories if isinstance(r, dict))
    total_exploration = sum(
        int((_as_dict(_as_dict(r.get("search_path")).get("retry_vs_exploration"))).get("exploration") or 0)
        for r in trajectories
        if isinstance(r, dict)
    )
    total_rejected = sum(
        len(_as_list(_as_dict(r.get("search_path")).get("rejected_candidates")))
        for r in trajectories
        if isinstance(r, dict)
    )
    total_open_attempts = sum(
        len(_as_list(_as_dict(r.get("search_path")).get("open_attempts"))) for r in trajectories if isinstance(r, dict)
    )
    total_open_waits = 0
    unavailable_wait_runs = 0
    for r in trajectories:
        if not isinstance(r, dict):
            continue
        waits_obj = _as_dict(_as_dict(r.get("search_path")).get("waits"))
        wait_total = waits_obj.get("open_external_operations_total")
        if waits_obj.get("status") != "available" or wait_total is None:
            unavailable_wait_runs += 1
        else:
            total_open_waits += int(wait_total)
    if unavailable_wait_runs == 0:
        waits_stat_str = str(total_open_waits)
    elif unavailable_wait_runs == len(trajectories) and trajectories:
        waits_stat_str = "unknown"
    else:
        waits_stat_str = f"{total_open_waits} (+{unavailable_wait_runs} unknown)"
    missing_runs = sum(
        1
        for r in trajectories
        if isinstance(r, dict)
        and bool(
            _as_dict(_as_dict(_as_dict(r.get("search_path")).get("surface_coverage")).get("missingness")).get(
                "has_missing_data"
            )
        )
    )

    suffix = " (Displayed)" if partial else ""
    runs_val = f"{returned_runs}/{matched_runs}" if matched_runs is not None and is_truncated else str(returned_runs)
    stats = [
        (f"Runs{suffix}", runs_val),
        (f"Exploration Dispatches{suffix}", str(total_exploration)),
        (f"Error Retries{suffix}", str(total_retries)),
        (f"Rejected Candidates{suffix}", str(total_rejected)),
        (f"Open Attempts / Waits{suffix}", f"{total_open_attempts} / {waits_stat_str}"),
        (f"Runs With Missingness{suffix}", str(missing_runs)),
    ]
    stats_html = "".join(
        f'<div class="stat"><div class="stat-label">{_e(label)}</div><div class="stat-value">{_e(val)}</div></div>'
        for label, val in stats
    )

    notice_parts: list[str] = []
    if is_truncated:
        if matched_runs is not None:
            notice_parts.append(
                f"Partial window: displaying {returned_runs} of {matched_runs} matching runs (output truncated at byte limit)."
            )
        else:
            notice_parts.append(f"Partial window: displaying {returned_runs} runs (output truncated at byte limit).")
    if any_item_clipped:
        notice_parts.append("One or more per-run detail lists were capped; totals reflect displayed items only.")
    if unavailable_wait_runs > 0:
        notice_parts.append(f"External operation wait counts were unavailable for {unavailable_wait_runs} run(s).")
    notice_html = f'<div class="notice-warn">{_e(" ".join(notice_parts))}</div>' if notice_parts else ""

    if trajectories:
        cards_html = "".join(_render_run_card(row) for row in trajectories if isinstance(row, dict))
    elif is_truncated:
        cards_html = (
            '<p class="empty">Matching trajectories were omitted because the first entry exceeded the output size limit. '
            "Narrow --project, --workflow, or --window.</p>"
        )
    else:
        cards_html = '<p class="empty">No matching trajectories in window.</p>'

    body = "".join(
        [
            f"<h1>{_e(title)}</h1>",
            '<p class="meta">Read-only Search-Path projection (<code>execution_authorized=false</code>). Static offline HTML with zero scripts or network fetches.</p>',
            notice_html,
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


def write_static_html(
    path: Path | str,
    html_content: str,
    *,
    on_staged: Callable[[], None] | None = None,
) -> Path:
    """Atomically write static HTML anchored to the verified directory descriptor on POSIX."""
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
            if fd is not None:
                assets.write_atomic_bytes_at(fd, absolute.name, encoded, mode=0o600, on_staged=on_staged)
            else:
                if on_staged is not None:
                    on_staged()
                assets.write_atomic_bytes(absolute, encoded, mode=0o600, exclusive=False)
    except OSError as error:
        if error.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise ValueError("HTML export requires real non-symlink directories") from error
        raise
    return absolute
