"""Quota fallback decision validation and declared-vs-effective reviewer provenance."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import ergora.agents.backends as agent_backends
import ergora.agents.graphs as graphs
import ergora.agents.runs as agent_runs
import ergora.configuration.catalog as catalog
import ergora.definitions.workflows as workflow_definitions
from ergora.agents.backend_adapters.quota import PROVIDER_QUOTA_EXHAUSTED
from ergora.autopilot import _events
from ergora.development.review import ledger
from ergora.storage.assets import canonical_json_bytes, canonical_sha256, decode_record, read_raw

QUOTA_DECISION_KIND = PROVIDER_QUOTA_EXHAUSTED
QUOTA_PAUSE_EVENT = "run_quota_paused"
QUOTA_RETRY_EVENT = "quota_retry_approved"
FALLBACK_APPROVED_EVENT = "provider_fallback_approved"
QUOTA_REOPEN_EVENTS = frozenset({QUOTA_RETRY_EVENT, FALLBACK_APPROVED_EVENT})


def _read_admitted_pins(run_dir: Path, run: dict[str, Any]) -> dict[str, Any] | None:
    pins = run_dir / "leaf-bindings.json"
    admission = run.get("admission")
    digest = admission.get("leaf_bindings_sha256") if isinstance(admission, dict) else None
    if digest is None and not os.path.lexists(pins):
        return None
    record = decode_record(read_raw(pins))
    if (
        not isinstance(record, dict)
        or canonical_sha256(record) != digest
        or record.get("run_id") != run["run_id"]
        or record.get("manifest_digest") != run["manifest_digest"]
        or not isinstance(record.get("leaves"), dict)
    ):
        raise ValueError("Autopilot leaf bindings differ from the original admission")
    return record["leaves"]


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def declared_leaf_binding(run_dir: Path, run: dict[str, Any], path: str) -> tuple[str | None, str | None]:
    """Return ``(declared_backend, declared_model)`` from immutable admitted pins or routes."""
    pins = _read_admitted_pins(run_dir, run)
    if pins is not None and path in pins:
        pin = pins[path]
        binding = pin.get("binding") if isinstance(pin, dict) else None
        if isinstance(binding, dict):
            return _optional_str(binding.get("tool")), _optional_str(binding.get("model"))
    routes = (run.get("admission") or {}).get("routes", ())
    for route in routes:
        if isinstance(route, dict) and route.get("path") == path:
            return _optional_str(route.get("tool")), _optional_str(route.get("model"))
    return None, None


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


def _expected_decision_event_tuples(entry: dict[str, Any]) -> list[tuple[str, int, str, dict[str, Any]]]:
    decision_id = str(entry["decision_id"])
    recorded_details = {
        key: value for key, value in entry.items() if key not in {"planned_events", "carryover_blockers"}
    }
    expected: list[tuple[str, int, str, dict[str, Any]]] = []
    for slot, plan in enumerate(entry["planned_events"]):
        name = str(plan["event"])
        if name == "decision_recorded":
            details = recorded_details
        else:
            plan_details = plan.get("details")
            if not isinstance(plan_details, dict):
                raise ValueError(f"Committed fallback decision {decision_id!r} has malformed planned_events details")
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
        raise ValueError(f"Malformed {FALLBACK_APPROVED_EVENT} event in events.jsonl: missing node")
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
        raise ValueError(f"Malformed {FALLBACK_APPROVED_EVENT} event in events.jsonl for leaf {node or path}")
    return node, ev_round, decision_id


def _latest_fallback_event_decision_id(
    run_dir: Path,
    run: dict[str, Any],
    path: str,
    *,
    target_round: int | None,
) -> str | None:
    events_path = _events._events_path(run_dir)
    if not os.path.lexists(events_path):
        return None
    run_id = run.get("run_id")
    effective_round = _resolve_effective_round(run, target_round)
    latest_id: str | None = None
    for event in _events._iter_events(events_path):
        if event.get("run_id") != run_id or event.get("event") != FALLBACK_APPROVED_EVENT:
            continue
        node, ev_round, decision_id = _validate_fallback_log_event(event, path)
        if node != path:
            continue
        if effective_round is None or ev_round == effective_round:
            latest_id = decision_id
    return latest_id


def _verify_fallback_events_in_log(run_dir: Path, run: dict[str, Any], entry: dict[str, Any]) -> None:
    events_path = _events._events_path(run_dir)
    if not os.path.lexists(events_path):
        raise ValueError("Autopilot event log is missing committed fallback decision events")
    run_id = run.get("run_id")
    decision_id = str(entry["decision_id"])
    path = str(entry["node"])
    entry_round = entry["round"]
    expected = _expected_decision_event_tuples(entry)
    observed: list[tuple[str, int, str, dict[str, Any]]] = []
    for event in _events._iter_events(events_path):
        if event.get("run_id") != run_id or event.get("decision_id") != decision_id:
            continue
        slot = event.get("event_slot")
        name = event.get("event")
        details = event.get("details")
        if type(slot) is not int or slot < 0 or not isinstance(name, str) or not isinstance(details, dict):
            raise ValueError(
                f"Committed fallback decision {decision_id!r} has malformed event metadata in events.jsonl"
            )
        observed.append((decision_id, slot, name, details))
    if canonical_json_bytes(observed) != canonical_json_bytes(expected):
        raise ValueError(
            f"Committed fallback decision {decision_id!r} is absent from or contradicts events.jsonl"
        )
    latest_log_id = _latest_fallback_event_decision_id(run_dir, run, path, target_round=entry_round)
    if latest_log_id != decision_id:
        raise ValueError(
            f"Committed fallback decision {decision_id!r} for {path} was superseded by {latest_log_id!r} in events.jsonl"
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
                    f"events.jsonl records committed fallback decision {latest_log_id!r} for {path} "
                    "that is absent from Autopilot run state"
                )
        return None
    normalized, entry = resolved
    if run_dir is None:
        raise ValueError(
            f"Verifying committed fallback decision for {path} requires run_dir to cross-check events.jsonl"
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
    if declared_backend is not None and effective_backend is None:
        raise ValueError(f"Leaf {path} completed receipt is missing effective backend identity")
    fallback = verified_leaf_fallback_decision(run, path, target_round=target_round, run_dir=run_dir)
    substituted = (
        declared_backend is not None
        and effective_backend is not None
        and (effective_backend != declared_backend or effective_model != declared_model)
    )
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


def _allow_historical_omitted_provenance(
    run_dir: Path,
    run: dict[str, Any],
    expected_provenance: list[dict[str, Any]],
) -> bool:
    admission = run.get("admission")
    has_pins = os.path.lexists(run_dir / "leaf-bindings.json") or (
        isinstance(admission, dict) and admission.get("leaf_bindings_sha256") is not None
    )
    if has_pins or run.get("leaf_backend_overrides"):
        return False
    decisions = run.get("decision_history")
    if isinstance(decisions, list) and any(
        isinstance(item, dict)
        and (item.get("kind") == QUOTA_DECISION_KIND or item.get("action") == "retry")
        for item in decisions
    ):
        return False
    return all(not item["substituted"] for item in expected_provenance)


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
    if report.get("review_ledger") != review_ledger(run, verified_receipts, expected):
        raise ValueError("Review ledger differs from verified original receipts")
    if "review_provenance" not in report:
        if _allow_historical_omitted_provenance(run_dir, run, expected):
            return expected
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
        resolved_model = graphs.effective_leaf_model(candidate, codex_config, leaf_mode)
        if resolved_model is not None:
            candidate["model"] = resolved_model
    pins = _read_admitted_pins(run_dir, run)
    if fallback_backend == "codex" and leaf_mode == "workspace-task-mcp" and pins is not None:
        admitted_binding = (pins.get(target_path) or {}).get("binding") or {}
        if admitted_binding.get("tool") == "codex" and admitted_binding.get("sandbox") == "current-container":
            candidate["sandbox"] = "current-container"
    _apply_switched_minimum(candidate, instance.get("invocation_minimum"))
    agent_runs.preflight_graph_leaf(
        instance,
        codex_config,
        binding=candidate,
        allow_provider_switch=True,
        mode=leaf_mode,
    )
    return candidate


def achieved_rotation(previous: dict, current: dict) -> bool:
    """Count only observed transitions between known model families."""
    def family(entry: dict) -> str | None:
        model = entry.get("effective_model")
        if not isinstance(model, str):
            return None
        return next((name for name in ("gpt", "gemini", "claude") if model.startswith(name + "-")), None)

    original, actual = family(previous), family(current)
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
    return ledger.append(prior, ledger.candidate(context), reviews)
