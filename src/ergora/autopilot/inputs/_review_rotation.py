"""Follow-up review model rotation, backend allowlist checks, and review ledger assembly."""

from __future__ import annotations

import ergora.agents.backend_adapters.registry as agent_backends
import ergora.configuration.catalog as catalog
from ergora.autopilot.policy import profiles
from ergora.configuration.routing import model_family
from ergora.review import ledger


def _observed_family(provenance: dict) -> str | None:
    return model_family(provenance.get("effective_model"), tool=provenance.get("effective_backend"))


def _review_family(binding: dict) -> str | None:
    return model_family(binding.get("model"), tool=binding.get("tool"))


def _portable(binding: dict) -> bool:
    spec = catalog.tool_effort_spec(binding.get("tool", ""))
    permitted = {"tool", "model"} | ({spec[0]} if spec else set())
    return not binding.keys() - permitted


def require_allowed_backend(routing: dict, path: str, tool: str) -> None:
    if "allowed_backends" in routing and tool not in routing["allowed_backends"]:
        raise ValueError(f"{path}: {tool} blocked by routing.allowed_backends")


def _unavailable(binding: dict, routing: dict) -> str | None:
    tool = binding.get("tool", "")
    try:
        require_allowed_backend(routing, "Reviewer", tool)
        agent_backends.for_binding(binding).check_invocation()
    except (ValueError, OSError, RuntimeError, ImportError) as error:
        return f"{tool} unavailable ({error})"
    return None


def _rotation_compatible(node: dict, candidate: dict) -> bool:
    try:
        catalog.validate_agent_minimum(candidate, node.get("invocation_minimum"), allow_provider_switch=True)
    except ValueError:
        return False
    return True


def _rotation_axes(nodes: list[dict], routing: dict) -> list[dict]:
    if not nodes or any(n.get("role") != "reviewer" or n["kind"] != "agent" for n in nodes):
        raise ValueError("Model rotation requires reviewer-only leaves")
    if routing.get("use_project_bindings") or any(routing.get(key) is not None for key in (
        "backend", "model", "effort", "review_backend", "review_model", "review_effort"
    )):
        return []
    overrides = routing.get("node_overrides", {})
    return [node for node in nodes if not profiles.has_route_override(overrides.get(node["path"], {}))]


def _bind_reviewer(routing: dict, path: str, target: dict) -> None:
    backend = target["tool"]
    override = routing.setdefault("node_overrides", {}).setdefault(path, {})
    override["backend"] = backend
    if "model" in target:
        override["model"] = target["model"]
    spec = catalog.tool_effort_spec(backend)
    if spec and spec[0] in target:
        override["effort"] = target[spec[0]]
    reason = "Explicit routing.swap_review_models" if routing.get("swap_review_models") else "Automatic follow-up review model rotation"
    routing.update(allow_provider_switch=True, backend_reason=reason)


def _rotate_axes(nodes: list[dict], selected: list[dict], routing: dict, prior: dict) -> tuple[dict, dict]:
    observed = {row["reviewer_instance"]: _observed_family(row.get("provenance", {})) for row in prior.get("reviews", ())}
    declared = []
    for node in nodes:
        if (binding := node.get("backend_request") or {}) not in declared:
            declared.append(binding)
    failures = [_unavailable(b, routing) for b in declared]
    ring = [b for b, failure in zip(declared, failures, strict=True) if not failure and _review_family(b) and _portable(b)]
    diverse = len({_review_family(b) for b in ring}) >= 2
    reason = "incompatible invocation_minimum or binding" if diverse else "requires at least two eligible families"
    available = ", ".join(b["tool"] for b in ring) or "none"
    detail = "; ".join([f"{reason} (available: {available})", *filter(None, failures)])
    axes, skipped = {}, {}
    for node in selected:
        path, default = node["path"], node.get("backend_request") or {}
        family, i = _review_family(default), declared.index(default)
        rotate = routing.get("swap_review_models") or (family and observed.get(path) == family)
        candidates = [b for b in declared[i + 1:] + declared[:i] if b in ring and _rotation_compatible(node, b)]
        target = next((b for b in candidates if _review_family(b) != family), None)
        if rotate and diverse and _portable(default) and family and target:
            _bind_reviewer(routing, path, target)
            axes[path] = {"from": family, "to": _review_family(target),
                          "from_backend": default["tool"], "to_backend": target["tool"]}
        elif rotate or failures[i]:
            skipped[path] = detail
            if failures[i] and not routing.get("swap_review_models"):
                if not candidates:
                    raise ValueError(f"No permitted compatible reviewer route for {path}: {detail}")
                _bind_reviewer(routing, path, candidates[0])
    return axes, skipped


def rotate_review_models(config: dict, previewed: dict, prior_rounds: list[dict] | None = None) -> list[dict]:
    routing = config["routing"]
    swap = routing.get("swap_review_models")
    if swap is False:
        return [{"code": "review_rotation_disabled", "severity": "info", "message": "Reviewer rotation disabled"}]
    if not swap and not prior_rounds:
        return []
    nodes = [node for node in previewed["instances"] if node["kind"] in ("agent", "tool")]
    selected = _rotation_axes(nodes, routing)
    if not selected and not swap:
        return []
    if not selected:
        raise ValueError("Explicit review rotation cannot be satisfied: routing overrides cover all reviewer axes")
    axes, skipped = _rotate_axes(nodes, selected, routing, prior_rounds[-1] if prior_rounds else {})
    diagnostics = []
    if skipped:
        message = "Review rotation skipped " + ", ".join(skipped) + " (" + "; ".join(sorted(set(skipped.values()))) + ")"
        if swap:
            raise ValueError("Explicit review rotation cannot be satisfied: " + message)
        diagnostics.append({"code": "review_rotation_skipped", "severity": "warning", "message": message, "axes": skipped})
    if axes:
        diagnostics.append({"code": "review_rotation_active", "severity": "info", "axes": axes,
                            "message": ", ".join(f"{p} {a['from']} -> {a['to']}" for p, a in axes.items())})
    return diagnostics


def achieved_rotation(previous: dict, current: dict) -> bool:
    """Count only observed transitions between known model families."""
    original = _observed_family(previous)
    actual = _observed_family(current)
    return bool(original and actual and original != actual)


def review_route(run: dict, actual: dict) -> dict:
    prior = run["initial_context"].get("prior_review", [])
    reviews = prior[-1]["reviews"] if prior else ()
    previous = next((row["provenance"] for row in reviews if row["reviewer_instance"] == actual["node"]), {})
    return {**actual, "rotation_achieved": achieved_rotation(previous, actual)}


def review_ledger(run: dict, receipts: list[dict], provenance: list[dict]) -> dict | None:
    if not receipts or not all(item.get("review_observation") for item in receipts):
        return None
    context = run["initial_context"]
    reviews = [item["review_observation"] for item in receipts]
    routes = {actual["node"]: review_route(run, actual) for actual in provenance}
    if any(row["provenance"] != routes.get(row["reviewer_instance"]) for row in reviews):
        raise ValueError("Review observations differ from verified reviewer provenance")
    return ledger.append(context.get("prior_review", []), ledger.candidate(context), reviews,
                         adjudications=context.get("prior_adjudications", ()))
