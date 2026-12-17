"""Conversational template Supervisor backed by persistent Autopilot state."""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ergora.autopilot import handoff
from ergora.autopilot.coordination import engine
from ergora.autopilot.policy import profiles
from ergora.autopilot.policy._types import AutopilotNotFoundError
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
MAX_MESSAGE_CHARS = 16_384
MAX_TRANSCRIPT_ITEMS = 200
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_RE_USE_PROFILE = re.compile(
    r"^(?:use\s+profile|profile|使用配置|加载配置)\s+([A-Za-z0-9][A-Za-z0-9._-]{0,63})$",
    re.IGNORECASE,
)
_RE_LOAD_CONFIG = re.compile(r"^(?:load\s+config|config|读取配置)\s+(.+)$", re.IGNORECASE)
_RE_SAVE_PROFILE = re.compile(
    r"^(?:save\s+profile|保存配置)\s+([A-Za-z0-9][A-Za-z0-9._-]{0,63})$",
    re.IGNORECASE,
)
_RE_START = re.compile(r"^(?:start|run|launch|启动|开始|执行)(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
_RE_ADVANCE = re.compile(r"^(?:advance|resume|continue|继续|推进)$", re.IGNORECASE)
_RE_PAUSE = re.compile(
    r"^(?:pause|checkpoint|gate|暂停|检查点)\s+(?:(before|after|both)\s+)?([A-Za-z0-9_./-]+)(?:\s+(human|auto))?(?:\s+([0-9a-f]{16}))?$",
    re.IGNORECASE,
)
_RE_PAUSE_ZH = re.compile(r"^在\s*([A-Za-z0-9_./-]+)\s*(前|后)?\s*(?:暂停|加检查点|人工检查)(?:\s+([0-9a-f]{16}))?$")
_RE_AUTO_NODE = re.compile(r"^(?:auto|unpause|自动|取消暂停)\s+([A-Za-z0-9_./-]+)(?:\s+([0-9a-f]{16}))?$", re.IGNORECASE)
_RE_APPROVE = re.compile(r"^(?:approve|accept|ok|yes|同意|通过|验收通过)(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
_RE_RETRY = re.compile(r"^(?:retry|重试)(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
_RE_REVISE = re.compile(r"^(?:revise|changes|redo|修改|退回|重做)(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
_RE_ABORT = re.compile(r"^(?:abort|cancel|取消|放弃)(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
_CARD_COMMANDS = {name: re.compile(rf"^{re.escape(name)}(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
                  for name in engine.CARD_ACTIONS}
_ID_REQUIRED = {"approve", "retry", *engine.CARD_ACTIONS}
_RE_STOP = re.compile(r"^(?:stop|halt|停止)(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
_RE_NOTE = re.compile(r"^(?:note|guide|指令|备注)\s+(.+)$", re.IGNORECASE | re.DOTALL)
_RE_STATUS = re.compile(
    r"^(?:status|check|pending|decisions?|what\s+needs.*|状态|进度|需要我决策.*|待决策.*)$",
    re.IGNORECASE,
)
_RE_EVENTS = re.compile(r"^(?:events|progress|log|事件|进度日志)(?:\s+(\d+))?$", re.IGNORECASE)
_RE_LIST_PROFILES = re.compile(r"^(?:profiles|list\s+profiles|配置列表|查看配置)$", re.IGNORECASE)
_RE_HELP = re.compile(r"^(?:help|\?|帮助|命令)$", re.IGNORECASE)
_GUIDANCE_COMMANDS = ("help", "status", "profiles", "start", "advance", "revise", "abort", "stop", "checkpoint")


@dataclass(frozen=True)
class OpenSessionOptions:
    """Initial bindings for creating or opening a Supervisor session."""

    session_id: str | None = None
    profile_name: str | None = None
    config_path: Path | None = None
    run_id: str | None = None
    project: str | None = None


@dataclass(frozen=True)
class TurnContext:
    """Execution hooks passed when dispatching a Supervisor conversational turn."""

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
    body = {k: v for k, v in session.items() if k != "session_sha256"}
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
            "goal_status": (record.get("goal_contract") or {}).get("status", "inactive"),
            "updated_at": record["updated_at"],
        })
    rows.sort(key=lambda item: (item["updated_at"], item["session_id"]), reverse=True)
    return rows


def _bind_config_file(session: dict[str, Any], path: Path) -> dict[str, Any]:
    config = profiles.load_config_file(path)
    session["inline_config"] = config
    session["profile_name"] = config["name"]
    session["project"] = config["project"]
    return config


def open_session(state: State, options: OpenSessionOptions | None = None) -> dict[str, Any]:
    """Create or resume a persistent Supervisor session with optional profile/config/run binding."""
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
                "project": opts.project,
                "profile_name": None,
                "inline_config": None,
                "active_run_id": None,
                "goal_contract": None,
                "transcript": [],
                "created_at": now(),
                "updated_at": now(),
            }
        if opts.project is not None:
            session["project"] = opts.project
        if opts.profile_name is not None:
            loaded = profiles.load_profile(state, opts.profile_name)
            session["profile_name"] = loaded["name"]
            session["inline_config"] = loaded["config"]
            session["project"] = loaded["config"]["project"]
        if opts.config_path is not None:
            _bind_config_file(session, opts.config_path)
        if opts.run_id is not None:
            run = engine.inspect_run(state, opts.run_id)
            session["active_run_id"] = run["run_id"]
            session["project"] = run["project"]
            if run.get("profile_name"):
                session["profile_name"] = run["profile_name"]
        return _save_session(path, session)


def sync_goal_contract(
    state: State, session_id: str,
    goal_state_dict: dict[str, Any],
    *,
    project: str | None = None,
) -> dict[str, Any]:
    """Persist the active TUI/Supervisor Goal Lock contract durably to disk."""
    safe_id = validate_session_id(session_id)
    directory = _sessions_dir(state, create=True)
    path = _session_path(state, safe_id, create_dir=True)
    with file_lock(directory / f".{safe_id}.lock"):
        if not path.exists() and not path.is_symlink():
            session = {
                "schema_version": 1,
                "kind": "autopilot-supervisor-session",
                "session_id": safe_id,
                "project": project,
                "profile_name": None,
                "inline_config": None,
                "active_run_id": None,
                "goal_contract": goal_state_dict,
                "transcript": [],
                "created_at": now(),
                "updated_at": now(),
            }
        else:
            session = _read_session_file(path, safe_id)
            session["goal_contract"] = goal_state_dict
            if project is not None:
                session["project"] = project
        return _save_session(path, session)


def _decision_summary(run, pending):
    commands = [f"{option} {pending['decision_id']}" if option in _ID_REQUIRED else option for option in pending["options"]]
    lines = [
        f"Run {run['run_id']} ({engine.workflow_label(run['workflow'])}) is waiting for your decision.",
        f"  Checkpoint : {pending['short_node']} ({pending['phase']}, round {pending['round']})",
        f"  Decision ID: {pending['decision_id']}",
        f"  Summary    : {pending['summary']}",
        f"  Options    : {', '.join(commands)}",
    ]
    if "action" in pending:
        lines.append(f"  Action     : {json.dumps(pending['action'], ensure_ascii=False)} ({pending['action_sha256']})")
    if pending.get("expires_at"):
        lines.append(f"  Expires At : {pending['expires_at']}")
    return "\n".join(lines), True, commands


def _format_run_summary(run: dict[str, Any]) -> tuple[str, bool, list[str]]:
    text, pending, actions = _run_summary(run)
    if advisory := run.get("stagnation_advisory"):
        text += (f"\n  Advisory · {advisory['consecutive_non_advancing']} consecutive non-advancing trials at "
                 f"{advisory['working_incumbent_head']}. Consider training-optimization-fork.")
    return text, pending, actions


def _run_summary(run: dict[str, Any]) -> tuple[str, bool, list[str]]:
    status = run["status"]
    pending = run.get("pending_decision")
    review = engine.format_review_outcome(engine.summarize_review_outcome(run))
    if status in ("awaiting_decision", "awaiting_acceptance") and isinstance(pending, dict):
        text, waiting, commands = _decision_summary(run, pending)
        return (f"{text}\n  Review   : {review}" if review else text), waiting, commands
    lines = [
        f"Run {run['run_id']} status={status} (round {run['round']}/{run['config']['budget']['max_rounds']})",
        f"  Project  : {run['project']}",
        f"  Workflow : {engine.workflow_label(run['workflow'])}@{run['workflow']['version']}",
        f"  Progress : {sum(1 for s in run['node_states'].values() if s['status'] == 'completed')}/{len(run['leaves'])} leaves completed",
        *([f"  Review   : {review}"] if review else []),
    ]
    active = run.get("in_flight_leaves")
    if isinstance(active, list) and active:
        names = ", ".join(str(item.get("short_node") or item.get("node")) for item in active if isinstance(item, dict))
        if names:
            lines.append(f"  Active   : {names}")
    if run.get("stop_reason"):
        lines.append(f"  Reason   : {run['stop_reason']}")
    if status == "needs_reconciliation" and isinstance(rec := run.get("reconciliation"), dict):
        lines.append(f"  Inspect  : node={rec.get('node')} agent_run_id={rec.get('agent_run_id')}")
    suggested = {
        "running": ["advance", "status"],
        "waiting_external": ["advance", "status", "stop"],
        "stopping": ["status"],
        "needs_reconciliation": ["status", "stop"],
    }.get(status, ["status", "start <goal>"])
    return "\n".join(lines), False, suggested


def summarize_run_handoffs(state: State, run_id: str) -> dict[str, Any]:
    """Read the handoff metadata shown by CLI and chat status."""
    return handoff.summarize_handoffs(_store.run_dir(state, run_id))


def format_handoff_summary(summary: dict[str, Any]) -> str:
    """Render the recorded handoff counts for CLI and chat status."""
    suffix = " (truncated)" if summary["truncated"] else ""
    return (
        f"  Handoffs : {len(summary['handoffs'])} exported, {len(summary['evidence'])} evidence packets, "
        f"{summary['attestation_count']} operator attestations{suffix}"
    )


def _help_text() -> str:
    return (
        "Template Supervisor commands (English or Chinese):\n"
        "  profiles / 配置列表                 - list saved Autopilot config profiles\n"
        "  use profile <name> / 使用配置 <名>  - bind a saved profile to this session\n"
        "  load config <path> / 读取配置 <路径>- load a YAML/TOML/JSON config file\n"
        "  save profile <name> / 保存配置 <名> - save current config as a reusable profile\n"
        "  start [goal] / 启动 [目标]          - run workflow automatically until checkpoint/acceptance\n"
        "  advance / resume / 继续             - continue a runnable (--no-advance) run\n"
        "  status / 需要我决策                  - inspect progress and pending human decision card\n"
        "  pause [before|after] <node>         - insert a manual checkpoint on any DAG node\n"
        "  auto <node> / 自动 <节点>           - return a node to automatic progression\n"
        "  Append the displayed decision_id to a checkpoint edit that releases a pending card.\n"
        "  approve <decision_id> [note] / 同意 <decision_id> [备注]        - approve pending checkpoint or final acceptance\n"
        "  retry <decision_id> [note] / 重试 <decision_id> [备注]          - retry the attempts on the pending card\n"
        "  revise <note> / 修改 <意见>         - request targeted revision and resume automatically\n"
        "  note <text> / 指令 <内容>           - append non-blocking operator guidance to the active run\n"
        "  stop [reason] / 停止 [原因]         - stop active run immediately\n"
        "  abort [reason] / 取消 [原因]        - abort pending decision"
    )


def _turn_payload(
    session: dict[str, Any],
    intent: str,
    reply: str,
    run: dict[str, Any] | None = None,
    *,
    suggested: list[str] | None = None,
) -> dict[str, Any]:
    current = run or {}
    pending = current.get("pending_decision")
    needs_decision = current.get("status") in ("awaiting_decision", "awaiting_acceptance") and isinstance(pending, dict)
    return {
        "session_id": session["session_id"],
        "intent": intent,
        "reply": reply,
        "needs_human_decision": needs_decision,
        "pending_decision": pending,
        "run_id": current.get("run_id", session.get("active_run_id")),
        "run_status": current.get("status"),
        "profile_name": session.get("profile_name"),
        "suggested_actions": suggested or [],
        "acceptance_report": current.get("acceptance_report"),
        **(engine.summarize_review_outcome(current) if current.get("acceptance_report") else {}),
    }


def _handle_profile_commands(state: State, session: dict[str, Any], text: str) -> dict[str, Any] | None:
    if _RE_LIST_PROFILES.match(text):
        items = profiles.list_profiles(state)
        if not items:
            return _turn_payload(
                session,
                "list_profiles",
                "No saved Autopilot profiles yet. Save one with `ergora workflow autopilot profile save <name> <file>`.",
                suggested=["load config <path>"],
            )
        lines = [f"Saved Autopilot profiles ({len(items)}):"]
        for item in items:
            gates = ", ".join(item["human_checkpoints"]) or "none"
            lines.append(f"  - {item['name']}: project={item['project']} workflow={item['workflow']} human_gates=[{gates}]")
        return _turn_payload(session, "list_profiles", "\n".join(lines), suggested=[f"use profile {items[0]['name']}"])

    match_use = _RE_USE_PROFILE.match(text)
    if match_use:
        loaded = profiles.load_profile(state, match_use.group(1))
        session["profile_name"] = loaded["name"]
        session["inline_config"] = loaded["config"]
        session["project"] = loaded["config"]["project"]
        return _turn_payload(
            session,
            "use_profile",
            f"Loaded profile '{loaded['name']}' (project={loaded['config']['project']}, workflow={loaded['config']['workflow']}). Send `start <goal>` to launch.",
            suggested=["start <goal>", "status"],
        )

    match_load = _RE_LOAD_CONFIG.match(text)
    if match_load:
        cfg = _bind_config_file(session, Path(match_load.group(1).strip()))
        return _turn_payload(
            session,
            "load_config",
            f"Loaded config (project={cfg['project']}, workflow={cfg['workflow']}). You can `start` now or `save profile <name>`.",
            suggested=["start", "save profile <name>"],
        )

    match_save = _RE_SAVE_PROFILE.match(text)
    if match_save:
        if session.get("inline_config") is None:
            raise ValueError("No active config bound to this session; load a config or profile first")
        saved = profiles.save_profile(state, match_save.group(1), session["inline_config"])
        session["profile_name"] = saved["name"]
        session["inline_config"] = saved["config"]
        session["project"] = saved["config"]["project"]
        return _turn_payload(
            session,
            "save_profile",
            f"Saved reusable Autopilot profile '{saved['name']}' (sha={saved['config_sha256'][:12]}).",
            suggested=["start <goal>", "profiles"],
        )
    return None


def _persist_session_bindings(
    path: Path,
    lock_path: Path,
    safe_id: str,
    baseline: dict[str, Any],
    working: dict[str, Any],
) -> None:
    with file_lock(lock_path):
        latest = _read_session_file(path, safe_id)
        updated: dict[str, Any] = {}
        for field_name in ("project", "profile_name", "inline_config", "active_run_id"):
            if working.get(field_name) != baseline.get(field_name):
                val = working.get(field_name)
                latest[field_name] = val
                updated[field_name] = dict(val) if isinstance(val, dict) else val
        _save_session(path, latest)
        baseline.update(updated)


def _handle_events_command(state: State, session: dict[str, Any], text: str, turn_ctx: TurnContext) -> dict[str, Any] | None:
    match_events = _RE_EVENTS.match(text)
    if not match_events:
        return None
    run_id = session.get("active_run_id")
    if not run_id:
        return _turn_payload(
            session,
            "events",
            "No active Autopilot run in this session. Load a profile and send `start <goal>`.",
            suggested=["profiles", "start <goal>"],
        )
    limit = min(200, max(1, int(match_events.group(1)))) if match_events.group(1) else 20
    run = engine.inspect_run(state, run_id, clock=turn_ctx.clock)
    events_doc = engine.read_run_events(state, run_id, after_seq=0, limit=limit)
    lines = [f"Run {run_id} recent events ({len(events_doc['events'])}/{events_doc['total_events']}):"]
    lines.extend(f"  {engine.format_event_line(ev)}" for ev in events_doc["events"])
    payload = _turn_payload(session, "events", "\n".join(lines), run, suggested=["status"])
    payload["events"] = events_doc["events"]
    payload["latest_event_seq"] = events_doc["latest_seq"]
    return payload


def _handle_run_commands(
    state: State,
    session: dict[str, Any],
    text: str,
    turn_ctx: TurnContext,
    persist_bindings: Any = None,
) -> dict[str, Any] | None:
    events_turn = _handle_events_command(state, session, text, turn_ctx)
    if events_turn is not None:
        return events_turn

    if _RE_STATUS.match(text):
        run_id = session.get("active_run_id")
        if not run_id:
            return _turn_payload(
                session,
                "status",
                "No active Autopilot run in this session. Load a profile and send `start <goal>`.",
                suggested=["profiles", "start <goal>"],
            )
        run = engine.inspect_run(state, run_id, clock=turn_ctx.clock)
        reply, _, suggested = _format_run_summary(run)
        summary = summarize_run_handoffs(state, run_id)
        reply = f"{reply}\n{format_handoff_summary(summary)}"
        return {**_turn_payload(session, "status", reply, run, suggested=suggested), "handoff_summary": summary}

    if _RE_ADVANCE.match(text):
        run_id = session.get("active_run_id")
        if not run_id:
            raise ValueError("No active Autopilot run to advance")
        run = engine.advance_run(
            state,
            run_id,
            leaf_runner=turn_ctx.leaf_runner,
            clock=turn_ctx.clock,
            on_event=turn_ctx.on_event,
        )
        reply, _, suggested = _format_run_summary(run)
        return _turn_payload(session, "advance", reply, run, suggested=suggested)

    match_start = _RE_START.match(text)
    if match_start:
        goal_arg = (match_start.group(1) or "").strip() or None
        raw_cfg = session.get("inline_config")
        if raw_cfg is None:
            saved = profiles.list_profiles(state)
            if len(saved) == 1:
                loaded = profiles.load_profile(state, saved[0]["name"])
                session["profile_name"] = loaded["name"]
                raw_cfg = loaded["config"]
                session["inline_config"] = raw_cfg
                session["project"] = raw_cfg["project"]
            else:
                raise ValueError("Bind a profile (`use profile <name>`) or config (`load config <file>`) before starting")
        created = engine.start_run(
            state,
            raw_config=raw_cfg,
            options=engine.StartOptions(
                goal=goal_arg,
                auto_advance=False,
                leaf_runner=turn_ctx.leaf_runner,
                clock=turn_ctx.clock,
                on_event=turn_ctx.on_event,
            ),
        )
        session["active_run_id"] = created["run_id"]
        if callable(persist_bindings):
            persist_bindings(session)
        run = engine.advance_run(
            state,
            created["run_id"],
            leaf_runner=turn_ctx.leaf_runner,
            clock=turn_ctx.clock,
            on_event=turn_ctx.on_event,
        )
        reply, _, suggested = _format_run_summary(run)
        return _turn_payload(session, "start", reply, run, suggested=suggested)
    return None


def _checkpoint_turn_reply(
    state: State,
    session: dict[str, Any],
    run: dict[str, Any],
    prefix: str,
    turn_ctx: TurnContext,
) -> dict[str, Any]:
    latest = run["checkpoint_changes"][-1]
    if latest.get("released_paused_checkpoint") and run["status"] == "running":
        run = engine.advance_run(
            state,
            run["run_id"],
            leaf_runner=turn_ctx.leaf_runner,
            clock=turn_ctx.clock,
            on_event=turn_ctx.on_event,
        )
        summary, _, suggested = _format_run_summary(run)
        return _turn_payload(session, "checkpoint", f"{prefix}\n{summary}", run, suggested=suggested)
    return _turn_payload(session, "checkpoint", prefix, run, suggested=["status"])


def _handle_checkpoint_commands(
    state: State,
    session: dict[str, Any],
    text: str,
    turn_ctx: TurnContext,
) -> dict[str, Any] | None:
    run_id = session.get("active_run_id")
    match_pause = _RE_PAUSE.match(text)
    if match_pause:
        if not run_id:
            raise ValueError("No active Autopilot run to attach a checkpoint to")
        when = match_pause.group(1).lower() if match_pause.group(1) else None
        target = match_pause.group(2)
        mode = match_pause.group(3).lower() if match_pause.group(3) else "human"
        run = engine.set_checkpoint(
            state,
            run_id,
            target,
            mode=mode,
            options=engine.CheckpointOptions(when=when, clock=turn_ctx.clock, require_release_id=True,
                                             expected_decision_id=match_pause.group(4)),
        )
        latest = run["checkpoint_changes"][-1]
        prefix = f"Updated checkpoint on {latest['node']} -> mode={latest['updated']['mode']} when={latest['updated']['when']} ({latest['applies_to']})."
        return _checkpoint_turn_reply(state, session, run, prefix, turn_ctx)

    match_zh = _RE_PAUSE_ZH.match(text)
    if match_zh:
        if not run_id:
            raise ValueError("No active Autopilot run to attach a checkpoint to")
        target = match_zh.group(1)
        when = "after" if match_zh.group(2) == "后" else "before" if match_zh.group(2) == "前" else None
        run = engine.set_checkpoint(
            state,
            run_id,
            target,
            mode="human",
            options=engine.CheckpointOptions(when=when, clock=turn_ctx.clock, require_release_id=True,
                                             expected_decision_id=match_zh.group(3)),
        )
        latest = run["checkpoint_changes"][-1]
        prefix = f"Updated checkpoint on {latest['node']} -> mode=human when={latest['updated']['when']} ({latest['applies_to']})."
        return _checkpoint_turn_reply(state, session, run, prefix, turn_ctx)

    match_auto = _RE_AUTO_NODE.match(text)
    if match_auto:
        if not run_id:
            raise ValueError("No active Autopilot run to update checkpoints on")
        run = engine.set_checkpoint(
            state,
            run_id,
            match_auto.group(1),
            mode="auto",
            options=engine.CheckpointOptions(clock=turn_ctx.clock, require_release_id=True,
                                             expected_decision_id=match_auto.group(2)),
        )
        latest = run["checkpoint_changes"][-1]
        prefix = f"Set {latest['node']} back to automatic progression ({latest['applies_to']})."
        return _checkpoint_turn_reply(state, session, run, prefix, turn_ctx)
    return None


def _decision_arguments(state, run_id, action, arguments, clock):
    if action in _ID_REQUIRED:
        parts = (arguments or "").split(maxsplit=1)
        return (parts[0] if parts else None, parts[1] if len(parts) == 2 else None)
    current = engine.inspect_run(state, run_id, clock=clock)
    pending = current.get("pending_decision")
    return (pending["decision_id"] if isinstance(pending, dict) else None, arguments)


def _handle_decision_commands(
    state: State,
    session: dict[str, Any],
    text: str,
    turn_ctx: TurnContext,
) -> dict[str, Any] | None:
    run_id = session.get("active_run_id")
    match_note = _RE_NOTE.match(text)
    if match_note:
        if not run_id:
            raise ValueError("No active Autopilot run to attach operator guidance to")
        run = engine.append_note(state, run_id, match_note.group(1), on_event=turn_ctx.on_event)
        reply = f"Recorded operator guidance for run {run_id} (round {run['round']}, total notes={len(run['feedback_notes'])})."
        return _turn_payload(session, "note", reply, run, suggested=["status"])

    match_stop = _RE_STOP.match(text)
    if match_stop:
        if not run_id:
            raise ValueError("No active Autopilot run to stop")
        run = engine.stop_run(state, run_id, reason=(match_stop.group(1) or "").strip() or None, clock=turn_ctx.clock)
        reply, _, suggested = _format_run_summary(run)
        return _turn_payload(session, "stop", reply, run, suggested=suggested)

    commands = {"approve": _RE_APPROVE, "retry": _RE_RETRY, "revise": _RE_REVISE, "abort": _RE_ABORT, **_CARD_COMMANDS}
    for action, pattern in commands.items():
        match = pattern.match(text)
        if not match:
            continue
        if not run_id:
            raise ValueError(f"No active Autopilot run for decision '{action}'")
        expected_id, note = _decision_arguments(state, run_id, action, match.group(1), turn_ctx.clock)
        run = engine.decide_run(
            state,
            run_id,
            action,
            engine.DecisionOptions(
                note=note,
                expected_decision_id=expected_id,
                require_pending=action in _ID_REQUIRED,
                auto_advance=True,
                leaf_runner=turn_ctx.leaf_runner,
                clock=turn_ctx.clock,
                on_event=turn_ctx.on_event,
            ),
        )
        reply, _, suggested = _format_run_summary(run)
        return _turn_payload(session, action, reply, run, suggested=suggested)
    return None


def handle_message(
    state: State,
    session_id: str,
    message: str,
    turn_ctx: TurnContext | None = None,
) -> dict[str, Any]:
    """Process one user utterance against a persistent Template Supervisor session."""
    safe_id = validate_session_id(session_id)
    text = message.strip()
    if not text:
        raise ValueError("Supervisor message must be non-empty")
    if len(text) > MAX_MESSAGE_CHARS:
        raise ValueError(f"Supervisor message exceeds {MAX_MESSAGE_CHARS} characters")
    ctx = turn_ctx or TurnContext()
    directory = _sessions_dir(state, create=False)
    path = _session_path(state, safe_id, create_dir=False)
    if not directory.exists() or (not path.exists() and not path.is_symlink()):
        raise AutopilotNotFoundError(f"Unknown Supervisor session: {safe_id}")
    lock_path = directory / f".{safe_id}.lock"

    # Snapshot session under short lock, execute potentially long engine work unlocked, then merge updates under lock.
    with file_lock(lock_path):
        if not path.exists() and not path.is_symlink():
            raise AutopilotNotFoundError(f"Unknown Supervisor session: {safe_id}")
        session = _read_session_file(path, safe_id)
    working = {
        **session,
        "inline_config": dict(session["inline_config"]) if isinstance(session.get("inline_config"), dict) else None,
    }
    if _RE_HELP.match(text):
        turn = _turn_payload(working, "help", _help_text(), suggested=["profiles", "status", "start <goal>"])
    else:
        turn = (
            _handle_profile_commands(state, working, text)
            or _handle_run_commands(
                state,
                working,
                text,
                ctx,
                persist_bindings=lambda cur: _persist_session_bindings(path, lock_path, safe_id, session, cur),
            )
            or _handle_checkpoint_commands(state, working, text, ctx)
            or _handle_decision_commands(state, working, text, ctx)
        )
        if turn is None:
            run = (
                engine.inspect_run(state, working["active_run_id"], clock=ctx.clock)
                if working.get("active_run_id")
                else None
            )
            suggested: list[str] = list(_GUIDANCE_COMMANDS)
            pending = (run or {}).get("pending_decision")
            if pending and "approve" in pending["options"]:
                suggested.append(f"approve {pending['decision_id']}")
            hint = "I did not recognize that directive. Supported commands are " + ", ".join(suggested) + "."
            turn = _turn_payload(working, "guidance", hint, run, suggested=suggested)

    with file_lock(lock_path):
        latest = _read_session_file(path, safe_id)
        for field_name in ("project", "profile_name", "inline_config", "active_run_id"):
            if working.get(field_name) != session.get(field_name):
                latest[field_name] = working.get(field_name)
        latest["transcript"].append({"timestamp": now(), "role": "user", "text": text})
        latest["transcript"].append({"timestamp": now(), "role": "supervisor", "intent": turn["intent"], "text": turn["reply"]})
        _save_session(path, latest)
    return turn
