"""Profile inheritance, parallel reservations and recovery of runtime timeout grants."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fixtures import autopilot_support as persistence
from fixtures import workflow_support

from ergora.agents.tools import job_tool
from ergora.autopilot.attempts import _completion, _outcomes
from ergora.autopilot.coordination import engine
from ergora.autopilot.dispatch import _dispatch, _invocation
from ergora.autopilot.policy import profiles
from ergora.autopilot.policy._types import ExecContext, LeafOutcome
from ergora.autopilot.prompts import _staging, _tickets
from ergora.autopilot.state import _store
from ergora.configuration import projects
from ergora.definitions import graph_contracts, workflows
from ergora.runtime.jobs import JobHandle, JobObservation
from ergora.runtime.jobs.local import LocalJobRunner
from ergora.storage.state import State

HARD = "leaf_timeout_seconds"
IDLE = "inactivity_timeout_seconds"
REVIEW = "engineering-review"
ROOT_ID = "ergora-orthogonal-review"

pytestmark = pytest.mark.usefixtures("supported_headless_preflight")


@pytest.fixture
def state(tmp_path):
    control = State(tmp_path / "control")
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    projects.create(control, "demo", repo)
    return control


def _config(workflow, **settings):
    return {"project": "demo", "workflow": workflow, "goal": "Review the submitted change", **settings}


def _pair(hard, hard_source, idle, idle_source):
    return {HARD: {"value": hard, "source": f"{hard_source}.{HARD}"},
            IDLE: {"value": idle, "source": f"{idle_source}.{IDLE}"}}


@pytest.mark.parametrize(("wall", "review", "command", "leaf_cap", "prior"), [
    (10, None, 120, None, None), (599, 80, 0, None, None), (600, 80, 20, None, None),
    (601, 80, 20, None, None), (86_400, 4200, 300, 7200, None), (7200, 2400, 120, 3600, 47),
])
def test_writer_invocation_preserves_downstream_budget(tmp_path, monkeypatch, wall, review, command, leaf_cap, prior):
    slots = graph_contracts.TrialRoles("planner", "writer", "reviewer")
    monkeypatch.setattr(_staging, "trial_slots", lambda run: slots)
    leaf = {"path": slots.writer, "role": "implementer", "permissions": {}}
    policy = _pair(leaf_cap, "budget", wall, "budget")
    policy[IDLE]["source"] = "effective_hard_deadline"
    now = 10
    ctx = ExecContext(State(tmp_path / "state"), tmp_path, clock=lambda: now)
    run = {"config": {"mode": "text-only", "budget": {"wall_seconds": wall}},
           "project": "demo", "run_id": "a" * 32, "round": 1, "leaves": [leaf],
           "admission": {"resolved_timeouts": {slots.reviewer: {HARD: {"value": review}}}},
           "node_states": {slots.writer: {}, slots.reviewer: {}}}
    node = run["node_states"][slots.writer]
    if command:
        run["config"]["acceptance_command"] = {"timeout_seconds": command}
    if prior:
        node["timeout_grant"] = {"round": 1, "deadline": now + prior, "deadline_epoch": now + prior,
                                 "booked_monotonic": 0, "booked_epoch": 0, "source": HARD, "has_leaf_timeout_cap": True}
    monkeypatch.setattr(_completion, "load_admitted_acceptance_command", lambda _dir, run: run["config"].get("acceptance_command"))
    _staging._sample_campaign_time(run, ctx, leaf, policy, now)
    _staging._sample_campaign_time(run, ctx, {"path": slots.reviewer}, policy, now)
    assert "campaign_time" not in run["node_states"][slots.reviewer]
    sample = node["campaign_time"]
    entry = {"input_dir": str(tmp_path / "inputs" / "writer"), "input_digest": "b" * 64,
             "agent_run_id": "c" * 32, "remaining_seconds": wall, "window_deadline": now + wall, "campaign_time": sample}
    ticket = _tickets._dispatch_ticket(run, leaf, entry, (b"task", [], []), _tickets.TicketBinding({}, policy))
    reserved, grant = _tickets._reserve_deadline(ticket, run, now, now)
    assert grant["deadline"] <= now + (prior or leaf_cap or wall)
    assert sample["capture_teardown_reserve_seconds"] > 0
    assert 0 < sample["downstream_verification_reserve_seconds"] <= (review or wall)
    assert 0 <= sample["acceptance_command_reserve_seconds"] <= command
    assert bool(sample["acceptance_command_reserve_seconds"]) == bool(command)
    assert reserved.hard_timeout_seconds + sample["downstream_verification_reserve_seconds"] <= wall
    launched = []
    captured = []

    def invoke(ctx, current, monitor):
        launched.append(current)
        return LeafOutcome(status="succeeded", summary="", verdict=None, output_sha256=None, response_excerpt=None)

    def capture(ctx, current, result, started, stop):
        captured.append(current)
        return result

    monkeypatch.setattr(_invocation, "_invoke_agent_backend", invoke)
    monkeypatch.setattr(_invocation, "_capture_workspace_outcome", capture)
    _invocation._dispatch_leaf_body(ctx, reserved, now, _invocation._AttemptMonitor(lambda: False))
    assert captured == [reserved]
    writer, = launched
    assert writer.hard_timeout_seconds == pytest.approx(sample["effective_leaf_seconds"])
    assert 0 < writer.hard_timeout_seconds <= writer.inactivity_timeout == writer.timeout
    assert writer.window_deadline == pytest.approx(now + writer.hard_timeout_seconds)
    assert writer.window_deadline + reserved.capture_reserve_seconds == pytest.approx(grant["deadline"])


def test_preset_and_installed_root_defaults(state):
    options = engine.StartOptions(auto_advance=False)
    preset = engine.start_run(state, raw_config=_config(REVIEW), options=options)
    installed = engine.start_run(state, raw_config=_config(ROOT_ID), options=options)
    assert installed["manifest_digest"] == preset["manifest_digest"]
    for run in (preset, installed):
        assert run["config"]["budget"][HARD] == 3600
        assert run["config"]["budget"][IDLE] == 1200
        assert set(run["admission"]["resolved_timeouts"]) == {leaf["path"] for leaf in run["leaves"]}
        for resolved in run["admission"]["resolved_timeouts"].values():
            assert resolved == _pair(3600, "workflow_defaults['root']", 1200, "workflow_defaults['root']")


def test_defaults_bind_to_actual_installed_workflow(state, tmp_path):
    agent = workflows.install_preset(state, "evidence-report")["agents"][0]
    leaf = {**workflow_support.leaf("custom", agent), "role": "inspector"}
    doc = workflow_support.definition(ROOT_ID, [leaf])
    doc["version"] = "2.0.0"
    workflows.import_bundle(state, workflow_support.write_bundle(tmp_path / "custom", doc))
    options = engine.StartOptions(auto_advance=False)
    unpinned = engine.start_run(state, raw_config=_config(ROOT_ID), options=options)
    assert unpinned["workflow"]["version"] == "2.0.0"
    assert unpinned["workflow"]["preset"] is None
    bundled = engine.start_run(state, raw_config=_config(REVIEW), options=options)
    assert bundled["workflow"]["preset"] == REVIEW
    run = engine.start_run(state, raw_config=_config(ROOT_ID, workflow_version=doc["version"]), options=options)
    assert run["workflow"]["version"] == "2.0.0"
    assert run["workflow"]["preset"] is None
    assert run["config"]["budget"]["wall_seconds"] == 1800
    assert run["admission"]["resolved_timeouts"]["root/custom"] == _pair(None, "global_defaults", 1200, "global_defaults")


def test_nested_template_and_fieldwise_profile_inheritance(state, tmp_path):
    installed = workflows.install_preset(state, REVIEW)
    document = workflow_support.definition("nested-reviews", [
        workflow_support.leaf("standalone", installed["agents"][0]),
        workflow_support.child("review", installed["root"]),
    ])
    workflows.import_bundle(state, workflow_support.write_bundle(tmp_path / "nested", document))
    cfg = _config(document["id"])
    options = engine.StartOptions(auto_advance=False)
    nested = "root/review/correctness"
    implicit = engine.start_run(state, raw_config=cfg, options=options)["admission"]["resolved_timeouts"]
    assert implicit["root/standalone"] == _pair(None, "global_defaults", 1200, "global_defaults")
    assert implicit[nested] == _pair(3600, "workflow_defaults['root/review']", 1200, "workflow_defaults['root/review']")

    # An explicit value equal to a default still belongs to the operator after YAML/profile round trips.
    cfg["budget"] = {HARD: 1500, IDLE: 600}
    run = engine.start_run(state, raw_config=cfg, options=options)
    assert run["admission"]["resolved_timeouts"][nested] == _pair(1500, "budget", 600, "budget")
    cfg["routing"] = {"node_overrides": {
        "root": {IDLE: 500}, "root/review": {IDLE: 300}, nested: {HARD: 900},
    }}
    profile = profiles.save_profile(state, "nested", cfg)
    assert profiles.parse_config_bytes(profiles.export_profile_yaml(profile).encode(), ".yaml") == profile["config"]
    run = engine.start_run(state, profile_name="nested", options=options)
    policies = run["admission"]["resolved_timeouts"]
    ancestor = "routing.node_overrides['root/review']"
    assert policies[nested] == _pair(900, f"routing.node_overrides[{nested!r}]", 300, ancestor)
    assert policies["root/review/architecture"] == _pair(1500, "budget", 300, ancestor)
    assert policies["root/standalone"] == _pair(1500, "budget", 500, "routing.node_overrides['root']")
    profiles.save_profile(state, "nested", _config(REVIEW, budget={HARD: 20}))
    assert engine.inspect_run(State(state.root), run["run_id"])["admission"]["resolved_timeouts"] == policies


def test_existing_saved_profile_retains_its_recorded_values_and_digest(state):
    saved = profiles.save_profile(state, "original", _config(REVIEW))
    record = {k: v for k, v in saved.items() if k != "path"}
    budget = record["config"]["budget"]
    del budget["defaulted_fields"]
    budget[HARD] = None
    record["config_sha256"] = workflow_support.sha(record["config"])
    Path(saved["path"]).write_text(json.dumps(record))
    loaded = profiles.load_profile(state, "original")
    assert workflow_support.sha(loaded["config"]) == loaded["config_sha256"] == record["config_sha256"]
    run = engine.start_run(state, profile_name="original", options=engine.StartOptions(auto_advance=False))
    assert run["admission"]["resolved_timeouts"]["root/architecture"] == _pair(None, "budget", 1200, "budget")


@pytest.mark.parametrize("field", [HARD, IDLE])
@pytest.mark.parametrize("value", [0, -1, float("inf"), float("nan"), True, 1.5, None, 3601])
def test_invalid_node_timeout(field, value):
    with pytest.raises(ValueError, match="integer|finite"):
        profiles.normalize_config(_config(REVIEW, routing={"node_overrides": {"root": {field: value}}}))


def test_invalid_inherited_timeout_pair_and_ancestor_routes(state):
    with pytest.raises(ValueError, match="inactivity_timeout_seconds must not exceed"):
        profiles.normalize_config(_config(REVIEW, routing={"node_overrides": {"root": {HARD: 20, IDLE: 21}}}))
    cfg = _config(REVIEW, budget={IDLE: 21}, routing={"node_overrides": {"root": {HARD: 20}}})
    with pytest.raises(ValueError, match="inactivity_timeout_seconds must not exceed"):
        engine.start_run(state, raw_config=cfg)
    for path, fields in (("root", {"mode": "text-only", HARD: 20}), ("root/missing", {IDLE: 8})):
        with pytest.raises(ValueError, match="unknown leaf path"):
            engine.start_run(state, raw_config=_config(REVIEW, routing={"node_overrides": {path: fields}}))


@pytest.mark.skipif(sys.platform != "linux", reason="Owner-backed Agent reservations require the native Linux clock")
@pytest.mark.parametrize("resume", [False, True])
def test_parallel_native_leaves_keep_reserved_deadlines_and_timeout_sources(state, tmp_path, monkeypatch, resume):
    executable = tmp_path / "codex"
    executable.write_text(f"#!{sys.executable}\n" + """
import json, pathlib, sys, time
prompt = sys.stdin.read()
seconds, deadline = prompt.splitlines()[-1].split()
assert seconds.startswith("effective_leaf_seconds=") and 0 < float(seconds.split("=")[1]) <= 30
assert deadline.startswith("deadline_utc=") and deadline.endswith("Z")
time.sleep(3.5)
output = pathlib.Path(sys.argv[sys.argv.index("--output-last-message") + 1])
output.write_text(json.dumps({"summary": "Reviewed", "decision": "approve", "artifacts": {"response": "Checked"}}))
print(json.dumps({"type": "turn.completed"}))
""", encoding="utf-8")
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    short, idle = "root/architecture", "root/correctness"
    routing = {"backend": "codex", "review_backend": "codex", "review_model": "gpt-6.2-sol", "review_effort": "xhigh",
               "allow_provider_switch": True, "backend_reason": "Use the local test executable",
               "node_overrides": {"root": {HARD: 30}, short: {HARD: 2}, idle: {IDLE: 1}}}
    run = engine.start_run(state, raw_config=_config(REVIEW, mode="text-only", routing=routing, budget={"max_concurrency": 4}),
                           options=engine.StartOptions(owner_receipts=True, auto_advance=False))
    if resume:
        _interrupt_reservation(state, run["run_id"], monkeypatch)
        time.sleep(2.1)
    run = engine.advance_run(State(state.root), run["run_id"])
    assert run["status"] == "failed", run["stop_reason"]
    nodes = run["node_states"]
    for path, reason, field in ((short, "leaf_timeout", HARD), (idle, "inactivity", IDLE)):
        assert nodes[path]["timeout_reason"] == reason, nodes[path]
        source = f"routing.node_overrides[{path!r}].{field}"
        assert nodes[path]["timeout_sources"][reason] == source
        assert source in nodes[path]["summary"]
        if resume and path == short:
            assert "exhausted before leaf launch" in nodes[path]["summary"]
        else:
            original = _outcomes.inspect_verified_leaf_outcome(
                state, _outcomes.LeafVerificationTarget("demo", nodes[path]["last_run_id"], nodes[path]["last_input_digest"], "reviewer"),
            )
            assert original.timeout_reason == reason and source in original.summary
    for path in ("root/code-quality", "root/test-quality"):
        assert nodes[path]["status"] == "completed", nodes[path]
        assert nodes[path]["elapsed_seconds"] > 2
    events = engine.read_run_events(state, run["run_id"])["events"]
    dispatched = {e["details"]["node"]: e["details"] for e in events if e["event"] == "leaf_dispatched"}
    assert dispatched[short]["batch_size"] == 4
    assert dispatched[short]["hard_timeout_seconds"] == 2
    assert dispatched[idle]["hard_timeout_seconds"] == 30
    control = state.root / "autopilot" / "runs" / run["run_id"]
    steps = persistence.document(control)["owner_history"]
    reservation, = [step["original"]["attempts"] for step in steps if step["change"] == "reservation"]
    assert {entry["node"] for entry in reservation} == set(dispatched)
    for entry in reservation:
        hard = 2 if entry["node"] == short else 30
        assert entry["window_deadline"] == entry["booked_monotonic"] + hard
        assert entry["hard_timeout_seconds"] == hard
        assert entry["has_leaf_timeout_cap"] is True


@pytest.mark.parametrize(("leaf_cap", "remaining", "source"), [
    (3, 3, "leaf"), (25, 5, "wall"), (None, 5, "wall"),
])
def test_retry_failed_renews_leaf_window_within_remaining_run_budget(state, leaf_cap, remaining, source):
    path = "root/author"
    tick = [100.0]
    seen = []

    def runner(request):
        seen.append(request["hard_timeout_seconds"])
        assert request["effective_leaf_seconds"] == seen[-1]
        assert datetime.fromisoformat(request["deadline_utc"]).timestamp() == tick[0] + seen[-1]
        tick[0] += 5
        return {"status": "failed", "error": "interrupted"}

    cfg = _config("evidence-report", budget={"wall_seconds": 10},
                  routing={"node_overrides": {path: ({HARD: leaf_cap, IDLE: 1} if leaf_cap else {IDLE: 1})}})
    failed = engine.start_run(state, raw_config=cfg, options=engine.StartOptions(clock=lambda: tick[0], leaf_runner=runner))
    node = failed["node_states"][path]
    native = {"kind": "composition-agent-run", "id": node["last_run_id"], "project": "demo",
              "input_digest": node["last_input_digest"], "status": "failed"}
    with state.connect() as db:
        db.execute("INSERT INTO agent_runs VALUES (?, ?, ?)", (native["id"], "demo", json.dumps(native)))
    tick[0] = node["timeout_grant"]["deadline_epoch"] + 20
    resumed = engine.retry_failed_run(State(state.root), failed["run_id"], leaf_runner=runner, clock=lambda: tick[0])
    first = min(10, leaf_cap or 10)
    assert seen == [first, remaining]
    retried = resumed["node_states"][path]
    assert retried["timeout_grant"]["source"] == (f"routing.node_overrides[{path!r}].{HARD}" if source == "leaf" else "budget.wall_seconds")
    assert retried["timeout_grant"]["booked_epoch"] > node["timeout_grant"]["deadline_epoch"]
    assert retried["timeout_grant"]["deadline_epoch"] - retried["timeout_grant"]["booked_epoch"] == remaining


def test_recovered_reservation_retains_original_deadline_and_source(state):
    config = _config(REVIEW, mode="text-only", budget={IDLE: 5}, routing={"node_overrides": {"root": {HARD: 7}}})
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    leaf = run["leaves"][0]
    policy = _pair(7, "routing.node_overrides['root']", 5, "budget")
    inputs = _store.run_dir(state, run["run_id"]) / "inputs" / "original"
    attempt = {"agent_run_id": "original", "input_digest": "input", "input_dir": str(inputs),
               "remaining_seconds": 10, "charged_seconds": 0, "booked_monotonic": 100, "window_deadline": 107,
               "hard_timeout_seconds": 7, "has_leaf_timeout_cap": True,
               "timeout_sources": {"leaf_timeout": policy[HARD]["source"], "inactivity": policy[IDLE]["source"]}}
    ticket = _dispatch._pending_budget_ticket(run, leaf, attempt, b"")
    resumed = _invocation._ticket_at_launch(ticket, 105)
    assert resumed and resumed.agent_run_id == "original" and resumed.hard_timeout_seconds == 2
    assert resumed.timeout_sources == {"leaf_timeout": policy[HARD]["source"], "inactivity": policy[IDLE]["source"]}
    assert _invocation._ticket_at_launch(ticket, 107) is None
    for changes in ({"window_deadline": 108}, {"hard_timeout_seconds": 9}, {"remaining_seconds": 5}):
        with pytest.raises(ValueError, match="original budget policy"):
            _dispatch._pending_budget_ticket(run, leaf, {**attempt, **changes}, b"")


def _interrupt_reservation(state, run_id, monkeypatch):
    def lose_head(*_):
        raise OSError("Interrupted reservation publication")

    with monkeypatch.context() as cut:
        cut.setattr(_tickets, "_authorize_dispatch", lose_head)
        with pytest.raises(OSError, match="Interrupted reservation"):
            engine.advance_run(state, run_id)


@pytest.mark.skipif(sys.platform != "linux", reason="Recovers an owner-backed local Job under the original boot clock")
@pytest.mark.parametrize("limits", [
    (30, 1, None), (30, 1, "intent_timeout"), (3, 30, "leaf_timeout"), (2, 30, "before_submit"),
])
def test_recovered_tool_reservation_submits_under_original_intent_grant(state, tmp_path, monkeypatch, limits):
    leaf_cap, intent_cap, reason = limits
    node = {"id": "measure", "operation": "tool", "capability": "job.local", "depends_on": [],
            "inputs": {"request": {"input": "request"}}}
    doc = workflow_support.definition("measurement", [node])
    doc["inputs"] = ["request"]
    doc["permissions"]["shell"] = True
    workflows.import_bundle(state, workflow_support.write_bundle(tmp_path / "measurement", doc))
    code = "import time; time.sleep(8)" if reason else "print(42)"
    request = {"command": [sys.executable, "-c", code], "timeout_seconds": intent_cap}
    cfg = _config(doc["id"], inputs={"extra": {"request": request}},
                  routing={"node_overrides": {"root/measure": {HARD: leaf_cap}}})
    options = engine.StartOptions(owner_receipts=True, allowed_tools=("job.local",), auto_advance=False)
    if reason is None:
        with pytest.raises(ValueError, match="does not expose output activity"):
            engine.start_run(state, raw_config={**cfg, "routing": {"node_overrides": {"root": {IDLE: 2}}}}, options=options)
    run = engine.start_run(state, raw_config=cfg, options=options)
    assert run["admission"]["resolved_timeouts"]["root/measure"][IDLE]["enforced"] is False
    _interrupt_reservation(state, run["run_id"], monkeypatch)

    if reason == "before_submit":
        # Native intent publication crosses the minimum whole second required by JobSpec.
        original_write = job_tool.write_immutable_record

        def write(path, value):
            original_write(path, value)
            if path.name == "intent.json":
                monkeypatch.setattr(job_tool, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + 1.5))

        monkeypatch.setattr(job_tool, "write_immutable_record", write)
    submitted = []
    native_submit = LocalJobRunner.submit

    def submit(runner, spec):
        submitted.append((spec.run_id, spec.timeout_seconds))
        return native_submit(runner, spec)

    monkeypatch.setattr(LocalJobRunner, "submit", submit)
    recovered = engine.advance_run(State(state.root), run["run_id"])
    attempt = recovered["node_states"]["root/measure"]
    assert attempt["attempts"] == 1
    if reason == "before_submit":
        assert submitted == []
        terminal = state.root / "graph-jobs" / attempt["last_run_id"] / "terminal.json"
        assert json.loads(terminal.read_bytes())["status"] == "not_dispatched"
        reason = "leaf_timeout"
    else:
        assert len(submitted) == 1 and submitted[0][0] == attempt["last_run_id"]
        assert 1 <= submitted[0][1] <= min(leaf_cap, intent_cap)
    assert attempt["timeout_reason"] == reason, recovered["stop_reason"]
    if reason:
        assert recovered["status"] == "failed"
        source = ("tool_intent['root/measure'].timeout_seconds" if reason == "intent_timeout"
                  else f"routing.node_overrides['root/measure'].{HARD}")
        assert source in attempt["summary"]
    else:
        assert recovered["status"] == "awaiting_acceptance", recovered["stop_reason"]


@pytest.mark.parametrize(("reason", "observation_error"), [
    ("leaf_timeout", False), ("wall_timeout", False), ("stop", False),
    ("leaf_timeout", True), ("stop", True),
])
def test_job_cancellation_cause_survives_later_provider_confirmation(state, tmp_path, monkeypatch, reason, observation_error):
    node = {"id": "measure", "operation": "tool", "capability": "job.local", "depends_on": [],
            "inputs": {"request": {"input": "request"}}}
    doc = workflow_support.definition("measurement", [node])
    doc["inputs"] = ["request"]
    doc["permissions"]["shell"] = True
    workflows.import_bundle(state, workflow_support.write_bundle(tmp_path / "measurement", doc))
    request = {"command": ["measure"], "timeout_seconds": 120}
    config = _config(doc["id"], inputs={"extra": {"request": request}}, budget={"wall_seconds": 30},
                     routing={"node_overrides": {"root/measure": {HARD: 60 if reason == "wall_timeout" else 10}}})
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(
        allowed_tools=("job.local",), auto_advance=False))
    run_dir = state.root / "autopilot" / "runs" / run["run_id"]
    submitted = []
    cancels = []
    drained = False

    class Runner:
        def submit(self, spec):
            submitted.append(spec.run_id)
            return JobHandle("local", spec.run_id, "job", "original-uid")

        def observe(self, handle, *, cancellation_requested=False):
            assert [handle.run_id] == submitted
            if cancellation_requested:
                return JobObservation("cancelled" if drained else "cancelling")
            if reason == "stop":
                _store.write_stop_flag(run_dir, run["run_id"], "operator requested stop")
            else:
                monkeypatch.setattr(job_tool, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + 60))
            if observation_error:
                raise subprocess.TimeoutExpired(["kubectl", "get", "job"], timeout=15)
            return JobObservation("running")

        def cancel(self, handle):
            operation = state.root / "graph-jobs" / handle.run_id
            attempt = json.loads((operation / "cancel-attempt.json").read_bytes())
            assert attempt == {"uid": handle.uid, "cause": "stop" if reason == "stop" else "deadline"}
            if reason != "stop":
                _, snapshot = _store.load_run_projection(state, run["run_id"])
                reservation, = _store.active_in_flight_list(snapshot)
                assert reservation["agent_run_id"] == handle.run_id
                assert set(reservation["timeout_sources"]) == {reason}
            cancels.append(handle.uid)
            monkeypatch.setattr(job_tool, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + 60))
            return JobObservation("cancelling")

    monkeypatch.setattr(job_tool, "get_job_runner", lambda *a, **kw: Runner())
    pending = engine.advance_run(state, run["run_id"])
    assert pending["in_flight_leaves"] and len(submitted) == 1
    operation = state.root / "graph-jobs" / submitted[0]
    assert not (operation / "terminal.json").exists()
    drained = True
    reopen = State(state.root)
    recovered = (engine.stop_run(reopen, run["run_id"]) if reason == "stop"
                 else engine.advance_run(reopen, run["run_id"]))
    assert not recovered["in_flight_leaves"] and cancels == ["original-uid"]
    leaf = recovered["node_states"]["root/measure"]
    assert leaf["timeout_reason"] == (None if reason == "stop" else reason)
    assert leaf["status"] == ("cancelled" if reason == "stop" else "failed")
    assert json.loads((operation / "terminal.json").read_bytes())["status"] == "cancelled"


def test_retry_failed_renews_extended_leaf_deadline(state):
    path = "root/author"
    tick = [1000.0]
    seen = []

    def interrupt(request):
        seen.append(request["hard_timeout_seconds"])
        tick[0] += 100
        return {"status": "failed", "error": "interrupted"}

    settings = _config("evidence-report", budget={"wall_seconds": 7200, IDLE: 4000},
                       routing={"node_overrides": {path: {HARD: 5400}}})
    failed = engine.start_run(state, raw_config=settings, options=engine.StartOptions(clock=lambda: tick[0], leaf_runner=interrupt))
    node = failed["node_states"][path]
    assert failed["admission"]["resolved_timeouts"][path] == _pair(5400, f"routing.node_overrides[{path!r}]", 4000, "budget")
    native = {"kind": "composition-agent-run", "id": node["last_run_id"], "project": "demo",
              "input_digest": node["last_input_digest"], "status": "failed"}
    with state.connect() as db:
        db.execute("INSERT INTO agent_runs VALUES (?, ?, ?)", (native["id"], "demo", json.dumps(native)))
    tick[0] = node["timeout_grant"]["deadline_epoch"] + 300
    engine.retry_failed_run(State(state.root), failed["run_id"], leaf_runner=interrupt, clock=lambda: tick[0])
    assert seen == [5400, 5400]
    for budget in ({IDLE: 4000}, {"wall_seconds": 4000}):
        with pytest.raises(ValueError, match="integer"):
            profiles.normalize_config({**settings, "budget": budget})


def test_start_override_grants_extended_time_before_config_file_validation(state, tmp_path):
    path = tmp_path / "review.json"
    path.write_text(json.dumps(_config(REVIEW, budget={HARD: 5400, IDLE: 4000})), encoding="utf-8", newline="\n")
    with pytest.raises(ValueError, match="3600"):
        engine.start_run(state, config_path=path, options=engine.StartOptions(auto_advance=False))
    run = engine.start_run(state, config_path=path, options=engine.StartOptions(wall_seconds=7200, auto_advance=False))
    assert run["admission"]["resolved_timeouts"]["root/architecture"] == _pair(5400, "budget", 4000, "budget")
