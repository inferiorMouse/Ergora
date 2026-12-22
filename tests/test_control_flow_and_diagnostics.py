"""Control signals, budget decisions and original evidence at Autopilot boundaries."""

import hashlib
import json
import sys
from pathlib import Path

import pytest
from fixtures.workflow_support import definition, grant, imported, leaf

import ergora.agents.mcp.audit as mcp_audit
from ergora.autopilot.attempts import _agent_receipts, _routing
from ergora.autopilot.coordination import _scheduler, engine
from ergora.autopilot.inputs import _provenance
from ergora.autopilot.policy import _control_flow, profiles
from ergora.autopilot.prompts import _staging, _tasks, _tickets, _upstream
from ergora.autopilot.settlement import _acceptance, _settlement
from ergora.autopilot.state import _owner_receipts
from ergora.configuration import catalog, role_contracts
from ergora.definitions import graph_contracts, workflows
from ergora.graph import kernel
from ergora.identity import canonical_sha256
from ergora.interfaces import cli
from ergora.interfaces.tui import _tui_progress
from ergora.runtime.process import processes
from ergora.storage.state import State, now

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


def _provider(monkeypatch, *, response="ready", route: object = ..., rejection_summary=None):
    calls = []

    def respond(argv, _cwd, output, _timeout, stdin, *_args, **_kwargs):
        path = next(name for name in ("prepare", "edit", "check") if f"Target Leaf: root/{name}" in stdin)
        calls.append(path)
        result = {"summary": path, "decision": "approve", "artifacts": {"response": response}}
        if path == "check" and route is not ...:
            result["artifacts"]["revise_route"] = route
            if calls.count(path) == 1:
                result["decision"] = "request-changes"
                if rejection_summary is not None:
                    result["summary"] = rejection_summary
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
    projection = engine.project_session_next(state, run["run_id"])
    snapshot = _tui_progress.snapshot_from_projection(projection, run, events)
    assert "max_concurrency=1" in _tui_progress.format_autopilot_panel_text(snapshot)
    assert _tui_progress.snapshot_from_projection(projection, {**run, "admission": {}}, events)["max_concurrency"] == 3
    resumed = engine.decide_run(state, run["run_id"], "extend", options=engine.DecisionOptions(
        expected_decision_id=pending["decision_id"], wall_seconds=60, leaf_runner=runner))
    assert resumed["status"] == "awaiting_acceptance", resumed["stop_reason"]
    assert calls == ["root/prepare", "root/edit", "root/check"]


@pytest.mark.parametrize("disposition", STOP["dispositions"])
def test_stop_without_acceptance_and_recovery(project, monkeypatch, disposition):
    state, _, _ = project
    (project[2] / "repo/trace.log").write_text("observed failure")
    response = json.dumps({"stop_disposition": disposition, "evidence_refs": ["trace.log"]})
    calls = _provider(monkeypatch, response=response)
    config = {**_config(project, stop_on=STOP), "auto_accept": True, "inputs": {"context_files": ["trace.log"]}}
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
    assert done["diagnostic_stop"] == {"producer": STOP["producer"], "stop_disposition": disposition,
                                       "result_sha256": done["node_states"][STOP["producer"]]["output_sha256"],
                                       "evidence_refs": ["trace.log"]}
    assert done["acceptance_report"] is None and done["pending_decision"] is None
    for path in ("root/edit", "root/check"):
        assert done["node_states"][path]["attempts"] == 0 and done["node_states"][path]["status"] == "pending"
    assert engine.advance_run(state, run["run_id"])["status"] == "stopped"
    assert calls == ["prepare"]


@pytest.mark.parametrize("refs", [None, ["invented.log"], ["repo/unread.py"], ["trace.log", "invented.log"]])
def test_missing_diagnostic_evidence_blocks_release(project, monkeypatch, refs):
    marker = {"stop_disposition": "diagnosis_only", **({"evidence_refs": refs} if refs else {})}
    calls = _provider(monkeypatch, response=json.dumps(marker))
    (project[2] / "repo/trace.log").write_text("observed failure")
    config = {**_config(project, stop_on=STOP), "inputs": {"context_files": ["trace.log"]}}
    run = engine.start_run(project[0], raw_config=config)
    assert run["status"] == "failed" and "evidence" in run["stop_reason"]
    assert "diagnostic_stop" not in run and calls == ["prepare"]


def _audit_reads(files):
    events = []
    for uri, entry in files.items():
        for offset in range(0, entry["size"], 8192):
            read = {"uri": uri, "sha256": entry["sha256"], "size": entry["size"], "offset": offset,
                    "bytes": min(8192, entry["size"] - offset)}
            events.append(json.dumps({"method": "tools/call", "tool": "read", "success": True, "read": read}).encode())
    partial = b"\n".join(events[:-1])
    coverage = mcp_audit.verify_reads({"files": files}, partial)["attachments"]
    last = json.loads(events[-1])["read"]
    assert coverage[last["uri"]]["covered_bytes"] == last["offset"]
    with pytest.raises(mcp_audit.IncompleteResourceCoverageError):
        mcp_audit.verify_reads({"files": files, "exhaustive_ingestion": [last["uri"]]}, partial)
    scope = {"files": files, "tools": ["read"], "run_id": "f" * 32}
    scope_sha = hashlib.sha256(json.dumps(scope, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    records, delivered = [], set()
    for event in map(json.loads, events):
        read = event["read"]
        args = {"uri": read["uri"], "offset": read["offset"]}
        op = {**args, "attempt": scope["run_id"], "commit": None, "tool": "read", "success": True,
              "arguments_sha256": canonical_sha256(args), "output_sha256": canonical_sha256(read)}
        delivered.add(op["output_sha256"])
        records.append(json.dumps({**event, "scope_sha256": scope_sha, "operation": op,
                                   "operation_sha256": canonical_sha256(op)}).encode())
    raw = b"\n".join(records)
    observed = set()
    unmatched = mcp_audit.verify_reads(scope, raw, delivered_output_digests=frozenset(), observed_uris=observed)
    assert not observed and not unmatched["attachments"]
    coverage = mcp_audit.verify_reads(scope, raw, delivered_output_digests=frozenset(delivered),
                                      observed_uris=observed)["attachments"]
    assert observed == files.keys()
    marker = json.dumps({"stop_disposition": "diagnosis_only", "evidence_refs": [next(iter(files))]})
    assert _control_flow.stop_marker(marker, STOP["dispositions"], observed_refs=observed)
    with pytest.raises(ValueError):
        _control_flow.stop_marker(marker, STOP["dispositions"], observed_refs=set())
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
        engine._freeze_start_context(config, state.project("demo"), {"leaves": leaves}, options, None).resolve()
    config["mode"] = "task-mcp"
    config["routing"]["node_overrides"] = {"root/develop": {"mode": "workspace-task-mcp"}}
    context = engine._freeze_start_context(config, state.project("demo"), {"leaves": leaves}, options, None).resolve()
    run = engine._admission_stub_run(config, leaves, context)
    snapshot, = run["initial_context"]["evidence_files"]
    assert snapshot["sha256"] == hashlib.sha256(raw).hexdigest()
    source.unlink()
    parts = _agent_receipts.scoped_evidence(run, "root/develop")
    assert parts == _agent_receipts.scoped_evidence(run, "root/review")
    assert "stop_on" not in manifest["composition"] and not leaves[-1].get("min_start_seconds")
    assert [item.name for item in parts] == [f"observations.json-part{n:02d}" for n in range(1, 5)]
    prepared = workflows.prepare_input_from_manifest(
        owner / "manifest", "root/develop", b"Read measurements", owner / "sample", 131072,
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
    roles = {"implementer", "reviewer"}
    assert {row["role"] for row in json.loads(capsys.readouterr().out)["roles"]} == roles
    before = state.project("demo")
    command = [*prefix, "bind-roles", *selector, "--revision", "1", "--tool-model", "codex=gpt-5.4"]
    assert cli.main([*command, "--dry-run"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["resolved_bindings"].keys() == roles
    assert state.project("demo")["revision"] == 1
    assert cli.main([*command, "--preview-sha256", "0" * 64]) != 0
    assert state.project("demo") == before
    assert cli.main([*command, "--preview-sha256", preview["preview_sha256"]]) == 0
    after = state.project("demo")
    assert after["revision"] == before["revision"] + 1
    assert after["bindings"] == {**before["bindings"], **preview["resolved_bindings"]}
    assert before["bindings"] != after["bindings"]
    assert cli.main([*prefix, "bind-roles", *selector, "--revision", "2", "--set", "experiment-planner=codex"]) != 0
    assert state.project("demo") == after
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
    roles = {"planner": "root/prepare", "writer": "root/edit", "reviewer": "root/check"}
    assert graph_contracts.admit_workflow_topology(leaves, bindings={"trial_roles": roles}, rule={"revise_from": "root/edit"})
    with pytest.raises(ValueError, match="revise_from must rerun the trial writer"):
        graph_contracts.admit_workflow_topology(leaves, bindings={"trial_roles": roles}, rule={"revise_from": "root/check"})
    assert graph_contracts.admit_workflow_topology(leaves, bindings={"trial_roles": roles, "revise_routes": ROUTES})
    with pytest.raises(ValueError, match="revise_routes"):
        graph_contracts.admit_workflow_topology(leaves, bindings={"trial_roles": roles,
                                                               "revise_routes": {**ROUTES, "default": "root/inspect"}})


@pytest.mark.parametrize("value", [-1, True, 3601, 1.5])
def test_minimum_start_rejects_invalid_budget(value):
    with pytest.raises(ValueError, match="min_leaf_start_seconds"):
        profiles.normalize_config({"project": "demo", "workflow": "sample", "budget": {"min_leaf_start_seconds": value}})


def test_leaf_floor_boundary_and_frozen_grant_options():
    from ergora.autopilot.settlement import _pauses

    budget = {"wall_seconds": 600}
    run = {"config": {"budget": budget}}
    leaves = [{"path": "root/check", "min_start_seconds": 600}]
    for wall in (599, 600, 601, 2400):
        budget["wall_seconds"] = wall
        _control_flow.check_headroom(run, leaves, 424)
    budget["min_leaf_start_seconds"] = 600
    _control_flow.check_headroom(run, leaves, 600)
    with pytest.raises(_control_flow.InsufficientHeadroom):
        _control_flow.check_headroom(run, leaves, 424)
    for frozen in ({"owner_clock": {}}, {"admission": {"tool_clock": {}}}, {"config": {"loop": {"benchmark": {}}}}):
        assert not _pauses._can_extend_budget({**run, **frozen}, kind="budget_exhausted")


@pytest.mark.parametrize("marker", [
    '{"stop_disposition":"infra_blocked","evidence":[]}',
    '{"stop_disposition":"diagnosis_only","evidence":["trace"],"evidence_refs":["trace"]}',
    '{"disposition":"infra_blocked","evidence":[" "]}',
    '{"disposition":"infra_blocked","disposition":"diagnosis_only","evidence":["trace"]}',
    '{"stop_disposition":"infra_blocked","evidence":["trace"]',
])
def test_invalid_stop_marker(marker):
    with pytest.raises(ValueError):
        _control_flow.stop_marker(marker, STOP["dispositions"])
    assert _control_flow.stop_marker("Proceed with the repro", STOP["dispositions"]) is None
    report = json.dumps({"evidence": ["trace"], "summary": "Continue"})
    assert _control_flow.stop_marker(report, STOP["dispositions"]) is None


@pytest.mark.skipif(sys.platform != "linux", reason="Native owner receipts require Linux")
@pytest.mark.parametrize("response", ["ready", "P1 preserve the original attempt"])
def test_null_revision_route_retains_original_owner_attempt(project, monkeypatch, response):
    state, _, _ = project
    calls = _provider(monkeypatch, route=None, response=response, rejection_summary=response)
    routes = {**ROUTES, "default": "root/edit", "routes": {"all": "root/prepare"}}
    run = engine.start_run(state, raw_config=_config(project, revise_routes=routes),
                           options=engine.StartOptions(owner_receipts=True))
    assert run["status"] == "awaiting_acceptance", run["stop_reason"]
    assert calls == ["prepare", "edit", "check", "edit", "check"]
    first = run["round_history"][0]
    assert first["revise_route"] is None and first["revise_target"] == "root/edit"
    if response.startswith("P1"):
        blocker, = run["feedback_notes"]
        assert blocker["binding"] is True and response in blocker["note"]
    reopened = State(state.root)
    decision = engine.inspect_run(reopened, run["run_id"])["pending_decision"]
    done = engine.decide_run(reopened, run["run_id"], "approve",
                             engine.DecisionOptions(expected_decision_id=decision["decision_id"]))
    assert done["status"] == "completed"
    for path, node in done["node_states"].items():
        prior = first["node_states"][path]
        for key in ("last_run_id", "last_input_digest"):
            assert (node[key] == prior[key]) == (path == "root/prepare")
    directory = state.root / "autopilot" / "runs" / run["run_id"]
    assert _owner_receipts.confirm_acceptance(directory, done)


@pytest.mark.parametrize("stop", [False, True])
def test_parallel_diagnostic_checks_marker_before_unsent_sibling(project, monkeypatch, stop):
    state, agent, _ = project
    document = _workflow(agent, stop_on={**STOP, "producer": "root/edit"})
    document["nodes"][1]["depends_on"] = []
    document["nodes"][2]["depends_on"] = ["prepare", "edit"]
    document["limits"]["concurrency"] = 2
    imported(project, document)
    (project[2] / "repo/trace.log").write_text("observed failure")
    response = '{"stop_disposition":"diagnosis_only","evidence_refs":["trace.log"]}' if stop else "continue"
    calls = _provider(monkeypatch, response=response)
    submit = kernel.ThreadPoolExecutor.submit

    def complete_first(pool, *args, **kwargs):
        future = submit(pool, *args, **kwargs)
        future.result(timeout=30)
        return future

    monkeypatch.setattr(kernel.ThreadPoolExecutor, "submit", complete_first)
    config = {"project": "demo", "workflow": "control-test", "goal": "Check execution", "mode": "text-only",
              "inputs": {"context_files": ["trace.log"]}, "budget": {"max_concurrency": 2}}
    done = engine.start_run(state, raw_config=config)
    assert done["admission"]["effective_max_concurrency"] == 2
    if stop:
        assert done["status"] == "stopped" and done["stop_reason"] == "diagnostic_stop:diagnosis_only"
        assert calls == ["edit"]
    else:
        assert done["status"] == "awaiting_acceptance", done["stop_reason"]
        assert calls == ["edit", "prepare", "check"]
        assert done["node_states"]["root/prepare"]["status"] == "completed"


def test_post_staging_headroom_cleans_before_booking_and_resumes(project, monkeypatch):
    state, _, _ = project
    epoch = 1_700_000_000.0
    calls, booked, staged = [], [], []
    stage = workflows.stage_manifest_input
    book = _tickets._book_prepared_tickets

    def clock():
        return epoch

    def after_stage(*args, **kwargs):
        nonlocal epoch
        result = stage(*args, **kwargs)
        if args[1] == "root/edit" and not staged:
            staged.append(args[3])
            epoch += 75
        return result

    def booking(*args):
        booked.extend(item[0]["path"] for item in args[2])
        return book(*args)

    def runner(ticket):
        calls.append(ticket["leaf"]["path"])
        return {"status": "succeeded", "summary": "Checked", "verdict": "approve"}

    monkeypatch.setattr(workflows, "stage_manifest_input", after_stage)
    monkeypatch.setattr(_tickets, "_book_prepared_tickets", booking)
    config = {**_config(project), "budget": {"wall_seconds": 100, "min_leaf_start_seconds": 30}}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(clock=clock, leaf_runner=runner))
    pending = run["pending_decision"]
    assert pending["reason"] == "insufficient_leaf_headroom" and 0 < pending["remaining_wall_seconds"] < 30
    assert booked == calls == ["root/prepare"] and not staged[0].exists()
    assert run["input_seq"] == 1
    node = run["node_states"]["root/edit"]
    assert node["status"] == "pending" and node["attempts"] == 0 and node["last_run_id"] is None
    prior = run["node_states"]["root/prepare"]["last_run_id"]
    done = engine.decide_run(state, run["run_id"], "extend", options=engine.DecisionOptions(
        expected_decision_id=pending["decision_id"], wall_seconds=120, clock=clock, leaf_runner=runner))
    assert done["status"] == "awaiting_acceptance", done["stop_reason"]
    assert booked == calls == ["root/prepare", "root/edit", "root/check"]
    assert done["input_seq"] == 3
    assert done["node_states"]["root/prepare"]["last_run_id"] == prior


def test_factual_retry_with_dependency_fits_exact_compact_boundary(project, monkeypatch):
    state, _, _ = project
    _provider(monkeypatch)
    config = {**_config(project), "inputs": {"extra": {"leaf_projections": {"root/check": "reviewer_factual_manifest"}}}}
    run = engine.start_run(state, raw_config=config)
    assert run["status"] == "awaiting_acceptance", run["stop_reason"]
    ctx = engine._prepare_advance_context(state, run["run_id"])
    manifest = workflows.inspect_manifest(ctx.run_dir / "manifest", material=True, include_inventory=True)
    composition = manifest["composition"]
    leaf = next(item for item in run["leaves"] if item["path"] == "root/check")
    path = leaf["path"]
    upstream, refs, _, _, _ = _upstream.format_upstream_evidence(ctx, run, leaf)
    assert [ref["instance"] for ref in refs] == ["root/edit"]
    context = (upstream, {}, None)

    def size(task):
        return _routing._compiled_prompt_bytes(composition, path, task)

    original = size(_tasks.build_leaf_task(run, leaf, upstream=upstream))
    node = run["node_states"][path]
    node["retry_context"] = {"round": 1, "previous_run_id": node["last_run_id"], "reason": "timeout " * 24}
    compact = _tasks._compose_leaf_task(run, leaf, context, compact=True)
    full = _tasks.build_leaf_task(run, leaf, upstream=upstream)
    limit = size(compact)
    assert original < limit < size(full)
    run["config"]["budget"]["max_prompt_bytes"] = limit
    bindings = _tickets.bind_tickets(run, ctx.run_dir, [leaf], manifest)
    tasks = _staging._compile_leaf_tasks(ctx, run, [leaf], (composition, bindings))
    (_, task, _, attempt, _), = tasks
    assert task.content == compact.content and size(task) == limit
    assert task.retry_diagnostic_sha256 and task.factual_tail_sha256
    staged = _staging._stage_prepared_inputs(ctx, run, tasks, manifest, None)
    assert staged is not None
    _, directory, _, prepared, _, _, _, _ = staged[0][0]
    assert (directory / "task.txt").read_bytes() == task.content
    entry = {"agent_run_id": attempt, "input_digest": prepared["digest"], "input_dir": directory, "used_custom_runner": False}
    _tickets._mark_reserved_leaf(run, leaf, entry, prepared["request"]["task_sha256"], factual_tail_sha=task.factual_tail_sha256)
    _tickets._record_retry_diagnostic_digest(run, attempt, task.retry_diagnostic_sha256)
    opening = _tasks.OpeningAttempt(1, attempt, task.shared_size)
    _tasks.verify_leaf_task_prefix(task.content, run, leaf, opening, upstream)
    with pytest.raises(ValueError, match="retry diagnostic differs"):
        _tasks.verify_leaf_task_prefix(task.content.replace(b"attempt=", b"attempt?"), run, leaf, opening, upstream)


@pytest.mark.skipif(sys.platform != "linux", reason="Task MCP admission requires Linux")
def test_compiled_overflow_spills_verified_response(project):
    pytest.importorskip("mcp")
    state, _, _ = project
    config = {**_config(project), "mode": "task-mcp"}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    ctx = engine._prepare_advance_context(state, run["run_id"])
    composition = workflows.inspect_manifest(ctx.run_dir / "manifest", material=True)["composition"]
    by_path = {item["path"]: item for item in run["leaves"]}
    producer, leaf = by_path["root/edit"], by_path["root/check"]
    ref = {"instance": producer["path"], "run_id": "a" * 32, "input_digest": "b" * 64, "result_sha256": "c" * 64}

    def entry_for(text):
        doc = {"summary": "verified", "artifacts": {"response": text}}
        receipt = _agent_receipts.VerifiedLeafReceipt({}, doc, {}, b"", 1)
        lines = _upstream.render_original_upstream(ref, doc, producer["role"])
        return _upstream._UpstreamEntry(producer, ref["run_id"], lines, ref, receipt, text, len(text))

    def inline(entry):
        return _tasks.build_leaf_task(run, leaf, upstream=["", _tasks.UPSTREAM_HEADING, *entry.inline_lines])

    limit = _routing._COMPOSITION_PROMPT_CEILING
    entry = entry_for("x" * (limit - len(inline(entry_for("x")).content)))
    task = inline(entry)
    assert len(task.content) <= limit < _routing._compiled_prompt_bytes(composition, leaf["path"], task)
    lines, records = _upstream._fit_upstream_entries(ctx, run, leaf, [entry], ({}, composition))
    record, = records
    assert record["uri"] in "\n".join(lines)
    assert (ctx.run_dir / "artifacts" / record["uri"]).read_text() == entry.response_text
    assert _routing._compiled_prompt_bytes(composition, leaf["path"], _tasks.build_leaf_task(run, leaf, upstream=lines)) <= limit


def test_preset_http_filters_inspection_preview_and_apply(project):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from ergora.interfaces.http.web import create_app

    state, _, _ = project
    client = TestClient(create_app(state.root), base_url="http://127.0.0.1")
    url = "/api/projects/demo/role-bindings"
    selector = {"preset": "troubleshoot-loop"}
    roles = {"implementer", "reviewer"}
    assert {row["role"] for row in client.get(url, params=selector).json()["roles"]} == roles
    headers = {"x-ergora-request": "1"}
    request = {**selector, "revision": 1, "tool_models": {"codex": "gpt-5.4"}}
    preview = client.post(url + "/preview", headers=headers, json=request).json()
    assert preview["resolved_bindings"].keys() == roles
    assert client.get(url, params={**selector, "template": "large-change"}).is_client_error
    body = {**selector, "revision": 1, "bindings": preview["resolved_bindings"], "preview_sha256": preview["preview_sha256"]}
    assert client.put(url, headers=headers, json={**body, "preset": "engineering-review"}).is_client_error
    assert state.project("demo")["revision"] == 1
    assert client.put(url, headers=headers, json=body).status_code == 200
    assert state.project("demo")["revision"] == 2
