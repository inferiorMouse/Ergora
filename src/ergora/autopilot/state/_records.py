"""Address a run's database from its frozen artifact directory."""

import sqlite3
from collections.abc import Callable
from contextlib import contextmanager, suppress
from functools import wraps
from pathlib import Path
from threading import local
from typing import Any, ParamSpec, TypeVar

from ergora.autopilot.policy._types import RUN_ID_RE, AutopilotConflictError, AutopilotNotFoundError
from ergora.storage.assets import canonical_sha256, parse_json
from ergora.storage.state import State, file_lock

_workspace_guards = local()
_P = ParamSpec("_P")
_T = TypeVar("_T")


class StaleEpochError(AutopilotConflictError):
    def __init__(self):
        super().__init__("Stale Autopilot fencing epoch")


def retry_stale_epoch(operation: Callable[_P, _T]) -> Callable[_P, _T]:
    """Retry only a fenced write that reloads its inputs and has no external effects."""
    @wraps(operation)
    def retry(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        for _ in range(2):
            with suppress(StaleEpochError):
                return operation(*args, **kwargs)
        return operation(*args, **kwargs)

    return retry


def check_stop(db: sqlite3.Connection, run: dict, changes: tuple) -> None:
    """Check the previous decision history while holding the same writer as the update."""
    stopped = db.execute(
        "SELECT json_array_length(document, '$.decision_history') FROM autopilot_runs WHERE run_id=? "
        "AND EXISTS (SELECT 1 FROM autopilot_events WHERE run_id=? AND event='stop_requested')",
        (run["run_id"], run["run_id"]),
    ).fetchone()
    if stopped is None:
        return
    if len(run.get("decision_history", ())) > (stopped[0] or 0):
        raise AutopilotConflictError("Pending decision blocked by STOP")
    if run["status"] == "completed" or any(kind == "leaf_dispatched" for kind, _ in changes):
        raise AutopilotConflictError("Autopilot dispatch or completion blocked by STOP")


def database(directory: Path, *, write: bool = False) -> State:
    if directory.parent.parts[-2:] != ("autopilot", "runs") or not RUN_ID_RE.fullmatch(directory.name):
        raise ValueError("Invalid Autopilot run directory")
    return State(directory.parents[2], read_only=not write, existing_only=True)


def admission_tx(db: sqlite3.Connection, run_id: str, *, timeout: bool = False) -> dict | None:
    column = "timeout_policy" if timeout else "admission_bindings"
    row = db.execute(f"SELECT {column} FROM autopilot_runs WHERE run_id=?", (run_id,)).fetchone()
    if not row or not row[0]:
        return None
    try:
        parsed = parse_json(row[0], f"Autopilot {column} {run_id}", finite=True, bounded=True)
    except (ValueError, RecursionError) as error:
        raise ValueError(f"Corrupted Autopilot {column} for {run_id}: {error}") from error
    if not isinstance(parsed, dict):
        raise ValueError(f"Corrupted Autopilot {column} for {run_id}: expected mapping")
    return parsed


def admission(directory: Path, *, timeout: bool = False) -> dict | None:
    return database(directory).read_query(lambda db: admission_tx(db, directory.name, timeout=timeout))


def projection(state: State, run_id: str, *, strict_round: bool = True) -> dict:
    return state.read_query(lambda db: projection_tx(db, run_id, strict_round=strict_round))


def projection_tx(db: sqlite3.Connection, run_id: str, *, strict_round: bool = True) -> dict:
    row = db.execute(
        "SELECT run_id, project, status, fencing_epoch, document FROM autopilot_runs WHERE run_id=?", (run_id,)
    ).fetchone()
    if row is None:
        raise AutopilotNotFoundError(f"Unknown Autopilot run: {run_id}")
    return decode(row, strict_round=strict_round)


def frozen_host_checks(run: dict[str, Any], attempt_id: str) -> list[dict[str, Any]] | None:
    if "dispatched_host_checks_by_attempt" in run and not isinstance(run["dispatched_host_checks_by_attempt"], dict):
        raise ValueError("Corrupted dispatched_host_checks_by_attempt map in run state")
    by_attempt = run.get("dispatched_host_checks_by_attempt")
    if not isinstance(by_attempt, dict) or attempt_id not in by_attempt:
        return None
    raw_frozen = by_attempt[attempt_id]
    if isinstance(raw_frozen, str):
        snapshots = run.get("host_check_snapshots")
        if not isinstance(snapshots, dict) or raw_frozen not in snapshots or not isinstance(snapshots[raw_frozen], list):
            raise ValueError(f"Missing or corrupted host_check_snapshots entry {raw_frozen!r} for attempt {attempt_id}")
        snap = snapshots[raw_frozen]
        if any(not isinstance(item, dict) for item in snap):
            raise ValueError(f"Corrupted host_check_snapshots entry {raw_frozen!r} for attempt {attempt_id}")
        if canonical_sha256(snap) != raw_frozen:
            raise ValueError(f"Corrupted host_check_snapshots digest for attempt {attempt_id}")
        return list(snap)
    raise ValueError(f"Corrupted frozen host_check_receipts snapshot for attempt {attempt_id}")


def run_round(run: dict) -> int:
    number = run.get("round")
    if type(number) is not int or number < 1:
        raise ValueError("Invalid autopilot run round")
    return number


def decode(row: sqlite3.Row, *, strict_round: bool = True) -> dict:
    run_id = row["run_id"]
    try:
        record = parse_json(row["document"], f"Autopilot run {run_id}", finite=True, bounded=True)
    except (ValueError, RecursionError) as error:
        raise ValueError(f"Corrupted Autopilot run state {run_id}: {error}") from error
    if (not isinstance(record, dict) or record.get("kind") != "autopilot-run" or record.get("schema_version") != 1
            or record.get("run_id") != run_id or record.get("project") != row["project"]
            or record.get("status") != row["status"] or row["fencing_epoch"] < 1):
        raise ValueError(f"Corrupted Autopilot run state: {run_id}")
    if strict_round:
        run_round(record)
    record["fencing_epoch"] = row["fencing_epoch"]
    return record


@contextmanager
def workspace_effects(directory: Path):
    """Hold the run's workspace decision through Git effects and their commit, never across a leaf."""
    held = getattr(_workspace_guards, "held", ())
    if directory in held or "acceptance_command_record_sha256" not in (admission(directory) or {}):
        yield
        return
    # A Git reset cannot be undone by rolling back a losing SQLite transaction.
    with file_lock(directory.parent.parent / f"{directory.name}.workspace.lock"):
        _workspace_guards.held = (*held, directory)
        try:
            yield
        finally:
            _workspace_guards.held = held
