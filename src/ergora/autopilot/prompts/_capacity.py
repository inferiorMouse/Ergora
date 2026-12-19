"""Estimate prompt headroom and admit packet delivery within compiled limits."""

from __future__ import annotations

from typing import Any

import ergora.definitions.workflows as workflow_definitions
from ergora.autopilot.attempts import _agent_receipts, _routing
from ergora.autopilot.policy import benchmark
from ergora.autopilot.policy._types import MAX_SUMMARY_CHARS
from ergora.autopilot.prompts import _tasks
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.definitions.graph_contracts import is_search_reader
from ergora.review import ledger


def compute_leaf_prompt_budget(
    run: dict[str, Any],
    composition: dict[str, Any],
    leaf: dict[str, Any],
) -> dict[str, int]:
    """Compute exact compiled prompt byte headroom available for upstream evidence on one leaf."""
    config_limit = int(run["config"]["budget"]["max_prompt_bytes"])
    effective_limit = _routing._effective_compiled_limit(run, leaf["path"])
    base_bytes = _routing._compiled_prompt_bytes(composition, leaf["path"], _tasks.build_leaf_task(run, leaf))
    headroom = effective_limit - base_bytes
    budget = {
        "config_limit_bytes": config_limit,
        "effective_limit_bytes": effective_limit,
        "base_compiled_bytes": base_bytes,
        "remaining_upstream_bytes": max(0, headroom),
        "exact_base_bytes": base_bytes,
        "base_headroom_bytes": headroom,
    }
    upstream_count = len(benchmark.upstream_paths(run, leaf))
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


def freeze_packet_diff_delivery_plan(run: dict[str, Any], composition: dict[str, Any]) -> None:
    """Freeze a per-leaf complete-patch inline vs paged delivery plan at admission under the effective prompt limit."""
    admission = run.get("admission")
    if not isinstance(admission, dict):
        return
    for leaf in run["leaves"]:
        if ws_identity.workspace_authorized(run["config"], leaf):
            _tasks.freeze_host_workbench(run, leaf)
    found = _agent_receipts.packet_diff_entries(run)
    if found is None:
        admission.pop("packet_diff_delivery", None)
        return
    delivery: dict[str, dict[str, Any]] = {}
    for leaf in run["leaves"]:
        path = leaf["path"]
        if "capability" in leaf:
            continue
        mode = _agent_receipts.effective_leaf_mode(run["config"], path, run=run)
        if mode not in ("task-mcp", "workspace-task-mcp") or not found.visible(run, leaf):
            continue
        candidate = found.plan("inline")
        probe_run = {**run, "admission": {**admission, "packet_diff_delivery": {path: candidate}}}
        compiled = _routing._compiled_prompt_bytes(composition, path, _tasks.build_leaf_task(probe_run, leaf))
        limit = _routing._effective_compiled_limit(probe_run, path)
        reserve = _DEPENDENCY_RESERVE * len(benchmark.upstream_paths(run, leaf))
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
            leaf["readonly_safe"] or is_search_reader(leaf)
            or ws_identity.workspace_authorized(run["config"], leaf)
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
            _routing._check_compiled_prompt_capacity(run, composition, leaf["path"], (_tasks.build_leaf_task(run, leaf), limit))
        except workflow_definitions.PromptCapacityError as error:
            hint = ""
            if run["initial_context"].get("prior_review") and leaf["path"] not in ledger.history_artifacts(run["initial_context"]):
                hint = " A native task-mcp reviewer can page secondary review history."
            raise ValueError(
                f"Autopilot leaf {leaf['path']}: {error} (base_headroom_bytes={budget['base_headroom_bytes']}){hint}"
            ) from error
