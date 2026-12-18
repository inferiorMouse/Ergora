import json
import os
import shutil
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest

import ergora.agents.attempts.invocation as agents
import ergora.configuration.bindings as bindings
import ergora.configuration.catalog as components
import ergora.configuration.projects as projects
import ergora.configuration.role_contracts as native_resources
import ergora.operations.tools as tools
from ergora._paths import PACKAGE_ROOT
from ergora.storage.state import State


def test_installation_profiles_are_discoverable_without_creating_state(tmp_path):
    expected = {"control": ["web"], "development": ["web"],
                "research": ["web"]}
    view = tools.installation_profiles()
    assert view["default"] == "control" and view["scope"] == "sdk-installation-recipes"
    assert {name: recipe["extras"] for name, recipe in view["profiles"].items()} == expected
    home = tmp_path / "not-created"
    result = subprocess.run([sys.executable, "-m", "ergora", "--home", str(home), "tools", "profiles"],
                            capture_output=True, text=True, encoding="utf-8", timeout=10)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == view and not home.exists()
    view["profiles"]["control"]["extras"].append("not-a-profile-extra")
    assert tools.installation_profiles()["profiles"]["control"]["extras"] == ["web"]


def test_catalog_returns_isolated_descriptions():
    catalog = tools.catalog()
    expected = deepcopy(catalog)
    implementer = next(entry for entry in catalog["implementer"] if entry["tool"] == "codex")
    implementer["configuration"]["properties"]["model"]["title"] = "changed"
    implementer["capabilities"].clear()
    implementer["installation"]["url"] = "changed"
    assert tools.catalog() == expected

def test_binding_matrix_preserves_acceptance_and_rejection():
    fixture_root = Path(__file__).resolve().parent
    valid = {
        "codex": [{"tool": "codex"}, {"tool": "codex", "model": "provider/model", "sandbox": "current-container",
                                 "reasoning_effort": "high"}],
        "claude-code": [{"tool": "claude-code", "model": "provider/model", "effort": "low"}],
        "mini-swe-agent": [{"tool": "mini-swe-agent", "model": "provider/model", "python": sys.executable, "step_limit": 1, "cost_limit": 0.1}],
        "antigravity-cli": [{"tool": "antigravity-cli"}, {"tool": "antigravity-cli", "executable": "/tools/agy",
                             "model": "gemini", "effort": "high"}],
        "pi": [{"tool": "pi", "model": "provider/model"}, {"tool": "pi", "model": "google-ai-ultra/gemini-4-neon",
                "effort": "xhigh"}],
        "deepseek-cli": [{"tool": "deepseek-cli"}, {"tool": "deepseek-cli", "executable": "/tools/dsh"}],
        "deepseek-harness": [{"tool": "deepseek-harness", "model": "model", "python": sys.executable,
                              "base_url": "https://example.invalid/v1", "api_key_env": "MODEL_KEY"}],
        "command": [{"tool": "command", "argv": [sys.executable, "-c", "print('ready')"]}],
        "sqlite": [{"tool": "sqlite"}], "manual": [{"tool": "manual"}], "urls": [{"tool": "urls"}],
        "search-endpoint": [{"tool": "search-endpoint", "endpoint": "https://search.example/query"}],
        "reme": [{"tool": "reme", "endpoint": "https://example.org/memory", "token_env": "REME_TOKEN"}],
        "forgekernel": [{"tool": "forgekernel", "checkout": str(fixture_root / "forge"),
                          "python": sys.executable, "task": str(fixture_root / "forge/task")}],
        "github": [{"tool": "github", "project": "owner/repo"}],
        "gitlab": [{"tool": "gitlab", "project": "group/subgroup/repo"}],
    }
    for layer, choices in components.CATALOG.items():
        for tool in choices:
            for binding in valid[tool]:
                bindings.validate_binding(layer, binding)
                with pytest.raises(ValueError):
                    bindings.validate_binding(layer, {**binding, "unknown_option": True})
        for tool in set(valid) - set(choices):
            with pytest.raises(ValueError):
                bindings.validate_binding(layer, valid[tool][0])
    invalid = [
        ("implementer", {"tool": "codex", "sandbox": "danger-full-access"}),
        ("reviewer", {"tool": "claude-code", "model": " "}),
        ("reviewer", {"tool": "codex", "effort": "high"}),
        ("reviewer", {"tool": "claude-code", "reasoning_effort": "high"}),
        ("reviewer", {"tool": "pi"}),
        ("reviewer", {"tool": "pi", "model": "provider/model", "reasoning_effort": "xhigh"}),
        ("implementer", {"tool": "mini-swe-agent", "model": "p/m", "reasoning_effort": "high"}),
        ("implementer", {"tool": "mini-swe-agent"}),
        ("implementer", {"tool": "mini-swe-agent", "model": "p/m", "step_limit": True}),
        ("implementer", {"tool": "mini-swe-agent", "model": "p/m", "cost_limit": 0}),
        ("reviewer", {"tool": "command", "argv": []}),
        ("reviewer", {"tool": "command", "argv": ["bad\0arg"]}),
        ("reviewer", {"tool": "command", "argv": ["tool"], "protocol": "unknown"}),
        ("reviewer", {"tool": "command", "argv": ["tool"], "protocol": "stage-json", "capabilities": []}),
        ("memory", {"tool": "reme", "endpoint": "https://user:pass@example.org"}),
        ("memory", {"tool": "reme", "endpoint": "https://example.org", "token_env": "bad-name"}),
        ("research", {"tool": "search-endpoint"}),
        ("research", {"tool": "search-endpoint", "endpoint": "https://user:pass@search.example/query"}),
        ("optimizer", {"tool": "gepa", "proposer_argv": ["bad\0arg"]}),
        ("scheduler", {"tool": "temporal", "address": "localhost:7233", "namespace": "default"}),
        ("kernel", {"tool": "forgekernel", "checkout": "/forge", "python": "/python"}),
        ("tracker", {"tool": "github", "project": "owner/repo\n"}),
        ("tracker", {"tool": "gitlab", "project": "group/repo", "api_url": "https://gitlab.example/api/v4\n"}),
        ("tracker", {"tool": "github", "project": "owner/repo", "token_env": "ISSUE_TOKEN\n"}),
        ("tracker", {"tool": "github", "project": "owner/repo", "api_version": "2022-11-28\n"}),
    ]
    for layer, binding in invalid:
        with pytest.raises(ValueError):
            bindings.validate_binding(layer, binding)


def test_new_project_defaults_do_not_rewrite_existing_projects(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    state = State(tmp_path / "data")
    before = projects.create(state, "before", repo)
    expected = {**{role: {"tool": "codex"} for role in agents.ROLE_CAPABILITIES},
                "memory": {"tool": "sqlite"}, "optimizer": {"tool": "manual"}, "research": {"tool": "urls"},
                "scheduler": {"tool": "manual"}, "kernel": {"tool": "manual"}, "tracker": {"tool": "manual"}}
    assert before["bindings"] == expected
    before["bindings"]["reviewer"]["tool"] = "claude-code"
    assert projects.create(state, "second", repo)["bindings"] == expected
    monkeypatch.setitem(components.DEFAULT_BINDINGS, "reviewer", {"tool": "claude-code"})
    assert projects.create(state, "after", repo)["bindings"]["reviewer"] == {"tool": "claude-code"}
    assert State(state.root).project("before")["bindings"] == expected


def test_platform_form_defaults_do_not_mutate_binding_contracts():
    windows = components.configuration("reviewer", "command", "win32")
    assert windows["properties"]["argv"]["default"] == ["python.exe", "C:\\path\\to\\tool.py"]
    assert windows["properties"]["capabilities"]["default"] == ["independent-candidate-review"]
    windows["properties"]["argv"]["default"].clear()
    linux = components.configuration("reviewer", "command", "linux")
    assert linux["properties"]["argv"]["default"] == ["python3", "/path/to/tool.py"]
    assert "current-container" in components.configuration("reviewer", "codex", "linux")["properties"]["sandbox"]["enum"]
    assert "current-container" not in components.configuration("reviewer", "codex", "win32")["properties"]["sandbox"]["enum"]
    bindings.validate_binding("reviewer", {"tool": "codex", "sandbox": "current-container"})


def test_added_command_component_runs_template_without_vendor_branches(tmp_path):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    contract = native_resources.agent_contract("training-optimization")
    package = tmp_path / "extended" / "ergora"
    shutil.copytree(PACKAGE_ROOT, package, ignore=shutil.ignore_patterns("__pycache__"))
    manifest_path = package / "data/components.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    description = deepcopy(manifest["components"]["command"])
    description["configuration"]["properties"]["tool"]["const"] = "fixture-harness"
    manifest["components"]["fixture-harness"] = description
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    program = '''
import json, sys
from pathlib import Path
import ergora.configuration.role_contracts as native_resources
import ergora.configuration.projects as projects
import ergora.operations.tools as tools
import ergora.agents.runs as agent_runs
import ergora.configuration.bindings as bindings
import ergora.configuration.catalog as components
from ergora.storage.state import State
state = State(Path(sys.argv[1]))
projects.create(state, 'demo', Path(sys.argv[2]))
binding = {'tool': 'fixture-harness', 'argv': [sys.executable, sys.argv[3]],
           'protocol': 'stage-json', 'capabilities': ['experiment-design']}
projects.bind(state, 'demo', 'experiment-planner', binding, 1)
run = agent_runs.run_agent(state, 'demo', 'experiment-planner', 'Propose', template='training-optimization')
print(json.dumps({'run': run, 'catalog': tools.catalog()['experiment-planner'],
                 'doctor': tools.doctor(state, 'demo'), 'contract': native_resources.agent_contract('training-optimization')}))
'''
    invoked = subprocess.run([sys.executable, "-c", program, str(tmp_path / "data"), str(repo),
                              str(Path(__file__).parent / "fixtures/stage_agent.py")],
                             env=dict(os.environ, PYTHONPATH=str(package.parent)), capture_output=True, text=True, timeout=15)
    assert invoked.returncode == 0, invoked.stderr
    observed = json.loads(invoked.stdout)
    assert observed["run"]["status"] == "succeeded"
    result = json.loads(Path(observed["run"]["result"]).read_text(encoding="utf-8"))
    assert set(result["artifacts"]) == {"hypothesis", "experiment-proposal"}
    assert observed["catalog"][-1]["tool"] == "fixture-harness"
    assert observed["catalog"][-1]["configuration"]["properties"]["argv"]["type"] == "array"
    check = next(item for item in observed["doctor"]["checks"] if item["layer"] == "experiment-planner")
    assert check["installed"] is True
    assert observed["contract"] == contract
    assert native_resources.agent_contract("training-optimization") == contract


def test_cli_works_when_optional_sdks_are_unavailable(tmp_path):
    program = '''
import importlib.abc, sys
class AbsentSDKs(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'fastapi', 'temporalio', 'minisweagent', 'deepseek_harness'}:
            raise ImportError('optional SDK deliberately unavailable')
sys.meta_path.insert(0, AbsentSDKs())
from ergora.interfaces.cli import main
raise SystemExit(main(['--home', sys.argv[1], 'workflow', 'presets']))
'''
    result = subprocess.run([sys.executable, "-c", program, str(tmp_path / "data")], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert "evidence-report" in {recipe["id"] for recipe in json.loads(result.stdout)}
