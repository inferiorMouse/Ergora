"""Public graph execution, round feedback and provider identity boundaries."""

import asyncio
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fixtures.autopilot_support import install_benchmark, install_job_workflow, tool_node
from fixtures.workflow_support import READ, definition, imported, sha, trial_control_agents

from ergora.agents.workflows import graph_execution, graph_inspection, graphs
from ergora.autopilot.coordination import engine
from ergora.autopilot.policy import experiment_cards
from ergora.configuration import projects
from ergora.definitions import workflows
from ergora.graph import kernel
from ergora.graph.loop import LoopNode


def card_feedback(round_number):
    return {
        "metrics": {"samples": round_number},
        "experiment_cards": [{"id": "trial", "baseline_ref": "initial", "candidate_delta": "one worker",
                              "resource_budget": {"seconds": 10}, "falsification_condition": "capacity exceeded",
                              "status": "observed"}],
        "falsified_constraints": [{"card_id": "trial", "observed_metric": {"samples": round_number},
                                   "window": "one batch", "stop_reason": "worker constraint",
                                   "hardware_bound": "cpu"}],
    }


def ceiling_claim():
    return {
        "current_best": {"candidate": "trial", "value": 1, "unit": "samples", "receipt": "trial-output"},
        "physical_bottleneck": {"observed_bound": 1, "unit": "samples", "model": "serial transfer", "evidence": "trace"},
        "relaxations": [{"constraint": "precision", "proposed_change": "halve element width",
                         "expected_headroom": [0, 1], "unit": "samples", "assumptions": "fixed bandwidth", "source": "trace"}],
    }


@pytest.mark.parametrize(("target", "expected", "selective"), [(2, "target", False), (3, "max_rounds", False),
                                                      (2, "target", True)])
def test_checkpointed_agent_local_job_feedback_rounds(base, monkeypatch, target, expected, selective):
    state, _, _ = base
    doc = install_job_workflow(base, "local", agents=True)
    request = {"command": [sys.executable, "-c", "print('sample measured')"], "timeout_seconds": 10}
    config = {"project": "demo", "workflow": doc["id"], "goal": "Measure sample count", "auto_accept": True,
              "loop": {"feedback_node": "root/feedback", "metric": "samples", "comparison": "at_least", "target": target},
              "inputs": {"extra": {"request": request}}, "budget": {"max_rounds": 2}}
    if selective:
        config["loop"]["revise_from"] = "root/measure"
    calls = []
    used = []
    drive = kernel.run_window

    def window(*args, **kwargs):
        used.append(True)
        return drive(*args, **kwargs)

    monkeypatch.setattr(kernel, "run_window", window)

    def respond(ticket):
        name, number = ticket["leaf"]["short_path"], ticket["round"]
        calls.append((name, number))
        if number == 2:
            assert "worker constraint" in ticket["task_text"]
            if expected == "max_rounds":
                assert "serial transfer" in ticket["task_text"]
        response = "plan"
        if name == "feedback":
            assert "sample measured" in ticket["task_text"]
            feedback = card_feedback(number)
            if number == 1 and expected == "max_rounds":
                feedback["ceiling_reached"] = ceiling_claim()
            response = json.dumps(feedback)
        return {"status": "succeeded", "result": {"summary": name, "decision": "approve",
                "artifacts": {"response": response}}}

    with pytest.raises(ValueError, match="allow-tool"):
        engine.start_run(state, raw_config=config)
    options = engine.StartOptions(leaf_runner=respond, allowed_tools=("job.local",), human_gates=("plan",))
    run = engine.start_run(state, raw_config=config, options=options)
    while run.get("pending_decision") and run["pending_decision"]["node"] == "root/plan":
        decision = run["pending_decision"]["decision_id"]
        run = engine.decide_run(state, run["run_id"], "approve", options=engine.DecisionOptions(
            expected_decision_id=decision, leaf_runner=respond))
    assert run["status"] == ("awaiting_acceptance" if expected == "max_rounds" else "completed")
    assert run["loop_stop_reason"] == expected and run["round"] == 2 and used
    second_round = [("feedback", 2)] if selective else [("plan", 2), ("feedback", 2)]
    assert calls == [("plan", 1), ("feedback", 1), *second_round]
    assert run["round_history"][0]["loop_feedback"]["falsified_constraints"] == card_feedback(1)["falsified_constraints"]
    if expected == "max_rounds":
        assert run["round_history"][0]["loop_feedback"]["ceiling_reached"] == ceiling_claim()
    assert len(list((state.root / "graph-jobs").glob("*/terminal.json"))) == 2


@pytest.mark.parametrize(("path", "value"), [
    (("verified_stop_reason",), "ceiling_reached"), (("metrics",), {}), (("metrics", " "), 1), (("metrics", "secondary"), True),
    (("metrics", "secondary"), float("inf")), (("falsified_constraints", 0, "card_id"), "missing"),
    (("ceiling_reached",), None), (("ceiling_reached", "current_best", "value"), "68"),
    (("ceiling_reached", "physical_bottleneck", "observed_bound"), float("nan")),
    (("ceiling_reached", "physical_bottleneck", "model"), "x" * 513),
    (("ceiling_reached", "relaxations", 0, "expected_headroom"), [12, 8]),
    (("ceiling_reached", "relaxations", 0, "expected_headroom"), [True, 12]),
])
def test_loop_feedback_rejects_invalid_fields(path, value):
    feedback = {**card_feedback(1), "ceiling_reached": ceiling_claim()}
    row = feedback
    for key in path[:-1]:
        row = row[key]
    row[path[-1]] = value
    with pytest.raises(ValueError):
        experiment_cards.parse_loop_feedback(json.dumps(feedback))


def test_feedback_rejects_duplicate_claim_keys_and_oversized_utf8():
    encoded = json.dumps({**card_feedback(1), "ceiling_reached": ceiling_claim()})
    duplicate = encoded.replace('"observed_bound":', '"observed_bound": 1, "observed_bound":')
    with pytest.raises(ValueError, match="Duplicate"):
        experiment_cards.parse_loop_feedback(duplicate)
    with pytest.raises(ValueError, match="bytes"):
        experiment_cards.parse_loop_feedback(encoded.replace("fixed bandwidth", "界" * 44_000))


@pytest.mark.parametrize(("stopped", "verified", "point", "repeat", "expected"), [
    (True, "ceiling_reached", (1, 2), True, "stopped"),
    (False, "ceiling_reached", (2, 1), True, "ceiling_reached"),
    (False, None, (2, 2), False, "target"),
    (False, None, (2, 1), False, "complete"),
    (False, None, (2, 1), True, "max_rounds"),
])
def test_committed_terminal_decision_skips_durable_wait(stopped, verified, point, repeat, expected):
    number, value = point
    loop = LoopNode(2, "samples", target=2)
    decision = loop.decide(number, stopped=stopped, repeat=repeat, metrics={"samples": value},
                           verified_stop_reason=verified)
    assert decision == expected
    checkpoint = {"round": number, "loop_stop_reason": decision}

    async def unexpected_wait(*args, **kwargs):
        pytest.fail("Terminal checkpoint entered a wait")

    assert asyncio.run(loop.wait(checkpoint, stopped=lambda: False, hook=unexpected_wait,
                                 wake_at=1, continue_as_new=True)) == expected


def test_verified_reason_cannot_extend_original_round_budget():
    with pytest.raises(ValueError, match="terminal"):
        LoopNode(1).decide(1, stopped=False, repeat=True, verified_stop_reason="continue")


def test_stop_before_tool_prevents_submission(base):
    state, _, _ = base
    doc = install_job_workflow(base, "local", agents=True)
    config = {"project": "demo", "workflow": doc["id"], "goal": "Measure", "inputs": {"extra": {
        "request": {"command": [sys.executable, "-c", "print(1)"], "timeout_seconds": 10}}}}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(
        human_gates=("plan",), allowed_tools=("job.local",)))
    stopped = engine.stop_run(state, run["run_id"])
    assert stopped["status"] == "stopped" and not (state.root / "graph-jobs").exists()


@pytest.mark.skipif(os.name == "nt", reason="Unix kubectl executable fixture")
@pytest.mark.parametrize("valid", [True, False])
def test_single_shot_kubernetes_from_frozen_graph(base, monkeypatch, valid):
    state, _, directory = base
    doc = install_job_workflow(base, "k8s", agents=False)
    grant = {"schema_version": 1, "permissions": doc["permissions"], "limits": doc["limits"]}
    frozen = workflows.prepare_manifest(state.root, doc["id"], doc["version"], grant, directory / "manifest")
    request = {"command": ["measure"], "timeout_seconds": 10, "namespace": "work", "context": "cluster",
               "image": "example/measure:1"}
    stub = directory / "kubectl"
    stub.write_text(f"#!{sys.executable}\n" + """
import json, os, sys
from pathlib import Path
p = Path(__file__).with_suffix(".json")
args = sys.argv[1:]
assert "--context" in args and args[args.index("--context")+1] == "cluster"
if "create" in args:
    job = json.load(sys.stdin)
    job["metadata"]["uid"] = "first"
    job["spec"]["selector"] = {"matchLabels": {"controller-uid": "first"}}
    job["status"] = {"conditions": [{"type":"Complete", "status":"True"}]}
    p.write_text(json.dumps(job))
elif "pods" in args:
    job = {"items": []}
else:
    job = json.loads(p.read_text())
    if os.environ["JOB_REPLACED"] == "1":
        job["metadata"]["uid"] = "another"
print(json.dumps(job))
""")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(directory) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("JOB_REPLACED", "0" if valid else "1")
    args = (state, "demo", directory / "manifest", frozen["digest"], {"request": request},
            directory / "output", 65536, 30)
    windows = []
    drive = kernel.run_window

    def observed_window(*args, **kwargs):
        windows.append(args[0])
        return drive(*args, **kwargs)

    monkeypatch.setattr(kernel, "run_window", observed_window)
    if valid:
        run = graphs.run_graph(*args, allowed_tools=("job.k8s",))
        assert run["status"] == "succeeded"
        observed = graph_inspection.inspect_graph(state, "demo", args[5], frozen["digest"])
        assert observed["tool_runs"][0]["result_evidence"] == {"status": "corroborated"}
    else:
        run = graphs.run_graph(*args, allowed_tools=("job.k8s",))
        assert run["status"] == "failed" and "UID changed" in run["error"]
        assert not list((state.root / "graph-jobs").glob("*/output.json"))
    assert windows


@pytest.mark.skipif(sys.platform != "linux", reason="Owner receipts use the original Linux clock domain")
def test_owner_backed_mixed_graph_handoff_requires_original_tool_output(base, monkeypatch):
    from pathlib import Path

    from ergora.autopilot import handoff
    from ergora.runtime.process import processes

    state, _, _ = base
    doc = install_job_workflow(base, "local", agents=True)
    request = {"command": [sys.executable, "-c", "print('original measurement')"], "timeout_seconds": 10}
    config = {"project": "demo", "workflow": doc["id"], "mode": "text-only", "goal": "Verify original job output",
              "inputs": {"extra": {"request": request}}, "budget": {"max_rounds": 1}}

    def respond(argv, _cwd, output, _timeout, stdin, *_args, **_kwargs):
        if "Target Leaf: root/feedback" in stdin:
            assert "original measurement" in stdin
        result = {"summary": "Checked", "decision": "approve", "artifacts": {"response": "Checked the receipt"}}
        Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps(result), encoding="utf-8")
        output.mkdir()
        return {"status": "succeeded", "returncode": 0, "output": str(output)}

    monkeypatch.setattr(processes, "run", respond)
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(
        owner_receipts=True, allowed_tools=("job.local",)))
    assert run["status"] == "awaiting_acceptance", run["stop_reason"]
    run = engine.decide_run(state, run["run_id"], "approve", options=engine.DecisionOptions(
        expected_decision_id=run["pending_decision"]["decision_id"]))
    assert run["status"] == "completed"
    assert handoff.export_execution_handoff(state, run["run_id"], kind="development-work")["run_id"] == run["run_id"]
    output, = (state.root / "graph-jobs").glob("*/output.json")
    output.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="digest|receipt|result"):
        handoff.export_execution_handoff(state, run["run_id"], kind="development-work")


def test_failed_local_job_is_terminal_and_cannot_be_dispatched_again(base):
    state, _, _ = base
    doc = install_job_workflow(base, "local", agents=False)
    request = {"command": [sys.executable, "-c", "raise SystemExit(7)"], "timeout_seconds": 10}
    config = {"project": "demo", "workflow": doc["id"], "goal": "Measure", "inputs": {"extra": {"request": request}}}
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(allowed_tools=("job.local",)))
    assert run["status"] == "failed" and run["node_states"]["root/measure"]["status"] == "failed"
    reread = engine.advance_run(state, run["run_id"])
    assert reread["status"] == "failed" and len(list((state.root / "graph-jobs").iterdir())) == 1


def test_single_shot_independent_local_jobs_fill_two_slots(base):
    state, _, root = base
    workspace = root / "workspace"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    projects.create(state, "demo", workspace)
    ports = ["left", "right"]
    nodes = [{**tool_node("local", []), "id": port, "inputs": {"request": {"input": port}}} for port in ports]
    doc = definition("parallel-jobs", nodes)
    doc["inputs"] = ports
    doc["permissions"]["shell"] = True
    imported(base, doc)
    grant = {"schema_version": 1, "permissions": doc["permissions"], "limits": doc["limits"]}
    frozen = workflows.prepare_manifest(state.root, doc["id"], doc["version"], grant, root / "manifest")
    program = """from pathlib import Path
import time, sys
Path(sys.argv[1]).touch()
until = time.monotonic() + 6
while not Path(sys.argv[2]).exists():
    if time.monotonic() >= until:
        raise SystemExit(1)
    time.sleep(.025)
"""
    requests = {port: {"command": [sys.executable, "-c", program, port, ports[1-i]], "timeout_seconds": 10}
                for i, port in enumerate(ports)}
    run = graphs.run_graph(state, "demo", root / "manifest", frozen["digest"], requests, root / "graph",
                           65536, 25, allowed_tools=("job.local",))
    assert run["status"] == "succeeded" and [r["status"] for r in run["tool_runs"]] == ["succeeded"] * 2


def test_new_kubernetes_reader_observes_original_pods_after_cancel_attempt(monkeypatch):
    from ergora.runtime.jobs.contract import JobHandle
    from ergora.runtime.jobs.k8s import KubernetesJobRunner

    handle = JobHandle("k8s", "run", "job", "original", "work", "context", "controller-uid")
    runner = KubernetesJobRunner(namespace="work", context="context")
    pods = [{"metadata": {"name": "worker", "namespace": "work", "uid": "pod",
                          "ownerReferences": [{"kind": "Job", "uid": "original", "controller": True}]}}]

    def kubectl(args, **kwargs):
        assert "delete" not in args and "create" not in args
        return json.dumps({"items": pods}).encode() if "pods" in args else b""

    monkeypatch.setattr(runner, "_command", kubectl)
    assert runner.observe(handle).state == "missing"
    assert runner.observe(handle, cancellation_requested=True).state == "cancelling"
    pods.clear()
    assert runner.observe(handle, cancellation_requested=True).state == "cancelled"


def test_lost_local_result_publication_recovers_the_original_single_job(base, monkeypatch):
    from ergora.agents.tools import job_tool

    state, _, _ = base
    doc = install_job_workflow(base, "local", agents=False)
    request = {"command": [sys.executable, "-c", "print('measurement')"], "timeout_seconds": 10}
    config = {"project": "demo", "workflow": doc["id"], "goal": "Measure", "inputs": {"extra": {"request": request}}}
    write = job_tool.write_immutable_record

    def interrupt(path, value):
        if path.name == "terminal.json":
            raise OSError("Lost terminal publication")
        write(path, value)

    with monkeypatch.context() as patch:
        patch.setattr(job_tool, "write_immutable_record", interrupt)
        run = engine.start_run(state, raw_config=config, options=engine.StartOptions(allowed_tools=("job.local",)))
    assert run["status"] == "needs_reconciliation"
    operation, = (state.root / "graph-jobs").iterdir()
    original = (operation / "handle.json").read_bytes()
    (operation / "handle.json").unlink()
    recovered = engine.advance_run(state, run["run_id"])
    assert recovered["status"] == "awaiting_acceptance"
    assert recovered["node_states"]["root/measure"]["attempts"] == 1
    assert (operation / "terminal.json").is_file()
    assert json.loads((operation / "output.json").read_bytes())["handle"] == json.loads(original)


def test_lost_parent_stop_retains_draining_handle_and_never_repeats_cancel(base, monkeypatch):
    from ergora.agents.tools import job_tool
    from ergora.runtime.jobs.contract import JobObservation

    state, _, _ = base
    doc = install_job_workflow(base, "local", agents=False)
    config = {"project": "demo", "workflow": doc["id"], "goal": "Measure", "inputs": {"extra": {
        "request": {"command": [sys.executable, "-c", "print(1)"], "timeout_seconds": 10}}}}
    # Lose the coordinator's terminal publication after obtaining its original provider UID.
    write = job_tool.write_immutable_record
    with monkeypatch.context() as patch:
        def lose_terminal(path, value):
            if path.name == "terminal.json":
                raise OSError("Lost reply")
            write(path, value)
        patch.setattr(job_tool, "write_immutable_record", lose_terminal)
        run = engine.start_run(state, raw_config=config, options=engine.StartOptions(allowed_tools=("job.local",)))

    cancel_uids = []

    class Draining:
        def cancel(self, handle):
            cancel_uids.append(handle.uid)
            return JobObservation("cancelling")

        def observe(self, handle, *, cancellation_requested=False):
            assert cancellation_requested and cancel_uids == [handle.uid]
            return JobObservation("cancelled", reason="Original process drained")

    monkeypatch.setattr(job_tool, "get_job_runner", lambda *a, **kw: Draining())
    closing = engine.stop_run(state, run["run_id"])
    assert closing["status"] == "stopping" and closing["in_flight_leaves"]
    closed = engine.stop_run(state, run["run_id"])
    assert closed["status"] == "stopped" and not closed["in_flight_leaves"]
    assert len(cancel_uids) == 1


@pytest.mark.skipif(sys.platform != "linux", reason="Verifies elapsed time against the original Linux boot clock")
def test_driver_loss_charges_original_job_deadline_before_feedback(base, monkeypatch):
    from datetime import timedelta

    from ergora.agents.tools import job_tool
    from ergora.runtime import budget_clock

    state, _, _ = base
    doc = install_job_workflow(base, "local", agents=True)
    config = {"project": "demo", "workflow": doc["id"], "goal": "Measure", "budget": {"wall_seconds": 10},
              "inputs": {"extra": {"request": {"command": [sys.executable, "-c", "print(2)"], "timeout_seconds": 8}}}}
    leaves = []

    def agent(ticket):
        leaves.append(ticket["leaf"]["path"])
        return {"status": "succeeded", "result": {"summary": "Plan", "decision": "approve"}}

    with monkeypatch.context() as patch:
        write = job_tool.write_immutable_record
        def lose_terminal(path, value):
            if path.name == "terminal.json":
                raise OSError("Driver interrupted")
            write(path, value)
        patch.setattr(job_tool, "write_immutable_record", lose_terminal)
        run = engine.start_run(state, raw_config=config, options=engine.StartOptions(
            allowed_tools=("job.local",), leaf_runner=agent))
    assert run["status"] == "needs_reconciliation"
    original = budget_clock._clock
    monkeypatch.setattr(budget_clock, "_clock", lambda: (original()[0], original()[1] + 12_000_000_000))

    class Later(budget_clock.datetime):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz) + timedelta(seconds=12)

    monkeypatch.setattr(budget_clock, "datetime", Later)
    resumed = engine.advance_run(state, run["run_id"], leaf_runner=agent)
    assert resumed["status"] == "awaiting_decision" and "budget" in resumed["stop_reason"]
    assert resumed["pending_decision"]["options"] == ["abort"]
    assert leaves == ["root/plan"]


def test_stop_between_job_send_marker_and_submission_prevents_native_launch(base, monkeypatch):
    from ergora.agents.tools import job_tool

    state, _, _ = base
    install_job_workflow(base, "local", agents=False)
    project = state.project("demo")
    command = {"command": [sys.executable, "-c", "raise SystemExit(3)"], "timeout_seconds": 10}
    intent = job_tool.prepare("local", state, "demo", project["revision"], command)
    identity = {"project": "demo", "project_revision": project["revision"], "operation_id": "a" * 32, "intent": intent}
    stopped = False
    write = job_tool.write_atomic_bytes

    def fence(path, data, **kwargs):
        nonlocal stopped
        write(path, data, **kwargs)
        if path.name == "submit-attempt.json":
            stopped = True

    monkeypatch.setattr(job_tool, "write_atomic_bytes", fence)
    import time
    result = job_tool.run(state, identity, 10, lambda: stopped, deadline=time.monotonic() + 10)
    assert result["status"] == "not_dispatched"
    assert not list((state.root / "graph-jobs").rglob("handle.json"))
    assert job_tool.reconcile(state, identity, command)["native_status"] == "not_dispatched"


def benchmark_config(base, *, rounds=9, names=("benchmark", "plan", "review", "benchmark-request")):
    from ergora.storage.assets import canonical_sha256

    state, _, directory = base
    repo = directory / "benchmark-workspace"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    projects.create(state, "benchmark", repo)
    ids = [str(i) * 64 for i in range(6)]
    provenance = {"candidates_sha256": canonical_sha256(sorted(ids)), "constraint": "devices", "model": "throughput_cap", "unit": "samples/window", "workload": "a"*64,
                  "constraints": {"devices": "one"}, "scope": "all_candidates", "overlap": "single_resource",
                  "unavoidable_work": 2, "maximum_rate": 300,
                  "assumptions": "Every sample transfers two bytes over one serial link rated at 300 bytes per window."}
    script = repo / "measure.py"
    script.write_text('''import hashlib, json, subprocess, sys
from pathlib import Path
p = json.loads(sys.argv[-1])
assert Path.cwd() == Path(__file__).parent
assert not Path(".git").exists()
candidate = int(p["candidate"][0])
workload = [n.to_bytes(2, "big") for n in range(150)]
batch_sizes = [(99, 101), (109, 111), (103, 105), (999, 999), (110, 111), (110, 111)]
sizes = batch_sizes[candidate]
row = {"parameters": p}
if max(sizes) <= len(workload):
    def score(batch_size):
        results = [int.from_bytes(sample, "big") for sample in workload[:batch_size]]
        if results != list(range(batch_size)):
            raise RuntimeError("Quality mismatch")
        return len(results)
    row.update(disposition="measured", quality_passed=True,
               paired_samples=[[score(97), score(size)] for size in sizes], window_sha256="c"*64)
else:
    child = subprocess.run([sys.executable, "-c", "raise MemoryError('fixture device capacity')"], capture_output=True)
    diagnostic = child.stderr.decode().strip().splitlines()[-1]
    row.update(disposition="oom", quality_passed=False, wall="device-memory", child_exit=child.returncode,
               child_diagnostic=diagnostic, diagnostic_sha256=hashlib.sha256(diagnostic.encode()).hexdigest())
if p["mode"] == "diagnostic":
    row["bound"] = {"model": "throughput_cap", "scope": "all_candidates", "overlap": "single_resource",
                    "unavoidable_work": min(map(len, workload)), "maximum_rate": sum(map(len, workload)),
                    "source": p["diagnostic"]["source"], "provenance": PROVENANCE}
print(json.dumps(row))
'''.replace('PROVENANCE', repr(provenance)), encoding="utf-8")
    grant = {"capability": "job.local", "request": {"command": [sys.executable, str(script)], "timeout_seconds": 60},
             "driver_sha256": hashlib.sha256(script.read_bytes()).hexdigest(), "driver_arg": 1,
             "candidates": ids, "seed": ids[0], "workload": "a"*64, "baseline": ids[0], "oracle": "b"*64,
             "constraints": {"devices": "one"}, "unit": "samples/window",
             "diagnostic": {"model": "throughput_cap", "constraint": "devices", "source": canonical_sha256(provenance),
                 "timeout_seconds": 200}}
    return {"workflow": install_benchmark(state, directory, names=names)["id"], "mode": "text-only", "project": "benchmark", "goal": "Improve sample rate",
            "auto_accept": True, "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "max",
            "allow_provider_switch": True, "backend_reason": "Offline result-file measurement"},
            "budget": {"max_rounds": rounds, "wall_seconds": 900, "max_prompt_bytes": 65_536},
            "loop": {"benchmark": grant, "metric": "rate", "comparison": "at_least",
                     "target": 200, "feedback_node": "root/" + names[2]}}


def diagnostic_card(incumbent, receipt):
    return {"current_best": incumbent, "physical_bottleneck": {
        "model": "throughput_cap", "observed_bound": 150, "unit": "samples/window", "evidence": receipt},
        "relaxations": [{"constraint": "devices", "proposed_change": "add one device",
            "expected_headroom": [0, 150], "unit": "samples/window", "assumptions": "linear scaling estimate",
            "source": receipt}]}


def benchmark_agents(monkeypatch, config, scenario):
    """Replace just the model command. Exercise the native prompt and result-file protocol."""
    import re

    from ergora.agents.backend_adapters.codex import CodexBackend

    prompts = []
    ids = config["loop"]["benchmark"]["candidates"]

    def command(self, request):
        prompt = request.prompt
        path = re.findall(r"^Target Leaf: (\S+)", prompt, re.M)[-1]
        number = int(re.findall(r"^Autopilot Run: \w+ \(round (\d+)/", prompt, re.M)[-1])
        prompts.append((path, number, prompt))
        response = {}
        decision = "approve"
        if request.role in {"experiment-planner", "reviewer"}:
            lines = [json.loads(s) for s in prompt.splitlines() if s.startswith('{"') and s.endswith("}")]
            measured = next(doc for doc in lines if "trial" in doc)
            context = next(doc for doc in lines if "recent_trial" in doc)
            trial = measured["trial"]
            if number == 5:
                assert context["recent_trial"]["falsified_constraints"][0]["stop_reason"] == "oom"
            repeat_oom = scenario in {"wall", "decline-ceiling", "wrong-stream", "wrong-stream-fallback"}
            response["candidate"] = ids[3] if repeat_oom else ids[min(number, 5)]
            if trial["parameters"]["mode"] == "diagnostic":
                if repeat_oom and scenario != "wrong-stream-fallback":
                    response = {}
                if request.role == "experiment-planner":
                    card = diagnostic_card(context["current_best"], context["diagnostic_stdout_sha256"])
                    if scenario in {"wrong-stream", "wrong-stream-fallback"}:
                        card["physical_bottleneck"]["evidence"] = measured["job_output_sha256"]
                    response["ceiling_reached"] = card
                elif scenario != "wrong-stream-fallback":
                    verification = context["diagnostic_card_verification"]
                    response.update(verdict="ceiling-reached", ceiling_sha256=verification["proposed_ceiling_sha256"],
                                    evidence=verification["diagnostic_stdout_sha256"])
                    if scenario == "decline-ceiling":
                        decision = "request-changes"
            if request.role == "experiment-planner" and scenario == "extra-design-key":
                response["ceiling_reached"] = {}
            if request.role == "reviewer":
                if scenario == "wrong-successor":
                    response["candidate"] = trial["parameters"]["candidate"]
                samples = trial.get("paired_samples")
                response["metrics"] = {"rate": sum(p[1] for p in samples) / len(samples)} if samples else {}
                if number == 2 and scenario == "fabricated":
                    response["metrics"] = {"rate": 400}
                if scenario == "wrong-successor" or (number == 2 and scenario == "rejected"):
                    decision = "request-changes"
        doc = {"summary": path, "artifacts": {"response": json.dumps(response)}}
        if scenario == "malformed-design" and len(prompts) == 1:
            doc["artifacts"]["response"] = '{candidate:"unquoted key"}'
        if request.role == "reviewer":
            doc["decision"] = decision
        program = "import pathlib, sys; pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())"
        return [sys.executable, "-c", program, str(request.protocol / "result.json")], json.dumps(doc)

    monkeypatch.setattr(CodexBackend, "command", command)
    return prompts


def test_benchmark_repairs_design_json_without_repeating_job(base, monkeypatch):
    state, _, _ = base
    config = benchmark_config(base, rounds=1)
    prompts = benchmark_agents(monkeypatch, config, "malformed-design")
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(allowed_tools=("job.local",)))
    assert [path for path, _, _ in prompts] == ["root/plan", "root/plan", "root/review"], run.get("stop_reason")
    assert "invalid_response_json" in prompts[1][2]
    assert run["committed_loop_round"] == 1
    assert len(list((state.root / "graph-jobs").glob("*/submit-attempt.json"))) == 1


@pytest.mark.parametrize("scenario", ["wall", "decline-ceiling", "wrong-stream", "wrong-stream-fallback"])
def test_diagnostic_card_verification_in_text_only_prompts(base, monkeypatch, scenario):

    state, _, _ = base
    config = benchmark_config(base, rounds=4)
    candidates = config["loop"]["benchmark"]["candidates"]
    candidates[1], candidates[2] = candidates[2], candidates[1]
    prompts = benchmark_agents(monkeypatch, config, scenario)
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(allowed_tools=("job.local",)))
    nodes = run["node_states"]
    assert run["config"]["mode"] == "text-only"
    assert nodes["root/benchmark"]["status"] == "completed", (run["status"], run.get("stop_reason"), nodes["root/benchmark"])
    job_dir = state.root / "graph-jobs" / nodes["root/benchmark"]["last_run_id"]
    output = json.loads((job_dir / "output.json").read_bytes())
    stdout = hashlib.sha256(output["artifacts"]["stdout.txt"]["text"].encode()).hexdigest()
    assert stdout != sha(output)
    expected_candidates = sha(sorted(candidates))

    def prompt_context(path):
        prompt = next(p for leaf, number, p in prompts if leaf == path and number == 4)
        return json.loads(next(line for line in prompt.splitlines() if line.startswith("{") and '"recent_trial":' in line)), prompt

    design, instructions = prompt_context("root/plan")
    assert design["diagnostic_stdout_sha256"] == stdout and design["candidates_sha256"] == expected_candidates
    assert "physical_bottleneck.evidence" in instructions
    assert "diagnostic_card_verification" not in design
    design_run = state.root / "runs" / nodes["root/plan"]["last_run_id"]
    design_result = json.loads((design_run / "result.json").read_bytes())
    card = json.loads(design_result["artifacts"]["response"])["ceiling_reached"]
    review, _ = prompt_context("root/review")
    check = review["diagnostic_card_verification"]
    assert check["proposed_ceiling_sha256"] == sha(card)
    assert check["candidates_sha256"] == expected_candidates and check["candidates_sha256_verified"] is True
    assert check["diagnostic_stdout_sha256"] == stdout
    wrong_stream = scenario in {"wrong-stream", "wrong-stream-fallback"}
    assert check["physical_bottleneck_evidence_matches"] is (not wrong_stream)
    review_run = state.root / "runs" / nodes["root/review"]["last_run_id"]
    review_result = json.loads((review_run / "result.json").read_bytes())
    assert review_result["decision"] == ("request-changes" if scenario == "decline-ceiling" else "approve")
    echo = json.loads(review_result["artifacts"]["response"])
    if scenario == "wrong-stream-fallback":
        assert set(echo) == {"candidate", "metrics"} and echo["candidate"] == candidates[3]
        assert "physical_bottleneck.evidence" in check["card_validation_error"]
        assert run["loop_feedback"]["reason"] == "unverified_ceiling"
        assert run["loop_stop_reason"] == "max_rounds" and "decision_card" not in run
        return
    assert echo["ceiling_sha256"] == check["proposed_ceiling_sha256"] and echo["evidence"] == stdout
    if scenario == "wrong-stream":
        assert "physical_bottleneck.evidence" in check["card_validation_error"]
        assert check["card_validation_error"] in run["stop_reason"]
    else:
        assert check["card_validation_error"] is None
    if scenario == "wall":
        assert run["loop_stop_reason"] == "ceiling_reached" and run["decision_card"] == card
    else:
        assert run["loop_stop_reason"] == "review_rejected" and "decision_card" not in run


@pytest.mark.parametrize("scenario", ["ceiling", "fabricated", "rejected", "reachable"])
def test_benchmark_receipt_ratchet(base, monkeypatch, scenario):
    from ergora.autopilot import handoff
    from ergora.storage.state import State

    state, _, _ = base
    config = benchmark_config(base)
    if scenario == "reachable":
        config["loop"]["target"] = 140
        config["budget"]["max_rounds"] = 7
    prompts = benchmark_agents(monkeypatch, config, scenario)
    with pytest.raises(ValueError, match="allow-tool"):
        engine.start_run(state, raw_config=config)
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(allowed_tools=("job.local",)))
    directory = state.root / "autopilot" / "runs" / run["run_id"]
    frozen = workflows.inspect_manifest(directory / "manifest", material=True)["composition"]
    assert {node["path"] for node in frozen["instances"] if node["permissions"]["shell"]} == {"root", "root/benchmark"}
    assert all(leaf["permissions"]["shell"] is ("capability" in leaf) for leaf in run["leaves"])
    assert len(run["leaves"]) == 3
    assert prompts and max(len(prompt.encode()) for _, _, prompt in prompts) <= config["budget"]["max_prompt_bytes"]
    decisions = [json.loads(p.read_bytes()) for p in sorted((directory / "benchmark").glob("round-*.json"))]
    jobs = list((state.root / "graph-jobs").glob("*/submit-attempt.json"))
    if scenario == "reachable":
        assert len(jobs) == 7 and decisions[5]["next_diagnostic"]
        assert run["loop_stop_reason"] == "max_rounds" and "decision_card" not in run
        return
    if scenario != "ceiling":
        assert run["status"] == "failed", run["stop_reason"]
        assert run["loop_stop_reason"] == ("metric_mismatch" if scenario == "fabricated" else "review_rejected")
        assert run["current_best"] == decisions[0]["current_best"]
        if scenario == "fabricated":
            falsified, = run["loop_feedback"]["falsified_constraints"]
            assert falsified["observed_metric"] == {"rate": 110} and falsified["window"] == decisions[1]["receipt"]
        assert len(jobs) == 2
        return
    assert run["status"] == "completed", run.get("stop_reason") or run.get("pending_decision")
    assert [v["reason"] for v in decisions[:6]] == ["seed", "improved", "regression", "oom", "improved", "tie"]
    assert decisions[1]["current_best"] == decisions[2]["current_best"] == decisions[3]["current_best"]
    assert decisions[2]["falsified_constraints"][0]["window"] == decisions[2]["receipt"]
    assert [d["next_diagnostic"] for d in decisions] == [False]*5 + [True, False]
    assert run["round"] == len(jobs) == 7 < config["budget"]["max_rounds"]
    assert len(prompts) == 2 * len(jobs)
    assert run["loop_stop_reason"] == "ceiling_reached"
    assert run["decision_card"]["current_best"]["value"] == 110.5
    cold = State(state.root)
    assert engine.inspect_run(cold, run["run_id"])["decision_card"] == run["decision_card"]
    assert engine.advance_run(cold, run["run_id"])["decision_card"] == run["decision_card"]
    with pytest.raises(ValueError):
        engine.decide_run(cold, run["run_id"], "revise", engine.DecisionOptions(note="again"))
    record = handoff.export_execution_handoff(cold, run["run_id"], kind="training-experiment")
    assert handoff.inspect_handoff(cold, run["run_id"], record["handoff_id"])["decision_card"] == run["decision_card"]
    assert len(list((state.root / "graph-jobs").glob("*/submit-attempt.json"))) == len(jobs)
    from ergora.autopilot.attempts import tool_nodes

    seed_nodes, next_nodes = [snapshot["node_states"] for snapshot in run["round_history"][:2]]
    attempt = next_nodes["root/benchmark"]["tool_attempt"]
    bench = next(leaf for leaf in run["leaves"] if leaf["path"] == "root/benchmark")
    reserved, _ = tool_nodes.inspect(cold, run, bench, attempt, recover=True)
    assert reserved["selection"]["root/plan"] == seed_nodes["root/plan"]["output_sha256"]
    assert reserved["selection"]["root/review"] == seed_nodes["root/review"]["output_sha256"]
    for path in ("root/plan", "root/review"):
        leaves = [{**leaf, "capability": bench["capability"]} if leaf["path"] == path else leaf for leaf in run["leaves"]]
        with pytest.raises(ValueError, match="tool capability"):
            tool_nodes.inspect(cold, {**run, "leaves": leaves}, bench, attempt, recover=True)
    design_result = state.root / "runs" / seed_nodes["root/plan"]["last_run_id"] / "result.json"
    original_design = design_result.read_bytes()
    design_result.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="result receipt SHA-256 mismatch"):
        tool_nodes.inspect(cold, run, bench, attempt, recover=True)
    design_result.write_bytes(original_design)

    output = state.root / "graph-jobs" / run["node_states"]["root/benchmark"]["last_run_id"] / "output.json"
    original = output.read_bytes()
    output.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="digest"):
        engine.advance_run(cold, run["run_id"])
    output.write_bytes(original)

    from ergora.autopilot.state import _store

    run.update(status="running", loop_stop_reason="continue")
    run.pop("benchmark_sha256")
    run.pop("decision_card")
    run["node_states"]["root/benchmark"]["status"] = "pending"
    _store.save_run_state(directory, run)
    with pytest.raises(ValueError, match="completed leaf receipt"):
        engine.advance_run(cold, run["run_id"])
    assert len(list((state.root / "graph-jobs").glob("*/submit-attempt.json"))) == len(jobs)


@pytest.mark.parametrize("fault", [None, "lost-handle", "replaced-pod"])
def test_kubernetes_benchmark_from_pinned_job(base, monkeypatch, fault):
    from ergora.agents.tools import job_tool
    from ergora.runtime.jobs.k8s import KubernetesJobRunner

    state, _, _ = base
    config = benchmark_config(base, rounds=1)
    config["loop"]["target"] = 100
    grant = config["loop"]["benchmark"]
    grant.pop("driver_sha256")
    command = ["measure", "--literal=$(NAME)"]
    image = "example/measure@sha256:" + "1"*64
    config["workflow"] = install_benchmark(state, base[2], "job.k8s")["id"]
    grant.update(capability="job.k8s", request={"command": command, "namespace": "bench", "context": "sandbox",
                                               "image": image, "timeout_seconds": 17})
    benchmark_agents(monkeypatch, config, "k8s")
    which = job_tool.shutil.which
    monkeypatch.setattr(job_tool.shutil, "which", lambda name, *a, **kw: "kubectl" if name == "kubectl" else which(name, *a, **kw))
    submitted = []
    pod = {"metadata": {"name": "first-pod", "uid": "pod-uid", "namespace": "bench",
                        "ownerReferences": [{"controller": True, "kind": "Job", "uid": "job-uid"}]}}

    def kubectl(self, args, *, body=None, limit=None):
        assert args[:4] == ["--context", "sandbox", "--namespace", "bench"]
        if "create" in args:
            assert isinstance(body, dict)
            spec = body["spec"]
            container, = spec["template"]["spec"]["containers"]
            assert 1 <= spec["activeDeadlineSeconds"] <= 17 and spec["backoffLimit"] == 0
            assert container["image"] == image and container["command"][:-1] == ["measure", "--literal=$$(NAME)"]
            params = json.loads(container["command"][-1])
            assert params["candidate"] == grant["seed"] and params["mode"] == "trial"
            body["metadata"]["uid"] = "job-uid"
            spec["selector"] = {"matchLabels": {"controller-uid": "job-uid"}}
            body["status"] = {"conditions": [{"type": "Complete", "status": "True"}]}
            submitted.append((params, body))
        if "pods" in args:
            assert "controller-uid=job-uid" in args
            return json.dumps({"items": [pod]}).encode()
        if "logs" in args:
            assert args[5:8] == ["pod/first-pod", "-c", "job"]
            return json.dumps({"parameters": submitted[0][0], "paired_samples": [[100, 100]],
                               "quality_passed": True, "disposition": "measured", "window_sha256": "c"*64}).encode()
        if "pod" in args:
            assert "first-pod" in args
            return json.dumps({"metadata": {"uid": "replaced"}} if fault == "replaced-pod" else pod).encode()
        return json.dumps(submitted[0][1]).encode()

    monkeypatch.setattr(KubernetesJobRunner, "_command", kubectl)
    original = job_tool.write_immutable_record

    def publish(path, value):
        if fault == "lost-handle" and path.name == "handle.json":
            raise OSError("Lost submission acknowledgement")
        original(path, value)

    monkeypatch.setattr(job_tool, "write_immutable_record", publish)
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(allowed_tools=("job.k8s",)))
    if fault:
        assert run["status"] == "needs_reconciliation"
        resumed = engine.advance_run(state, run["run_id"])
        assert resumed["status"] == "needs_reconciliation" and "current_best" not in resumed
    else:
        assert run["loop_stop_reason"] == "target" and run["current_best"]["value"] == 100
        output, = (state.root / "graph-jobs").glob("*/output.json")
        job = json.loads(output.read_bytes())
        assert job["handle"]["uid"] == "job-uid" and "logs/first-pod.txt" in job["artifacts"]
    assert len(submitted) == 1


def test_stopped_benchmark_preserves_original_round(base, monkeypatch):
    state, _, _ = base
    config = benchmark_config(base)
    benchmark_agents(monkeypatch, config, "stop")
    opts = engine.StartOptions(allowed_tools=("job.local",), human_gates=("benchmark",))
    run = engine.start_run(state, raw_config=config, options=opts)
    assert run["pending_decision"]["node"] == "root/benchmark"
    stopped = engine.stop_run(state, run["run_id"])
    assert engine.advance_run(state, run["run_id"])["status"] == stopped["status"] == "stopped"
    assert not (state.root / "graph-jobs").exists()


def test_stop_uses_sent_benchmark_uid_when_round_archive_is_missing(base, monkeypatch):
    from ergora.agents.tools import job_tool
    from ergora.autopilot.attempts import tool_nodes
    from ergora.autopilot.state import _store
    from ergora.runtime.jobs.contract import JobObservation

    state, _, _ = base
    config = benchmark_config(base, rounds=2)
    benchmark_agents(monkeypatch, config, "measured")
    write = job_tool.write_immutable_record
    completed = []

    def interrupt_second_result(path, value):
        if path.name == "terminal.json":
            completed.append(value)
            if len(completed) == 2:
                raise OSError("Lost second Job result")
        write(path, value)

    monkeypatch.setattr(job_tool, "write_immutable_record", interrupt_second_result)
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(allowed_tools=("job.local",)))
    assert run["round"] == 2 and run["status"] == "needs_reconciliation"
    directory = state.root / "autopilot" / "runs" / run["run_id"]
    entry, = run["in_flight_leaves"]
    operation = state.root / "graph-jobs" / entry["agent_run_id"]
    expected = json.loads((operation / "handle.json").read_bytes())
    blob, = (directory / "rounds").iterdir()
    blob.unlink()
    cancelled = []

    class Draining:
        def cancel(self, handle):
            cancelled.append(handle.uid)
            return JobObservation("cancelling")

    monkeypatch.setattr(job_tool, "get_job_runner", lambda *args, **kwargs: Draining())
    dispatch = Path(entry["input_dir"]) / "dispatch.json"
    original = dispatch.read_bytes()
    dispatch.write_bytes(b"{}")
    with pytest.raises(ValueError, match="round blob"):
        engine.stop_run(state, run["run_id"])
    assert not cancelled
    dispatch.write_bytes(original)
    with pytest.raises(ValueError, match="round blob"):
        engine.stop_run(state, run["run_id"])
    assert cancelled == [expected["uid"]]
    assert json.loads((operation / "cancel-attempt.json").read_bytes()) == {"uid": expected["uid"], "cause": "stop"}

    # Completion can race STOP. Only promote a result whose original selection still verifies.
    write(operation / "terminal.json", completed[1])
    projection = _store.load_run_projection(state, run["run_id"])[1]
    job = next(leaf for leaf in run["leaves"] if leaf["path"] == "root/benchmark")
    with pytest.raises(ValueError, match="round blob"):
        tool_nodes.inspect(state, projection, job, entry, recover=True, cancel=True)


@pytest.mark.parametrize("late", [False, True])
def test_two_oom_receipts_select_one_diagnostic_and_close_grant(base, monkeypatch, late):
    from ergora.autopilot.attempts import tool_nodes

    state, _, _ = base
    config = benchmark_config(base)
    config.update(auto_accept=False)
    benchmark_agents(monkeypatch, config, "wall")
    remaining = tool_nodes.remaining_budget

    def budget(run):
        return 60 if late and run["round"] == 4 else remaining(run)

    monkeypatch.setattr(tool_nodes, "remaining_budget", budget)
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(allowed_tools=("job.local",)))
    jobs = list((state.root / "graph-jobs").glob("*/submit-attempt.json"))
    assert run["round"] == 4
    if late:
        assert run["current_best"]["value"] == 100 and len(jobs) == 3
        assert "180 seconds" in run["stop_reason"]
        cold = engine.inspect_run(state, run["run_id"])
        assert cold["status"] == "failed" and cold["round"] == 4
        assert cold["committed_loop_round"] == 3 and cold["loop_stop_reason"] == "continue"
        assert "benchmark_sha256" not in cold
        return
    assert len(jobs) == 4 and run["status"] == "awaiting_acceptance"
    assert run["loop_stop_reason"] == "ceiling_reached"
    assert "revise" not in run["pending_decision"]["options"]
    with pytest.raises(ValueError, match="benchmark round"):
        engine.decide_run(state, run["run_id"], "revise", engine.DecisionOptions(note="one more trial"))
    assert engine.advance_run(state, run["run_id"])["status"] == "awaiting_acceptance"
    assert len(list((state.root / "graph-jobs").glob("*/submit-attempt.json"))) == len(jobs)


@pytest.mark.parametrize("invalid", ["workload", "overlap", "utilization", "unsupported-work", "contradicted",
                                     "candidates", "structure", "review", "missing-hash", "review-evidence"])
def test_ceiling_requires_corroborated_physical_operands(invalid):
    from ergora.autopilot.policy import benchmark
    from ergora.storage.assets import canonical_sha256

    candidates = ["a"*64, "b"*64]
    constraints = {"devices": "one"}
    provenance = {"constraint": "devices", "model": "serial_floor", "unit": "ms", "workload": "c"*64,
                  "constraints": constraints, "candidates_sha256": canonical_sha256(candidates),
                  "assumptions": "One unavoidable serial transfer per step at the rated bandwidth",
                  "scope": "all_candidates", "overlap": "single_resource", "unavoidable_work": 680, "maximum_rate": 10}
    source = canonical_sha256(provenance)
    diagnostic = {"model": "serial_floor", "source": source, "constraint": "devices"}
    grant = {"unit": "ms", "diagnostic": diagnostic, "workload": "c"*64, "constraints": constraints, "candidates": candidates}
    rule = {"benchmark": grant, "target": 60}
    best = {"candidate": candidates[0], "value": 65 if invalid == "contradicted" else 72, "unit": "ms", "receipt": "e"*64}
    bound = {**provenance, "source": source, "provenance": provenance.copy()}
    value = 68
    if invalid == "workload":
        bound["provenance"]["workload"] = "d"*64
    elif invalid == "overlap":
        bound["overlap"] = "overlapping"
    elif invalid == "utilization":
        bound.pop("unavoidable_work")
        bound["utilization"] = 1
    elif invalid == "unsupported-work":
        bound["unavoidable_work"] = 690
        value = 69
    elif invalid == "candidates":
        bound["provenance"]["candidates_sha256"] = "0"*64
    observed = {"receipt": "f"*64, "trial": {"bound": bound, "parameters": {"mode": "diagnostic"}, "quality_passed": True}}
    card = {"current_best": best, "physical_bottleneck": {"model": "serial_floor", "unit": "ms",
            "observed_bound": value, "evidence": observed["receipt"]}, "relaxations": [{"constraint": "devices",
            "proposed_change": "increase bandwidth", "expected_headroom": 10, "unit": "ms",
            "assumptions": "same work per step", "source": source}]}
    if invalid == "structure":
        del card["physical_bottleneck"]["model"]
    review = {"metrics": {}, "verdict": "ceiling-reached", "ceiling_sha256": canonical_sha256(card), "evidence": observed["receipt"]}
    if invalid == "review":
        review["ceiling_sha256"] = "0"*64
    elif invalid == "missing-hash":
        del review["ceiling_sha256"]
    elif invalid == "review-evidence":
        review["evidence"] = "0"*64
    responses = benchmark.RoundReview({"ceiling_reached": card}, review, True)
    if invalid == "structure":
        _, check = benchmark.diagnostic_card_verification(rule, best, observed, card)
        assert check["proposed_ceiling_sha256"] is None
        with pytest.raises(ValueError) as invalid_card:
            responses.assess(rule, observed, best, None, False)
        assert str(invalid_card.value) == check["card_validation_error"]
        return
    rejection, error, accepted_card = responses.assess(rule, observed, best, None, False)
    assert rejection == "review_rejected" and error and accepted_card is None
    if invalid == "missing-hash":
        assert error == "Reviewer ceiling_sha256 is missing"
    elif invalid == "review":
        assert "Reviewer ceiling_sha256 differs" in error
    elif invalid == "review-evidence":
        assert "Reviewer evidence" in error
    elif invalid == "candidates":
        _, check = benchmark.diagnostic_card_verification(rule, best, observed, card)
        assert check["candidates_sha256_verified"] is False and check["card_validation_error"] == error


def test_paired_baseline_drift_and_ungranted_selection_retain_incumbent():
    from ergora.autopilot.policy import benchmark

    first, second = "a"*64, "b"*64
    rule = {"metric": "samples", "comparison": "at_least", "target": 300, "benchmark": {
        "baseline": first, "workload": "c"*64, "oracle": "d"*64, "constraints": {"devices": "one"},
        "unit": "samples", "seed": first, "candidates": [first, second], "baseline_relative_tolerance": .01,
        "request": {"timeout_seconds": 20}}}
    proposal = {"candidate": second}

    def measured(previous, baseline, candidate):
        trial = {"parameters": benchmark.data_argument(rule, previous), "disposition": "measured",
                 "quality_passed": True, "paired_samples": [[baseline, candidate]], "window_sha256": "e"*64}
        return {"trial": trial, "receipt": "f"*64, "job": "local", "stream": "stdout.txt",
                "operation_id": "a"*32, "job_output_sha256": "0"*64}

    seed_review = benchmark.RoundReview(proposal, {**proposal, "metrics": {"samples": 110}}, True)
    seed = benchmark.verdict(rule, 1, None, measured(None, 100, 110), seed_review)
    seed["next_diagnostic"] = False
    observation = measured(seed, 200, 150)
    review = {**proposal, "metrics": {"samples": 150}}
    drift = benchmark.verdict(rule, 2, seed, observation, benchmark.RoundReview(proposal, review, True))
    assert drift["reason"] == "baseline_drift" and drift["current_best"] == seed["current_best"] and not drift["slow"]
    invalid = benchmark.RoundReview({**proposal, "command": ["extra"]}, review, True)
    rejected = benchmark.verdict(rule, 2, seed, observation, invalid)
    assert rejected["current_best"] == seed["current_best"] and rejected["next_candidate"] is None
    extra = benchmark.RoundReview(proposal, {**review, "evidence": "f"*64}, True,
                                  review_task=b"\n" + benchmark.trial_response_contract("reviewer"))
    rejected = benchmark.verdict(rule, 2, seed, observation, extra)
    assert rejected["reason"] == "review_rejected" and "review keys" in rejected["review_error"]
    missing_score = benchmark.RoundReview(proposal, proposal, True, review_task=extra.review_task)
    rejected = benchmark.verdict(rule, 2, seed, observation, missing_score)
    assert rejected["reason"] == "metric_mismatch" and rejected["falsified_constraints"]


@pytest.mark.parametrize(("scenario", "detail"), [
    ("extra-design-key", "design keys"), ("wrong-successor", "successor"),
])
def test_benchmark_identifies_invalid_design_and_successor(base, monkeypatch, scenario, detail):
    state, _, _ = base
    config = benchmark_config(base, rounds=1)
    prompts = benchmark_agents(monkeypatch, config, scenario)
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(allowed_tools=("job.local",)))
    assert run["status"] == "failed" and detail in run["stop_reason"]
    if scenario == "extra-design-key":
        assert all(path != "root/review" for path, _, _ in prompts)
    else:
        assert run["loop_stop_reason"] == "review_rejected"
        assert run["committed_loop_round"] == 1


@pytest.mark.parametrize(("field", "value", "message"), [
    ("timeout_seconds", 179, r"diagnostic\.timeout_seconds.*180.*300"),
    ("timeout_seconds", 301, r"diagnostic\.timeout_seconds.*180.*300"),
    ("source", None, r"diagnostic\.source"), ("source", "unhashed", r"diagnostic\.source"),
    ("model", None, r"diagnostic\.model"), ("constraint", "unknown", r"diagnostic\.constraint"),
])
def test_diagnostic_grant_reports_invalid_field(base, field, value, message):
    from ergora.autopilot.policy import benchmark

    rule = benchmark_config(base)["loop"]
    diagnostic = rule["benchmark"]["diagnostic"]
    if value is None:
        del diagnostic[field]
    else:
        diagnostic[field] = value
    with pytest.raises(ValueError, match="Invalid bounded benchmark diagnostic: " + message):
        benchmark.validate_grant(rule)


def test_benchmark_review_and_handoff_use_committed_evidence(base, monkeypatch):
    from ergora.autopilot import handoff
    from ergora.storage.assets import canonical_sha256

    state, _, _ = base
    config = benchmark_config(base, rounds=3, names=("sample", "select", "assess", "driver"))
    config["loop"]["benchmark"]["baseline_relative_tolerance"] = .02
    prompts = benchmark_agents(monkeypatch, config, "measured")
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(allowed_tools=("job.local",)))
    assert run["pending_decision"]["options"] == ["approve", "abort"]
    run = engine.decide_run(state, run["run_id"], "approve",
                            engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"]))
    assert run["status"] == "completed", run["stop_reason"]
    run_id = run["run_id"]
    seed = json.loads((state.root / "autopilot" / "runs" / run_id / "benchmark" / "round-1.json").read_bytes())
    assert set(seed["sources"]) == {"root/sample", "root/select", "root/assess"}
    for path, number, prompt in prompts:
        if number == 1 and path in ("root/select", "root/assess"):
            example, _ = json.JSONDecoder().raw_decode(prompt.split("A trial design result looks like ", 1)[1])
            assert json.loads(example["artifacts"]["response"]) == {"candidate": "<64-hex-sha256>"}
    reviews = [prompt for path, number, prompt in prompts if path == "root/assess" and number > 1]
    assert len(reviews) == 2
    for prompt in reviews:
        context = next(json.loads(line) for line in prompt.splitlines() if line.startswith('{"candidates":'))
        trial = context["recent_trial"]
        assert trial["reference_baseline"] == seed["baseline"] == 97
        assert trial["seed_receipt"] == seed["receipt"]
        assert trial["window_sha256"] == seed["window_sha256"]
        assert trial["baseline_relative_tolerance"] == .02

    record = handoff.export_execution_handoff(state, run_id, kind="training-experiment")
    inspected = handoff.inspect_handoff(state, run_id, record["handoff_id"])
    assert record["loop_stop_reason"] == inspected["loop_stop_reason"] == "max_rounds"
    assert record["current_best"] == inspected["current_best"] == run["current_best"]
    assert run["current_best"]["value"] == 110 and run["current_best"] != seed["current_best"]

    stored = Path(record["path"])
    original = json.loads(stored.read_bytes())
    for field, replacement in (("loop_stop_reason", "target"), ("current_best", seed["current_best"])):
        modified = {**original, field: replacement}
        del modified["handoff_sha256"]
        stored.write_text(json.dumps({**modified, "handoff_sha256": canonical_sha256(modified)}), encoding="utf-8")
        with pytest.raises(ValueError, match="does not match live completed run"):
            handoff.inspect_handoff(state, run_id, record["handoff_id"])


def _paired_case(pairs, *, direction="at_least", threshold=.01, foreign_baseline=False):
    from statistics import mean

    from ergora.autopilot.policy import benchmark

    first, second = "a"*64, "b"*64
    baseline = "9"*64 if foreign_baseline else first
    rule = {"metric": "rate", "comparison": direction, "target": 200, "benchmark": {
        "baseline": baseline, "workload": "c"*64, "oracle": "d"*64, "constraints": {"devices": "one"},
        "unit": "samples", "seed": first, "candidates": [first, second], "request": {"timeout_seconds": 10},
        "min_relative_improvement": threshold}}
    old = {"current_best": {"candidate": first, "value": 100, "unit": "samples", "receipt": "1"*64},
           "next_candidate": second, "next_diagnostic": False, "reference_baseline": 100,
           "window_sha256": "e"*64, "slow": False, "wall": None}
    trial = {"parameters": benchmark.data_argument(rule, old), "disposition": "measured", "quality_passed": True,
             "paired_samples": pairs, "window_sha256": "e"*64, "interleaved": True, "profiled": False,
             "block_ids": list(range(len(pairs))), "authority": "official"}
    observed = {"trial": trial, "receipt": "f"*64, "job": "original", "stream": "stdout.txt", "measurement_mode": "trial",
                "operation_id": "a"*32, "job_output_sha256": "0"*64, "authority": "official", "attempt_sha256": "3"*64}
    design = {"candidate": second}
    review = benchmark.RoundReview(design, {**design, "metrics": {"rate": mean(p[1] for p in pairs)}}, True)
    return rule, old, observed, review


@pytest.mark.parametrize(("direction", "delta", "threshold", "count", "reason"), [
    ("at_least", 0, 0, 8, "no_material_improvement"), ("at_least", 1, .01, 8, "no_material_improvement"),
    ("at_least", .01, .01, 8, "no_material_improvement"), ("at_least", .01, .01, 2, "insufficient_evidence"),
    ("at_least", 4, .01, 7, "insufficient_evidence"), ("at_least", 4, .01, 129, "insufficient_evidence"), ("at_most", -3, .01, 8, "improved"),
    ("at_most", 3, 0, 8, "no_material_improvement"), ("at_least", 3, .01, 8, "improved"),
])
def test_strict_paired_promotion(direction, delta, threshold, count, reason):
    from ergora.autopilot.policy import benchmark

    rule, old, obs, review = _paired_case([[100, 100+delta]] * count, direction=direction, threshold=threshold)
    result = benchmark.verdict(rule, 2, old, obs, review)
    assert result["reason"] == reason
    assert (result["current_best"] != old["current_best"]) == (reason == "improved")
    if 8 <= count <= 128:
        ci = result["paired_bootstrap"]
        assert ci["ci_low"] == pytest.approx(delta / 100 * (1 if direction == "at_least" else -1))
        if delta == 1:
            assert ci["ci_low"] == threshold


@pytest.mark.parametrize(("candidate", "reason"), [(.11, "no_material_improvement"), (.11000000000000001, "improved")])
def test_fractional_paired_threshold_uses_fsum(candidate, reason):
    import math

    from ergora.autopilot.policy import benchmark

    pairs = [[.1, candidate]] * 8
    rule, old, obs, review = _paired_case(pairs, threshold=.10)
    old["reference_baseline"] = .1
    verdict = benchmark.verdict(rule, 2, old, obs, review)
    ref = math.fsum([.1] * 8)
    effect = (math.fsum([candidate] * 8) - ref) / ref
    assert [verdict["paired_bootstrap"][key] for key in ("point_effect", "ci_low", "ci_high")] == [effect] * 3
    assert verdict["reason"] == reason


def test_nonfinite_derived_relative_effect_is_rejected():
    from ergora.autopilot.policy import benchmark

    with pytest.raises(ValueError, match="non-finite relative effect"):
        benchmark.paired_bootstrap([[5e-324, 1.0]] * 8, "at_least", "a" * 64, .10)


def test_strict_interleaved_blocks_and_incumbent_comparator():
    from ergora.autopilot.policy import benchmark
    from ergora.identity import canonical_sha256

    pairs = [[x, x+3] for x in [98, 99, 100, 101, 102, 101, 100, 99]]
    rule, old, obs, review = _paired_case([[100, cand] for _, cand in pairs], foreign_baseline=True)
    trial = obs["trial"]
    def decide():
        return benchmark.verdict(rule, 2, old, obs, review)
    assert decide()["reason"] == "insufficient_evidence"
    trial["comparison_pairs"] = pairs
    assert decide()["paired_bootstrap"] == {
        "method": "paired_bootstrap_percentile_95_v1", "sample_count": 8, "pair_digest": canonical_sha256(pairs),
        "direction": "at_least", "comparison_ref": old["current_best"]["candidate"], "min_relative_improvement": .01,
        "point_effect": .03, "ci_low": 24/807, "ci_high": 24/793}
    assert decide()["reason"] == "improved"
    for key, value in (("profiled", True), ("block_ids", ["same"] * 8), ("interleaved", False),
                       ("comparison_pairs", [[c, c + 1] for c, _ in pairs])):
        saved = trial[key]
        trial[key] = value
        assert decide()["reason"] == "insufficient_evidence"
        trial[key] = saved
    rule["benchmark"]["comparison_ref"] = rule["benchmark"]["baseline"]
    trial["parameters"] = benchmark.data_argument(rule, old)
    assert decide()["reason"] == "comparison_mismatch"
    obs["authority"] = "exploratory"
    assert decide()["reason"] == "exploratory_rejected" and decide()["current_best"] == old["current_best"]
    obs.pop("authority")
    assert decide()["reason"] == "unbound_job"


def test_legacy_paired_verdict_serialization_identity():
    from ergora.autopilot.policy import benchmark
    from ergora.identity import canonical_sha256

    rule, _, observed, review = _paired_case([[100, 100.01], [100, 100]])
    del rule["benchmark"]["min_relative_improvement"]
    observed["trial"] = {"parameters": benchmark.data_argument(rule, None), "disposition": "measured", "quality_passed": True,
                         "paired_samples": [[100, 100.01], [100, 100]], "window_sha256": "e"*64}
    observed["job"] = "local"
    for key in ("authority", "attempt_sha256", "measurement_mode"):
        del observed[key]
    # Canonical bytes of the original two-block seed decision on this input.
    assert canonical_sha256(benchmark.verdict(rule, 1, None, observed, review)) == "ded0e98f5423addf3116a49588218fe1bcc4bdef1f61de52e29225e0d4aa7a16"


@pytest.mark.parametrize("fault", [None, "failed", "foreign", "error", "exploratory", "argument", "missing_bytecode_flag", "missing_origin", "driver_only"])
def test_parity_reads_independently_selected_job_output(base, fault):
    import time

    from ergora.agents.tools import job_tool
    from ergora.autopilot.attempts import tool_nodes
    from ergora.autopilot.policy import benchmark
    from ergora.identity import canonical_sha256

    state, _, _ = base
    config = benchmark_config(base, rounds=2)
    rule, old, obs, review = _paired_case([[100, 103]] * 8)
    grant = rule["benchmark"]
    revision = state.project(config["project"])["revision"]
    repo = Path(state.project(config["project"])["repo"])
    verifier = repo / "verify.py"
    verifier.write_text("from pathlib import Path\nimport sys\nPath('receipt').write_text(sys.argv[1])\n")
    driver = hashlib.sha256(verifier.read_bytes()).hexdigest()
    executable = hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest()
    driver_arg = 2 if fault == "missing_bytecode_flag" else 3
    oracle = driver if fault == "driver_only" else canonical_sha256({
        "executable_sha256": executable, "driver_arg": driver_arg, "driver_sha256": driver})
    cases, op = "9"*64, "7"*32
    candidate = old["next_candidate"]
    receipt = {"passed": fault != "failed", "candidate": "0"*64 if fault == "foreign" else candidate,
               "oracle_sha256": oracle, "baseline": grant["baseline"], "workload": grant["workload"], "cases_sha256": cases,
               "tolerances": {"max_abs": .01}, "observed_errors": {"max_abs": .1 if fault == "error" else .001}}
    raw = json.dumps(receipt)
    digest = hashlib.sha256(raw.encode()).hexdigest()
    req = {"command": [sys.executable, "-I", "-B", str(verifier), raw], "driver_sha256": driver, "driver_arg": 3, "timeout_seconds": 10,
           "executable_sha256": executable, "isolation": "isolated_env", "trusted_host_command": True,
           "declared_outputs": [{"name": "parity", "rel_path": "receipt", "media_type": "application/json", "max_bytes": 2048}],
           "authority": "exploratory" if fault == "exploratory" else "official"}
    if fault == "argument":
        req.update(command=[sys.executable, "-c", "from pathlib import Path;import sys;Path('receipt').write_text(sys.argv[2])",
                            str(verifier), raw], driver_arg=3)
    elif fault == "missing_bytecode_flag":
        req.update(command=[sys.executable, "-I", str(verifier), raw], driver_arg=2)
    identity = {"project": config["project"], "project_revision": revision, "operation_id": op,
                "intent": job_tool.prepare("local", state, config["project"], revision, req)}
    if fault != "missing_origin":
        identity.update(run_id="6" * 32, round=1, instance="root/verifier")
    terminal = job_tool.run(state, identity, 10, lambda: False, deadline=time.monotonic() + 10)
    if fault == "missing_bytecode_flag":
        assert job_tool.result(state, terminal)["verifier_sha256"] is None
    grant.update(parity_oracle_sha256=oracle, parity_verifier={"outputs": {candidate: {"operation_id": op, "name": "parity", "sha256": digest}},
                 "cases_sha256": cases, "tolerances": {"max_abs": .01}})
    params = benchmark.data_argument(rule, old)
    obs["trial"].update(parameters=params, parity_receipt_sha256=digest)
    run = {"config": {"loop": rule}, "project": config["project"], "project_revision": revision}
    obs["parity_evidence"] = tool_nodes._parity_evidence(state, run, obs["operation_id"], params)
    result = benchmark.verdict(rule, 2, old, obs, review)
    assert result["reason"] == ("parity_failed" if fault else "improved")
    assert (result["current_best"] == old["current_best"]) == bool(fault)
    obs["trial"]["parity_receipt_sha256"] = "0"*64
    assert benchmark.verdict(rule, 2, old, obs, review)["reason"] == "parity_failed"


@pytest.mark.parametrize("rejection", [None, "window_mismatch", "quality_failed"])
def test_strict_benchmark_cold_recomputes_original_interval_and_output(base, monkeypatch, rejection):
    from ergora.autopilot import handoff
    from ergora.autopilot.policy import benchmark
    from ergora.storage.state import State

    state, _, _ = base
    config = benchmark_config(base, rounds=3 if rejection else 2)
    grant = config["loop"]["benchmark"]
    grant["min_relative_improvement"] = .01
    grant["request"].update(executable_sha256=hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest(),
                            isolation="isolated_env", trusted_host_command=True)
    driver = Path(grant["request"]["command"][1])
    driver.write_text("""import json, sys
from pathlib import Path
p = json.loads(sys.argv[-1])
pairs = [[x, x + (0 if p['candidate'] == p['baseline'] else 3)] for x in (98,99,100,101,102,101,100,99)]
Path('blocks.json').write_text(json.dumps(pairs))
rejection = REJECTION if p['candidate'] != p['baseline'] else None
print(json.dumps(dict(parameters=p, paired_samples=pairs, quality_passed=rejection != 'quality_failed', disposition='measured',
                      profiled=False, interleaved=True, block_ids=list(range(8)), window_sha256=('d' if rejection == 'window_mismatch' else 'c')*64)))
""".replace('REJECTION', repr(rejection)))
    grant["driver_sha256"] = hashlib.sha256(driver.read_bytes()).hexdigest()
    grant["request"]["declared_outputs"] = [{"name": "blocks", "rel_path": "blocks.json", "media_type": "application/json", "max_bytes": 1024}]
    benchmark_agents(monkeypatch, config, "measured")
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(allowed_tools=("job.local",)))
    if rejection:
        directory = state.root / "autopilot" / "runs" / run["run_id"]
        committed = benchmark.read_round(directory, run, 2)
        assert committed["decision"] == committed["reason"] == rejection and committed["next_candidate"] is None
        cold = State(state.root)
        for final in (run, engine.inspect_run(cold, run["run_id"]), engine.advance_run(cold, run["run_id"])):
            assert final["status"] == "failed" and final["round"] == 2
            assert final["stop_reason"] == final["loop_stop_reason"] == rejection
            assert final["current_best"] == benchmark.read_round(directory, run, 1)["current_best"]
        assert len(list((state.root / "graph-jobs").glob("*/submit-attempt.json"))) == 2
        return
    assert run["status"] == "awaiting_acceptance" and run["loop_stop_reason"] == "max_rounds"
    run = engine.decide_run(state, run["run_id"], "approve",
                            engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"]))
    assert run["status"] == "completed", run.get("stop_reason")
    directory = state.root / "autopilot" / "runs" / run["run_id"]
    original = benchmark.read_round(directory, run, 2)
    assert original["reason"] == "improved" and original["paired_bootstrap"]["ci_low"] == 24/807
    cold = State(state.root)
    assert engine.inspect_run(cold, run["run_id"])["current_best"] == original["current_best"]
    record = handoff.export_execution_handoff(cold, run["run_id"], kind="training-experiment")
    assert handoff.inspect_handoff(cold, run["run_id"], record["handoff_id"])["current_best"] == original["current_best"]
    assert len(list((state.root / "graph-jobs").glob("*/submit-attempt.json"))) == 2


def test_local_benchmark_request_bytes(monkeypatch):
    from types import SimpleNamespace

    from ergora.autopilot.policy import benchmark
    from ergora.identity import canonical_sha256

    monkeypatch.setattr(benchmark, "sys", SimpleNamespace(executable="/worker/python"))
    req = {"command": ["/worker/python", "/inputs/driver.py"], "timeout_seconds": 10}
    rule = {"benchmark": {"request": req, "capability": "job.local", "driver_sha256": "d"*64, "driver_arg": 1}}
    binding = {"capability": "job.local", "request": req, "intent": {**req, "working_directory": "/workspace", "provider": "local"}}
    bound = benchmark.effective_binding(binding, rule, {"mode": "trial"})
    assert bound["request"]["command"][:4] == ["/worker/python", "-I", "-B", "-c"]
    assert canonical_sha256(bound) == "6b94f44ebac93314f4196e9ae4c73e8973e208006c3f7dd442d52f9b11991755"


@pytest.mark.parametrize(("field", "value"), [
    ("min_relative_improvement", -0.01), ("min_relative_improvement", 1), ("min_relative_improvement", True),
    ("min_relative_improvement", float("nan")), ("min_relative_improvement", float("inf")),
    ("parity_oracle_sha256", "A"*64), ("parity_oracle_sha256", "0"*63),
])
def test_strict_grant_rejects_invalid_policy_before_sampling(base, field, value):
    from ergora.autopilot.policy import benchmark

    rule = benchmark_config(base, rounds=1)["loop"]
    rule["benchmark"][field] = value
    with pytest.raises(ValueError):
        benchmark.validate_grant(rule)


def test_strict_challenger_uses_the_new_incumbent_after_promotion():
    from ergora.autopilot.policy import benchmark

    rule, old, obs, review = _paired_case([[100, 103]] * 8)
    grant = rule["benchmark"]
    grant["comparison_ref"] = old["current_best"]["candidate"]
    promoted = benchmark.verdict(rule, 2, old, obs, review)
    assert promoted["reason"] == "improved"
    promoted["next_diagnostic"] = False
    assert benchmark.data_argument(rule, promoted)["comparison_ref"] == promoted["current_best"]["candidate"]
    obs["trial"]["quality_passed"] = False
    assert benchmark.verdict(rule, 2, old, obs, review)["reason"] == "quality_failed"
    obs["trial"].update(quality_passed=True, window_sha256="0"*64)
    changed = benchmark.verdict(rule, 2, old, obs, review)
    assert changed["current_best"] == old["current_best"] and changed["reason"] == "window_mismatch"


@pytest.mark.parametrize("cut", ["publication", "interrupted_write", "published", "accepted", "before_accept", "settlement"])
def test_interrupted_job_submission_preserves_original_status(base, monkeypatch, cut):
    state, _, directory = base
    doc = install_job_workflow(base, "local", agents=False)
    grant = {"schema_version": 1, "permissions": doc["permissions"], "limits": doc["limits"]}
    frozen = workflows.prepare_manifest(state.root, doc["id"], doc["version"], grant, directory / "manifest")
    graph_dir = directory / "output"
    request = {"command": [sys.executable, "-c", "print(1)"], "timeout_seconds": 10}
    stopped = False
    save = graph_execution._GraphRun.save
    submit = kernel.ThreadPoolExecutor.submit

    def stop_at_publication(graph):
        nonlocal stopped
        save(graph)
        if graph.receipt.get("tool_runs") and not stopped:
            stopped = True
            if cut == "interrupted_write":
                raise KeyboardInterrupt

    def lose_future(pool, *args):
        if cut == "accepted":
            submit(pool, *args).result(timeout=10)
        raise KeyboardInterrupt

    reserve = graph_execution._GraphRun.reserve_node

    def lose_reservation(graph, ready):
        reserve(graph, ready)
        raise KeyboardInterrupt

    def lose_settlement(graph, ticket, outcome):
        assert outcome.result()["status"] == "succeeded"
        raise KeyboardInterrupt

    if cut == "published":
        monkeypatch.setattr(graph_execution._GraphRun, "reserve_node", lose_reservation)
    elif cut == "settlement":
        monkeypatch.setattr(graph_execution._GraphRun, "settle_node", lose_settlement)
    elif cut in {"publication", "interrupted_write"}:
        monkeypatch.setattr(graph_execution._GraphRun, "save", stop_at_publication)
    else:
        monkeypatch.setattr(kernel.ThreadPoolExecutor, "submit", lose_future)
    run = graphs.run_graph(state, "demo", directory / "manifest", frozen["digest"], {"request": request},
                           graph_dir, 65536, 30, allowed_tools=("job.local",), stop_requested=lambda: stopped)
    assert run["status"] == "cancelled"
    attempt, = graph_inspection.inspect_graph(state, "demo", graph_dir, frozen["digest"])["tool_runs"]
    sent = list((state.root / "graph-jobs").glob("*/submit-attempt.json"))
    if cut not in {"accepted", "settlement"}:
        assert attempt["status"] == "not_dispatched" and sent == []
    else:
        assert attempt["status"] == attempt["native_status"] == "succeeded"
        assert [path.parent.name for path in sent] == [attempt["operation_id"]]


@pytest.mark.parametrize("dependent", [False, True])
def test_after_gate_holds_dependencies_and_scope_until_release(dependent):
    nodes = [{"kind": "workflow", "path": "root", "inputs": {}, "outputs": {}, "limits": {"concurrency": 1}},
             {"kind": "agent", "path": "root/a", "parent": "root", "inputs": {}}]
    if dependent:
        nodes.append({"kind": "agent", "path": "root/b", "parent": "root", "inputs": {}, "depends_on": ["root/a"]})
    plan, frame = kernel.RoundPlan(nodes), kernel.RoundFrame({}, 1)
    sent = []

    def settle(ticket, outcome):
        return kernel.NodeEffects({ticket.path: {"result": outcome.result()}}, waiting=[ticket.path] if ticket.path == "root/a" else [])

    def advance():
        return kernel.run_round(plan, frame, reserve=lambda ready: kernel.Reservation([kernel.Ticket(ready[0][0]["path"], None)]),
                                dispatch=lambda ticket, stop: sent.append(ticket.path), settle=settle, control=kernel.RoundControl)

    assert advance() == kernel.RoundExit("paused", path="root/a")
    assert sent == ["root/a"] and "root" not in frame.completed
    frame.waiting.remove("root/a")
    assert advance().status == "complete"
    assert sent == (["root/a", "root/b"] if dependent else ["root/a"])



def test_stop_between_reserved_tickets_fences_and_drains_the_first():
    from threading import Event

    started = Event()
    nodes = [{"path": "a"}, {"path": "b"}]
    settled = {}

    def dispatch(ticket, stopped):
        started.set()
        return frame.fence.wait(5) and stopped()

    def control():
        if frame.active:
            assert started.wait(5)
            return kernel.RoundControl("stopped")
        return kernel.RoundControl()

    def settle(ticket, outcome):
        settled[ticket.path] = outcome.sent
        if outcome.sent:
            assert outcome.result()
        return kernel.NodeEffects(control=kernel.RoundControl("failed", "cancelled", ticket.path))

    frame = kernel.RoundFrame({}, 2)
    result = kernel.run_round(kernel.RoundPlan(nodes), frame, control=control, dispatch=dispatch, settle=settle,
        reserve=lambda ready: kernel.Reservation([kernel.Ticket(n["path"], None) for n, _ in ready]))
    assert result.status == "stopped" and settled == {"a": True, "b": False}
    assert not frame.active


def test_invalid_prerequisites_cannot_release_a_consumer_or_keep_a_stale_result():
    nodes = [{"path": "a"}, {"path": "b", "depends_on": ["a"]}]
    with pytest.raises(ValueError, match="completed dependents"):
        kernel.RoundFrame.resume(kernel.RoundPlan(nodes), {"a": {"status": "failed"}, "b": {"status": "completed"}}, 1)
    with pytest.raises(ValueError, match="Unknown graph dependency"):
        kernel.RoundPlan(nodes[1:])
    with pytest.raises(ValueError, match="cycle"):
        kernel.RoundPlan([{"path": "a", "depends_on": ["b"]}, nodes[1]])


def test_nested_join_exports_only_its_declared_evidence():
    from ergora.definitions.graph_contracts import flatten_composition_leaves

    plan = kernel.RoundPlan([
        {"path": "seed", "kind": "agent", "permissions": READ, "ref": {}},
        {"path": "study", "kind": "workflow", "depends_on": ["seed"], "limits": {"concurrency": 1}},
        {"path": "study/sample", "parent": "study", "kind": "tool", "permissions": READ, "capability": "job.local"},
        {"path": "study/join", "parent": "study", "kind": "join", "depends_on": ["study/sample"]},
        {"path": "audit", "kind": "agent", "depends_on": ["study"], "permissions": READ, "ref": {}},
    ])
    assert plan.leaf_dependencies() == {"seed": [], "study/sample": ["seed"], "audit": ["study/sample"]}
    leaves = flatten_composition_leaves({"instances": plan.instances})
    assert {item["path"]: item["depends_on"] for item in leaves} == plan.leaf_dependencies()


def test_four_leaf_benchmark_binds_transitive_receipts_and_only_selected_contracts(base, monkeypatch):
    from fixtures.workflow_support import grant, leaf

    from ergora.autopilot.attempts import _agent_receipts, _routing, tool_nodes
    from ergora.autopilot.coordination import _scheduler
    from ergora.autopilot.exports import _handoff_payloads
    from ergora.autopilot.inputs import _admission
    from ergora.autopilot.policy import benchmark
    from ergora.autopilot.prompts import _capacity, _task_context, _tasks
    from ergora.definitions import graph_contracts

    state, extra, _ = base
    planner, _, reviewer = trial_control_agents(state)
    roles = {"job": "root/measure", "planner": "root/design", "reviewer": "root/judge"}
    document = definition("paired", [
        {"id": "measure", "operation": "tool", "capability": "job.local",
         "depends_on": [], "inputs": {"request": {"input": "request"}}},
        {**leaf("design", planner), "role": "experiment-planner", "depends_on": ["measure"]},
        {**leaf("aux", extra), "depends_on": ["design"]},
        {**leaf("judge", reviewer), "depends_on": ["aux"]},
    ])
    document["inputs"].append("request")
    document["permissions"]["shell"] = True
    document["benchmark_roles"] = roles
    imported(base, document)
    compiled = workflows.preview(state.root, "paired", "1.0.0", {**grant(), "permissions": document["permissions"]})
    leaves = _scheduler.extract_leaves(compiled)
    job, plan, aux, review = leaves
    candidate = "c" * 64
    rule = {"benchmark": {"capability": "job.local", "candidates": [candidate]}, "feedback_node": roles["reviewer"],
            "metric": "rate", "target": 10, "comparison": "at_least"}
    with pytest.raises(ValueError, match="Benchmark"):
        benchmark.slots(leaves, rule)
    run = engine._admission_stub_run({"loop": rule}, leaves, admission={})
    run["workflow"] = compiled["root"]
    engine._admit_topology(run, compiled, {})
    assert benchmark.run_slots(run) == (job, plan, review)
    assert run["admission"]["benchmark_roles"] == roles
    assert _handoff_payloads._bound_stages(run)[plan["path"]] == "planning"
    inferred = engine._admission_stub_run({"loop": rule}, [job, plan, {**review, "depends_on": [plan["path"]]}], admission={})
    engine._admit_topology(inferred, {"root": compiled["root"]}, {})
    assert inferred["admission"]["benchmark_roles"] == roles
    for invalid in ({**roles, "job": plan["path"]}, {**roles, "planner": aux["path"]}):
        with pytest.raises(ValueError):
            graph_contracts.verify_compiled_roles({**compiled, "benchmark_roles": invalid})
    with pytest.raises(ValueError, match="benchmark_roles"):
        _admission.verify_manifest_roles(compiled, {**run, "workflow": compiled["root"], "admission": {}}, leaves)
    with pytest.raises(ValueError, match="Benchmark"):
        graph_contracts.admit_workflow_topology(leaves, rule={**rule, "feedback_node": aux["path"]}, bindings=compiled)
    run.update(round=1, round_history=[], node_states={item["path"]: {"status": "completed"} for item in leaves})
    monkeypatch.setattr(_task_context, "_opening_task", lambda *a, **kw: _routing.LeafTask(b"opening", 7))
    assert aux["role"] == "reviewer"
    assert _tasks.build_leaf_task(run, aux).content == b"opening"
    for decision in (plan, review):
        assert _tasks.build_leaf_task(run, decision).content.rstrip().endswith(benchmark.trial_response_contract(decision["role"]))
        pressured = {**run, "feedback_notes": [
            {"source": "user", "round": 1, "note": "Retain deterministic reductions"},
            {"source": "loop-feedback", "round": 1, "note": "old metric " * 5000},
            {"source": "loop-feedback", "round": 1, "severity": "P0", "note": "Unresolved parity mismatch"},
            {"source": "operator", "round": 1, "note": "Preserve batch size"},
        ]}
        text = _tasks.build_leaf_task(pressured, decision).content
        assert b"Retain deterministic reductions" in text and b"Preserve batch size" in text
        assert b"Unresolved parity mismatch" in text and b"old metric" not in text
    assert _task_context._benchmark_diagnostic_context(run, job["path"], {}) == {}
    observed = {"trial": {"parameters": {"mode": "diagnostic"}}, "receipt": "d" * 64}

    def receipt(response, number):
        data = {"artifacts": {"response": json.dumps(response)}}
        return _agent_receipts.VerifiedLeafReceipt({}, data, {}, b"", number)

    receipts = {job["path"]: receipt(observed, 1), plan["path"]: receipt({"candidate": candidate}, 1)}
    result = _task_context._benchmark_diagnostic_context(run, review["path"], receipts)
    assert result["diagnostic_stdout_sha256"] == observed["receipt"]
    assert benchmark.upstream_paths(run, review) == [aux["path"], job["path"], plan["path"]]
    run["config"]["budget"] = {"max_prompt_bytes": 100_000}
    budget = _capacity.compute_leaf_prompt_budget(run, compiled, review)
    assert budget["upstream_count"] == 3
    assert budget["estimated_per_upstream_headroom_bytes"] == budget["base_headroom_bytes"] // 3
    packet = {
        "evidence_files": [{"name": "diff.patch", "text": "patch"}],
        "review_packet": {"diff_name": "diff.patch", "diff_bytes": 5, "diff_sha256": hashlib.sha256(b"patch").hexdigest(),
                          "packet_sha256": "a" * 64},
    }
    routing = {"node_overrides": {review["path"]: {"mode": "task-mcp"}}}
    boundary = budget["base_compiled_bytes"] + 3 * _capacity._DEPENDENCY_RESERVE
    for limit, route in ((boundary, "inline"), (boundary - 1, "paged")):
        config = {**run["config"], "mode": "text-only", "routing": routing, "budget": {"max_prompt_bytes": limit}}
        probe = {**run, "initial_context": packet, "config": config, "admission": dict(run["admission"])}
        _capacity.freeze_packet_diff_delivery_plan(probe, compiled)
        assert probe["admission"]["packet_diff_delivery"][review["path"]]["route"] == route
    run["round"] = 2
    receipts[plan["path"]] = receipt({"candidate": candidate}, 2)
    with pytest.raises(_routing.LeafAdmissionRejectionError, match="current round"):
        _task_context._benchmark_diagnostic_context(run, review["path"], receipts)
    run["round"] = 1
    side = {**job, "path": "root/extra"}
    run["leaves"] = [job, plan, side, {**review, "depends_on": [plan["path"]]}]
    run["admission"]["tool_bindings"] = {side["path"]: {"capability": "job.local"}}
    run.update(project="demo", project_revision=1, run_id="test", manifest_digest="manifest")
    assert "parameters" not in tool_nodes.request(state, run, side, "other")


def _transitive_measurement_config(base):
    from fixtures.workflow_support import leaf

    from ergora.configuration.catalog import DEFAULT_BINDINGS
    from ergora.storage.state import now

    state, _, directory = base
    repo = directory / "project"
    repo.mkdir()
    project = {"id": "paired", "repo": str(repo), "schema_version": 1, "revision": 1,
               "created": now(), "bindings": DEFAULT_BINDINGS}
    with state.transaction() as db:
        db.execute("INSERT INTO projects VALUES (?, ?)", ("paired", json.dumps(project)))
    planner, _, reviewer = trial_control_agents(state)
    document = definition("transitive", [
        tool_node("local", []),
        {**leaf("design", planner), "role": "experiment-planner", "depends_on": ["measure"]},
        {**leaf("judge", reviewer), "depends_on": ["design"]},
    ])
    document["inputs"].append("request")
    document["permissions"]["shell"] = True
    imported(base, document)
    driver = repo / "measure.py"
    driver.write_text("""import json, sys
params = json.loads(sys.argv[-1])
score = 119 if params['candidate'].startswith('0') else 201
print(json.dumps(dict(parameters=params, disposition='measured', quality_passed=True,
                      paired_samples=[[100, score], [100, score]], window_sha256='c'*64)))
""")
    candidates = [str(i) * 64 for i in range(3)]
    grant = {"capability": "job.local", "request": {"command": [sys.executable, str(driver)], "timeout_seconds": 60},
             "driver_sha256": hashlib.sha256(driver.read_bytes()).hexdigest(), "driver_arg": 1,
             "candidates": candidates, "seed": candidates[0], "baseline": candidates[0], "workload": "a" * 64,
             "oracle": "b" * 64, "unit": "samples/window", "constraints": {"devices": "one"}}
    return {"project": "paired", "workflow": "transitive", "mode": "text-only", "goal": "Compare candidates",
            "routing": {"backend": "codex", "model": "gpt-6.2-sol", "effort": "max",
                        "allow_provider_switch": True, "backend_reason": "Offline measurement"},
            "budget": {"max_rounds": 2, "wall_seconds": 900, "max_prompt_bytes": 65536},
            "loop": {"benchmark": grant, "metric": "rate", "comparison": "at_least",
                     "target": 200, "feedback_node": "root/judge"}}


def test_transitive_measurements_bind_original_job_and_planner(base, monkeypatch):
    from ergora.autopilot.attempts import _receipts, _routing
    from ergora.autopilot.prompts import _upstream

    state, _, _ = base
    config = _transitive_measurement_config(base)
    benchmark_agents(monkeypatch, config, "measured")
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(allowed_tools=("job.local",)))
    assert run["status"] == "awaiting_acceptance", run["stop_reason"]
    job, planner, reviewer = run["leaves"]
    ctx = engine._prepare_advance_context(state, run["run_id"])
    hashes = set()
    for snapshot, score in zip([run["round_history"][0], run], [119, 201], strict=True):
        current = {**run, **snapshot}
        original = _receipts.verify_leaf(state, current, reviewer)
        measured = _receipts.verify_leaf(state, current, job)
        design = _receipts.verify_leaf(state, current, planner)
        for producer in (measured, design):
            assert producer.receipt["result_sha256"].encode() in original.task
            assert producer.document["artifacts"]["response"].encode() in original.task
        assert json.loads(measured.document["artifacts"]["response"])["trial"]["paired_samples"][0][1] == score
        hashes.add(hashlib.sha256(original.task).hexdigest())
    assert len(hashes) == 2
    nodes = run["node_states"]
    stale = {**nodes, job["path"]: run["round_history"][0]["node_states"][job["path"]]}
    with pytest.raises(_routing.LeafAdmissionRejectionError, match="current round"):
        _upstream.format_upstream_evidence(ctx, {**run, "node_states": stale}, reviewer)
    nodes[job["path"]]["output_sha256"] = "0" * 64
    with pytest.raises(_routing.LeafAdmissionRejectionError, match="cannot verify upstream evidence"):
        _upstream.format_upstream_evidence(ctx, run, reviewer)
