"""Pure host-frozen measurement role and cold final confirmation predicates.

This foundation module intentionally imports only the Python standard library.
It separates workflow routing (trial vs milestone) from host-derived evidentiary
roles (search_only | comparable | final) and decides cold confirmation eligibility
solely from caller-supplied verified facts.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Literal

MEASUREMENT_ROLES: frozenset[str] = frozenset({"search_only", "comparable", "final"})
MeasurementRole = Literal["search_only", "comparable", "final"]
ConfirmationStatus = Literal["eligible", "failed", "inconclusive"]

_INFRA_STATUSES = frozenset({"infra_failed", "timed_out", "incomplete"})
_FAILED_STATUSES = frozenset({"oom", "numerical_rejected"})


@dataclass(frozen=True)
class ConfirmationVerdict:
    """Typed pure decision for a cold final confirmation claim."""

    status: ConfirmationStatus
    reason: str
    reconciliation_required: bool
    cold_rerun_verified: bool


def _require_role(role: object, label: str = "measurement role") -> MeasurementRole:
    if not isinstance(role, str) or role not in MEASUREMENT_ROLES:
        raise ValueError(f"Invalid {label}: {role!r}")
    return role  # type: ignore[return-value]


def validate_measurement_roles(
    raw: object,
    configurations: Collection[str],
) -> dict[str, MeasurementRole]:
    """Validate an admitted configuration-to-role map against declared configurations."""
    if not isinstance(raw, Mapping):
        raise ValueError("measurement_contract.measurement_roles must be a mapping")
    allowed = set(configurations)
    validated: dict[str, MeasurementRole] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key or key != key.strip() or key not in allowed:
            raise ValueError(f"measurement_roles references unknown configuration_ref: {key!r}")
        validated[key] = _require_role(value, label=f"measurement role for {key!r}")
    return validated


def resolve_measurement_role(
    config_ref: str,
    role_map: Mapping[str, str] | None,
    *,
    default_role: str = "comparable",
) -> MeasurementRole:
    """Resolve the host-frozen evidentiary role for a configuration reference."""
    fallback = _require_role(default_role, label="default_role")
    if not isinstance(config_ref, str) or not config_ref or config_ref != config_ref.strip():
        raise ValueError(f"Invalid configuration_ref: {config_ref!r}")
    if role_map is None:
        return fallback
    if not isinstance(role_map, Mapping):
        raise ValueError("role_map must be a mapping or None")
    if config_ref not in role_map:
        return fallback
    return _require_role(role_map[config_ref], label=f"measurement role for {config_ref!r}")


def role_allows_purpose(role: str, purpose: str) -> bool:
    """Return True when a workflow routing purpose is compatible with the host role."""
    checked = _require_role(role)
    if purpose not in ("trial", "milestone"):
        return False
    if checked == "search_only":
        return purpose == "trial"
    if checked == "final":
        return purpose == "milestone"
    return True


def role_is_comparable(role: str) -> bool:
    """Return True when the role may inform comparable gains, anchors, and stagnation."""
    checked = _require_role(role)
    return checked in ("comparable", "final")


def role_is_final(role: str) -> bool:
    """Return True only for the host-frozen cold final confirmation role."""
    return _require_role(role) == "final"


def role_allows_milestone_reuse(
    role: str,
    *,
    requested_role: str | None = None,
    remeasurement_due: bool = False,
) -> bool:
    """Return True only when an existing shot may supply an ordinary matched milestone reuse."""
    if type(remeasurement_due) is not bool:
        raise ValueError("remeasurement_due must be a boolean")
    source = _require_role(role, label="source measurement role")
    target = _require_role(requested_role, label="requested measurement role") if requested_role is not None else "comparable"
    if remeasurement_due:
        return False
    return source == "comparable" and target == "comparable"


def evaluate_confirmation(
    *,
    role: str,
    status: str,
    quality_passed: bool | None,
    cleanup_confirmed: bool | None,
    profiled: bool | None,
    verified_gain: bool | None,
    reused_attempt: str | None = None,
    prior_op_ids: Collection[str] = (),
    op_id: str | None = None,
    selection_op_id: str | None = None,
    selection_role: str | None = None,
    selection_sequence: tuple[int, int] | None = None,
    final_sequence: tuple[int, int] | None = None,
    candidate_commit: str | None = None,
    expected_candidate: str | None = None,
    comparator_commit: str | None = None,
    expected_comparator: str | None = None,
    contract_sha256: str | None = None,
    expected_contract_sha256: str | None = None,
    policy_digest: str | None = None,
    expected_policy_digest: str | None = None,
    reconciliation_required: bool = False,
    require_gain: bool = True,
) -> ConfirmationVerdict:
    """Evaluate cold final qualification strictly from verified host facts."""
    if not isinstance(role, str) or role not in MEASUREMENT_ROLES:
        return ConfirmationVerdict(
            status="failed",
            reason="invalid_measurement_role",
            reconciliation_required=bool(reconciliation_required),
            cold_rerun_verified=False,
        )
    if reconciliation_required is True or cleanup_confirmed is not True:
        return ConfirmationVerdict(
            status="inconclusive",
            reason="cleanup_unconfirmed",
            reconciliation_required=True,
            cold_rerun_verified=False,
        )
    if role != "final":
        return ConfirmationVerdict(
            status="failed",
            reason=f"role_{role}_cannot_qualify_final",
            reconciliation_required=False,
            cold_rerun_verified=False,
        )
    if reused_attempt is not None:
        return ConfirmationVerdict(
            status="failed",
            reason="reused_attempt_disallowed_for_final",
            reconciliation_required=False,
            cold_rerun_verified=False,
        )
    if not isinstance(op_id, str) or not op_id.strip():
        return ConfirmationVerdict(
            status="inconclusive",
            reason="missing_operation_id",
            reconciliation_required=False,
            cold_rerun_verified=False,
        )
    if op_id in prior_op_ids:
        return ConfirmationVerdict(
            status="failed",
            reason="duplicate_operation_disallowed_for_final",
            reconciliation_required=False,
            cold_rerun_verified=False,
        )
    if not isinstance(selection_op_id, str) or not selection_op_id.strip():
        return ConfirmationVerdict(
            status="failed",
            reason="missing_prior_selection",
            reconciliation_required=False,
            cold_rerun_verified=False,
        )
    if selection_role != "comparable":
        return ConfirmationVerdict(
            status="failed",
            reason="invalid_selection_role",
            reconciliation_required=False,
            cold_rerun_verified=False,
        )
    if selection_op_id == op_id:
        return ConfirmationVerdict(
            status="failed",
            reason="single_shot_cannot_select_and_confirm",
            reconciliation_required=False,
            cold_rerun_verified=False,
        )
    if (
        selection_sequence is None
        or final_sequence is None
        or len(selection_sequence) != 2
        or len(final_sequence) != 2
        or not all(type(v) is int and v >= 1 for v in (*selection_sequence, *final_sequence))
        or not (selection_sequence < final_sequence)
    ):
        return ConfirmationVerdict(
            status="failed",
            reason="final_not_after_selection",
            reconciliation_required=False,
            cold_rerun_verified=False,
        )
    if expected_candidate is not None and candidate_commit != expected_candidate:
        return ConfirmationVerdict(
            status="failed",
            reason="candidate_selection_mismatch",
            reconciliation_required=False,
            cold_rerun_verified=False,
        )
    if expected_comparator is not None and comparator_commit != expected_comparator:
        return ConfirmationVerdict(
            status="failed",
            reason="comparator_mismatch",
            reconciliation_required=False,
            cold_rerun_verified=False,
        )
    if candidate_commit and comparator_commit and candidate_commit == comparator_commit:
        return ConfirmationVerdict(
            status="failed",
            reason="self_comparison_disallowed",
            reconciliation_required=False,
            cold_rerun_verified=False,
        )
    if expected_contract_sha256 is not None and contract_sha256 != expected_contract_sha256:
        return ConfirmationVerdict(
            status="failed",
            reason="contract_revision_mismatch",
            reconciliation_required=False,
            cold_rerun_verified=False,
        )
    if expected_policy_digest is not None and policy_digest != expected_policy_digest:
        return ConfirmationVerdict(
            status="failed",
            reason="comparison_policy_mismatch",
            reconciliation_required=False,
            cold_rerun_verified=False,
        )
    if status in _INFRA_STATUSES:
        return ConfirmationVerdict(
            status="inconclusive",
            reason=f"measurement_{status}",
            reconciliation_required=False,
            cold_rerun_verified=False,
        )
    if status in _FAILED_STATUSES:
        return ConfirmationVerdict(
            status="failed",
            reason=f"measurement_{status}",
            reconciliation_required=False,
            cold_rerun_verified=False,
        )
    if status != "measured":
        return ConfirmationVerdict(
            status="inconclusive",
            reason="unknown_measurement_status",
            reconciliation_required=False,
            cold_rerun_verified=False,
        )
    if profiled is not False:
        return ConfirmationVerdict(
            status="failed",
            reason="profiled_measurement_disallowed",
            reconciliation_required=False,
            cold_rerun_verified=False,
        )
    if quality_passed is not True:
        return ConfirmationVerdict(
            status="failed",
            reason="quality_oracle_failed",
            reconciliation_required=False,
            cold_rerun_verified=False,
        )
    if require_gain and verified_gain is not True:
        return ConfirmationVerdict(
            status="failed",
            reason="no_verified_gain",
            reconciliation_required=False,
            cold_rerun_verified=False,
        )
    return ConfirmationVerdict(
        status="eligible",
        reason="cold_final_verified",
        reconciliation_required=False,
        cold_rerun_verified=True,
    )
