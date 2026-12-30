"""Tests for multi-backend/model template routing, agy composition, CLI, HTTP, and TUI."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import ergora.agents.attempts.invocation as agents
import ergora.agents.backend_adapters.registry as agent_backends
import ergora.agents.mcp.scope as mcp_scope
import ergora.agents.runs as agent_runs
import ergora.agents.workflows.graphs as graphs
import ergora.autopilot.policy.profiles as autopilot_profiles
import ergora.configuration.bindings as layer_bindings
import ergora.configuration.catalog as components
import ergora.configuration.projects as projects
import ergora.configuration.routing as model_routing
import ergora.definitions.workflows as workflows
import ergora.interfaces.cli as cli
import ergora.operations.tools as tools
from ergora.agents import run_inspection
from ergora.agents.attempts import run_admission
from ergora.agents.backend_adapters.base import Invocation
from ergora.agents.workflows import graph_inspection
from ergora.autopilot.attempts import _routing
from ergora.definitions import agents as agent_definitions
from ergora.interfaces.http.web import create_app
from ergora.interfaces.tui.tui import TuiLaunchConfig, TuiSession
from ergora.runtime.process import processes
from ergora.storage.state import State


def _init_project(tmp_path: Path, project_id: str = "demo") -> tuple[State, Path]:
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    state = State(tmp_path / "state")
    projects.create(state, project_id, repo)
    return state, repo


def test_antigravity_supports_all_specialist_roles_and_text_only_composition():
    for role in components.ROLE_CAPABILITIES:
        assert "antigravity-cli" in components.CHOICES[role], role
    assert agent_backends.supported_modes("antigravity-cli") == ("native", "text-only", "task-mcp", "workspace-task-mcp")
    assert agent_backends.supports_mode("antigravity-cli", "text-only") is True
    assert agent_backends.supports_mode("antigravity-cli", "task-mcp") is True
    assert agent_backends.supports_mode("antigravity-cli", "workspace-task-mcp") is True
    assert agent_backends.supports_mode("antigravity-cli", "readonly-tools") is False

    adapter = agent_backends.for_binding({"tool": "antigravity-cli", "model": "gemini-2.5-pro", "effort": "high"})
    policy = adapter.composition_policy("text-only")
    assert policy["mode"] == "text-only"
    assert policy["capabilities"]["write"]["status"] == "unsupported"
    assert policy["capabilities"]["shell"]["status"] == "unsupported"
    assert policy["capabilities"]["backend_sandbox"]["status"] == "advisory"
    assert policy["capabilities"]["backend_sandbox"]["requested"] == "native-sandbox"
    assert "no pre-execution tool-disable flag" in policy["model_tools"]
    scoped = adapter.composition_policy("task-mcp")
    assert scoped["capabilities"]["workspace_read"]["status"] == "unsupported"
    assert scoped["native_companion_tools"] == ["finish"]
    assert all(name in scoped["model_tools"] for name in ("manage_task", "list_resources", "read_resource"))
    with pytest.raises(ValueError, match="Unknown agent backend"):
        agent_backends.supported_modes("nonexistent-tool")
    for bad_model in ("--dangerously-skip-permissions", "-x", " gemini-2.5-pro", "gemini\n--sandbox"):
        with pytest.raises(ValueError):
            agents.validate_binding("reviewer", {"tool": "antigravity-cli", "model": bad_model})

    catalog_view = tools.catalog()
    agy_entry = next(item for item in catalog_view["reviewer"] if item["tool"] == "antigravity-cli")
    assert agy_entry["invocation_modes"] == list(agent_backends.supported_modes("antigravity-cli"))
    assert agy_entry["configuration"]["properties"]["effort"]["enum"] == ["low", "medium", "high", "xhigh", "max"]
    agents.validate_binding("inspector", {"tool": "antigravity-cli", "effort": "max"})
    with pytest.raises(ValueError):
        agents.validate_binding("inspector", {"tool": "antigravity-cli", "effort": "ultra"})
    assert model_routing.MODEL_CATALOG["codex"]["suggested_models"] == [
        "gpt-6.3-astra",
        "gpt-6.2-sol",
        "gpt-5.4",
        "gpt-5.3-codex",
        "o3",
    ]
    assert model_routing.MODEL_CATALOG["antigravity-cli"]["suggested_models"] == [
        "gemini-4-neon-xhigh",
        "gemini-2.5-pro",
        "gemini-2.5-flash",
    ]


@pytest.mark.skipif(sys.platform != "linux", reason="Native CLI adapters require Linux")
@pytest.mark.parametrize(
    "case, mode, expect_ok",
    [
        ("two_turn_schema", "native", True),
        ("two_turn_schema", "text-only", True),
        ("two_turn_missing_finish", "text-only", False),
        ("disallowed_tool_step", "text-only", False),
        ("wrong_step_conversation", "text-only", False),
        ("wrong_top_conversation", "text-only", False),
        ("disallowed_event_kind", "text-only", False),
        ("missing_step_type", "text-only", False),
        ("nonstring_step_type", "text-only", False),
    ],
)
def test_antigravity_two_turn_internal_schema_trace_and_text_only_tool_audit(tmp_path, case, mode, expect_ok):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    cli_path = tmp_path / "fake-agy"
    cli_path.write_text(
        f"""#!{sys.executable}
import json
from pathlib import Path
import sys

case = {case!r}
mode = {mode!r}
args = sys.argv[1:]
assert args[:4] == ["--input-format", "stream-json", "--output-format", "stream-json"]
assert "--sandbox" in args
assert "--model=gemini-2.5-pro" in args
assert ("--disable-slash-commands" in args) == (mode == "text-only")
assert "--json-schema" in args
payload = {{"summary": "ok", "artifacts": {{"response": "checked"}}, "decision": "approve"}}
cid = "conv-1"
print(json.dumps({{"event": "init", "conversation_id": cid, "init": {{"cwd": str(Path.cwd())}}}}))
if case == "two_turn_schema":
    for idx, kind in enumerate(["user_input", "agent_response", "user_input", "agent_response", "finish"]):
        print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": cid, "step_index": idx, "step_type": kind, "state": "DONE"}}}}))
elif case == "disallowed_tool_step":
    for idx, kind in enumerate(["user_input", "tool_call", "agent_response", "finish"]):
        print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": cid, "step_index": idx, "step_type": kind, "state": "DONE"}}}}))
elif case == "wrong_step_conversation":
    print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "other-conv", "step_index": 0, "step_type": "finish", "state": "DONE"}}}}))
elif case == "wrong_top_conversation":
    print(json.dumps({{"event": "step_update", "conversation_id": "other-conv", "step_update": {{"conversation_id": cid, "step_index": 0, "step_type": "finish"}}}}))
elif case == "disallowed_event_kind":
    print(json.dumps({{"event": "tool_invocation", "conversation_id": cid, "tool": "shell"}}))
elif case == "missing_step_type":
    print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": cid, "step_index": 0}}}}))
elif case == "nonstring_step_type":
    print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": cid, "step_index": 0, "step_type": 42}}}}))
print(json.dumps({{"event": "result", "result": {{"conversation_id": cid, "status": "SUCCESS", "response": json.dumps(payload), "num_turns": 2, "structured_output": payload}}}}))
""",
        encoding="utf-8",
    )
    cli_path.chmod(0o700)
    schema = agent_definitions.result_schema(["response"], review=True)
    report = agents.invoke(
        {"tool": "antigravity-cli", "executable": str(cli_path), "model": "gemini-2.5-pro", "effort": "high"},
        "reviewer",
        "Review change.",
        worktree,
        tmp_path / "out",
        10,
        schema,
        mode=mode,
    )
    if expect_ok:
        assert report["status"] == "succeeded", report
        assert json.loads(Path(report["result"]).read_text(encoding="utf-8"))["decision"] == "approve"
    else:
        assert report["status"] == "failed", report


def test_validate_agent_minimum_preserves_codex_floor_and_enforces_switched_effort_floor():
    minimum = {"model": "gpt-6.2-sol", "reasoning_effort": "high"}
    with pytest.raises(ValueError, match=r"requires explicit Codex model.*--allow-provider-switch.*--backend-reason"):
        components.validate_agent_minimum({"tool": "antigravity-cli", "model": "gemini-2.5-pro", "effort": "high"}, minimum)
    # Explicit tool="codex" form behaves identically to legacy omitted-tool form
    components.validate_agent_minimum(
        {"tool": "codex", "model": "gpt-6.2-sol", "reasoning_effort": "xhigh"},
        {"tool": "codex", "model": "gpt-6.2-sol", "reasoning_effort": "high"},
    )
    components.validate_agent_minimum(
        {"tool": "antigravity-cli", "model": "gemini-2.5-pro", "effort": "high"},
        minimum,
        allow_provider_switch=True,
    )
    components.validate_agent_minimum(
        {"tool": "claude-code", "model": "claude-sonnet-4-6", "effort": "max"},
        {"model": "gpt-6.2-sol", "reasoning_effort": "max"},
        allow_provider_switch=True,
    )
    # Cross-provider max/ultra cap at xhigh on antigravity-cli so effort-suffixed models (gemini-4-neon-xhigh)
    # remain usable, while generic agy models at effort=max also satisfy >= xhigh and unsupported ultra is rejected.
    components.validate_agent_minimum(
        {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
        {"model": "gpt-6.2-sol", "reasoning_effort": "max"},
        allow_provider_switch=True,
    )
    components.validate_agent_minimum(
        {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
        {"model": "gpt-6.2-sol", "reasoning_effort": "ultra"},
        allow_provider_switch=True,
    )
    components.validate_agent_minimum(
        {"tool": "antigravity-cli", "model": "gemini-2.5-pro", "effort": "max"},
        {"model": "gpt-6.2-sol", "reasoning_effort": "max"},
        allow_provider_switch=True,
    )
    with pytest.raises(ValueError, match="requires effort at least xhigh"):
        components.validate_agent_minimum(
            {"tool": "antigravity-cli", "model": "gemini-2.5-pro", "effort": "ultra"},
            {"model": "gpt-6.2-sol", "reasoning_effort": "ultra"},
            allow_provider_switch=True,
        )
    with pytest.raises(ValueError, match="requires effort at least xhigh"):
        components.validate_agent_minimum(
            {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "high"},
            {"model": "gpt-6.2-sol", "reasoning_effort": "max"},
            allow_provider_switch=True,
        )
    with pytest.raises(ValueError, match="requires effort at least high"):
        components.validate_agent_minimum(
            {"tool": "antigravity-cli", "model": "gemini-2.5-pro", "effort": "medium"},
            minimum,
            allow_provider_switch=True,
        )
    with pytest.raises(ValueError, match="requires reasoning_effort at least max"):
        components.validate_agent_minimum(
            {"tool": "codex", "model": "gpt-5.4", "reasoning_effort": "high"},
            {"model": "gpt-6.2-sol", "reasoning_effort": "max"},
            allow_provider_switch=True,
        )

    # Multi-backend minimums: antigravity-cli (both xhigh and direct max) and claude-code
    agy_min = {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"}
    components.validate_agent_minimum({"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"}, agy_min)
    # Direct antigravity-cli max minimum enforces max strictly (never capped down to xhigh on the same tool)
    agy_max_min = {"tool": "antigravity-cli", "model": "gemini-2.5-pro", "effort": "max"}
    components.validate_agent_minimum({"tool": "antigravity-cli", "model": "gemini-2.5-pro", "effort": "max"}, agy_max_min)
    with pytest.raises(ValueError, match="requires effort at least max"):
        components.validate_agent_minimum({"tool": "antigravity-cli", "model": "gemini-2.5-pro", "effort": "xhigh"}, agy_max_min)
    with pytest.raises(ValueError, match="requires effort at least max"):
        components.validate_agent_minimum(
            {"tool": "antigravity-cli", "model": "gemini-2.5-flash", "effort": "xhigh"},
            agy_max_min,
            allow_provider_switch=True,
        )
    with pytest.raises(ValueError, match="requires effort at least xhigh"):
        components.validate_agent_minimum({"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "high"}, agy_min)
    with pytest.raises(ValueError, match=r"requires explicit antigravity-cli model gemini-4-neon-xhigh") as err:
        components.validate_agent_minimum({"tool": "codex", "model": "gpt-6.2-sol", "reasoning_effort": "max"}, agy_min)
    assert "Codex" not in str(err.value)
    with pytest.raises(ValueError, match=r"requires explicit antigravity-cli model gemini-4-neon-xhigh"):
        components.validate_agent_minimum({"tool": "antigravity-cli", "model": "gemini-2.5-pro", "effort": "xhigh"}, agy_min)
    # Cross-provider switch from antigravity-cli enforces mapped xhigh floor on target tool
    components.validate_agent_minimum(
        {"tool": "codex", "model": "gpt-6.2-sol", "reasoning_effort": "xhigh"},
        agy_min,
        allow_provider_switch=True,
    )
    components.validate_agent_minimum(
        {"tool": "claude-code", "model": "claude-opus-4-6", "effort": "xhigh"},
        agy_min,
        allow_provider_switch=True,
    )
    with pytest.raises(ValueError, match="requires reasoning_effort at least xhigh"):
        components.validate_agent_minimum(
            {"tool": "codex", "model": "gpt-6.2-sol", "reasoning_effort": "high"},
            agy_min,
            allow_provider_switch=True,
        )
    with pytest.raises(ValueError, match="requires effort at least xhigh"):
        components.validate_agent_minimum(
            {"tool": "claude-code", "model": "claude-opus-4-6", "effort": "high"},
            agy_min,
            allow_provider_switch=True,
        )

    claude_min = {"tool": "claude-code", "model": "claude-opus-4-6", "effort": "max"}
    components.validate_agent_minimum({"tool": "claude-code", "model": "claude-opus-4-6", "effort": "max"}, claude_min)
    # claude-code ultracode is a workflow mode, NOT a linear reasoning tier >= max (direct or cross-provider)
    with pytest.raises(ValueError, match="requires effort at least max"):
        components.validate_agent_minimum({"tool": "claude-code", "model": "claude-opus-4-6", "effort": "ultracode"}, claude_min)
    with pytest.raises(ValueError, match="requires effort at least max"):
        components.validate_agent_minimum(
            {"tool": "claude-code", "model": "claude-opus-4-6", "effort": "ultracode"},
            {"model": "gpt-6.2-sol", "reasoning_effort": "max"},
            allow_provider_switch=True,
        )
    with pytest.raises(ValueError, match="requires effort at least max"):
        components.validate_agent_minimum(
            {"tool": "claude-code", "model": "claude-opus-4-6", "effort": "ultracode"},
            {"model": "gpt-6.2-sol", "reasoning_effort": "ultra"},
            allow_provider_switch=True,
        )
    with pytest.raises(ValueError, match="requires effort at least xhigh"):
        components.validate_agent_minimum(
            {"tool": "claude-code", "model": "claude-opus-4-6", "effort": "ultracode"},
            agy_min,
            allow_provider_switch=True,
        )
    # Codex ultra clamps to claude-code's top linear tier (max), not ultracode
    components.validate_agent_minimum(
        {"tool": "claude-code", "model": "claude-opus-4-6", "effort": "max"},
        {"model": "gpt-6.2-sol", "reasoning_effort": "ultra"},
        allow_provider_switch=True,
    )
    # claude-code linear progression low < medium < high < xhigh < max
    claude_linear = ("low", "medium", "high", "xhigh", "max")
    for idx, floor_lvl in enumerate(claude_linear[1:], start=1):
        lvl_min = {"tool": "claude-code", "model": "claude-opus-4-6", "effort": floor_lvl}
        for cand_idx, cand_lvl in enumerate(claude_linear):
            binding = {"tool": "claude-code", "model": "claude-opus-4-6", "effort": cand_lvl}
            if cand_idx >= idx:
                components.validate_agent_minimum(binding, lvl_min)
            else:
                with pytest.raises(ValueError, match=f"requires effort at least {floor_lvl}"):
                    components.validate_agent_minimum(binding, lvl_min)
    with pytest.raises(ValueError, match=r"requires explicit claude-code model claude-opus-4-6"):
        components.validate_agent_minimum({"tool": "codex", "model": "gpt-6.2-sol", "reasoning_effort": "max"}, claude_min)
    with pytest.raises(ValueError, match="requires effort at least max"):
        components.validate_agent_minimum({"tool": "claude-code", "model": "claude-opus-4-6", "effort": "xhigh"}, claude_min)
    # Cross-provider switch from claude-code max to antigravity-cli (capped at xhigh) & codex (max)
    components.validate_agent_minimum(
        {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
        claude_min,
        allow_provider_switch=True,
    )
    components.validate_agent_minimum(
        {"tool": "antigravity-cli", "model": "gemini-2.5-pro", "effort": "max"},
        claude_min,
        allow_provider_switch=True,
    )
    components.validate_agent_minimum(
        {"tool": "codex", "model": "gpt-6.2-sol", "reasoning_effort": "max"},
        claude_min,
        allow_provider_switch=True,
    )
    with pytest.raises(ValueError, match="requires effort at least xhigh"):
        components.validate_agent_minimum(
            {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "high"},
            claude_min,
            allow_provider_switch=True,
        )

    # Strict minimum schema rejection (including claude-code ultracode as a minimum floor)
    for bad_min in (
        {"tool": "claude-code", "model": "claude-opus-4-6", "effort": "ultracode"},
        {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "reasoning_effort": "xhigh"},
        {"tool": "codex", "model": "gpt-6.2-sol", "effort": "high"},
        {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "ultra"},
        {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "low"},
        {"tool": "antigravity-cli", "model": "   ", "effort": "xhigh"},
        {"tool": "antigravity-cli", "model": "bad\x00model", "effort": "xhigh"},
        {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh", "extra": 1},
        {"tool": "unknown-tool", "model": "m", "effort": "high"},
        {"model": "gemini-4-neon-xhigh", "effort": "xhigh"},
    ):
        with pytest.raises(ValueError, match="Invalid Agent invocation minimum"):
            components.validate_agent_minimum(
                {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
                bad_min,
            )


def test_role_bindings_preview_and_atomic_bind_roles(tmp_path):
    state, _ = _init_project(tmp_path)
    hybrid_bindings = {
        "inspector": {"tool": "antigravity-cli", "effort": "xhigh"},
        "planner": {"tool": "antigravity-cli", "effort": "xhigh"},
        "implementer": {"tool": "codex", "reasoning_effort": "max"},
        "reviewer": {"tool": "antigravity-cli", "effort": "xhigh"},
    }
    preview = model_routing.preview_role_bindings(
        state,
        "demo",
        model_routing.RoleSwitchRequest(
            expected_revision=1,
            template="large-change",
            bindings=hybrid_bindings,
            tool_models={"antigravity-cli": "gemini-2.5-pro", "codex": "gpt-5.4"},
        ),
    )
    assert set(preview["resolved_bindings"]) == {"inspector", "planner", "implementer", "reviewer"}
    assert preview["changed_count"] == 4
    assert state.project("demo")["revision"] == 1

    with pytest.raises(ValueError, match="preview_sha256"):
        model_routing.apply_role_bindings(
            state,
            "demo",
            expected_revision=1,
            bindings=preview["resolved_bindings"],
            preview_sha256="0" * 64,
        )
    assert state.project("demo")["revision"] == 1

    saved = model_routing.apply_role_bindings(
        state,
        "demo",
        expected_revision=1,
        bindings=preview["resolved_bindings"],
        preview_sha256=preview["preview_sha256"],
    )
    assert saved["project"]["revision"] == 2
    assert saved["project"]["bindings"]["inspector"] == {
        "tool": "antigravity-cli",
        "model": "gemini-2.5-pro",
        "effort": "xhigh",
    }
    assert saved["project"]["bindings"]["reviewer"] == {
        "tool": "antigravity-cli",
        "model": "gemini-2.5-pro",
        "effort": "xhigh",
    }
    assert saved["project"]["bindings"]["implementer"] == {
        "tool": "codex",
        "model": "gpt-5.4",
        "reasoning_effort": "max",
    }
    # Untouched training roles keep authority revision 1 while updated development roles advance to 2
    revs = saved["project"]["native_authority_revisions"]
    assert revs["inspector"] == 2 and revs["implementer"] == 2
    assert revs["experiment-planner"] == 1 and revs["kernel-tuner"] == 1

    # Stale revision fails cleanly
    with pytest.raises(ValueError, match="Project revision changed"):
        model_routing.preview_role_bindings(
            state,
            "demo",
            model_routing.RoleSwitchRequest(expected_revision=1, bindings={"reviewer": {"tool": "claude-code"}}),
        )

    # TA-B4: invalid template or cross-template role rejected; zero-change commit does not bump revision
    with pytest.raises(ValueError, match="Unknown template"):
        model_routing.preview_role_bindings(
            state,
            "demo",
            model_routing.RoleSwitchRequest(
                expected_revision=2, template="BOGUS_TEMPLATE", bindings={"reviewer": {"tool": "codex"}}
            ),
        )
    with pytest.raises(ValueError, match="does not belong to template"):
        model_routing.preview_role_bindings(
            state,
            "demo",
            model_routing.RoleSwitchRequest(
                expected_revision=2, template="training-optimization", bindings={"reviewer": {"tool": "codex"}}
            ),
        )
    noop_preview = model_routing.preview_role_bindings(
        state,
        "demo",
        model_routing.RoleSwitchRequest(
            expected_revision=2,
            bindings={"inspector": saved["project"]["bindings"]["inspector"]},
        ),
    )
    assert noop_preview["changed_count"] == 0
    noop_saved = model_routing.apply_role_bindings(
        state,
        "demo",
        expected_revision=2,
        bindings=noop_preview["resolved_bindings"],
        preview_sha256=noop_preview["preview_sha256"],
    )
    assert noop_saved["project"]["revision"] == 2 and noop_saved["updated_roles"] == []

    # 1-of-2 changed reports only the single updated role
    partial_preview = model_routing.preview_role_bindings(
        state,
        "demo",
        model_routing.RoleSwitchRequest(
            expected_revision=2,
            bindings={
                "inspector": saved["project"]["bindings"]["inspector"],
                "reviewer": {"tool": "claude-code", "model": "claude-sonnet-4-6", "effort": "high"},
            },
        ),
    )
    partial_saved = model_routing.apply_role_bindings(
        state,
        "demo",
        expected_revision=2,
        bindings=partial_preview["resolved_bindings"],
        preview_sha256=partial_preview["preview_sha256"],
    )
    assert partial_saved["project"]["revision"] == 3 and partial_saved["updated_roles"] == ["reviewer"]

    # TA-B5: legacy inherited-bindings project updating explicit role bindings honors signed preview_sha256
    legacy_doc = state.project("demo")
    legacy_doc["bindings"] = {
        "implementer": {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"}
    }
    legacy_doc["revision"] = 4
    legacy_doc.pop("native_authority_revisions", None)
    with state.connect() as db:
        db.execute("UPDATE projects SET document=? WHERE id=?", (json.dumps(legacy_doc), "demo"))
    legacy_target = {
        "implementer": {"tool": "codex", "reasoning_effort": "max"},
        **{
            role: {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"}
            for role in ("inspector", "planner", "reviewer", "experiment-planner", "performance-analyst", "kernel-tuner")
        },
    }
    legacy_preview = model_routing.preview_role_bindings(
        state,
        "demo",
        model_routing.RoleSwitchRequest(
            expected_revision=4,
            bindings=legacy_target,
        ),
    )
    assert legacy_preview["changed_count"] == 1
    legacy_saved = model_routing.apply_role_bindings(
        state,
        "demo",
        expected_revision=4,
        bindings=legacy_preview["resolved_bindings"],
        preview_sha256=legacy_preview["preview_sha256"],
    )
    assert legacy_saved["project"]["revision"] == 5
    assert legacy_saved["updated_roles"] == ["implementer"]
    assert legacy_saved["configuration"]["layers"]["implementer"]["binding"] == {
        "tool": "codex",
        "reasoning_effort": "max",
    }
    assert legacy_saved["project"]["native_authority_revisions"]["implementer"] == 5
    for non_impl in ("inspector", "planner", "reviewer", "experiment-planner", "performance-analyst", "kernel-tuner"):
        assert legacy_saved["configuration"]["layers"][non_impl]["binding"] == {
            "tool": "antigravity-cli",
            "model": "gemini-4-neon-xhigh",
            "effort": "xhigh",
        }
        assert legacy_saved["project"]["native_authority_revisions"][non_impl] == 4


def test_parse_role_spec_and_tool_overrides():
    role, binding = model_routing.parse_role_spec("inspector=antigravity-cli:gemini-2.5-pro:high")
    assert role == "inspector"
    assert binding == {"tool": "antigravity-cli", "model": "gemini-2.5-pro", "effort": "high"}

    role2, binding2 = model_routing.parse_role_spec("implementer=codex::max")
    assert role2 == "implementer"
    assert binding2 == {"tool": "codex", "reasoning_effort": "max"}

    with pytest.raises(ValueError, match="Unknown agent role"):
        model_routing.parse_role_spec("unknown=codex")
    with pytest.raises(ValueError, match="does not accept a reasoning effort"):
        model_routing.parse_role_spec("implementer=command::high")


def test_independent_leaf_cli_capability_default_and_frozen_scope(tmp_path, monkeypatch, capsys):
    from fixtures.review_support import make_restricted_composition_prepared

    state, _, source = make_restricted_composition_prepared(tmp_path)()
    command = ["--home", str(state.root), "workflow", "plumbing", "check-input", "demo", str(source)]
    monkeypatch.setattr(mcp_scope, "check_available", lambda: None)
    assert cli.main(command) == 0
    admitted = json.loads(capsys.readouterr().out)
    assert admitted["policy"]["mode"] == "task-mcp"
    assert cli.main([*command, "--mode", "text-only"]) == 0
    assert json.loads(capsys.readouterr().out)["policy"]["mode"] == "text-only"

    def unavailable():
        raise ValueError("optional dependency missing")

    monkeypatch.setattr(mcp_scope, "check_available", unavailable)
    fallback = run_admission.check_input(state, "demo", source)
    assert fallback["policy"]["mode"] == "text-only"
    assert "optional dependency missing" in fallback["diagnostics"][0]["message"]
    with pytest.raises(ValueError, match="optional dependency missing"):
        run_admission.check_input(state, "demo", source, mode="task-mcp")
    with pytest.raises(ValueError, match="optional dependency missing"):
        run_admission.check_input(state, "demo", source, external_artifacts={"evidence": {}})
    with pytest.raises(ValueError, match="Frozen resources require task-mcp"):
        run_admission.check_input(state, "demo", source, mode="text-only", external_artifacts={"evidence": {}})


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity headless invocation requires Linux")
def test_composition_input_project_bindings_and_provider_switch_audit(tmp_path, monkeypatch):
    from fixtures.review_support import make_restricted_composition_prepared

    factory = make_restricted_composition_prepared(tmp_path)
    requested = {"tool": "codex", "model": "gpt-6.2-sol", "reasoning_effort": "high"}
    state, _, source = factory(
        binding=requested,
        minimum={"model": "gpt-6.2-sol", "reasoning_effort": "high"},
    )
    projects.bind_roles(
        state,
        "demo",
        {"reviewer": {"tool": "antigravity-cli", "model": "gemini-2.5-pro", "effort": "high"}},
        1,
    )

    # Without --allow-provider-switch, Codex floor still blocks
    with pytest.raises(ValueError, match="requires explicit Codex model"):
        run_admission.check_input(state, "demo", source, use_project_bindings=True)
    # With --allow-provider-switch but missing reason, fails closed
    with pytest.raises(ValueError, match="explicit non-empty backend reason"):
        run_admission.check_input(state, "demo", source, use_project_bindings=True, allow_provider_switch=True)

    admitted = run_admission.check_input(
        state,
        "demo",
        source,
        use_project_bindings=True,
        allow_provider_switch=True,
        mode="text-only", reason="Switch reviewer to Gemini per project hybrid bindings",
    )
    assert admitted["binding"] == {"tool": "antigravity-cli", "model": "gemini-2.5-pro", "effort": "high"}
    assert admitted["provider_switch_authorized"] is True
    assert admitted["policy"]["mode"] == "text-only"

    seen_argv: list[list[str]] = []

    def fake_run(argv, cwd, output, *_args, **_kwargs):
        seen_argv.append(list(argv))
        output.mkdir()
        payload = {"summary": "Gemini review", "artifacts": {"response": "Verified"}, "decision": "approve"}
        lines = [
            {"event": "init", "conversation_id": "c-1", "init": {"cwd": str(cwd.resolve())}},
            {"event": "step_update", "step_update": {"conversation_id": "c-1", "step_index": 0, "step_type": "user_input"}},
            {"event": "step_update", "step_update": {"conversation_id": "c-1", "step_index": 1, "step_type": "agent_response"}},
            {"event": "step_update", "step_update": {"conversation_id": "c-1", "step_index": 2, "step_type": "finish"}},
            {"event": "result", "result": {"conversation_id": "c-1", "status": "SUCCESS", "response": json.dumps(payload), "num_turns": 2, "structured_output": payload}},
        ]
        (output / "stdout.txt").write_text("\n".join(json.dumps(item) for item in lines) + "\n", encoding="utf-8")
        return {"status": "succeeded", "returncode": 0, "output": str(output)}

    monkeypatch.setattr(processes, "run", fake_run)
    run = agent_runs.run_input(
        state,
        "demo",
        source,
        use_project_bindings=True,
        allow_provider_switch=True,
        mode="text-only", reason="Run switched reviewer with Gemini",
    )
    assert run["status"] == "succeeded"
    assert run["provider_switch_authorized"] is True
    assert seen_argv[0][0] == "agy" and "--disable-slash-commands" in seen_argv[0]
    observed = run_inspection.inspect_run(state, "demo", run["id"])
    assert observed["input"]["available"] is True and observed["result"]["available"] is True

    # Tampering binding effort below floor still fails offline inspection
    run["binding"] = {"tool": "antigravity-cli", "model": "gemini-2.5-pro", "effort": "low"}
    with state.connect() as db:
        db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(run), run["id"]))
    tampered = run_inspection.inspect_run(state, "demo", run["id"])
    assert tampered["input"]["available"] is False and "at least high" in tampered["input"]["error"]

    # Multi-backend leaf (antigravity-cli minimum): unauthorized switch rejected; explicit switch enforces mapped floor
    agy_dir = tmp_path / "agy"
    agy_dir.mkdir()
    agy_factory = make_restricted_composition_prepared(agy_dir)
    agy_requested = {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"}
    agy_state, _, agy_source = agy_factory(binding=agy_requested, minimum=agy_requested)
    with pytest.raises(ValueError, match="requires explicit antigravity-cli model gemini-4-neon-xhigh"):
        run_admission.check_input(agy_state, "demo", agy_source, backend="codex", model="gpt-6.2-sol", effort="max")
    with pytest.raises(ValueError, match="explicit non-empty backend reason"):
        run_admission.check_input(
            agy_state, "demo", agy_source, backend="codex", model="gpt-6.2-sol", effort="max",
            allow_provider_switch=True,
        )
    with pytest.raises(ValueError, match="requires reasoning_effort at least xhigh"):
        run_admission.check_input(
            agy_state, "demo", agy_source, backend="codex", model="gpt-6.2-sol", effort="high",
            allow_provider_switch=True, reason="Too low on codex",
        )
    with pytest.raises(ValueError, match="requires effort at least xhigh"):
        run_admission.check_input(
            agy_state, "demo", agy_source, backend="claude-code", model="claude-opus-4-6", effort="ultracode",
            allow_provider_switch=True, reason="ultracode is non-linear workflow mode",
        )
    switched_codex = run_admission.check_input(
        agy_state, "demo", agy_source, backend="codex", model="gpt-6.2-sol", effort="xhigh",
        allow_provider_switch=True, reason="Authorized switch to codex at xhigh",
    )
    assert switched_codex["binding"] == {"tool": "codex", "model": "gpt-6.2-sol", "reasoning_effort": "xhigh"}
    assert switched_codex["provider_switch_authorized"] is True
    switched_claude = run_admission.check_input(
        agy_state, "demo", agy_source, backend="claude-code", model="claude-opus-4-6", effort="max",
        allow_provider_switch=True, reason="Authorized switch to claude-code at max",
    )
    assert switched_claude["binding"] == {"tool": "claude-code", "model": "claude-opus-4-6", "effort": "max"}
    assert switched_claude["provider_switch_authorized"] is True


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity headless invocation requires Linux")
@pytest.mark.parametrize("preset", ["engineering-review", "nested"])
def test_standalone_graph_supports_leaf_overrides(tmp_path, monkeypatch, preset):
    from fixtures.autopilot_support import install_training_dag

    state, _ = _init_project(tmp_path)
    if preset == "nested":
        identity = install_training_dag(state, tmp_path / "dag", require_flow_map=False)
        root = workflows.get(state, identity, "1.0.0")["definition"]
    else:
        installed = workflows.install_preset(state, preset)
        root = workflows.get(state, installed["root"]["id"], installed["root"]["version"])["definition"]
    grant = {"schema_version": 1, "permissions": root["permissions"], "limits": root["limits"]}
    manifest = workflows.prepare_manifest(state.root, root["id"], root["version"], grant, tmp_path / "manifest")
    graph = workflows.inspect_manifest(Path(manifest["path"]), material=True)["composition"]
    first, second, *_ = (item for item in graph["instances"] if item["kind"] == "agent")
    claude_leaf, gemini_leaf = first["path"], second["path"]
    if preset == "nested":
        assert claude_leaf == "root/flow/map"
        gemini_leaf = "root/measurement/review"

    dispatched: list[tuple[str, list[str]]] = []

    def fake_run(argv, cwd, output, *_args, **_kwargs):
        dispatched.append((argv[0], list(argv)))
        output.mkdir()
        is_reviewer = preset == "engineering-review" or "root/measurement/review" in str(_kwargs.get("stdin", _args))
        payload: dict = {"summary": "Review ok", "artifacts": {"response": "Verified"}}
        if is_reviewer:
            payload["decision"] = "approve"
        if argv[0] == "agy":
            lines = [
                {"event": "init", "conversation_id": "g-1", "init": {"cwd": str(cwd.resolve())}},
                {"event": "step_update", "step_update": {"conversation_id": "g-1", "step_index": 0, "step_type": "finish"}},
                {"event": "result", "result": {"conversation_id": "g-1", "status": "SUCCESS", "response": json.dumps(payload), "num_turns": 2, "structured_output": payload}},
            ]
            (output / "stdout.txt").write_text("\n".join(json.dumps(item) for item in lines) + "\n", encoding="utf-8")
        else:
            if first["role"] == "implementer":
                payload = {"summary": "Reuse the supplied template", "artifacts": {"response": '{"action":"reuse"}'}}
            (output / "stdout.txt").write_text(json.dumps({"structured_output": payload, "is_error": False}), encoding="utf-8")
        return {"status": "succeeded", "returncode": 0, "output": str(output)}

    monkeypatch.setattr(processes, "run", fake_run)
    # The leaf override takes priority over the reviewer role binding.
    overrides = {
        claude_leaf: {"tool": "claude-code", "model": "claude-sonnet-4-6", "effort": "max"},
        "role:reviewer": {"tool": "antigravity-cli", "model": "gemini-2.5-pro", "effort": "xhigh"},
    }
    if preset == "nested":
        overrides["*"] = {"tool": "claude-code", "model": "claude-sonnet-4-6", "effort": "max"}
        overrides["role:performance-analyst"] = overrides["role:reviewer"]
    from ergora.interfaces.presentation.composition_preview import preview

    report = preview(state.root, root["id"], root["version"], grant, {
        "route": "standalone-graph", "project": "demo", "inputs": {"task": {"summary": "Audit change"}},
        "max_prompt_bytes": 500_000, "backend_overrides": overrides,
        "allow_provider_switch": True, "backend_reason": "Hybrid Gemini + Claude review graph",
    })
    assert report["composition"] == graph
    admission = report["route_admission"]
    assert admission["capability"]["status"] == "admitted", admission
    assert not dispatched
    receipt = graphs.run_graph(
        state,
        "demo",
        Path(manifest["path"]),
        manifest["digest"],
        {"task": {"summary": "Audit change"}},
        tmp_path / "graph-run",
        500_000,
        86_400,
        backend_overrides=overrides,
        allow_provider_switch=True,
        backend_reason="Hybrid Gemini + Claude review graph",
    )
    assert receipt["status"] == "succeeded", receipt
    assert "leaf_bindings" in receipt
    assert "mode" not in receipt
    for row in admission["bindings"]:
        assert row["mode"] == "text-only"
        bound = receipt["leaf_bindings"][row["instance"]]["binding"]
        assert (row["tool"], row["model"]) == (bound["tool"], bound["model"])
        assert row["requested_effort"] == row["effective_effort"] == bound["effort"]
    assert receipt["leaf_bindings"][claude_leaf]["binding"]["tool"] == "claude-code"
    assert receipt["leaf_bindings"][gemini_leaf]["binding"]["tool"] == "antigravity-cli"
    programs = {prog for prog, _ in dispatched}
    assert programs == {"agy", "claude"}
    inspected = graph_inspection.inspect_graph(state, "demo", tmp_path / "graph-run", manifest["digest"])
    assert inspected["graph_receipt"]["status"] == "succeeded"
    assert json.loads((tmp_path / "graph-run/run.json").read_bytes())["timeout"] == receipt["timeout"] == 86_400

    # TA-B3: invalid override container & unknown tool raise ValueError cleanly (never KeyError)
    with pytest.raises(ValueError, match="JSON object"):
        graphs.run_graph(
            state, "demo", Path(manifest["path"]), manifest["digest"],
            {"task": {"summary": "Bad"}}, tmp_path / "graph-bad-type", 500_000, 60,
            backend_overrides=[],  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="Unknown agent backend"):
        graphs.run_graph(
            state, "demo", Path(manifest["path"]), manifest["digest"],
            {"task": {"summary": "Bad tool"}}, tmp_path / "graph-bad-tool", 500_000, 60,
            backend_overrides={"*": {"tool": "nonexistent-tool"}},
        )


def test_cli_role_bindings_and_bind_roles(tmp_path, capsys):
    state, repo = _init_project(tmp_path)
    home = str(state.root)

    assert cli.main(["--home", home, "project", "role-bindings", "demo", "--template", "training-optimization"]) == 0
    matrix = json.loads(capsys.readouterr().out)
    assert [row["role"] for row in matrix["roles"]] == ["experiment-planner", "performance-analyst", "kernel-tuner"]
    assert "text-only" in matrix["model_catalog"]["antigravity-cli"]["invocation_modes"]
    assert "profiles" not in matrix

    bindings_file = tmp_path / "role-bindings.json"
    bindings_file.write_text(
        json.dumps(
            {
                "inspector": {"tool": "antigravity-cli", "effort": "xhigh"},
                "planner": {"tool": "antigravity-cli", "effort": "xhigh"},
                "reviewer": {"tool": "antigravity-cli", "effort": "xhigh"},
                "experiment-planner": {"tool": "antigravity-cli", "effort": "xhigh"},
                "performance-analyst": {"tool": "antigravity-cli", "effort": "xhigh"},
                "kernel-tuner": {"tool": "antigravity-cli", "effort": "xhigh"},
                "implementer": {"tool": "codex", "reasoning_effort": "max"},
            }
        ),
        encoding="utf-8",
    )
    assert (
        cli.main(
            [
                "--home",
                home,
                "project",
                "bind-roles",
                "demo",
                "--bindings-file",
                str(bindings_file),
                "--tool-model",
                "antigravity-cli=gemini-2.5-pro",
                "--tool-model",
                "codex=gpt-5.4",
                "--revision",
                "1",
                "--dry-run",
            ]
        )
        == 0
    )
    preview = json.loads(capsys.readouterr().out)
    assert preview["changed_count"] == 7 and len(preview["preview_sha256"]) == 64
    assert state.project("demo")["revision"] == 1

    assert (
        cli.main(
            [
                "--home",
                home,
                "project",
                "bind-roles",
                "demo",
                "--bindings-file",
                str(bindings_file),
                "--tool-model",
                "antigravity-cli=gemini-2.5-pro",
                "--tool-model",
                "codex=gpt-5.4",
                "--revision",
                "1",
                "--preview-sha256",
                preview["preview_sha256"],
            ]
        )
        == 0
    )
    applied = json.loads(capsys.readouterr().out)
    assert applied["project"]["revision"] == 2
    assert applied["project"]["bindings"]["implementer"]["tool"] == "codex"
    assert applied["project"]["bindings"]["reviewer"]["tool"] == "antigravity-cli"

    assert (
        cli.main(
            [
                "--home",
                home,
                "project",
                "bind-roles",
                "demo",
                "--set",
                "reviewer=claude-code:claude-sonnet-4-6:high",
                "--revision",
                "2",
            ]
        )
        == 0
    )
    rebound = json.loads(capsys.readouterr().out)
    assert rebound["project"]["revision"] == 3
    assert rebound["project"]["bindings"]["reviewer"] == {
        "tool": "claude-code",
        "model": "claude-sonnet-4-6",
        "effort": "high",
    }
    assert repo.exists()


def test_http_routing_endpoints_and_bootstrap_contract(tmp_path):
    state, _ = _init_project(tmp_path)
    app = create_app(state.root)
    client = TestClient(app, base_url="http://127.0.0.1")

    bootstrap = client.get("/api/bootstrap")
    assert bootstrap.status_code == 200
    boot_data = bootstrap.json()
    assert "routing_profiles" not in boot_data
    assert "antigravity-cli" in boot_data["model_catalog"]
    assert "text-only" in boot_data["model_catalog"]["antigravity-cli"]["invocation_modes"]

    assert client.get("/api/routing-profiles").status_code == 404

    matrix = client.get("/api/projects/demo/role-bindings", params={"template": "large-change"})
    assert matrix.status_code == 200
    mdata = matrix.json()
    assert mdata["template"] == "large-change"
    assert [row["role"] for row in mdata["roles"]] == ["inspector", "planner", "implementer", "reviewer"]

    headers = {"x-ergora-request": "1"}
    preview_res = client.post(
        "/api/projects/demo/role-bindings/preview",
        headers=headers,
        json={
            "revision": 1,
            "template": "large-change",
            "bindings": {
                "inspector": {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
                "planner": {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
                "implementer": {"tool": "codex", "reasoning_effort": "max"},
                "reviewer": {"tool": "claude-code", "model": "claude-sonnet-4-6", "effort": "high"},
            },
        },
    )
    assert preview_res.status_code == 200, preview_res.text
    preview = preview_res.json()
    assert preview["resolved_bindings"]["inspector"]["tool"] == "antigravity-cli"
    assert preview["resolved_bindings"]["implementer"]["tool"] == "codex"
    assert preview["resolved_bindings"]["reviewer"]["tool"] == "claude-code"

    missing_sha = client.put(
        "/api/projects/demo/role-bindings",
        headers=headers,
        json={"revision": 1, "bindings": preview["resolved_bindings"]},
    )
    assert missing_sha.status_code == 422 and state.project("demo")["revision"] == 1

    bad_sha = client.put(
        "/api/projects/demo/role-bindings",
        headers=headers,
        json={"revision": 1, "bindings": preview["resolved_bindings"], "preview_sha256": "a" * 64},
    )
    assert bad_sha.status_code == 400 and state.project("demo")["revision"] == 1

    apply_res = client.put(
        "/api/projects/demo/role-bindings",
        headers=headers,
        json={
            "revision": 1,
            "bindings": preview["resolved_bindings"],
            "preview_sha256": preview["preview_sha256"],
        },
    )
    assert apply_res.status_code == 200, apply_res.text
    saved = apply_res.json()
    assert saved["project"]["revision"] == 2
    assert set(saved["updated_roles"]) == {"inspector", "planner", "implementer", "reviewer"}
    assert saved["configuration"]["layers"]["reviewer"]["binding"]["tool"] == "claude-code"

    # Missing x-ergora-request header is rejected by local origin middleware
    no_header = client.put(
        "/api/projects/demo/role-bindings",
        json={"revision": 2, "bindings": {"reviewer": {"tool": "codex"}}},
    )
    assert no_header.status_code == 403


def test_tui_backend_and_model_commands(tmp_path):
    state, _ = _init_project(tmp_path)
    session = TuiSession(state, TuiLaunchConfig(project="demo"), color=False)

    show = session.handle_line("/backend")
    assert show.status == "ok" and "/backend set" in show.output

    preview = session.handle_line("/backend set inspector=antigravity-cli:gemini-4-neon-xhigh:xhigh implementer=codex::max")
    assert preview.status == "ok" and "preview_sha256:" in preview.output
    assert state.project("demo")["revision"] == 1

    applied = session.handle_line(
        "/backend set inspector=antigravity-cli:gemini-4-neon-xhigh:xhigh implementer=codex::max --apply"
    )
    assert applied.status == "ok" and "rev.1 -> rev.2" in applied.output
    assert state.project("demo")["bindings"]["inspector"]["tool"] == "antigravity-cli"
    assert state.project("demo")["bindings"]["implementer"]["tool"] == "codex"

    one_role = session.handle_line("/backend set reviewer=claude-code:claude-sonnet-4-6:high --apply")
    assert one_role.status == "ok" and "rev.2 -> rev.3" in one_role.output
    assert state.project("demo")["bindings"]["reviewer"]["model"] == "claude-sonnet-4-6"

    noop = session.handle_line("/backend set reviewer=claude-code:claude-sonnet-4-6:high --apply")
    assert noop.status == "ok" and "remains at rev.3" in noop.output
    assert state.project("demo")["revision"] == 3

    backend_view = session.handle_line("/backend")
    assert backend_view.status == "ok" and "claude-sonnet-4-6" in backend_view.output
    retired_model = session.handle_line("/model")
    assert retired_model.status == "error" and "Unknown command" in retired_model.output


def test_effort_catalog_single_source_and_explicit_binding_clear(tmp_path):
    """Single-source-of-truth: catalog.tool_effort_spec and routing.MODEL_CATALOG match components.json."""
    for tool in ("codex", "claude-code", "antigravity-cli"):
        spec = components.tool_effort_spec(tool)
        assert spec is not None
        field, values = spec
        props = components.COMPONENTS[tool]["configuration"]["properties"]
        assert tuple(props[field]["enum"]) == values
        assert model_routing.MODEL_CATALOG[tool]["effort_field"] == field
        assert tuple(model_routing.MODEL_CATALOG[tool]["effort_choices"]) == values

    state, _ = _init_project(tmp_path)
    initial = model_routing.preview_role_bindings(
        state,
        "demo",
        model_routing.RoleSwitchRequest(
            expected_revision=1,
            bindings={"implementer": {"tool": "codex", "sandbox": "current-container", "reasoning_effort": "high"}},
        ),
    )
    model_routing.apply_role_bindings(
        state,
        "demo",
        expected_revision=1,
        bindings=initial["resolved_bindings"],
        preview_sha256=initial["preview_sha256"],
    )
    clear_preview = model_routing.preview_role_bindings(
        state,
        "demo",
        model_routing.RoleSwitchRequest(
            expected_revision=2,
            bindings={"implementer": {"tool": "codex", "reasoning_effort": "max"}},
        ),
    )
    assert "sandbox" not in clear_preview["resolved_bindings"]["implementer"]
    cleared = model_routing.apply_role_bindings(
        state,
        "demo",
        expected_revision=2,
        bindings=clear_preview["resolved_bindings"],
        preview_sha256=clear_preview["preview_sha256"],
    )
    assert "sandbox" not in cleared["project"]["bindings"]["implementer"]


def test_antigravity_fixed_effort_family_table_and_cross_provider_floor_capping():
    """Single-owner agy 1.5.22 family-tier table caps cross-provider floors by family max, never by low SKU."""
    assert components.ANTIGRAVITY_FIXED_EFFORT_FAMILIES == {
        "gemini-4-neon": ("low", "medium", "high", "xhigh"),
        "gemini-4-hydrogen": ("low", "medium", "high", "xhigh"),
        "gemini-4-carbon": ("low", "medium", "high"),
    }
    assert components.antigravity_model_effort_info("gemini-4-neon-xhigh") == ("xhigh", "xhigh")
    assert components.antigravity_model_effort_info("gemini-4-neon-low") == ("low", "xhigh")
    assert components.antigravity_model_effort_info("gemini-4-hydrogen-high") == ("high", "xhigh")
    assert components.antigravity_model_effort_info("gemini-4-carbon-high") == ("high", "high")
    assert components.antigravity_model_effort_info("gemini-4-carbon-low") == ("low", "high")
    assert components.antigravity_model_effort_info("gemini-2.5-pro") is None
    assert components.antigravity_model_effort_info("gemini-4-neon-max") is None
    assert components.antigravity_model_effort_info("gemini-4-neon") is None
    assert components.antigravity_model_effort_info("") is None

    codex_max = {"model": "gpt-6.2-sol", "reasoning_effort": "max"}
    # 1. Family max tier (gemini-4-neon-xhigh / effort=xhigh) PASSES against Codex max
    components.validate_agent_minimum(
        {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
        codex_max,
        allow_provider_switch=True,
    )
    # 2. Low SKU (gemini-4-neon-low / effort=low) is REJECTED (never clamped to selected low SKU)
    with pytest.raises(ValueError, match="requires effort at least xhigh"):
        components.validate_agent_minimum(
            {"tool": "antigravity-cli", "model": "gemini-4-neon-low", "effort": "low"},
            codex_max,
            allow_provider_switch=True,
        )
    # 3. Sub-max SKU (gemini-4-neon-high / effort=high) is REJECTED (family max is xhigh)
    with pytest.raises(ValueError, match="requires effort at least xhigh"):
        components.validate_agent_minimum(
            {"tool": "antigravity-cli", "model": "gemini-4-neon-high", "effort": "high"},
            codex_max,
            allow_provider_switch=True,
        )
    # 4. Low SKU smuggling a higher effort flag is ALSO REJECTED against family-max floor
    with pytest.raises(ValueError, match="requires Antigravity model tier at least xhigh"):
        components.validate_agent_minimum(
            {"tool": "antigravity-cli", "model": "gemini-4-neon-low", "effort": "xhigh"},
            codex_max,
            allow_provider_switch=True,
        )
    # 5. Hydrogen (family max xhigh) and Carbon (family max high) honor their family max tiers
    components.validate_agent_minimum(
        {"tool": "antigravity-cli", "model": "gemini-4-hydrogen-xhigh", "effort": "xhigh"},
        codex_max,
        allow_provider_switch=True,
    )
    with pytest.raises(ValueError, match="requires effort at least xhigh"):
        components.validate_agent_minimum(
            {"tool": "antigravity-cli", "model": "gemini-4-hydrogen-high", "effort": "high"},
            codex_max,
            allow_provider_switch=True,
        )
    components.validate_agent_minimum(
        {"tool": "antigravity-cli", "model": "gemini-4-carbon-high", "effort": "high"},
        codex_max,
        allow_provider_switch=True,
    )
    with pytest.raises(ValueError, match="requires effort at least high"):
        components.validate_agent_minimum(
            {"tool": "antigravity-cli", "model": "gemini-4-carbon-low", "effort": "low"},
            codex_max,
            allow_provider_switch=True,
        )
    # 6. Omitted or generic model keeps standard cross-provider cap at xhigh
    components.validate_agent_minimum(
        {"tool": "antigravity-cli", "effort": "xhigh"},
        codex_max,
        allow_provider_switch=True,
    )
    with pytest.raises(ValueError, match="requires effort at least xhigh"):
        components.validate_agent_minimum(
            {"tool": "antigravity-cli", "effort": "high"},
            codex_max,
            allow_provider_switch=True,
        )
    components.validate_agent_minimum(
        {"tool": "antigravity-cli", "model": "gemini-2.5-pro", "effort": "xhigh"},
        codex_max,
        allow_provider_switch=True,
    )
    with pytest.raises(ValueError, match="requires effort at least xhigh"):
        components.validate_agent_minimum(
            {"tool": "antigravity-cli", "model": "gemini-2.5-pro", "effort": "high"},
            codex_max,
            allow_provider_switch=True,
        )
    # 7. Same-tool antigravity-cli max minimum is never capped down even for fixed-effort families
    agy_max = {"tool": "antigravity-cli", "model": "gemini-2.5-pro", "effort": "max"}
    with pytest.raises(ValueError, match="requires effort at least max"):
        components.validate_agent_minimum(
            {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
            agy_max,
            allow_provider_switch=True,
        )


def test_model_catalog_and_custom_role_overrides(tmp_path, capsys):
    """Codex and Antigravity model catalog defaults stay explicit and overridable via --set / --tool-model."""
    state, _ = _init_project(tmp_path)
    home = str(state.root)
    expected_gemini = {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"}
    expected_codex = {"tool": "codex", "reasoning_effort": "max"}

    assert model_routing.MODEL_CATALOG["codex"]["suggested_models"][0] == "gpt-6.3-astra"
    assert model_routing.MODEL_CATALOG["antigravity-cli"]["suggested_models"][0] == "gemini-4-neon-xhigh"

    assert cli.main(["--home", home, "project", "role-bindings", "demo"]) == 0
    matrix_payload = json.loads(capsys.readouterr().out)
    assert matrix_payload["model_catalog"]["codex"]["suggested_models"][0] == "gpt-6.3-astra"
    assert matrix_payload["model_catalog"]["antigravity-cli"]["suggested_models"][0] == "gemini-4-neon-xhigh"

    assert (
        cli.main(
            [
                "--home",
                home,
                "project",
                "bind-roles",
                "demo",
                "--set",
                "reviewer=antigravity-cli:gemini-4-neon-xhigh:xhigh",
                "--set",
                "implementer=codex::max",
                "--revision",
                "1",
            ]
        )
        == 0
    )
    applied = json.loads(capsys.readouterr().out)
    assert applied["project"]["bindings"]["implementer"] == expected_codex
    assert applied["project"]["bindings"]["reviewer"] == expected_gemini

    # --tool-model overrides matching bound roles cleanly on dry-run
    assert (
        cli.main(
            [
                "--home",
                home,
                "project",
                "bind-roles",
                "demo",
                "--tool-model",
                "antigravity-cli=custom-gemini-pro",
                "--revision",
                "2",
                "--dry-run",
            ]
        )
        == 0
    )
    tool_model_preview = json.loads(capsys.readouterr().out)
    assert tool_model_preview["resolved_bindings"]["implementer"] == expected_codex
    assert tool_model_preview["resolved_bindings"]["reviewer"] == {
        "tool": "antigravity-cli",
        "model": "custom-gemini-pro",
        "effort": "xhigh",
    }

    # Leaf-level project bindings stay overridable via explicit model
    project = state.project("demo")
    default_leaf, default_src = model_routing.resolve_leaf_binding(
        project,
        {"role": "reviewer", "backend_request": {"tool": "codex"}},
        model_routing.LeafBindingRequest(use_project_bindings=True),
    )
    assert default_src == "project-binding:reviewer"
    assert default_leaf == expected_gemini
    custom_leaf, _ = model_routing.resolve_leaf_binding(
        project,
        {"role": "reviewer", "backend_request": {"tool": "codex"}},
        model_routing.LeafBindingRequest(use_project_bindings=True, model="custom-leaf-model"),
    )
    assert custom_leaf == {"tool": "antigravity-cli", "model": "custom-leaf-model", "effort": "xhigh"}


@pytest.mark.skipif(sys.platform != "linux", reason="Antigravity headless invocation requires Linux")
def test_gemini_fixed_tier_conflict_overrides_fail_before_dispatch(tmp_path, monkeypatch):
    """Incompatible fixed-tier overrides on Antigravity bindings fail before dispatch via catalog.antigravity_model_effort_info."""
    from fixtures.review_support import make_restricted_composition_prepared

    def forbid_dispatch(*_args, **_kwargs):
        raise AssertionError("Fixed-tier conflict check must reject before process dispatch")

    monkeypatch.setattr(processes, "run", forbid_dispatch)
    assert components.antigravity_model_effort_info("gemini-4-neon-high") == ("high", "xhigh")
    assert components.antigravity_model_effort_info("gemini-4-neon-xhigh") == ("xhigh", "xhigh")

    free_dir = tmp_path / "unconstrained"
    free_dir.mkdir()
    free_state, _, free_source = make_restricted_composition_prepared(free_dir)(
        binding={"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
        minimum=None,
    )
    projects.bind_roles(
        free_state,
        "demo",
        {"reviewer": {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"}},
        expected_revision=1,
    )
    admitted_default = run_admission.check_input(
        free_state, "demo", free_source, use_project_bindings=True
    )
    assert admitted_default["binding"] == {
        "tool": "antigravity-cli",
        "model": "gemini-4-neon-xhigh",
        "effort": "xhigh",
    }
    admitted_matching = run_admission.check_input(
        free_state,
        "demo",
        free_source,
        use_project_bindings=True,
        model="gemini-4-neon-high",
        effort="high",
    )
    assert admitted_matching["binding"] == {
        "tool": "antigravity-cli",
        "model": "gemini-4-neon-high",
        "effort": "high",
    }
    admitted_custom = run_admission.check_input(
        free_state,
        "demo",
        free_source,
        use_project_bindings=True,
        model="custom-gemini-pro",
        effort="max",
    )
    assert admitted_custom["binding"] == {
        "tool": "antigravity-cli",
        "model": "custom-gemini-pro",
        "effort": "max",
    }
    admitted_flexible = run_admission.check_input(
        free_state,
        "demo",
        free_source,
        use_project_bindings=True,
        model="gemini-2.5-pro",
        effort="low",
    )
    assert admitted_flexible["binding"] == {
        "tool": "antigravity-cli",
        "model": "gemini-2.5-pro",
        "effort": "low",
    }

    # Conflicting fixed-tier overrides fail cleanly before dispatch
    for override_model, override_effort, expected_match in (
        (None, "low", r"gemini-4-neon-xhigh.*conflicts with --effort=low"),
        ("gemini-4-neon-high", None, r"gemini-4-neon-high.*conflicts with --effort=xhigh"),
        ("gemini-4-neon-high", "max", r"gemini-4-neon-high.*conflicts with --effort=max"),
        (None, "max", r"gemini-4-neon-xhigh.*conflicts with --effort=max"),
    ):
        with pytest.raises(ValueError, match=expected_match):
            run_admission.check_input(
                free_state,
                "demo",
                free_source,
                use_project_bindings=True,
                model=override_model,
                effort=override_effort,
            )

    # Preview, parse_role_spec, and apply_role_bindings all reject fixed-tier conflicts BEFORE persistence
    before_project = free_state.project("demo")
    with pytest.raises(ValueError, match=r"gemini-4-neon-high.*conflicts with --effort=xhigh"):
        model_routing.preview_role_bindings(
            free_state,
            "demo",
            model_routing.RoleSwitchRequest(
                expected_revision=2,
                tool_models={"antigravity-cli": "gemini-4-neon-high"},
            ),
        )
    with pytest.raises(ValueError, match=r"gemini-4-neon-xhigh.*conflicts with --effort=low"):
        model_routing.preview_role_bindings(
            free_state,
            "demo",
            model_routing.RoleSwitchRequest(
                expected_revision=2,
                tool_efforts={"antigravity-cli": "low"},
            ),
        )
    with pytest.raises(ValueError, match=r"gemini-4-neon-xhigh.*conflicts with --effort=low"):
        model_routing.parse_role_spec("reviewer=antigravity-cli:gemini-4-neon-xhigh:low")
    with pytest.raises(ValueError, match=r"gemini-4-neon-high.*conflicts with --effort=xhigh"):
        model_routing.apply_role_bindings(
            free_state,
            "demo",
            expected_revision=2,
            bindings={"reviewer": {"tool": "antigravity-cli", "model": "gemini-4-neon-high", "effort": "xhigh"}},
        )
    assert free_state.project("demo") == before_project

    # Legacy persisted conflicting binding is flagged invalid by role_matrix and rejected before dispatch
    legacy_conflict = {"tool": "antigravity-cli", "model": "gemini-4-neon-high", "effort": "xhigh"}
    legacy_doc = free_state.project("demo")
    legacy_doc["bindings"]["reviewer"] = legacy_conflict
    with free_state.connect() as db:
        db.execute("UPDATE projects SET document=? WHERE id=?", (json.dumps(legacy_doc), "demo"))
    matrix = model_routing.role_matrix(free_state, "demo")
    reviewer_row = next(row for row in matrix["roles"] if row["role"] == "reviewer")
    assert reviewer_row["validation"]["valid"] is False
    assert "conflicts with --effort=xhigh" in reviewer_row["validation"]["error"]
    with pytest.raises(ValueError, match=r"gemini-4-neon-high.*conflicts with --effort=xhigh"):
        run_admission.check_input(free_state, "demo", free_source, use_project_bindings=True)
    with pytest.raises(ValueError, match=r"gemini-4-neon-high.*conflicts with --effort=xhigh"):
        agent_backends.for_binding(legacy_conflict).check_invocation()


def test_single_source_antigravity_fixed_tier_validation_for_bindings_and_autopilot_profiles(tmp_path, monkeypatch):
    """Single-source catalog.validate_antigravity_model_effort gates bindings, routing previews, and autopilot profiles."""
    state, _ = _init_project(tmp_path)

    # 1. Direct catalog helper covers all fixed-effort families and preserves compatible or omitted pairs
    for model, effort, fixed in (
        ("gemini-4-neon-xhigh", "low", "xhigh"),
        ("gemini-4-neon-high", "xhigh", "high"),
        ("gemini-4-carbon-high", "medium", "high"),
        ("gemini-4-hydrogen-medium", "high", "medium"),
    ):
        with pytest.raises(
            ValueError,
            match=rf"Antigravity model '{model}' conflicts with --effort={effort}\. Use --effort={fixed} or omit --effort\.",
        ):
            components.validate_antigravity_model_effort(model, effort)
    for ok_model, ok_effort in (
        ("gemini-4-neon-xhigh", "xhigh"),
        ("gemini-4-neon-high", "high"),
        ("gemini-4-neon-xhigh", None),
        (None, "low"),
        ("gemini-2.5-pro", "low"),
        ("gemini-4-neon", "low"),
    ):
        components.validate_antigravity_model_effort(ok_model, ok_effort)

    # 2. bindings.validate_agent_binding + routing previews allow explicit compatible overrides and reject conflicts
    with pytest.raises(ValueError, match=r"gemini-4-neon-xhigh.*conflicts with --effort=low"):
        layer_bindings.validate_agent_binding(
            "reviewer",
            {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "low"},
        )
    compat_flexible = model_routing.preview_role_bindings(
        state,
        "demo",
        model_routing.RoleSwitchRequest(
            expected_revision=1,
            bindings={"reviewer": {"tool": "antigravity-cli"}},
            tool_models={"antigravity-cli": "gemini-2.5-pro"},
            tool_efforts={"antigravity-cli": "low"},
        ),
    )
    assert compat_flexible["resolved_bindings"]["reviewer"] == {
        "tool": "antigravity-cli",
        "model": "gemini-2.5-pro",
        "effort": "low",
    }
    compat_fixed = model_routing.preview_role_bindings(
        state,
        "demo",
        model_routing.RoleSwitchRequest(
            expected_revision=1,
            bindings={"planner": {"tool": "antigravity-cli"}},
            tool_models={"antigravity-cli": "gemini-4-neon-high"},
            tool_efforts={"antigravity-cli": "high"},
        ),
    )
    assert compat_fixed["resolved_bindings"]["planner"] == {
        "tool": "antigravity-cli",
        "model": "gemini-4-neon-high",
        "effort": "high",
    }

    # 3. Autopilot profile normalization rejects unknown routing_profile and explicit direct fixed-tier conflicts
    with pytest.raises(ValueError, match="routing_profile"):
        autopilot_profiles.normalize_config(
            {"project": "demo", "workflow": "evidence-report", "routing": {"routing_profile": "all-gemini"}}
        )
    for bad_routing, expected_match in (
        (
            {"backend": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "low"},
            r"gemini-4-neon-xhigh.*conflicts with --effort=low",
        ),
        (
            {"backend": "antigravity-cli", "model": "gemini-4-neon-high", "effort": "xhigh"},
            r"gemini-4-neon-high.*conflicts with --effort=xhigh",
        ),
        (
            {"review_backend": "antigravity-cli", "review_model": "gemini-4-neon-xhigh", "review_effort": "high"},
            r"gemini-4-neon-xhigh.*conflicts with --effort=high",
        ),
        (
            {"review_model": "gemini-4-neon-xhigh", "review_effort": "high"},
            r"gemini-4-neon-xhigh.*conflicts with --effort=high",
        ),
        (
            {"model": "gemini-4-neon-xhigh", "effort": "low"},
            r"gemini-4-neon-xhigh.*conflicts with --effort=low",
        ),
        (
            {"backend": "antigravity-cli", "model": "gemini-4-neon-xhigh", "review_effort": "low"},
            r"gemini-4-neon-xhigh.*conflicts with --effort=low",
        ),
        (
            {
                "backend": "antigravity-cli",
                "model": "gemini-4-neon-xhigh",
                "effort": "xhigh",
                "review_model": "gemini-4-neon-high",
                "review_effort": "xhigh",
            },
            r"gemini-4-neon-high.*conflicts with --effort=xhigh",
        ),
        (
            {
                "backend": "codex",
                "model": "gpt-6.2-sol",
                "effort": "high",
                "review_backend": "antigravity-cli",
                "review_model": "gemini-4-neon-high",
                "review_effort": "xhigh",
            },
            r"gemini-4-neon-high.*conflicts with --effort=xhigh",
        ),
    ):
        with pytest.raises(ValueError, match=expected_match):
            autopilot_profiles.normalize_config(
                {"project": "demo", "workflow": "evidence-report", "routing": bad_routing}
            )

    # 4. save_profile rejects explicit direct fixed-tier conflicts before writing anything to disk
    for bad_profile_routing, expected_match in (
        (
            {"backend": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "low"},
            r"gemini-4-neon-xhigh.*conflicts with --effort=low",
        ),
        (
            {"review_backend": "antigravity-cli", "review_model": "gemini-4-neon-xhigh", "review_effort": "high"},
            r"gemini-4-neon-xhigh.*conflicts with --effort=high",
        ),
    ):
        with pytest.raises(ValueError, match=expected_match):
            autopilot_profiles.save_profile(
                state,
                "broken-gemini",
                {
                    "project": "demo",
                    "workflow": "evidence-report",
                    "routing": bad_profile_routing,
                },
            )
    assert autopilot_profiles.list_profiles(state) == []
    assert not (state.root / "autopilot" / "profiles").exists()

    # 5. Review-only and review-less workflows pass pure config normalization (and remain idempotent across re-normalization)
    review_only_cfg = autopilot_profiles.normalize_config(
        {
            "project": "demo",
            "workflow": "engineering-review",
            "routing": {
                "backend": "antigravity-cli",
                "effort": "low",
                "review_effort": "xhigh",
            },
        }
    )
    assert review_only_cfg["workflow"] == "engineering-review"
    assert review_only_cfg["routing"]["backend"] == "antigravity-cli"
    assert review_only_cfg["routing"]["effort"] == "low"
    assert review_only_cfg["routing"]["review_effort"] == "xhigh"
    assert autopilot_profiles.normalize_config(review_only_cfg) == review_only_cfg
    saved_review_only = autopilot_profiles.save_profile(state, "review-only-gemini", review_only_cfg)
    assert saved_review_only["config"]["routing"]["backend"] == "antigravity-cli"
    assert saved_review_only["config"]["routing"]["review_effort"] == "xhigh"

    reviewless_cfg = autopilot_profiles.normalize_config(
        {
            "project": "demo",
            "workflow": "evidence-report",
            "routing": {
                "backend": "antigravity-cli",
                "model": "gemini-4-neon-high",
                "effort": "high",
            },
        }
    )
    assert reviewless_cfg["workflow"] == "evidence-report"
    assert reviewless_cfg["routing"]["model"] == "gemini-4-neon-high"
    assert reviewless_cfg["routing"]["effort"] == "high"
    assert reviewless_cfg["routing"]["review_effort"] == "high"
    assert autopilot_profiles.normalize_config(reviewless_cfg) == reviewless_cfg
    saved_reviewless = autopilot_profiles.save_profile(state, "reviewless-neon-high", reviewless_cfg)
    assert saved_reviewless["config"]["routing"]["model"] == "gemini-4-neon-high"
    assert saved_reviewless["config"]["routing"]["effort"] == "high"

    # Valid overrides, auto-filled review_effort, cross-backend switches, and project bindings pass normalization
    for valid_routing in (
        {"backend": "codex", "model": "gpt-6.2-sol", "effort": "high", "review_backend": "antigravity-cli"},
        {
            "backend": "codex",
            "model": "gpt-6.2-sol",
            "effort": "low",
            "review_backend": "antigravity-cli",
            "review_model": "gemini-4-neon-xhigh",
        },
        {
            "backend": "antigravity-cli",
            "model": "gemini-2.5-pro",
            "effort": "low",
            "review_model": "gemini-4-neon-xhigh",
        },
        {"backend": "antigravity-cli", "model": "gemini-4-neon-high", "effort": "high"},
        {"backend": "antigravity-cli", "model": "gemini-4-neon-high"},
        {
            "backend": "antigravity-cli",
            "model": "gemini-4-neon-high",
            "effort": "high",
            "review_effort": "high",
        },
        {"backend": "antigravity-cli", "effort": "low"},
        {"use_project_bindings": True, "effort": "low"},
    ):
        normalized = autopilot_profiles.normalize_config(
            {"project": "demo", "workflow": "evidence-report", "routing": valid_routing}
        )
        assert normalized["project"] == "demo"
        assert autopilot_profiles.normalize_config(normalized) == normalized

    # 6. Runtime spy confirms bindings, antigravity adapter, and autopilot profiles share the single catalog validator
    observed_calls: list[tuple[str | None, str | None]] = []
    real_validator = components.validate_antigravity_model_effort

    def spy_validator(model: str | None, effort: str | None) -> None:
        observed_calls.append((model, effort))
        real_validator(model, effort)

    monkeypatch.setattr(components, "validate_antigravity_model_effort", spy_validator)
    layer_bindings.validate_agent_binding(
        "reviewer",
        {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
    )
    agent_backends.for_binding(
        {"tool": "antigravity-cli", "model": "gemini-4-neon-high", "effort": "high"}
    ).command(Invocation("reviewer", "Inspect.", tmp_path, tmp_path / "protocol", 30, None))
    autopilot_profiles.normalize_config(
        {
            "project": "demo",
            "workflow": "evidence-report",
            "routing": {"backend": "antigravity-cli", "model": "gemini-4-carbon-high", "effort": "high", "review_effort": "high"},
        }
    )
    assert ("gemini-4-neon-xhigh", "xhigh") in observed_calls
    assert ("gemini-4-neon-high", "high") in observed_calls
    assert ("gemini-4-carbon-high", "high") in observed_calls


def test_prepared_leaf_minimum_reports_binding_effort_and_leaf_context(tmp_path):
    from fixtures.review_support import make_restricted_composition_prepared

    binding = {"tool": "codex", "model": "gpt-6.2-sol", "reasoning_effort": "max"}
    state, _, prepared = make_restricted_composition_prepared(tmp_path)(
        binding=binding, minimum={"model": binding["model"], "reasoning_effort": "max"},
    )
    with pytest.raises(
        ValueError,
        match=r"root/review.*role=reviewer.*got 'high' on codex:gpt-6.2-sol.*reasoning_effort at least max",
    ):
        run_admission.check_input(state, "demo", prepared, effort="high")
    with pytest.raises(
        ValueError,
        match=r"got codex:gpt-6.1-sol.*requires explicit Codex model gpt-6.2-sol.*reasoning_effort at least max",
    ):
        run_admission.check_input(state, "demo", prepared, model="gpt-6.1-sol")


def test_fixed_effort_antigravity_model_infers_tier_when_effort_omitted():

    # 1. Fixed-effort Antigravity SKU without explicit effort satisfies matching floor; lower tier or non-fixed model still fails.
    high_floor = {"model": "gpt-6.2-sol", "reasoning_effort": "high"}
    components.validate_agent_minimum(
        {"tool": "antigravity-cli", "model": "gemini-4-neon-high"},
        high_floor,
        allow_provider_switch=True,
    )
    components.validate_agent_minimum(
        {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh"},
        {"model": "gpt-6.2-sol", "reasoning_effort": "max"},
        allow_provider_switch=True,
    )
    with pytest.raises(ValueError, match="got 'low'.*requires effort at least high"):
        components.validate_agent_minimum(
            {"tool": "antigravity-cli", "model": "gemini-4-neon-low"},
            high_floor,
            allow_provider_switch=True,
        )
    with pytest.raises(ValueError, match="got None.*requires effort at least high"):
        components.validate_agent_minimum(
            {"tool": "antigravity-cli", "model": "gemini-2.5-pro"},
            high_floor,
            allow_provider_switch=True,
        )

    # 2. Omitting review_effort with fixed-effort Antigravity review_model infers its fixed tier cleanly.
    cfg = autopilot_profiles.normalize_config(
        {
            "project": "demo",
            "workflow": "engineering-review",
            "routing": {
                "backend": "codex",
                "model": "gpt-6.2-sol",
                "effort": "high",
                "review_backend": "antigravity-cli",
                "review_model": "gemini-4-neon-high",
            },
        }
    )
    assert cfg["routing"]["review_effort"] == "high"
    leaf_route = _routing.routing_for_leaf(cfg["routing"], "reviewer", leaf_path="root/correctness")
    assert leaf_route["model"] == "gemini-4-neon-high" and leaf_route["effort"] == "high"

    # 3. Per-node override to fixed-effort Antigravity model aligns effort for both reviewer and planner leaves.
    override_cfg = autopilot_profiles.normalize_config(
        {
            "project": "demo",
            "workflow": "engineering-review",
            "routing": {
                "backend": "antigravity-cli",
                "model": "gemini-4-neon-xhigh",
                "effort": "xhigh",
                "node_overrides": {
                    "root/correctness": {"model": "gemini-4-neon-high"},
                    "root/planner": {"backend": "antigravity-cli", "model": "gemini-4-neon-high"},
                },
            },
        }
    )
    rev = _routing.routing_for_leaf(override_cfg["routing"], "reviewer", leaf_path="root/correctness")
    assert rev["model"] == "gemini-4-neon-high" and rev["effort"] == "high"
    switched_cfg = autopilot_profiles.normalize_config(
        {
            "project": "demo",
            "workflow": "engineering-review",
            "routing": {
                "backend": "codex",
                "model": "gpt-6.2-sol",
                "effort": "high",
                "node_overrides": {
                    "root/correctness": {"backend": "antigravity-cli", "model": "gemini-4-neon-high"},
                },
            },
        }
    )
    switched_rev = _routing.routing_for_leaf(switched_cfg["routing"], "reviewer", leaf_path="root/correctness")
    assert switched_rev["backend"] == "antigravity-cli"
    assert switched_rev["model"] == "gemini-4-neon-high" and switched_rev["effort"] == "high"


@pytest.mark.parametrize(("model", "tool", "expected"), [
    ("openai/gpt-6.3-astra", None, "gpt"), ("o1", None, "gpt"), ("o3-mini", None, "gpt"),
    ("o4", None, "gpt"), ("google/gemini-pro", None, "gemini"), ("claude", None, "claude"),
    ("anthropic/claude-opus", None, "claude"), ("deepseek/deepseek-chat", None, "deepseek"),
    ("unknown", "pi", None), (None, "codex", None), (None, "command", None),
    ("gptish", "codex", None), ("o10", None, None), (14, "pi", None),
])
def test_observed_model_family(model, tool, expected):
    from ergora.configuration.routing import model_family

    assert model_family(model, tool=tool) == expected


def test_persistent_effort_requires_qualified_codex_and_leaves_fixed_floors_ordinal():
    from ergora._paths import DATA_ROOT

    definition = json.loads((DATA_ROOT / "presets/agents/ergora-optimization-executor/agent.json").read_text())
    minimum = definition["invocation_minimum"]
    assert definition["backend"]["reasoning_effort"] == "high"
    binding = model_routing.apply_tool_effort(definition["backend"], "persistent")
    layer_bindings.validate_agent_binding("implementer", binding)
    components.validate_agent_minimum(binding, minimum)
    components.validate_agent_minimum({**binding, "reasoning_effort": "high"}, minimum)
    with pytest.raises(ValueError):
        components.validate_agent_minimum({**binding, "reasoning_effort": "low"}, minimum)
    with pytest.raises(ValueError):
        components.validate_agent_minimum(binding, {**minimum, "reasoning_effort": "persistent"})
    for other in ({"tool": "codex", "reasoning_effort": "persistent"},
                  {**binding, "model": "gpt-5.4"},
                  {"tool": "claude-code", "model": binding["model"], "effort": "persistent"}):
        with pytest.raises(ValueError):
            components.validate_agent_minimum(other, minimum, allow_provider_switch=True)
        with pytest.raises(ValueError):
            layer_bindings.validate_agent_binding("implementer", other)
    project = {"bindings": {"implementer": binding}}
    assert components.resolve_binding(project, "implementer")["binding"] == binding
    assert components.binding_effort(components.resolve_binding(project, "reviewer")["binding"]) is None

    leaf = {"role": "implementer", "backend_request": binding}
    other_backend = {"backend": "claude-code", "model": "claude-opus-4-6"}
    for use_project in (False, True):
        with pytest.raises(ValueError, match="persistent"):
            model_routing.resolve_leaf_binding(project, leaf, model_routing.LeafBindingRequest(
                use_project_bindings=use_project, backend=other_backend["backend"], model=other_backend["model"]))
    config = autopilot_profiles.normalize_config({
        "project": "demo", "workflow": "sample", "routing": {
            "backend": "codex", "model": binding["model"], "effort": "persistent",
            "node_overrides": {"root/write": other_backend},
        }})
    with pytest.raises(ValueError, match="persistent"):
        _routing.routing_for_leaf(config["routing"], "implementer", leaf_path="root/write")
    config["routing"]["node_overrides"]["root/write"]["effort"] = "high"
    assert _routing.routing_for_leaf(config["routing"], "implementer", leaf_path="root/write")["effort"] == "high"
    assert _routing.routing_for_leaf(config["routing"], "reviewer")["effort"] is None
    config["routing"]["review_effort"] = "persistent"
    assert _routing.routing_for_leaf(config["routing"], "reviewer")["effort"] == "persistent"


def test_persistent_codex_restricted_result_and_tool_grant(tmp_path):
    selected = {"tool": "codex", "model": "gpt-6.3-astra", "reasoning_effort": "persistent"}
    backend = agent_backends.for_binding(selected)
    req = Invocation("inspector", "Reply with OK", tmp_path, tmp_path, 60, {"type": "object"}, mode="task-mcp")
    argv, _ = backend.command(req)
    assert "--ephemeral" in argv and argv[argv.index("--sandbox") + 1] == "read-only"
    assert 'model_reasoning_effort="persistent"' in argv and "features.shell_tool=false" in argv
    (tmp_path / "result.json").write_text('{"reply":"OK"}')
    for item in ({"type": "agent_message", "text": "OK"}, {"type": "command_execution"},
                 {"type": "mcp_tool_call", "server": "other", "tool": "read"}, {"type": "unsupported"}):
        events = [{"type": "thread.started"}, {"type": "turn.started"},
                  {"type": "item.completed", "item": item}, {"type": "turn.completed"}]
        (tmp_path / "stdout.txt").write_text("".join(json.dumps(event) + "\n" for event in events))
        if item["type"] == "agent_message":
            assert backend.read_result(tmp_path, req) == {"reply": "OK"}
        else:
            with pytest.raises(ValueError, match="grant"):
                backend.read_result(tmp_path, req)
    shared = tmp_path / "config.toml"
    shared.write_text('model = "gpt-6.3-astra"\nmodel_reasoning_effort = "persistent"\n')
    with pytest.raises(ValueError, match="persistent"):
        agent_backends.for_binding({"tool": "codex"}, {"codex": {"config": shared}}).inference_routing("task-mcp")


def test_http_and_graph_wall_limits_are_independent_of_saved_sessions(tmp_path, monkeypatch):
    from ergora.agents.workflows.graph_bindings import RoundOptions
    from ergora.interfaces.http.sessions_http import AgentContinuePayload, CompositionRunPayload
    from ergora.runtime.budget_clock import MAX_AGENT_WALL_SECONDS

    state, _ = _init_project(tmp_path)
    client = TestClient(create_app(state.root), base_url="http://127.0.0.1")
    bootstrap = client.get("/api/bootstrap").json()
    assert bootstrap["max_agent_wall_seconds"] == MAX_AGENT_WALL_SECONDS == 86_400
    assert "persistent" in bootstrap["model_catalog"]["codex"]["effort_choices"]
    headers = {"x-ergora-request": "1"}
    received = []
    monkeypatch.setattr(agent_runs, "run_agent", lambda *args, **kwargs: received.append((args, kwargs)) or {"status": "succeeded"})
    payload = {"role": "implementer", "prompt": "Read task", "effort": "persistent", "timeout": 86_400}
    assert client.post("/api/projects/demo/agent-runs", headers=headers, json=payload).status_code == 200
    assert received[0][1]["effort"] == "persistent" and received[0][1]["session_intent"] is None
    assert client.post("/api/projects/demo/agent-runs", headers=headers, json={**payload, "timeout": 86_401}).status_code == 422
    for limit in (3601, 86_400):
        RoundOptions("standalone", 65536, timeout=limit)
        AgentContinuePayload(parent_run_id="parent", prompt="Go", expected_revision=1, intent_id="next", timeout=limit)
        args = CompositionRunPayload(directory="leaf", input_digest="digest", effort="persistent",
                                     timeout=limit, inactivity_timeout=limit).arguments()
        assert args["effort"] == "persistent" and args["timeout"] == args["inactivity_timeout"] == limit
    with pytest.raises(ValueError):
        RoundOptions("standalone", 65536, timeout=86_401)
    with pytest.raises(ValueError):
        CompositionRunPayload(directory="leaf", input_digest="digest", inactivity_timeout=86_401)


def test_antigravity_minimum_effort_model_upgrade_clamping_and_omitted_effort():
    minimum = {"tool": "antigravity-cli", "model": "gemini-4-neon-high", "effort": "high"}
    assert components.minimum_effort_model(minimum, "xhigh") == "gemini-4-neon-xhigh"
    assert components.minimum_effort_model(minimum, "high") == "gemini-4-neon-high"
    assert components.minimum_effort_model(minimum, "medium") == "gemini-4-neon-high"
    assert components.minimum_effort_model(minimum, "low") == "gemini-4-neon-high"
    assert components.minimum_effort_model(minimum, None) == "gemini-4-neon-high"

    # Fixed-effort Antigravity slugs satisfy the floor both with explicit effort and when --effort is omitted.
    components.validate_agent_minimum({"tool": "antigravity-cli", "model": "gemini-4-neon-high"}, minimum)
    components.validate_agent_minimum({"tool": "antigravity-cli", "model": "gemini-4-neon-high", "effort": "high"}, minimum)
    components.validate_agent_minimum({"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh"}, minimum)
    components.validate_agent_minimum({"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"}, minimum)

    # Below-floor tiers and conflicting model/effort pairings fail closed.
    for rejected in (
        {"tool": "antigravity-cli", "model": "gemini-4-neon-low"},
        {"tool": "antigravity-cli", "model": "gemini-4-neon-low", "effort": "low"},
        {"tool": "antigravity-cli", "model": "gemini-4-neon-medium"},
        {"tool": "antigravity-cli", "model": "gemini-4-neon-high", "effort": "low"},
        {"tool": "antigravity-cli", "model": "gemini-4-neon-high", "effort": "xhigh"},
        {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "high"},
    ):
        with pytest.raises(ValueError):
            components.validate_agent_minimum(rejected, minimum)

    # Leaf binding resolution upgrades gemini-4-neon-high -> gemini-4-neon-xhigh on --effort xhigh.
    leaf = {"role": "reviewer", "backend_request": dict(minimum), "invocation_minimum": dict(minimum)}
    upgraded, _ = model_routing.resolve_leaf_binding(
        {"bindings": {"implementer": {"tool": "codex"}}},
        leaf,
        model_routing.LeafBindingRequest(effort="xhigh"),
    )
    assert upgraded == {"tool": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh"}
    components.validate_agent_minimum(upgraded, minimum)
