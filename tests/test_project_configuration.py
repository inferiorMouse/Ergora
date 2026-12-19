"""Effective choices describe actual legacy execution and remain frozen per invocation."""

import hashlib
import json
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest

import ergora.agents.attempts.invocation as agents
import ergora.agents.runs as agent_runs
import ergora.configuration.projects as projects
import ergora.improvement.memory as memory
import ergora.operations.tools as tools
from ergora.agents import run_inspection
from ergora.configuration import catalog as components
from ergora.storage.state import State


@pytest.fixture
def legacy_project(tmp_path):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)
    state = State(tmp_path / "data")
    project = projects.create(state, "demo", repo)
    project["bindings"] = {"implementer": {"tool": "command", "argv": [sys.executable, "-c", "print('legacy')"]}}
    with state.connect() as db:
        db.execute("UPDATE projects SET document=? WHERE id=?", (json.dumps(project), "demo"))
    return state, project


def test_effective_sources_keep_legacy_choices_without_writing_defaults(legacy_project, monkeypatch):
    state, project = legacy_project
    before = deepcopy(project)
    configuration = projects.effective_configuration(project)
    assert configuration["scope"] == "project-bindings"
    assert configuration["project"] == {key: project[key] for key in ("id", "repo", "revision")}
    for role in agents.ROLE_CAPABILITIES:
        resolved = configuration["layers"][role]
        assert resolved["binding"] == project["bindings"]["implementer"]
        assert resolved["source"] == {"kind": "project" if role == "implementer" else "inherited", "path": "bindings.implementer"}
        assert resolved["validation"] == {"valid": True}
    expected = {"memory": "sqlite", "research": "urls", "scheduler": "manual", "optimizer": "manual", "kernel": "manual", "tracker": "manual"}
    for layer, tool in expected.items():
        assert configuration["layers"][layer] == {
            "binding": {"tool": tool},
            "source": {"kind": "default", "path": f"default-bindings.{layer}"},
            "validation": {"valid": True},
        }
    for layer in components.LAYERS:
        monkeypatch.setitem(components.DEFAULT_BINDINGS, layer, {"tool": "changed-recommendation"})
        monkeypatch.setitem(components.LAYERS[layer], "default_binding", {"tool": "changed-recommendation"})
    assert projects.effective_configuration(project) == configuration
    assert project == before == State(state.root).project("demo")
    content = {key: value for key, value in configuration.items() if key != "sha256"}
    encoded = json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    assert hashlib.sha256(encoded).hexdigest() == configuration["sha256"]
    configuration["layers"]["reviewer"]["binding"]["argv"].append("changed")
    assert project == before


def test_doctor_and_memory_use_the_same_missing_support_choices(legacy_project):
    state, project = legacy_project
    checks = {check["layer"]: check for check in tools.doctor(state, "demo")["checks"]}
    assert checks["memory"]["tool"] == "sqlite" and checks["memory"]["connectivity"] == "local"
    assert checks["research"]["tool"] == "urls"
    saved = memory.save(state, "demo", "Legacy execution keeps local SQLite", {"uri": "manual:fixture", "revision": "1"})
    assert memory.search(state, "demo", "SQLite")["results"] == [saved]
    assert agent_runs.run_agent(state, "demo", "reviewer", "legacy role")["status"] == "succeeded"
    assert State(state.root).project("demo") == project


def test_incompatible_inherited_role_is_visible_and_does_not_block_other_roles(legacy_project):
    state, project = legacy_project
    projects.bind(state, "demo", "implementer", {"tool": "mini-swe-agent", "model": "provider/model"}, 1)
    configuration = projects.effective_configuration(state.project("demo"))
    assert configuration["layers"]["implementer"]["validation"]["valid"] is True
    review = configuration["layers"]["reviewer"]
    assert review["source"]["kind"] == "inherited"
    assert review["validation"]["valid"] is False
    check = next(item for item in tools.doctor(state, "demo")["checks"] if item["layer"] == "reviewer")
    assert check["configuration_valid"] is False and check["installed"] is None
    assert "reviewer" in check["error"]
    with pytest.raises(ValueError, match="Unsupported|does not support"):
        agent_runs.run_agent(state, "demo", "reviewer", "incompatible review")
    assert run_inspection.runs(state, "demo") == []
    projects.bind(state, "demo", "reviewer", project["bindings"]["implementer"], 2)
    run = agent_runs.run_agent(state, "demo", "reviewer", "valid role despite unrelated invalid inheritance")
    assert run["status"] == "succeeded"
    assert run["configuration"]["layers"]["planner"]["validation"]["valid"] is False


def test_invocation_saves_effective_snapshot_before_tool_and_keeps_it_after_revision_change(legacy_project, monkeypatch):
    state, project = legacy_project
    configuration = projects.effective_configuration(project)
    original_invoke = agents.invoke

    def invoke(binding, role, *args, **kwargs):
        running = run_inspection.runs(State(state.root), "demo")[0]
        assert running["status"] == "running" and running["configuration"] == configuration
        projects.bind(state, "demo", "implementer", {"tool": "command", "argv": ["/missing/new-choice"]}, 1)
        return original_invoke(binding, role, *args, **kwargs)

    monkeypatch.setattr(agents, "invoke", invoke)
    run = agent_runs.run_agent(state, "demo", "reviewer", "freeze before invocation")
    assert run["status"] == "succeeded"
    assert run["binding"] == project["bindings"]["implementer"]
    assert run["project_revision"] == 1 and run["configuration"] == configuration
    assert projects.effective_configuration(state.project("demo"))["sha256"] != configuration["sha256"]
    assert run_inspection.runs(State(state.root), "demo")[0] == run
    assert "legacy" in Path(run["output"], "stdout.txt").read_text(encoding="utf-8")


def test_recall_keeps_initial_sqlite_choice_when_project_changes_before_search(legacy_project, monkeypatch):
    state, project = legacy_project
    saved = memory.save(state, "demo", "Keep this SQLite observation", {"uri": "manual:fixture", "revision": "1"})
    configuration = projects.effective_configuration(project)
    original_search = memory.search

    def search(*args, **kwargs):
        projects.bind(state, "demo", "memory", {"tool": "reme", "endpoint": "http://127.0.0.1:1"}, 1)
        return original_search(*args, **kwargs)

    def unexpected_remote(*args, **kwargs):
        pytest.fail("A SQLite recall must not contact a newly configured ReMe backend")

    monkeypatch.setattr(memory, "search", search)
    monkeypatch.setattr(memory, "_job", unexpected_remote)
    run = agent_runs.run_agent(state, "demo", "reviewer", "recall a project observation", recall="SQLite")
    assert run["status"] == "succeeded"
    assert run["context"]["memories"] == [saved]
    assert run["configuration"] == configuration and run["project_revision"] == 1
    assert state.project("demo")["revision"] == 2
    assert run_inspection.runs(State(state.root), "demo")[0] == run


def test_recall_search_and_sync_keep_initial_reme_endpoint_when_project_changes(legacy_project, monkeypatch):
    state, _ = legacy_project
    original_binding = {"tool": "reme", "endpoint": "http://127.0.0.1:1"}
    project = projects.bind(state, "demo", "memory", original_binding, 1)
    configuration = projects.effective_configuration(project)
    saved = memory.save(state, "demo", "Keep the selected ReMe endpoint", {"uri": "manual:fixture", "revision": "1"})
    original_sync = memory.sync
    remote_calls = []

    def sync(*args, **kwargs):
        projects.bind(state, "demo", "memory", {"tool": "reme", "endpoint": "http://127.0.0.1:2"}, 2)
        return original_sync(*args, **kwargs)

    def job(binding, operation, payload):
        remote_calls.append((deepcopy(binding), operation))
        results = [{"path": f"digest/ergora/demo/{saved['id']}.md"}] if operation == "search" else []
        return {"success": True, "metadata": {"results": results}}

    monkeypatch.setattr(memory, "sync", sync)
    monkeypatch.setattr(memory, "_job", job)
    run = agent_runs.run_agent(state, "demo", "reviewer", "recall a project observation", recall="endpoint")
    assert run["status"] == "succeeded"
    assert remote_calls == [(original_binding, "write"), (original_binding, "search")]
    assert run["context"]["memories"] == [saved]
    assert run["configuration"] == configuration and run["project_revision"] == 2
    assert state.project("demo")["revision"] == 3
    assert run_inspection.runs(State(state.root), "demo")[0] == run


def test_cli_and_api_return_the_same_readonly_effective_configuration(legacy_project):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from ergora.interfaces.http.web import create_app

    state, project = legacy_project
    result = subprocess.run([sys.executable, "-m", "ergora", "--home", str(state.root), "project", "show", "--effective", "demo"],
                            capture_output=True, text=True, encoding="utf-8", check=True)
    configuration = json.loads(result.stdout)
    with TestClient(create_app(state.root), base_url="http://127.0.0.1:8977") as client:
        response = client.get("/api/projects/demo/configuration")
        assert response.status_code == 200 and response.json() == configuration
        dashboard = client.get("/api/projects/demo/dashboard")
        assert dashboard.status_code == 200 and dashboard.json()["configuration"] == configuration
        assert client.get("/api/projects/unknown/configuration").status_code == 400
    assert State(state.root).project("demo") == project


@pytest.mark.parametrize("proxy,expected", [
    ("http://proxy.example/", "http://proxy.example/"),
    ("not-a-url", "<redacted invalid proxy_url>"),
    ("socks5://proxy.example", "<redacted invalid proxy_url>"),
    ("http://operator:synthetic-A95rQ@proxy.example", "http://proxy.example"),
    (None, None),
])
def test_proxy_inspection_parity_and_digest(legacy_project, capsys, proxy, expected):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from ergora.interfaces import cli
    from ergora.interfaces.http import web

    state, project = legacy_project
    project["bindings"]["research"] = {"tool": "urls", "proxy_mode": "explicit", "proxy_url": proxy}
    with state.transaction() as db:
        db.execute("UPDATE projects SET document=? WHERE id='demo'", (json.dumps(project),))

    def inspect(*args):
        assert cli.main(["--home", str(state.root), "project", *args]) == 0
        output = capsys.readouterr()
        assert "synthetic-A95rQ" not in output.out + output.err
        return json.loads(output.out)

    shown = inspect("show", "demo", "--raw")
    assert shown["bindings"]["research"]["proxy_url"] == expected
    assert inspect("list") == [shown]
    config = inspect("show", "demo", "--effective")
    assert inspect("show", "demo") == {"raw": shown, "effective": config}
    assert config["layers"]["research"]["binding"]["proxy_url"] == expected
    if proxy == "http://proxy.example/":
        assert config == projects.effective_configuration(project)
        content = {k: v for k, v in config.items() if k != "sha256"}
        encoded = json.dumps(content, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        assert config["sha256"] == hashlib.sha256(encoded).hexdigest()
    with TestClient(web.create_app(state.root), base_url="http://127.0.0.1:8977",
                    headers={"Origin": "http://127.0.0.1:8977", "X-Ergora-Request": "1"}) as client:
        assert client.get("/api/bootstrap").json()["projects"] == [shown]
        assert client.get("/api/projects/demo/configuration").json() == config
        dashboard = client.get("/api/projects/demo/dashboard").json()
        assert dashboard["configuration"] == config and dashboard["project"] == shown
        updated = client.put("/api/projects/demo/bindings/kernel", json={"binding": {"tool": "manual"}, "revision": 1})
        assert updated.json()["bindings"]["research"]["proxy_url"] == expected
        settings = client.put("/api/projects/demo/correction-suggestions", json={"enabled": False, "revision": 2})
        assert settings.json()["bindings"]["research"]["proxy_url"] == expected
        path = "/api/projects/demo/role-bindings"
        payload = {"revision": 3, "bindings": {"reviewer": {"tool": "codex"}}}
        preview = client.post(path + "/preview", json=payload)
        assert preview.status_code == 200
        applied = client.put(path, json={**payload, "preview_sha256": preview.json()["preview_sha256"]})
        assert applied.status_code == 200
        result = applied.json()
        assert result["project"] == inspect("show", "demo", "--raw")
        assert result["configuration"] == inspect("show", "demo", "--effective")
        assert result["project"]["bindings"]["research"]["proxy_url"] == expected
        assert result["configuration"]["layers"]["research"]["binding"]["proxy_url"] == expected
        assert result["configuration"]["sha256"] == projects.effective_configuration(state.project("demo"))["sha256"]
    assert state.project("demo")["bindings"]["research"]["proxy_url"] == proxy


def test_registration_preview_redacts_both_proxy_values():
    change = {"path": "/bindings/research/proxy_url", "before": "http://user:fixture@proxy.example",
              "after": "invalid proxy"}
    assert projects.project_output(change) == {
        "path": change["path"], "before": "http://proxy.example", "after": "<redacted invalid proxy_url>"}


def test_terminal_project_results_redact_proxy_on_apply_and_noop(legacy_project):
    from ergora.interfaces.tui import tui

    state, project = legacy_project
    project["bindings"]["research"] = {"tool": "urls", "proxy_mode": "explicit",
                                       "proxy_url": "http://user:fixture@proxy.example"}
    with state.transaction() as db:
        db.execute("UPDATE projects SET document=? WHERE id='demo'", (json.dumps(project),))
    session = tui.TuiSession(state, tui.TuiLaunchConfig(project="demo"), color=False)
    listed, = session.handle_line("/dag").data["projects"]
    assert listed["bindings"]["research"]["proxy_url"] == "http://proxy.example"
    for changed in (True, False):
        result = session.handle_line("/backend set reviewer=codex --apply")
        assert result.status == "ok" and bool(result.data["updated_roles"]) is changed
        assert result.data["project"]["bindings"]["research"]["proxy_url"] == "http://proxy.example"
        assert "user:fixture" not in json.dumps(result.data)
