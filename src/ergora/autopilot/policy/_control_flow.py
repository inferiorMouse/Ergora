"""Enforce admitted start floors and read control signals from original Agent receipts."""

from __future__ import annotations

import re

from ergora.definitions import agents, graph_contracts
from ergora.graph.loop import LoopNode
from ergora.storage.assets import decode_record


def normalize_loop_rule(rule, max_rounds, validate_checkpoint_target):
    metric_fields = {"feedback_node", "metric", "comparison", "target"}
    selective = {"revise_from", "revise_routes"}
    if not isinstance(rule, dict) or (rule.keys() not in ({"revise_from"}, {"revise_routes"})
                                     and rule.keys() - selective - {"benchmark"} != metric_fields):
        raise ValueError("Loop requires feedback_node, metric, comparison and target, or revise_from or revise_routes")
    if selective <= rule.keys():
        raise ValueError("Cannot combine revise_from and revise_routes")
    if "revise_routes" in rule:
        graph_contracts.validate_revise_routes(rule["revise_routes"])
    if "revise_from" in rule:
        validate_checkpoint_target(rule["revise_from"])
    if "feedback_node" in rule:
        validate_checkpoint_target(rule["feedback_node"])
        LoopNode(max_rounds, rule["metric"], rule["comparison"], rule["target"])
    if "benchmark" in rule:
        from ergora.autopilot.policy.benchmark import validate_grant

        if selective & rule.keys():
            raise ValueError("Benchmark rounds require fresh job receipts and do not support revise_from or revise_routes")
        validate_grant(rule)
    return dict(rule)


class InsufficientHeadroom(ValueError):
    def __init__(self, leaf, required, remaining):
        super().__init__(f"Insufficient wall headroom for {leaf['path']}: {remaining:.3f}s remaining, {required}s required")
        self.leaf = leaf
        self.details = {"reason": "insufficient_leaf_headroom", "required_min_start_seconds": required,
                        "remaining_wall_seconds": remaining}


class WallBudgetExhausted(ValueError):
    """Wall budget exhausted before dispatch, carrying the blocked consumer when known."""

    def __init__(self, remaining: float, *, leaf: dict | None = None) -> None:
        super().__init__("Autopilot execution wall_seconds budget exhausted")
        self.leaf = leaf
        self.remaining_wall_seconds = remaining


def check_headroom(run, leaves, remaining):
    budget = run["config"]["budget"]
    floor = budget.get("min_leaf_start_seconds", 0)
    for leaf in leaves:
        if remaining < floor:
            raise InsufficientHeadroom(leaf, floor, remaining)


def route_schema(run, leaf):
    policy = run.get("admission", {}).get("revise_routes")
    if not policy or leaf["path"] != policy["source"]:
        return None
    schema = agents.result_schema(["response", "revise_route"], leaf["role"] == "reviewer")
    schema["properties"]["artifacts"]["properties"]["revise_route"] = {
        "type": ["string", "null"], "enum": [None, *sorted(policy["routes"])],
    }
    return schema


def revision_target(run, report):
    return report.get("revise_target", run.get("admission", {}).get("revise_from"))


def node_revision_error(run, target: str) -> str | None:
    completed = (leaf for leaf in run["leaves"] if run["node_states"][leaf["path"]]["status"] == "completed")
    return graph_contracts.host_check_revision_error(completed, {target})


def revision_fields(report):
    return {key: report[key] for key in ("revise_target", "revise_route") if key in report}


def revision_choice(policy, route):
    if route is None:
        target = policy["default"]
    elif isinstance(route, str) and route in policy["routes"]:
        target = policy["routes"][route]
    else:
        raise ValueError("Unknown revise_route in original Agent result")
    return {"revise_target": target, "revise_route": route}


def stop_marker(response, dispositions, *, observed_refs=()):
    if not isinstance(response, str) or not response.strip():
        raise ValueError("Missing diagnostic response")
    if not response.lstrip().startswith("{") and not re.search(r'\b(?:stop_)?disposition\b["\']?\s*[:=]', response):
        return None
    raw = response.encode()
    if len(raw) > 32768:
        raise ValueError("Diagnostic marker exceeds 32768 bytes")
    marker = decode_record(raw)
    if "disposition" in marker or ("stop_disposition" in marker and "evidence" in marker):
        raise ValueError("Use stop_disposition and evidence_refs for diagnostic stops")
    if "stop_disposition" not in marker:
        return None
    value = marker["stop_disposition"]
    if value not in dispositions:
        raise ValueError("Invalid diagnostic stop disposition")
    evidence = marker.get("evidence_refs")
    if (not isinstance(evidence, list) or not 1 <= len(evidence) <= 16
            or any(not isinstance(ref, str) or not ref.strip() or len(ref.encode()) > 512 for ref in evidence)):
        raise ValueError("Diagnostic stop requires bounded non-empty evidence references")
    if any(ref not in observed_refs for ref in evidence):
        raise ValueError("Diagnostic stop evidence must identify material delivered to this attempt")
    return {"stop_disposition": value, "evidence_refs": evidence}
