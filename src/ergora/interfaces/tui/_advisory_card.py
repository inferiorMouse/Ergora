"""Phase 1 advisory preparation cards over engine.project_session_next (zero persistent policy)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ergora.storage.assets import canonical_sha256
from ergora.storage.state import now

MAX_COMPARISON_RECORDS = 100
_UNCERTAIN_STATUSES = frozenset({"stopping", "needs_reconciliation"})
_EXECUTABLE_CARD_ACTIONS = frozenset({"advance", "approve", "abort", "retry"})


@dataclass(frozen=True)
class AdvisoryCard:
    """Operator-facing preparation card built strictly from fenced session projection."""

    project: str
    run_id: str
    status: str
    phase: str
    fencing_epoch: int
    latest_seq: int
    decision_id: str | None
    gate_kind: str | None
    node: str | None
    expires_at: str | None
    overdue: bool
    original_operation: dict[str, Any] | None
    remaining_grants: dict[str, Any]
    permitted_actions: tuple[str, ...]
    input_required_actions: dict[str, dict[str, Any]]
    review_warnings: tuple[str, ...]
    proposed_action: str
    proposal_reason: str
    dispatch_suppressed: bool
    suppression_reason: str | None
    evidence_digest: str | None
    card_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "project": self.project,
            "run_id": self.run_id,
            "status": self.status,
            "phase": self.phase,
            "fencing_epoch": self.fencing_epoch,
            "latest_seq": self.latest_seq,
            "decision_id": self.decision_id,
            "gate_kind": self.gate_kind,
            "node": self.node,
            "expires_at": self.expires_at,
            "overdue": self.overdue,
            "original_operation": self.original_operation,
            "remaining_grants": self.remaining_grants,
            "permitted_actions": list(self.permitted_actions),
            "input_required_actions": self.input_required_actions,
            "review_warnings": list(self.review_warnings),
            "proposed_action": self.proposed_action,
            "proposal_reason": self.proposal_reason,
            "dispatch_suppressed": self.dispatch_suppressed,
            "suppression_reason": self.suppression_reason,
            "evidence_digest": self.evidence_digest,
            "card_digest": self.card_digest,
        }


def _select_proposal(
    *,
    status: str,
    stop_requested: bool,
    overdue: bool,
    unknown_ops: int,
    pending_gate: dict[str, Any] | None,
    permitted_actions: tuple[str, ...],
    input_required: dict[str, dict[str, Any]],
    input_required_valid: bool,
    review_warnings: tuple[str, ...],
) -> tuple[str, str, bool, str | None]:
    if stop_requested or status in _UNCERTAIN_STATUSES:
        return (
            "inspect",
            "STOP or reconciliation state active; observe original operation first.",
            True,
            "STOP requested or reconciliation required",
        )
    if unknown_ops > 0:
        return (
            "inspect",
            f"{unknown_ops} external operation(s) have unknown status; reconcile original intent first.",
            True,
            "Unknown external operation state",
        )
    if not input_required_valid:
        return (
            "inspect",
            "Projection lacks valid input_required_actions metadata; inspect run state manually.",
            True,
            "Missing or malformed input_required_actions metadata",
        )
    if overdue:
        if "advance" in permitted_actions and "advance" not in input_required:
            return (
                "advance",
                "Pending checkpoint is overdue; confirm advance to settle expiry cleanly.",
                False,
                None,
            )
        return (
            "inspect",
            "Pending checkpoint is overdue and requires inspection or host collector before settling.",
            True,
            "Overdue checkpoint cannot be dispatched without required inputs",
        )
    if isinstance(pending_gate, dict):
        if review_warnings:
            return (
                "inspect",
                "Review warnings present; inspect receipts and choose explicit decision manually.",
                True,
                "Review warnings require explicit human judgment",
            )
        if "approve" in permitted_actions:
            if "approve" in input_required:
                flags = ", ".join(input_required["approve"].get("required_flags") or ())
                return (
                    "approve",
                    f"Approval is incomplete until required input is supplied ({flags}).",
                    True,
                    f"Missing required input for approve: {flags}",
                )
            return (
                "approve",
                f"Pending {pending_gate.get('kind') or 'checkpoint'} is ready for explicit human confirmation.",
                False,
                None,
            )
        return (
            "inspect",
            "Pending gate requires explicit operator selection from permitted actions.",
            True,
            "No single unconditional action available",
        )
    if status == "running" and "advance" in permitted_actions and "advance_with_provider" not in input_required:
        return ("advance", "Run is runnable within existing grants; confirm once to advance.", False, None)
    return ("inspect", "No dispatchable action; inspect run state.", True, f"Run status is {status}")


def _valid_input_required_spec(spec: Any) -> bool:
    if not isinstance(spec, dict):
        return False
    flags = spec.get("required_flags")
    return flags is None or (
        isinstance(flags, list | tuple) and all(isinstance(f, str) for f in flags)
    )


def build_advisory_card(projection: dict[str, Any] | None) -> AdvisoryCard | None:
    """Build a Phase 1 advisory preparation card strictly from engine.project_session_next."""
    if not isinstance(projection, dict) or not projection.get("run_id"):
        return None
    raw_fence = projection.get("fence")
    fence: dict[str, Any] = raw_fence if isinstance(raw_fence, dict) else {}
    raw_gate = projection.get("pending_gate")
    pending_gate: dict[str, Any] | None = raw_gate if isinstance(raw_gate, dict) else None
    raw_permitted = [str(a) for a in (projection.get("permitted_actions") or ()) if isinstance(a, str)]
    if pending_gate is not None:
        gate_opts = {str(o) for o in (pending_gate.get("options") or ()) if isinstance(o, str)}
        # Intersect live gate options with permitted_actions; keep inspect/stop if permitted.
        permitted = tuple(
            a for a in raw_permitted if a in gate_opts or a in ("inspect", "stop")
        )
    else:
        permitted = tuple(raw_permitted)

    input_req_raw = projection.get("input_required_actions")
    input_req_valid = (
        isinstance(input_req_raw, dict)
        and all(isinstance(k, str) and _valid_input_required_spec(v) for k, v in input_req_raw.items())
    )
    input_required: dict[str, dict[str, Any]] = (
        {str(k): dict(v) for k, v in input_req_raw.items()}
        if isinstance(input_req_raw, dict) and input_req_valid
        else {}
    )
    review_warnings = tuple(
        str(w) for w in (pending_gate.get("review_warnings") or ()) if isinstance(w, str)
    ) if pending_gate is not None else ()

    stop_requested = bool(fence.get("stop_requested"))
    overdue = bool(pending_gate.get("overdue")) if pending_gate is not None else bool(fence.get("checkpoint_overdue"))
    raw_ext_ops = projection.get("external_operations_summary")
    ext_ops: dict[str, Any] = raw_ext_ops if isinstance(raw_ext_ops, dict) else {}
    unknown_ops = int(ext_ops.get("unknown_count") or 0)
    status = str(projection.get("status") or "unknown")
    phase = str(projection.get("phase") or status)

    proposed_action, proposal_reason, suppressed, suppression_reason = _select_proposal(
        status=status,
        stop_requested=stop_requested,
        overdue=overdue,
        unknown_ops=unknown_ops,
        pending_gate=pending_gate,
        permitted_actions=permitted,
        input_required=input_required,
        input_required_valid=input_req_valid,
        review_warnings=review_warnings,
    )

    decision_id = str(pending_gate["decision_id"]) if pending_gate is not None and isinstance(pending_gate.get("decision_id"), str) else None
    gate_kind = str(pending_gate["kind"]) if pending_gate is not None and isinstance(pending_gate.get("kind"), str) else None
    node = str(pending_gate.get("short_node") or pending_gate.get("node")) if pending_gate is not None and (pending_gate.get("short_node") or pending_gate.get("node")) else None
    expires_at = str(pending_gate["expires_at"]) if pending_gate is not None and isinstance(pending_gate.get("expires_at"), str) else None
    raw_op = projection.get("original_operation")
    original_op = dict(raw_op) if isinstance(raw_op, dict) else None
    raw_grants = projection.get("remaining_grants")
    grants = dict(raw_grants) if isinstance(raw_grants, dict) else {}
    evidence_digest = (
        str(pending_gate["action_sha256"])
        if pending_gate is not None and isinstance(pending_gate.get("action_sha256"), str)
        else (str(fence["manifest_digest"]) if isinstance(fence.get("manifest_digest"), str) else None)
    )

    digest_basis = {
        "project": str(projection.get("project") or ""),
        "run_id": str(projection["run_id"]),
        "status": status,
        "phase": phase,
        "fencing_epoch": int(fence.get("fencing_epoch") or 0),
        "decision_id": decision_id,
        "gate_kind": gate_kind,
        "node": node,
        "expires_at": expires_at,
        "overdue": overdue,
        "permitted_actions": list(permitted),
        "input_required_keys": sorted(input_required.keys()),
        "input_required_valid": input_req_valid,
        "review_warnings": list(review_warnings),
        "proposed_action": proposed_action,
        "dispatch_suppressed": suppressed,
        "evidence_digest": evidence_digest,
    }
    card_digest = canonical_sha256(digest_basis)
    return AdvisoryCard(
        project=str(projection.get("project") or ""),
        run_id=str(projection["run_id"]),
        status=status,
        phase=phase,
        fencing_epoch=int(fence.get("fencing_epoch") or 0),
        latest_seq=int(fence.get("latest_seq") or 0),
        decision_id=decision_id,
        gate_kind=gate_kind,
        node=node,
        expires_at=expires_at,
        overdue=overdue,
        original_operation=original_op,
        remaining_grants=grants,
        permitted_actions=permitted,
        input_required_actions=input_required,
        review_warnings=review_warnings,
        proposed_action=proposed_action,
        proposal_reason=proposal_reason,
        dispatch_suppressed=suppressed,
        suppression_reason=suppression_reason,
        evidence_digest=evidence_digest,
        card_digest=card_digest,
    )


def format_advisory_card(card: AdvisoryCard) -> str:
    """Format one concise operator-facing Phase 1 advisory preparation card."""
    lines = [
        f"Advisory Preparation Card [{card.card_digest[:12]}] — advisory only (no standing grant)",
        f"  Project / Run : {card.project or '(none)'} / {card.run_id} (status={card.status}, phase={card.phase}, fence={card.fencing_epoch})",
    ]
    if card.decision_id:
        overdue = " [OVERDUE]" if card.overdue else ""
        exp = f" expires={card.expires_at}" if card.expires_at else ""
        lines.append(
            f"  Pending Gate  : {card.gate_kind or 'checkpoint'} on {card.node or 'gate'} "
            f"decision_id={card.decision_id}{exp}{overdue}"
        )
    if card.original_operation:
        op_id = (
            card.original_operation.get("op_id")
            or card.original_operation.get("agent_run_id")
            or card.original_operation.get("decision_id")
            or card.original_operation.get("node")
        )
        lines.append(f"  Original Op   : {card.original_operation.get('kind')} ({op_id})")
    grant_parts = []
    if card.remaining_grants.get("wall_seconds_remaining") is not None:
        grant_parts.append(
            f"wall={card.remaining_grants['wall_seconds_remaining']}s/{card.remaining_grants.get('wall_seconds_total')}s"
        )
    if card.remaining_grants.get("rounds_remaining") is not None:
        grant_parts.append(f"rounds_left={card.remaining_grants['rounds_remaining']}")
    if card.remaining_grants.get("shots_remaining") is not None:
        grant_parts.append(f"shots={card.remaining_grants['shots_remaining']}/{card.remaining_grants.get('shots_limit')}")
    if grant_parts:
        lines.append(f"  Grants        : {' | '.join(grant_parts)}")
    lines.append(f"  Permitted     : {', '.join(card.permitted_actions) or '(none)'}")
    if card.input_required_actions:
        parts = []
        for name, spec in sorted(card.input_required_actions.items()):
            raw_flags = spec.get("required_flags")
            flags = [str(f) for f in raw_flags] if isinstance(raw_flags, list | tuple) else []
            parts.append(f"{name} (incomplete: {' '.join(flags)})")
        lines.append(f"  Needs Input   : {', '.join(parts)}")
    if card.review_warnings:
        lines.append(f"  Warnings      : {'; '.join(card.review_warnings)}")
    lines.append(f"  Proposed      : {card.proposed_action} — {card.proposal_reason}")
    if card.dispatch_suppressed:
        lines.append(f"  Dispatch      : SUPPRESSED ({card.suppression_reason})")
        lines.append("  Choices       : /autopilot status (inspect) | /card decline | /stop run [reason]")
    elif card.proposed_action in _EXECUTABLE_CARD_ACTIONS:
        lines.append("  Choices       : /card confirm [note] (confirm once) | /card decline | /autopilot status | /stop run [reason]")
    else:
        lines.append("  Choices       : /autopilot status (inspect) | /card decline | /stop run [reason]")
    return "\n".join(lines)


class AdvisoryComparisonLog:
    """Bounded session-only record comparing advisory proposals against human choices."""

    def __init__(self, *, max_entries: int = MAX_COMPARISON_RECORDS) -> None:
        self._max_entries = max(1, max_entries)
        self._records: list[dict[str, Any]] = []
        self._last_shown_digest: str | None = None

    @property
    def records(self) -> list[dict[str, Any]]:
        return list(self._records)

    def mark_shown(self, card: AdvisoryCard) -> bool:
        """Return True if this card is new/changed since last shown, False if unchanged duplicate."""
        if self._last_shown_digest == card.card_digest:
            return False
        self._last_shown_digest = card.card_digest
        return True

    def record_choice(
        self,
        card: AdvisoryCard,
        human_choice: str,
        *,
        note: str | None = None,
    ) -> dict[str, Any]:
        entry = {
            "timestamp": now(),
            "run_id": card.run_id,
            "decision_id": card.decision_id,
            "proposal": card.proposed_action,
            "evidence_digest": card.evidence_digest,
            "human_choice": human_choice,
            "matched": human_choice == card.proposed_action,
            **({"note": note} if note else {}),
        }
        self._records.append(entry)
        if len(self._records) > self._max_entries:
            self._records = self._records[-self._max_entries :]
        return entry

    def format_history(self) -> str:
        if not self._records:
            return "No advisory card comparisons recorded in this session yet."
        matched = sum(1 for item in self._records if item["matched"])
        lines = [f"Session-only advisory comparisons ({len(self._records)} total, {matched} matched):"]
        for item in self._records[-20:]:
            verdict = "MATCH" if item["matched"] else "DIFF"
            dec = item.get("decision_id") or "no-gate"
            lines.append(
                f"  - [{verdict}] run={item['run_id']} decision={dec} "
                f"proposal={item['proposal']} human={item['human_choice']}"
            )
        return "\n".join(lines)
