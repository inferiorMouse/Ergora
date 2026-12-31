"""Quota fallback decision validation and declared-vs-effective reviewer provenance."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any, TypeGuard

import ergora.agents.backend_adapters.registry as agent_backends
import ergora.configuration.catalog as catalog
import ergora.definitions.workflows as workflow_definitions
from ergora.agents.attempts import run_admission
from ergora.agents.backend_adapters.quota import PROVIDER_CONTENT_POLICY_REJECTED, PROVIDER_QUOTA_EXHAUSTED
from ergora.autopilot.inputs._review_rotation import (
    achieved_rotation as achieved_rotation,
)
from ergora.autopilot.inputs._review_rotation import (
    active_manifest_leaves as active_manifest_leaves,
)
from ergora.autopilot.inputs._review_rotation import (
    carried_verdicts as carried_verdicts,
)
from ergora.autopilot.inputs._review_rotation import (
    require_allowed_backend as require_allowed_backend,
)
from ergora.autopilot.inputs._review_rotation import (
    review_ledger as review_ledger,
)
from ergora.autopilot.inputs._review_rotation import (
    review_route as review_route,
)
from ergora.autopilot.inputs._review_rotation import (
    rotate_review_models as rotate_review_models,
)
from ergora.autopilot.policy import profiles
from ergora.autopilot.state import _checkpoints, _events, _projections, _records
from ergora.configuration.routing import model_family
from ergora.definitions import evidence_report, graph_contracts
from ergora.improvement.template_forge_eval import COUNTERFACTUAL_CHECK
from ergora.review import findings, ledger, tiering
from ergora.storage.assets import canonical_json_bytes, canonical_sha256

QUOTA_DECISION_KIND = PROVIDER_QUOTA_EXHAUSTED
CONTENT_POLICY_DECISION_KIND = PROVIDER_CONTENT_POLICY_REJECTED
FALLBACK_DECISION_KINDS = frozenset({QUOTA_DECISION_KIND, CONTENT_POLICY_DECISION_KIND})
QUOTA_PAUSE_EVENT = "run_quota_paused"
CONTENT_POLICY_PAUSE_EVENT = "run_content_policy_paused"
QUOTA_RETRY_EVENT = "quota_retry_approved"
FALLBACK_APPROVED_EVENT = "provider_fallback_approved"
QUOTA_REOPEN_EVENTS = frozenset({QUOTA_RETRY_EVENT, FALLBACK_APPROVED_EVENT})
REVIEW_RETRY_EVENT = "review_contract_retried"
RESPONSE_RETRY_EVENT = "response_contract_retried"
AUTO_RETRY_EVENTS = frozenset({"transport_retry", RESPONSE_RETRY_EVENT})
REOPEN_EVENTS = QUOTA_REOPEN_EVENTS | {REVIEW_RETRY_EVENT}


def check_independent_families(run: dict, pins: dict, *, directory: Path | None = None,
                               composition: dict | None = None) -> dict[str, str]:
    """Enforce independent routes both at binding and after an authorized provider fallback."""
    leaves = run["leaves"]
    pairs = []
    if "council_round" in run["admission"]:
        pairs.append([leaf["path"] for leaf in leaves])
    if any(leaf.get("required_host_check") == COUNTERFACTUAL_CHECK for leaf in leaves):
        writers = graph_contracts.resolve_host_check_writers(leaves)
        pairs.extend([writers[leaf["path"]]["path"], leaf["path"]] for leaf in leaves
                     if leaf.get("required_host_check") == COUNTERFACTUAL_CHECK)
    families = {}
    for pair in pairs:
        for path in pair:
            fallback = verified_leaf_fallback_decision(run, path, run_dir=directory) if directory is not None else None
            binding = (fallback or pins[path])["binding"]
            family = model_family(binding.get("model"), tool=binding["tool"])
            if not family:
                raise ValueError(f"{path} lacks an identifiable model family on {binding['tool']}")
            families[path] = family
        selected = {families[path] for path in pair}
        if len(selected) < 2:
            # At admission compare with the workflow defaults. On fallback compare with the admitted routes.
            defaults = {leaf["path"]: leaf["backend_request"] for leaf in (composition or {}).get("instances", ())
                        if leaf["path"] in pair}
            requested = (defaults.get(path, pins[path]["binding"]) for path in pair)
            expected = {model_family(b.get("model"), tool=b["tool"]) for b in requested}
            missing = sorted(family for family in expected - selected if family)
            detail = f" ({', '.join(missing)})" if missing else ""
            raise ValueError(f"Missing independent model family{detail} for {', '.join(pair)}. "
                             f"Both routes use {families[pair[0]]}")
    return families


def writer_isolation(pin: dict, *, native: bool) -> dict:
    """A shell grant or an empty network allowlist says nothing about shell egress."""
    capabilities = (agent_backends.for_binding(pin["binding"]).composition_policy(pin["mode"])["capabilities"]
                    if native else {})
    sandbox = capabilities.get("backend_sandbox", {})
    effective = {}
    for key in ("filesystem", "credentials", "shell_egress"):
        enforced = (sandbox.get("status") == "enforced" and sandbox.get("effective")
                    and sandbox.get("effective") != "current-container"
                    and capabilities.get(key, {}).get("status") == "enforced")
        effective[key] = "enforced" if enforced else "advisory"
    return {"requested": sandbox.get("requested", "host-runner"), "effective": effective}


def verify_writer_handoff(directory: Path, run: dict, pins: dict) -> None:
    """Recheck the effective writer after any fallback and the original human authorization."""
    handoff = run["admission"].get("writer_handoff")
    if not handoff:
        return
    path = handoff["writer"]
    pin = verified_leaf_fallback_decision(run, path, run_dir=directory) or pins[path]
    policy = writer_isolation(pin, native=handoff["native"])
    if any(handoff[key] != value for key, value in policy.items()):
        raise ValueError("Writer isolation changed after design dossier admission")
    if handoff["requires_inspection"]:
        entry = _checkpoints.handoff_approval(run, handoff)
        if not entry:
            raise ValueError("Writer requires the original design dossier inspection")
        verify_decision_events(directory, run, entry)


def control_bindings(config: dict) -> dict:
    """Pin operator controls that are absent from the immutable composition."""
    result = {}
    routing = config.get("routing", {})
    result.update({key: routing[key] for key in ("allowed_backends", *tiering.REVIEW_OPTIONS) if key in routing})
    if loop := config.get("loop"):
        result["loop"] = {key: loop[key] for key in ("feedback_node", "revise_from", "revise_routes") if key in loop}
    if floor := config.get("budget", {}).get("min_leaf_start_seconds"):
        result["min_leaf_start_seconds"] = floor
    if "max_retries" in config.get("budget", {}):
        result["max_retries"] = config["budget"]["max_retries"]
    return result


def _review_carry_digest(run: dict) -> str:
    # Cold dispatch must use the admitted bytes, including inline attachments and sealed grants.
    return canonical_sha256({"workflow": run["workflow"], "root_digest": run["admission"]["coverage"]["root_digest"],
                             "initial_context": run["initial_context"],
                             "carried_review_axes": run.get("admission", {}).get("carried_review_axes", {})})


def _design_digest(run: dict) -> str | None:
    admission = run.get("admission", {})
    fields = {key: admission[key] for key in ("common_premise", "common_premise_digest", "neutral_premise_cards",
              "council_round", "writer_handoff", "independent_families") if key in admission}
    if fields:
        return canonical_sha256({"design": fields, "workflow": run["workflow"], "inputs": run["config"]["inputs"],
                                 "context": run["initial_context"], "project": run["project"]})
    return None


def bind_context(bindings: dict, run: dict) -> None:
    """Pin inherited findings and decisions even when the first review has neither."""
    if "owner_clock" in run or any(map(evidence_report.is_evidence_report_leaf, run["leaves"])):
        bindings["context_sha256"] = canonical_sha256(run["initial_context"])
    if findings.engineering(run["workflow"]):
        bindings["review_carry_sha256"] = _review_carry_digest(run)
    if design := _design_digest(run):
        bindings["design_sha256"] = design
    if checklist_sha := (run.get("admission") or {}).get("acceptance_checklist_sha256"):
        bindings["acceptance_checklist_sha256"] = checklist_sha
        bindings["acceptance_checklist_leaves"] = _projections.checklist_recipient_leaves(run)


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
    report = any(map(evidence_report.is_evidence_report_leaf, run.get("leaves", ())))
    if ((report or (verify_context and "owner_clock" in run))
            and record.get("context_sha256") != canonical_sha256(run["initial_context"])):
        raise ValueError("Autopilot owner task context differs from the original admission")
    if record.get("design_sha256") != _design_digest(run):
        raise ValueError("Council premise, dossier or isolation policy differs from the original admission")
    if (("review_carry_sha256" in record or findings.engineering(run.get("workflow")))
            and record.get("review_carry_sha256") != _review_carry_digest(run)):
        raise ValueError("Autopilot review history differs from the original admission")
    _projections.verify_admitted_checklist_binding(run, record)
    return record["leaves"]


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


LeafIdentity = tuple[str | None, str | None, str | None]


def binding_identity(binding: dict) -> LeafIdentity:
    return _optional_str(binding.get("tool")), _optional_str(binding.get("model")), catalog.binding_effort(binding)


def declared_leaf_binding(run_dir: Path, run: dict[str, Any], path: str) -> dict:
    """Read the admitted route from the immutable per-leaf selection."""
    pin = read_admitted_leaf_bindings(run_dir, run).get(path)
    binding = pin.get("binding") if isinstance(pin, dict) else None
    if not isinstance(binding, dict) or not _optional_str(binding.get("tool")):
        raise ValueError(f"Leaf {path} lacks its admitted backend binding")
    return binding


def _valid_leaf_bindings_map(raw_map: object, reopened: object) -> bool:
    if raw_map is None:
        return True
    if not isinstance(raw_map, dict) or not raw_map or not isinstance(reopened, list):
        return False
    for key, value in raw_map.items():
        if not isinstance(key, str) or not key.strip() or key not in reopened:
            return False
        if not isinstance(value, dict):
            return False
        binding, mode = value.get("binding"), value.get("mode")
        if (
            not isinstance(binding, dict)
            or not isinstance(binding.get("tool"), str)
            or not binding["tool"].strip()
            or not isinstance(mode, str)
            or not mode.strip()
        ):
            return False
    return True


def _fallback_target_entry(entry: dict[str, Any], path: str) -> tuple[dict[str, Any], str] | None:
    if entry.get("node") == path:
        binding, mode = entry.get("effective_binding"), entry.get("effective_mode")
    else:
        raw_map = entry.get("leaf_bindings")
        if not isinstance(raw_map, dict) or not isinstance(raw_map.get(path), dict):
            return None
        binding, mode = raw_map[path].get("binding"), raw_map[path].get("mode")
    if (
        not isinstance(binding, dict)
        or not isinstance(binding.get("tool"), str)
        or not binding["tool"].strip()
        or not isinstance(mode, str)
        or not mode.strip()
    ):
        return None
    return binding, mode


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
    if (
        type(details.get("round")) is not int
        or details["round"] != entry.get("round")
        or not isinstance(reopened, list)
        or path not in reopened
        or not _valid_leaf_bindings_map(details.get("leaf_bindings"), reopened)
    ):
        return False
    if (
        (entry.get("leaf_bindings") is not None or details.get("leaf_bindings") is not None)
        and details.get("leaf_bindings") != entry.get("leaf_bindings")
    ):
        return False
    if details.get("node") == path:
        return (
            details.get("effective_backend") == binding["tool"]
            and _optional_str(details.get("effective_model")) == _optional_str(binding.get("model"))
        )
    leaf_map = details.get("leaf_bindings")
    return isinstance(leaf_map, dict) and path in leaf_map and leaf_map[path]["binding"] == binding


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
    target_pair = _fallback_target_entry(entry, path)
    recorded_id = entry.get("decision_id")
    entry_round = entry.get("round")
    if (
        entry.get("action") != "retry"
        or entry.get("kind") not in FALLBACK_DECISION_KINDS
        or target_pair is None
        or type(entry_round) is not int
        or entry_round < 1
        or not isinstance(recorded_id, str)
        or not recorded_id.strip()
    ):
        return False
    if target_round is not None and (type(target_round) is not int or entry_round != target_round):
        return False
    if decision_id is not None and recorded_id != decision_id:
        return False
    binding, _mode = target_pair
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


def _check_review_retry(entry: dict, names: list[str]) -> None:
    if (entry.get("action") != "retry" or entry.get("node") != profiles.FINAL_ACCEPT_GATE
            or entry.get("phase") != "after" or names != [REVIEW_RETRY_EVENT, "decision_recorded"]):
        raise ValueError("Invalid review contract retry event plan")
    details = entry["planned_events"][0]["details"]
    paths, attempts = details.get("reopened_leaves"), details.get("previous_attempts")
    preserved = details.get("preserved_attempts")
    if (type(details.get("round")) is not int or details["round"] != entry.get("round")
            or not isinstance(paths, list) or not paths or not all(_optional_str(path) for path in paths)
            or not isinstance(attempts, dict) or len(paths) != len(attempts) or set(paths) != attempts.keys()
            or not isinstance(preserved, dict) or preserved.keys() & attempts.keys()
            or not all(_optional_str(attempt) for attempt in (*attempts.values(), *preserved.values()))):
        raise ValueError("Invalid review contract retry attempts")


def _check_decision_names(entry: dict, names: list[str]) -> None:
    if names.count("decision_recorded") != 1:
        raise ValueError("Committed decision planned_events requires exactly one decision_recorded")
    if _checkpoints.CARD_ACTIONS.get(entry.get("action", "")) == "assumption_challenge":
        if names != ["challenge_resolved", "decision_recorded"]:
            raise ValueError("Invalid assumption challenge decision event plan")
        return
    if REVIEW_RETRY_EVENT in names or (entry.get("action") == "retry" and entry.get("node") == profiles.FINAL_ACCEPT_GATE):
        _check_review_retry(entry, names)
        return
    if entry.get("action") == "retry":
        required = FALLBACK_APPROVED_EVENT if entry.get("effective_binding") is not None else QUOTA_RETRY_EVENT
        if required not in names:
            raise ValueError(f"Retry decision planned_events lacks {required}")


def committed_decision_events(run: dict) -> list[tuple[str, int, str, dict]]:
    """Validate saved plans before using their attempt identities or comparing them with the journal."""
    history = run.get("decision_history")
    if not isinstance(history, list):
        raise ValueError("Missing or invalid committed decision history")
    expected = []
    seen = set()
    for seq, entry in enumerate(history, 1):
        if not isinstance(entry, dict) or not (key := _optional_str(entry.get("decision_id"))) or key in seen:
            raise ValueError("Invalid committed decision")
        if entry.get("action") in _checkpoints.CARD_ACTIONS:
            _checkpoints.verified_card(run["run_id"], seq, entry["action"], entry)
        seen.add(key)
        plan = decision_events(entry)
        _check_decision_names(entry, [name for _, _, name, _ in plan])
        expected.extend(plan)
    return expected


def verify_decision_history(run: dict, events: Iterable[dict]) -> None:
    """Match every committed plan to the ordered journal, including non-final checkpoints."""
    expected = committed_decision_events(run)
    observed = []
    for event in events:
        if "decision_id" not in event and "event_slot" not in event and event.get("event") not in ("decision_recorded", REVIEW_RETRY_EVENT):
            continue
        if event.get("run_id") != run["run_id"]:
            raise ValueError("Foreign checkpoint event in the event log")
        slot = event.get("event_slot")
        if type(slot) is not int:
            raise ValueError("Raw checkpoint event has invalid non-integer event_slot")
        observed.append((event.get("decision_id"), slot, event.get("event"), event.get("details")))
    if canonical_json_bytes(observed) != canonical_json_bytes(expected):
        message = "Committed decision history contradicts the event log"
        seen = {key for key, *_ in expected}
        if missing := next((key for key, *_ in observed if isinstance(key, str) and key not in seen), None):
            message += f". Logged decision {missing!r} is absent from Autopilot run state"
        raise ValueError(message)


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


def _fallback_event_covers_leaf(details: dict[str, Any], path: str) -> bool:
    if details.get("node") == path:
        return True
    leaf_map = details.get("leaf_bindings")
    return (
        isinstance(leaf_map, dict)
        and path in leaf_map
        and _valid_leaf_bindings_map(leaf_map, details.get("reopened_leaves"))
    )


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
        _node, ev_round, decision_id = _validate_fallback_log_event(event, path)
        if not _fallback_event_covers_leaf(event["details"], path):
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


def _verify_fallback_events_in_log(run_dir: Path, run: dict, entry: dict, path: str | None = None) -> None:
    verify_decision_events(run_dir, run, entry)
    decision_id = entry["decision_id"]
    target = entry["node"] if path is None else path
    latest_log_id = _latest_fallback_event_decision_id(run_dir, run, target, target_round=entry["round"])
    if latest_log_id != decision_id:
        raise ValueError(
            f"Committed fallback decision {decision_id!r} for {target} was superseded by {latest_log_id!r} in the event log"
        )


def _normalize_fallback_from_decision(entry: dict[str, Any], path: str | None = None) -> dict[str, Any]:
    target = entry["node"] if path is None else path
    target_pair = _fallback_target_entry(entry, target)
    if target_pair is None:
        raise ValueError(f"Committed fallback decision lacks a valid binding for {target}")
    raw_binding, mode = target_pair
    binding = dict(raw_binding)
    reason = entry.get("fallback_reason")
    default_reason = entry["kind"] if entry.get("kind") in FALLBACK_DECISION_KINDS else QUOTA_DECISION_KIND
    return {
        "decision_id": str(entry["decision_id"]),
        "round": entry.get("round"),
        "binding": binding,
        "backend": str(binding["tool"]),
        "model": _optional_str(binding.get("model")),
        "mode": mode,
        "reason": str(reason) if isinstance(reason, str) and reason.strip() else default_reason,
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
    expected = _normalize_fallback_from_decision(latest, path)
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
    return (_normalize_fallback_from_decision(matched, path), matched) if matched is not None else None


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
    _verify_fallback_events_in_log(run_dir, run, entry, path)
    return normalized


def build_leaf_provenance_entry(
    run_dir: Path,
    run: dict[str, Any],
    path: str,
    effective: LeafIdentity,
    *,
    target_round: int | None = None,
) -> dict[str, Any]:
    """Build and fail-closed verify declared-vs-effective provenance for one leaf."""
    pin = read_admitted_leaf_bindings(run_dir, run).get(path)
    if not isinstance(pin, dict) or not isinstance(pin.get("binding"), dict):
        raise ValueError(f"Leaf {path} lacks its admitted backend binding")
    fallback = verified_leaf_fallback_decision(run, path, target_round=target_round, run_dir=run_dir)
    return _checked_provenance(path, pin, effective, fallback)


def replaced_review_provenance(
    run_dir: Path,
    run: dict[str, Any],
    path: str,
    effective: LeafIdentity,
    *,
    target_round: int,
) -> dict[str, Any]:
    """A later quota approval in this round cannot change an earlier reviewer's binding."""
    pin = read_admitted_leaf_bindings(run_dir, run).get(path)
    if not isinstance(pin, dict) or not isinstance(pin.get("binding"), dict):
        raise ValueError(f"Leaf {path} lacks its admitted backend binding")
    attempt = run["node_states"][path]["last_run_id"]
    events = list(_events._iter_events(run_dir))
    positions = [i for i, event in enumerate(events) if event["event"] == "leaf_dispatched"
                 and event["details"].get("agent_run_id") == attempt]
    if len(positions) != 1:
        raise ValueError(f"Missing or duplicate original review dispatch for {path}")
    dispatch = events[positions[0]]
    if (dispatch["run_id"], dispatch["details"]["node"], dispatch["details"]["round"]) != (run["run_id"], path, target_round):
        raise ValueError(f"Original review dispatch differs from the verified attempt for {path}")
    # Verify the complete decision prefix, including both events of every fallback.
    before = events[:positions[0]]
    history = run["decision_history"][:sum(e["event"] == "decision_recorded" for e in before)]
    verify_decision_history({**run, "decision_history": history}, before)
    latest = None
    for event in before:
        if event["event"] == FALLBACK_APPROVED_EVENT:
            _node, number, key = _validate_fallback_log_event(event, path)
            if number == target_round and _fallback_event_covers_leaf(event["details"], path):
                latest = key
    fallback = None
    if latest is not None:
        entry = next(item for item in history if item["decision_id"] == latest)
        if not _is_matching_fallback_decision(entry, path, target_round=target_round, decision_id=latest):
            raise ValueError(f"Invalid operator fallback before the original dispatch for {path}")
        fallback = _normalize_fallback_from_decision(entry, path)
    return _checked_provenance(path, pin, effective, fallback)


def _checked_provenance(
    path: str,
    pin: dict[str, Any],
    effective: LeafIdentity,
    fallback: dict[str, Any] | None,
) -> dict[str, Any]:
    declared = binding_identity(pin["binding"])
    declared_backend, declared_model, declared_effort = declared
    effective_backend, effective_model, effective_effort = effective
    if effective_backend is None:
        raise ValueError(f"Leaf {path} completed receipt is missing effective backend identity")
    substituted = effective != declared
    if fallback is not None and binding_identity(fallback["binding"]) != effective:
        raise ValueError(f"Leaf {path} executed with {effective!r}, which differs from authorized operator fallback "
                         f"{binding_identity(fallback['binding'])!r}")
    if substituted and fallback is None:
        raise ValueError(f"Leaf {path} executed with {effective!r} instead of declared {declared!r} "
                         "without an authorized operator fallback decision")
    return {
        "node": path,
        "declared_backend": declared_backend,
        "declared_model": declared_model,
        "requested_effort": pin["requested_effort"],
        "declared_effort": declared_effort,
        "effective_effort": effective_effort,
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
                (_optional_str(receipt.get("backend")), _optional_str(receipt.get("model")), receipt.get("effective_effort")),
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
    admitted_binding = pins[target_path]["binding"]
    if catalog.binding_effort(admitted_binding) == "persistent":
        if fallback_backend != "codex" or fallback_model not in (None, admitted_binding["model"]):
            raise ValueError("A persistent leaf cannot fall back to a different provider or model")
        candidate.update(model=admitted_binding["model"], reasoning_effort="persistent")
    candidate = agent_backends.effective_leaf_binding(candidate, codex_config, leaf_mode)
    if (fallback_backend == "codex" and leaf_mode == "workspace-task-mcp"
            and admitted_binding.get("tool") == "codex" and admitted_binding.get("sandbox") == "current-container"):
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
