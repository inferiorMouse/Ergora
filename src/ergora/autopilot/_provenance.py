"""Quota fallback decision validation and declared-vs-effective reviewer provenance."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any, TypeGuard

import ergora.agents.backends as agent_backends
import ergora.configuration.catalog as catalog
import ergora.definitions.workflows as workflow_definitions
from ergora.agents import graph_bindings, run_admission
from ergora.agents.backend_adapters.quota import PROVIDER_QUOTA_EXHAUSTED
from ergora.autopilot import _events, _records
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


def _valid_event_plan(planned: object) -> TypeGuard[list[dict]]:
    return isinstance(planned, list) and bool(planned) and all(
        isinstance(plan, dict) and isinstance(plan.get("event"), str) and plan["event"].strip()
        for plan in planned
    )


def _has_valid_fallback_event_plan(entry: dict[str, Any], path: str, binding: dict[str, Any]) -> bool:
    planned = entry.get("planned_events")
    if not _valid_event_plan(planned):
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
    planned = entry.get("planned_events")
    if not _valid_event_plan(planned):
        raise ValueError("Invalid decision planned_events")
    recorded_details = decision_record_details(entry)
    expected: list[tuple[str, int, str, dict[str, Any]]] = []
    for slot, plan in enumerate(planned):
        name = plan["event"]
        if name == "decision_recorded":
            details = recorded_details
        else:
            plan_details = plan.get("details")
            if not isinstance(plan_details, dict):
                raise ValueError(f"Committed decision {decision_id!r} has malformed planned_events details")
            details = plan_details
        expected.append((decision_id, slot, name, details))
    return expected


def _check_decision_names(entry: dict, names: list[str]) -> None:
    if names.count("decision_recorded") != 1:
        raise ValueError("Committed decision planned_events requires exactly one decision_recorded")
    if entry.get("action") == "retry":
        required = FALLBACK_APPROVED_EVENT if entry.get("effective_binding") is not None else QUOTA_RETRY_EVENT
        if required not in names:
            raise ValueError(f"Retry decision planned_events lacks {required}")


def verify_decision_history(run: dict, events: Iterable[dict]) -> None:
    """Match every committed plan to the ordered journal, including non-final checkpoints."""
    history = run.get("decision_history")
    if not isinstance(history, list):
        raise ValueError("Missing or invalid committed decision history")
    expected = []
    seen = set()
    for entry in history:
        if not isinstance(entry, dict) or not (key := _optional_str(entry.get("decision_id"))) or key in seen:
            raise ValueError("Invalid committed decision")
        seen.add(key)
        plan = decision_events(entry)
        _check_decision_names(entry, [name for _, _, name, _ in plan])
        expected.extend(plan)
    observed = []
    for event in events:
        if "decision_id" not in event and "event_slot" not in event and event.get("event") != "decision_recorded":
            continue
        if event.get("run_id") != run["run_id"]:
            raise ValueError("Foreign checkpoint event in the event log")
        slot = event.get("event_slot")
        if type(slot) is not int:
            raise ValueError("Raw checkpoint event has invalid non-integer event_slot")
        observed.append((event.get("decision_id"), slot, event.get("event"), event.get("details")))
    if canonical_json_bytes(observed) != canonical_json_bytes(expected):
        raise ValueError("Committed decision history contradicts the event log")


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
    fallback_backend, fallback_model = fallback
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
    pins = read_admitted_leaf_bindings(run_dir, run)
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


def model_family(model: object) -> str | None:
    if not isinstance(model, str):
        return None
    return next((name for name in ("gpt", "gemini", "claude") if model.startswith(name + "-")), None)


def reviewer_requests(previewed: dict) -> dict[str, tuple[str, str, str]]:
    requests = {}
    for node in previewed["instances"]:
        if node["kind"] not in ("agent", "tool"):
            continue
        if node.get("role") != "reviewer" or node["kind"] != "agent":
            raise ValueError("Model rotation requires reviewer-only leaves")
        request = node.get("backend_request") or {}
        spec = catalog.tool_effort_spec(request.get("tool", ""))
        if not spec or not request.get("model") or not request.get(spec[0]):
            raise ValueError("Model rotation requires declared model and effort bindings")
        requests[node["path"]] = (request["tool"], request["model"], request[spec[0]])
    if len(set(requests.values())) != 2:
        raise ValueError("Model rotation requires exactly two distinct reviewer backend requests")
    return requests


def needs_rotation(requests: dict[str, tuple[str, str, str]], routing: dict, previous: dict) -> bool:
    """Swap only when every untouched default repeats the last observed family."""
    if routing.get("use_project_bindings") or any(
        routing.get(key) is not None
        for key in ("backend", "model", "effort", "review_backend", "review_model", "review_effort")
    ):
        return False
    overrides = routing.get("node_overrides", {})
    if any({"backend", "model", "effort"}.intersection(overrides.get(path, {})) for path in requests):
        return False
    defaults = {path: model_family(model) for path, (_, model, _) in requests.items()}
    families = set(defaults.values())
    if None in families or len(families) != 2:
        return False
    observed = {row["reviewer_instance"]: model_family(row.get("provenance", {}).get("effective_model"))
                for row in previous["reviews"]}
    return all(observed.get(path) == family for path, family in defaults.items())


def rotation_compatible(previewed: dict, requests: dict[str, tuple[str, str, str]]) -> bool:
    """Confirm every swapped reviewer binding can be represented without losing fields or floor."""
    bindings = set(requests.values())
    instances = {node["path"]: node for node in previewed["instances"] if node["kind"] == "agent"}
    for path, current in requests.items():
        declared = instances[path].get("backend_request") or {}
        declared_spec = catalog.tool_effort_spec(declared.get("tool", ""))
        if not declared_spec or set(declared) - {"tool", "model", declared_spec[0]}:
            return False
        (backend, model, effort), = bindings - {current}
        spec = catalog.tool_effort_spec(backend)
        if not spec:
            return False
        candidate = {"tool": backend, "model": model, spec[0]: effort}
        try:
            catalog.validate_agent_minimum(
                candidate, instances[path].get("invocation_minimum"), allow_provider_switch=True,
            )
        except ValueError:
            return False
    return True


def achieved_rotation(previous: dict, current: dict) -> bool:
    """Count only observed transitions between known model families."""
    original = model_family(previous.get("effective_model"))
    actual = model_family(current.get("effective_model"))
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
