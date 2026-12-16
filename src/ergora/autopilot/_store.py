"""SQLite run transactions, fencing, stop controls and run directory allocation."""

from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock, RLock
from types import MethodType
from typing import Any
from weakref import WeakKeyDictionary, WeakMethod, WeakValueDictionary, ref

from ergora.autopilot import (
    _agent_receipts,
    _events,
    _evidence,
    _owner_receipts,
    _projections,
    _records,
    _rounds,
    profiles,
)
from ergora.autopilot._types import (
    MAX_RESPONSE_EXCERPT_CHARS,
    MAX_RUN_STATE_BYTES,
    MAX_SUMMARY_CHARS,
    RUN_ID_RE,
    SAFE_SLUG_RE,
    TERMINAL_STATUSES,
    AutopilotConflictError,
    AutopilotNotFoundError,
    DispatchTicket,
    ExecContext,
    LeafOutcome,
    LeafRunner,
)
from ergora.definitions import workflows as workflow_definitions
from ergora.development.review import findings, ledger
from ergora.storage.assets import canonical_json_bytes, canonical_sha256, check_document_tree
from ergora.storage.state import State, file_lock, is_transient_sqlite_error, now, owner_epoch

_COORDINATORS: WeakValueDictionary[Path, RLock] = WeakValueDictionary()
_COORDINATOR_LOCK = Lock()
_STOP_WRITE_LOCK = Lock()
_STOP_WRITE_SEQ = 0
_STOP_POLL_INTERVAL_SECONDS = 0.5
_MAX_CONSECUTIVE_STOP_POLL_ERRORS = 3


@dataclass(frozen=True)
class _RunnerReceipt:
    origin: Callable[[], LeafRunner | None]
    attempt: str
    input_digest: str
    round: int
    outcome: LeafOutcome
_runner_outcomes: WeakKeyDictionary[State, dict[tuple[str, str], _RunnerReceipt]] = WeakKeyDictionary()
_runner_lock = Lock()


def _runner_reference(runner: LeafRunner) -> Callable[[], LeafRunner | None]:
    try:
        return WeakMethod(runner) if isinstance(runner, MethodType) else ref(runner)
    except TypeError:
        # Some callable objects with slots do not support weak references.
        return lambda: runner


def _same_runner(original: LeafRunner | None, current: LeafRunner) -> bool:
    if isinstance(original, MethodType) and isinstance(current, MethodType):
        return original.__self__ is current.__self__ and original.__func__ is current.__func__
    return original is current


def remember_runner_outcome(ctx: ExecContext, ticket: DispatchTicket, outcome: LeafOutcome) -> None:
    if ctx.leaf_runner is None:
        raise RuntimeError("Recording a runner outcome requires a leaf_runner callable")
    receipt = _RunnerReceipt(_runner_reference(ctx.leaf_runner), ticket.agent_run_id, ticket.input_digest, ticket.round_num, outcome)
    with _runner_lock:
        _runner_outcomes.setdefault(ctx.state, {})[ticket.run_id, ticket.leaf["path"]] = receipt


def live_runner_outcome(ctx: ExecContext, run: dict, path: str) -> LeafOutcome | None:
    if ctx.leaf_runner is None or "owner_clock" in run:
        return None
    node = run["node_states"][path]
    with _runner_lock:
        entry = _runner_outcomes.get(ctx.state, {}).get((run["run_id"], path))
    if entry is None or node.get("used_custom_runner") is not True or not _same_runner(entry.origin(), ctx.leaf_runner):
        return None
    if ((entry.attempt, entry.input_digest, entry.round) != (node.get("last_run_id"), node.get("last_input_digest"), node.get("completed_round"))
            or (entry.outcome.output_sha256, entry.outcome.verdict) != (node.get("output_sha256"), node.get("verdict"))):
        return None
    return entry.outcome


def validate_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError(f"Invalid Autopilot run ID: {run_id!r}")
    return run_id


def runs_dir(state: State, *, create: bool = False) -> Path:
    root = profiles.autopilot_root(state, create=create)
    return profiles.ensure_safe_dir(root / "runs", create=create, label="Autopilot runs")


def run_dir(state: State, run_id: str, *, create: bool = False) -> Path:
    safe_id = validate_run_id(run_id)
    base = runs_dir(state, create=create)
    target = base / safe_id
    if target.parent != base:
        raise ValueError("Invalid Autopilot run path")
    return profiles.ensure_safe_dir(target, create=create, label="Autopilot run")


@contextmanager
def state_lock(directory: Path):
    """Serialize sibling callbacks locally. Workspace effects also need cross-process exclusion."""
    with _COORDINATOR_LOCK:
        lock = _COORDINATORS.setdefault(directory, RLock())
    with lock, _records.workspace_effects(directory):
        yield


def advance_lock(directory: Path):
    return file_lock(directory.parent.parent / f"{directory.name}.advance.lock", blocking=False)


def driver_is_active(directory: Path) -> bool:
    try:
        with advance_lock(directory):
            return False
    except BlockingIOError:
        return True


def _stop_request(directory: Path) -> dict | None:
    row = _records.database(directory).read_query(
        lambda db: db.execute("SELECT document FROM autopilot_events WHERE run_id=? AND event='stop_requested' "
                              "ORDER BY seq DESC LIMIT 1", (directory.name,)).fetchone()
    )
    return json.loads(row[0])["details"] if row else None


def stop_flag_present(directory: Path) -> bool:
    return _stop_request(directory) is not None


class ThrottledPoll:
    """Throttled monotonic stop/liveness poll that permanently latches True once check() triggers.

    In-process STOPs bypass the time throttle via `_STOP_WRITE_SEQ`; `.fresh()` forces an
    unthrottled check at final submission fences.
    """

    def __init__(
        self,
        check: Callable[[], bool],
        *,
        immediate: Callable[[], bool] | None = None,
        interval: float = _STOP_POLL_INTERVAL_SECONDS,
    ) -> None:
        self._check = check
        self._immediate = immediate
        self._interval = interval
        self._lock = Lock()
        self._last_check: float | None = None
        self._last_seq = -1
        self._stopped = False
        self._transient_errors = 0

    def __call__(self) -> bool:
        if self._immediate is not None and self._immediate():
            return True
        with self._lock:
            if self._stopped:
                return True
            with _STOP_WRITE_LOCK:
                seq = _STOP_WRITE_SEQ
            now_t = time.monotonic()
            if self._last_check is not None and seq == self._last_seq and (now_t - self._last_check) < self._interval:
                return False
            try:
                present = self._check()
            except sqlite3.OperationalError as error:
                if not is_transient_sqlite_error(error, allow_locked=True):
                    raise
                self._transient_errors += 1
                if self._transient_errors > _MAX_CONSECUTIVE_STOP_POLL_ERRORS:
                    raise
                self._last_check = now_t
                self._last_seq = seq
                return False
            self._transient_errors = 0
            self._last_check = now_t
            self._last_seq = seq
            self._stopped = present
            return present

    def fresh(self) -> bool:
        """Perform an unthrottled live check without reusing a cached negative observation."""
        if self._immediate is not None and self._immediate():
            return True
        with self._lock:
            if self._stopped:
                return True
            with _STOP_WRITE_LOCK:
                seq = _STOP_WRITE_SEQ
            now_t = time.monotonic()
            present = self._check()
            self._transient_errors = 0
            self._last_check = now_t
            self._last_seq = seq
            self._stopped = present
            return present


def make_throttled_poll(
    check: Callable[[], bool],
    *,
    immediate: Callable[[], bool] | None = None,
    interval: float = _STOP_POLL_INTERVAL_SECONDS,
) -> ThrottledPoll:
    """Create a monotonic throttled poll that latches True and supports `.fresh()` at submit fences."""
    return ThrottledPoll(check, immediate=immediate, interval=interval)


def make_stop_poll(
    directory: Path,
    stop_requested: Callable[[], bool] | None = None,
    *,
    interval: float = _STOP_POLL_INTERVAL_SECONDS,
) -> ThrottledPoll:
    """Throttle DB stop-flag polling while keeping in-process writes and callbacks immediate."""
    return make_throttled_poll(lambda: stop_flag_present(directory), immediate=stop_requested, interval=interval)


def write_stop_flag(directory: Path, run_id: str, reason: str) -> dict[str, Any]:
    global _STOP_WRITE_SEQ
    record = {"schema_version": 1, "run_id": run_id, "requested_at": now(), "reason": reason}
    with _records.database(directory, write=True).transaction() as db:
        row = db.execute("SELECT status, json_extract(document,'$.round') FROM autopilot_runs WHERE run_id=?",
                         (run_id,)).fetchone()
        if row is None or row[0] in TERMINAL_STATUSES:
            raise AutopilotConflictError(f"Cannot stop inactive Autopilot run {run_id}")
        _events.insert(db, run_id, "stop_requested", {**record, "round": row[1]})
    with _STOP_WRITE_LOCK:
        _STOP_WRITE_SEQ += 1
    return record


def read_stop_reason(directory: Path, run: dict[str, Any]) -> str | None:
    request = run.get("stop_request") or _stop_request(directory)
    return (request.get("reason") or "stopped by operator") if request else None


def _attempt_wall_ms(run: dict, directory: Path, timings: dict) -> int | None:
    counts = {path: node["attempts"] - int(node.get("status") == "dispatched")
              for path, node in run.get("node_states", {}).items() if "attempts" in node}
    observed = Counter(path for path, _ in timings)
    if any(observed[path] < count for path, count in counts.items()):
        # Same-round retries and cancelled sibling resets overwrite node projections.
        try:
            history = _events.settled_leaf_times(directory)
        except (OSError, ValueError):
            return None
        for key, ms in history.items():
            path, _ = key
            if path in counts and key not in timings:
                timings[key] = ms
                observed[path] += 1
    if any(observed[path] != count for path, count in counts.items()) or None in timings.values():
        return None
    return sum(timings.values())


def resource_summary(run: dict[str, Any], directory: Path) -> dict[str, int | None]:
    """Count original attempts once, including completions retained across partial revisions."""
    attempts, timings = {}, {}
    for snapshot in (*run.get("round_history", ()), run):
        for path, node in snapshot.get("node_states", {}).items():
            status = node.get("status")
            if (
                (status in ("completed", "failed", "cancelled") or (status == "waiting_external" and node.get("external_wait")))
                and (node.get("last_run_id") or status == "completed")
            ):
                attempt = node.get("last_run_id") or node.get("attempts") or node.get("completed_round")
                seconds = node.get("elapsed_seconds")
                timings[path, attempt] = round(seconds * 1000) if seconds is not None else None
                if status == "completed":
                    attempts[path, attempt] = node
    completed = attempts.values()
    # Archived or reconciled attempts may lack a measurement. Preserve that distinction from zero.
    elapsed = [round(node["elapsed_seconds"] * 1000) for node in completed if node.get("elapsed_seconds") is not None]
    sizes = [node["prompt_bytes"] for node in completed if node.get("prompt_bytes") is not None]
    return {"total_leaf_wall_ms": sum(elapsed) if len(elapsed) == len(completed) else None,
            "attempt_total_leaf_wall_ms": _attempt_wall_ms(run, directory, timings),
            "total_prompt_bytes": sum(sizes) if len(sizes) == len(completed) else None,
            "completed_leaves": len(completed), "round_index": run.get("round")}


@dataclass(frozen=True)
class _SaveRunOptions:
    opening: tuple[dict, dict] | None = None
    changes: tuple[tuple[str, dict], ...] = ()
    on_event: Any = None
    decision_events: Iterable[tuple[str, int, str, dict]] = ()
    write_db: Callable[[sqlite3.Connection], Any] | None = None


def _encode_run_state(projection: dict, label: str, *, reserve: int = 0) -> bytes:
    encoded = canonical_json_bytes(projection)
    if len(encoded) + reserve > MAX_RUN_STATE_BYTES:
        raise ValueError(f"{label} exceeds {MAX_RUN_STATE_BYTES} byte limit")
    return encoded


def _project_review_attempt(directory: Path, run: dict, leaf: dict, review: dict) -> dict:
    """Model one successful native reservation and completion without allocating inputs."""
    path, number = leaf["path"], run["round"]
    budget = run["config"]["budget"]
    policy = run["admission"]["resolved_timeouts"][path]
    cap = policy.get("leaf_timeout_seconds")
    capped = bool(cap and cap["value"] < budget["wall_seconds"])
    source = cap["source"] if capped else "budget.wall_seconds"
    sources = {"inactivity": policy["inactivity_timeout_seconds"]["source"],
               "leaf_timeout" if capped else "wall_timeout": source}
    digest = "0" * 64
    node = {
        **run["node_states"][path], "status": "completed", "attempts": 1, "completed_round": number,
        "last_input_dir": str(directory / "inputs" / f"s0001-r{number:02d}-00000000-{leaf['short_path']}"),
        "last_input_digest": digest, "last_task_sha256": digest, "last_run_id": review["run_id"],
        "output_sha256": review["result_sha256"], "verdict": review["verdict"], "elapsed_seconds": 0.0,
        "summary": "x", "response_excerpt": "x", "prompt_bytes": 0, "used_custom_runner": False,
        "dispatch_budget": {key: budget[key] for key in ("wall_seconds", "max_rounds", "defaulted_fields")},
        "timeout_sources": sources,
    }
    if _agent_receipts.requires_mcp_receipt(run, leaf):
        node["grant_sha256"] = digest
    if "owner_clock" in run:
        attempt = {
            "node": path, "short_node": leaf["short_path"], "role": leaf["role"], "round": number,
            "agent_run_id": review["run_id"], "input_digest": digest, "input_dir": node["last_input_dir"],
            "task_sha256": digest, "owner_clock": run["owner_clock"], "dispatched_at": run["updated_at"],
            "remaining_seconds": 0.0, "window_deadline": 0.0, "booked_monotonic": 0.0, "charged_seconds": 0.0,
            "hard_timeout_seconds": 0.0, "has_leaf_timeout_cap": capped,
            **{key: node[key] for key in ("prompt_bytes", "used_custom_runner", "timeout_sources", "grant_sha256") if key in node},
        }
        # Serial dispatch maximizes receipts: prepare, reserve, complete and close each window.
        progress = {"change": "progress", "round": number, "original": {}}
        reservation = {"change": "reservation", "round": number, "original": {"attempts": [attempt]}}
        run["owner_history"].extend([progress, reservation, progress, progress])
    else:
        node["timeout_grant"] = {
            "round": number, "booked_monotonic": 0.0, "booked_epoch": 0.0, "deadline": 0.0,
            "deadline_epoch": 0.0, "has_leaf_timeout_cap": capped, "source": source,
        }
    return node


def _project_final_checkpoint(run: dict) -> None:
    gate = profiles.FINAL_ACCEPT_GATE
    if run["checkpoints"].get(gate, {}).get("mode", "human") != "human":
        run.update(status="completed", pending_decision=None, finished_at=run["updated_at"])
        return
    budget = run["config"]["budget"]
    options = ["approve", "abort"]
    if run["round"] < budget["max_rounds"]:
        options.insert(1, "revise")
    elif "owner_clock" not in run and budget["max_rounds"] < profiles.MAX_ROUNDS:
        options.insert(1, "extend")
    ttl = budget.get("checkpoint_ttl_seconds")
    run["status"] = "awaiting_acceptance"
    run["pending_decision"] = {
        "decision_id": "0" * 16, "kind": "final_acceptance", "node": gate, "short_node": gate,
        "phase": "after", "round": run["round"], "role": "operator", "options": options,
        "all_reviews_approved": True, "summary": "All workflow nodes completed; ready for final human acceptance.",
        "expires_at": run["updated_at"] if ttl else None, "expires_at_epoch": 0.0 if ttl else None,
    }


def _check_settled_review_budget(directory: Path, projection: dict) -> tuple[dict, int] | None:
    """Check the first successful follow-up settlement, including the native dispatch receipts."""
    context = projection.get("initial_context", {})
    if not context.get("prior_review") or projection.get("acceptance_report"):
        return None
    leaves = [leaf for leaf in projection["leaves"] if leaf["role"] == "reviewer"]
    history = ledger.minimum_followup_ledger(context, [leaf["path"] for leaf in leaves])
    projected = {**projection, "node_states": dict(projection["node_states"]), "cursor": len(leaves),
                 "input_seq": len(leaves), "execution_elapsed_seconds": 0.0}
    if "owner_clock" in projected:
        projected["owner_history"] = list(projection["owner_history"])
    results, verdicts, provenance = [], [], []
    attempts = {}
    for leaf, review in zip(leaves, history["rounds"][-1]["reviews"], strict=True):
        node = _project_review_attempt(directory, projected, leaf, review)
        projected["node_states"][leaf["path"]] = node
        if _projections.effective_run_projection(projected, leaf).mode == _projections.PROJECTION_REVIEWER_FACTUAL:
            attempts[review["run_id"]] = "0" * 64
        row = {
            "node": leaf["path"], "short_node": leaf["short_path"], "role": leaf["role"], "status": "completed",
            "agent_run_id": review["run_id"], "input_digest": node["last_input_digest"], "output_sha256": node["output_sha256"],
            "summary": node["summary"], "verdict": node["verdict"],
        }
        results.append(row)
        verdicts.append(findings.review_row(row, leaf))
        provenance.append({k: v for k, v in review["provenance"].items() if k != "rotation_achieved"})
    if attempts:
        projected.update(dispatched_factual_tails_by_attempt=attempts, dispatched_host_checks_by_attempt=attempts,
                         host_check_snapshots={canonical_sha256([]): []})
    if "owner_clock" in projected:
        projected["owner_history"].append({"change": "progress", "round": projected["round"], "original": {}})
    projected["resource_meter"] = resource_summary(projected, directory)
    _project_final_checkpoint(projected)
    budget = projection["config"]["budget"]
    projected["acceptance_report"] = {
        **{key: projection[key] for key in ("run_id", "project", "workflow", "round", "manifest_digest")},
        "schema_version": 1, "goal": context["goal"], "max_rounds": budget["max_rounds"],
        "execution_elapsed_seconds": 0.0, "budget_wall_seconds": budget["wall_seconds"],
        "all_reviews_approved": True, "leaf_results": results, "review_verdicts": verdicts,
        "review_provenance": provenance, "review_ledger": history,
    }
    # Allow for JSON escaping in a full ASCII excerpt and the summary in both the node and report.
    # New findings and arbitrary response text still require the actual save-time checks.
    reserve = len(leaves) * (2 * MAX_RESPONSE_EXCERPT_CHARS + 2 * MAX_SUMMARY_CHARS)
    label = "Projected settled Autopilot run state"
    encoded = _encode_run_state(projected, label, reserve=reserve)
    decoded = json.loads(encoded)
    check_document_tree(decoded, label)
    return decoded, len(encoded) + reserve


def _persist_run_state(directory: Path, run: dict[str, Any], options: _SaveRunOptions) -> dict[str, Any]:
    """Prepare frozen artifacts before taking the writer, then compare and advance the original epoch."""
    state = _records.database(directory, write=True)
    epoch = run.get("fencing_epoch")
    valid_epoch = epoch is None if options.opening else type(epoch) is int and epoch > 0
    if directory.name != run["run_id"] or not valid_epoch:
        raise AutopilotConflictError("Invalid Autopilot run identity or fencing epoch")
    body = {**run, "resource_meter": resource_summary(run, directory), "updated_at": now()}
    projection = dict(_evidence.compact(_rounds.compact_round_history(directory, body)))
    projection.pop("fencing_epoch", None)
    _records.run_round(projection)
    encoded = _encode_run_state(projection, "Autopilot run state")
    if ("owner_clock" in run) != _owner_receipts.requires_owner_receipts(directory):
        raise ValueError("Owner-backed Autopilot state requires its original owner receipts")
    if "owner_clock" in run:
        projection["owner_history"] = _owner_receipts.extend(directory, projection, epoch)
        encoded = canonical_json_bytes(projection)
    if options.opening:
        _check_settled_review_budget(directory, projection)
    # The reader bounds the whole JSON tree, including separately budgeted owner receipts.
    check_document_tree(json.loads(encoded), "Autopilot run state")
    params = (run["status"], json.dumps(owner_epoch()), encoded.decode(), body["updated_at"], run["run_id"], run["project"])
    frozen = tuple(canonical_json_bytes(item).decode() for item in options.opening) if options.opening else ()
    events = []
    with state.transaction() as db:
        _records.check_stop(db, run, options.changes)
        if options.opening:
            inserted = db.execute(
                "INSERT INTO autopilot_runs(status,owner_epoch,document,updated_at,run_id,project,admission_bindings,timeout_policy) "
                "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(run_id) DO NOTHING",
                (*params, *frozen),
            )
            if not inserted.rowcount:
                raise AutopilotConflictError("Autopilot run already exists")
            events = _opening_events(db, run)
        elif not db.execute(
            "UPDATE autopilot_runs SET status=?, owner_epoch=?, document=?, updated_at=?, fencing_epoch=fencing_epoch+1 "
            "WHERE run_id=? AND project=? AND fencing_epoch=?", (*params, epoch),
        ).rowcount:
            raise _records.StaleEpochError()
        if options.write_db is not None:
            options.write_db(db)
        events.extend(_events.insert(db, directory.name, kind, details) for kind, details in options.changes)
        for decision_id, slot, kind, details in options.decision_events:
            events.append(_events.insert(db, directory.name, kind, details, decision_id=decision_id, event_slot=slot))
    run["fencing_epoch"] = body["fencing_epoch"] = (epoch or 0) + 1
    _events.notify(options.on_event, *events)
    return body


def open_run_state(directory: Path, run: dict, *, opening: tuple[dict, dict], on_event=None) -> dict:
    """Freeze admission and the first two journal entries with the initial projection."""
    return _persist_run_state(directory, run, _SaveRunOptions(opening=opening, on_event=on_event))


def save_run_state(directory: Path, run: dict[str, Any], *, changes: Iterable[tuple[str, dict]] = (),
                   decision_events: Iterable[tuple[str, int, str, dict]] = (), on_event=None) -> dict[str, Any]:
    """Commit state and ordered events at the same fencing epoch, then notify listeners."""
    options = _SaveRunOptions(changes=tuple(changes), on_event=on_event, decision_events=decision_events)
    return _persist_run_state(directory, run, options)


def save_run_state_with_tx(directory: Path, run: dict[str, Any], write_db: Callable[[sqlite3.Connection], Any], *,
                           changes: Iterable[tuple[str, dict]] = (), on_event=None) -> dict[str, Any]:
    """Persist run state, domain SQLite writes, and events in one fenced transaction."""
    return _persist_run_state(directory, run, _SaveRunOptions(changes=tuple(changes), on_event=on_event, write_db=write_db))


def _opening_events(db, run):
    config, admission = run["config"], run["admission"]
    configured = config["budget"]["max_concurrency"]
    effective = admission.get("effective_max_concurrency", configured)
    details = {"project": run["project"], "workflow": run["workflow"], "manifest_digest": run["manifest_digest"],
               "mode": config["mode"], "max_concurrency": effective,
               "configured_max_concurrency": configured, "effective_max_concurrency": effective,
               "diagnostics": admission["diagnostics"]}
    if "acceptance_command_record_sha256" in admission:
        details["acceptance_command_record_sha256"] = admission["acceptance_command_record_sha256"]
    return [_events.insert(db, run["run_id"], "run_started", details),
            _events.insert(db, run["run_id"], "round_started",
                           {"round": 1, "max_rounds": config["budget"]["max_rounds"], "source": "initial"})]


def delete_run(state: State, run_id: str, fencing_epoch: int) -> None:
    """Remove a settled run and its dependent rows only at the observed epoch."""
    directory, run = load_run_projection(state, run_id)
    if type(fencing_epoch) is not int or run["fencing_epoch"] != fencing_epoch:
        raise _records.StaleEpochError()
    if run["status"] not in TERMINAL_STATUSES or active_in_flight_list(run):
        raise AutopilotConflictError("Cannot delete an active Autopilot run")
    with advance_lock(directory):
        with state.transaction() as db:
            if not db.execute("DELETE FROM autopilot_runs WHERE run_id=? AND fencing_epoch=?", (run_id, fencing_epoch)).rowcount:
                raise _records.StaleEpochError()
        if directory.exists():
            with TemporaryDirectory(dir=directory.parent) as cleanup:
                directory.rename(Path(cleanup) / "retired")


def load_run_projection(state: State, run_id: str) -> tuple[Path, dict[str, Any]]:
    """STOP can fence active work even with a damaged archive."""
    directory = run_dir(state, run_id)
    return directory, _checked_projection(directory, _records.projection(state, run_id))


def _checked_projection(directory: Path, record: dict) -> dict:
    owner = "owner_clock" in record
    if owner != _owner_receipts.requires_owner_receipts(directory) or owner != ("owner_history" in record):
        raise ValueError(f"Autopilot run {directory.name} requires its original owner receipts")
    if owner:
        _owner_receipts.history(record)
        record.pop("owner_history")
    return record


def load_run_state(state: State, run_id: str) -> tuple[Path, dict[str, Any]]:
    directory, record = load_run_projection(state, run_id)
    return directory, _expand_projection(directory, record)


def load_handoff_source(state: State, run_id: str) -> tuple[Path, dict, list[dict] | None]:
    """Read run and owner history at one SQLite epoch. Keep history out of exported fields."""
    directory = run_dir(state, run_id)
    record = _records.projection(state, run_id)
    history = record.get("owner_history")
    run = _expand_projection(directory, _checked_projection(directory, record))
    return directory, run, history


def _expand_projection(directory: Path, record: dict) -> dict:
    workflow_definitions.require_render_policy(record.get("render_policy"))
    _projections.require_projection_policy(record)
    if type(record.get("dependency_graph_version")) is not int or record["dependency_graph_version"] != 2:
        raise ValueError("Unsupported Autopilot dependency graph")
    return _evidence.expand(directory, _rounds.resolve_round_history(directory, record))


def list_runs(state: State, project: str | None) -> Iterable[dict]:
    """Pin the ordered run IDs and load each current projection on demand."""
    run_ids = state.read_query(lambda db: [row[0] for row in db.execute(
        "SELECT run_id FROM autopilot_runs "
        "WHERE ? IS NULL OR project=? ORDER BY updated_at DESC, run_id DESC", (project, project),
    )])
    for run_id in run_ids:
        try:
            directory = run_dir(state, run_id)
            yield _expand_projection(directory, _checked_projection(directory, _records.projection(state, run_id)))
        except (AutopilotNotFoundError, OSError, ValueError):
            continue


def allocate_input_dir(directory: Path, run: dict[str, Any], leaf: dict[str, Any]) -> Path:
    inputs_root = profiles.ensure_safe_dir(directory / "inputs", create=True, label="Autopilot leaf inputs")
    slug = (SAFE_SLUG_RE.sub("_", leaf["short_path"]).strip("_") or "leaf")[:32]
    leaf_tag = canonical_sha256(leaf["path"])[:8]
    seq = int(run.get("input_seq", 0)) + 1
    while True:
        candidate = inputs_root / f"s{seq:04d}-r{run['round']:02d}-{leaf_tag}-{slug}"
        if not candidate.exists() and not candidate.is_symlink():
            run["input_seq"] = seq
            return candidate
        seq += 1


def active_in_flight_list(run: dict[str, Any]) -> list[dict[str, Any]]:
    leaves = run.get("in_flight_leaves")
    if isinstance(leaves, list) and leaves:
        return [dict(item) for item in leaves if isinstance(item, dict)]
    single = run.get("in_flight")
    if isinstance(single, dict):
        return [dict(single)]
    return []


def set_in_flight_leaves(run: dict[str, Any], entries: list[dict[str, Any]]) -> None:
    clean = [dict(item) for item in entries]
    run["in_flight_leaves"] = clean
    run["in_flight"] = clean[0] if clean else None
