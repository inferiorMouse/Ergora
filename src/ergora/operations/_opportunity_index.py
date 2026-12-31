"""Pure deterministic positive-RSI & model-unhobbling opportunity discovery."""

from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from statistics import median
from time import monotonic
from typing import Any, TypeGuard

from ergora import __version__
from ergora.identity import canonical_sha256
from ergora.improvement import rsi_custody

IMPROVEMENT_OBJECTIVES = frozenset({"efficiency", "capability", "simplification", "reliability"})
OPPORTUNITY_FAMILIES = (
    "efficient_success_pattern",
    "recurring_execution_overhead",
    "assumption_revalidation",
)
EXECUTION_COMPLETED_STATUSES = frozenset({"completed", "awaiting_acceptance"})
SETTLED_STATUSES = frozenset({
    "completed",
    "awaiting_acceptance",
    "failed",
    "expired",
    "cancelled",
    "stopped",
    "aborted",
})

_MIN_CACHE_TOKENS = 32_000
_LOW_CACHE_HIT_RATE = 0.55
_MIN_UNIQUE_READ_BYTES = 32_768
_HIGH_REPEATED_READ_RATIO = 0.30
_MIN_REPEATED_READ_RUNS = 2
_MIN_REPEATED_READ_DISTINCT_TASKS = 2
_MAX_READ_BYTE_COUNTER = (1 << 63) - 1
_MIN_DISPERSION_RUNS = 2
_DISPERSION_RATIO = 1.5
_MIN_RELIABILITY_RUNS = 3
_LOW_COMPLETION_RATE = 0.70
_HIGH_RETRY_RATE = 0.5
_MIN_UNUSED_GRANT_RUNS = 3
_MIN_TOPOLOGY_RUNS = 2
_MIN_TOPOLOGY_LEAVES = 4
_MIN_TOPOLOGY_SERIAL_DEPTH = 4
_MIN_TOPOLOGY_READONLY_RATIO = 0.50
_MIN_REVIEW_INDEPENDENCE_RUNS = 2
_MIN_SAME_REGIME_ZERO_REJECT_RUNS = 3
_MIN_REVIEW_FRICTION_RUNS = 3
_MIN_REVIEW_FRICTION_DISTINCT_TASKS = 2
_HIGH_REVIEW_REJECTION_RATE = 0.80
_MIN_REASONING_RUNS = 2
_MIN_REASONING_TOKENS = 40_000
_MIN_REASONING_TO_VISIBLE_RATIO = 8.0
_MIN_LEAF_SKEW_RUNS = 3
_MIN_LEAF_SERIAL_SHARE = 0.60
_MIN_LEAF_TIMEOUT_RETRY_RATE = 0.40
_MIN_LEAF_PARALLEL_SKEW_RATIO = 2.0


def _is_number(value: Any) -> TypeGuard[int | float]:
    return type(value) in (int, float) and math.isfinite(value)


_SETTLED_DECISION_KINDS = frozenset({
    "budget_exhausted",
    "provider_quota_exhausted",
    "provider_content_policy_rejected",
})


def _is_budget_timeout(stop_reason: Any, status: Any = None, pending_decision_kind: Any = None) -> bool:
    if status == "expired" or pending_decision_kind == "budget_exhausted":
        return True
    sr = str(stop_reason or "").lower()
    return "wall_seconds" in sr or "budget_exhausted" in sr or "wall_timeout" in sr


def _is_settled_run(row: Mapping[str, Any]) -> bool:
    status = row.get("status")
    if status in SETTLED_STATUSES:
        return True
    if status == "awaiting_decision":
        pkind = row.get("pending_decision_kind")
        stop_reason = row.get("stop_reason") if "stop_reason" in row else (row.get("summary") or {}).get("stop_reason")
        return pkind in _SETTLED_DECISION_KINDS or _is_budget_timeout(stop_reason, status, pkind)
    return False


def _has_regime_divergence(run_regime_sets: Sequence[frozenset[str]]) -> bool:
    """Require non-subset divergence so early-stopping heterogeneous runs do not false-fire."""
    unique_sets = list(dict.fromkeys(s for s in run_regime_sets if s))
    if len(unique_sets) < 2:
        return False
    return any(
        not (a <= b or b <= a)
        for i, a in enumerate(unique_sets)
        for b in unique_sets[i + 1:]
    )


def opportunity_key(
    project: str,
    family: str,
    target_id: str,
    workflow_id: str,
    model_id: str = "",
) -> str:
    """Stable key for one positive-RSI opportunity within a project, workflow, and model."""
    return canonical_sha256([project, family, target_id, workflow_id, model_id])


def _distinct_task_count(rows: Sequence[Mapping[str, Any]]) -> int:
    roots = {
        (
            row.get("project") or "",
            row.get("workflow_id") or "",
            (row.get("summary") or {}).get("manifest_digest") or row.get("run_id") or "",
        )
        for row in rows
    }
    return len(roots)


def _opportunity(
    *,
    project: str,
    family: str,
    objective: str,
    target_surface: str,
    target_id: str,
    workflow_id: str,
    model_id: str,
    observed: str,
    why_it_matters: str,
    uncertainty: str,
    arms: list[str],
    predeclared_criteria: str,
    eligible_runs: int,
    distinct_tasks: int,
    witness_run_ids: Sequence[str],
    priority_score: float,
    metrics: Mapping[str, Any],
    dismissed_keys: set[str] | frozenset[str],
    key_model_id: str | None = None,
    max_witnesses: int | None = 6,
) -> dict[str, Any]:
    if objective not in IMPROVEMENT_OBJECTIVES:
        raise ValueError(f"Unsupported improvement objective: {objective}")
    key_model = model_id if key_model_id is None else key_model_id
    key = opportunity_key(project, family, target_id, workflow_id, key_model)
    witnesses = list(dict.fromkeys(r for r in witness_run_ids if isinstance(r, str) and r))
    if max_witnesses is not None:
        witnesses = witnesses[:max_witnesses]
    return {
        "opportunity_key": key,
        "kind": "opportunity",
        "family": family,
        "objective": objective,
        "project": project,
        "workflow_id": workflow_id,
        "model_id": model_id or None,
        "target": {"surface": target_surface, "id": target_id},
        "observed": observed,
        "why_it_matters": why_it_matters,
        "uncertainty": uncertainty,
        "suggested_comparison": {
            "objective": objective,
            "arms": arms,
            "predeclared_criteria": predeclared_criteria,
            "target": {"surface": target_surface, "id": target_id},
        },
        "statistical_unit": {
            "eligible_runs": eligible_runs,
            "distinct_tasks": distinct_tasks,
            "witness_run_ids": witnesses,
        },
        "metrics": dict(metrics),
        "priority_score": round(priority_score, 4),
        "dismissed": key in dismissed_keys,
        "execution_authorized": False,
        "advisory_only": True,
    }


def annotate_dismissals(
    report: dict[str, Any],
    is_dismissed: Callable[[str, str], bool],
) -> dict[str, Any]:
    """Annotate every project-scoped opportunity with dismissal status and refresh ranking/summary."""
    items: list[dict[str, Any]] = report.get("opportunities") or []
    for item in items:
        owner = item.get("project")
        if isinstance(owner, str) and owner and owner != "*":
            item["dismissed"] = bool(is_dismissed(owner, item["opportunity_key"]))
    items.sort(key=lambda x: (x["dismissed"], -x["priority_score"], x["family"], x["opportunity_key"]))
    by_objective = Counter(item["objective"] for item in items if not item["dismissed"])
    by_family = Counter(item["family"] for item in items if not item["dismissed"])
    report["summary"] = {
        "total": len(items),
        "active": sum(1 for item in items if not item["dismissed"]),
        "dismissed": sum(1 for item in items if item["dismissed"]),
        "by_objective": dict(sorted(by_objective.items())),
        "by_family": dict(sorted(by_family.items())),
    }
    return report


def derive_opportunities(
    buckets: Sequence[Mapping[str, Any]],
    surfaces: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    audit: Mapping[str, Any] | None = None,
    *,
    project: str | None = None,
    objective: str | None = None,
    dismissed_keys: set[str] | frozenset[str] = frozenset(),
    max_witnesses: int | None = 6,
    surfaces_by_project: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Derive deterministic positive-RSI & model-unhobbling opportunities over read-only telemetry."""
    from ergora.operations import surface_telemetry

    if objective is not None and objective not in IMPROVEMENT_OBJECTIVES:
        raise ValueError(f"Unsupported improvement objective: {objective}")

    row_projects = {str(r["project"]) for r in rows if r.get("project")}
    bucket_projects = {str(b["project"]) for b in buckets if b.get("project")}
    all_projects = row_projects | bucket_projects
    scope_project = project or (next(iter(all_projects)) if len(all_projects) == 1 else "*")

    rows_by_proj_wf: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    rows_by_proj_bucket: dict[tuple[str, str, str], list[Mapping[str, Any]]] = defaultdict(list)
    rows_by_wf_scale_unscoped: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    rows_by_wf_unscoped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    row_by_run_id: dict[str, Mapping[str, Any]] = {}
    for row in rows:
        r_proj = str(row.get("project") or project or scope_project)
        wf = str(row.get("workflow_id") or "unknown")
        scale = str(row.get("scale_bucket") or "unknown")
        rows_by_proj_wf[(r_proj, wf)].append(row)
        rows_by_proj_bucket[(r_proj, wf, scale)].append(row)
        rows_by_wf_scale_unscoped[(wf, scale)].append(row)
        rows_by_wf_unscoped[wf].append(row)
        if isinstance(row.get("run_id"), str) and row["run_id"]:
            row_by_run_id[row["run_id"]] = row

    buckets_by_proj_wf: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    scoped_buckets: list[tuple[str, str, str, Mapping[str, Any]]] = []
    for bucket in buckets:
        wf = str(bucket.get("workflow_id") or "unknown")
        scale = str(bucket.get("scale_bucket") or "unknown")
        if bucket.get("project"):
            b_proj = str(bucket["project"])
        elif project is not None:
            b_proj = str(project)
        else:
            candidates = rows_by_wf_scale_unscoped.get((wf, scale)) or rows_by_wf_unscoped.get(wf) or ()
            cand_projs = {str(r["project"]) for r in candidates if r.get("project")}
            b_proj = next(iter(cand_projs)) if len(cand_projs) == 1 else scope_project
        buckets_by_proj_wf[(b_proj, wf)].append(bucket)
        scoped_buckets.append((b_proj, wf, scale, bucket))

    items: list[dict[str, Any]] = []

    # 1 & 3. Workflow-level families grouped by (project, workflow_id) using canonical shared keys
    all_proj_wfs = sorted(set(buckets_by_proj_wf) | set(rows_by_proj_wf))
    for b_proj, wf in all_proj_wfs:
        wf_buckets = buckets_by_proj_wf.get((b_proj, wf), ())
        wf_rows = rows_by_proj_wf.get((b_proj, wf), ())

        # 1. Family: assumption_revalidation — Model-generation / backend regime shifts
        bucket_regimes = {
            f"{m.get('backend')}/{m.get('model')}"
            for b in wf_buckets
            for m in (b.get("by_backend_model") or ())
            if m.get("backend") not in (None, "", "unknown") and m.get("model") not in (None, "", "unknown")
        }
        per_run_sets = [
            frozenset(str(x) for x in r["model_regimes"] if x)
            for r in wf_rows
            if isinstance(r.get("model_regimes"), list | tuple | set | frozenset) and r["model_regimes"]
        ]
        row_regimes = {reg for s in per_run_sets for reg in s}
        distinct_regimes = sorted(bucket_regimes | row_regimes)
        total_wf_runs = (
            sum(int(b.get("total") or 0) for b in wf_buckets)
            if wf_buckets
            else len(wf_rows)
        )
        completed_wf_runs = (
            sum(int(b.get("completed") or 0) for b in wf_buckets)
            if wf_buckets
            else sum(1 for r in wf_rows if r.get("status") == "completed")
        )
        has_regime_shift = (
            _has_regime_divergence(per_run_sets)
            if per_run_sets
            else (len(distinct_regimes) >= 2 and total_wf_runs >= 2)
        )
        if has_regime_shift and len(distinct_regimes) >= 2:
            model_sig = "+".join(distinct_regimes)
            regime_witness_rows = [
                r for r in wf_rows
                if isinstance(r.get("model_regimes"), list | tuple | set | frozenset) and r["model_regimes"]
            ] or list(wf_rows)
            items.append(_opportunity(
                project=b_proj,
                family="assumption_revalidation",
                objective="simplification",
                target_surface="workflow",
                target_id=wf,
                workflow_id=wf,
                model_id=model_sig,
                key_model_id="",
                observed=(
                    f"Workflow {wf} ran across {len(distinct_regimes)} distinct model regimes "
                    f"({', '.join(distinct_regimes)}) over {total_wf_runs} run(s)."
                ),
                why_it_matters=(
                    "Scaffolds, prompt reminders, or extra steps added for earlier models may now be dead weight "
                    "or add token/latency tax under newer frontier regimes."
                ),
                uncertainty=(
                    "Regime presence alone does not prove a specific instruction is obsolete; verify with "
                    "2-arm incumbent-vs-simplified comparison on protected controls before deleting."
                ),
                arms=["incumbent", "simplified"],
                predeclared_criteria="simplification: strictly fewer prompt_bytes/nodes/tools with zero protected_regressions and non-regressing quality/D4",
                eligible_runs=total_wf_runs,
                distinct_tasks=_distinct_task_count(wf_rows),
                witness_run_ids=[str(r["run_id"]) for r in regime_witness_rows if r.get("run_id")],
                priority_score=85.0 + min(10.0, float(len(distinct_regimes) * 2)),
                metrics={"regimes": distinct_regimes, "total_runs": total_wf_runs, "completed": completed_wf_runs},
                dismissed_keys=dismissed_keys,
                max_witnesses=max_witnesses,
            ))

        # 3. Family: recurring_execution_overhead — Reliability / completion / retry drag (D4)
        # Restrict reliability denominator to settled runs (including budget/quota-exhausted awaiting_decision pauses)
        # so in-flight running/stopping runs never false-fire while real wall_seconds timeouts are always observed.
        settled_rows = [r for r in wf_rows if _is_settled_run(r)]
        has_bucket_statuses = bool(wf_buckets) and all(isinstance(b.get("status_counts"), Mapping) for b in wf_buckets)
        if wf_rows:
            settled_total = len(settled_rows)
            exec_completed = sum(1 for r in settled_rows if r.get("status") in EXECUTION_COMPLETED_STATUSES)
        elif has_bucket_statuses:
            settled_total = sum(
                c
                for b in wf_buckets
                for s, c in (b.get("status_counts") or {}).items()
                if s in SETTLED_STATUSES and type(c) is int
            )
            exec_completed = sum(
                c
                for b in wf_buckets
                for s, c in (b.get("status_counts") or {}).items()
                if s in EXECUTION_COMPLETED_STATUSES and type(c) is int
            )
        else:
            settled_total = 0
            exec_completed = 0

        total_failure_retries = 0.0
        completed_for_retries = 0
        for b in wf_buckets:
            causes = b.get("dispatch_causes")
            b_comp = b.get("completed")
            b_comp_int = b_comp if type(b_comp) is int else 0
            if isinstance(causes, Mapping) and type(causes.get("failure_retry")) is int:
                total_failure_retries += float(causes["failure_retry"])
                completed_for_retries += b_comp_int
            else:
                rate_val = (b.get("outcome_normalized") or {}).get("failure_retries_per_completed_run")
                if _is_number(rate_val) and b_comp_int > 0:
                    total_failure_retries += float(rate_val) * b_comp_int
                    completed_for_retries += b_comp_int
        retry_per_done = round(total_failure_retries / completed_for_retries, 6) if completed_for_retries > 0 else None

        exec_rate = exec_completed / settled_total if settled_total > 0 else 1.0
        row_budget_timeouts = sum(
            1
            for r in settled_rows
            if r.get("budget_timeout") is True
            or _is_budget_timeout(
                r.get("stop_reason") if "stop_reason" in r else (r.get("summary") or {}).get("stop_reason"),
                r.get("status"),
                r.get("pending_decision_kind"),
            )
        )
        bucket_budget_timeouts = sum(
            int(b["budget_timeouts"])
            for b in wf_buckets
            if type(b.get("budget_timeouts")) is int
        )
        if not settled_rows and has_bucket_statuses:
            budget_timeouts = sum(
                max(
                    int(b["budget_timeouts"]) if type(b.get("budget_timeouts")) is int else 0,
                    int((b.get("status_counts") or {}).get("expired") or 0)
                    if type((b.get("status_counts") or {}).get("expired")) is int
                    else 0,
                )
                for b in wf_buckets
            )
        else:
            budget_timeouts = max(row_budget_timeouts, bucket_budget_timeouts)

        has_low_completion = settled_total >= _MIN_RELIABILITY_RUNS and exec_rate < _LOW_COMPLETION_RATE
        has_high_retries = (
            exec_completed >= 2
            and _is_number(retry_per_done)
            and float(retry_per_done) >= _HIGH_RETRY_RATE
        )
        has_budget_timeouts = budget_timeouts >= 2
        if has_low_completion or has_high_retries or has_budget_timeouts:
            rel_witness_rows = settled_rows or list(wf_rows)
            items.append(_opportunity(
                project=b_proj,
                family="recurring_execution_overhead",
                objective="reliability",
                target_surface="workflow",
                target_id=f"reliability:{wf}",
                workflow_id=wf,
                model_id="",
                key_model_id="",
                observed=(
                    f"Workflow {wf} shows execution_completion={exec_completed}/{settled_total} ({exec_rate:.2f}), "
                    f"budget_timeouts={budget_timeouts}, and failure_retries_per_completed_run={retry_per_done}."
                ),
                why_it_matters=(
                    "Frequent timeouts, format retries, or manual stops burn wall/token budget and interrupt "
                    "unattended execution even when eventual outputs succeed."
                ),
                uncertainty=(
                    "Operator-initiated stops or external quota outages can depress completion_rate; inspect "
                    "individual stop reasons before changing workflow defaults."
                ),
                arms=["incumbent", "simplified", "proposed"],
                predeclared_criteria="reliability: higher D4 operational_completion_rate / lower non-exploration retries with zero D1-D3 regressions",
                eligible_runs=settled_total,
                distinct_tasks=_distinct_task_count(rel_witness_rows),
                witness_run_ids=[str(r["run_id"]) for r in rel_witness_rows if r.get("run_id")],
                priority_score=80.0 + (1.0 - exec_rate) * 15.0,
                metrics={
                    "execution_completed": exec_completed,
                    "settled_runs": settled_total,
                    "total_runs": settled_total,
                    "execution_completion_rate": round(exec_rate, 4),
                    "budget_timeouts": budget_timeouts,
                    "failure_retries_per_completed_run": retry_per_done,
                },
                dismissed_keys=dismissed_keys,
                max_witnesses=max_witnesses,
            ))

        # 3b. BS-01: Excess serial bureaucracy / topology bloat (simplification / recurring_execution_overhead)
        bloated_topology_rows = [
            r
            for r in settled_rows
            if type(r.get("leaf_count")) is int
            and type(r.get("readonly_leaf_count")) is int
            and type(r.get("serial_chain_depth")) is int
            and int(r["leaf_count"]) >= _MIN_TOPOLOGY_LEAVES
            and int(r["serial_chain_depth"]) >= _MIN_TOPOLOGY_SERIAL_DEPTH
            and int(r["readonly_leaf_count"]) / int(r["leaf_count"]) >= _MIN_TOPOLOGY_READONLY_RATIO
        ]
        if len(settled_rows) >= _MIN_TOPOLOGY_RUNS and len(bloated_topology_rows) >= _MIN_TOPOLOGY_RUNS:
            rep_leaf_count = int(median(int(r["leaf_count"]) for r in bloated_topology_rows))
            rep_ro_count = int(median(int(r["readonly_leaf_count"]) for r in bloated_topology_rows))
            rep_serial_depth = int(median(int(r["serial_chain_depth"]) for r in bloated_topology_rows))
            ro_ratio = round(rep_ro_count / max(1, rep_leaf_count), 3)
            items.append(_opportunity(
                project=b_proj,
                family="recurring_execution_overhead",
                objective="simplification",
                target_surface="workflow",
                target_id=f"topology:{wf}",
                workflow_id=wf,
                model_id="",
                key_model_id="",
                observed=(
                    f"Workflow {wf} ran {len(bloated_topology_rows)} settled run(s) with {rep_leaf_count} leaves, "
                    f"serial_chain_depth={rep_serial_depth}, and {rep_ro_count}/{rep_leaf_count} ({ro_ratio:.0%}) read-only leaves."
                ),
                why_it_matters=(
                    "Deep serial chains dominated by read-only handoff stages add cold-start latency, repeated context "
                    "loading, and handoff loss that a collapsed 2-node topology often eliminates."
                ),
                uncertainty=(
                    "Some serial stages enforce intentional trust or isolation boundaries; verify with a paired "
                    "incumbent-vs-simplified comparison on protected controls before collapsing nodes."
                ),
                arms=["incumbent", "simplified"],
                predeclared_criteria="simplification: collapse to a 2-node topology with fewer nodes/prompt_bytes and zero protected_regressions or D1-D4 regressions",
                eligible_runs=len(bloated_topology_rows),
                distinct_tasks=_distinct_task_count(bloated_topology_rows),
                witness_run_ids=[str(r["run_id"]) for r in bloated_topology_rows if r.get("run_id")],
                priority_score=76.0 + min(10.0, float(rep_serial_depth)),
                metrics={
                    "leaf_count": rep_leaf_count,
                    "readonly_leaf_count": rep_ro_count,
                    "readonly_ratio": ro_ratio,
                    "serial_chain_depth": rep_serial_depth,
                    "settled_runs": len(bloated_topology_rows),
                },
                dismissed_keys=dismissed_keys,
                max_witnesses=max_witnesses,
            ))

        # 3c. BS-02: Non-blind / advisory or same-family echo review (capability / assumption_revalidation)
        writer_reviewer_rows = [r for r in settled_rows if r.get("has_writer_and_reviewer") is True]
        if len(writer_reviewer_rows) >= _MIN_REVIEW_INDEPENDENCE_RUNS:
            weakened_rows = [r for r in writer_reviewer_rows if r.get("weakened_review_requirement") is True]
            reviewed_wr_rows = [
                r
                for r in writer_reviewer_rows
                if r.get("reviewer_completed") is True
                or (r.get("summary") or {}).get("review_outcome") is not None
                or (type(r.get("review_requests")) is int and int(r["review_requests"]) > 0)
            ]
            same_regime_reviewed = [r for r in reviewed_wr_rows if r.get("same_writer_reviewer_regime") is True]
            zero_rejections_in_same_regime = (
                len(same_regime_reviewed) >= _MIN_SAME_REGIME_ZERO_REJECT_RUNS
                and all(
                    (r.get("review_requests") or 0) == 0
                    and (r.get("review_blockers") or 0) == 0
                    and (r.get("summary") or {}).get("review_outcome") != "request-changes"
                    for r in same_regime_reviewed
                )
            )
            has_weakened_review = len(weakened_rows) >= _MIN_REVIEW_INDEPENDENCE_RUNS
            if has_weakened_review or zero_rejections_in_same_regime:
                ind_witness_rows = weakened_rows if has_weakened_review else same_regime_reviewed
                reasons: list[str] = []
                if has_weakened_review:
                    reasons.append(f"weakened review_requirement (!= 'required') on {len(weakened_rows)} run(s)")
                if zero_rejections_in_same_regime:
                    reasons.append(
                        f"same writer/reviewer model regime with 0 reviewer rejections across {len(same_regime_reviewed)} reviewed run(s)"
                    )
                items.append(_opportunity(
                    project=b_proj,
                    family="assumption_revalidation",
                    objective="capability",
                    target_surface="workflow",
                    target_id=f"review_independence:{wf}",
                    workflow_id=wf,
                    model_id="",
                    key_model_id="",
                    observed=(
                        f"Workflow {wf} pairs writer and reviewer leaves with weakened review independence: "
                        f"{'; '.join(reasons)}."
                    ),
                    why_it_matters=(
                        "Advisory-only gates or same-model-family reviewers with zero rejections risk rubber-stamping "
                        "author narratives and missing defects until post-merge quality escapes occur."
                    ),
                    uncertainty=(
                        "Zero rejections can also occur on clean patches; validate required blind diff-only review "
                        "and cross-family reviewer routing on paired fault and clean-twin controls."
                    ),
                    arms=["incumbent", "simplified", "proposed"],
                    predeclared_criteria="capability: higher defect recall on review_fault controls while keeping clean_false_block_rate == 0",
                    eligible_runs=len(ind_witness_rows),
                    distinct_tasks=_distinct_task_count(ind_witness_rows),
                    witness_run_ids=[str(r["run_id"]) for r in ind_witness_rows if r.get("run_id")],
                    priority_score=82.0 if has_weakened_review else 74.0,
                    metrics={
                        "weakened_review_runs": len(weakened_rows),
                        "same_regime_reviewed_runs": len(same_regime_reviewed),
                        "zero_rejections_same_regime": zero_rejections_in_same_regime,
                    },
                    dismissed_keys=dismissed_keys,
                    max_witnesses=max_witnesses,
                ))

        # 3d. BS-05: Chronic reviewer rejection / potential FBR drag (capability / recurring_execution_overhead)
        reviewed_settled_rows = [
            r
            for r in settled_rows
            if r.get("reviewer_completed") is True
            or (r.get("summary") or {}).get("review_outcome") is not None
            or (type(r.get("review_requests")) is int and int(r["review_requests"]) > 0)
            or (type(r.get("review_blockers")) is int and int(r["review_blockers"]) > 0)
        ]
        rejected_reviewed_rows = [
            r
            for r in reviewed_settled_rows
            if (type(r.get("review_blockers")) is int and int(r["review_blockers"]) > 0)
            or (r.get("summary") or {}).get("review_outcome") == "request-changes"
            or (type(r.get("review_requests")) is int and int(r["review_requests"]) > 0)
        ]
        reviewed_distinct = _distinct_task_count(reviewed_settled_rows)
        rejected_distinct = _distinct_task_count(rejected_reviewed_rows)
        if (
            len(reviewed_settled_rows) >= _MIN_REVIEW_FRICTION_RUNS
            and reviewed_distinct >= _MIN_REVIEW_FRICTION_DISTINCT_TASKS
            and rejected_distinct >= _MIN_REVIEW_FRICTION_DISTINCT_TASKS
            and len(rejected_reviewed_rows) / len(reviewed_settled_rows) >= _HIGH_REVIEW_REJECTION_RATE
        ):
            rej_rate = len(rejected_reviewed_rows) / len(reviewed_settled_rows)
            total_review_requests = sum(
                int(r["review_requests"])
                for r in reviewed_settled_rows
                if type(r.get("review_requests")) is int
            )
            items.append(_opportunity(
                project=b_proj,
                family="recurring_execution_overhead",
                objective="capability",
                target_surface="workflow",
                target_id=f"review_friction:{wf}",
                workflow_id=wf,
                model_id="",
                key_model_id="",
                observed=(
                    f"Workflow {wf} triggered reviewer blocks/request-changes on "
                    f"{len(rejected_reviewed_rows)}/{len(reviewed_settled_rows)} ({rej_rate:.0%}) reviewed runs "
                    f"across {reviewed_distinct} distinct task(s) (review_requests={total_review_requests})."
                ),
                why_it_matters=(
                    "Near-universal reviewer rejection often signals quota-driven or nitpick-heavy review rubrics "
                    "that inflate clean-twin False Block Rate (FBR) and waste revision rounds."
                ),
                uncertainty=(
                    "A genuinely defective batch of patches can also produce high rejection rates; test the reviewer "
                    "rubric on clean-twin (review_clean) and fault (review_fault) controls to measure true FBR."
                ),
                arms=["incumbent", "simplified", "proposed"],
                predeclared_criteria="capability: reduce clean-twin False Block Rate (FBR) to 0 without regressing review_fault defect recall",
                eligible_runs=len(reviewed_settled_rows),
                distinct_tasks=reviewed_distinct,
                witness_run_ids=[str(r["run_id"]) for r in rejected_reviewed_rows if r.get("run_id")],
                priority_score=77.0 + min(10.0, rej_rate * 10.0),
                metrics={
                    "reviewed_runs": len(reviewed_settled_rows),
                    "rejected_runs": len(rejected_reviewed_rows),
                    "rejection_rate": round(rej_rate, 4),
                    "review_requests": total_review_requests,
                },
                dismissed_keys=dismissed_keys,
                max_witnesses=max_witnesses,
            ))

        # 3e. BS-06: Uniform reasoning-token burn (efficiency / recurring_execution_overhead)
        completed_wf_rows = [r for r in wf_rows if r.get("status") in EXECUTION_COMPLETED_STATUSES]
        reasoning_total: int | None = None
        visible_total: int | None = None
        reasoning_eligible_runs = 0
        if completed_wf_rows and any(isinstance(r.get("token_coverage"), Mapping) for r in completed_wf_rows):
            complete_tok_rows = [
                r
                for r in completed_wf_rows
                if isinstance(r.get("token_coverage"), Mapping)
                and isinstance(r.get("tokens"), Mapping)
                and (r["token_coverage"].get("reasoning_tokens") or {}).get("complete") is True
                and (r["token_coverage"].get("visible_output_tokens") or {}).get("complete") is True
                and type(r["tokens"].get("reasoning_tokens")) is int
                and type(r["tokens"].get("visible_output_tokens")) is int
            ]
            if len(complete_tok_rows) == len(completed_wf_rows) and len(complete_tok_rows) >= _MIN_REASONING_RUNS:
                reasoning_total = sum(int(r["tokens"]["reasoning_tokens"]) for r in complete_tok_rows)
                visible_total = sum(int(r["tokens"]["visible_output_tokens"]) for r in complete_tok_rows)
                reasoning_eligible_runs = len(complete_tok_rows)
        elif completed_wf_runs >= _MIN_REASONING_RUNS and wf_buckets:
            bucket_toks = [
                b.get("tokens")
                for b in wf_buckets
                if isinstance(b.get("tokens"), Mapping)
                and isinstance(b.get("token_coverage"), Mapping)
                and (b["token_coverage"].get("reasoning_tokens") or {}).get("complete") is True
                and (b["token_coverage"].get("visible_output_tokens") or {}).get("complete") is True
            ]
            if (
                len(bucket_toks) == len(wf_buckets)
                and all(
                    isinstance(t, Mapping)
                    and type(t.get("reasoning_tokens")) is int
                    and int(t["reasoning_tokens"]) >= 0
                    and type(t.get("visible_output_tokens")) is int
                    and int(t["visible_output_tokens"]) >= 0
                    for t in bucket_toks
                )
            ):
                reasoning_total = sum(int(t["reasoning_tokens"]) for t in bucket_toks if isinstance(t, Mapping))
                visible_total = sum(int(t["visible_output_tokens"]) for t in bucket_toks if isinstance(t, Mapping))
                reasoning_eligible_runs = completed_wf_runs

        if (
            reasoning_total is not None
            and visible_total is not None
            and reasoning_eligible_runs >= _MIN_REASONING_RUNS
            and reasoning_total >= _MIN_REASONING_TOKENS
            and reasoning_total / max(1, visible_total) >= _MIN_REASONING_TO_VISIBLE_RATIO
        ):
            reason_ratio = reasoning_total / max(1, visible_total)
            reason_witness_rows = completed_wf_rows or list(wf_rows)
            items.append(_opportunity(
                project=b_proj,
                family="recurring_execution_overhead",
                objective="efficiency",
                target_surface="workflow",
                target_id=f"reasoning_budget:{wf}",
                workflow_id=wf,
                model_id="",
                key_model_id="",
                observed=(
                    f"Complete token telemetry on {wf} across {reasoning_eligible_runs} completed run(s) shows "
                    f"reasoning_tokens={reasoning_total:,} vs visible_output_tokens={visible_total:,} "
                    f"(ratio {reason_ratio:.1f}x)."
                ),
                why_it_matters=(
                    "Uniformly high reasoning-to-output token ratios indicate potentially over-provisioned "
                    "reasoning_effort that inflates latency and cost even when runtimes show low dispersion."
                ),
                uncertainty=(
                    "Hard verification or planning tasks may legitimately require deep reasoning; test a lower "
                    "reasoning_effort arm on independent held-out tasks and protected controls before lowering defaults."
                ),
                arms=["incumbent", "simplified", "proposed"],
                predeclared_criteria="efficiency: lower reasoning_tokens and wall time via lower reasoning_effort with preserved quality and zero protected_regressions",
                eligible_runs=reasoning_eligible_runs,
                distinct_tasks=_distinct_task_count(reason_witness_rows),
                witness_run_ids=[str(r["run_id"]) for r in reason_witness_rows if r.get("run_id")],
                priority_score=73.0 + min(15.0, reason_ratio / 5.0),
                metrics={
                    "reasoning_tokens": reasoning_total,
                    "visible_output_tokens": visible_total,
                    "reasoning_to_visible_ratio": round(reason_ratio, 3),
                    "completed_runs": reasoning_eligible_runs,
                },
                dismissed_keys=dismissed_keys,
                max_witnesses=max_witnesses,
            ))

        # 3f. Per-leaf latency & timeout skew (efficiency / reliability / recurring_execution_overhead)
        if len(settled_rows) >= _MIN_LEAF_SKEW_RUNS:
            topology_nodes: set[str] = set()
            max_declared_leaves = 0
            leaf_run_rows: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
            leaf_elapsed: dict[str, list[float]] = defaultdict(list)
            complete_leaf_elapsed: dict[str, list[float]] = defaultdict(list)
            complete_wf_elapsed_for_node: dict[str, float] = defaultdict(float)
            run_clean_maps: list[dict[str, float]] = []
            leaf_timeout_runs: Counter[str] = Counter()
            leaf_timeout_retry_runs: Counter[str] = Counter()
            leaf_timeout_attempts: Counter[str] = Counter()
            leaf_retry_attempts: Counter[str] = Counter()
            leaf_deps: dict[str, set[str]] = defaultdict(set)
            for r in settled_rows:
                lt = r.get("leaf_timings")
                if not isinstance(lt, Mapping):
                    continue
                declared_leaf_count = r.get("leaf_count")
                is_multi_leaf_run = len(lt) >= 2 or (type(declared_leaf_count) is int and declared_leaf_count >= 2)
                if not is_multi_leaf_run:
                    continue
                max_declared_leaves = max(
                    max_declared_leaves,
                    len(lt),
                    int(declared_leaf_count) if type(declared_leaf_count) is int else 0,
                )
                attempted_in_run: dict[str, tuple[float | None, bool]] = {}
                run_clean_map: dict[str, float] = {}
                for node, info in lt.items():
                    if not isinstance(node, str) or not node or not isinstance(info, Mapping):
                        continue
                    topology_nodes.add(node)
                    raw_deps = info.get("depends_on")
                    if isinstance(raw_deps, list | tuple | set | frozenset):
                        for dep in raw_deps:
                            if isinstance(dep, str) and dep and dep != node:
                                leaf_deps[node].add(dep)
                                topology_nodes.add(dep)
                    attempts = int(info.get("attempts") or 0) if type(info.get("attempts")) is int else 0
                    failed = int(info.get("failed") or 0) if type(info.get("failed")) is int else 0
                    timeouts = int(info.get("timeouts") or 0) if type(info.get("timeouts")) is int else 0
                    retries = int(info.get("failure_retries") or 0) if type(info.get("failure_retries")) is int else 0
                    raw_el = info.get("elapsed_s")
                    parsed_el: float | None = float(raw_el) if _is_number(raw_el) and float(raw_el) >= 0 else None
                    has_pos_el = parsed_el is not None and parsed_el > 0
                    attempted = attempts > 0 or failed > 0 or timeouts > 0 or retries > 0 or has_pos_el
                    if not attempted:
                        continue
                    leaf_timing_ok = info.get("timing_complete") is not False and has_pos_el
                    el_val = parsed_el if (parsed_el is not None and info.get("timing_complete") is not False) else None
                    attempted_in_run[node] = (el_val, leaf_timing_ok)
                    leaf_run_rows[node].append(r)
                    if el_val is not None:
                        leaf_elapsed[node].append(el_val)
                    if timeouts > 0:
                        leaf_timeout_runs[node] += 1
                        leaf_timeout_attempts[node] += timeouts
                    if timeouts > 0 or retries > 0:
                        leaf_timeout_retry_runs[node] += 1
                        leaf_retry_attempts[node] += retries
                    if failed == 0 and timeouts == 0 and retries == 0 and leaf_timing_ok and el_val is not None:
                        run_clean_map[node] = el_val
                if run_clean_map:
                    run_clean_maps.append(run_clean_map)
                run_timing_complete = (
                    r.get("leaf_timing_complete") is not False
                    and bool(attempted_in_run)
                    and all(ok for _, ok in attempted_in_run.values())
                )
                if run_timing_complete:
                    run_total_s = sum(el for el, _ in attempted_in_run.values() if el is not None)
                    if run_total_s > 0:
                        for node, (el_val, _) in attempted_in_run.items():
                            if el_val is not None and el_val > 0:
                                complete_leaf_elapsed[node].append(el_val)
                                complete_wf_elapsed_for_node[node] += run_total_s

            if len(topology_nodes) >= 2 or max_declared_leaves >= 2:
                ancestors: dict[str, set[str]] = {}
                for node in topology_nodes:
                    seen_anc: set[str] = set()
                    stack = [d for d in leaf_deps.get(node, ()) if d in topology_nodes]
                    while stack:
                        dep = stack.pop()
                        if dep not in seen_anc:
                            seen_anc.add(dep)
                            stack.extend(d for d in leaf_deps.get(dep, ()) if d in topology_nodes and d not in seen_anc)
                    ancestors[node] = seen_anc

                for node in sorted(leaf_run_rows):
                    node_rows = leaf_run_rows[node]
                    if len(node_rows) < _MIN_LEAF_SKEW_RUNS:
                        continue
                    node_samples = leaf_elapsed.get(node, ())
                    node_med_s = float(median(node_samples)) if node_samples else None
                    comp_samples = complete_leaf_elapsed.get(node, ())
                    comp_wf_total = complete_wf_elapsed_for_node.get(node, 0.0)
                    elapsed_share = (
                        sum(comp_samples) / comp_wf_total
                        if len(comp_samples) >= _MIN_LEAF_SKEW_RUNS and comp_wf_total > 0
                        else None
                    )
                    timeout_rate = leaf_timeout_runs[node] / len(node_rows)
                    timeout_retry_rate = leaf_timeout_retry_runs[node] / len(node_rows)

                    serial_skew = (
                        elapsed_share is not None
                        and elapsed_share >= _MIN_LEAF_SERIAL_SHARE
                        and timeout_retry_rate >= _MIN_LEAF_TIMEOUT_RETRY_RATE
                    )
                    timeout_skew = (
                        leaf_timeout_runs[node] > 0
                        and timeout_rate >= _MIN_LEAF_TIMEOUT_RETRY_RATE
                    )

                    pair_cand_medians: list[float] = []
                    pair_sib_medians: list[float] = []
                    pair_ratios: list[float] = []
                    for other in sorted(leaf_run_rows):
                        if other == node or other in ancestors.get(node, ()) or node in ancestors.get(other, ()):
                            continue
                        paired = [
                            (clean_map[node], clean_map[other])
                            for clean_map in run_clean_maps
                            if node in clean_map and other in clean_map
                        ]
                        if len(paired) >= _MIN_LEAF_SKEW_RUNS:
                            cand_med = float(median(c for c, _ in paired))
                            sib_med = float(median(s for _, s in paired))
                            if cand_med > 0 and sib_med > 0:
                                pair_cand_medians.append(cand_med)
                                pair_sib_medians.append(sib_med)
                                pair_ratios.append(float(median(c / s for c, s in paired)))
                    cand_parallel_med_s = float(median(pair_cand_medians)) if pair_cand_medians else None
                    sibling_med_s = float(median(pair_sib_medians)) if pair_sib_medians else None
                    parallel_ratio = float(median(pair_ratios)) if pair_ratios else None
                    parallel_skew = parallel_ratio is not None and parallel_ratio >= _MIN_LEAF_PARALLEL_SKEW_RATIO

                    if not (serial_skew or timeout_skew or parallel_skew):
                        continue

                    timeouts_dominate = (
                        timeout_skew
                        or (
                            leaf_timeout_runs[node] > 0
                            and serial_skew
                            and leaf_timeout_runs[node] * 2 >= leaf_timeout_retry_runs[node]
                        )
                    )
                    skew_objective = "reliability" if timeouts_dominate else "efficiency"
                    triggers: list[str] = []
                    if serial_skew and elapsed_share is not None:
                        triggers.append(
                            f"consumed {elapsed_share:.0%} of workflow leaf time with "
                            f"{timeout_retry_rate:.0%} timeout/retry rate ({leaf_timeout_runs[node]} timeout run(s))"
                        )
                    elif timeout_skew:
                        triggers.append(
                            f"timed out in {leaf_timeout_runs[node]}/{len(node_rows)} ({timeout_rate:.0%}) settled run(s)"
                        )
                    if parallel_skew and parallel_ratio is not None and sibling_med_s is not None and cand_parallel_med_s is not None:
                        triggers.append(
                            f"median {cand_parallel_med_s:.1f}s vs parallel sibling median {sibling_med_s:.1f}s ({parallel_ratio:.2f}x)"
                        )
                    priority = 76.0 + (
                        min(14.0, timeout_retry_rate * 14.0)
                        if timeouts_dominate
                        else min(14.0, ((parallel_ratio or 2.0) - 1.0) * 6.0)
                    )
                    items.append(_opportunity(
                        project=b_proj,
                        family="recurring_execution_overhead",
                        objective=skew_objective,
                        target_surface="nodes",
                        target_id=f"leaf_skew:{wf}:{node}",
                        workflow_id=wf,
                        model_id="",
                        key_model_id="",
                        observed=(
                            f"Leaf {node} in {wf} skewed across {len(node_rows)} settled run(s): "
                            f"{'; '.join(triggers)}."
                        ),
                        why_it_matters=(
                            "A single straggler or timeout-prone leaf bounds end-to-end wall time, blocks parallel "
                            "fan-in barriers, and wastes retries without improving balanced sibling leaves."
                        ),
                        uncertainty=(
                            "Skew can reflect legitimately heavier scope or a slower backend/effort route assigned to "
                            "this leaf; verify with a paired comparison before rebalancing prompts, budgets, or routing."
                        ),
                        arms=["incumbent", "simplified", "proposed"],
                        predeclared_criteria=(
                            "reliability: eliminate leaf timeout/retry drag with zero quality or D1-D3 regressions"
                            if skew_objective == "reliability"
                            else "efficiency: lower straggler leaf wall time and end-to-end latency with preserved quality"
                        ),
                        eligible_runs=len(node_rows),
                        distinct_tasks=_distinct_task_count(node_rows),
                        witness_run_ids=[str(r["run_id"]) for r in node_rows if r.get("run_id")],
                        priority_score=priority,
                        metrics={
                            "node": node,
                            "settled_runs": len(node_rows),
                            "median_elapsed_s": round(node_med_s, 3) if node_med_s is not None else None,
                            "elapsed_share": round(elapsed_share, 4) if elapsed_share is not None else None,
                            "timeout_runs": leaf_timeout_runs[node],
                            "timeout_rate": round(timeout_rate, 4),
                            "timeout_retry_rate": round(timeout_retry_rate, 4),
                            "timeout_attempts": leaf_timeout_attempts[node],
                            "failure_retries": leaf_retry_attempts[node],
                            "parallel_sibling_median_s": round(sibling_med_s, 3) if sibling_med_s is not None else None,
                            "parallel_skew_ratio": round(parallel_ratio, 3) if parallel_ratio is not None else None,
                        },
                        dismissed_keys=dismissed_keys,
                        max_witnesses=max_witnesses,
                    ))

    # 2. Family: recurring_execution_overhead — Low cache hit rate (deep-only, bucket-scoped per project)
    for b_proj, wf, scale, bucket in scoped_buckets:
        b_rows = rows_by_proj_bucket.get((b_proj, wf, scale), rows_by_proj_wf.get((b_proj, wf), ()))
        b_regimes = sorted({
            f"{m.get('backend')}/{m.get('model')}"
            for m in (bucket.get("by_backend_model") or ())
            if m.get("backend") not in (None, "", "unknown") and m.get("model") not in (None, "", "unknown")
        })
        cache_hit = (bucket.get("cache_metrics") or {}).get("cache_hit_rate")
        if (
            isinstance(cache_hit, Mapping)
            and cache_hit.get("complete") is True
            and type(cache_hit.get("denominator_tokens")) is int
            and cache_hit["denominator_tokens"] >= _MIN_CACHE_TOKENS
            and _is_number(cache_hit.get("rate"))
            and float(cache_hit["rate"]) < _LOW_CACHE_HIT_RATE
        ):
            rate = float(cache_hit["rate"])
            denom = int(cache_hit["denominator_tokens"])
            items.append(_opportunity(
                project=b_proj,
                family="recurring_execution_overhead",
                objective="efficiency",
                target_surface="prompt_sections",
                target_id=f"cache_prefix:{wf}:{scale}",
                workflow_id=wf,
                model_id="+".join(b_regimes),
                observed=(
                    f"Complete cache telemetry on {wf} ({scale}) shows cache_hit_rate={rate:.3f} "
                    f"across {denom:,} input tokens ({cache_hit.get('observed_attempts')} attempt(s))."
                ),
                why_it_matters=(
                    "Prefix instability, volatile context before static instructions, or oversized inline blocks "
                    "cause repeated full-prefix recomputation."
                ),
                uncertainty=(
                    "Cold single-turn calls or distinct short tasks naturally have lower cache reuse; confirm "
                    "prefix stability across matched multi-turn runs before restructuring."
                ),
                arms=["incumbent", "simplified", "proposed"],
                predeclared_criteria="efficiency: higher cache_hit_rate / lower uncached_tokens with preserved quality and zero protected_regressions",
                eligible_runs=int(bucket.get("total") or len(b_rows)),
                distinct_tasks=_distinct_task_count(b_rows),
                witness_run_ids=[str(r["run_id"]) for r in b_rows if r.get("run_id")],
                priority_score=75.0 + (1.0 - rate) * 20.0,
                metrics={"cache_hit_rate": rate, "denominator_tokens": denom},
                dismissed_keys=dismissed_keys,
                max_witnesses=max_witnesses,
            ))

    # 4. Family: efficient_success_pattern — Strongest comparable scale-bucket exemplar per (project, workflow_id)
    best_exemplar_by_proj_wf: dict[tuple[str, str], tuple[tuple[float, int, str], dict[str, Any]]] = {}
    for (b_proj, wf, scale), b_rows in sorted(rows_by_proj_bucket.items()):
        completed_rows = [
            r for r in b_rows
            if r.get("status") in EXECUTION_COMPLETED_STATUSES
            and type(r.get("quality_escapes")) is int
            and r["quality_escapes"] == 0
            and (r.get("incomplete_attempts") is None or (type(r.get("incomplete_attempts")) is int and r["incomplete_attempts"] == 0))
            and (r.get("review_blockers") is None or (type(r.get("review_blockers")) is int and r["review_blockers"] == 0))
            and _is_number(r.get("active_agent_s"))
            and float(r["active_agent_s"]) > 0
        ]
        distinct_tasks = _distinct_task_count(completed_rows)
        if len(completed_rows) >= _MIN_DISPERSION_RUNS and distinct_tasks >= _MIN_DISPERSION_RUNS:
            ordered = sorted(completed_rows, key=lambda r: float(r["active_agent_s"]))
            fastest = ordered[0]
            slowest = ordered[-1]
            med_s = float(median(float(r["active_agent_s"]) for r in ordered))
            ratio = float(slowest["active_agent_s"]) / float(fastest["active_agent_s"])
            if ratio >= _DISPERSION_RATIO:
                rank = (ratio, len(completed_rows), scale)
                existing = best_exemplar_by_proj_wf.get((b_proj, wf))
                if existing is None or rank > existing[0]:
                    witness_order = [
                        str(fastest["run_id"]),
                        str(slowest["run_id"]),
                        *(str(r["run_id"]) for r in ordered if r.get("run_id")),
                    ]
                    best_exemplar_by_proj_wf[(b_proj, wf)] = (
                        rank,
                        _opportunity(
                            project=b_proj,
                            family="efficient_success_pattern",
                            objective="efficiency",
                            target_surface="workflow",
                            target_id=f"exemplar:{wf}",
                            workflow_id=wf,
                            model_id="",
                            key_model_id="",
                            observed=(
                                f"{len(completed_rows)} clean completed runs of {wf} ({scale}) across {distinct_tasks} "
                                f"distinct task(s) span {float(fastest['active_agent_s']):.1f}s to "
                                f"{float(slowest['active_agent_s']):.1f}s active agent time (ratio {ratio:.2f}x, median {med_s:.1f}s)."
                            ),
                            why_it_matters=(
                                "Inspecting what made the fastest clean execution succeed (tool choice, search path, "
                                "or fewer rework cycles) can yield transferable efficiency or reusable procedures."
                            ),
                            uncertainty=(
                                "Selection bias risk: the faster run may reflect an easier task or warmer cache. "
                                "Exclude the inspiring run from independent held-out transfer verification."
                            ),
                            arms=["incumbent", "simplified", "proposed"],
                            predeclared_criteria="efficiency: lower end-to-end active_agent_s/tokens on held-out tasks with preserved quality",
                            eligible_runs=len(completed_rows),
                            distinct_tasks=distinct_tasks,
                            witness_run_ids=witness_order,
                            priority_score=70.0 + min(20.0, (ratio - 1.0) * 10.0),
                            metrics={
                                "scale_bucket": scale,
                                "fastest_run_id": fastest["run_id"],
                                "fastest_active_s": round(float(fastest["active_agent_s"]), 3),
                                "slowest_run_id": slowest["run_id"],
                                "slowest_active_s": round(float(slowest["active_agent_s"]), 3),
                                "median_active_s": round(med_s, 3),
                                "dispersion_ratio": round(ratio, 3),
                            },
                            dismissed_keys=dismissed_keys,
                            max_witnesses=max_witnesses,
                        ),
                    )
    for _, opp in sorted(best_exemplar_by_proj_wf.items()):
        items.append(opp[1])

    # 5 & 6. Consume existing anti-Goodhart surface triage advisories and tool friction per owning project
    if surfaces_by_project is not None:
        surface_scopes: list[tuple[str, Mapping[str, Any], Mapping[str, Any] | None]] = [
            (str(owner), entry.get("summary") or {}, entry.get("contributing_runs"))
            for owner, entry in sorted(surfaces_by_project.items())
            if project is None or str(owner) == project
        ]
    else:
        surface_scopes = [(str(scope_project), surfaces, None)]

    for surf_proj, surf_data, contrib in surface_scopes:
        surface_rows = [
            r for r in rows
            if surf_proj == "*" or str(r.get("project") or surf_proj) == surf_proj
        ]
        surface_row_by_id = {str(r["run_id"]): r for r in surface_rows if r.get("run_id")}
        fallback_witness_ids = [str(r["run_id"]) for r in surface_rows if r.get("run_id")]
        fallback_distinct_bound = _distinct_task_count(surface_rows)
        triage = surf_data.get("triage_advisories") or {}

        def _component_provenance(
            bucket_key: str,
            item_key: str,
            eligible_count: int,
            *,
            _contrib: Mapping[str, Any] | None = contrib,
            _row_map: Mapping[str, Mapping[str, Any]] = surface_row_by_id,
            _fallback_ids: list[str] = fallback_witness_ids,
            _fallback_bound: int = fallback_distinct_bound,
            _has_rows: bool = bool(surface_rows),
        ) -> tuple[list[str], int, str]:
            if _contrib is not None:
                exact_rids = [str(rid) for rid in (_contrib.get(bucket_key) or {}).get(item_key, ()) if rid]
                matched = [_row_map[rid] for rid in exact_rids if rid in _row_map]
                d_tasks = _distinct_task_count(matched) if matched else 0
                return exact_rids, d_tasks, "contributing_runs_manifest_digest" if matched else "standalone_only"
            return (
                _fallback_ids,
                min(eligible_count, _fallback_bound) if _has_rows else 0,
                "window_manifest_digest_bound" if _has_rows else "unmeasured_without_run_rows",
            )

        for cand in triage.get("high_byte_always_on_candidates") or ():
            if cand.get("component_role") == "safety_guard":
                continue
            cid = str(cand.get("id") or "unknown")
            eligible = int(cand.get("inline_runs") or 0)
            w_ids, distinct_tasks, basis = _component_provenance("skills_inline", cid, eligible)
            items.append(_opportunity(
                project=surf_proj,
                family="recurring_execution_overhead",
                objective="simplification",
                target_surface=str(cand.get("surface") or "skill"),
                target_id=cid,
                workflow_id="*",
                model_id="",
                observed=(
                    f"Always-on component {cid!r} rendered median {cand.get('median_bytes')} B "
                    f"(share={cand.get('median_prompt_share')}) across {cand.get('inline_runs')} inline run(s)."
                ),
                why_it_matters=(
                    "High-byte always-on prose taxes every invocation's attention and token budget; moving details "
                    "to on-demand references or deleting obsolete clauses often improves both cost and clarity."
                ),
                uncertainty=(
                    "Size alone does not prove low value; validate via paired 2-arm incumbent-vs-simplified ablation "
                    "on protected cases before removing content."
                ),
                arms=["incumbent", "simplified"],
                predeclared_criteria="simplification: lower prompt_bytes with zero protected_regressions and non-regressing quality/D4",
                eligible_runs=eligible,
                distinct_tasks=distinct_tasks,
                witness_run_ids=w_ids,
                priority_score=78.0,
                metrics={
                    "median_bytes": cand.get("median_bytes"),
                    "median_prompt_share": cand.get("median_prompt_share"),
                    "distinct_tasks_basis": basis,
                },
                dismissed_keys=dismissed_keys,
                max_witnesses=max_witnesses,
            ))

        for cand in triage.get("offered_zero_citation_candidates") or ():
            if cand.get("component_role") == "safety_guard":
                continue
            cid = str(cand.get("id") or "unknown")
            eligible = int(cand.get("offered_runs") or 0)
            surf_name = str(cand.get("surface") or "skill")
            prov_key = "knowledge_offered" if surf_name == "knowledge" else "skills_indexed"
            w_ids, distinct_tasks, basis = _component_provenance(prov_key, cid, eligible)
            items.append(_opportunity(
                project=surf_proj,
                family="assumption_revalidation",
                objective="simplification",
                target_surface=surf_name,
                target_id=cid,
                workflow_id="*",
                model_id="",
                observed=(
                    f"Non-guard on-demand component {cid!r} was offered in {cand.get('offered_runs')} coverage-complete "
                    "run(s) with 0 verified hits."
                ),
                why_it_matters=(
                    "Unreferenced indexed skills or knowledge either have poor discovery metadata or are obsolete "
                    "for current tasks and models."
                ),
                uncertainty=(
                    "Zero hits may indicate poor indexing/trigger wording rather than uselessness; inspect before retiring."
                ),
                arms=["incumbent", "simplified"],
                predeclared_criteria="simplification: remove or re-index without regressing quality, D1-D3, or D4",
                eligible_runs=eligible,
                distinct_tasks=distinct_tasks,
                witness_run_ids=w_ids,
                priority_score=68.0,
                metrics={
                    "offered_runs": cand.get("offered_runs"),
                    "verified_hits": 0,
                    "distinct_tasks_basis": basis,
                },
                dismissed_keys=dismissed_keys,
                max_witnesses=max_witnesses,
            ))

        # 6. Repeated read bytes / tool friction from tools surface
        for tool in surf_data.get("tools") or ():
            uniq_raw = tool.get("unique_read_bytes")
            unverified_raw = tool.get("unverified_read_bytes")
            rep_raw = tool.get("repeated_read_bytes")
            obs_raw = tool.get("observed_runs")
            uniq = uniq_raw if type(uniq_raw) is int and 0 < uniq_raw <= _MAX_READ_BYTE_COUNTER else 0
            unverified = (
                unverified_raw
                if type(unverified_raw) is int and 0 < unverified_raw <= _MAX_READ_BYTE_COUNTER
                else 0
            )
            rep = rep_raw if type(rep_raw) is int and 0 < rep_raw <= _MAX_READ_BYTE_COUNTER else 0
            eligible = obs_raw if type(obs_raw) is int and 0 < obs_raw <= _MAX_READ_BYTE_COUNTER else 0
            total_unique = uniq + unverified
            if (
                eligible >= _MIN_REPEATED_READ_RUNS
                and total_unique >= _MIN_UNIQUE_READ_BYTES
                and rep / max(1, total_unique) >= _HIGH_REPEATED_READ_RATIO
            ):
                tname = f"{tool.get('tool_kind')}:{tool.get('tool_name')}"
                ratio = rep / max(1, total_unique)
                w_ids, distinct_tasks, basis = _component_provenance("tools", tname, eligible)
                if (
                    basis in ("contributing_runs_manifest_digest", "window_manifest_digest_bound")
                    and distinct_tasks < _MIN_REPEATED_READ_DISTINCT_TASKS
                ):
                    continue
                items.append(_opportunity(
                    project=surf_proj,
                    family="recurring_execution_overhead",
                    objective="efficiency",
                    target_surface="tools",
                    target_id=tname,
                    workflow_id="*",
                    model_id="",
                    observed=(
                        f"Tool {tname} logged {rep:,} repeated read bytes vs {total_unique:,} total unique read bytes "
                        f"(verified={uniq:,}, unverified={unverified:,}; ratio {ratio:.2f}) across {eligible} run(s)."
                        if unverified > 0
                        else f"Tool {tname} logged {rep:,} repeated read bytes vs {total_unique:,} unique read bytes "
                        f"(ratio {ratio:.2f}) across {eligible} run(s)."
                    ),
                    why_it_matters=(
                        "High re-read ratios indicate missing outline/query affordances, overly narrow slices, "
                        "or context pressure forcing agents to re-fetch already-read files."
                    ),
                    uncertainty=(
                        "Multi-round revisions legitimately re-read edited files; inspect whether repeats occur "
                        "within the same attempt before modifying tool ergonomics."
                    ),
                    arms=["incumbent", "simplified", "proposed"],
                    predeclared_criteria="efficiency: lower repeated_read_bytes and total input tokens with preserved coverage and quality",
                    eligible_runs=eligible,
                    distinct_tasks=distinct_tasks,
                    witness_run_ids=w_ids,
                    priority_score=72.0 + min(15.0, ratio * 15.0),
                    metrics={
                        "repeated_read_bytes": rep,
                        "total_unique_read_bytes": total_unique,
                        "unique_read_bytes": uniq,
                        "unverified_read_bytes": unverified,
                        "repeat_ratio": round(ratio, 3),
                        "distinct_tasks_basis": basis,
                    },
                    dismissed_keys=dismissed_keys,
                    max_witnesses=max_witnesses,
                ))

    # 7. Unobserved declared grants from passive audit (partitioned per project with rare_guard_immunity)
    if audit:
        unobserved = audit.get("unobserved_in_window") or ()
        grouped_grants: dict[tuple[str, str, str, str], list[str]] = defaultdict(list)
        for entry in unobserved:
            if not isinstance(entry, Mapping):
                continue
            obs_runs = entry.get("observed_runs")
            if type(obs_runs) is int and obs_runs > 0:
                continue
            grant = str(entry.get("grant") or entry.get("tool") or "")
            wf = str(entry.get("workflow_id") or "*")
            leaf = str(entry.get("leaf") or entry.get("node") or "*")
            if (
                not grant
                or entry.get("component_role") == "safety_guard"
                or surface_telemetry.classify_component_role(grant) == "safety_guard"
                or surface_telemetry.classify_component_role(leaf) == "safety_guard"
            ):
                continue
            w_rids = entry.get("witness_run_ids")
            entry_rids: list[str] = []
            if isinstance(w_rids, list):
                entry_rids.extend(str(r) for r in w_rids if isinstance(r, str) and r)
            elif isinstance(entry.get("run_id"), str) and entry["run_id"]:
                entry_rids.append(entry["run_id"])
            if entry.get("project"):
                entry_proj = str(entry["project"])
            elif project is not None:
                entry_proj = str(project)
            else:
                inferred = {
                    str(row_by_run_id[r]["project"])
                    for r in entry_rids
                    if r in row_by_run_id and row_by_run_id[r].get("project")
                }
                entry_proj = next(iter(inferred)) if len(inferred) == 1 else str(scope_project)
            grouped_grants[(entry_proj, wf, leaf, grant)].extend(entry_rids)
        for (entry_proj, wf, leaf, grant), rids in sorted(grouped_grants.items()):
            valid_rids = [r for r in dict.fromkeys(rids) if r]
            if len(valid_rids) >= _MIN_UNUSED_GRANT_RUNS:
                matched_rows = [row_by_run_id[r] for r in valid_rids if r in row_by_run_id]
                unmatched_count = sum(1 for r in valid_rids if r not in row_by_run_id)
                distinct_tasks = _distinct_task_count(matched_rows) + unmatched_count
                items.append(_opportunity(
                    project=entry_proj,
                    family="assumption_revalidation",
                    objective="simplification",
                    target_surface="tools",
                    target_id=f"grant:{leaf}:{grant}" if leaf != "*" else f"grant:{grant}",
                    workflow_id=wf,
                    model_id="",
                    observed=(
                        f"Declared grant {grant!r} on {wf} ({leaf}) had 0 observed uses across "
                        f"{len(valid_rids)} dispatched run(s)."
                    ),
                    why_it_matters=(
                        "Unused tool/permission grants inflate tool-selection surface and expand authority "
                        "without demonstrable value."
                    ),
                    uncertainty=(
                        "Grant may only be needed on rare branches or missing telemetry may hide usage; "
                        "verify dispatch coverage before removing."
                    ),
                    arms=["incumbent", "simplified"],
                    predeclared_criteria="simplification: remove unused grant with zero D1-D4 or protected-case regressions",
                    eligible_runs=len(valid_rids),
                    distinct_tasks=distinct_tasks,
                    witness_run_ids=valid_rids,
                    priority_score=64.0,
                    metrics={"unobserved_runs": len(valid_rids), "leaf": leaf, "grant": grant},
                    dismissed_keys=dismissed_keys,
                    max_witnesses=max_witnesses,
                ))

    if objective is not None:
        items = [item for item in items if item["objective"] == objective]

    items.sort(key=lambda x: (x["dismissed"], -x["priority_score"], x["family"], x["opportunity_key"]))
    by_objective = Counter(item["objective"] for item in items if not item["dismissed"])
    by_family = Counter(item["family"] for item in items if not item["dismissed"])
    return {
        "execution_authorized": False,
        "advisory_only": True,
        "ergora_version": __version__,
        "anti_goodhart": dict(surface_telemetry.ANTI_GOODHART_METADATA),
        "objectives": sorted(IMPROVEMENT_OBJECTIVES),
        "summary": {
            "total": len(items),
            "active": sum(1 for item in items if not item["dismissed"]),
            "dismissed": sum(1 for item in items if item["dismissed"]),
            "by_objective": dict(sorted(by_objective.items())),
            "by_family": dict(sorted(by_family.items())),
        },
        "opportunities": items,
    }


def _parse_fast_run_row(rid: str, status: str, raw: str) -> dict[str, Any] | None:
    try:
        doc = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(doc, dict):
        return None
    wf_obj = doc.get("workflow")
    wf = str(wf_obj.get("id") or "unknown") if isinstance(wf_obj, dict) else str(wf_obj or "unknown")
    routes = (doc.get("admission") or {}).get("routes") or ()
    regimes = sorted({
        f"{r.get('tool')}/{r.get('model')}"
        for r in routes
        if isinstance(r, dict) and r.get("tool") and r.get("model")
    })
    return {
        "run_id": rid,
        "status": status,
        "workflow_id": wf,
        "regimes": regimes,
        "elapsed": doc.get("execution_elapsed_seconds"),
        "stop_reason": doc.get("stop_reason") or "",
        "pending_decision_kind": (doc.get("pending_decision") or {}).get("kind"),
        "manifest_digest": doc.get("manifest_digest") or rid,
    }


def _evaluate_fast_wf_candidates(
    db: sqlite3.Connection,
    project: str,
    wf: str,
    wf_rows: Sequence[dict[str, Any]],
    *,
    pinned_run_id: str | None,
    deadline: float,
    include_dismissed: bool,
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []

    # 1. Model-generation shift across runs (non-subset divergence) -> simplification / unhobbling reassessment
    if monotonic() < deadline:
        regime_rows = [rec for rec in wf_rows if rec["regimes"]]
        run_regime_sets = [frozenset(rec["regimes"]) for rec in regime_rows]
        all_regimes = sorted({reg for s in run_regime_sets for reg in s})
        witness_rids = [rec["run_id"] for rec in regime_rows]
        if (
            _has_regime_divergence(run_regime_sets)
            and len(all_regimes) >= 2
            and (pinned_run_id is None or pinned_run_id in witness_rids)
        ):
            model_sig = "+".join(all_regimes)
            key = opportunity_key(project, "assumption_revalidation", wf, wf, "")
            if include_dismissed or not rsi_custody.is_advisory_dismissed(db, project, key):
                dismiss_rid = pinned_run_id or witness_rids[0]
                candidates.append({
                    "kind": "opportunity",
                    "opportunity_key": key,
                    "family": "assumption_revalidation",
                    "objective": "simplification",
                    "workflow_id": wf,
                    "model_id": model_sig,
                    "ergora_version": __version__,
                    "summary": (
                        f"simplification/unhobbling opportunity on {wf}: "
                        f"{len(all_regimes)} model regimes observed ({', '.join(all_regimes[:3])})"
                    ),
                    "actions": {
                        "opportunities": {"project": project, "workflow": wf},
                        "dismiss": {"project": project, "opportunity_key": key, "run_id": dismiss_rid},
                    },
                    "witness_run_ids": witness_rids,
                })

    # 2. Reliability drag (settled runs only: low execution completion or repeated budget timeouts)
    if monotonic() < deadline:
        settled_rows = [r for r in wf_rows if _is_settled_run(r)]
        total = len(settled_rows)
        exec_done = sum(1 for r in settled_rows if r["status"] in EXECUTION_COMPLETED_STATUSES)
        budget_timeouts = sum(
            1 for r in settled_rows
            if _is_budget_timeout(r["stop_reason"], r["status"], r.get("pending_decision_kind"))
        )
        witness_rids = [r["run_id"] for r in settled_rows]
        if (
            ((total >= _MIN_RELIABILITY_RUNS and exec_done / total < _LOW_COMPLETION_RATE) or budget_timeouts >= 2)
            and witness_rids
            and (pinned_run_id is None or pinned_run_id in witness_rids)
        ):
            key = opportunity_key(project, "recurring_execution_overhead", f"reliability:{wf}", wf, "")
            if include_dismissed or not rsi_custody.is_advisory_dismissed(db, project, key):
                dismiss_rid = pinned_run_id or witness_rids[0]
                candidates.append({
                    "kind": "opportunity",
                    "opportunity_key": key,
                    "family": "recurring_execution_overhead",
                    "objective": "reliability",
                    "workflow_id": wf,
                    "model_id": None,
                    "ergora_version": __version__,
                    "summary": (
                        f"reliability opportunity on {wf}: "
                        f"{exec_done}/{total} execution-completed ({budget_timeouts} budget timeout(s))"
                    ),
                    "actions": {
                        "opportunities": {"project": project, "workflow": wf},
                        "dismiss": {"project": project, "opportunity_key": key, "run_id": dismiss_rid},
                    },
                    "witness_run_ids": witness_rids,
                })

    # 3. Efficient success pattern (material elapsed-time dispersion among distinct completed tasks)
    if monotonic() < deadline:
        done_timed = [
            r for r in wf_rows
            if r["status"] in EXECUTION_COMPLETED_STATUSES
            and _is_number(r["elapsed"])
            and float(r["elapsed"]) > 0
        ]
        distinct_done = len({r["manifest_digest"] for r in done_timed})
        witness_rids = [r["run_id"] for r in done_timed]
        if len(done_timed) >= 3 and distinct_done >= 2 and (pinned_run_id is None or pinned_run_id in witness_rids):
            ordered = sorted(done_timed, key=lambda r: float(r["elapsed"]))
            ratio = float(ordered[-1]["elapsed"]) / float(ordered[0]["elapsed"])
            if ratio >= 2.0:
                key = opportunity_key(project, "efficient_success_pattern", f"exemplar:{wf}", wf, "")
                if include_dismissed or not rsi_custody.is_advisory_dismissed(db, project, key):
                    dismiss_rid = pinned_run_id or witness_rids[0]
                    candidates.append({
                        "kind": "opportunity",
                        "opportunity_key": key,
                        "family": "efficient_success_pattern",
                        "objective": "efficiency",
                        "workflow_id": wf,
                        "model_id": None,
                        "ergora_version": __version__,
                        "summary": (
                            f"efficiency opportunity on {wf}: "
                            f"{ratio:.1f}x runtime dispersion across {len(done_timed)} completed runs"
                        ),
                        "actions": {
                            "opportunities": {"project": project, "workflow": wf},
                            "dismiss": {"project": project, "opportunity_key": key, "run_id": dismiss_rid},
                        },
                        "witness_run_ids": witness_rids,
                    })

    return candidates


def fast_sqlite_opportunity_candidates(
    db: sqlite3.Connection,
    project: str,
    run_id: str | None = None,
    *,
    window_runs: int = 30,
    deadline: float,
    include_dismissed: bool = False,
) -> list[dict[str, Any]]:
    """Bounded read-only SQLite-only check returning all matching fast positive-RSI candidates.

    When run_id is supplied, pins run_id explicitly into the SQLite query and scopes to its
    workflow so run_id is never pushed out by LIMIT. When run_id is None, scans the project's
    recent window once across all workflows.
    """
    if monotonic() >= deadline or not project.isprintable() or len(project) > 128:
        return []
    limit = max(1, min(int(window_runs), 50))

    if run_id is not None:
        pinned = db.execute(
            "SELECT run_id, status, document FROM autopilot_runs WHERE project=? AND run_id=?",
            (project, run_id),
        ).fetchone()
        if monotonic() >= deadline or not pinned:
            return []
        pinned_rec = _parse_fast_run_row(pinned[0], pinned[1], pinned[2])
        if pinned_rec is None:
            return []
        target_wf = pinned_rec["workflow_id"]
        others = (
            db.execute(
                "SELECT run_id, status, document FROM autopilot_runs "
                "WHERE project=? AND run_id!=? "
                "AND (json_extract(document, '$.workflow.id')=? OR json_extract(document, '$.workflow')=?) "
                "ORDER BY updated_at DESC, run_id DESC LIMIT ?",
                (project, run_id, target_wf, target_wf, limit - 1),
            ).fetchall()
            if limit > 1
            else []
        )
        if monotonic() >= deadline:
            return []
        wf_rows = [pinned_rec]
        for rid, status, raw in others:
            if monotonic() >= deadline:
                return []
            rec = _parse_fast_run_row(rid, status, raw)
            if rec is not None and rec["workflow_id"] == target_wf:
                wf_rows.append(rec)
        return _evaluate_fast_wf_candidates(
            db,
            project,
            target_wf,
            wf_rows,
            pinned_run_id=run_id,
            deadline=deadline,
            include_dismissed=include_dismissed,
        )

    rows = db.execute(
        "SELECT run_id, status, document FROM autopilot_runs WHERE project=? "
        "ORDER BY updated_at DESC, run_id DESC LIMIT ?",
        (project, limit),
    ).fetchall()
    if monotonic() >= deadline or not rows:
        return []
    by_wf: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rid, status, raw in rows:
        if monotonic() >= deadline:
            return []
        rec = _parse_fast_run_row(rid, status, raw)
        if rec is not None:
            by_wf[rec["workflow_id"]].append(rec)

    all_candidates: list[dict[str, Any]] = []
    for wf, wf_rows in by_wf.items():
        if monotonic() >= deadline:
            break
        all_candidates.extend(
            _evaluate_fast_wf_candidates(
                db,
                project,
                wf,
                wf_rows,
                pinned_run_id=None,
                deadline=deadline,
                include_dismissed=include_dismissed,
            )
        )
    return all_candidates


def fast_sqlite_opportunity_hint(
    db: sqlite3.Connection,
    project: str,
    run_id: str,
    *,
    window_runs: int = 30,
    deadline: float,
) -> dict[str, Any] | None:
    """Bounded read-only SQLite-only check for inline CLI advisory hints (<=85ms total budget).

    Never replays disk logs or touches settlement state; fails open to None when time or
    evidence is insufficient.
    """
    candidates = fast_sqlite_opportunity_candidates(
        db,
        project,
        run_id,
        window_runs=window_runs,
        deadline=deadline,
        include_dismissed=False,
    )
    if not candidates or monotonic() >= deadline:
        return None
    top = dict(candidates[0])
    top.pop("witness_run_ids", None)
    return top
