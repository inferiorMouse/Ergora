"""Submission crash boundaries, operator intervention and detached graph execution."""

import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import asdict

import pytest
from fixtures.autopilot_support import document, events, install_job_workflow, mutate_run, seed_run

from ergora.autopilot.coordination import engine
from ergora.autopilot.state import _rounds, external_ops
from ergora.identity import canonical_json_bytes
from ergora.interfaces import cli
from ergora.runtime.jobs import JobHandle, JobObservation
from ergora.runtime.jobs.local import LocalJobRunner
from ergora.storage.state import State, owner_epoch

RUN = "a" * 32
ATTEMPT = "b" * 32
REQUEST = external_ops.ExternalRequest(run_id=RUN, leaf_path="root/measure", attempt_id=ATTEMPT, operation_key="measure-once",
               request_digest="c" * 64, provider="local")
HANDLE = JobHandle("local", ATTEMPT, "job", "original")


@pytest.fixture
def storage(tmp_path):
    state = State(tmp_path / "home")
    seed_run(state.root / "autopilot" / "runs" / RUN)
    return state


class Provider:
    def __init__(self, state):
        self.state = state
        self.lookups = []
        self.observed = []

    def lookup(self, key):
        with self.state.transaction(timeout=0):
            self.lookups.append(key)
        return HANDLE if len(self.lookups) == 2 and (self.state.root / "sent").exists() else None

    def observe(self, handle):
        with self.state.transaction(timeout=0):
            self.observed.append(handle)
        return JobObservation("succeeded", 0)


_CRASH = """
import json, os, sys
from pathlib import Path
from ergora.autopilot.state.external_ops import job_submit
from ergora.runtime.jobs import JobHandle
from ergora.storage.state import State

state = State(Path(sys.argv[1]))
phase, request = sys.argv[2], json.loads(sys.argv[3])

def submit(key):
    with state.transaction(timeout=0) as db:
        assert tuple(db.execute("SELECT state, external_handle FROM external_operations").fetchone()) == ("waiting_external", None)
    if phase == "post_phase_a_pre_send":
        os._exit(91)
    (state.root / "sent").write_text(key)
    if phase == "post_send_pre_phase_b":
        os._exit(91)
    return JobHandle("local", request["attempt_id"], "job", "original")

if phase != "pre_phase_a":
    job_submit(state, **request, fencing_epoch=1, submit=submit)
os._exit(91)
"""


@pytest.mark.parametrize(("phase", "lookup"), [
    ("pre_phase_a", True), ("post_phase_a_pre_send", True),
    ("post_send_pre_phase_b", True), ("post_send_pre_phase_b", False), ("post_phase_b_pre_settle", True),
])
def test_crash_matrix(storage, phase, lookup, capsys):
    child = subprocess.run([sys.executable, "-c", _CRASH, str(storage.root), phase, json.dumps(REQUEST)])
    assert child.returncode == 91
    state = State(storage.root, existing_only=True)
    provider = Provider(state)
    runner = provider if lookup else type("ObserveOnly", (), {"observe": staticmethod(provider.observe)})()

    def submit(key):
        with (state.root / "sent").open("x") as stream:
            stream.write(key)
        return HANDLE

    op = external_ops.job_submit(state, **REQUEST, fencing_epoch=1, submit=submit)
    if phase != "pre_phase_a":
        assert op["owner_epoch"][0] != owner_epoch()[0]
    op_id = op["op_id"]
    recovered = external_ops.reconcile_external_operation(state, op_id, runner, lookup_interval_seconds=0)
    args = ["--home", str(state.root), "run", "resolve", op_id, "--note", "verified", "--json"]
    if phase == "post_phase_a_pre_send" or not lookup:
        assert recovered["state"] == "unknown_resolution_required"
        assert not provider.observed
        if lookup:
            assert provider.lookups == ["measure-once"] * 3 and not (state.root / "sent").exists()
            assert cli.main([*args, "--confirm-absent"]) == 0
            assert json.loads(capsys.readouterr().out)["state"] == "confirmed_absent"
        else:
            assert cli.main([*args, "--attach", json.dumps(asdict(HANDLE))]) == 0
            assert json.loads(capsys.readouterr().out)["state"] == "running_external"
        with state.connect() as db:
            event, = db.execute("SELECT document FROM autopilot_events WHERE run_id=? AND event=?", (
                RUN, "external_operation_resolved")).fetchall()
            details = json.loads(event[0])["details"]
        assert details["op_id"] == op_id and details["note"] == "verified"
        if lookup:
            return
        recovered = external_ops.reconcile_external_operation(state, op_id, runner)
    assert provider.lookups == (["measure-once"] * 2 if lookup and phase == "post_send_pre_phase_b" else [])
    assert recovered["state"] == "succeeded" and recovered["result_document"]["returncode"] == 0
    assert (state.root / "sent").read_text() == "measure-once"
    assert external_ops.reconcile_external_operation(state, op_id, runner) == recovered
    assert provider.observed == [HANDLE]


def test_resolution_epoch_and_identity_guards(storage, capsys):
    args = {**REQUEST, "owner_epoch": owner_epoch(), "fencing_epoch": 1}
    op = external_ops.begin_external_operation(storage, **args)
    assert external_ops.begin_external_operation(storage, **args) == op
    with pytest.raises(ValueError, match="digest"):
        external_ops.begin_external_operation(storage, **{**args, "request_digest": "other"})
    with pytest.raises(ValueError, match="epoch"):
        external_ops.bind_external_handle(storage, op["op_id"], external_handle=HANDLE, fencing_epoch=2)
    with pytest.raises(ValueError, match="state"):
        external_ops.resolve_external_operation(storage, op["op_id"], action="confirm_absent")
    external_ops.reconcile_external_operation(storage, op["op_id"], object())
    command = ["--home", str(storage.root), "run", "resolve", op["op_id"]]
    assert cli.main([*command, "--attach", " "]) == 2
    assert "handle" in capsys.readouterr().err
    assert cli.main([*command, "--abandon"]) == 0
    assert "abandoned" in capsys.readouterr().out
    assert cli.main([*command, "--abandon"]) == 2
    assert "abandoned" in capsys.readouterr().err
    assert cli.main([*command[:-1], "absent", "--abandon"]) == 2
    assert "Unknown external operation" in capsys.readouterr().err


@pytest.mark.parametrize("bound", [True, False])
def test_abandon_fences_late_provider_reply(storage, bound):
    op = external_ops.begin_external_operation(storage, **REQUEST, owner_epoch=owner_epoch(), fencing_epoch=1)
    if bound:
        external_ops.bind_external_handle(storage, op["op_id"], external_handle=HANDLE, fencing_epoch=1)

    class Race:
        def abandon(self, _):
            external_ops.resolve_external_operation(storage, op["op_id"], action="abandon")
            return JobObservation("succeeded") if bound else HANDLE
        lookup = observe = abandon

    with pytest.raises(ValueError, match="Stale"):
        external_ops.reconcile_external_operation(storage, op["op_id"], Race())
    assert external_ops.reconcile_external_operation(storage, op["op_id"], Race())["state"] == "abandoned"


def _workflow(base, *, agents=True):
    doc = install_job_workflow(base, "local", agents=agents, identity="sample-measure")
    repo = base[2] / "workspace"
    request = {"detached": True, "timeout_seconds": 20, "command": [sys.executable, "-c", """
from pathlib import Path
import time
with Path('sent').open('x') as f:
    f.write('once')
while not Path('finish').exists():
    time.sleep(.02)
print('sample measured')
"""]}
    return repo, {"project": "demo", "workflow": doc["id"], "goal": "Measure", "inputs": {"extra": {"request": request}}}


def _advance_until_settled(state, run, respond=None):
    deadline = time.monotonic() + 15
    while run["status"] in ("waiting_external", "stopping") and time.monotonic() < deadline:
        time.sleep(.05)
        run = engine.advance_run(state, run["run_id"], leaf_runner=respond)
    return run


def test_detached_job_releases_dispatch_and_advances_graph(base):
    state = base[0]
    repo, config = _workflow(base)
    calls = []

    def respond(ticket):
        name = ticket["leaf"]["short_path"]
        calls.append(name)
        if name == "feedback":
            assert "sample measured" in ticket["task_text"]
        return {"status": "succeeded", "result": {"summary": name, "decision": "approve", "artifacts": {"response": name}}}

    options = engine.StartOptions(leaf_runner=respond, allowed_tools=("job.local",))
    run = engine.start_run(state, raw_config=config, options=options)
    try:
        assert run["status"] == "waiting_external", run["stop_reason"]
        attempt = run["in_flight"]["agent_run_id"]
        folder = state.root / "graph-jobs" / attempt
        runner = LocalJobRunner(directory=folder)
        original = runner.lookup(attempt)
        assert original and runner.lookup("unrelated") is None
        for _ in range(2):
            run = engine.advance_run(State(state.root), run["run_id"], leaf_runner=respond)
            assert run["status"] == "waiting_external" and calls == ["plan"]
            assert run["in_flight"]["agent_run_id"] == attempt
    finally:
        (repo / "finish").touch()
    run = _advance_until_settled(state, run, respond)
    assert run["status"] == "awaiting_acceptance", run["stop_reason"]
    assert calls == ["plan", "feedback"] and run["node_states"]["root/measure"]["attempts"] == 1
    assert json.loads((folder / "output.json").read_bytes())["handle"] == asdict(original)
    assert (repo / "sent").read_text() == "once"


@pytest.mark.parametrize("owner", [False, pytest.param(True, marks=pytest.mark.skipif(
    sys.platform != "linux", reason="Owner receipts use the original Linux clock domain",
))])
def test_unknown_stops_dispatch_until_operator_confirms_absence(base, monkeypatch, capsys, owner):
    state = base[0]
    repo, config = _workflow(base, agents=False)
    # The admitted request plus provider identity crosses the former 64 KiB recovery limit.
    inputs = config["inputs"]["extra"]
    inputs["request"]["command"].append("界" * ((65_500 - len(canonical_json_bytes(inputs))) // 3))
    with monkeypatch.context() as patch:
        def lost(*args):
            raise TimeoutError("Lost provider response")

        patch.setattr(LocalJobRunner, "submit", lost)
        options = engine.StartOptions(allowed_tools=("job.local",), owner_receipts=owner)
        run = engine.start_run(state, raw_config=config, options=options)
    rid = run["run_id"]
    run = engine.advance_run(state, rid)
    assert run["status"] == "needs_reconciliation" and "ergora run resolve" in run["stop_reason"]
    original = run["in_flight"]["agent_run_id"]
    op = external_ops.operation_for_attempt(state, rid, original)
    assert op and op["state"] == "unknown_resolution_required"
    assert cli.main(["--home", str(state.root), "run", "resolve", op["op_id"], "--confirm-absent", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "confirmed_absent"
    (repo / "finish").touch()
    run = engine.advance_run(state, rid)
    if owner:
        assert run["status"] == "failed" and not run["in_flight"]
        assert run["node_states"]["root/measure"]["status"] == "failed"
        history = document(state.root / "autopilot" / "runs" / rid)["owner_history"]
        reservations = [step for step in history if step["change"] == "reservation"]
        assert [step["original"]["attempts"][0]["agent_run_id"] for step in reservations] == [original]
        assert engine.inspect_run(state, rid)["status"] == "failed" and not (repo / "sent").exists()
        return
    assert run["status"] == "waiting_external" and run["in_flight"]["agent_run_id"] != original
    assert _advance_until_settled(state, run)["status"] == "awaiting_acceptance"


@pytest.mark.parametrize("lose_first", [False, True])
def test_stop_cancels_original_detached_job(base, monkeypatch, lose_first):
    state = base[0]
    repo, config = _workflow(base, agents=False)
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(allowed_tools=("job.local",)))
    attempt = run["in_flight"]["agent_run_id"]
    cancel = LocalJobRunner.cancel
    cancellations = []

    def interrupt(self, handle):
        cancellations.append(handle.uid)
        if lose_first and len(cancellations) == 1:
            raise TimeoutError("Cancellation never reached the Job")
        return cancel(self, handle)

    monkeypatch.setattr(LocalJobRunner, "cancel", interrupt)
    try:
        run = _advance_until_settled(state, engine.stop_run(state, run["run_id"]))
        assert len(set(cancellations)) == 1 and len(cancellations) == 1 + lose_first
        assert run["status"] == "stopped" and not run["in_flight"]
        op = external_ops.operation_for_attempt(state, run["run_id"], attempt)
        assert op and op["state"] == "cancelled"
    finally:
        (repo / "finish").touch()


def test_stop_cancels_original_detached_job_during_corrupt_advance(base, monkeypatch):
    state = base[0]
    repo, config = _workflow(base, agents=False)
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(allowed_tools=("job.local",)))
    rid = run["run_id"]
    observe, cancel = LocalJobRunner.observe, LocalJobRunner.cancel
    cancelled = []

    def track_cancel(self, handle):
        assert events(state.root / "autopilot" / "runs" / rid)[-1]["event"] == "stop_requested"
        cancelled.append(handle.uid)
        return cancel(self, handle)

    def interrupt(self, handle, **kwargs):
        monkeypatch.setattr(LocalJobRunner, "observe", observe)
        mutate_run(state, rid, lambda doc: doc.update(round=True))
        with pytest.raises(_rounds.RoundHistoryError, match="Invalid autopilot run round"):
            engine.stop_run(state, rid)
        assert cancelled == [handle.uid]
        return observe(self, handle, **kwargs)

    try:
        assert run["status"] == "waiting_external"
        monkeypatch.setattr(LocalJobRunner, "cancel", track_cancel)
        monkeypatch.setattr(LocalJobRunner, "observe", interrupt)
        with pytest.raises(ValueError, match="Invalid autopilot run round"):
            engine.advance_run(state, rid)
        assert len(cancelled) == 1
    finally:
        (repo / "finish").touch()


_KILL_DRIVER = """
import os, signal, subprocess, sys
from pathlib import Path
from ergora.autopilot.coordination import engine
from ergora.storage.state import State

launch = subprocess.Popen

def pause_owner(argv, *args, **kwargs):
    if argv[1:3] != ["-m", "ergora.autopilot.attempts.gpu_job_owner"]:
        return launch(argv, *args, **kwargs)
    gate = ("import os,signal,runpy,sys; os.kill(os.getpid(), signal.SIGSTOP); "
            "sys.argv.pop(0); runpy.run_module(sys.argv[0], run_name='__main__')")
    child = launch([sys.executable, "-c", gate, *argv[2:]], *args, **kwargs)
    os.waitpid(child.pid, os.WUNTRACED)
    print(child.pid, flush=True)
    os.kill(os.getpid(), signal.SIGKILL)

subprocess.Popen = pause_owner
engine.advance_run(State(Path(sys.argv[1])), sys.argv[2])
"""


def _interrupt_gpu_submission(state, run):
    rid = run["run_id"]
    driver = subprocess.run([sys.executable, "-c", _KILL_DRIVER, str(state.root), rid],
                            capture_output=True, text=True, timeout=30)
    assert driver.returncode == -signal.SIGKILL, driver.stderr
    child = int(driver.stdout)
    try:
        with pytest.raises(engine.AdvanceInProgress):
            engine.advance_run(state, rid)
        with state.connect() as db:
            pending, = db.execute("SELECT state FROM external_operations WHERE run_id=?", (rid,)).fetchone()
        assert pending == "waiting_external"
    finally:
        os.kill(child, signal.SIGCONT)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            return engine.advance_run(state, rid)
        except engine.AdvanceInProgress:
            time.sleep(.05)
    pytest.fail("GPU preparation never released its inherited lock")


@pytest.mark.skipif(sys.platform != "linux", reason="Local GPU guard requires Linux")
@pytest.mark.parametrize("kill_driver", [False, True])
def test_detached_guard_retains_its_original_owner_and_release(base, tmp_path, kill_driver):
    from fixtures.gpu_support import fake_pool

    from ergora.runtime.gpu import gpu_pool

    state = base[0]
    repo, config = _workflow(base, agents=False)
    with fake_pool(tmp_path / "pool", count=1) as (pool, settings, _):
        request = config["inputs"]["extra"]["request"]
        request.update(gpu_count=1, gpu_pool_selection={
            "configuration": settings, "session_id": pool.session["session_id"],
            "runtime_sha256": gpu_pool.runtime_source_sha256(), "ordered_device_uuids": settings["device_uuids"],
        })
        options = engine.StartOptions(allowed_tools=("job.local",), auto_advance=not kill_driver)
        run = engine.start_run(state, raw_config=config, options=options)
        try:
            if kill_driver:
                run = _interrupt_gpu_submission(state, run)
            assert run["status"] == "waiting_external", run["stop_reason"]
        finally:
            (repo / "finish").touch()
        attempt = run["in_flight"]["agent_run_id"]
        run = _advance_until_settled(state, run)
        assert run["status"] == "awaiting_acceptance", run["stop_reason"]
        folder = state.root / "graph-jobs" / attempt
        owner = json.loads(next(folder.glob("ergora-*/owner.json")).read_bytes())
        assert owner["pid"] != owner_epoch()[0]
        assert json.loads((folder / "terminal.json").read_bytes())["gpu_release"]["status"] == "released"


@pytest.mark.parametrize("discovery", [True, False])
def test_lost_local_ack_restores_original_receipts(base, monkeypatch, discovery):
    state = base[0]
    repo, config = _workflow(base, agents=False)
    submit = LocalJobRunner.submit
    sent = []

    def lose_reply(self, spec):
        sent.append(submit(self, spec))
        raise TimeoutError("Lost acknowledgement")

    monkeypatch.setattr(LocalJobRunner, "submit", lose_reply)
    if not discovery:
        monkeypatch.delattr(LocalJobRunner, "lookup")
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(allowed_tools=("job.local",)))
    try:
        assert run["status"] == "waiting_external"
        rid = run["run_id"]
        run = engine.advance_run(state, rid)
        if not discovery:
            op = external_ops.operation_for_attempt(state, rid, sent[0].run_id)
            assert op and op["state"] == "unknown_resolution_required"
            args = ["--home", str(state.root), "run", "resolve", op["op_id"], "--attach"]
            assert cli.main([*args, json.dumps({**asdict(sent[0]), "run_id": "foreign"})]) == 2
            assert cli.main([*args, sent[0].uid]) == 0
            run = engine.advance_run(state, rid)
        assert run["status"] == "waiting_external", run["stop_reason"]
    finally:
        (repo / "finish").touch()
    settled = _advance_until_settled(state, run)
    assert settled["status"] == "awaiting_acceptance"
    assert settled["execution_elapsed_seconds"] == settled["node_states"]["root/measure"]["elapsed_seconds"]
    assert len(sent) == 1
    receipt = state.root / "graph-jobs" / sent[0].run_id / "handle.json"
    assert json.loads(receipt.read_bytes()) == asdict(sent[0])


@pytest.mark.parametrize(("command", "outcome"), [("raise SystemExit(3)", "failed"), ("import time; time.sleep(30)", "timed_out")])
def test_detached_terminal_failure_is_not_retried(base, command, outcome):
    state = base[0]
    _, config = _workflow(base, agents=False)
    config["inputs"]["extra"]["request"].update(command=[sys.executable, "-c", command], timeout_seconds=2)
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(allowed_tools=("job.local",)))
    attempt = run["in_flight"]["agent_run_id"]
    result = _advance_until_settled(state, run)
    assert result["status"] == "failed" and not result["in_flight"]
    op = external_ops.operation_for_attempt(state, result["run_id"], attempt)
    assert op and op["state"] == outcome and result["node_states"]["root/measure"]["attempts"] == 1


@pytest.mark.parametrize("interruption", ["abandon", "stop_during_submit", "abandon_during_submit"])
def test_cleanup_of_acknowledged_job_even_when_decision_races_send(base, monkeypatch, interruption):
    state = base[0]
    repo, config = _workflow(base, agents=False)
    submit = LocalJobRunner.submit

    def interrupt(self, spec):
        handle = submit(self, spec)
        with state.connect() as db:
            op_id, rid = db.execute("SELECT op_id, run_id FROM external_operations").fetchone()
        if interruption == "stop_during_submit":
            assert engine.stop_run(state, rid)["status"] == "stopping"
        if interruption == "abandon_during_submit":
            external_ops.resolve_external_operation(state, op_id, action="abandon")
        return handle

    monkeypatch.setattr(LocalJobRunner, "submit", interrupt)
    try:
        run = engine.start_run(state, raw_config=config, options=engine.StartOptions(allowed_tools=("job.local",)))
        with state.connect() as db:
            op_id, attempt = db.execute("SELECT op_id, attempt_id FROM external_operations").fetchone()
        folder = state.root / "graph-jobs" / attempt
        if interruption == "abandon":
            external_ops.resolve_external_operation(state, op_id, action="abandon")
        if interruption == "stop_during_submit":
            assert (folder / "cancel-attempt.json").exists()
        result = _advance_until_settled(state, run)
        assert result["status"] == "stopped" and not result["in_flight"]
        assert json.loads((folder / "terminal.json").read_bytes())["status"] == "cancelled"
    finally:
        (repo / "finish").touch()


@pytest.mark.parametrize("response", [b"", b"[]", b'{"items":[{"metadata":{"labels":null}}]}', b'{"items":[{},{}]}'])
def test_kubernetes_inconclusive_lookup_requires_resolution(storage, monkeypatch, response):
    from ergora.runtime.jobs.k8s import KubernetesJobRunner

    runner = KubernetesJobRunner(context="test")
    monkeypatch.setattr(runner, "_command", lambda args: response)
    request = REQUEST.copy()
    request["provider"] = "k8s"
    op = external_ops.begin_external_operation(storage, **request, owner_epoch=owner_epoch(), fencing_epoch=1)
    result = external_ops.reconcile_external_operation(storage, op["op_id"], runner, lookup_interval_seconds=0)
    assert result["state"] == "unknown_resolution_required" and result["external_handle"] is None


@pytest.mark.parametrize("status", ["missing", "unknown"])
def test_inconclusive_observation_keeps_original_uid_for_recovery(storage, status):
    op = external_ops.begin_external_operation(storage, **REQUEST, owner_epoch=owner_epoch(), fencing_epoch=1)
    external_ops.bind_external_handle(storage, op["op_id"], external_handle=HANDLE, fencing_epoch=1)

    class Unavailable:
        def observe(self, handle):
            return JobObservation(status, reason="Provider unavailable")

    with pytest.raises(ValueError, match=f"original is {status}.*unconfirmed.*Provider unavailable"):
        external_ops.reconcile_external_operation(storage, op["op_id"], Unavailable())
    runner = Provider(storage)
    assert external_ops.reconcile_external_operation(storage, op["op_id"], runner)["state"] == "succeeded"
    assert runner.observed == [HANDLE] and not runner.lookups


def test_resolve_complete_rejects_provider_owned_local_job(storage, capsys):
    op = external_ops.begin_external_operation(storage, **REQUEST, owner_epoch=owner_epoch(), fencing_epoch=1)
    external_ops.bind_external_handle(storage, op["op_id"], external_handle=HANDLE, fencing_epoch=1)
    with pytest.raises(ValueError, match="only agent external waits support --complete"):
        external_ops.resolve_external_operation(storage, op["op_id"], action="complete")
    with pytest.raises(ValueError, match="attach"):
        external_ops.resolve_external_operation(storage, op["op_id"], action="complete", handle="unexpected")
    assert cli.main(["--home", str(storage.root), "run", "resolve", op["op_id"], "--complete"]) == 2
    assert "only agent external waits support --complete" in capsys.readouterr().err


def test_gpu_job_owner_throttles_monitoring_survives_io_error_and_fences_submit(base, monkeypatch):
    import sqlite3

    from ergora.agents.tools import job_tool
    from ergora.autopilot.attempts import gpu_job_owner, tool_nodes
    from ergora.autopilot.state import _store

    state = base[0]
    repo = base[2] / "gpu-demo-repo"
    repo.mkdir(exist_ok=True)
    with state.transaction() as db:
        db.execute("INSERT INTO projects VALUES (?,?)", ("demo", json.dumps({"revision": 1, "repo": str(repo)})))
    run_id = "d" * 32
    directory = _store.run_dir(state, run_id, create=True)
    base_intent = {
        "provider": "local",
        "command": [sys.executable, "-c", "print('ok')"],
        "timeout_seconds": 30,
        "detached": True,
        "gpu_count": 1,
        "gpu_pool_selection": {"session_id": "s1", "ordered_device_uuids": ["GPU-0"]},
    }

    def seed_gpu_attempt(attempt: str, op_key: str, *, intent_override: dict | None = None):
        intent = intent_override or base_intent
        input_dir = directory / "inputs" / attempt
        record = {
            "project": "demo",
            "project_revision": 1,
            "run_id": run_id,
            "round": 1,
            "instance": "root/measure",
            "operation_id": attempt,
            "binding": {"capability": "job.local", "intent": intent},
        }
        prepared = tool_nodes.prepare(input_dir, record)
        entry = {
            "node": "root/measure",
            "agent_run_id": attempt,
            "input_dir": str(input_dir),
            "input_digest": prepared["digest"],
            "window_deadline": time.monotonic() + 120,
        }
        with state.connect() as db:
            exists = db.execute("SELECT 1 FROM autopilot_runs WHERE run_id=?", (run_id,)).fetchone()
        if not exists:
            seed_run(directory, {
                "run_id": run_id,
                "project": "demo",
                "project_revision": 1,
                "status": "running",
                "round": 1,
                "in_flight_leaves": [entry],
                "admission": {"tool_bindings": {"root/measure": {"capability": "job.local", "intent": intent}}},
            })
            epoch = 1
        else:
            _, current = _store.load_run_projection(state, run_id)
            updated = _store.save_run_state(directory, {
                **current,
                "in_flight_leaves": [entry],
                "admission": {"tool_bindings": {"root/measure": {"capability": "job.local", "intent": intent}}},
            })
            epoch = updated["fencing_epoch"]
        return external_ops.begin_external_operation(
            state,
            run_id=run_id,
            leaf_path="root/measure",
            attempt_id=attempt,
            operation_key=op_key,
            request_digest=prepared["digest"],
            provider="local",
            owner_epoch=owner_epoch(),
            fencing_epoch=epoch,
        )

    attempt1 = "e" * 32
    op1 = seed_gpu_attempt(attempt1, "gpu-poll-test")
    now_t = [100.0]
    real_op_lookup = external_ops.operation_for_attempt
    poll_lookups: list[bool] = []
    inject_io_error = {"armed": False}

    def tracked_lookup(lookup_state, rid, att):
        if lookup_state.read_only:
            poll_lookups.append(True)
            if inject_io_error["armed"]:
                inject_io_error["armed"] = False
                raise sqlite3.OperationalError("disk I/O error")
        return real_op_lookup(lookup_state, rid, att)

    def fake_job_run(_state, _identity, _timeout, stopped, *, deadline, operation_key):
        assert deadline > 0 and operation_key == "gpu-poll-test"
        inject_io_error["armed"] = True
        assert stopped() is False and stopped() is False
        assert len(poll_lookups) == 2  # 1 unthrottled pre-launch + 1 monitoring (throttled on 2nd call)
        now_t[0] += _store._STOP_POLL_INTERVAL_SECONDS + 0.1
        assert stopped() is False and stopped() is False and len(poll_lookups) == 3
        external_ops.resolve_external_operation(state, op1["op_id"], action="abandon")
        now_t[0] += _store._STOP_POLL_INTERVAL_SECONDS + 0.1
        assert stopped() is True and stopped() is True and len(poll_lookups) == 4
        return HANDLE

    with monkeypatch.context() as patch:
        patch.setattr(_store.time, "monotonic", lambda: now_t[0])
        patch.setattr(external_ops, "operation_for_attempt", tracked_lookup)
        patch.setattr(job_tool, "run", fake_job_run)
        assert gpu_job_owner._own(directory, attempt1, time.monotonic() + 60) == HANDLE

    # Real job_tool.run pre-submit fence catches cross-process abandonment within the 500ms throttle window.
    attempt2 = "1" * 32
    real_intent = {
        **job_tool.prepare("local", state, "demo", 1, {"command": [sys.executable, "-c", "print('ok')"], "timeout_seconds": 30, "detached": True}),
        "gpu_pool_selection": {"session_id": "s1", "ordered_device_uuids": ["GPU-0"]},
    }
    op2 = seed_gpu_attempt(attempt2, "gpu-poll-submit-fence", intent_override=real_intent)
    submit_calls: list[object] = []

    def abandon_during_prepare(*_a, **_kw):
        # Abandon op WITHOUT touching _STOP_WRITE_SEQ, simulating a cross-process operator decision during prep.
        external_ops.resolve_external_operation(state, op2["op_id"], action="abandon")
        return real_intent

    with monkeypatch.context() as patch:
        patch.setattr(job_tool, "prepare", abandon_during_prepare)
        patch.setattr(LocalJobRunner, "submit", lambda self, spec: submit_calls.append(spec))
        result = gpu_job_owner._own(directory, attempt2, time.monotonic() + 60)
    assert result["status"] == "not_dispatched" and submit_calls == []

    # Unthrottled pre-launch STOP returns not_dispatched without calling job_tool.run.
    attempt3 = "f" * 32
    seed_gpu_attempt(attempt3, "gpu-poll-prelaunch-stop")
    _store.write_stop_flag(directory, run_id, "stop before launch")
    run_calls: list[object] = []
    with monkeypatch.context() as patch:
        patch.setattr(job_tool, "run", lambda *a, **kw: run_calls.append(a))
        assert gpu_job_owner._own(directory, attempt3, time.monotonic() + 60) == {"status": "not_dispatched"}
    assert run_calls == []


def test_has_unresolved_submission_respects_confirmed_readback_and_fails_closed(storage, tmp_path, monkeypatch):
    from ergora.autopilot.policy import trial_custody
    from ergora.identity import canonical_sha256
    from ergora.storage import blobs

    # 0. Brand-new empty home without DB or state dirs -> False; existing run dir without DB -> fail-closed True.
    fresh_state = State.__new__(State)
    fresh_state.root = tmp_path / "fresh-empty-home"
    fresh_state.root.mkdir()
    assert external_ops.has_unresolved_submission(fresh_state, RUN, "d" * 32) is False
    (fresh_state.root / "autopilot" / "runs" / RUN).mkdir(parents=True)
    assert external_ops.has_unresolved_submission(fresh_state, RUN, "d" * 32) is True

    run_id = RUN
    attempt_id = "d" * 32
    op_key = f"measurement:{run_id}:1:1"
    cand = "1" * 40
    comp = "2" * 40
    grant = trial_custody.frozen_contract(
        {
            "provider": "remote-gpu",
            "shot_limit": 2,
            "configurations": {"matched": {"batch": 1}},
            "workload_digest": "3" * 64,
            "hardware_class": "h200",
            "scoring_window_digest": "4" * 64,
            "comparison_policy_digest": "5" * 64,
            "metric": "step_ms",
            "unit": "ms",
            "direction": "at_most",
        },
        "6" * 64,
    )
    intent = trial_custody.validate_measure_request(
        {"candidate_commit": cand, "configuration_ref": "matched", "purpose": "trial"},
        run_id=run_id,
        round=1,
        ordinal=1,
        configuration_sha256=grant["configurations"]["matched"],
    )
    contract = trial_custody.reserved_contract(grant, intent, comp)
    contract_ref = blobs.put_blob(storage, canonical_json_bytes(contract), "application/json")
    request_sha = intent["request_sha256"]
    pending = {
        "op_id": op_key,
        "attempt_id": attempt_id,
        "provider": "remote-gpu",
        "request_sha256": request_sha,
        "contract_ref": contract_ref,
    }
    with storage.transaction() as db:
        row = db.execute("SELECT document FROM autopilot_runs WHERE run_id=?", (run_id,)).fetchone()
        doc = json.loads(row[0])
        doc["admission"] = {"measurement_contract": grant}
        doc["pending_measurement"] = pending
        db.execute("UPDATE autopilot_runs SET document=? WHERE run_id=?", (json.dumps(doc), run_id))

    op = external_ops.begin_external_operation(
        storage,
        run_id=run_id,
        leaf_path="root/execute",
        attempt_id=attempt_id,
        operation_key=op_key,
        request_digest=request_sha,
        provider="remote-gpu",
        owner_epoch=owner_epoch(),
        fencing_epoch=1,
    )
    # 1. WAITING without handle -> unresolved.
    assert external_ops.has_unresolved_submission(storage, run_id, attempt_id) is True

    # 2. RUNNING without readback -> unresolved.
    handle = JobHandle("remote-gpu", run_id, "remote-gpu", "job-001")
    op = external_ops.bind_external_handle(storage, op["op_id"], external_handle=handle, fencing_epoch=op["fencing_epoch"])
    assert external_ops.has_unresolved_submission(storage, run_id, attempt_id) is True

    with storage.transaction() as db:
        db.execute("UPDATE external_operations SET op_id=? WHERE op_id=?", (op_key, op["op_id"]))

    base_receipt = {
        k: contract[k]
        for k in (
            "run_id", "round", "ordinal", "op_id", "request_sha256", "producer_kind",
            "candidate_commit", "comparator_commit", "package_sha256", "candidate_ref",
            "workload_digest", "contract_sha256", "evaluator_digest", "hardware_class",
            "scoring_window_digest", "comparison_policy_digest", "metric", "unit", "direction",
        )
    }
    base_receipt["status"] = "timed_out"

    def set_readback(receipt_doc):
        with storage.transaction() as db:
            db.execute("UPDATE external_operations SET result_document=NULL WHERE op_id=?", (op_key,))
        cur = external_ops.operation_for_attempt(storage, run_id, attempt_id)
        assert cur is not None
        return external_ops.record_measurement_readback(storage, cur, receipt_doc)

    # 3. cleanup_confirmed=False -> unresolved (fail-closed!).
    op_false = set_readback({**base_receipt, "cleanup_confirmed": False})
    assert external_ops.has_unresolved_submission(storage, run_id, attempt_id) is True
    assert op_false["state"] == external_ops.RUNNING

    # 4. cleanup_confirmed omitted -> unresolved (fail-closed!).
    set_readback(base_receipt)
    assert external_ops.has_unresolved_submission(storage, run_id, attempt_id) is True

    # 5. Forged producer_kind or mismatched candidate_commit even with cleanup_confirmed=True -> unresolved (fail-closed!).
    set_readback({**base_receipt, "producer_kind": "unverified_observation", "cleanup_confirmed": True})
    assert external_ops.has_unresolved_submission(storage, run_id, attempt_id) is True
    set_readback({**base_receipt, "candidate_commit": "9" * 40, "cleanup_confirmed": True})
    assert external_ops.has_unresolved_submission(storage, run_id, attempt_id) is True

    # 5b. Substituted matching (contract, receipt) pair whose contract differs from row's operation/grant -> fail-closed!
    alt_intent = trial_custody.validate_measure_request(
        {"candidate_commit": "7" * 40, "configuration_ref": "matched", "purpose": "trial"},
        run_id=run_id, round=1, ordinal=2, configuration_sha256=grant["configurations"]["matched"],
    )
    alt_contract = trial_custody.reserved_contract(grant, alt_intent, comp)
    alt_contract_ref = blobs.put_blob(storage, canonical_json_bytes(alt_contract), "application/json")
    alt_receipt = {
        **{k: alt_contract[k] for k in base_receipt if k in alt_contract},
        "status": "timed_out",
        "cleanup_confirmed": True,
    }
    alt_receipt_ref = blobs.put_blob(storage, canonical_json_bytes(alt_receipt), "application/json")
    with storage.transaction() as db:
        doc["pending_measurement"] = {**pending, "contract_ref": alt_contract_ref}
        db.execute("UPDATE autopilot_runs SET document=? WHERE run_id=?", (json.dumps(doc), run_id))
        db.execute(
            "UPDATE external_operations SET result_document=? WHERE op_id=?",
            (json.dumps({"kind": "measurement_observed", "measurement_ref": alt_receipt_ref}), op_key),
        )
    assert external_ops.has_unresolved_submission(storage, run_id, attempt_id) is True
    # Restore original pending_measurement.
    with storage.transaction() as db:
        doc["pending_measurement"] = pending
        db.execute("UPDATE autopilot_runs SET document=? WHERE run_id=?", (json.dumps(doc), run_id))

    # 6. Fully authenticated host_collector_verified receipt with cleanup_confirmed=True -> resolved (False).
    confirmed = {**base_receipt, "cleanup_confirmed": True}
    op_confirmed = set_readback(confirmed)
    digest = canonical_sha256(confirmed)
    assert op_confirmed["result_document"] == {"kind": "measurement_observed", "measurement_ref": digest}
    assert external_ops.has_unresolved_submission(storage, run_id, attempt_id) is False

    # 7. DB read error fails closed (returns True, never silently False).
    with monkeypatch.context() as patch:
        patch.setattr(State, "read_query", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("db unavailable")))
        assert external_ops.has_unresolved_submission(storage, run_id, attempt_id) is True

    # 8. terminate_measurement_tx enforces cleanup_confirmed=True and transitions cleanly to terminal state.
    with pytest.raises(ValueError, match="unconfirmed"), storage.transaction() as db:
        external_ops.terminate_measurement_tx(
            db, pending, terminal_state="timed_out", digest=digest,
            result={**pending, "measurement_ref": digest, "cleanup_confirmed": False},
        )
    with storage.transaction() as db:
        external_ops.terminate_measurement_tx(
            db, pending, terminal_state="timed_out", digest=digest,
            result={**pending, "measurement_ref": digest, "cleanup_confirmed": True, "capture_status": "timed_out"},
        )
    settled = external_ops.operation_for_attempt(storage, run_id, attempt_id)
    assert settled is not None and settled["state"] == "timed_out"
    assert settled["result_document"]["kind"] == "measurement_terminated"
    assert settled["result_document"]["cleanup_confirmed"] is True
    assert external_ops.has_unresolved_submission(storage, run_id, attempt_id) is False


def test_round_window_shared_timeline_excluded_wait_accounting(tmp_path):
    import threading

    from ergora.autopilot.coordination import _scheduler
    from ergora.autopilot.policy._types import ExecContext
    from ergora.autopilot.state import _measurements

    # Overlapping waits are merged (never double-subtracted) and order-independent.
    assert _measurements.merged_wait_seconds([(10.0, 30.0), (20.0, 40.0)]) == pytest.approx(30.0)
    assert _measurements.merged_wait_seconds([(20.0, 40.0), (10.0, 30.0)]) == pytest.approx(30.0)

    # Wait intervals overlapping active sibling work exclude ONLY idle wait portions.
    waits = [(10.0, 30.0), (20.0, 40.0)]
    active = [(15.0, 25.0)]
    assert _scheduler._excluded_wait_seconds(0.0, 50.0, waits, active) == pytest.approx(20.0)
    assert _scheduler._excluded_wait_seconds(0.0, 50.0, list(reversed(waits)), active) == pytest.approx(20.0)

    # Clipping to [window_start, now_tick] bounds exclusion cleanly.
    assert _scheduler._excluded_wait_seconds(12.0, 35.0, waits, active) == pytest.approx(13.0)
    # Fully covered by active sibling -> 0 excluded wait.
    assert _scheduler._excluded_wait_seconds(0.0, 50.0, [(10.0, 30.0)], [(5.0, 35.0)]) == 0.0

    # Live _RoundWindow.elapsed() stays smooth and monotonically non-decreasing during an in-flight remote wait.
    now_t = [0.0]
    win = _scheduler._RoundWindow.__new__(_scheduler._RoundWindow)
    win.ctx = ExecContext(State(tmp_path / "home"), tmp_path / "run", clock=lambda: now_t[0])
    win.started = 0.0
    win._timeline_lock = threading.Lock()
    win._window_gen = 1
    win._wait_intervals = []
    win._active_waits = {}
    win._active_intervals = []
    win._in_flight_starts = {"root/execute": 0.0}
    win._in_flight_waits = {}
    obs = _scheduler._LeafWaitObserver(win, "root/execute", 1)

    now_t[0] = 3.0
    assert win.elapsed() == pytest.approx(3.0)
    now_t[0] = 5.0
    assert obs.enter_wait("tok-1") == pytest.approx(5.0)
    assert win.elapsed() == pytest.approx(5.0)
    # Mid-wait ticks MUST remain paused at 5.0 (never spike to 9.0 or drop backwards!).
    now_t[0] = 9.0
    assert win.elapsed() == pytest.approx(5.0)
    # Concurrent active sibling during [10, 12] advances elapsed monotonically to 7.0, then pauses again at 7.0.
    win._in_flight_starts["root/sibling"] = 10.0
    now_t[0] = 12.0
    assert win.elapsed() == pytest.approx(7.0)
    win._in_flight_starts.pop("root/sibling")
    win._active_intervals.append((10.0, 12.0))
    now_t[0] = 14.0
    assert win.elapsed() == pytest.approx(7.0)
    now_t[0] = 15.0
    assert obs.exit_wait("tok-1") == pytest.approx(15.0)
    assert win.elapsed() == pytest.approx(7.0)
    now_t[0] = 16.0
    assert win.elapsed() == pytest.approx(8.0)

    # Stale wait observer from an older window_gen cannot mutate or pop a newer generation's entries.
    win._window_gen = 2
    obs_new = _scheduler._LeafWaitObserver(win, "root/execute", 2)
    assert obs_new.enter_wait("shared-tok") == pytest.approx(16.0)
    assert obs.enter_wait("stale-tok") == pytest.approx(16.0)
    assert "stale-tok" not in win._active_waits
    assert obs.exit_wait("shared-tok") == pytest.approx(16.0)
    assert "shared-tok" in win._active_waits
