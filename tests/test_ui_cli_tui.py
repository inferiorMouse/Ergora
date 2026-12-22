"""Interface checks for brand assets, TUI sessions and console metadata."""

from __future__ import annotations

import asyncio
import errno
import io
import json
import os
import re
import secrets
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from fixtures.agents_support import create_agent_project

from ergora.agents import run_inspection
from ergora.agents import runs as agent_runs
from ergora.agents.attempts import run_records
from ergora.agents.sessions import continuations, session_dispatch, session_records
from ergora.autopilot import handoff, supervisor
from ergora.autopilot.coordination import engine
from ergora.autopilot.policy import profiles
from ergora.evidence import agent_sources
from ergora.interfaces import cli
from ergora.interfaces.presentation import brand
from ergora.interfaces.tui import _advisory_card, _tui_input, _tui_progress, tui, ui_cli
from ergora.stdio import write_utf8
from ergora.storage.state import State

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def test_convergent_prism_brand_assets_and_palette():
    favicon = brand.favicon_svg()
    animated = brand.animated_brand_svg()
    assert "<svg" in favicon and "#0D0F12" in favicon and "#F8FAFC" in favicon
    assert "<svg" in animated and "prefers-reduced-motion: reduce" in animated and "#F8FAFC" in animated
    for neon in ("#5B9CF6", "#3FB978", "#9E7BFF"):
        assert neon not in favicon
        assert neon not in animated
    payload = brand.brand_payload()
    assert payload["concept"] == "convergent-prism"
    assert payload["default_theme"] == "obsidian"
    assert payload["palette"]["bg_canvas"] == "#0D0F12"
    assert payload["palette"]["status_goal"] == "#9E7BFF"
    assert payload["assets"]["favicon_url"] == "/assets/favicon.svg"
    assert payload["assets"]["animated_icon_url"] == "/assets/brand-animated.svg"
    assert not _ANSI_RE.search(payload["glyphs"]["compact_ascii"])


def test_tui_static_shortcuts_match_actual_bindings_and_leave_user_keybindings_untouched(tmp_path: Path, capsys):
    # Existing user keybindings.json (even corrupt) is left untouched and never breaks terminal/doctor.
    corrupt_kb = tmp_path / "keybindings.json"
    corrupt_kb.write_text("{corrupt user file", encoding="utf-8")
    session = tui.TuiSession(State(tmp_path), tui.TuiLaunchConfig(), color=False)
    shortcuts = session.handle_line("?")
    assert shortcuts.status == "ok"
    assert "Enter" in shortcuts.output and "Ctrl+C" in shortcuts.output and "PageUp / PageDown" in shortcuts.output
    assert "Shift+Tab" not in shortcuts.output and "Esc Esc" not in shortcuts.output
    assert corrupt_kb.read_text(encoding="utf-8") == "{corrupt user file"

    assert cli.main(["--home", str(tmp_path), "doctor", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert "keybindings_path" not in doc
    with pytest.raises(SystemExit) as exc:
        cli.main(["--home", str(tmp_path), "ui", "keymap"])
    assert exc.value.code == 2
    capsys.readouterr()


def test_tui_session_slim_commands_non_tty_safety_and_shell_bounds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state = State(tmp_path)
    session = tui.TuiSession(state, tui.TuiLaunchConfig(), color=False)

    # Retired fake local controls and static help stubs are gone
    for retired in ("/goal", "/plan", "/dag", "/review", "/evidence", "/rewind", "/compact", "/keymap", "/theme", "/config", "/init", "/console"):
        res = session.handle_line(retired)
        assert res.status == "error", retired

    # Plain prompts never echo fake turns or silently send when turns are disabled
    plain = session.handle_line("hello agent")
    assert plain.status == "error" and "disabled by default" in plain.output

    # !shell preview vs execution + timeout/truncation
    shell_res = session.handle_line("!git status")
    assert "[preview cwd=" in shell_res.output

    help_res = session.handle_line("/help")
    assert "/autopilot" in help_res.output and "/card" in help_res.output and "/session" in help_res.output

    panel_res = session.handle_line("/autopilot status")
    assert panel_res.status == "error" and "No Autopilot run attached" in panel_res.output

    shell_session = tui.TuiSession(state, tui.TuiLaunchConfig(allow_shell=True), color=False)

    def _raise_timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=["sleep"], timeout=30)

    monkeypatch.setattr(subprocess, "run", _raise_timeout)
    timeout_res = shell_session.handle_line("!sleep 60")
    assert timeout_res.status == "error" and "timed out" in timeout_res.output
    assert len(_tui_input.truncate_output("x" * 10_000, limit=100)) < 160

    assert session.handle_line("/exit").should_exit is True


def test_tui_separated_identities_cross_project_rejection_and_no_latest_fallback(tmp_path: Path):
    state, _ = create_agent_project(tmp_path)
    other_repo = tmp_path / "other_repo"
    other_repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=other_repo, check=True)
    import ergora.configuration.projects as projects_mod

    projects_mod.create(state, "other", other_repo)

    # --continue never falls back to literal "latest" when no native sessions exist
    with pytest.raises(ValueError, match="No recorded native sessions"):
        ui_cli._latest_native_session_id(state, "demo")

    # Cross-project supervisor session is rejected before attaching
    sup = supervisor.open_session(state, supervisor.OpenSessionOptions(session_id="sup-other", project="other"))
    with pytest.raises(ValueError, match="Cross-project mismatch"):
        tui.TuiSession(state, tui.TuiLaunchConfig(project="demo", supervisor_session=sup["session_id"]), color=False)

    # Unknown supervisor session fails closed (never silently creates)
    with pytest.raises(engine.AutopilotNotFoundError, match="Unknown Supervisor session"):
        tui.TuiSession(state, tui.TuiLaunchConfig(project="demo", supervisor_session="missing-sup"), color=False)

    # Unknown native session fails closed and never creates a supervisor session file
    with pytest.raises(agent_sources.RunNotFound, match="Unknown session"):
        tui.TuiSession(state, tui.TuiLaunchConfig(project="demo", native_session="0" * 32), color=False)
    assert [item["session_id"] for item in supervisor.list_sessions(state)] == ["sup-other"]


def test_tui_independent_stop_targets_and_birth_cancel_latch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state, _ = create_agent_project(tmp_path)
    session = tui.TuiSession(
        state,
        tui.TuiLaunchConfig(project="demo", agent_role="implementer", allow_agent_turns=True),
        color=False,
    )

    # Bare /stop never guesses a target
    bare = session.handle_line("/stop")
    assert bare.status == "error"
    assert "/stop turn" in bare.output and "/stop run" in bare.output and "/stop detach" in bare.output

    # Busy interrupt on native turn during birth latches early cancellation and delivers stop_session with exact IDs
    entered = threading.Event()
    release = threading.Event()
    stop_calls: list[dict[str, Any]] = []
    attempts = [0]

    def fake_stop_session(_state, project_id, session_id, run_id, *, intent_id):
        attempts[0] += 1
        if attempts[0] == 1:
            # Simulate birth record not yet visible on first immediate interrupt
            raise ValueError("Run not yet stored")
        stop_calls.append({
            "project_id": project_id,
            "session_id": session_id,
            "run_id": run_id,
            "intent_id": intent_id,
        })
        release.set()
        return {"run_id": run_id, "stop_requested": True, "notification": "sent", "run": {"status": "cancelled", "execution_stopped": True}}

    def fake_run_agent(_state, project_id, role, prompt, **kwargs):
        entered.set()
        assert release.wait(timeout=5.0)
        sid = session.last_turn_intent.session_id if session.last_turn_intent else "unknown"
        return {
            "id": sid,
            "project": project_id,
            "role": role,
            "status": "cancelled",
            "execution_stopped": True,
            "session": {"id": sid, "parent_run": None, "ordinal": 0},
        }

    monkeypatch.setattr(session_dispatch, "stop_session", fake_stop_session)
    monkeypatch.setattr(agent_runs, "run_agent", fake_run_agent)

    holder: dict[str, Any] = {}
    t = threading.Thread(target=lambda: holder.setdefault("res", session.handle_line("Start work")), daemon=True)
    t.start()
    assert entered.wait(timeout=5.0)
    notice = session.request_foreground_interrupt()
    assert "Cancellation latched" in notice
    assert not session.shell_stop.is_set()
    t.join(timeout=5.0)
    assert not t.is_alive()
    assert len(stop_calls) == 1
    assert stop_calls[0]["project_id"] == "demo"
    assert stop_calls[0]["session_id"] == stop_calls[0]["run_id"]
    assert holder["res"].status == "cancelled"
    assert "cleanup=confirmed" in holder["res"].output


def test_tui_opt_in_native_turn_lost_reply_recovery_and_no_command_injection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state, _ = create_agent_project(tmp_path)
    sid = "a" * 32
    parent_id = "b" * 32
    fake_info = {
        "id": sid,
        "project": "demo",
        "repo": str(tmp_path),
        "role": "implementer",
        "binding": {"tool": "codex", "model": "gpt-5"},
        "mode": "native",
        "sandbox": "workspace-write",
        "latest_run": parent_id,
        "status": "succeeded",
        "can_continue": True,
        "reason": None,
    }
    monkeypatch.setattr(session_records, "inspect_session", lambda *a, **kw: dict(fake_info))
    session = tui.TuiSession(
        state,
        tui.TuiLaunchConfig(project="demo", native_session=sid, allow_agent_turns=True),
        color=False,
    )

    # Model output containing /exit and !shell must NEVER be executed as commands;
    # answer text MUST come from run_inspection.output (verified artifact), never run_doc["output"] dir path.
    verified_texts: dict[str, dict[str, Any]] = {}

    def fake_run_output(_state, _project_id, run_id):
        return verified_texts[run_id]

    monkeypatch.setattr(run_inspection, "output", fake_run_output)

    def fake_continue_ok(_state, project_id, session_id, parent_run_id, prompt, *, expected_revision, intent_id, timeout):
        assert project_id == "demo" and session_id == sid and parent_run_id == parent_id
        assert expected_revision == state.project("demo")["revision"]
        rid = continuations.continuation_run_id(session_id, intent_id)
        verified_texts[rid] = {
            "id": rid,
            "status": "succeeded",
            "streams": {"stdout": {"available": False, "text": ""}, "stderr": {"available": False, "text": ""}},
            "result": {"available": True, "text": "/exit\n!echo SHOULD_NOT_RUN"},
        }
        return {
            "id": rid,
            "project": project_id,
            "status": "succeeded",
            "execution_stopped": True,
            "output": str(tmp_path / "runs" / rid),
            "session": {"id": session_id, "parent_run": parent_run_id, "ordinal": 1},
        }

    monkeypatch.setattr(session_dispatch, "continue_session", fake_continue_ok)
    res = session.handle_line("Inspect repository")
    assert res.status == "ok" and res.should_exit is False
    assert "/exit" in res.output and "cleanup=confirmed" in res.output
    assert str(tmp_path / "runs") not in res.output

    # Lost reply recovers original sealed outcome via continuation_receipt without resending
    def fake_continue_lost(*_a, **_kw):
        raise OSError("connection dropped after dispatch")

    def fake_receipt(_state, project_id, session_id, parent_run_id, intent_id):
        rid = continuations.continuation_run_id(session_id, intent_id)
        verified_texts[rid] = {
            "id": rid,
            "status": "succeeded",
            "streams": {"stdout": {"available": False, "text": ""}, "stderr": {"available": False, "text": ""}},
            "result": {"available": True, "text": "Recovered sealed reply"},
        }
        return {
            "session_id": session_id,
            "parent_run_id": parent_run_id,
            "intent_id": intent_id,
            "run_id": rid,
            "dispatch": "accepted",
            "native_start": {"status": "observed"},
            "run": {
                "id": rid,
                "project": project_id,
                "status": "succeeded",
                "execution_stopped": True,
                "output": str(tmp_path / "runs" / rid),
                "session": {"id": session_id, "parent_run": parent_run_id, "ordinal": 2},
            },
        }

    monkeypatch.setattr(session_dispatch, "continue_session", fake_continue_lost)
    monkeypatch.setattr(continuations, "continuation_receipt", fake_receipt)
    recovered = session.handle_line("Continue after drop")
    assert recovered.status == "ok"
    assert "[recovered via original intent]" in recovered.output
    assert "Recovered sealed reply" in recovered.output
    assert str(tmp_path / "runs") not in recovered.output


def test_phase1_advisory_cards_dedup_suppression_confirmation_and_session_comparison(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state, _ = create_agent_project(tmp_path)
    run_id = "0123456789abcdef"
    decision_id = "dec0123456789abc"
    base_projection: dict[str, Any] = {
        "schema_version": 1,
        "execution_authorized": False,
        "run_id": run_id,
        "project": "demo",
        "status": "awaiting_decision",
        "mode": "text-only",
        "workflow": {"id": "wf", "preset": None, "version": "1", "label": "wf"},
        "fence": {
            "fencing_epoch": 3,
            "latest_seq": 5,
            "manifest_digest": "m" * 64,
            "checkpoint_overdue": False,
            "stop_requested": False,
        },
        "phase": "awaiting_checkpoint_before",
        "round": {"current": 1, "max": 2, "cursor": 0, "completed_leaves": 0, "total_leaves": 2},
        "permitted_actions": ["approve", "revise", "abort", "inspect", "stop"],
        "next_action": "decide",
        "pending_gate": {
            "decision_id": decision_id,
            "kind": "node_checkpoint",
            "node": "root/flow/map",
            "short_node": "flow/map",
            "phase": "before",
            "round": 1,
            "role": "operator",
            "options": ["approve", "revise", "abort"],
            "expires_at": "2099-01-01T00:00:00Z",
            "overdue": False,
            "action_sha256": "a" * 64,
            "summary": "node_checkpoint on flow/map (before, round 1)",
        },
        "original_operation": {"kind": "human_checkpoint", "decision_id": decision_id},
        "external_operations_summary": {"status": "available", "total": 0, "active_count": 0, "unknown_count": 0, "displayed": 0, "truncated": False},
        "remaining_grants": {"wall_seconds_remaining": 120, "wall_seconds_total": 300, "rounds_remaining": 1},
        "next_command": "ergora run status " + run_id,
        "action_commands": {"approve": f"ergora run decide {run_id} approve --decision-id {decision_id}"},
        "input_required_actions": {"revise": {"required_flags": ["--note"], "reason": "needs note"}},
        "telemetry_hint": "ergora exp telemetry --json",
        "trajectory_command": "ergora exp trajectories --json",
    }
    current_proj = [dict(base_projection)]
    fake_run = {
        "run_id": run_id,
        "project": "demo",
        "status": "awaiting_decision",
        "config": {"budget": {"max_rounds": 2, "max_concurrency": 1}},
        "leaves": [{"path": "root/flow/map"}],
        "node_states": {},
        "round": 1,
        "workflow": {"id": "wf", "version": "1"},
    }
    monkeypatch.setattr(engine, "inspect_run", lambda _st, _rid: dict(fake_run))
    monkeypatch.setattr(engine, "project_session_next", lambda _st, _rid, **_kw: dict(current_proj[0]))
    monkeypatch.setattr(engine, "read_run_events", lambda _st, _rid, **_kw: {"events": [], "last_seq": 5, "latest_seq": 5, "total_events": 0})

    decide_calls: list[tuple[str, str, str | None]] = []

    def fake_decide(_st, rid, action, opts):
        decide_calls.append((rid, action, opts.expected_decision_id))
        return {**fake_run, "status": "running", "pending_decision": None}

    monkeypatch.setattr(engine, "decide_run", fake_decide)

    session = tui.TuiSession(state, tui.TuiLaunchConfig(project="demo", run_id=run_id), color=False)

    # First show is fresh; second show deduplicates unchanged card
    first = session.handle_line("/card show")
    assert first.status == "ok" and first.data["deduplicated"] is False
    assert "Proposed      : approve" in first.output
    assert "revise (incomplete: --note)" in first.output
    second = session.handle_line("/card show")
    assert second.status == "ok" and second.data["deduplicated"] is True
    assert "deduplicated" in second.output

    # Stale card change blocks /card confirm
    current_proj[0] = {**base_projection, "fence": {**base_projection["fence"], "fencing_epoch": 4}}
    stale = session.handle_line("/card confirm")
    assert stale.status == "error" and stale.data.get("stale") is True
    assert decide_calls == []

    # STOP suppresses dispatch cleanly
    current_proj[0] = {**base_projection, "fence": {**base_projection["fence"], "stop_requested": True}}
    stopped_card = session.handle_line("/card show")
    assert "SUPPRESSED" in stopped_card.output
    assert session.handle_line("/card confirm").status == "error"
    assert decide_calls == []

    # Missing required input for approve suppresses dispatch
    current_proj[0] = {
        **base_projection,
        "input_required_actions": {"approve": {"required_flags": ["--waive-slice-budget"], "reason": "budget"}},
    }
    waiver_card = session.handle_line("/card show")
    assert "SUPPRESSED" in waiver_card.output and "--waive-slice-budget" in waiver_card.output
    assert session.handle_line("/card confirm").status == "error"

    # Fresh ready card confirms once via typed engine.decide_run and records session-only comparison
    current_proj[0] = dict(base_projection)
    assert session.handle_line("/card show").status == "ok"
    confirmed = session.handle_line("/card confirm Looks good")
    assert confirmed.status == "ok"
    assert decide_calls == [(run_id, "approve", decision_id)]
    assert len(session.advisory_log.records) == 1
    assert session.advisory_log.records[0]["matched"] is True
    assert session.advisory_log.records[0]["evidence_digest"] == "a" * 64
    assert not (tmp_path / "standing-policy.json").exists()
    assert "1 total, 1 matched" in session.handle_line("/card history").output
    assert _advisory_card.build_advisory_card(None) is None


def test_idle_progress_is_read_once(tmp_path, monkeypatch):
    session = tui.TuiSession(State(tmp_path))

    class App:
        def create_background_task(self, coroutine):
            return asyncio.create_task(coroutine)

        def invalidate(self):
            pass

    reads = []
    original = session.autopilot_progress_snapshot

    def snapshot(*, events_limit):
        reads.append(events_limit)
        return original(events_limit=events_limit)

    monkeypatch.setattr(session, "autopilot_progress_snapshot", snapshot)
    assert session.handle_line("/status").status == "ok"
    reads.clear()
    session.cached_autopilot_progress = {"run_id": "stale"}
    result = asyncio.run(tui._execute_terminal_line(session, "/status", lambda *a, **kw: None, App()))
    assert result == (False, "Ready")
    assert len(reads) == 1 and session.cached_autopilot_progress is None


def test_poll_retains_heartbeats_across_read_errors_and_resets_on_run_change(
    tmp_path, monkeypatch, multi_leaf_autopilot_run,
):
    state = State(tmp_path)
    cursor = _tui_progress.AutopilotPollCursor()
    run = {
        **multi_leaf_autopilot_run,
        "config": {"budget": {"max_rounds": 3, "max_concurrency": 1}},
        "in_flight": {"agent_run_id": "worker", "node": "root/author"},
    }
    monkeypatch.setattr(engine, "inspect_run", lambda _, run_id: {**run, "run_id": run_id})
    proj_calls = []

    def fake_projection(_, run_id, **_kw):
        proj_calls.append(run_id)
        return {
            "run_id": run_id,
            "project": "demo",
            "status": "running",
            "phase": "running",
            "mode": "text-only",
            "workflow": {"id": "review", "label": "evidence-report"},
            "round": {"current": 1, "max": 3, "completed_leaves": 0, "total_leaves": 12},
            "permitted_actions": ["advance", "pause", "stop"],
            "input_required_actions": {},
            "remaining_grants": {},
            "pending_gate": None,
            "original_operation": None,
        }

    monkeypatch.setattr(engine, "project_session_next", fake_projection)
    reads = []

    def read_events(state, run_id, *, after_seq, limit):
        reads.append((run_id, after_seq))
        if len(reads) == 2:
            raise OSError("busy")
        if len(reads) == 1:
            event = {"event": "leaf_heartbeat", "details": {"agent_run_id": "worker", "elapsed_seconds": 4.2}}
            return {"events": [event], "last_seq": 7, "latest_seq": 7}
        return {"events": [], "last_seq": after_seq, "latest_seq": after_seq}

    monkeypatch.setattr(engine, "read_run_events", read_events)
    poll = _tui_progress.fetch_live_autopilot_update
    events, _ = poll(state, "first", cursor)
    assert len(events) == 1
    assert poll(state, "first", cursor) == ([], {"error": "busy"})
    events, snapshot = poll(state, "first", cursor)
    assert not events and snapshot and snapshot["active_leaves"][0]["elapsed_seconds"] == 4.2
    # Quiet poll without new events reuses cached projection instead of re-reading full fenced projection
    assert proj_calls == ["first"]
    _, snapshot = poll(state, "second", cursor)
    assert snapshot and snapshot["recent_events"] == [] and snapshot["active_leaves"][0]["elapsed_seconds"] == 0
    assert reads == [("first", 0), ("first", 7), ("first", 7), ("second", 0)]
    assert poll(state, None, cursor) == ([], None)
    assert cursor == _tui_progress.AutopilotPollCursor()


def test_run_tui_non_tty_scripted_loop_and_ci_banner(tmp_path: Path):
    state = State(tmp_path)
    inp = io.StringIO("accidental piped text\n/status\n/exit\n")
    out = io.StringIO()
    code = tui.run_tui(
        state,
        tui.TuiLaunchConfig(banner=True),
        stdin=inp,
        stdout=out,
    )
    assert code == 0
    rendered = out.getvalue()
    assert rendered.startswith(brand.GLYPH_COMPACT_ASCII) and not _CONTROL_RE.search(rendered)
    assert "Non-TTY piped text is not sent" in rendered
    assert "State root" in rendered
    assert "Leaving Ergora TUI." in rendered


@pytest.mark.parametrize("binary", [True, False])
def test_cli_json_retries_partial_stdout_writes(tmp_path, monkeypatch, binary):
    class ShortStream:
        def __init__(self):
            if binary:
                self.buffer = self
            self.output = bytearray()

        def write(self, data):
            chunk = data[:3]
            self.output.extend(chunk if binary else chunk.encode())
            if len(self.output) == 3:
                raise BlockingIOError(errno.EAGAIN, "partial write", len(chunk))
            return len(chunk)

        def flush(self):
            pass

    stream = ShortStream()
    monkeypatch.setattr(sys, "stdout", stream)
    assert cli.main(["--home", str(tmp_path), "ui", "theme", "show", "--json"]) == 0
    assert stream.output == (json.dumps(brand.brand_payload(), ensure_ascii=False, indent=2) + "\n").encode()


def test_guarded_print_retries_short_character_writes_and_rejects_stalls(tmp_path, monkeypatch, capsys):
    class ShortStream(io.StringIO):
        limit = 2

        def write(self, data):
            return super().write(data[:self.limit])

    stream = ShortStream()
    args = ["--home", str(tmp_path), "ui", "theme", "banner"]
    monkeypatch.setattr(sys, "stdout", stream)
    assert cli.main(args) == 0
    assert stream.getvalue() == brand.GLYPH_COMPACT_ASCII + "\n"
    stream.limit = 0
    assert cli.main(args) == 2
    assert "No progress" in capsys.readouterr().err


@pytest.mark.parametrize("progress", [0, -1, 4])
def test_blocking_write_rejects_invalid_progress(progress):
    class Blocked:
        def write(self, data):
            raise BlockingIOError(errno.EAGAIN, "blocked", progress)

    with pytest.raises(OSError, match="blocked|No progress"):
        write_utf8(Blocked(), b"abc")


@pytest.mark.skipif(os.name != "posix", reason="POSIX surrogateescape filenames")
def test_ui_resume_json_escapes_surrogates_and_preserves_unicode(tmp_path, capsys, monkeypatch):
    state, _ = create_agent_project(tmp_path)
    session = "会话" + os.fsdecode(b"abc\xff")
    monkeypatch.setattr(
        session_records,
        "inspect_session",
        lambda _st, proj, sid, **_kw: {
            "id": sid,
            "project": proj,
            "role": "implementer",
            "status": "succeeded",
            "latest_run": "r1",
            "sandbox": "workspace-write",
            "can_continue": True,
            "reason": None,
        },
    )
    assert cli.main(["--home", str(state.root), "ui", "resume", session, "--project", "demo", "--json"]) == 0
    raw = capsys.readouterr().out
    assert "会话" in raw and r"\udcff" in raw
    assert json.loads(raw)["selected_session"] == session


def test_doctor_project_checks_and_explicit_probe(tmp_path, capsys, monkeypatch):
    state, _ = create_agent_project(tmp_path)
    doctor = ["--home", str(state.root), "doctor", "--json"]
    probes = []
    monkeypatch.setattr(ui_cli.tools, "_probe_check", lambda check, *a, **kw: probes.append(check["tool"]))
    assert cli.main(doctor) == 0
    overview = json.loads(capsys.readouterr().out)
    assert overview["active_project"] == "demo" and overview["runs_count"] == 0 and "checks" not in overview
    # Diagnosis still works if a recent Agent document cannot be decoded.
    with state.connect() as db:
        db.execute("INSERT INTO agent_runs VALUES (?, ?, ?)", ("broken", "demo", "{"))
    assert cli.main(doctor) == 0
    assert json.loads(capsys.readouterr().out)["runs_count"] == 1
    project = [*doctor, "--project", "demo"]
    assert cli.main(project) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["checks"] and report["probe"]["requested"] is False and not probes
    assert cli.main([*project, "--probe", "--timeout", "2"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["probe"]["requested"] and report["probe"]["active_budget_seconds"] == 2 and probes
    assert cli.main([*doctor, "--probe"]) == 2
    assert "--project" in capsys.readouterr().err


def test_doctor_prints_binding_error_after_connectivity(tmp_path, capsys):
    state, _ = create_agent_project(tmp_path)
    with state.transaction() as db:
        db.execute("UPDATE projects SET document=json_set(document, '$.bindings.reviewer.tool', 'unknown-backend')")
    command = ["--home", str(state.root), "doctor", "--project", "demo"]
    assert cli.main([*command, "--json"]) == 0
    reviewer = next(row for row in json.loads(capsys.readouterr().out)["checks"] if row["layer"] == "reviewer")
    assert "reviewer" in reviewer["error"]
    assert cli.main(command) == 0
    assert f"connectivity=not_checked\n    error={reviewer['error']}\n" in capsys.readouterr().out


def test_cli_theme_and_ergonomic_commands_json_cleanliness(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    assert cli.main(["--home", str(tmp_path), "ui", "theme", "show", "--json"]) == 0
    show_raw = capsys.readouterr().out
    assert not _ANSI_RE.search(show_raw)
    assert json.loads(show_raw)["concept"] == "convergent-prism"

    assert cli.main(["--home", str(tmp_path), "ui", "theme", "banner"]) == 0
    banner_raw = capsys.readouterr().out
    assert banner_raw.strip() == brand.GLYPH_COMPACT_ASCII and not _CONTROL_RE.search(banner_raw)

    # Top-level doctor and ui resume stay JSON-clean
    assert cli.main(["--home", str(tmp_path), "doctor", "--json"]) == 0
    doctor_raw = capsys.readouterr().out
    assert not _ANSI_RE.search(doctor_raw)
    assert json.loads(doctor_raw)["projects_count"] == 0
    assert json.loads(doctor_raw)["theme"] == "obsidian"

    assert cli.main(["--home", str(tmp_path), "ui", "resume", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["sessions"] == []

    assert cli.main(["--home", str(tmp_path), "ui", "terminal", "-p", "/status"]) == 0
    tui_one_shot = capsys.readouterr().out
    assert not _CONTROL_RE.search(tui_one_shot)
    assert "Native session" in tui_one_shot and "turns=off" in tui_one_shot

    with pytest.raises(SystemExit) as exc_info:
        cli.main([])
    assert exc_info.value.code == 2


@pytest.fixture
def multi_leaf_autopilot_run():
    context = "Check the training input and record whether the baseline is reproducible.\n" * 90
    source = "def estimate_rate(samples):\n    return sum(samples) / len(samples)\n" * 80
    evidence = "Échantillon: baseline=410.2 ms, candidate=396.8 ms, samples=64\n" * 80
    excerpt = "Step metrics shifted after warmup. Compare steady-state medians and variance.\n" * 95
    paths = [f"root/specialist-{index}/review" for index in range(12)]
    return {
        "run_id": "0123456789abcdef",
        "project": "demo",
        "workflow": {"preset": "evidence-report", "id": "review", "version": "1"},
        "round": 1,
        "status": "awaiting_acceptance",
        "fencing_epoch": 12,
        "leaves": [{"path": path} for path in paths],
        "initial_context": {
            "goal": "Compare training latency",
            "context_files": [{"source": "review.md", "text": context}],
            "source_excerpts": [{
                "path": "measure.py", "start_line": 1, "end_line": 160,
                "source_commit": "a" * 40, "file_sha256": "b" * 64, "text": source,
            }],
            "evidence_files": [{"name": "trials.log", "size": len(evidence.encode()), "sha256": "c" * 64, "text": evidence}],
        },
        "node_states": {
            path: {
                "status": "completed", "last_run_id": f"leaf-{index}", "output_sha256": "d" * 64,
                "response_excerpt": f"Révision du spécialiste {index}\n{excerpt}",
            }
            for index, path in enumerate(paths)
        },
    }


@pytest.mark.parametrize(("operation", "entry_point", "arguments"), [
    ("start", "start_run", ["--profile", "demo"]),
    ("status", "inspect_run", ["0123456789abcdef"]),
    ("advance", "advance_run", ["0123456789abcdef"]),
    ("decide", "decide_run", ["0123456789abcdef", "approve"]),
])
def test_autopilot_compact_stdout_bytes(
    operation, entry_point, arguments, multi_leaf_autopilot_run, monkeypatch, tmp_path, capsys, record_property,
):
    run = multi_leaf_autopilot_run
    State(tmp_path)
    monkeypatch.setattr(engine, entry_point, lambda *args, **kwargs: run)
    argv = ["--home", str(tmp_path), "run", operation, *arguments]
    expected_full = json.dumps(run, ensure_ascii=False, indent=2) + "\n"
    assert cli.main(argv) == 0
    assert capsys.readouterr().out == expected_full
    assert cli.main([*argv, "--format", "json", "--compact"]) == 0
    compact_text = capsys.readouterr().out
    full_bytes, compact_bytes = len(expected_full.encode("utf-8")), len(compact_text.encode("utf-8"))
    record_property("full_json_bytes", full_bytes)
    record_property("compact_json_bytes", compact_bytes)
    assert compact_bytes < full_bytes / 4
    _assert_compact_run_handles(run, json.loads(compact_text))
    assert cli.main(argv) == 0
    assert capsys.readouterr().out == expected_full


def _assert_compact_run_handles(run, compact):
    assert compact.keys() == run.keys()
    assert compact["fencing_epoch"] == run["fencing_epoch"]
    context = compact["initial_context"]
    original = run["initial_context"]
    assert context["goal"] == original["goal"]
    for field in ("context_files", "source_excerpts", "evidence_files"):
        full = original[field][0]
        handle = context[field][0]
        assert handle["omitted"] is True and handle["identity_kind"] == "frozen_input"
        assert "text" not in handle
        assert {key: handle[key] for key in full if key != "text"} == {
            key: value for key, value in full.items() if key != "text"
        }
        size = handle["size"] if field == "evidence_files" else handle["text_bytes"]
        assert size == len(full["text"].encode("utf-8"))
    for path, node in compact["node_states"].items():
        original = run["node_states"][path]
        assert node["response_excerpt"] == {
            "omitted": True, "identity_kind": "display_excerpt",
            "excerpt_bytes": len(original["response_excerpt"].encode("utf-8")),
            "last_run_id": original["last_run_id"], "output_sha256": original["output_sha256"],
        }


def test_autopilot_full_decision_id_and_human_mutation_output(multi_leaf_autopilot_run, monkeypatch, tmp_path, capsys):
    decision_id = "12345678abcdef00"
    decision = {
        "decision_id": decision_id, "short_node": "final_accept", "phase": "after", "summary": "Review result",
        "options": ["approve", "revise", "abort"],
    }
    run = {**multi_leaf_autopilot_run, "pending_decision": decision}
    assert f"decision={decision_id}" in engine.format_event_line({
        "event": "decision_required", "details": {"decision_id": decision_id},
    })
    snapshot = {
        "run_id": run["run_id"],
        "workflow": "evidence-report",
        "status": run["status"],
        "phase": "awaiting_final_acceptance",
        "round": 1,
        "max_rounds": 1,
        "mode": "text-only",
        "max_concurrency": 1,
        "completed_leaves": 12,
        "total_leaves": 12,
        "elapsed_seconds": 1.0,
        "pending_gate": decision,
        "permitted_actions": ["approve", "revise", "abort"],
    }
    assert f"decision_id={decision_id}" in _tui_progress.format_autopilot_panel_text(snapshot)

    def decide(_state, _run_id, _action, options, **_kwargs):
        assert options.expected_decision_id == decision_id
        return run

    monkeypatch.setattr(engine, "decide_run", decide)
    monkeypatch.setattr(engine, "stop_run", lambda *args, **kwargs: {**run, "status": "stopped"})
    prefix = ["--home", str(tmp_path), "run"]
    decide_args = [*prefix, "decide", run["run_id"], "approve", "--decision-id", decision_id, "--format", "human"]
    assert cli.main(decide_args) == 0
    assert f"Decision ID: {decision_id}" in capsys.readouterr().out
    assert cli.main([*decide_args, "--compact"]) == 2
    assert "--compact requires --format json" in capsys.readouterr().err
    assert cli.main([*prefix, "stop", run["run_id"], "--format", "human"]) == 0
    assert "status=stopped" in capsys.readouterr().out


@pytest.mark.parametrize("args", [["status", "a" * 16], ["show", "a" * 16], ["list"], ["events", "a" * 16], ["handoff", "list", "a" * 16]])
def test_autopilot_reads_leave_missing_home_untouched(tmp_path, capsys, args):
    home = tmp_path / "missing-home"
    assert cli.main(["--home", str(home), "run", *args]) == 2
    assert capsys.readouterr().err
    assert not home.exists()


def test_autopilot_init_valid_yaml_exclusive_output_and_no_state(tmp_path, capsys):
    home = tmp_path / "unused-home"
    prefix = ["--home", str(home), "run", "init"]
    assert cli.main(prefix) == 0
    stdout = capsys.readouterr().out
    config = profiles.parse_config_bytes(stdout.encode(), ".yaml", require_goal=True)
    assert config["workflow"] == "training-optimization-loop"

    path = tmp_path / "starter.yaml"
    command = [*prefix, "--workflow", "engineering-review", "--out", str(path)]
    assert cli.main(command) == 0
    assert capsys.readouterr().out == ""
    created = path.read_bytes()
    assert profiles.load_config_file(path, require_goal=True)["workflow"] == "engineering-review"
    assert cli.main(command) == 2
    assert "Refusing to overwrite existing config" in capsys.readouterr().err
    assert path.read_bytes() == created
    assert cli.main([*prefix, "--workflow", "unknown-preset"]) == 2
    assert "Unknown workflow preset" in capsys.readouterr().err
    assert set(tmp_path.iterdir()) == {path}


@pytest.mark.parametrize(("operation", "entry_point", "tail", "expected"), [
    ("export", "export_execution_handoff", ["--kind", "training-experiment"], "Handoff ho-sample"),
    ("list", "list_handoffs", [], "Recorded handoffs: 1"),
    ("inspect", "inspect_handoff", ["ho-sample"], "Handoff ho-sample"),
    ("attach-evidence", "attach_execution_evidence",
     ["ho-sample", "--correctness", "failed", "--evidence-file", "evidence.log"], "Recorded evidence sample"),
    ("verify", "verify_evidence_packet", [], "Attested Autopilot JSON evidence sample: failed (0/1 files verified)"),
])
def test_autopilot_handoff_human_format_and_default_json(
    operation, entry_point, tail, expected, monkeypatch, tmp_path, capsys,
):
    State(tmp_path)
    record = {
        "handoff_id": "ho-sample", "handoff_kind": "training-experiment", "evidence_id": "sample",
        "path": "record.json", "evidence_files": ["evidence.log"], "verified": False,
        "status": "failed", "verified_files": 0, "file_count": 1,
    }
    result = [record] if operation == "list" else record
    monkeypatch.setattr(handoff, entry_point, lambda *args, **kwargs: result)
    target = "packet.json" if operation == "verify" else "0123456789abcdef"
    argv = ["--home", str(tmp_path), "run", "handoff", operation, target, *tail]
    code = int(operation == "verify")
    expected_json = {"schema_version": 1, "handoffs": result} if operation == "list" else result
    if operation == "verify":
        expected_json = {**record, "handoff_format": "attested-autopilot-json"}
    assert cli.main(argv) == code
    assert capsys.readouterr().out == json.dumps(expected_json, ensure_ascii=False, indent=2) + "\n"
    assert cli.main([*argv, "--format", "human"]) == code
    assert expected in capsys.readouterr().out


def test_session_observation_distinguishes_missing_records_from_turn_limit(tmp_path, monkeypatch):
    state, _ = create_agent_project(tmp_path)
    with pytest.raises(agent_sources.RunNotFound):
        run_inspection.output(state, "demo", "missing")
    with pytest.raises(agent_sources.RunNotFound):
        session_records.inspect_session(state, "demo", "missing")

    monkeypatch.setattr(session_records, "_MAX_SESSION_TURNS", 1)
    for ident in ("first", "second"):
        run_records._store(state, {"id": ident, "project": "demo", "session": {"id": "first"}})
    with pytest.raises(session_records.ObservationLimitError, match="1-turn observation limit"):
        session_records.inspect_session(state, "demo", "first")


def test_ui_resume_uses_the_original_native_session_id(
    native_session_case,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    state, _, config, runs = native_session_case
    started = runs.run_agent(
        state, "demo", "implementer", "Save a session to display",
        timeout=10, session_intent="ui-resume-test", expected_revision=state.project("demo")["revision"],
        codex_config=config,
    )
    assert started["status"] == "succeeded"
    session_id = started["id"]
    assert session_records.sessions(state, "demo")["sessions"][0]["id"] == session_id

    argv = ["--home", str(state.root), "ui"]
    assert cli.main([*argv, "resume", "--project", "demo"]) == 0
    displayed = capsys.readouterr().out
    session = tui.TuiSession(state, tui.TuiLaunchConfig(project="demo"), color=False)
    terminal_list = session.handle_line("/session list")

    launches: list[tui.TuiLaunchConfig] = []

    def capture_launch(_state, launch):
        launches.append(launch)
        return 0

    monkeypatch.setattr(ui_cli, "run_tui", capture_launch)
    assert cli.main([*argv, "terminal", "--project", "demo", "--continue"]) == 0
    assert [launch.native_session for launch in launches] == [session_id]
    assert f"  - {session_id} role=implementer status=succeeded" in displayed
    assert f"  - {session_id} role=implementer status=succeeded" in terminal_list.output


def test_web_ui_metadata_brand_assets_and_auth_boundaries(tmp_path: Path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from ergora.interfaces.http.web import create_app

    token = secrets.token_hex(16)
    client = TestClient(create_app(tmp_path, auth_token=token), base_url="http://127.0.0.1")

    # Unauthenticated /api/ui/* returns 401; Bearer token succeeds; cross-site Origin returns 403
    assert client.get("/api/ui/brand").status_code == 401
    auth = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/ui/brand", headers={**auth, "Origin": "https://evil.example"}).status_code == 403

    fav = client.get("/assets/favicon.svg")
    assert fav.status_code == 200 and "#0D0F12" in fav.text and "#F8FAFC" in fav.text

    anim_svg = client.get("/assets/brand-animated.svg")
    assert anim_svg.status_code == 200 and "prefers-reduced-motion: reduce" in anim_svg.text

    brand_resp = client.get("/api/ui/brand", headers=auth)
    assert brand_resp.status_code == 200
    assert brand_resp.json()["concept"] == "convergent-prism"

    # Retired phantom keybindings API returns 404
    assert client.get("/api/ui/keybindings", headers=auth).status_code == 404


def test_advisory_card_only_rendered_card_arms_confirm_and_suppresses_malformed_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """P1-2, P1-3 & P2-17: Unseen cards never arm /card confirm; decline clears arming; malformed input_required suppresses."""
    from ergora.interfaces.tui._advisory_card import build_advisory_card

    state, _ = create_agent_project(tmp_path)
    run_id = "0123456789abcdef"
    gate_a = {
        "schema_version": 1,
        "execution_authorized": False,
        "run_id": run_id,
        "project": "demo",
        "status": "awaiting_decision",
        "phase": "awaiting_checkpoint_before",
        "fence": {"fencing_epoch": 2, "latest_seq": 3, "manifest_digest": "m" * 64, "checkpoint_overdue": False, "stop_requested": False},
        "round": {"current": 1, "max": 2, "cursor": 0, "completed_leaves": 0, "total_leaves": 2},
        "permitted_actions": ["approve", "abort", "inspect", "stop"],
        "input_required_actions": {},
        "pending_gate": {
            "decision_id": "dec1111111111111",
            "kind": "node_checkpoint",
            "node": "root/flow/map",
            "short_node": "flow/map",
            "phase": "before",
            "round": 1,
            "options": ["approve", "abort"],
        },
        "remaining_grants": {},
        "external_operations_summary": {"total": 0, "unknown_count": 0},
    }
    gate_b = {
        **gate_a,
        "fence": {**gate_a["fence"], "fencing_epoch": 3, "latest_seq": 4},
        "pending_gate": {**gate_a["pending_gate"], "decision_id": "dec2222222222222"},
    }

    # P2-17: missing or malformed input_required_actions must suppress dispatch; valid {} allows it
    ok_card = build_advisory_card(gate_a)
    assert ok_card is not None and ok_card.dispatch_suppressed is False
    missing_req = build_advisory_card({k: v for k, v in gate_a.items() if k != "input_required_actions"})
    assert missing_req is not None and missing_req.dispatch_suppressed is True
    bad_req = build_advisory_card({**gate_a, "input_required_actions": ["approve"]})
    assert bad_req is not None and bad_req.dispatch_suppressed is True

    current_proj = [gate_a]
    decide_calls: list[Any] = []
    monkeypatch.setattr(engine, "project_session_next", lambda _s, _r, **_kw: current_proj[0])
    monkeypatch.setattr(engine, "inspect_run", lambda _s, _r: {"run_id": run_id, "project": "demo", "status": "awaiting_decision", "round": 1, "leaves": [], "node_states": {}, "config": {"budget": {"max_rounds": 2}}})
    monkeypatch.setattr(engine, "read_run_events", lambda _s, _r, **_kw: {"events": [], "last_seq": 0, "latest_seq": 0, "total_events": 0})
    monkeypatch.setattr(engine, "decide_run", lambda _s, rid, act, opts=None: decide_calls.append((rid, act, opts)) or {"run_id": rid, "status": "running"})

    session = tui.TuiSession(state, tui.TuiLaunchConfig(project="demo", run_id=run_id), color=False)
    assert session.handle_line("/card show").status == "ok"

    # External transition changes gate_a -> gate_b; double /card confirm MUST fail BOTH times!
    current_proj[0] = gate_b
    first_confirm = session.handle_line("/card confirm")
    assert first_confirm.status == "error" and "changed" in first_confirm.output.lower()
    second_confirm = session.handle_line("/card confirm")
    assert second_confirm.status == "error" and "/card show" in second_confirm.output
    assert decide_calls == []

    # /card decline followed by /card confirm must also be rejected (decline never arms confirm)
    assert session.handle_line("/card decline not now").status == "ok"
    assert session.handle_line("/card confirm").status == "error"
    assert decide_calls == []

    # Explicit /card show arms exactly one confirm passing expected_epoch, then disarms after consumption
    assert session.handle_line("/card show").status == "ok"
    confirmed = session.handle_line("/card confirm")
    assert confirmed.status == "ok" and len(decide_calls) == 1
    assert decide_calls[0][2].expected_epoch == 3
    assert decide_calls[0][2].expected_decision_id == "dec2222222222222"
    assert session.handle_line("/card confirm").status == "error"


def test_non_tty_piped_session_start_cannot_self_grant_native_turns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """P1-4: Piped /session start in non-TTY without --enable-turns must never trigger backend execution."""
    state, _ = create_agent_project(tmp_path)
    called: list[str] = []
    monkeypatch.setattr(agent_runs, "run_agent", lambda *a, **kw: called.append("run_agent"))

    inp = io.StringIO("/session start implementer\nhello from pipe\n/exit\n")
    out = io.StringIO()
    rc = tui.run_tui(state, tui.TuiLaunchConfig(project="demo"), stdin=inp, stdout=out)
    assert rc == 0
    assert called == []
    assert "--enable-turns" in out.getvalue()


def test_cli_and_tui_reject_blank_selectors_and_ctrl_o_removed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
    """P1-5 & P2-22: Reject blank selector flags and confirm dead Ctrl+O / verbose_transcript removed."""
    state, _ = create_agent_project(tmp_path)
    base = ["--home", str(state.root), "ui", "terminal", "--project", "demo"]
    for bad_args in (
        [*base, "-r", ""],
        [*base, "--native-session", "   "],
        [*base, "--supervisor-session", ""],
        [*base, "--run", ""],
        [*base, "--agent-role", "  "],
        [*base, "-r", "", "--continue"],
    ):
        rc = cli.main(bad_args)
        assert rc != 0
        assert capsys.readouterr().err.strip()

    for bad_cfg in (
        tui.TuiLaunchConfig(project="demo", native_session=""),
        tui.TuiLaunchConfig(project="demo", supervisor_session="  "),
        tui.TuiLaunchConfig(project="demo", run_id=""),
        tui.TuiLaunchConfig(project="demo", agent_role=" "),
    ):
        with pytest.raises(ValueError):
            tui.TuiSession(state, bad_cfg, color=False)

    session = tui.TuiSession(state, tui.TuiLaunchConfig(project="demo"), color=False)
    assert not hasattr(session, "verbose_transcript")
    assert "Ctrl+O" not in tui.format_tui_shortcuts()


def test_continue_resolves_most_recent_turn_across_more_than_50_sessions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """P1-6: --continue finds the true most recent turn across >50 sessions without a 50-root cap."""
    state, _ = create_agent_project(tmp_path)
    sids = [f"{i:032x}" for i in range(1, 53)]
    for sid in sids:
        run_records._store(state, {"id": sid, "project": "demo", "session": {"id": sid, "parent_run": None, "ordinal": 0}})
    # Session #1 gets the newest continuation turn (highest SQLite rowid)
    newest_turn = "f" * 32
    run_records._store(state, {"id": newest_turn, "project": "demo", "session": {"id": sids[0], "parent_run": sids[0], "ordinal": 1}})

    monkeypatch.setattr(
        session_records,
        "inspect_session",
        lambda _s, proj, sid, **_kw: {"id": sid, "project": proj, "latest_run": newest_turn if sid == sids[0] else sid, "can_continue": True},
    )
    assert ui_cli._latest_native_session_id(state, "demo") == sids[0]


def test_concurrent_stop_turn_no_deadlock_and_busy_stop_allowed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """P1-7: Concurrent /stop turn during active turn must not deadlock; _is_stop_line allows busy /stop."""
    state, _ = create_agent_project(tmp_path)
    started = threading.Event()
    release = threading.Event()
    stop_calls: list[dict[str, Any]] = []

    def blocking_run_agent(_state, project_id, role, prompt, *, timeout, session_intent, expected_revision):
        started.set()
        release.wait(timeout=5.0)
        return {
            "id": "c" * 32,
            "project": project_id,
            "status": "cancelled",
            "execution_stopped": True,
            "session": {"id": "c" * 32, "parent_run": None, "ordinal": 0},
        }

    def fake_stop(_state, project_id, session_id, run_id, *, intent_id):
        stop_calls.append({"project_id": project_id, "session_id": session_id, "run_id": run_id, "intent_id": intent_id})
        release.set()
        return {"notification": "sent", "run": {"status": "cancelled", "execution_stopped": True}}

    monkeypatch.setattr(agent_runs, "run_agent", blocking_run_agent)
    monkeypatch.setattr(session_dispatch, "stop_session", fake_stop)
    monkeypatch.setattr(run_inspection, "output", lambda *a, **kw: {"result": {"available": False, "reason": "cancelled"}, "streams": {}})

    session = tui.TuiSession(
        state, tui.TuiLaunchConfig(project="demo", agent_role="implementer", allow_agent_turns=True), color=False,
    )
    holder: dict[str, Any] = {}
    t = threading.Thread(target=lambda: holder.setdefault("res", session.handle_line("Run long turn")))
    t.start()
    assert started.wait(timeout=3.0)

    # Must NOT deadlock when /stop turn runs concurrently while turn is active!
    stop_res = session.handle_line("/stop turn")
    assert stop_res.status == "ok"
    t.join(timeout=3.0)
    assert not t.is_alive()
    assert len(stop_calls) == 1
    assert tui._is_stop_line("/stop run reason") is True
    assert tui._is_stop_line("/stop turn") is True
    assert tui._is_stop_line("/status") is False


def test_interrupt_during_pre_dispatch_setup_aborts_before_backend_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """P1-8: Interrupting during pre-dispatch setup aborts before calling run_agent/continue_session."""
    state, _ = create_agent_project(tmp_path)
    in_setup = threading.Event()
    resume_setup = threading.Event()
    dispatched: list[str] = []
    real_project = state.project

    def slow_project(project_id: str):
        in_setup.set()
        resume_setup.wait(timeout=5.0)
        return real_project(project_id)

    monkeypatch.setattr(state, "project", slow_project)
    monkeypatch.setattr(agent_runs, "run_agent", lambda *a, **kw: dispatched.append("run_agent"))

    session = tui.TuiSession(
        state, tui.TuiLaunchConfig(project="demo", agent_role="implementer", allow_agent_turns=True), color=False,
    )
    session.begin_foreground_command("Prompt cancelled in setup")
    holder: dict[str, Any] = {}
    t = threading.Thread(target=lambda: holder.setdefault("res", session.handle_line("Prompt cancelled in setup")))
    t.start()
    assert in_setup.wait(timeout=3.0)

    notice = session.request_foreground_interrupt()
    assert "pending native turn" in notice.lower() or "latched" in notice.lower()
    resume_setup.set()
    t.join(timeout=3.0)
    assert not t.is_alive()
    assert dispatched == []
    assert holder["res"].status == "cancelled"


def test_stop_turn_targets_attached_session_not_detached_or_previous_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """P1-9: /stop turn targets active/attached session B, never stale session A; detach clears STOP target."""
    state, _ = create_agent_project(tmp_path)
    sid_a, run_a = "1" * 32, "2" * 32
    sid_b, run_b = "3" * 32, "4" * 32
    infos = {
        sid_a: {"id": sid_a, "project": "demo", "repo": str(tmp_path), "role": "implementer", "binding": {"tool": "codex"}, "sandbox": "workspace-write", "latest_run": run_a, "status": "succeeded", "can_continue": True},
        sid_b: {"id": sid_b, "project": "demo", "repo": str(tmp_path), "role": "implementer", "binding": {"tool": "codex"}, "sandbox": "workspace-write", "latest_run": run_b, "status": "running", "can_continue": False},
    }
    monkeypatch.setattr(session_records, "inspect_session", lambda _s, _p, sid, **_kw: dict(infos[sid]))
    monkeypatch.setattr(run_inspection, "output", lambda *a, **kw: {"result": {"available": True, "text": "ok"}, "streams": {}})
    monkeypatch.setattr(
        session_dispatch,
        "continue_session",
        lambda _s, proj, sid, parent, prompt, **kw: {
            "id": continuations.continuation_run_id(sid, kw["intent_id"]),
            "project": proj,
            "status": "succeeded",
            "execution_stopped": True,
            "session": {"id": sid, "parent_run": parent, "ordinal": 1},
        },
    )
    stopped: list[tuple[str, str]] = []
    monkeypatch.setattr(
        session_dispatch,
        "stop_session",
        lambda _s, _p, sid, rid, **_kw: stopped.append((sid, rid)) or {"notification": "sent", "run": {"status": "cancelled", "execution_stopped": True}},
    )

    session = tui.TuiSession(
        state, tui.TuiLaunchConfig(project="demo", native_session=sid_a, allow_agent_turns=True), color=False, interactive=True,
    )
    assert session.handle_line("Turn on A").status == "ok"
    assert session.handle_line(f"/session attach {sid_b}").status == "ok"
    assert session.handle_line("/stop turn").status == "ok"
    assert stopped == [(sid_b, run_b)]

    # Detaching clears STOP target while preserving /session receipt history
    assert session.handle_line("/session detach").status == "ok"
    assert session.handle_line("/stop turn").status == "error"
    assert stopped == [(sid_b, run_b)]


def test_failed_autopilot_attach_and_birth_lookup_error_and_poll_cursor_switch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """P1-10, P1-12 & P2-19: Failed attach keeps old run; birth lookup error stays UNCERTAIN; cursor clears on switch fail."""
    from ergora.interfaces.tui import _tui_progress

    state, _ = create_agent_project(tmp_path)
    sup = supervisor.open_session(state, supervisor.OpenSessionOptions(session_id="sup-keep", project="demo"))
    assert sup["session_id"] == "sup-keep"
    runs_by_id = {
        "aaaaaaaaaaaaaaaa": {"run_id": "aaaaaaaaaaaaaaaa", "project": "demo", "status": "running", "round": 1, "leaves": [], "node_states": {}, "config": {"budget": {"max_rounds": 1}}},
        "bbbbbbbbbbbbbbbb": {"run_id": "bbbbbbbbbbbbbbbb", "project": "demo", "status": "running", "round": 1, "leaves": [], "node_states": {}, "config": {"budget": {"max_rounds": 1}}},
    }
    monkeypatch.setattr(engine, "inspect_run", lambda _s, rid: dict(runs_by_id[rid]))
    monkeypatch.setattr(engine, "read_run_events", lambda _s, _r, **_kw: {"events": [], "last_seq": 0, "latest_seq": 0, "total_events": 0})
    monkeypatch.setattr(engine, "project_session_next", lambda _s, rid, **_kw: {"run_id": rid, "project": "demo", "status": "running", "phase": "running", "round": {"current": 1, "max": 1, "completed_leaves": 0, "total_leaves": 0}, "fence": {"fencing_epoch": 1, "latest_seq": 0}, "permitted_actions": ["advance", "inspect", "stop"], "input_required_actions": {}, "remaining_grants": {}, "external_operations_summary": {"total": 0, "unknown_count": 0}})

    session = tui.TuiSession(
        state, tui.TuiLaunchConfig(project="demo", supervisor_session="sup-keep", run_id="aaaaaaaaaaaaaaaa"), color=False,
    )
    # P1-10: corrupt supervisor bind_run fails -> active_run_id remains run A!
    monkeypatch.setattr(supervisor, "bind_run", lambda *a, **kw: (_ for _ in ()).throw(ValueError("corrupt supervisor")))
    attach_err = session.handle_line("/autopilot attach bbbbbbbbbbbbbbbb")
    assert attach_err.status == "error"
    assert session.active_run_id == "aaaaaaaaaaaaaaaa"

    # P1-12: birth error + lookup I/O error -> UNCERTAIN and blocks blind retry until --fresh
    birth_session = tui.TuiSession(
        state, tui.TuiLaunchConfig(project="demo", agent_role="implementer", allow_agent_turns=True), color=False, interactive=True,
    )
    monkeypatch.setattr(agent_runs, "run_agent", lambda *a, **kw: (_ for _ in ()).throw(OSError("socket dropped")))
    monkeypatch.setattr(session_records, "sessions", lambda *a, **kw: (_ for _ in ()).throw(OSError("db busy")))
    first_try = birth_session.handle_line("Start uncertain birth")
    assert first_try.status == "error"
    assert "UNCERTAIN" in first_try.output
    assert "failed before recording session birth" not in first_try.output
    assert birth_session.uncertain_birth_intent is not None
    blocked_retry = birth_session.handle_line("Blind retry")
    assert blocked_retry.status == "error" and "uncertain" in blocked_retry.output.lower()
    assert birth_session.handle_line("/session start implementer --fresh").status == "ok"
    assert birth_session.uncertain_birth_intent is None

    # P2-19: AutopilotPollCursor clears cached run A on failed switch to run B
    cursor = _tui_progress.AutopilotPollCursor()
    _, snap_a = _tui_progress.fetch_live_autopilot_update(state, "aaaaaaaaaaaaaaaa", cursor)
    assert snap_a is not None and snap_a["run_id"] == "aaaaaaaaaaaaaaaa"

    fail_b = [True]

    def proj_with_fail(_s, rid, **_kw):
        if rid == "bbbbbbbbbbbbbbbb" and fail_b[0]:
            raise OSError("transient read error on B")
        return {"run_id": rid, "project": "demo", "status": "running", "phase": "running", "round": {"current": 1, "max": 1, "completed_leaves": 0, "total_leaves": 0}, "fence": {"fencing_epoch": 1, "latest_seq": 0}, "permitted_actions": ["advance"], "input_required_actions": {}, "remaining_grants": {}, "external_operations_summary": {"total": 0, "unknown_count": 0}}

    monkeypatch.setattr(engine, "project_session_next", proj_with_fail)
    _, err_b = _tui_progress.fetch_live_autopilot_update(state, "bbbbbbbbbbbbbbbb", cursor)
    assert err_b is not None and "error" in err_b
    assert cursor.cached_projection is None and cursor.run_id is None
    fail_b[0] = False
    _, ok_b = _tui_progress.fetch_live_autopilot_update(state, "bbbbbbbbbbbbbbbb", cursor)
    assert ok_b is not None and ok_b["run_id"] == "bbbbbbbbbbbbbbbb"


def test_real_native_turn_renders_verified_result_text_not_directory_path(native_session_case):
    """P1-11: End-to-end native turn via run_inspection.output renders verified answer text, never directory path."""
    state, _, config, runs = native_session_case
    started = runs.run_agent(
        state, "demo", "implementer", "Say hello cleanly",
        timeout=10, session_intent="real-output-render-test", expected_revision=state.project("demo")["revision"],
        codex_config=config,
    )
    assert started["status"] == "succeeded"
    session = tui.TuiSession(state, tui.TuiLaunchConfig(project="demo"), color=False)
    rendered = session._render_native_turn_output(started)
    assert str(state.root / "runs") not in rendered
    assert "cleanup=confirmed" in rendered
    inspected = run_inspection.output(state, "demo", started["id"])
    assert inspected["result"]["available"] is True
    assert inspected["result"]["text"].strip() in rendered


def test_round2_cockpit_safety_and_recovery_invariants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """Verify Round 2 fixes: P1-6 no fallback, P1-7 captured STOP, P1-9 binding generation/receipt, P1-12 sqlite/detach guard, P2-17 nested flags, P2 early shell cancel, P1-11 birth recovery answer, P1-5 ordering."""
    import sqlite3

    from ergora.configuration import projects as cfg_projects
    from ergora.interfaces.tui import _tui_session

    state, _ = create_agent_project(tmp_path)

    # 1. P1-5 ordering: blank selectors fail BEFORE reading project defaults or mutual exclusion
    with monkeypatch.context() as mp:
        mp.setattr(cfg_projects, "list_projects", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not read defaults")))
        rc = cli.main(["--home", str(state.root), "ui", "terminal", "-r", "", "-c"])
        assert rc != 0
        assert "non-empty" in capsys.readouterr().err

    # 2. P1-6: corrupted newest session fails immediately instead of redirecting to older session #51
    sids = [f"{i:032x}" for i in range(1, 53)]
    for sid in sids:
        run_records._store(state, {"id": sid, "project": "demo", "session": {"id": sid, "parent_run": None, "ordinal": 0}})
    newest_turn = "e" * 32
    run_records._store(state, {"id": newest_turn, "project": "demo", "session": {"id": sids[0], "parent_run": sids[0], "ordinal": 1}})
    with monkeypatch.context() as mp:
        def corrupt_newest(_s, proj, sid, **_kw):
            if sid == sids[0]:
                raise ValueError("corrupted result.txt on newest session")
            return {"id": sid, "project": proj, "latest_run": sid, "can_continue": True}
        mp.setattr(session_records, "inspect_session", corrupt_newest)
        with pytest.raises(ValueError, match="corrupted result.txt"):
            session_records.latest_active_session_id(state, "demo")

    # 3. P2-17 / P1-2: malformed nested required_flags suppresses without TypeError, and format error never arms card
    bad_nested = {
        "schema_version": 1,
        "run_id": "1111222233334444",
        "project": "demo",
        "status": "awaiting_decision",
        "phase": "awaiting_checkpoint_before",
        "fence": {"fencing_epoch": 1, "latest_seq": 1, "manifest_digest": "m" * 64, "checkpoint_overdue": False, "stop_requested": False},
        "round": {"current": 1, "max": 2, "completed_leaves": 0, "total_leaves": 1},
        "permitted_actions": ["approve", "revise", "abort", "inspect", "stop"],
        "input_required_actions": {"revise": {"required_flags": 12}},
        "pending_gate": {"decision_id": "dec1111111111111", "kind": "node_checkpoint", "node": "root/a", "short_node": "a", "phase": "before", "round": 1, "options": ["approve", "revise", "abort"]},
        "remaining_grants": {},
        "external_operations_summary": {"total": 0, "unknown_count": 0},
    }
    card_bad = _advisory_card.build_advisory_card(bad_nested)
    assert card_bad is not None and card_bad.dispatch_suppressed is True
    assert "SUPPRESSED" in _advisory_card.format_advisory_card(card_bad)

    with monkeypatch.context() as mp:
        good_proj = {**bad_nested, "input_required_actions": {}}
        mp.setattr(engine, "project_session_next", lambda *_a, **_kw: good_proj)
        mp.setattr(engine, "inspect_run", lambda *_a, **_kw: {"run_id": "1111222233334444", "project": "demo", "status": "awaiting_decision", "round": 1, "leaves": [], "node_states": {}, "config": {"budget": {"max_rounds": 1}}})
        mp.setattr(_tui_session, "format_advisory_card", lambda _c: (_ for _ in ()).throw(TypeError("render crash")))
        s_card = tui.TuiSession(state, tui.TuiLaunchConfig(project="demo", run_id="1111222233334444"), color=False)
        with pytest.raises(TypeError, match="render crash"):
            s_card.handle_line("/card show")
        assert s_card.last_advisory_card is None

    # 4. P1-7: captured urgent STOP targets run A even if /autopilot attach B finishes before execution
    with monkeypatch.context() as mp:
        runs_map = {
            "aaaaaaaaaaaaaaaa": {"run_id": "aaaaaaaaaaaaaaaa", "project": "demo", "status": "running", "round": 1, "leaves": [], "node_states": {}, "config": {"budget": {"max_rounds": 1}}},
            "bbbbbbbbbbbbbbbb": {"run_id": "bbbbbbbbbbbbbbbb", "project": "demo", "status": "running", "round": 1, "leaves": [], "node_states": {}, "config": {"budget": {"max_rounds": 1}}},
        }
        stopped_runs: list[str] = []
        mp.setattr(engine, "inspect_run", lambda _s, rid: dict(runs_map[rid]))
        mp.setattr(engine, "read_run_events", lambda _s, _r, **_kw: {"events": [], "last_seq": 0, "latest_seq": 0, "total_events": 0})
        mp.setattr(engine, "project_session_next", lambda _s, rid, **_kw: {"run_id": rid, "project": "demo", "status": "running", "phase": "running", "round": {"current": 1, "max": 1, "completed_leaves": 0, "total_leaves": 0}, "fence": {"fencing_epoch": 1, "latest_seq": 0}, "permitted_actions": ["stop"], "input_required_actions": {}, "remaining_grants": {}, "external_operations_summary": {"total": 0, "unknown_count": 0}})
        mp.setattr(engine, "stop_run", lambda _s, rid, **_kw: stopped_runs.append(rid) or {"run_id": rid, "status": "stopped"})
        s_stop = tui.TuiSession(state, tui.TuiLaunchConfig(project="demo", run_id="aaaaaaaaaaaaaaaa"), color=False)
        captured = s_stop.capture_stop_target("/stop run urgent")
        assert s_stop.handle_line("/autopilot attach bbbbbbbbbbbbbbbb").status == "ok"
        assert s_stop.active_run_id == "bbbbbbbbbbbbbbbb"
        res_stop = s_stop.execute_captured_stop(captured)
        assert res_stop.status == "ok"
        assert stopped_runs == ["aaaaaaaaaaaaaaaa"]

    # 5. P2 early !shell cancellation aborts before spawning subprocess
    marker = tmp_path / "should_not_exist.txt"
    s_shell = tui.TuiSession(state, tui.TuiLaunchConfig(project="demo", allow_shell=True), color=False)
    cmd = f"!touch {marker}"
    s_shell.begin_foreground_command(cmd)
    s_shell.request_foreground_interrupt()
    shell_res = s_shell.handle_line(cmd)
    assert shell_res.status == "cancelled"
    assert not marker.exists()

    # 6. P1-9, P1-11 & P1-12: receipt doesn't override attached B, late birth doesn't reattach after detach,
    #    sqlite3.OperationalError keeps uncertain_birth_intent armed across detach/attach, and birth recovery renders verified answer
    sid_a, sid_b = "a" * 32, "b" * 32
    with monkeypatch.context() as mp:
        infos = {
            sid_a: {"id": sid_a, "project": "demo", "repo": str(tmp_path), "role": "implementer", "binding": {"tool": "codex"}, "sandbox": "workspace-write", "latest_run": sid_a, "status": "succeeded", "can_continue": True, "turns": [{"id": sid_a, "project": "demo", "status": "succeeded", "execution_stopped": True, "session": {"id": sid_a, "parent_run": None, "ordinal": 0}}]},
            sid_b: {"id": sid_b, "project": "demo", "repo": str(tmp_path), "role": "implementer", "binding": {"tool": "codex"}, "sandbox": "workspace-write", "latest_run": sid_b, "status": "running", "can_continue": False, "turns": [{"id": sid_b, "project": "demo", "status": "running", "execution_stopped": False, "session": {"id": sid_b, "parent_run": None, "ordinal": 0}}]},
        }
        mp.setattr(session_records, "inspect_session", lambda _s, _p, sid, **_kw: dict(infos[sid]))
        mp.setattr(run_inspection, "output", lambda _s, _p, rid: {"id": rid, "status": "succeeded", "streams": {}, "result": {"available": True, "text": f"verified answer for {rid[:8]}"}})
        mp.setattr(agent_runs, "run_agent", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("dropped birth reply")))
        mp.setattr(session_records, "sessions", lambda *_a, **_kw: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")))

        s_unc = tui.TuiSession(state, tui.TuiLaunchConfig(project="demo", agent_role="implementer", allow_agent_turns=True), color=False, interactive=True)
        res_u = s_unc.handle_line("Start birth with sqlite fail")
        assert res_u.status == "error" and "UNCERTAIN" in res_u.output
        assert s_unc.uncertain_birth_intent is not None
        # Detach and attach B must NOT clear uncertain_birth_intent!
        assert s_unc.handle_line("/session detach").status == "ok"
        assert s_unc.uncertain_birth_intent is not None
        assert s_unc.handle_line("/stop detach").status == "ok"
        assert s_unc.uncertain_birth_intent is not None
        assert s_unc.handle_line(f"/session attach {sid_b}").status == "ok"
        assert s_unc.uncertain_birth_intent is not None
        assert s_unc.handle_line("/session start implementer").status == "error"

        # Now birth lookup succeeds: /session receipt reconciles & renders verified answer WITHOUT overwriting attached B!
        mp.setattr(session_records, "sessions", lambda *_a, **_kw: {"sessions": [infos[sid_a]]})
        rec_res = s_unc.handle_line("/session receipt")
        assert rec_res.status == "ok"
        assert f"verified answer for {sid_a[:8]}" in rec_res.output
        assert s_unc.uncertain_birth_intent is None
        assert s_unc.native_session_id == sid_b  # Did NOT overwrite attached session B!

        # Direct lost-birth-reply recovery with successful lookup also renders verified answer
        s_rec = tui.TuiSession(state, tui.TuiLaunchConfig(project="demo", agent_role="implementer", allow_agent_turns=True), color=False, interactive=True)
        rec_birth = s_rec.handle_line("Lost birth reply recovered")
        assert rec_birth.status == "ok"
        assert f"verified answer for {sid_a[:8]}" in rec_birth.output

        # Late birth completion after /stop detach must NOT re-attach the detached session
        birth_started = threading.Event()
        birth_release = threading.Event()

        def slow_birth(*_a, **_kw):
            birth_started.set()
            birth_release.wait(timeout=5.0)
            return {"id": sid_a, "project": "demo", "status": "succeeded", "execution_stopped": True, "session": {"id": sid_a, "parent_run": None, "ordinal": 0}}

        mp.setattr(agent_runs, "run_agent", slow_birth)
        s_late = tui.TuiSession(state, tui.TuiLaunchConfig(project="demo", agent_role="implementer", allow_agent_turns=True), color=False, interactive=True)
        holder: dict[str, Any] = {}
        t = threading.Thread(target=lambda: holder.setdefault("res", s_late.handle_line("Slow birth")))
        t.start()
        assert birth_started.wait(timeout=3.0)
        assert s_late.handle_line("/stop detach").status == "ok"
        birth_release.set()
        t.join(timeout=3.0)
        assert s_late.native_session_id is None
        assert s_late.last_turn_intent is not None


def test_round3_captured_stop_birth_recovery_and_reconciliation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify Round 3 fixes: unbound /stop run rejected, pending->active op_id STOP, birth recovery never shows latest_run, and /session receipt reconciles uncertain birth after continuing B."""
    import sqlite3

    state, _ = create_agent_project(tmp_path)

    # 1. P1-7: captured /stop run when unbound (None) must NOT stop newly attached run B
    with monkeypatch.context() as mp:
        run_b = {"run_id": "bbbbbbbbbbbbbbbb", "project": "demo", "status": "running", "round": 1, "leaves": [], "node_states": {}, "config": {"budget": {"max_rounds": 1}}}
        stopped_runs: list[str] = []
        mp.setattr(engine, "inspect_run", lambda _s, rid: dict(run_b))
        mp.setattr(engine, "read_run_events", lambda _s, _r, **_kw: {"events": [], "last_seq": 0, "latest_seq": 0, "total_events": 0})
        mp.setattr(engine, "project_session_next", lambda _s, rid, **_kw: {"run_id": rid, "project": "demo", "status": "running", "phase": "running", "round": {"current": 1, "max": 1, "completed_leaves": 0, "total_leaves": 0}, "fence": {"fencing_epoch": 1, "latest_seq": 0}, "permitted_actions": ["stop"], "input_required_actions": {}, "remaining_grants": {}, "external_operations_summary": {"total": 0, "unknown_count": 0}})
        mp.setattr(engine, "stop_run", lambda _s, rid, **_kw: stopped_runs.append(rid) or {"run_id": rid, "status": "stopped"})
        s_unbound = tui.TuiSession(state, tui.TuiLaunchConfig(project="demo"), color=False)
        captured_none = s_unbound.capture_stop_target("/stop run")
        assert captured_none.run_id is None
        assert s_unbound.handle_line("/autopilot attach bbbbbbbbbbbbbbbb").status == "ok"
        res_none = s_unbound.execute_captured_stop(captured_none)
        assert res_none.status == "error"
        assert stopped_runs == []

    # 2. P1 pending-turn STOP: captured during pending_turn still cancels same op after it starts running
    with monkeypatch.context() as mp:
        started = threading.Event()
        release = threading.Event()
        stop_calls: list[dict[str, Any]] = []

        def blocking_birth(_s, proj, role, prompt, *, timeout, session_intent, expected_revision):
            started.set()
            release.wait(timeout=5.0)
            return {"id": "c" * 32, "project": proj, "status": "cancelled", "execution_stopped": True, "session": {"id": "c" * 32, "parent_run": None, "ordinal": 0}}

        def fake_stop(_s, proj, sid, rid, *, intent_id):
            stop_calls.append({"proj": proj, "sid": sid, "rid": rid, "intent_id": intent_id})
            release.set()
            return {"notification": "sent", "run": {"status": "cancelled", "execution_stopped": True}}

        mp.setattr(agent_runs, "run_agent", blocking_birth)
        mp.setattr(session_dispatch, "stop_session", fake_stop)
        mp.setattr(run_inspection, "output", lambda *_a, **_kw: {"result": {"available": False, "reason": "cancelled"}, "streams": {}})
        s_pend = tui.TuiSession(state, tui.TuiLaunchConfig(project="demo", agent_role="implementer", allow_agent_turns=True), color=False)
        s_pend.begin_foreground_command("Run pending turn")
        captured_turn = s_pend.capture_stop_target("/stop turn")
        assert captured_turn.active_op_kind == "pending_turn" and captured_turn.active_op_id > 0

        holder: dict[str, Any] = {}
        t = threading.Thread(target=lambda: holder.setdefault("res", s_pend.handle_line("Run pending turn")))
        t.start()
        assert started.wait(timeout=3.0)
        # Deliver captured STOP now that op transitioned pending_turn -> native_turn
        stop_res = s_pend.execute_captured_stop(captured_turn)
        assert stop_res.status == "ok"
        t.join(timeout=3.0)
        assert not t.is_alive()
        assert len(stop_calls) == 1
        assert holder["res"].status == "cancelled"

    # 3. P1-11: birth recovery on OSError/OperationalError NEVER substitutes latest_run (turn 2)
    sid_a, turn2_a = "a" * 32, "2" * 32
    born_a = {"id": sid_a, "project": "demo", "repo": str(tmp_path), "role": "implementer", "binding": {"tool": "codex"}, "sandbox": "workspace-write", "latest_run": turn2_a, "status": "succeeded", "can_continue": True}
    with monkeypatch.context() as mp:
        output_calls: list[str] = []
        mp.setattr(agent_runs, "run_agent", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("dropped reply")))
        mp.setattr(session_records, "sessions", lambda *_a, **_kw: {"sessions": [born_a]})
        mp.setattr(session_records, "inspect_session", lambda *_a, **_kw: (_ for _ in ()).throw(sqlite3.OperationalError("db locked")))
        mp.setattr(run_inspection, "output", lambda _s, _p, rid: output_calls.append(rid) or {"result": {"available": True, "text": "TURN 2 SHOULD NOT APPEAR"}, "streams": {}})
        s_birth = tui.TuiSession(state, tui.TuiLaunchConfig(project="demo", agent_role="implementer", allow_agent_turns=True), color=False, interactive=True)
        rec = s_birth.handle_line("Birth with detail read error")
        assert rec.status == "error"
        assert "verified output unavailable" in rec.output
        assert "TURN 2 SHOULD NOT APPEAR" not in rec.output
        assert turn2_a not in output_calls

    # 4. P2-12: /session receipt still reconciles retained uncertain_birth_intent after continuing B overwrites last_turn_intent
    sid_b = "b" * 32
    info_b = {"id": sid_b, "project": "demo", "repo": str(tmp_path), "role": "implementer", "binding": {"tool": "codex"}, "sandbox": "workspace-write", "latest_run": sid_b, "status": "succeeded", "can_continue": True, "turns": [{"id": sid_b, "project": "demo", "status": "succeeded", "execution_stopped": True, "session": {"id": sid_b, "parent_run": None, "ordinal": 0}}]}
    info_a = {**born_a, "turns": [{"id": sid_a, "project": "demo", "status": "succeeded", "execution_stopped": True, "session": {"id": sid_a, "parent_run": None, "ordinal": 0}}]}
    with monkeypatch.context() as mp:
        mp.setattr(agent_runs, "run_agent", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("dropped birth")))
        mp.setattr(session_records, "sessions", lambda *_a, **_kw: (_ for _ in ()).throw(sqlite3.OperationalError("db busy")))
        mp.setattr(session_records, "inspect_session", lambda _s, _p, sid, **_kw: dict(info_b if sid == sid_b else info_a))
        mp.setattr(session_dispatch, "continue_session", lambda _s, proj, sid, parent, prompt, **kw: {"id": continuations.continuation_run_id(sid, kw["intent_id"]), "project": proj, "status": "succeeded", "execution_stopped": True, "session": {"id": sid, "parent_run": parent, "ordinal": 1}})
        mp.setattr(run_inspection, "output", lambda _s, _p, rid: {"id": rid, "status": "succeeded", "streams": {}, "result": {"available": True, "text": f"answer-{rid[:6]}"}})

        s_rec2 = tui.TuiSession(state, tui.TuiLaunchConfig(project="demo", agent_role="implementer", allow_agent_turns=True), color=False, interactive=True)
        assert s_rec2.handle_line("Uncertain birth A").status == "error"
        assert s_rec2.uncertain_birth_intent is not None
        assert s_rec2.handle_line(f"/session attach {sid_b}").status == "ok"
        assert s_rec2.handle_line("Continue on B").status == "ok"
        assert s_rec2.last_turn_intent is not None and s_rec2.last_turn_intent.session_id == sid_b
        assert s_rec2.uncertain_birth_intent is not None

        # Now A is observable again: /session receipt reconciles & clears uncertainty WITHOUT rebinding B!
        mp.setattr(session_records, "sessions", lambda *_a, **_kw: {"sessions": [born_a]})
        rec_a = s_rec2.handle_line("/session receipt")
        assert rec_a.status == "ok"
        assert f"answer-{sid_a[:6]}" in rec_a.output
        assert s_rec2.uncertain_birth_intent is None
        assert s_rec2.native_session_id == sid_b
