import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

import ergora.agents.attempts.invocation as agents
import ergora.agents.runs as agent_runs
import ergora.configuration.projects as projects
import ergora.operations.tools as tools
from ergora.agents import run_inspection
from ergora.agents.attempts import run_records
from ergora.runtime.process import processes
from ergora.storage.state import State


@pytest.fixture
def state_project(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    state = State(tmp_path / "data")
    projects.create(state, "demo", repo)
    return state, repo


def test_project_scope_and_binding_revision_survive_new_process(state_project):
    state, repo = state_project
    binding = {"tool": "command", "argv": [sys.executable, "-c", "print('ready')"]}
    updated = projects.bind(state, "demo", "reviewer", binding, expected_revision=1)
    assert updated["revision"] == 2
    restored = State(state.root).project("demo")
    assert restored["bindings"]["reviewer"] == binding
    assert restored["repo"] == str(repo)
    with pytest.raises(ValueError, match="revision changed"):
        projects.bind(state, "demo", "reviewer", binding, expected_revision=1)
    with pytest.raises(ValueError, match="Unknown project"):
        state.project("other")
    with pytest.raises(ValueError, match="already exists"):
        projects.create(state, "demo", repo)


def test_project_root_uses_the_selected_repo_even_with_an_ambient_git_checkout(state_project, tmp_path, monkeypatch):
    _, repo = state_project
    other = tmp_path / "other"
    subprocess.run(["git", "init", str(other)], check=True, capture_output=True)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))

    assert projects.new_document("selected", repo)["repo"] == str(repo.resolve())


def test_unsupported_bindings_fail_instead_of_falling_back(state_project):
    state, _ = state_project
    for layer, binding in [("reviewer", {"tool": "unknown"}), ("scheduler", {"tool": "codex"}),
                           ("implementer", {"tool": "command", "argv": "echo x"}),
                           ("implementer", {"tool": "command", "argv": ["bad\0argument"]}),
                           ("implementer", {"tool": "codex", "api_key": "not-a-key"})]:
        with pytest.raises(ValueError):
            projects.bind(state, "demo", layer, binding, expected_revision=1)
    assert state.project("demo")["revision"] == 1


def test_agent_uses_configured_argv_and_keeps_failures(state_project):
    state, repo = state_project
    code = "import sys,pathlib;print(pathlib.Path.cwd());print(sys.stdin.read());sys.exit(7)"
    projects.bind(state, "demo", "reviewer", {"tool": "command", "argv": [sys.executable, "-c", code]}, 1)
    result = agent_runs.run_agent(state, "demo", "reviewer", "literal $HOME; no shell")
    assert result["status"] == "failed" and result["returncode"] == 7
    output = Path(result["output"]) / "stdout.txt"
    assert str(repo) in output.read_text()
    assert "literal $HOME; no shell" in output.read_text()
    assert run_inspection.runs(State(state.root), "demo")[0] == result


def test_agent_timeout_is_recorded_and_missing_executable_is_visible(state_project):
    state, _ = state_project
    binding = {"tool": "command", "argv": [sys.executable, "-c", "import time;time.sleep(20)"]}
    projects.bind(state, "demo", "implementer", binding, 1)
    assert agent_runs.run_agent(state, "demo", "implementer", "bounded", timeout=1)["status"] == "timed_out"
    projects.bind(state, "demo", "implementer", {"tool": "command", "argv": ["/missing/tool"]}, 2)
    result = agent_runs.run_agent(state, "demo", "implementer", "test")
    assert result["status"] == "failed" and "error" in result


@pytest.mark.parametrize("fault", [RuntimeError, KeyboardInterrupt])
def test_agent_records_unresolved_executor_fault_on_original_run(state_project, monkeypatch, fault):
    state, _ = state_project
    binding = {"tool": "command", "argv": [sys.executable, "-c", "print('fixture')"]}
    projects.bind(state, "demo", "implementer", binding, 1)
    attempts = []

    def execute(argv, cwd, output, *args, **kwargs):
        original, = run_inspection.runs(state, "demo")
        assert original["status"] == "running" and original["id"] == output.name
        attempts.append(original)
        output.mkdir()
        (output / "stdout.txt").write_text("original executor evidence", encoding="utf-8")
        raise fault("executor outcome unavailable")

    monkeypatch.setattr(processes, "run", execute)
    with pytest.raises(fault, match="executor outcome unavailable"):
        agent_runs.run_agent(state, "demo", "implementer", "Save the original outcome")

    original, = attempts
    reopened = State(state.root)
    saved, = run_inspection.runs(reopened, "demo")
    assert saved["status"] == "unknown" and saved["finished"]
    assert all(saved[key] == original[key] for key in ("id", "started", "binding", "prompt_sha256"))
    assert "executor outcome unavailable" in saved["error"]
    observed = run_inspection.output(reopened, "demo", original["id"])
    assert observed["streams"]["stdout"]["text"] == "original executor evidence"


def test_agent_keeps_executor_error_visible_when_final_store_fails(state_project, monkeypatch):
    state, _ = state_project
    projects.bind(state, "demo", "implementer", {"tool": "command", "argv": [sys.executable]}, 1)
    store = run_records._store
    executor_error = RuntimeError("original executor fault")

    def fail_executor(*args, **kwargs):
        raise executor_error

    def fail_final(state, document):
        if "finished" in document:
            raise sqlite3.OperationalError("fixture final store is locked")
        return store(state, document)

    monkeypatch.setattr(processes, "run", fail_executor)
    monkeypatch.setattr(run_records, "_store", fail_final)
    with pytest.raises(RuntimeError, match="original executor fault") as caught:
        agent_runs.run_agent(state, "demo", "implementer", "Keep the original exception")

    assert caught.value is executor_error
    assert any("fixture final store is locked" in note for note in caught.value.__notes__)
    original, = run_inspection.runs(State(state.root), "demo")
    assert original["status"] == "running" and "finished" not in original


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable / fork / SIGINT fixture; native lifecycle has portable coverage")
def test_doctor_resolves_relative_executable_in_project(state_project):
    state, repo = state_project
    tool = repo / "local-tool"
    tool.write_text("#!/bin/sh\ncat\n")
    tool.chmod(0o700)
    projects.bind(state, "demo", "reviewer", {"tool": "command", "argv": ["./local-tool"]}, 1)
    check = next(c for c in tools.doctor(state, "demo")["checks"] if c["layer"] == "reviewer")
    assert check["installed"] is True
    assert agent_runs.run_agent(state, "demo", "reviewer", "relative path")["status"] == "succeeded"


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable / fork / SIGINT fixture; native lifecycle has portable coverage")
def test_normal_exit_also_cleans_up_same_group_descendants(state_project):
    state, repo = state_project
    code = "import os,time,pathlib; child=os.fork(); time.sleep(.5) if child==0 else None; pathlib.Path('late-write').touch() if child==0 else None"
    projects.bind(state, "demo", "implementer", {"tool": "command", "argv": [sys.executable, "-c", code]}, 1)
    result = agent_runs.run_agent(state, "demo", "implementer", "test")
    assert result["status"] == "succeeded"
    time.sleep(.7)
    assert not (repo / "late-write").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable / fork / SIGINT fixture; native lifecycle has portable coverage")
def test_sigint_leaves_a_terminal_run(state_project):
    state, repo = state_project
    code = "import pathlib,time;pathlib.Path('ready').touch();time.sleep(20)"
    projects.bind(state, "demo", "implementer", {"tool": "command", "argv": [sys.executable, "-c", code]}, 1)
    prompt = repo / "prompt.txt"
    prompt.write_text("interrupt me")
    process = subprocess.Popen([sys.executable, "-m", "ergora", "--home", str(state.root), "workflow", "plumbing", "agent", "run", "demo",
                                "implementer", "--prompt", str(prompt)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        for _ in range(100):
            if (repo / "ready").exists():
                break
            time.sleep(.05)
        assert (repo / "ready").exists()
        process.send_signal(signal.SIGINT)
        stdout, stderr = process.communicate(timeout=5)
        assert process.returncode == 1, stderr
        assert json.loads(stdout)["status"] == "cancelled"
        assert run_inspection.runs(state, "demo")[0]["status"] == "cancelled"
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


@pytest.mark.parametrize("tool", ["codex", "claude-code"])
def test_native_reviewer_starts_a_fresh_restricted_invocation(state_project, monkeypatch, tool):
    state, repo = state_project
    projects.bind(state, "demo", "reviewer", {"tool": tool}, 1)
    observed = []

    def invoke(argv, cwd, output, timeout, stdin, env=None, **kwargs):
        observed.extend(argv)
        return {"status": "succeeded", "returncode": 0}

    monkeypatch.setattr(agents.processes, "run", invoke)
    agent_runs.run_agent(state, "demo", "reviewer", "review request")
    assert "resume" not in observed
    if tool == "codex":
        assert "--ephemeral" in observed and observed[observed.index("--sandbox") + 1] == "read-only"
    else:
        assert "--no-session-persistence" in observed
        assert observed[observed.index("--tools") + 1] == "Read,Grep,Glob"
        assert "--strict-mcp-config" in observed
        assert json.loads(observed[observed.index("--mcp-config") + 1]) == {"mcpServers": {}}


def test_cli_serve_wires_loopback_auth_token(tmp_path, monkeypatch, capsys):
    import ergora.interfaces.cli as cli

    testclient = pytest.importorskip("fastapi.testclient")
    uvicorn = pytest.importorskip("uvicorn")
    home = tmp_path / "serve-home"
    captured = {}

    def fake_run(app, **options):
        captured.update(app=app, options=options)

    monkeypatch.setattr(uvicorn, "run", fake_run)

    assert cli.main(["--home", str(home), "ui", "web", "--port", "9876"]) == 0
    output = capsys.readouterr()
    token_path = home / ".web-token"
    assert token_path.is_file()
    token = token_path.read_text(encoding="utf-8").strip()
    assert len(token) >= 16
    if os.name != "nt":
        assert (token_path.stat().st_mode & 0o777) == 0o600
    assert str(token_path) in output.err
    assert token not in output.err and token not in output.out
    assert captured["options"] == {"host": "127.0.0.1", "port": 9876, "proxy_headers": False, "access_log": False}
    client = testclient.TestClient(captured["app"], base_url="http://127.0.0.1")
    assert client.get("/").status_code == 401
    assert client.get("/api/bootstrap").status_code == 401
    assert client.get("/api/bootstrap", headers={"Authorization": f"Bearer {token}"}).status_code == 200


@pytest.mark.parametrize("mode", ["explicit", "env"])
def test_doctor_probes_proxy_without_claiming_search_or_memory_availability(state_project, monkeypatch, mode):
    import socket

    state, _ = state_project
    project = state.project("demo")
    project["bindings"] = {"implementer": {"tool": "command", "argv": [sys.executable]}}
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(2)
        proxy = f"http://127.0.0.1:{listener.getsockname()[1]}"
        route = {"proxy_mode": mode, "endpoint": "https://unresolvable.invalid/search"}
        if mode == "env":
            monkeypatch.setenv("https_proxy", proxy)
            monkeypatch.setenv("no_proxy", "")
            monkeypatch.setenv("NO_PROXY", "")
        else:
            route["proxy_url"] = proxy
        project["bindings"]["research"] = {"tool": "search-endpoint", "allowed_hosts": ["unresolvable.invalid"], **route}
        local = tools.doctor(state, project)
        search = next(row for row in local["checks"] if row["layer"] == "research")
        assert search["installed"] is None and search["authentication"] == "not_required"
        assert search["connectivity"] == search["task_availability"] == "not_checked"
        refused = tools.doctor(state, project, probe=True)
        blocked = next(row for row in refused["checks"] if row["layer"] == "research")
        assert blocked["connectivity"] == "invalid_endpoint" and blocked["task_availability"] == "blocked"
        project["bindings"]["memory"] = {"tool": "reme", **route}
        project["bindings"]["research"]["allow_private"] = True
        result = tools.doctor(state, project, probe=True)
        for layer in ("research", "memory"):
            row = next(item for item in result["checks"] if item["layer"] == layer)
            assert row["probe_status"] == "succeeded" and row["connectivity"] == "tcp_reachable"
            assert row["task_availability"] == "not_checked"
            with listener.accept()[0] as connection:
                assert connection.recv(1) == b""
