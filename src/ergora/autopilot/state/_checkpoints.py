"""Checkpoint gates, deadlines, cursor selection and node release."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ergora.agents.tools import workflow_tools
from ergora.autopilot.policy import profiles
from ergora.autopilot.policy._types import ClockFn, DecisionOptions, EventCallback, current_epoch, format_epoch
from ergora.autopilot.state import _store
from ergora.autopilot.workspace.execution import rollback as ws_rollback
from ergora.review import ledger
from ergora.storage.assets import canonical_sha256
from ergora.storage.state import now

CARD_ACTIONS = {"continue_specialists": "triage_short_circuit",
                "amend_contract": "assumption_challenge", "reject_challenge": "assumption_challenge"}
DECISION_ACTIONS = ("approve", "revise", "extend", "rollback", "retry", "abort", *CARD_ACTIONS)


def decision_card(kind: str, **binding: Any) -> dict:
    """Expose only the specialized actions registered for this kind of pause."""
    actions = [action for action, owner in CARD_ACTIONS.items() if owner == kind]
    if not actions:
        raise ValueError(f"Unknown decision card kind {kind!r}")
    return {**binding, "kind": kind, "allowed_actions": actions}


def resolve_checkpoint_target(target: str, leaves: list[dict[str, Any]]) -> str:
    """Resolve a full leaf path, unique suffix (e.g. ``kernel/assess``), or ``final_accept``."""
    canonical = profiles.validate_checkpoint_target(target)
    if canonical == profiles.FINAL_ACCEPT_GATE:
        return canonical
    paths = [leaf["path"] for leaf in leaves]
    if canonical in paths:
        return canonical
    exact_short = [leaf["path"] for leaf in leaves if leaf["short_path"] == canonical]
    if len(exact_short) == 1:
        return exact_short[0]
    suffix_matches = [path for path in paths if path.endswith("/" + canonical)]
    if len(suffix_matches) == 1:
        return suffix_matches[0]
    if len(suffix_matches) > 1:
        raise ValueError(f"Ambiguous checkpoint target {target!r}; matches: {', '.join(suffix_matches)}")
    valid = ", ".join([*(leaf["short_path"] for leaf in leaves), profiles.FINAL_ACCEPT_GATE])
    raise ValueError(f"Unknown checkpoint target {target!r}; valid targets: {valid}")


def resolve_checkpoint_map(
    raw_checkpoints: dict[str, dict[str, str]],
    leaves: list[dict[str, Any]],
) -> dict[str, dict[str, str]]:
    resolved: dict[str, dict[str, str]] = {}
    origins: dict[str, str] = {}
    for target, spec in raw_checkpoints.items():
        canonical = resolve_checkpoint_target(target, leaves)
        normalized = dict(spec)
        if canonical in resolved and resolved[canonical] != normalized:
            raise ValueError(
                f"Conflicting checkpoint policies for {canonical!r} from {origins[canonical]!r} and {target!r}"
            )
        resolved[canonical] = normalized
        origins[canonical] = target
    return resolved


def gate_for_leaf(run: dict[str, Any], leaf_path: str) -> dict[str, str]:
    specific = run["checkpoints"].get(leaf_path)
    if specific is not None:
        return specific
    return {"mode": run["config"]["default_gate"], "when": "before"}


def pause_boundary(run: dict) -> tuple[str, str]:
    """Select under the state lock. Never drop a gate on the other side of the leaf."""
    for leaf in run["leaves"]:
        path = leaf["path"]
        node = run["node_states"][path]
        if node["status"] == "completed":
            if needs_after_checkpoint(run, path):
                return path, gate_for_leaf(run, path)["when"]
            continue
        when = "before" if node["status"] == "pending" and node["before_approved_round"] < run["round"] else "after"
        gate = gate_for_leaf(run, path)
        if gate["mode"] == "human" and gate["when"] != when:
            when = "both"
        return path, when
    return profiles.FINAL_ACCEPT_GATE, "after"


def external_action(run: dict, leaf: dict) -> bool:
    binding = run.get("admission", {}).get("tool_bindings", {}).get(leaf["path"])
    if not binding or workflow_tools.is_read_only_analyzer(binding["capability"]):
        return False
    permissions = leaf["permissions"]
    return bool(permissions["write"] or permissions["network"] or binding["intent"].get("shared_export"))


def action_digest(record: dict) -> str:
    return canonical_sha256({key: value for key, value in record.items() if key != "operation_id"})


def require_action_approval(run: dict, leaf: dict, record: dict) -> None:
    if external_action(run, leaf) and not any(
        entry["node"] == leaf["path"] and entry["round"] == run["round"] and entry["action"] == "approve"
        and entry.get("action_sha256") == action_digest(record) for entry in reversed(run["decision_history"])
    ):
        raise ValueError(f"{leaf['path']}: external action differs from the approved request")


def handoff_approval(run: dict, handoff: dict) -> dict | None:
    """Reuse an explicit inspection only for the same frozen dossier and writer policy."""
    for sequence, entry in enumerate(run["decision_history"], 1):
        issuance = entry.get("issuance", 0)
        if (entry.get("action") == "approve" and entry.get("writer_handoff") == handoff
                and entry.get("phase") == "before" and entry.get("node") == handoff["writer"]
                and type(issuance) is int and issuance >= 0
                and entry.get("decision_id") == _decision_id(
                    run["run_id"], sequence, entry["round"], handoff["writer"], "before", handoff,
                    issuance=issuance)):
            return entry
    return None


def pending_writer_handoff(run: dict, path: str) -> dict | None:
    handoff = run.get("admission", {}).get("writer_handoff")
    if (handoff and handoff["writer"] == path and handoff["requires_inspection"]
            and handoff_approval(run, handoff) is None):
        return handoff
    return None


def needs_before_checkpoint(run: dict[str, Any], leaf: dict[str, Any], nstate: dict[str, Any]) -> bool:
    if pending_writer_handoff(run, leaf["path"]):
        return True
    gate = gate_for_leaf(run, leaf["path"])
    return (
        gate["mode"] == "human"
        and gate["when"] in ("before", "both")
        and int(nstate.get("before_approved_round", 0)) < int(run["round"])
    )


def needs_after_checkpoint(run: dict[str, Any], path: str) -> bool:
    nstate = run["node_states"][path]
    if nstate["status"] != "completed" or not nstate.get("last_run_id"):
        return False
    gate = gate_for_leaf(run, path)
    if gate["mode"] != "human" or gate["when"] not in ("after", "both"):
        return False
    completed_round = int(nstate.get("completed_round") or run["round"])
    # A consumed result can be sealed before the operator adds a gate for the next round.
    edit = next((item for item in reversed(run["checkpoint_changes"]) if item["node"] == path), None)
    if edit and edit["round"] >= completed_round and edit["applies_to"] == "next_round" and edit["updated"] == gate:
        return False
    return nstate.get("after_approved_round") != completed_round or not any(
        entry["node"] == path and completed_round <= entry["round"] <= run["round"]
        and entry["phase"] == "after" and entry["action"] == "approve" and entry.get("agent_run_id") == nstate["last_run_id"]
        for entry in reversed(run["decision_history"])
    )


def _matches_archived_revision(run, archive, following):
    """The checkpoint following the reopen must match the decision that started the next round."""
    waiting = {}
    for start in following:
        if start["event"] == "checkpoint_waiting":
            waiting = start["details"]
        elif start["event"] == "round_started":
            break
    else:
        return False
    decision = next((d for d in run["decision_history"] if d["decision_id"] == start.get("decision_id")), None)
    number = archive["round"]
    if (not decision or waiting.get("kind") != "node_checkpoint" or decision["round"] != number
            or any(waiting.get(key) != decision[key] for key in ("decision_id", "node", "short_node", "round", "phase"))
            or start["details"]["round"] != number + 1):
        return False
    target, short = decision["node"], decision["short_node"]
    if not any(leaf["path"] == target and leaf["short_path"] == short for leaf in run["leaves"]):
        return False
    status = archive["node_states"][target]["status"]
    plan = [item["event"] for item in decision["planned_events"]]
    source = start["details"].get("source")
    if decision["action"] == "rollback":
        if plan != ["run_rolled_back", "round_started", "decision_recorded"] or source != "operator-rollback":
            return False
        rollback = decision["planned_events"][0]["details"]
        record = {**rollback, "decision_id": decision["decision_id"], "recorded_at": decision["recorded_at"]}
        return ((decision["phase"], status) in {("before", "pending"), ("after", "completed")}
                and rollback["from_round"] == number and rollback["new_round"] == number + 1
                and rollback["to_round"] == decision["to_round"] and record in run.get("rollback_history", ()))
    return (decision["action"] == "revise" and decision["phase"] == "after" and status == "completed"
            and plan == ["round_started", "decision_recorded"] and archive.get("revised_node") == short
            and source == f"operator-revise:{short}")


def archived_pending_reopen(run: dict, path: str, number: int, reopen: dict, events: list[dict]) -> bool:
    """Bind the last reopen to a pending archive and the checkpoint that ended its round."""
    if type(number) is not int or not 1 <= number < run["round"] or number > len(run["round_history"]):
        return False
    archive = run["round_history"][number - 1]
    node = archive["node_states"].get(path, {})
    if archive["round"] != number or not archive.get("partial") or node.get("status") != "pending" or node["last_run_id"] is not None:
        return False
    # A quota, budget or transport retry preserves the original review context.
    following = iter(events)
    previous = None
    for event in following:
        details = event["details"]
        if details.get("round") == number:
            if event["event"] == "failed_leaves_retried" and path in details["retried_leaves"]:
                previous = None
            elif event["event"] == "review_contract_retried":
                previous = details["previous_attempts"].get(path)
        if details is reopen:
            break
    context = node.get("retry_context")
    if previous and (not isinstance(context, dict) or context.get("failure_kind") != "review_contract_gap"
                     or context.get("round") != number or context.get("previous_run_id") != previous):
        return False
    return _matches_archived_revision(run, archive, following)


def sync_cursor(run: dict[str, Any]) -> int:
    """Rebuild the completed and after-approved prefix independently of the saved cursor."""
    leaves = run["leaves"]
    cursor = 0
    while cursor < len(leaves):
        path = leaves[cursor]["path"]
        if run["node_states"][path]["status"] != "completed" or needs_after_checkpoint(run, path):
            break
        cursor += 1
    run["cursor"] = cursor
    return cursor


def checkpoint_expiry(run: dict[str, Any], clock: ClockFn | None) -> tuple[float | None, str | None]:
    ttl = run["config"]["budget"].get("checkpoint_ttl_seconds")
    if ttl is None:
        return None, None
    deadline = current_epoch(clock) + float(ttl)
    return deadline, format_epoch(deadline)


def decision_issuance(run: dict[str, Any]) -> int:
    """Return monotonic issuance counter so same-round re-armed pauses never reuse a decision_id."""
    changes = run.get("checkpoint_changes")
    return len(changes) if isinstance(changes, list) else 0


def _decision_id(
    run_id: str,
    seq: int,
    number: int,
    node: str,
    phase: str,
    card: dict | None,
    *,
    issuance: int = 0,
) -> str:
    seed: dict[str, Any] = {"run_id": run_id, "seq": seq, "round": number, "node": node, "phase": phase}
    if card is not None:
        seed["decision_card"] = card
    if issuance > 0:
        seed["issuance"] = issuance
    return canonical_sha256(seed)[:16]


def new_decision_id(
    run: dict[str, Any],
    node: str,
    phase: str,
    *,
    card: dict | None = None,
    issuance: int | None = None,
) -> str:
    effective_issuance = decision_issuance(run) if issuance is None else issuance
    return _decision_id(
        run["run_id"],
        len(run["decision_history"]) + 1,
        run["round"],
        node,
        phase,
        card,
        issuance=effective_issuance,
    )


def verified_card(run_id: str, seq: int, action: str, decision: dict) -> dict:
    """Use the same authorization and original decision identity at commit and replay."""
    card = decision.get("decision_card")
    issuance = decision.get("issuance", 0)
    if (not isinstance(card, dict) or card.get("kind") != CARD_ACTIONS[action]
            or not isinstance(card.get("allowed_actions"), list) or action not in card["allowed_actions"]
            or not {"round", "node", "phase"} <= decision.keys()
            or type(issuance) is not int or issuance < 0
            or decision.get("decision_id") != _decision_id(
                run_id, seq, decision["round"], decision["node"], decision["phase"], card, issuance=issuance)):
        raise ValueError(f"Action {action!r} requires the original decision card")
    return card


class InvalidCheckpointExpiry(ValueError):
    """A saved expiry exists but cannot be interpreted as a deadline."""


def require_checkpoint_clock(run: dict, clock: ClockFn | None) -> None:
    if "owner_clock" in run and clock is not None:
        raise ValueError("Owner-backed Autopilot decisions require the authoritative clock")


def checkpoint_is_due(run: dict, clock: ClockFn | None) -> bool:
    require_checkpoint_clock(run, clock)
    pending = run.get("pending_decision")
    deadline = pending.get("expires_at_epoch") if isinstance(pending, dict) else None
    if deadline is None:
        return False
    if type(deadline) is not int and (type(deadline) is not float or not math.isfinite(deadline)):
        raise InvalidCheckpointExpiry("Saved Autopilot checkpoint expires_at_epoch must be a finite number or null")
    return current_epoch(clock) > deadline


def expire_if_past_deadline(
    run_dir: Path,
    run: dict[str, Any],
    clock: ClockFn | None,
    *,
    on_event: EventCallback | None = None,
) -> dict[str, Any] | None:
    return expire_checkpoint(run_dir, run, on_event=on_event) if checkpoint_is_due(run, clock) else None


def expire_checkpoint(run_dir: Path, run: dict[str, Any], *, on_event: EventCallback | None = None) -> dict[str, Any]:
    """Settle an overdue decision with its verified round history."""
    pending = run["pending_decision"]
    run["status"] = "expired"
    run["stop_reason"] = f"Checkpoint {pending['short_node']} ({pending['phase']}) expired at {pending['expires_at']}"
    run["pending_decision"] = None
    run["finished_at"] = now()
    details = {key: pending[key] for key in ("decision_id", "node", "short_node")}
    persisted = _store.save_run_state(run_dir, run, changes=[("run_expired", details)], on_event=on_event)
    ws_rollback.clear_rollback_intent(run_dir, str(pending["decision_id"]))
    return persisted


def _normalize_fallback_request(
    action: str,
    fallback_backend: str | None,
    fallback_model: str | None,
) -> tuple[str | None, str | None]:
    if action != "retry" and (fallback_backend is not None or fallback_model is not None):
        raise ValueError("fallback_backend and fallback_model overrides are only supported with action='retry'")
    if fallback_backend is None:
        if fallback_model is not None:
            raise ValueError("--fallback-model requires --fallback-backend")
        return None, None
    if not isinstance(fallback_backend, str) or not fallback_backend.strip() or "\x00" in fallback_backend:
        raise ValueError("fallback_backend must be a non-empty backend name")
    norm_backend = fallback_backend.strip()
    if len(norm_backend) > 64:
        raise ValueError("fallback_backend exceeds 64 characters")
    if fallback_model is None:
        return norm_backend, None
    if not isinstance(fallback_model, str) or not fallback_model.strip() or any(ch in fallback_model for ch in ("\r", "\n", "\x00")):
        raise ValueError("fallback_model must be a non-empty single-line model identifier")
    norm_model = fallback_model.strip()
    if len(norm_model) > 256:
        raise ValueError("fallback_model exceeds 256 characters")
    return norm_backend, norm_model


def _normalize_extend_overrides(
    action: str, wall_seconds: int | None, max_rounds: int | None,
) -> tuple[int | None, int | None]:
    if action != "extend" and (wall_seconds is not None or max_rounds is not None):
        raise ValueError("wall_seconds and max_rounds overrides are only supported with action='extend'")
    if action != "extend":
        return None, None
    if wall_seconds is None and max_rounds is None:
        raise ValueError("Action 'extend' requires at least one of --wall-seconds or --max-rounds")
    norm_wall = (
        profiles._require_int_range(wall_seconds, "budget.wall_seconds", 10, profiles.MAX_WALL_SECONDS)
        if wall_seconds is not None
        else None
    )
    norm_rounds = (
        profiles._require_int_range(max_rounds, "budget.max_rounds", 1, profiles.MAX_ROUNDS)
        if max_rounds is not None
        else None
    )
    return norm_wall, norm_rounds


def _normalize_rollback_target(
    action: str, to_round: int | None, blockers: Sequence[str] | None,
) -> int | None:
    if action != "rollback":
        if to_round is not None:
            raise ValueError("to_round is only supported with action='rollback'")
        return None
    if type(to_round) is not int or to_round < 1:
        raise ValueError("Action 'rollback' requires --to-round as an integer >= 1")
    if blockers:
        raise ValueError("carryover_blockers is not supported with action='rollback'")
    return to_round


@dataclass(frozen=True)
class DecisionRequest:
    action: str
    note: str | None
    carryover_blockers: tuple[str, ...]
    wall_seconds: int | None = None
    max_rounds: int | None = None
    to_round: int | None = None
    fallback_backend: str | None = None
    fallback_model: str | None = None
    slice_budget_waiver: str | None = None
    finding_adjudications: tuple[dict, ...] = ()

    @classmethod
    def from_options(
        cls,
        action: str,
        options: DecisionOptions,
        blockers: Sequence[str] | None = None,
    ) -> DecisionRequest:
        if action not in DECISION_ACTIONS:
            raise ValueError(f"Decision action must be one of {', '.join(DECISION_ACTIONS)}")
        norm_wall, norm_rounds = _normalize_extend_overrides(action, options.wall_seconds, options.max_rounds)
        norm_to_round = _normalize_rollback_target(action, options.to_round, blockers)
        norm_backend, norm_model = _normalize_fallback_request(
            action, options.fallback_backend, options.fallback_model,
        )
        cleaned = (options.note.strip() or None) if isinstance(options.note, str) else None
        if cleaned and len(cleaned) > 16_384:
            raise ValueError("Decision note exceeds 16384 characters")
        ids = tuple(sorted({item.strip() for item in blockers or () if isinstance(item, str) and item.strip()}))
        if len(ids) > profiles.MAX_CARRYOVER_BLOCKERS or any(len(item) > 256 for item in ids):
            raise ValueError("Decision carryover blocker IDs exceed their count or length limit")
        waiver = options.slice_budget_waiver
        if waiver is not None:
            if action != "approve" or not isinstance(waiver, str) or not waiver.strip() or len(waiver) > 4096:
                raise ValueError("--waive-slice-budget requires approve and a nonempty reason up to 4096 characters")
            waiver = waiver.strip()
        adjudications = ()
        if options.finding_adjudications is not None:
            if action != "approve":
                raise ValueError("Finding adjudications require action='approve'")
            adjudications = ledger.adjudication_selectors(options.finding_adjudications)
            decision_id = options.expected_decision_id
            if any("finding_ids" in item for item in adjudications) and not (isinstance(decision_id, str) and decision_id.strip()):
                raise ValueError("Grouped adjudications require an explicit decision_id (--decision-id)")
        return cls(action, cleaned, ids, norm_wall, norm_rounds, norm_to_round, norm_backend, norm_model, waiver, adjudications)

    def bind_adjudications(self, rounds: list[dict], prior: Sequence[dict]) -> DecisionRequest:
        """Expand explicit selections only after verifying the original ledger under the run lock."""
        expanded = []
        for item in self.finding_adjudications:
            if "finding_id" in item:
                expanded.append(item)
            else:
                terms = {key: value for key, value in item.items() if key not in ("finding_ids", "cluster_id")}
                expanded.extend({"finding_id": fid, **terms} for fid in item["finding_ids"])
        rows = ledger.validate_adjudications(rounds, prior, expanded)
        return replace(self, finding_adjudications=tuple(rows))

    def require_match(self, entry: dict) -> None:
        conflict = f"Conflicting request for committed decision_id {entry['decision_id']!r}"
        if entry["action"] == "revise" and "carryover_blockers" not in entry:
            raise ValueError(f"{conflict}. The original revision has no recorded carryover selection")
        if (
            self.action,
            self.note,
            list(self.carryover_blockers),
            self.wall_seconds,
            self.max_rounds,
            self.to_round,
            self.fallback_backend,
            self.fallback_model,
            self.slice_budget_waiver,
            list(self.finding_adjudications) or None,
        ) != (
            entry["action"],
            entry.get("note"),
            entry.get("carryover_blockers"),
            entry.get("wall_seconds"),
            entry.get("max_rounds"),
            entry.get("to_round"),
            entry.get("fallback_backend"),
            entry.get("fallback_model"),
            entry.get("slice_budget_waiver"),
            entry.get("finding_adjudications"),
        ):
            raise ValueError(conflict)
