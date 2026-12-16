"""Control signals, budget decisions and original evidence at Autopilot boundaries."""

import hashlib
import json
from pathlib import Path

import pytest
from fixtures.workflow_support import definition, grant, imported, leaf

from ergora.agents import mcp_audit
from ergora.autopilot import (
    _acceptance,
    _agent_receipts,
    _control_flow,
    _owner_receipts,
    _provenance,
    _scheduler,
    _settlement,
    engine,
    profiles,
)
from ergora.configuration import catalog, role_contracts
from ergora.definitions import graph_contracts, workflows
from ergora.interfaces import cli, tui
from ergora.runtime import processes
from ergora.storage.state import now

ROUTES = {"source": "root/check", "default": "root/prepare", "routes": {"local": "root/edit"}}
STOP = {"producer": "root/prepare", "dispositions": ["diagnosis_only", "infra_blocked"]}


@pytest.fixture
def project(base):
    state, _, tmp_path = base
    repo = tmp_path / "repo"
    repo.mkdir()
    document = {"id": "demo", "repo": str(repo), "schema_version": 1, "revision": 1,
                "created": now(), "bindings": catalog.DEFAULT_BINDINGS}
    with state.transaction() as db:
        db.execute("INSERT INTO projects VALUES (?, ?)", ("demo", json.dumps(document)))
    return base


def _workflow(agent, **fields):
    nodes = [leaf(name, agent) for name in ("prepare", "edit", "check")]
    nodes[1]["depends_on"] = ["prepare"]
    nodes[2]["depends_on"] = ["edit"]
    doc = definition("control-test", nodes)
    doc["limits"]["concurrency"] = 1
    return {**doc, **fields}


def _config(project, **fields):
    imported(project, _workflow(project[1], **fields))
    return {"project": "demo", "workflow": "control-test", "goal": "Check execution", "mode": "text-only"}


def _provider(monkeypatch, *, response="ready", route=None):
    calls = []

    def respond(argv, _cwd, output, _timeout, stdin, *_args, **_kwargs):
        path = next(name for name in ("prepare", "edit", "check") if f"Target Leaf: root/{name}" in stdin)
        calls.append(path)
        result = {"summary": path, "decision": "approve", "artifacts": {"response": response}}
        if path == "check" and route is not None:
            result["artifacts"]["revise_route"] = route
            if calls.count(path) == 1:
                result["decision"] = "request-changes"
        Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps(result), encoding="utf-8")
        output.mkdir()
        return {"status": "succeeded", "returncode": 0, "output": str(output)}

    monkeypatch.setattr(processes, "run", respond)
    return calls


@pytest.mark.parametrize("policy", [
    {**ROUTES, "source": "root/unknown"}, {**ROUTES, "default": "root/missing"},
    {**ROUTES, "routes": {"bad": "root/check"}}, {**ROUTES, "source": "root/prepare"},
])
def test_compiler_rejects_unsafe_routes(base, policy):
    state, agent, _ = base
    with pytest.raises(ValueError, match="revise_routes"):
        imported(base, _workflow(agent, revise_routes=policy))
        workflows.preview(state.root, "control-test", "1.0.0", grant())


def test_control_bindings_require_readonly_stop_and_protect_blind_and_feedback(base):
    state, agent, _ = base
    imported(base, _workflow(agent, revise_routes=ROUTES, stop_on=STOP))
    composition = workflows.preview(state.root, "control-test", "1.0.0", grant())
    leaves = graph_contracts.flatten_composition_leaves(composition)
    with pytest.raises(ValueError, match="blind"):
        graph_contracts.admit_workflow_topology(leaves, bindings=composition, blind_paths=frozenset({"root/prepare"}))
    with pytest.raises(ValueError, match="revise_routes"):
        graph_contracts.admit_workflow_topology(leaves, bindings=composition, rule={"feedback_node": "root/prepare"})
    with pytest.raises(ValueError, match="stop_on"):
        graph_contracts.admit_workflow_topology(leaves, bindings={"stop_on": {**STOP, "dispositions": ["a", "a"]}})
    leaves[0]["readonly_safe"] = False
    with pytest.raises(ValueError, match="read-only"):
        graph_contracts.admit_workflow_topology(leaves, bindings=composition)


def test_original_route_selects_revision_and_records_retained_leaves(project, monkeypatch):
    state, _, _ = project
    calls = _provider(monkeypatch, route="local")
    config = _config(project, revise_routes=ROUTES)
    run = engine.start_run(state, raw_config=config)
    assert run["status"] == "awaiting_acceptance", run["stop_reason"]
    assert calls == ["prepare", "edit", "check", "edit", "check"]
    assert run["round_history"][0]["revise_target"] == "root/edit"
    assert run["round_history"][0]["revise_route"] == "local"
    assert run["node_states"]["root/prepare"]["completed_round"] == 1
    last = state.root / "runs" / run["node_states"]["root/check"]["last_run_id"] / "result.json"
    last.chmod(0o600)
    last.write_bytes(last.read_bytes() + b" ")
    with pytest.raises(ValueError, match="SHA-256"):
        _acceptance.verified_revision(engine._prepare_advance_context(state, run["run_id"]), run)
    assert _control_flow.revision_choice(ROUTES, None)["revise_target"] == "root/prepare"
    with pytest.raises(ValueError, match="Owner revision"):
        _owner_receipts._revision_target(run["admission"], {"revise_route": "local", "revise_target": "root/prepare"})


def test_unknown_route_fails_closed(project, monkeypatch):
    calls = _provider(monkeypatch, route="other")
    config = {**_config(project), "loop": {"revise_routes": ROUTES}}
    run = engine.start_run(project[0], raw_config=config)
    assert run["status"] == "failed" and calls == ["prepare", "edit", "check"]
    assert run["round"] == 1 and not run["acceptance_report"]
    with pytest.raises(ValueError, match="Unknown revise_route"):
        _control_flow.revision_choice(ROUTES, "other")


def test_budget_before_first_attempt_and_concurrency(project):
    state, _, _ = project
    calls = []

    def runner(ticket):
        calls.append(ticket["leaf"]["path"])
        return {"status": "succeeded", "result": {"summary": "checked", "decision": "approve"}}

    config = {**_config(project), "budget": {"wall_seconds": 20, "min_leaf_start_seconds": 30, "max_concurrency": 3}}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert run["status"] == "awaiting_decision" and not calls
    pending = run["pending_decision"]
    assert (pending["kind"], pending["phase"], pending["reason"]) == ("budget_exhausted", "before", "insufficient_leaf_headroom")
    assert pending["required_min_start_seconds"] == 30 and pending["remaining_wall_seconds"] <= 20
    assert all(n["attempts"] == 0 and n["status"] == "pending" for n in run["node_states"].values())
    directory = state.root / "autopilot" / "runs" / run["run_id"]
    changed = {**run, "config": {**run["config"], "budget": {**run["config"]["budget"], "min_leaf_start_seconds": 0}}}
    with pytest.raises(ValueError, match="original admission"):
        _provenance.read_admitted_leaf_bindings(directory, changed)
    events = engine.read_run_events(state, run["run_id"])
    for record in (run["admission"], events["events"][0]["details"]):
        assert record["effective_max_concurrency"] == 1 and record["configured_max_concurrency"] == 3
    snapshot = tui._snapshot_from_run_and_events(run, events)
    assert "max_concurrency=1" in tui._format_autopilot_panel_text(snapshot)
    assert tui._snapshot_from_run_and_events({**run, "admission": {}}, events)["max_concurrency"] == 3
    resumed = engine.decide_run(state, run["run_id"], "extend", options=engine.DecisionOptions(
        expected_decision_id=pending["decision_id"], wall_seconds=60, leaf_runner=runner))
    assert resumed["status"] == "awaiting_acceptance", resumed["stop_reason"]
    assert calls == ["root/prepare", "root/edit", "root/check"]


@pytest.mark.parametrize("disposition", STOP["dispositions"])
def test_stop_without_acceptance_and_recovery(project, monkeypatch, disposition):
    state, _, _ = project
    response = json.dumps({"stop_disposition": disposition, "evidence_refs": ["receipt line 10"]})
    calls = _provider(monkeypatch, response=response)
    config = {**_config(project, stop_on=STOP), "auto_accept": True}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    if disposition == "infra_blocked":
        with monkeypatch.context() as patch:
            original = _settlement.diagnostic_exit

            def crash(ctx, data):
                if data["node_states"][STOP["producer"]]["status"] == "completed":
                    raise InterruptedError("after commit")
                return original(ctx, data)

            patch.setattr(_settlement, "diagnostic_exit", crash)
            with pytest.raises(InterruptedError, match="after commit"):
                engine.advance_run(state, run["run_id"])
    done = engine.advance_run(state, run["run_id"])
    assert done["status"] == "stopped" and done["stop_reason"] == f"diagnostic_stop:{disposition}"
    assert done["diagnostic_stop"] == {"producer": STOP["producer"], "disposition": disposition,
                                       "result_sha256": done["node_states"][STOP["producer"]]["output_sha256"],
                                       "evidence": ["receipt line 10"]}
    assert done["acceptance_report"] is None and done["pending_decision"] is None
    for path in ("root/edit", "root/check"):
        assert done["node_states"][path]["attempts"] == 0 and done["node_states"][path]["status"] == "pending"
    assert engine.advance_run(state, run["run_id"])["status"] == "stopped"
    assert calls == ["prepare"]


def test_missing_diagnostic_evidence_blocks_release(project, monkeypatch):
    calls = _provider(monkeypatch, response='{"disposition":"diagnosis_only"}')
    run = engine.start_run(project[0], raw_config=_config(project, stop_on=STOP))
    assert run["status"] == "failed" and "evidence" in run["stop_reason"]
    assert "diagnostic_stop" not in run and calls == ["prepare"]


def _audit_reads(files):
    events = []
    for uri, entry in files.items():
        for offset in range(0, entry["size"], 8192):
            read = {"uri": uri, "sha256": entry["sha256"], "size": entry["size"], "offset": offset,
                    "bytes": min(8192, entry["size"] - offset)}
            events.append(json.dumps({"method": "tools/call", "tool": "read", "success": True, "read": read}).encode())
    with pytest.raises(mcp_audit.IncompleteResourceCoverageError):
        mcp_audit.verify_reads({"files": files}, b"\n".join(events[:-1]))
    coverage = mcp_audit.verify_reads({"files": files}, b"\n".join(events))["attachments"]
    assert coverage.keys() == files.keys()
    assert sum(row["covered_bytes"] for row in coverage.values()) == 261120


def test_large_json_operator_evidence_mixed_modes(project):
    state, _, directory = project
    source = directory / "observations.json"
    raw = json.dumps({"log": "源" * 87036 + "!"}, ensure_ascii=False).encode()
    assert len(raw) == 261120
    source.write_bytes(raw)
    preset = workflows.install_preset(state, "troubleshoot-loop")
    root = preset["root"]
    owner = directory / "frozen"
    owner.mkdir()
    spec = workflows.get(state, root["id"], root["version"])["definition"]
    policy = {"schema_version": 1, "permissions": spec["permissions"], "limits": spec["limits"]}
    workflows.prepare_manifest(state.root, root["id"], root["version"], policy, owner / "manifest")
    manifest = workflows.inspect_manifest(owner / "manifest", material=True)
    leaves = _scheduler.extract_leaves(manifest["composition"])
    config = profiles.normalize_config({"project": "demo", "workflow": preset["id"], "mode": "text-only",
                                        "workspace_dir": str(directory / "repo"), "goal": "Analyze trace"})
    options = engine.StartOptions(auto_advance=False, evidence_files=(source,))
    with pytest.raises(ValueError, match="65536 byte limit.*observations.json.*261120.*--evidence-file"):
        engine._freeze_start_context(config, state.project("demo"), leaves, options, None)
    config["mode"] = "task-mcp"
    config["routing"]["node_overrides"] = {"root/develop": {"mode": "workspace-task-mcp"}}
    context, _ = engine._freeze_start_context(config, state.project("demo"), leaves, options, None)
    run = engine._admission_stub_run(config, leaves, context)
    snapshot, = run["initial_context"]["evidence_files"]
    assert snapshot["sha256"] == hashlib.sha256(raw).hexdigest()
    source.unlink()
    parts = _agent_receipts.scoped_evidence(run, "root/diagnose")
    assert parts == _agent_receipts.scoped_evidence(run, "root/develop")
    assert parts == _agent_receipts.scoped_evidence(run, "root/review")
    assert manifest["composition"]["stop_on"] == {**STOP, "producer": "root/diagnose"}
    assert leaves[-1]["min_start_seconds"] == 600
    assert [item.name for item in parts] == [f"observations.json-part{n:02d}" for n in range(1, 5)]
    prepared = workflows.prepare_input_from_manifest(
        owner / "manifest", "root/diagnose", b"Read measurements", owner / "sample", 131072,
        inventory_root=owner, manifest_digest=manifest["digest"], operator_evidence=parts,
    )
    request = prepared["request"]
    entries = request["operator_evidence"]
    files = {item["uri"]: request["attachment_inventory"]["files"][item["uri"]] for item in entries}
    assert [item["ordinal"] for item in entries] == [1, 2, 3, 4]
    assert b"".join(workflows.read_attachment(owner, item) for item in files.values()) == raw
    _audit_reads(files)


def test_preset_role_filter_without_formal_template(project, capsys):
    state, _, _ = project
    prefix = ["--home", str(state.root), "project"]
    selector = ["demo", "--preset", "troubleshoot-loop"]
    assert cli.main([*prefix, "role-bindings", *selector]) == 0
    roles = {"inspector", "implementer", "reviewer"}
    assert {row["role"] for row in json.loads(capsys.readouterr().out)["roles"]} == roles
    command = [*prefix, "bind-roles", *selector, "--revision", "1", "--tool-model", "codex=gpt-5.4"]
    assert cli.main([*command, "--dry-run"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["resolved_bindings"].keys() == roles
    assert state.project("demo")["revision"] == 1
    assert cli.main([*command, "--preview-sha256", "0" * 64]) != 0
    assert cli.main([*command, "--preview-sha256", preview["preview_sha256"]]) == 0
    assert cli.main([*command, "--dry-run"]) != 0
    assert "troubleshoot-loop" not in role_contracts.TEMPLATES


def test_trial_route_cannot_retain_writer():
    leaves = [
        {"path": "root/prepare", "role": "planner", "readonly_safe": True, "permissions": {"read": ["workspace"]}},
        {"path": "root/edit", "role": "implementer", "ref": {"id": "writer"}, "depends_on": ["root/prepare"],
         "permissions": {"write": ["workspace"], "shell": True}},
        {"path": "root/inspect", "role": "inspector", "readonly_safe": True, "depends_on": ["root/edit"]},
        {"path": "root/check", "role": "reviewer", "readonly_safe": True, "ref": {"id": "review"},
         "depends_on": ["root/inspect"], "review_requirement": "required"},
    ]
    assert graph_contracts.admit_workflow_topology(leaves, bindings={"revise_routes": ROUTES})
    with pytest.raises(ValueError, match="revise_routes"):
        graph_contracts.admit_workflow_topology(leaves, bindings={"revise_routes": {**ROUTES, "default": "root/inspect"}})


@pytest.mark.parametrize("value", [-1, True, 3601, 1.5])
def test_minimum_start_rejects_invalid_budget(value):
    with pytest.raises(ValueError, match="min_leaf_start_seconds"):
        profiles.normalize_config({"project": "demo", "workflow": "sample", "budget": {"min_leaf_start_seconds": value}})


def test_leaf_floor_boundary_and_frozen_grant_options():
    from ergora.autopilot import _pauses

    budget = {"wall_seconds": 600}
    run = {"config": {"budget": budget}}
    leaves = [{"path": "root/check", "min_start_seconds": 600}]
    _control_flow.check_headroom(run, leaves, 424)
    budget["wall_seconds"] = 2400
    _control_flow.check_headroom(run, leaves, 600)
    with pytest.raises(_control_flow.InsufficientHeadroom):
        _control_flow.check_headroom(run, leaves, 424)
    for frozen in ({"owner_clock": {}}, {"admission": {"tool_clock": {}}}, {"config": {"loop": {"benchmark": {}}}}):
        assert not _pauses._can_extend_budget({**run, **frozen}, kind="budget_exhausted")


@pytest.mark.parametrize("marker", [
    '{"stop_disposition":"infra_blocked","evidence":[]}',
    '{"disposition":"infra_blocked","evidence":[" "]}',
    '{"disposition":"infra_blocked","disposition":"diagnosis_only","evidence":["trace"]}',
    '{"stop_disposition":"infra_blocked","evidence":["trace"]',
])
def test_invalid_stop_marker(marker):
    with pytest.raises(ValueError):
        _control_flow.stop_marker(marker, STOP["dispositions"])
    assert _control_flow.stop_marker("Proceed with the repro", STOP["dispositions"]) is None
