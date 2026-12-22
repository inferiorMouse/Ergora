"""Persistent Autopilot session bindings and run projection helpers."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ergora.autopilot import handoff
from ergora.autopilot.coordination import engine
from ergora.autopilot.policy import profiles
from ergora.autopilot.policy._types import AutopilotConflictError, AutopilotNotFoundError
from ergora.autopilot.state import _store
from ergora.storage.assets import (
    canonical_json_bytes,
    canonical_sha256,
    parse_json,
    read_regular_bytes,
    write_atomic_bytes,
)
from ergora.storage.state import State, file_lock, now

MAX_SESSION_BYTES = 1_048_576
MAX_TRANSCRIPT_ITEMS = 200
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_BINDING_FIELDS = ("project", "profile_name", "inline_config", "active_run_id")


@dataclass(frozen=True)
class OpenSessionOptions:
    """Initial bindings for creating or opening a persistent Autopilot session."""

    session_id: str | None = None
    profile_name: str | None = None
    config_path: Path | None = None
    run_id: str | None = None
    project: str | None = None


@dataclass(frozen=True)
class TurnContext:
    """Execution hooks passed when starting or advancing a bound Autopilot run."""

    leaf_runner: engine.LeafRunner | None = None
    clock: engine.ClockFn | None = None
    on_event: engine.EventCallback | None = None


def validate_session_id(session_id: str) -> str:
    """Validate a persistent Supervisor session identifier."""
    if not isinstance(session_id, str) or _SESSION_ID_RE.fullmatch(session_id) is None:
        raise ValueError("Supervisor session ID must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    return session_id


def _sessions_dir(state: State, *, create: bool = False) -> Path:
    root = profiles.autopilot_root(state, create=create)
    return profiles.ensure_safe_dir(root / "sessions", create=create, label="Autopilot sessions")


def _session_path(state: State, session_id: str, *, create_dir: bool = False) -> Path:
    safe_id = validate_session_id(session_id)
    directory = _sessions_dir(state, create=create_dir)
    path = directory / f"{safe_id}.json"
    if path.parent != directory:
        raise ValueError("Invalid Supervisor session path")
    return path


def _save_session(path: Path, session: dict[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in session.items() if k not in ("session_sha256", "goal_contract")}
    body["updated_at"] = now()
    transcript = list(body.get("transcript", []))
    if len(transcript) > MAX_TRANSCRIPT_ITEMS:
        transcript = transcript[-MAX_TRANSCRIPT_ITEMS:]
    body["transcript"] = transcript
    while True:
        digest = canonical_sha256(body)
        persisted = {**body, "session_sha256": digest}
        encoded = canonical_json_bytes(persisted) + b"\n"
        if len(encoded) <= MAX_SESSION_BYTES:
            write_atomic_bytes(path, encoded, mode=0o600)
            return persisted
        if not body["transcript"]:
            raise ValueError(f"Supervisor session exceeds {MAX_SESSION_BYTES} byte limit")
        body["transcript"] = body["transcript"][max(1, len(body["transcript"]) // 2) :]


def _read_session_file(path: Path, expected_id: str) -> dict[str, Any]:
    raw = read_regular_bytes(path, max_bytes=MAX_SESSION_BYTES)
    try:
        record = parse_json(raw.decode("utf-8"), f"Supervisor session {expected_id}", finite=True, bounded=True)
    except (UnicodeError, ValueError, RecursionError) as error:
        raise ValueError(f"Corrupted Supervisor session {expected_id}: {error}") from error
    if (
        not isinstance(record, dict)
        or record.get("kind") != "autopilot-supervisor-session"
        or record.get("schema_version") != 1
        or record.get("session_id") != expected_id
    ):
        raise ValueError(f"Corrupted Supervisor session: {expected_id}")
    recorded_sha = record.get("session_sha256")
    body = {k: v for k, v in record.items() if k != "session_sha256"}
    if recorded_sha != canonical_sha256(body):
        raise ValueError(f"Supervisor session digest mismatch: {expected_id}")
    return record


def load_session(state: State, session_id: str) -> dict[str, Any]:
    """Load a verified persistent Supervisor session."""
    safe_id = validate_session_id(session_id)
    path = _session_path(state, safe_id, create_dir=False)
    if not path.exists() and not path.is_symlink():
        raise AutopilotNotFoundError(f"Unknown Supervisor session: {safe_id}")
    return _read_session_file(path, safe_id)


def list_sessions(state: State) -> list[dict[str, Any]]:
    """List valid saved Supervisor sessions, newest first, skipping corrupted entries safely."""
    directory = _sessions_dir(state, create=False)
    if not directory.exists():
        return []
    rows: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        if path.name.startswith("."):
            continue
        try:
            validate_session_id(path.stem)
            record = _read_session_file(path, path.stem)
        except (OSError, ValueError):
            continue
        rows.append({
            "session_id": record["session_id"],
            "project": record.get("project"),
            "profile_name": record.get("profile_name"),
            "active_run_id": record.get("active_run_id"),
            "updated_at": record["updated_at"],
        })
    rows.sort(key=lambda item: (item["updated_at"], item["session_id"]), reverse=True)
    return rows


def _require_project_match(session_id: str, current_project: str | None, target_project: str | None, *, label: str) -> None:
    if target_project is not None and (not isinstance(target_project, str) or not target_project.strip()):
        raise ValueError(f"Invalid blank {label} project for Supervisor session {session_id!r}")
    if current_project and target_project and current_project != target_project:
        raise ValueError(
            f"Cannot rebind Supervisor session {session_id!r} from project {current_project!r} "
            f"to {label} project {target_project!r}"
        )


def _bind_config_file(session: dict[str, Any], path: Path) -> dict[str, Any]:
    config = profiles.load_config_file(path)
    _require_project_match(session["session_id"], session.get("project"), config["project"], label="config")
    session["inline_config"] = config
    session["profile_name"] = config["name"]
    session["project"] = config["project"]
    return config


def open_session(state: State, options: OpenSessionOptions | None = None) -> dict[str, Any]:
    """Create or resume a persistent Supervisor session with project-checked bindings."""
    opts = options or OpenSessionOptions()
    session_id = validate_session_id(opts.session_id) if opts.session_id else f"sup-{uuid.uuid4().hex[:12]}"
    directory = _sessions_dir(state, create=True)
    path = _session_path(state, session_id, create_dir=True)
    with file_lock(directory / f".{session_id}.lock"):
        if path.exists() or path.is_symlink():
            session = _read_session_file(path, session_id)
        else:
            session = {
                "schema_version": 1,
                "kind": "autopilot-supervisor-session",
                "session_id": session_id,
                "project": None,
                "profile_name": None,
                "inline_config": None,
                "active_run_id": None,
                "transcript": [],
                "created_at": now(),
                "updated_at": now(),
            }
        if opts.project is not None:
            cleaned_project = opts.project.strip() if isinstance(opts.project, str) else ""
            if not cleaned_project:
                raise ValueError("Supervisor session project ID must be non-empty")
            _require_project_match(session_id, session.get("project"), cleaned_project, label="requested")
            session["project"] = cleaned_project
        if opts.profile_name is not None:
            loaded = profiles.load_profile(state, opts.profile_name)
            _require_project_match(session_id, session.get("project"), loaded["config"]["project"], label="profile")
            session["profile_name"] = loaded["name"]
            session["inline_config"] = loaded["config"]
            session["project"] = loaded["config"]["project"]
        if opts.config_path is not None:
            _bind_config_file(session, opts.config_path)
        if opts.run_id is not None:
            run = engine.inspect_run(state, opts.run_id)
            _require_project_match(session_id, session.get("project"), run["project"], label="run")
            session["active_run_id"] = run["run_id"]
            session["project"] = run["project"]
            if run.get("profile_name"):
                session["profile_name"] = run["profile_name"]
        return _save_session(path, session)


def _persist_session_bindings(
    path: Path,
    lock_path: Path,
    safe_id: str,
    baseline: dict[str, Any],
    working: dict[str, Any],
    *,
    require_unchanged: tuple[str, ...] = (),
    created_run_id: str | None = None,
) -> dict[str, Any]:
    with file_lock(lock_path):
        latest = _read_session_file(path, safe_id)
        _require_project_match(safe_id, latest.get("project"), working.get("project"), label="updated")
        for field_name in require_unchanged:
            if latest.get(field_name) != baseline.get(field_name):
                run_hint = (
                    f"; created run {created_run_id} was preserved without advancing"
                    if created_run_id
                    else ""
                )
                raise AutopilotConflictError(
                    f"Concurrent rebind on Supervisor session {safe_id!r} for {field_name}: "
                    f"disk={latest.get(field_name)!r} vs expected={baseline.get(field_name)!r}{run_hint}"
                )
        for field_name in _BINDING_FIELDS:
            if (
                working.get(field_name) != baseline.get(field_name)
                and latest.get(field_name) != baseline.get(field_name)
                and latest.get(field_name) != working.get(field_name)
            ):
                run_hint = (
                    f"; created run {created_run_id} was preserved without advancing"
                    if created_run_id
                    else ""
                )
                raise AutopilotConflictError(
                    f"Concurrent rebind on Supervisor session {safe_id!r} for {field_name}: "
                    f"disk={latest.get(field_name)!r} vs incoming={working.get(field_name)!r}{run_hint}"
                )
        updated: dict[str, Any] = {}
        for field_name in _BINDING_FIELDS:
            if working.get(field_name) != baseline.get(field_name):
                val = working.get(field_name)
                latest[field_name] = val
                updated[field_name] = dict(val) if isinstance(val, dict) else val
        persisted = _save_session(path, latest)
        baseline.update(updated)
        return persisted


def bind_run(state: State, session_id: str, run_id: str) -> dict[str, Any]:
    """Attach an existing Autopilot run to a persistent Supervisor session without cross-project rebinding."""
    safe_id = validate_session_id(session_id)
    directory = _sessions_dir(state, create=False)
    path = _session_path(state, safe_id, create_dir=False)
    if not directory.exists() or (not path.exists() and not path.is_symlink()):
        raise AutopilotNotFoundError(f"Unknown Supervisor session: {safe_id}")
    run = engine.inspect_run(state, run_id)
    with file_lock(directory / f".{safe_id}.lock"):
        session = _read_session_file(path, safe_id)
        _require_project_match(safe_id, session.get("project"), run["project"], label="run")
        session["active_run_id"] = run["run_id"]
        session["project"] = run["project"]
        if run.get("profile_name"):
            session["profile_name"] = run["profile_name"]
        return _save_session(path, session)


def start_bound_run(
    state: State,
    session_id: str,
    *,
    goal: str | None = None,
    turn_ctx: TurnContext | None = None,
) -> dict[str, Any]:
    """Start a run from the session's bound config, saving active_run_id before advancing."""
    safe_id = validate_session_id(session_id)
    ctx = turn_ctx or TurnContext()
    directory = _sessions_dir(state, create=False)
    path = _session_path(state, safe_id, create_dir=False)
    if not directory.exists() or (not path.exists() and not path.is_symlink()):
        raise AutopilotNotFoundError(f"Unknown Supervisor session: {safe_id}")
    lock_path = directory / f".{safe_id}.lock"
    with file_lock(lock_path):
        session = _read_session_file(path, safe_id)
    working = {
        **session,
        "inline_config": dict(session["inline_config"]) if isinstance(session.get("inline_config"), dict) else None,
    }
    raw_cfg = working.get("inline_config")
    if raw_cfg is None:
        raise ValueError("Bind a profile or config to this session before starting a run")
    _require_project_match(safe_id, working.get("project"), raw_cfg.get("project"), label="config")
    created = engine.start_run(
        state,
        raw_config=raw_cfg,
        options=engine.StartOptions(
            goal=goal,
            auto_advance=False,
            leaf_runner=ctx.leaf_runner,
            clock=ctx.clock,
            on_event=ctx.on_event,
        ),
    )
    working["active_run_id"] = created["run_id"]
    working["project"] = created["project"]
    _persist_session_bindings(
        path,
        lock_path,
        safe_id,
        session,
        working,
        require_unchanged=("project", "profile_name", "inline_config", "active_run_id"),
        created_run_id=str(created["run_id"]),
    )
    return engine.advance_run(
        state,
        created["run_id"],
        leaf_runner=ctx.leaf_runner,
        clock=ctx.clock,
        on_event=ctx.on_event,
    )


def project_bound_run(state: State, session_id: str, *, clock: engine.ClockFn | None = None) -> dict[str, Any] | None:
    """Return the fenced engine.project_session_next view and handoff summary for a session's bound run."""
    session = load_session(state, session_id)
    run_id = session.get("active_run_id")
    if not isinstance(run_id, str) or not run_id:
        return None
    projection = engine.project_session_next(state, run_id, clock=clock)
    return {
        "session_id": session["session_id"],
        "projection": projection,
        "handoff_summary": summarize_run_handoffs(state, run_id),
    }


def summarize_run_handoffs(state: State, run_id: str) -> dict[str, Any]:
    """Read the handoff metadata shown by CLI and session status."""
    return handoff.summarize_handoffs(_store.run_dir(state, run_id))


def format_handoff_summary(summary: dict[str, Any]) -> str:
    """Render the recorded handoff counts for CLI and session status."""
    suffix = " (truncated)" if summary["truncated"] else ""
    return (
        f"  Handoffs : {len(summary['handoffs'])} exported, {len(summary['evidence'])} evidence packets, "
        f"{summary['attestation_count']} operator attestations{suffix}"
    )
