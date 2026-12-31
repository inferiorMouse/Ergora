"""Shared constants, dataclasses, and clock helpers for the Autopilot engine."""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from ergora.identity import RUN_ID_RE as RUN_ID_RE
from ergora.improvement.template_forge_eval import HostComparison
from ergora.runtime.jobs import JobHandle
from ergora.storage.state import State

ResponseJSONMode = Literal["required", "review", "detect"]

MAX_RUN_STATE_BYTES = 2_097_152
MAX_CONTEXT_FILE_BYTES = 65_536
MAX_TOTAL_CONTEXT_BYTES = 262_144
MAX_EVIDENCE_FILE_BYTES = 4 * 1024 * 1024
MAX_EVIDENCE_FILES = 32
MAX_RESPONSE_EXCERPT_CHARS = 8_192
MAX_SUMMARY_CHARS = MAX_RESPONSE_EXCERPT_CHARS
DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 5.0
MAX_EVENT_LINE_BYTES = 262_144
MAX_EVENT_READ_LIMIT = 1_000
DEFAULT_EVENT_READ_LIMIT = 200

SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
TERMINAL_STATUSES = frozenset({"completed", "aborted", "stopped", "expired", "failed"})
NON_EDITABLE_STATUSES = TERMINAL_STATUSES | frozenset({"stopping", "needs_reconciliation", "waiting_external"})
SUPPORTED_INSTANCE_KINDS = frozenset({"agent", "workflow", "join", "tool"})
REQUEST_CHANGES_TOKENS = frozenset({
    "request-changes",
    "request_changes",
    "changes-requested",
    "changes_requested",
    "needs-changes",
    "needs_changes",
    "reject",
    "rejected",
    "revise",
    "fail",
    "failed",
    "deny",
    "denied",
    "block",
    "blocked",
})
APPROVE_TOKENS = frozenset({"approve", "approved", "pass", "passed", "accept", "accepted"})

CounterfactualProvider = Callable[[dict[str, Any]], HostComparison | None]
LeafRunner = Callable[[dict[str, Any]], dict[str, Any]]
ClockFn = Callable[[], float]
EventCallback = Callable[[dict[str, Any]], None]


class WaitObserver(Protocol):
    """Live monotonic enter/exit notifications for remote provider waits."""

    def enter_wait(self, token: str) -> float: ...

    def exit_wait(self, token: str) -> float: ...


class MeasurementProvider(Protocol):
    """Host-supplied collector. The writer never supplies a client, handle or receipt."""

    provider: str

    def submit(self, operation_key: str, contract: dict, configuration: bytes) -> JobHandle: ...

    def lookup(self, operation_key: str) -> JobHandle | None: ...

    def cancel(self, handle: JobHandle) -> dict | None:
        """Confirm terminal state and cleanup by original operation key and UID, or return None."""
        ...

    def collect(self, handle: JobHandle, *, stop_requested: Callable[[], bool]) -> dict | None:
        """Return the original UID and receipt, optionally with advisory host_summary_markdown, or None while pending."""
        ...


class AutopilotConflictError(ValueError):
    """The requested operation conflicts with the current Autopilot state."""


class AutopilotNotFoundError(ValueError):
    """The requested Autopilot resource does not exist."""


@dataclass(frozen=True)
class StartOptions:
    """Optional inline overrides when launching an Autopilot run."""

    goal: str | None = None
    mode: str | None = None
    human_gates: tuple[str, ...] = ()
    auto_accept: bool | None = None
    wall_seconds: int | None = None
    inactivity_timeout_seconds: int | None = None
    max_concurrency: int | None = None
    max_rounds: int | None = None
    checkpoint_ttl_seconds: int | None = None
    auto_advance: bool = True
    leaf_runner: LeafRunner | None = None
    clock: ClockFn | None = None
    on_event: EventCallback | None = None
    heartbeat_interval_seconds: float | None = None
    context_files: tuple[str, ...] = ()
    evidence_files: tuple[Path, ...] = ()
    with_design_council: bool = False
    council_research: dict[str, Any] | None = None
    council_disputes: tuple[dict[str, Any], ...] = ()
    council_round_one: Path | None = None
    council_neutral_lessons: bool = False
    trust_advisory_writer_egress: bool = False
    review_packet: Path | None = None
    preflight: Path | None = None
    prior_review: str | None = None
    review_tier: str | None = None
    triage_prepass: str | None = None
    re_review_mode: str | None = None
    swap_review_models: bool | None = None
    use_project_bindings: bool | None = None
    repo_view: str | None = None
    allowed_tools: tuple[str, ...] = ()
    owner_receipts: bool = False
    project_skills: bool | None = None
    leaf_skills: dict[str, str | list[str]] | None = None
    workspace_dir: Path | None = None
    acceptance_command: dict[str, Any] | None = None
    codex_config: str | None = None
    measurement_provider_loader: Callable[[dict], MeasurementProvider] | None = None
    measurement_provider: MeasurementProvider | None = None
    counterfactual_provider_loader: Callable[[dict], CounterfactualProvider] | None = None
    counterfactual_provider: CounterfactualProvider | None = None


@dataclass(frozen=True)
class DecisionOptions:
    """Options controlling human checkpoint decision recording and resumption."""

    note: str | None = None
    expected_decision_id: str | None = None
    expected_epoch: int | None = None
    auto_advance: bool = True
    leaf_runner: LeafRunner | None = None
    clock: ClockFn | None = None
    on_event: EventCallback | None = None
    heartbeat_interval_seconds: float | None = None
    require_pending: bool = False
    wall_seconds: int | None = None
    max_rounds: int | None = None
    to_round: int | None = None
    fallback_backend: str | None = None
    fallback_model: str | None = None
    slice_budget_waiver: str | None = None
    finding_adjudications: Sequence[dict[str, Any]] | None = None
    measurement_provider: MeasurementProvider | None = None
    counterfactual_provider: CounterfactualProvider | None = None


@dataclass(frozen=True)
class CheckpointOptions:
    """Timing and decision binding for runtime checkpoint edits."""

    when: str | None = None
    clock: ClockFn | None = None
    expected_decision_id: str | None = None


@dataclass(frozen=True)
class ExecContext:
    """Execution context threaded through Autopilot state transitions and dispatch."""

    state: State
    run_dir: Path
    leaf_runner: LeafRunner | None = None
    clock: ClockFn | None = None
    on_event: EventCallback | None = None
    heartbeat_interval_seconds: float | None = None
    workspace_snapshot: tuple[dict[str, Any], str | None] | None = None
    preverified_captures: dict[str, Any] | None = None
    advance_fd: int | None = None
    measurement_provider: MeasurementProvider | None = None
    counterfactual_provider: CounterfactualProvider | None = None


@dataclass(frozen=True)
class DispatchTicket:
    """Pre-dispatched leaf identity and runtime parameters."""

    leaf: dict[str, Any]
    agent_run_id: str
    input_dir: Path
    input_digest: str
    task_text: str
    timeout: int | None
    hard_timeout_seconds: float
    inactivity_timeout: int
    mode: str
    routing: dict[str, Any]
    round_num: int
    project: str
    run_id: str
    expected_revision: int | None = None
    leaf_cap_enforced: bool = False
    window_deadline: float | None = None
    hard_timeout_source: str = "budget.wall_seconds"
    inactivity_timeout_source: str = "budget.inactivity_timeout_seconds"
    external_artifacts: dict | None = None
    repo_view: dict | None = None
    grant_sha256: str | None = None
    max_timeout_seconds: int | None = None
    owner_manifest_digest: str | None = None
    leaf_skill_manifest_digest: str | None = None
    workspace_dir: Path | None = None
    workspace_identity: dict[str, Any] | None = None
    round_evidence_dir: Path | None = None
    round_evidence_identity: dict[str, Any] | None = None
    workspace_lock_fd: int | None = None
    workspace_baseline_head: str | None = None
    workspace_branch: str | None = None
    slice_policy: dict | None = None
    round_start_head: str | None = None
    require_repo_view: bool = False
    result_schema: dict | None = None
    response_json_mode: ResponseJSONMode | None = None
    trial_review: bool = False
    council_critic: bool = False
    evidence_report: bool = False
    public_audience: bool = False
    expected_trial_candidate: str | None = None
    expected_trial_comparator: str | None = None
    has_acceptance_checklist: bool = False
    acceptance_command: dict[str, Any] | None = None
    strip_commit_subjects: bool = False
    capture_reserve_seconds: float = 0.0
    measurement_enabled: bool = False
    campaign_time: dict[str, float] | None = None

    @property
    def timeout_sources(self) -> dict[str, str]:
        hard_reason = "leaf_timeout" if self.leaf_cap_enforced else "wall_timeout"
        sources = {hard_reason: self.hard_timeout_source}
        if "capability" not in self.leaf:
            sources["inactivity"] = self.inactivity_timeout_source
        return sources


@dataclass(frozen=True)
class RunVerificationPolicy:
    """Expected admission/policy contract when verifying an inspected agent run."""

    mode: str | None = None
    response_json_mode: ResponseJSONMode | None = None
    has_leaf_timeout_cap: bool = False
    mcp_identity: dict | None = None
    require_repo_view: bool = False
    trial_review: bool = False
    evidence_report: bool = False
    public_audience: bool = False
    expected_trial_candidate: str | None = None
    expected_trial_comparator: str | None = None
    has_acceptance_checklist: bool = False
    allow_external_wait: bool = False


@dataclass(frozen=True)
class LeafOutcome:
    """Normalized result of one executed or reconciled leaf attempt."""

    status: str
    summary: str
    verdict: str | None = None
    output_sha256: str | None = None
    response_excerpt: str | None = None
    review_response: str | None = None
    needs_reconciliation: bool = False
    error: str | None = None
    timeout_reason: str | None = None
    workspace_receipt: dict[str, Any] | None = None
    workspace_artifact: dict[str, Any] | None = None
    launched: bool = True
    elapsed_seconds: float | None = None
    failure_kind: str | None = None
    isolation_warning: dict[str, Any] | None = None
    failure_diagnostic: dict[str, Any] | None = None
    trial_fields: dict[str, Any] | None = None
    external_wait_handoff: dict[str, str] | None = None
    external_wait_resolved: dict[str, Any] | None = None
    external_wait_head: str | None = None
    external_wait_cancelled: bool = False
    external_wait_seconds: float = 0.0
    external_wait_intervals: tuple[tuple[float, float], ...] = ()


def _read_clock(clock: ClockFn) -> float:
    value = clock()
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("Autopilot clock callback must return a finite number")
    try:
        result = float(value)
    except OverflowError as error:
        raise ValueError("Autopilot clock callback must return a finite number") from error
    if not math.isfinite(result):
        raise ValueError("Autopilot clock callback must return a finite number")
    return result


def current_epoch(clock: ClockFn | None) -> float:
    return _read_clock(clock) if clock is not None else time.time()


def measure_tick(clock: ClockFn | None) -> float:
    return _read_clock(clock) if clock is not None else time.monotonic()


def format_epoch(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=UTC).isoformat().replace("+00:00", "Z")
