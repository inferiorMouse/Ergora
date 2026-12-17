"""Build non-authorizing training and development payloads from accepted receipts."""

from __future__ import annotations

from typing import Any

from ergora.autopilot.policy import benchmark
from ergora.autopilot.settlement import _acceptance
from ergora.autopilot.state import _rounds
from ergora.definitions.graph_contracts import VALID_STAGES
from ergora.storage.assets import relative_input_path


def _require_compatible_kind(kind: str, owner_head: str | None, receipts: list[dict]) -> None:
    if owner_head is not None and kind == "training-experiment" and not any(
        receipt["role"] == "experiment-planner" for receipt in receipts
    ):
        raise ValueError(
            "A training-experiment handoff requires an original experiment-planner receipt. Use development-work for reviews."
        )


def _compact_receipt_ref(receipt: dict[str, Any]) -> dict[str, Any]:
    return {
        "node": receipt["node"],
        "short_node": receipt["short_node"],
        "role": receipt["role"],
        "agent_run_id": receipt["agent_run_id"],
        "input_digest": receipt["input_digest"],
        "result_sha256": receipt["result_sha256"],
        "verdict": receipt["verdict"],
        "summary": receipt["summary"],
    }


def _build_training_experiment_payload(
    run: dict[str, Any],
    report: dict[str, Any],
    receipts: list[dict[str, Any]],
    notes: str,
    receipts_sha256: str,
) -> dict[str, Any]:
    expected_stages = [leaf["short_path"] for leaf in run["leaves"]]
    predecessor_receipts = {item["short_node"]: _compact_receipt_ref(item) for item in receipts}

    initial_ctx = run.get("initial_context") or {}
    context_sources = [
        relative_input_path(item["source"])
        for item in initial_ctx.get("context_files") or []
        if isinstance(item, dict) and isinstance(item.get("source"), str)
    ]
    task_file = initial_ctx.get("task_file")
    if isinstance(task_file, dict) and isinstance(task_file.get("source"), str):
        context_sources = [relative_input_path(task_file["source"]), *context_sources]

    trace_note = (
        f"Autopilot proposal run={run['run_id']} round={run['round']} "
        f"manifest_digest={run['manifest_digest']} receipts_sha256={receipts_sha256}"
    )
    if notes:
        trace_note = f"{trace_note}; operator_notes={notes}"

    return {
        "execution_authorized": False,
        "predecessor_stages": {
            "expected": expected_stages,
            "present": list(predecessor_receipts),
            "missing": [stage for stage in expected_stages if stage not in predecessor_receipts],
        },
        "predecessor_receipts": predecessor_receipts,
        "proposed_candidate_summary": {
            **_acceptance.incumbent_fields(run),
            "goal": initial_ctx.get("goal"),
            "acceptance_note": run.get("acceptance_note"),
            "all_reviews_approved": bool(report.get("all_reviews_approved")),
            "review_verdicts": list(report.get("review_verdicts", [])),
            "stage_summaries": {item["short_node"]: item["summary"] for item in receipts},
        },
        "workload_parameters": {
            "context_sources": context_sources,
            "extra_parameters": dict(initial_ctx.get("extra") or {}),
            "proposal_budget": dict((run.get("config") or {}).get("budget") or {}),
            "execution_elapsed_seconds": report.get("execution_elapsed_seconds"),
        },
        "experiment_draft_scaffold": {
            "schema_version": 1,
            "execution": {"operation": "full-verify"},
            "contract_approved": False,
            "experiment_id": None,
            "baseline_id": None,
            "runner_template_id": None,
            "baseline_commit": None,
            "candidate_commit": None,
            "quality_required": True,
            "notes": trace_note,
        },
        "required_operator_gates": [
            "Freeze the baseline and candidate commits, workload, quality checks and resource limits.",
            "Freeze the Job request in loop.benchmark and start the workflow with --allow-tool job.local or --allow-tool job.k8s.",
            "Verify the paired measurements against their original Job receipts before deciding on adoption.",
        ],
    }


def _bound_stages(run: dict) -> dict[str, str]:
    if "benchmark" in run.get("config", {}).get("loop", {}):
        job, planner, reviewer = benchmark.run_slots(run)
        return {job["path"]: "other", planner["path"]: "planning", reviewer["path"]: "review"}
    if slots := _rounds.trial_slots(run):
        return {**({slots.planner: "planning"} if slots.planner else {}), slots.writer: "other", slots.reviewer: "review"}
    return {}


def _classify_development_stage(leaf: dict, receipt: dict, bound: dict[str, str]) -> str:
    if "stage" in leaf:
        stage = leaf["stage"]
        if stage not in VALID_STAGES:
            raise ValueError("Invalid frozen agent stage")
        return "other" if stage == "execution" else stage
    if receipt["node"] in bound:
        return bound[receipt["node"]]
    role = receipt["role"]
    stages = {"reviewer": "review", "experiment-planner": "contract", "planner": "planning",
              "inspector": "planning", "analyst": "planning", "proposer": "planning", "implementer": "other"}
    return stages.get(role) or _legacy_development_stage(receipt["short_node"].lower())


def _legacy_development_stage(short_lower: str) -> str:
    if "review" in short_lower:
        return "review"
    if any(token in short_lower for token in ("contract", "design", "spec")):
        return "contract"
    if any(
        token in short_lower for token in ("plan", "inventory", "flow", "analysis", "assess")
    ):
        return "planning"
    return "other"


def _extract_allowed_paths(initial_ctx: dict[str, Any]) -> list[str]:
    extra = initial_ctx.get("extra") or {}
    if "allowed_paths" in extra and extra["allowed_paths"] is not None:
        raw_allowed = extra["allowed_paths"]
        if not isinstance(raw_allowed, list):
            raise ValueError("initial_context.extra.allowed_paths must be a list of relative paths")
        validated: list[str] = []
        for entry in raw_allowed:
            if not isinstance(entry, str):
                raise ValueError("initial_context.extra.allowed_paths entries must be strings")
            validated.append(relative_input_path(entry))
        return sorted(set(validated))
    sources: list[str] = []
    task_file = initial_ctx.get("task_file")
    if isinstance(task_file, dict) and isinstance(task_file.get("source"), str):
        sources.append(relative_input_path(task_file["source"]))
    for item in initial_ctx.get("context_files") or []:
        if isinstance(item, dict) and isinstance(item.get("source"), str):
            sources.append(relative_input_path(item["source"]))
    return sorted(set(sources))


def _extract_str_list(extra: dict[str, Any], key: str) -> list[str]:
    value = extra.get(key)
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def _build_development_work_payload(
    run: dict[str, Any],
    report: dict[str, Any],
    receipts: list[dict[str, Any]],
    notes: str,
    receipts_sha256: str,
) -> dict[str, Any]:
    stage_receipts: dict[str, list[dict[str, Any]]] = {
        "planning": [],
        "contract": [],
        "review": [],
        "other": [],
    }
    leaves = {leaf["path"]: leaf for leaf in run["leaves"]}
    bound = _bound_stages(run)
    for receipt in receipts:
        stage = _classify_development_stage(leaves[receipt["node"]], receipt, bound)
        stage_receipts[stage].append(_compact_receipt_ref(receipt))

    initial_ctx = run.get("initial_context") or {}
    extra = initial_ctx.get("extra") or {}
    allowed_paths = _extract_allowed_paths(initial_ctx)
    acceptance_criteria = _extract_str_list(extra, "acceptance")
    constraints = _extract_str_list(extra, "constraints")
    budget_cfg = (run.get("config") or {}).get("budget") or {}

    return {
        "execution_authorized": False,
        "stage_receipts": stage_receipts,
        "scope": {
            "goal": initial_ctx.get("goal"),
            "allowed_paths": allowed_paths,
            "acceptance_criteria": acceptance_criteria,
            "constraints": constraints,
            "acceptance_note": run.get("acceptance_note"),
            "all_reviews_approved": bool(report.get("all_reviews_approved")),
            "review_verdicts": list(report.get("review_verdicts", [])),
            "operator_notes": notes,
        },
        "task_draft_scaffold": {
            "project": run["project"],
            "task_type": None,
            "issue_id": None,
            "starting_sha": None,
            "input": {
                "goal": initial_ctx.get("goal"),
                "allowed_paths": allowed_paths,
                "acceptance": acceptance_criteria,
                "constraints": constraints,
                "work_units": [],
            },
            "budget": {
                "wall_seconds": budget_cfg.get("wall_seconds"),
            },
            "source_proposal": {
                "run_id": run["run_id"],
                "round": run["round"],
                "manifest_digest": run["manifest_digest"],
                "receipts_sha256": receipts_sha256,
            },
        },
        "required_operator_gates": [
            "Bind real issue_id, starting_sha, task_type, and work_units for explicit development preparation.",
            "Use the project's development workflow to preview and prepare the task under a single budget.",
            "Confirm both prepare_sha256 and preview_sha256 before authorizing task creation.",
            "Approve the frozen implementation plan before workspace write/shell execution begins.",
        ],
    }
