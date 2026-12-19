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
from pathlib import Path

import pytest
from fixtures.agents_support import create_agent_project

from ergora.agents import run_inspection
from ergora.agents.attempts import run_records
from ergora.agents.sessions import session_records
from ergora.autopilot import handoff, supervisor
from ergora.autopilot.coordination import engine
from ergora.autopilot.policy import profiles
from ergora.evidence import agent_sources
from ergora.interfaces import cli
from ergora.interfaces.presentation import brand, keybindings
from ergora.interfaces.tui import _tui_input, _tui_progress, tui, ui_cli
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


def test_keybindings_defaults_override_corrupt_error_and_reset(tmp_path: Path):
    defaults = keybindings.load_keybindings(tmp_path)
    by_action = {item["action"]: item for item in defaults}
    assert by_action["mode.cycle"]["keys"] == "Shift+Tab"
    assert by_action["command.palette"]["keys"] == "Ctrl+P"
    assert by_action["session.rewind"]["keys"] == "Esc Esc"

    saved_path = keybindings.save_keybindings(tmp_path, {"mode.cycle": "Alt+M"})
    assert saved_path == tmp_path / "keybindings.json"
    updated = {item["action"]: item for item in keybindings.load_keybindings(tmp_path)}
    assert updated["mode.cycle"]["keys"] == "Alt+M"
    assert updated["mode.cycle"]["source"] == "user"

    with pytest.raises(ValueError, match="Unknown keybinding action"):
        keybindings.save_keybindings(tmp_path, {"not.an.action": "Ctrl+X"})

    # Corrupt keybindings.json must fail loudly instead of silently wiping config on --set
    saved_path.write_text("{corrupt json", encoding="utf-8")
    with pytest.raises(ValueError, match="Corrupt keybindings file"):
        keybindings.load_keybindings(tmp_path)

    assert keybindings.reset_keybindings(tmp_path) is True
    restored = {item["action"]: item for item in keybindings.load_keybindings(tmp_path)}
    assert restored["mode.cycle"]["keys"] == "Shift+Tab"
    assert restored["mode.cycle"]["source"] == "default"


def test_tui_session_prefixes_honest_goal_state_machine_and_shell_bounds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state = State(tmp_path)
    session = tui.TuiSession(state, tui.TuiLaunchConfig(), color=False)

    assert "project add <id> --repo <repo-path>" in session.handle_line("/dag").output
    assert "ergora review --help" in session.handle_line("/review").output

    # Shift+Tab cycles view mode without mutating Goal Lock state
    assert session.mode == "guided"
    assert session.cycle_mode() == "goal_lock"
    assert session.goal_state.status == "inactive"
    assert session.cycle_mode() == "plan"
    assert session.cycle_mode() == "guided"

    # Pause & resume fail cleanly when no locked/paused Goal Lock exists
    assert session.handle_line("/goal pause").status == "error"
    assert session.handle_line("/goal resume").status == "error"

    assert session.handle_line("/theme preview startup").status == "error"

    # Five composer prefixes: #, @, !, ?, /
    note_res = session.handle_line("#Never edit vendor lockfiles")
    assert "Pinned constraint #1" in note_res.output
    assert session.constraints == ["Never edit vendor lockfiles"]

    ref_res = session.handle_line("@src/ergora/interfaces/cli.py inspect parser")
    assert "src/ergora/interfaces/cli.py" in session.pinned_refs and "Attached context reference" in ref_res.output

    shell_res = session.handle_line("!git status")
    assert "[preview cwd=" in shell_res.output

    help_res = session.handle_line("?")
    assert "Shift+Tab" in help_res.output

    # Two-step Goal Lock — persisted to the Autopilot Supervisor session on confirm
    draft_res = session.handle_line("/goal Ship clean v0.2 TUI without breaking CLI")
    assert session.goal_state.status == "draft"
    assert session.goal_state.enforcement == "inactive"
    assert "Autopilot Supervisor" in draft_res.output
    assert session.goal_state.draft is not None
    assert session.goal_state.draft.non_negotiables == ("Never edit vendor lockfiles",)

    confirm_res = session.handle_line("/goal confirm")
    assert session.goal_state.status == "locked"
    assert session.goal_state.enforcement == "supervisor_persisted"
    assert session.mode == "goal_lock"
    assert "GOAL LOCKED (rev.1" in confirm_res.output
    assert "Autopilot Supervisor" in confirm_res.output
    assert "[supervisor]" in session.hud_line()

    # Exit is blocked while local Goal Lock is active
    blocked_exit = session.handle_line("/exit")
    assert blocked_exit.should_exit is False
    assert blocked_exit.status == "blocked"

    # Amend preserves active locked status & /exit guard until confirmed or cancelled
    amend_draft = session.handle_line("/goal amend Ship clean v0.2 TUI and pass all governance checks")
    assert "rev.2" in amend_draft.output
    assert session.goal_state.status == "locked"
    assert session.handle_line("/exit").status == "blocked"
    session.handle_line("/approve")
    assert session.goal_state.active is not None
    assert session.goal_state.active.contract_revision == 2

    # Pause -> cancel nonexistent/pending draft stays paused (never silently re-locks!) -> resume
    session.handle_line("/goal pause")
    assert session.goal_state.status == "paused"
    session.handle_line("/goal amend draft while paused")
    session.handle_line("/goal cancel")
    assert session.goal_state.status == "paused"
    session.handle_line("/goal resume")
    assert session.goal_state.status == "locked"

    # Claude Code / Codex aligned slash commands
    assert "preserved 1 #constraints" in session.handle_line("/compact").output
    assert "Session model preference" in session.handle_line("/model claude-opus").output
    assert "claude-opus" in session.handle_line("/status").output
    assert "obsidian" in session.handle_line("/config").output
    assert "Ergora Quick Init" in session.handle_line("/init").output
    assert "Shift+Tab" in session.handle_line("/shortcuts").output
    assert "active local Goal Lock preserved" in session.handle_line("/clear").output
    panel_res = session.handle_line("/autopilot panel")
    assert panel_res.status == "ok" and not _ANSI_RE.search(panel_res.output)

    # Stop clears active goal so /goal resume cannot resurrect a stopped goal
    stop_res = session.handle_line("/goal stop completed verification")
    assert session.goal_state.status == "stopped"
    assert session.goal_state.active is None
    assert session.goal_state.enforcement == "inactive"
    assert "completed verification" in stop_res.output
    assert session.handle_line("/goal resume").status == "error"
    assert session.cycle_mode() == "goal_lock"
    assert session.goal_state.status == "stopped"

    # !command timeout handling and output truncation
    shell_session = tui.TuiSession(state, tui.TuiLaunchConfig(allow_shell=True), color=False)

    def _raise_timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=["sleep"], timeout=30)

    monkeypatch.setattr(subprocess, "run", _raise_timeout)
    timeout_res = shell_session.handle_line("!sleep 60")
    assert timeout_res.status == "error" and "timed out" in timeout_res.output
    assert len(_tui_input.truncate_output("x" * 10_000, limit=100)) < 160

    assert session.handle_line("/exit").should_exit is True


@pytest.mark.parametrize("command", ["/goal confirm", "/goal replacement --yes", "/goal pause", "/goal resume", "/stop"])
def test_failed_goal_save_preserves_contract_mode_and_checkpoints(tmp_path, monkeypatch, command):
    session = tui.TuiSession(State(tmp_path))
    assert session.handle_line("/goal original --yes").status == "ok"
    if command == "/goal resume":
        assert session.handle_line("/goal pause").status == "ok"
    session.handle_line("/goal amend pending")
    session.handle_line("/plan")
    previous = session.goal_state.to_dict()
    checkpoints = list(session.checkpoints)

    def fail_save(state, session_id, contract, *, project):
        raise OSError("write failed")

    monkeypatch.setattr(supervisor, "sync_goal_contract", fail_save)
    result = session.handle_line(command)
    assert result.status == "error" and "write failed" in result.output
    assert result.data["goal"] == session.goal_state.to_dict() == previous
    assert session.mode == "plan" and session.checkpoints == checkpoints


@pytest.mark.parametrize("command", ["/status", "/autopilot panel"])
def test_idle_progress_is_read_once(tmp_path, monkeypatch, command):
    session = tui.TuiSession(State(tmp_path))
    calls = []

    def read_session(state, session_id):
        calls.append(session_id)
        return {"active_run_id": None}

    monkeypatch.setattr(supervisor, "load_session", read_session)
    class App:
        def create_background_task(self, coroutine):
            return asyncio.create_task(coroutine)

    reads = []
    original = session.autopilot_progress_snapshot

    def snapshot(*, events_limit):
        reads.append(events_limit)
        return original(events_limit=events_limit)

    monkeypatch.setattr(session, "autopilot_progress_snapshot", snapshot)
    assert session.handle_line(command).status == "ok"
    assert calls == [session.supervisor_session_id]
    reads.clear()
    session.cached_autopilot_progress = {"run_id": "stale"}
    result = asyncio.run(tui._execute_terminal_line(session, command, lambda *a, **kw: None, App()))
    assert result == (False, "Ready")
    assert len(reads) == 1 and session.cached_autopilot_progress is None


def test_poll_retains_heartbeats_across_read_errors_and_resets_on_run_change(
    tmp_path, monkeypatch, multi_leaf_autopilot_run,
):
    state = State(tmp_path)
    cursor = _tui_progress.AutopilotPollCursor()
    runs = iter(["first", "first", "first", "second", None])
    monkeypatch.setattr(supervisor, "load_session", lambda *_: {"active_run_id": next(runs)})
    run = {
        **multi_leaf_autopilot_run, "config": {"budget": {"max_rounds": 3}},
        "in_flight": {"agent_run_id": "worker", "node": "root/author"},
    }
    monkeypatch.setattr(engine, "inspect_run", lambda _, run_id: {**run, "run_id": run_id})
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
    events, _ = poll(state, "session", cursor)
    assert len(events) == 1
    assert poll(state, "session", cursor) == ([], {"error": "busy"})
    events, snapshot = poll(state, "session", cursor)
    assert not events and snapshot and snapshot["active_leaves"][0]["elapsed_seconds"] == 4.2
    _, snapshot = poll(state, "session", cursor)
    assert snapshot and snapshot["recent_events"] == [] and snapshot["active_leaves"][0]["elapsed_seconds"] == 0
    assert reads == [("first", 0), ("first", 7), ("first", 7), ("second", 0)]
    assert poll(state, "session", cursor) == ([], None)
    assert cursor == _tui_progress.AutopilotPollCursor()


def test_run_tui_non_tty_scripted_loop_and_ci_banner(tmp_path: Path):
    state = State(tmp_path)
    inp = io.StringIO("/goal status\n/theme\n/exit\n")
    out = io.StringIO()
    code = tui.run_tui(
        state,
        tui.TuiLaunchConfig(goal="Verify CI safety", auto_confirm=True, banner=True),
        stdin=inp,
        stdout=out,
    )
    assert code == 0
    rendered = out.getvalue()
    assert rendered.startswith(brand.GLYPH_COMPACT_ASCII) and not _CONTROL_RE.search(rendered)
    assert "GOAL LOCKED" in rendered
    assert "Obsidian Minimal" in rendered
    assert "Local Goal Lock is active" in rendered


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
def test_ui_resume_json_escapes_surrogates_and_preserves_unicode(tmp_path, capsys):
    session = "会话" + os.fsdecode(b"abc\xff")
    assert cli.main(["--home", str(tmp_path), "ui", "resume", session, "--json"]) == 0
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

    assert cli.main(["--home", str(tmp_path), "ui", "keymap", "--set", "mode.cycle=Alt+M"]) == 0
    keymap_doc = json.loads(capsys.readouterr().out)
    assert any(b["action"] == "mode.cycle" and b["keys"] == "Alt+M" for b in keymap_doc["bindings"])

    # Claude Code / Codex aligned top-level commands
    assert cli.main(["--home", str(tmp_path), "doctor", "--json"]) == 0
    doctor_raw = capsys.readouterr().out
    assert not _ANSI_RE.search(doctor_raw)
    assert json.loads(doctor_raw)["projects_count"] == 0

    assert json.loads(doctor_raw)["theme"] == "obsidian"

    assert cli.main(["--home", str(tmp_path), "ui", "resume", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["sessions"] == []

    assert cli.main(["--home", str(tmp_path), "ui", "keymap", "--json"]) == 0
    top_keymap = json.loads(capsys.readouterr().out)
    assert any(b["action"] == "mode.cycle" and b["keys"] == "Alt+M" for b in top_keymap["bindings"])

    assert cli.main(["--home", str(tmp_path), "ui", "terminal", "--mode", "plan", "--model", "codex-max", "-p", "/status"]) == 0
    tui_one_shot = capsys.readouterr().out
    assert not _CONTROL_RE.search(tui_one_shot)
    assert "mode=PLAN" in tui_one_shot and "codex-max" in tui_one_shot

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
        "run_id": run["run_id"], "workflow": "evidence-report", "phase": run["status"],
        "round": 1, "max_rounds": 1, "mode": "text-only", "max_concurrency": 1, "completed_leaves": 12,
        "total_leaves": 12, "elapsed_seconds": 1.0, "pending_checkpoint": decision,
    }
    assert f"decision={decision_id}" in _tui_progress.format_autopilot_panel_text(snapshot)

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
    terminal_list = session.handle_line("/resume")

    launches: list[tui.TuiLaunchConfig] = []

    def capture_launch(_state, launch):
        launches.append(launch)
        return 0

    monkeypatch.setattr(ui_cli, "run_tui", capture_launch)
    assert cli.main([*argv, "terminal", "--project", "demo", "--continue"]) == 0
    assert [launch.resume_session for launch in launches] == [session_id]
    assert f"  - {session_id} (succeeded)" in displayed
    assert f"  - {session_id} (succeeded)" in terminal_list.output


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

    keys_resp = client.get("/api/ui/keybindings", headers=auth)
    assert keys_resp.status_code == 200
    assert any(b["action"] == "mode.cycle" for b in keys_resp.json()["bindings"])
