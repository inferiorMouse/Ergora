"""Quota fallback decision validation and declared-vs-effective reviewer provenance."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import ergora.agents.backends as agent_backends
import ergora.configuration.catalog as catalog
import ergora.definitions.workflows as workflow_definitions
from ergora.agents import graph_bindings, run_admission
from ergora.agents.backend_adapters.quota import PROVIDER_QUOTA_EXHAUSTED
from ergora.autopilot import _events, _records, profiles
from ergora.configuration.routing import model_family
from ergora.development.review import findings, ledger
from ergora.storage.assets import canonical_json_bytes, canonical_sha256

QUOTA_DECISION_KIND = PROVIDER_QUOTA_EXHAUSTED
QUOTA_PAUSE_EVENT = "run_quota_paused"
QUOTA_RETRY_EVENT = "quota_retry_approved"
FALLBACK_APPROVED_EVENT = "provider_fallback_approved"
QUOTA_REOPEN_EVENTS = frozenset({QUOTA_RETRY_EVENT, FALLBACK_APPROVED_EVENT})


def control_bindings(config: dict) -> dict:
    """Pin operator controls that are absent from the immutable composition."""
    result = {}
    routing = config.get("routing", {})
    if "allowed_backends" in routing:
        result["allowed_backends"] = routing["allowed_backends"]
    if routes := config.get("loop", {}).get("revise_routes"):
        result["revise_routes"] = routes
    if floor := config.get("budget", {}).get("min_leaf_start_seconds"):
        result["min_leaf_start_seconds"] = floor
    return result


def _review_carry_digest(context: dict) -> str:
    return canonical_sha256({key: context.get(key, []) for key in ("prior_review", "prior_adjudications")})


def bind_context(bindings: dict, run: dict) -> None:
    """Pin inherited findings and decisions even when the first review has neither."""
    if "owner_clock" in run:
        bindings["context_sha256"] = canonical_sha256(run["initial_context"])
    if findings.engineering(run["workflow"]):
        bindings["review_carry_sha256"] = _review_carry_digest(run["initial_context"])


def read_admitted_leaf_bindings(run_dir: Path, run: dict[str, Any], *, verify_context: bool = False) -> dict[str, Any]:
    record = _records.admission(run_dir)
    admission = run.get("admission")
    digest = admission.get("leaf_bindings_sha256") if isinstance(admission, dict) else None
    if not digest or record is None:
        raise ValueError("Autopilot leaf bindings missing from the original admission")
    if (
        not isinstance(record, dict)
        or canonical_sha256(record) != digest
        or record.get("run_id") != run["run_id"]
        or record.get("manifest_digest") != run["manifest_digest"]
        or not isinstance(record.get("leaves"), dict)
        or record.get("controls", {}) != control_bindings(run.get("config", {}))
    ):
        raise ValueError("Autopilot leaf bindings differ from the original admission")
    if verify_context and "owner_clock" in run and record.get("context_sha256") != canonical_sha256(run["initial_context"]):
        raise ValueError("Autopilot owner task context differs from the original admission")
    if (("review_carry_sha256" in record or findings.engineering(run.get("workflow")))
            and record.get("review_carry_sha256") != _review_carry_digest(run["initial_context"])):
        raise ValueError("Autopilot review history differs from the original admission")
    return record["leaves"]


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def declared_leaf_binding(run_dir: Path, run: dict[str, Any], path: str) -> tuple[str, str | None]:
    """Read the declared backend and model from the original admission."""
    pin = read_admitted_leaf_bindings(run_dir, run).get(path)
    binding = pin.get("binding") if isinstance(pin, dict) else None
    if not isinstance(binding, dict) or not _optional_str(binding.get("tool")):
        raise ValueError(f"Leaf {path} lacks its admitted backend binding")
    return binding["tool"], _optional_str(binding.get("model"))


def _is_matching_fallback_plan_event(
    plan: dict[str, Any],
    entry: dict[str, Any],
    path: str,
    binding: dict[str, Any],
) -> bool:
    if plan.get("event") != FALLBACK_APPROVED_EVENT:
        return False
    details = plan.get("details")
    if not isinstance(details, dict):
        return False
    reopened = details.get("reopened_leaves")
    return (
        details.get("node") == path
        and type(details.get("round")) is int
        and details["round"] == entry.get("round")
        and details.get("effective_backend") == binding["tool"]
        and _optional_str(details.get("effective_model")) == _optional_str(binding.get("model"))
        and isinstance(reopened, list)
        and path in reopened
    )


def _has_valid_fallback_event_plan(entry: dict[str, Any], path: str, binding: dict[str, Any]) -> bool:
    planned = entry.get("planned_events")
    if (
        not isinstance(planned, list)
        or not planned
        or any(
            not isinstance(plan, dict) or not isinstance(plan.get("event"), str) or not plan["event"].strip()
            for plan in planned
        )
    ):
        return False
    has_recorded = any(plan["event"] == "decision_recorded" for plan in planned)
    has_fallback = any(_is_matching_fallback_plan_event(plan, entry, path, binding) for plan in planned)
    return has_recorded and has_fallback


def _is_matching_fallback_decision(
    entry: object,
    path: str,
    *,
    target_round: int | None,
    decision_id: str | None,
) -> bool:
    if not isinstance(entry, dict):
        return False
    binding = entry.get("effective_binding")
    recorded_id = entry.get("decision_id")
    mode = entry.get("effective_mode")
    entry_round = entry.get("round")
    if (
        entry.get("action") != "retry"
        or entry.get("kind") != QUOTA_DECISION_KIND
        or entry.get("node") != path
        or type(entry_round) is not int
        or entry_round < 1
        or not isinstance(recorded_id, str)
        or not recorded_id.strip()
        or not isinstance(mode, str)
        or not mode.strip()
        or not isinstance(binding, dict)
        or not isinstance(binding.get("tool"), str)
        or not binding["tool"].strip()
    ):
        return False
    if target_round is not None and (type(target_round) is not int or entry_round != target_round):
        return False
    if decision_id is not None and recorded_id != decision_id:
        return False
    return _has_valid_fallback_event_plan(entry, path, binding)


def decision_record_details(entry: dict) -> dict:
    """Bind even the largest decision without truncating its audit event."""
    if "finding_adjudications_sha256" in entry:
        raise ValueError("Finding adjudication digests belong only in the event log")
    details = {key: value for key, value in entry.items() if key not in {"planned_events", "carryover_blockers"}}
    if items := details.pop("finding_adjudications", None):
        details["finding_adjudications_sha256"] = canonical_sha256(items)
    return details


def decision_events(entry: dict[str, Any]) -> list[tuple[str, int, str, dict[str, Any]]]:
    decision_id = entry["decision_id"]
    if not entry.get("planned_events"):
        raise ValueError("Committed decision is missing required planned_events")
    recorded_details = decision_record_details(entry)
    expected: list[tuple[str, int, str, dict[str, Any]]] = []
    for slot, plan in enumerate(entry["planned_events"]):
        name = str(plan["event"])
        if name == "decision_recorded":
            details = recorded_details
        else:
            plan_details = plan.get("details")
            if not isinstance(plan_details, dict):
                raise ValueError(f"Committed decision {decision_id!r} has malformed planned_events details")
            details = plan_details
        expected.append((decision_id, slot, name, details))
    return expected


def _resolve_effective_round(run: dict[str, Any], target_round: object) -> int | None:
    if target_round is not None:
        if type(target_round) is not int or target_round < 1:
            raise ValueError(f"Invalid target_round {target_round!r} for fallback verification")
        return target_round
    raw_round = run.get("round")
    if raw_round is None:
        return None
    if type(raw_round) is not int or raw_round < 1:
        raise ValueError(f"Invalid run round {raw_round!r} for fallback verification")
    return raw_round


def _validate_fallback_log_event(event: dict[str, Any], path: str) -> tuple[str, int, str]:
    details = event.get("details")
    node = details.get("node") if isinstance(details, dict) else None
    if not isinstance(details, dict) or not isinstance(node, str) or not node.strip():
        raise ValueError(f"Malformed {FALLBACK_APPROVED_EVENT} event in the event log: missing node")
    ev_round = details.get("round")
    decision_id = event.get("decision_id")
    slot = event.get("event_slot")
    if (
        type(ev_round) is not int
        or ev_round < 1
        or not isinstance(decision_id, str)
        or not decision_id.strip()
        or type(slot) is not int
        or slot < 0
    ):
        raise ValueError(f"Malformed {FALLBACK_APPROVED_EVENT} event in the event log for leaf {node or path}")
    return node, ev_round, decision_id


def _latest_fallback_event_decision_id(
    run_dir: Path,
    run: dict[str, Any],
    path: str,
    *,
    target_round: int | None,
) -> str | None:
    run_id = run.get("run_id")
    effective_round = _resolve_effective_round(run, target_round)
    latest_id: str | None = None
    for event in _events._iter_events(run_dir):
        if event.get("run_id") != run_id or event.get("event") != FALLBACK_APPROVED_EVENT:
            continue
        node, ev_round, decision_id = _validate_fallback_log_event(event, path)
        if node != path:
            continue
        if effective_round is None or ev_round == effective_round:
            latest_id = decision_id
    return latest_id


def verify_decision_events(run_dir: Path, run: dict[str, Any], entry: dict[str, Any]) -> None:
    run_id = run.get("run_id")
    decision_id = str(entry["decision_id"])
    expected = decision_events(entry)
    observed: list[tuple[str, int, str, dict[str, Any]]] = []
    for event in _events._iter_events(run_dir):
        if event.get("run_id") != run_id or event.get("decision_id") != decision_id:
            continue
        slot = event.get("event_slot")
        name = event.get("event")
        details = event.get("details")
        if type(slot) is not int or slot < 0 or not isinstance(name, str) or not isinstance(details, dict):
            raise ValueError(
                f"Committed decision {decision_id!r} has malformed event metadata in the event log"
            )
        observed.append((decision_id, slot, name, details))
    if canonical_json_bytes(observed) != canonical_json_bytes(expected):
        raise ValueError(
            f"Committed decision {decision_id!r} is absent from or contradicts the event log"
        )


def _verify_fallback_events_in_log(run_dir: Path, run: dict, entry: dict) -> None:
    verify_decision_events(run_dir, run, entry)
    decision_id, path = entry["decision_id"], entry["node"]
    latest_log_id = _latest_fallback_event_decision_id(run_dir, run, path, target_round=entry["round"])
    if latest_log_id != decision_id:
        raise ValueError(
            f"Committed fallback decision {decision_id!r} for {path} was superseded by {latest_log_id!r} in the event log"
        )


def _normalize_fallback_from_decision(entry: dict[str, Any]) -> dict[str, Any]:
    binding = dict(entry["effective_binding"])
    reason = entry.get("fallback_reason")
    return {
        "decision_id": str(entry["decision_id"]),
        "round": entry.get("round"),
        "binding": binding,
        "backend": str(binding["tool"]),
        "model": _optional_str(binding.get("model")),
        "mode": entry.get("effective_mode"),
        "reason": str(reason) if isinstance(reason, str) and reason.strip() else QUOTA_DECISION_KIND,
    }


def _verify_override_against_history(
    path: str,
    override: object,
    decisions: list[Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    if (
        not isinstance(override, dict)
        or not isinstance(override.get("decision_id"), str)
        or not override["decision_id"].strip()
        or type(override.get("round")) is not int
        or override["round"] < 1
    ):
        raise ValueError(f"Leaf {path} fallback override is malformed")
    latest = next(
        (
            entry
            for entry in reversed(decisions)
            if _is_matching_fallback_decision(entry, path, target_round=override["round"], decision_id=None)
        ),
        None,
    )
    if latest is None or latest["decision_id"] != override["decision_id"]:
        raise ValueError(
            f"Leaf {path} fallback override lacks a matching committed operator fallback decision"
        )
    expected = _normalize_fallback_from_decision(latest)
    if (
        override.get("round") != expected["round"]
        or override.get("binding") != expected["binding"]
        or override.get("backend") != expected["backend"]
        or _optional_str(override.get("model")) != expected["model"]
        or override.get("mode") != expected["mode"]
        or override.get("reason") != expected["reason"]
    ):
        raise ValueError(f"Leaf {path} fallback override differs from committed operator fallback decision")
    return expected, latest


def _resolve_verified_fallback_decision(
    run: dict[str, Any],
    path: str,
    *,
    effective_round: int | None = None,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    raw_overrides = run.get("leaf_backend_overrides")
    if raw_overrides is not None and not isinstance(raw_overrides, dict):
        raise ValueError("Corrupted leaf_backend_overrides in Autopilot run state")
    raw_decisions = run.get("decision_history")
    decisions = raw_decisions if isinstance(raw_decisions, list) else []
    if isinstance(raw_overrides, dict) and path in raw_overrides:
        verified, entry = _verify_override_against_history(path, raw_overrides[path], decisions)
        if effective_round is None or (type(verified["round"]) is int and verified["round"] == effective_round):
            return verified, entry
    matched = next(
        (
            entry
            for entry in reversed(decisions)
            if _is_matching_fallback_decision(entry, path, target_round=effective_round, decision_id=None)
        ),
        None,
    )
    return (_normalize_fallback_from_decision(matched), matched) if matched is not None else None


def verified_leaf_fallback_decision(
    run: dict[str, Any],
    path: str,
    *,
    target_round: int | None = None,
    run_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Return the verified operator-approved fallback decision for ``path``, failing closed on tamper."""
    effective_round = _resolve_effective_round(run, target_round)
    resolved = _resolve_verified_fallback_decision(run, path, effective_round=effective_round)
    if resolved is None:
        if run_dir is not None:
            latest_log_id = _latest_fallback_event_decision_id(run_dir, run, path, target_round=effective_round)
            if latest_log_id is not None:
                raise ValueError(
                    f"the event log records committed fallback decision {latest_log_id!r} for {path} "
                    "that is absent from Autopilot run state"
                )
        return None
    normalized, entry = resolved
    if run_dir is None:
        raise ValueError(
            f"Verifying committed fallback decision for {path} requires run_dir to cross-check the event log"
        )
    _verify_fallback_events_in_log(run_dir, run, entry)
    return normalized


def build_leaf_provenance_entry(
    run_dir: Path,
    run: dict[str, Any],
    path: str,
    effective: tuple[str | None, str | None],
    *,
    target_round: int | None = None,
) -> dict[str, Any]:
    """Build and fail-closed verify declared-vs-effective provenance for one leaf."""
    declared_backend, declared_model = declared_leaf_binding(run_dir, run, path)
    effective_backend = _optional_str(effective[0])
    effective_model = _optional_str(effective[1])
    if effective_backend is None:
        raise ValueError(f"Leaf {path} completed receipt is missing effective backend identity")
    fallback = verified_leaf_fallback_decision(run, path, target_round=target_round, run_dir=run_dir)
    substituted = effective_backend != declared_backend or effective_model != declared_model
    if fallback is not None and (fallback["backend"], fallback["model"]) != (effective_backend, effective_model):
        raise ValueError(
            f"Leaf {path} executed with ({effective_backend!r}, {effective_model!r}), which differs from "
            f"authorized operator fallback ({fallback['backend']!r}, {fallback['model']!r})"
        )
    if substituted and fallback is None:
        raise ValueError(
            f"Leaf {path} executed with ({effective_backend!r}, {effective_model!r}) instead of declared "
            f"({declared_backend!r}, {declared_model!r}) without an authorized operator fallback decision"
        )
    return {
        "node": path,
        "declared_backend": declared_backend,
        "declared_model": declared_model,
        "effective_backend": effective_backend,
        "effective_model": effective_model,
        "substituted": substituted,
        "fallback_decision_id": fallback["decision_id"] if substituted and fallback is not None else None,
        "fallback_reason": fallback["reason"] if substituted and fallback is not None else None,
    }


def verify_report_review_provenance(
    run_dir: Path,
    run: dict[str, Any],
    report: dict[str, Any],
    verified_receipts: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Recompute and verify mandatory reviewer provenance against verified receipts and decision history."""
    label_id = str(run.get("run_id") or run_dir.name)
    raw_states = run.get("node_states")
    node_states: dict[str, Any] = raw_states if isinstance(raw_states, dict) else {}
    expected: list[dict[str, Any]] = []
    for receipt in verified_receipts:
        if receipt.get("role") != "reviewer":
            continue
        node = str(receipt["node"])
        nstate = node_states.get(node)
        target_round = (
            nstate.get("completed_round")
            if isinstance(nstate, dict) and type(nstate.get("completed_round")) is int and nstate["completed_round"] >= 1
            else run.get("round")
        )
        expected.append(
            build_leaf_provenance_entry(
                run_dir,
                run,
                node,
                (_optional_str(receipt.get("backend")), _optional_str(receipt.get("model"))),
                target_round=target_round if type(target_round) is int else None,
            )
        )
    ledger.verify_report_ledger(report, review_ledger(run, verified_receipts, expected))
    if "review_provenance" not in report:
        raise ValueError(f"Autopilot run {label_id} acceptance_report is missing mandatory review_provenance")
    recorded = report.get("review_provenance")
    if not isinstance(recorded, list) or canonical_json_bytes(recorded) != canonical_json_bytes(expected):
        raise ValueError(
            f"Autopilot run {label_id} acceptance_report.review_provenance contradicts verified reviewer receipts"
        )
    return expected


def _codex_config_for_leaf(run: dict[str, Any], path: str) -> Path | None:
    routing = (run.get("config") or {}).get("routing") or {}
    override = (routing.get("node_overrides") or {}).get(path) or {}
    raw = (
        override.get("codex_config")
        or (routing.get("backend_configs") or {}).get("codex")
        or routing.get("codex_config")
    )
    return Path(raw).expanduser() if isinstance(raw, str) and raw.strip() else None


def _apply_switched_minimum(candidate: dict[str, Any], minimum: dict[str, Any] | None) -> None:
    req = catalog.switched_minimum_effort(candidate["tool"], _optional_str(candidate.get("model")), minimum)
    if req is None:
        return
    effort_field, floor = req
    model = _optional_str(candidate.get("model"))
    if candidate["tool"] == "antigravity-cli" and model is not None and catalog.antigravity_model_effort_info(model) is not None:
        return
    if effort_field not in candidate:
        candidate[effort_field] = floor


def validate_fallback_binding(
    run_dir: Path,
    run: dict[str, Any],
    target_path: str,
    fallback: tuple[str, str | None],
    *,
    leaf_mode: str,
) -> dict[str, Any]:
    """Fail-closed validation of an operator-approved fallback backend/model for a paused leaf."""
    pins = read_admitted_leaf_bindings(run_dir, run)
    fallback_backend, fallback_model = fallback
    require_allowed_backend(run["config"]["routing"], target_path, fallback_backend)
    component = catalog.COMPONENTS.get(fallback_backend)
    if not isinstance(component, dict) or component.get("kind") != "agent":
        raise ValueError(f"Unknown or unsupported fallback backend: {fallback_backend!r}")
    if not agent_backends.supports_mode(fallback_backend, leaf_mode):
        raise ValueError(f"Fallback backend {fallback_backend!r} does not support {leaf_mode} composition calls")
    checked = workflow_definitions.inspect_manifest(run_dir / "manifest", material=True)
    if checked["digest"] != run["manifest_digest"]:
        raise ValueError(f"Autopilot run {run['run_id']} frozen manifest digest mismatch on disk")
    instance = next(
        (
            item
            for item in checked["composition"]["instances"]
            if item.get("kind") == "agent" and item.get("path") == target_path
        ),
        None,
    )
    if instance is None:
        raise ValueError(f"Paused leaf {target_path} is absent from the frozen manifest")
    codex_config = _codex_config_for_leaf(run, target_path)
    candidate: dict[str, Any] = {"tool": fallback_backend}
    if fallback_model is not None:
        candidate["model"] = fallback_model
    elif fallback_backend == "codex":
        resolved_model = graph_bindings.effective_leaf_model(candidate, codex_config, leaf_mode)
        if resolved_model is not None:
            candidate["model"] = resolved_model
    if fallback_backend == "codex" and leaf_mode == "workspace-task-mcp":
        admitted_binding = (pins.get(target_path) or {}).get("binding") or {}
        if admitted_binding.get("tool") == "codex" and admitted_binding.get("sandbox") == "current-container":
            candidate["sandbox"] = "current-container"
    _apply_switched_minimum(candidate, instance.get("invocation_minimum"))
    run_admission.preflight_graph_leaf(
        instance,
        codex_config,
        binding=candidate,
        allow_provider_switch=True,
        mode=leaf_mode,
    )
    return candidate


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


def review_ledger(run: dict, receipts: list[dict], provenance: list[dict]) -> dict | None:
    if not receipts or not all(item.get("review_observation") for item in receipts):
        return None
    context = run["initial_context"]
    prior = context.get("prior_review", [])
    previous = {row["reviewer_instance"]: row["provenance"] for row in prior[-1]["reviews"]} if prior else {}
    routes = {item["node"]: item for item in provenance}
    reviews = []
    for item in receipts:
        path = item["node"]
        actual = routes[path]
        route = {**actual, "rotation_achieved": achieved_rotation(previous.get(path, {}), actual)}
        reviews.append({**item["review_observation"], "provenance": route})
    return ledger.append(prior, ledger.candidate(context), reviews, adjudications=context.get("prior_adjudications", ()))
