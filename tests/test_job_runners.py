"""Process ownership and Kubernetes API contracts for the job runners."""

import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from fixtures import autopilot_support as persistence
from fixtures.gpu_support import _setup, fake_pool

from ergora.runtime.jobs import JobHandle, JobRunner, JobSpec, get_job_runner, local_worker
from ergora.runtime.jobs.k8s import KubernetesJobRunner, render_manifest
from ergora.runtime.jobs.local import GpuLease, LocalJobRunner
from ergora.runtime.process import process_identity


def test_public_job_contract_import_is_provider_independent():
    script = """
import sys
import ergora.runtime.jobs as jobs

expected = {"JobSpec", "JobHandle", "JobObservation", "JobArtifacts", "JobState", "JobRunner", "get_job_runner"}
assert set(jobs.__all__) == expected
assert all(hasattr(jobs, name) for name in expected)
assert not {"ergora.runtime.jobs.local", "ergora.runtime.jobs.k8s", "ergora.runtime.gpu.gpu_guard"} & sys.modules.keys()
"""
    subprocess.run([sys.executable, "-c", script], check=True)


def terminal(runner: JobRunner, handle: JobHandle):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        observation = runner.observe(handle)
        if observation.state not in ("running", "pending", "cancelling"):
            return observation
        time.sleep(0.02)
    pytest.fail("Local owner did not publish a terminal observation")


@pytest.mark.parametrize("exit_code", [0, 3])
def test_local_exit_and_complete_output(tmp_path, exit_code):
    command = "import os,sys;print(os.getcwd());print('diagnostic',file=sys.stderr);sys.exit(" + str(exit_code) + ")"
    spec = JobSpec("Run.A", "task", (sys.executable, "-c", command), 10, working_directory=str(tmp_path))
    runner = get_job_runner("local", directory=tmp_path)
    handle = runner.submit(spec)
    with pytest.raises(FileExistsError):
        runner.submit(spec)
    with pytest.raises(ValueError, match="original"):
        runner.cancel(replace(handle, uid="different"))
    reader = get_job_runner("local", directory=tmp_path)
    observation = terminal(reader, handle)
    assert (observation.state, observation.returncode) == ("failed" if exit_code else "succeeded", exit_code)
    files = dict(reader.fetch_artifacts(handle).files)
    assert files["stdout.txt"].splitlines() == [os.fsencode(tmp_path)]
    assert files["stderr.txt"].splitlines() == [b"diagnostic"]
    assert reader.cancel(handle) == observation


@pytest.mark.skipif(sys.platform != "linux", reason="Worker identity uses Linux process start ticks")
def test_detached_owner_survives_immediate_submitter_exit(tmp_path):
    script = r"""
import json, os, subprocess, sys
from pathlib import Path
from ergora.runtime.jobs import JobSpec
from ergora.runtime.jobs.local import LocalJobRunner

directory = Path(sys.argv[1])
runner = LocalJobRunner(directory)
popen = subprocess.Popen

def spawn(*args, **kwargs):
    worker = popen(*args, **kwargs)
    write = worker.stdin.write

    def check_before_send(request):
        root = Path(json.loads(request)["directory"])
        assert runner.lookup("key") is not None
        assert json.loads((root / "owner.json").read_bytes())["pid"] == worker.pid
        return write(request)

    worker.stdin.write = check_before_send
    print(os.getpid(), worker.pid, flush=True)
    return worker

subprocess.Popen = spawn
command = "import time, pathlib\nwhile not pathlib.Path('release').exists(): time.sleep(.01)"
runner.submit(JobSpec("run", "task", (sys.executable, "-c", command), 10,
                      working_directory=str(directory), operation_key="key"))
os._exit(0)
"""
    runner = get_job_runner("local", directory=tmp_path)
    try:
        child = subprocess.run([sys.executable, "-c", script, str(tmp_path)], stdout=subprocess.PIPE, check=True, timeout=10)
        submitter, worker = map(int, child.stdout.split())
        handle = runner.lookup("key")
        assert handle is not None
        assert runner.observe(handle).state in ("running", "succeeded")
        owner = json.loads(next(tmp_path.glob("ergora-*/owner.json")).read_bytes())
        assert owner == process_identity.identity(worker) and worker != submitter
    finally:
        (tmp_path / "release").touch()
    assert terminal(runner, handle).state == "succeeded"


def test_local_preserves_published_result_when_supervisor_exits_abnormally(tmp_path, monkeypatch):
    run = subprocess.run
    owners = []

    def lose_supervisor_exit(*args, **kwargs):
        owners.append(threading.current_thread())
        completed = run(*args, **kwargs)
        assert completed.returncode == 0
        return subprocess.CompletedProcess(completed.args, 1, completed.stdout, "lost final acknowledgement")

    monkeypatch.setattr(subprocess, "run", lose_supervisor_exit)
    runner = get_job_runner("local", directory=tmp_path)
    handle = runner.submit(JobSpec("run", "published", (sys.executable, "-c", "print('done')"), 10))
    terminal(runner, handle)
    owners[0].join(timeout=10)
    assert not owners[0].is_alive()
    assert runner.observe(handle).state == "succeeded"
    assert dict(runner.fetch_artifacts(handle).files)["stdout.txt"].splitlines() == [b"done"]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux detached descendant and wait receipt")
@pytest.mark.parametrize("stop", ["cancel", "deadline", "signal"])
def test_local_stops_and_reaps_detached_descendant(tmp_path, stop):
    child = "import time;time.sleep(60)"
    command = (
        "import os,pathlib,subprocess,sys,time;"
        f"p=subprocess.Popen([sys.executable,'-c',{child!r}],start_new_session=True);"
        "pathlib.Path('starting').write_text(f'{p.pid} {os.getppid()}');"
        "os.replace('starting','spawned');time.sleep(60)"
    )
    runner = get_job_runner("local", directory=tmp_path)
    handle = runner.submit(
        JobSpec(
            "run",
            "owned",
            (sys.executable, "-c", command),
            2 if stop == "deadline" else 20,
            working_directory=str(tmp_path),
        )
    )
    deadline = time.monotonic() + 5
    saved = tmp_path / "spawned"
    while not saved.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    pid, owner = map(int, saved.read_text().split())
    if stop == "signal":
        os.kill(owner, signal.SIGTERM)
    if stop == "cancel":
        runner.cancel(handle)
    observation = terminal(runner, handle)
    assert observation.state == ("timed_out" if stop == "deadline" else "cancelled")
    cleanup = json.loads(dict(runner.fetch_artifacts(handle).files)["process-cleanup.json"])
    assert cleanup["remaining_children"] == [] and cleanup["model_waited"]
    assert any(item["wait_pid"] == pid for item in cleanup["descendants"])
    assert not Path(f"/proc/{pid}").exists()


def test_runner_selection_rejects_unknown_and_unbound_options(tmp_path):
    with pytest.raises(ValueError, match="Unknown job runner"):
        get_job_runner("batch")
    runner = get_job_runner("local", directory=tmp_path)
    spec = JobSpec("run", "job", ("echo",), 10)
    for unsupported in (
        replace(spec, image="example/worker"),
        replace(spec, backoff_limit=1),
        replace(spec, gpu_count=1),
    ):
        with pytest.raises(ValueError):
            runner.submit(unsupported)
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(sys.platform != "linux", reason="GPU leases require the Linux guard")
@pytest.mark.parametrize("revoked", [False, True])
def test_local_gpu_lease_rejects_another_command_and_releases_original_devices(tmp_path, revoked, monkeypatch):
    with fake_pool(tmp_path / "pool", count=2) as (pool, config, _):
        devices = tuple(reversed(config["device_uuids"]))
        code = "import os;print(os.environ['CUDA_VISIBLE_DEVICES'])"
        setup, raw = _setup(tmp_path / "task", config, list(devices), code)
        value = cast(dict[str, Any], raw)
        origin = {**value["origin"], "owner_identity": process_identity.identity(os.getpid())}
        command = tuple(value["command"]["argv"])
        seen = []

        def authorize(current):
            assert current == origin
            seen.append(current["operation_id"])

        lease = GpuLease(
            run_id="run",
            command=command,
            working_directory=setup.parent,
            environment=value["command"]["env"],
            pool=pool,
            device_uuids=devices,
            origin=origin,
            source_refs=value["source_refs"],
            config_ref=value["config_ref"],
            guard_source_refs=value["guard_source_refs"],
            authorize=authorize,
            stop_requested=lambda: revoked,
        )
        runner = get_job_runner("local", directory=tmp_path / "jobs", gpu_lease=lambda spec: lease)
        spec = JobSpec("run", origin["operation_id"], command, 10, working_directory=str(setup.parent), gpu_count=2)
        with pytest.raises(ValueError, match="authorized"):
            runner.submit(replace(spec, command=("other",)))
        assert pool.inspect()["requests"] == []
        start = threading.Thread.start

        def check_before_start(thread):
            if thread.name == "ergora-local-job":
                reader = get_job_runner("local", directory=tmp_path / "jobs")
                pending = reader.lookup("gpu-key")
                assert pending is not None and reader.observe(pending).state == "pending"
            start(thread)

        monkeypatch.setattr(threading.Thread, "start", check_before_start)
        handle = runner.submit(replace(spec, operation_key="gpu-key"))
        observation = terminal(runner, handle)
        files = dict(runner.fetch_artifacts(handle).files)
        if revoked:
            assert observation.state == "cancelled" and pool.inspect()["requests"] == []
            assert set(files) == {"result.json"}
            return
        assert observation.state == "succeeded", observation.reason
        assert files["stdout.txt"].decode().splitlines() == [",".join(devices)]
        request = json.loads(files["gpu-request.json"])
        release = json.loads(files["gpu-guard.json"])["resource"]
        assert seen and request["lease_id"] == release["lease_id"]
        assert release["status"] == pool.inspect()["requests"][0]["state"] == "released"


SPEC = JobSpec(
    "Run.Original",
    "train_1",
    ("python", "train.py", "$(HOME)"),
    90,
    image="registry.example:5000/ml/trainer:v1",
    gpu_count=2,
    backoff_limit=1,
)


def test_kubernetes_manifest_is_deterministic_and_binds_both_identities():
    manifest = render_manifest(SPEC, "work")
    assert manifest == render_manifest(SPEC, "work")
    assert manifest["apiVersion"] == "batch/v1" and manifest["kind"] == "Job"
    labels = {"ergora.io/run-id": SPEC.run_id, "ergora.io/job-id": SPEC.job_id}
    assert manifest["metadata"]["labels"] == manifest["spec"]["template"]["metadata"]["labels"] == labels
    assert manifest["metadata"]["name"] != render_manifest(replace(SPEC, run_id="Other"))["metadata"]["name"]
    assert (manifest["spec"]["activeDeadlineSeconds"], manifest["spec"]["backoffLimit"]) == (90, 1)
    pod = manifest["spec"]["template"]["spec"]
    assert pod["restartPolicy"] == "Never"
    container = pod["containers"][0]
    assert container["command"] == ["python", "train.py", "$$(HOME)"]
    assert container["resources"] == {"requests": {"nvidia.com/gpu": "2"}, "limits": {"nvidia.com/gpu": "2"}}


@pytest.mark.parametrize(
    "changes",
    [
        {"timeout_seconds": 0},
        {"timeout_seconds": True},
        {"timeout_seconds": 2**32},
        {"backoff_limit": 7},
        {"backoff_limit": -1},
        {"gpu_count": False},
        {"gpu_count": -1},
        {"gpu_count": 1.5},
        {"job_id": "invalid/id"},
        {"run_id": "a" * 64},
        {"run_id": "-edge"},
        {"image": None},
        {"image": "-invalid"},
        {"image": "name; other"},
        {"working_directory": "relative"},
        {"command": ("",)},
    ],
)
def test_kubernetes_rejects_invalid_submissions_before_kubectl(changes):
    runner = KubernetesJobRunner(kubectl="unavailable-kubectl")
    with pytest.raises(ValueError):
        runner.submit(replace(SPEC, **changes))


class Kubectl:
    """Model one API server with separately identifiable Job and Pod objects."""

    def __init__(self):
        self.job: dict[str, Any] | None = None
        self.controller_label = "batch.kubernetes.io/controller-uid"
        self.deleted = False
        self.fail_delete = False
        self.pod_uid = "pod-uid"
        self.foreign = False
        self.calls: list[list[str]] = []
        self.pods_linger = False
        self.log = b"source output\n"
        self.pod: dict[str, Any] = {}

    def run(self, argv, *, input, stdout, stderr, timeout):
        assert argv[:2] == ["stub-kubectl", "--request-timeout=10s"] and timeout > 0
        args = argv[2:]
        self.calls.append(args)
        result = b""
        code = 0
        if args == ["config", "current-context"]:
            result = b"cluster-a\n"
        else:
            assert args[:4] == ["--context", "cluster-a", "--namespace", "work"]
            action = args[4:]
            if action == ["create", "-f", "-", "-o", "json"]:
                assert self.job is None
                self.job = json.loads(input)
                assert self.job is not None
                self.job["metadata"]["uid"] = "original-uid"
                self.job["spec"]["selector"] = {"matchLabels": {self.controller_label: "original-uid"}}
                spec = deepcopy(self.job["spec"]["template"]["spec"])
                self.pod = {"spec": spec, "status": {"phase": "Succeeded", "containerStatuses": [
                    {"name": "job", "imageID": "docker-pullable://" + spec["containers"][0]["image"],
                     "state": {"terminated": {"exitCode": 0}}}]}}
                result = json.dumps(self.job).encode()
            elif action[:2] == ["get", "jobs"]:
                assert self.job and action[2] == "-l"
                label = self.job["metadata"]["labels"]["ergora.operation_key"]
                matches = [self.job] if action[3] == "ergora.operation_key=" + label else []
                result = json.dumps({"items": matches}).encode()
            elif action[:2] == ["get", "job"]:
                assert "--ignore-not-found" in action
                if self.job is not None:
                    assert action[2] == self.job["metadata"]["name"]
                    result = json.dumps(self.job).encode()
                    if self.deleted:
                        self.job = None
            elif action[:2] == ["delete", "--raw"]:
                assert self.job
                assert action[2:] == ["/apis/batch/v1/namespaces/work/jobs/" + self.job["metadata"]["name"], "-f", "-"]
                assert json.loads(input) == {
                    "apiVersion": "v1",
                    "kind": "DeleteOptions",
                    "propagationPolicy": "Background",
                    "preconditions": {"uid": self.job["metadata"]["uid"]},
                }
                if self.fail_delete:
                    stderr.write(b"UID precondition failed")
                    code = 1
                else:
                    self.job["metadata"]["deletionTimestamp"] = "2025-01-01T00:00:00Z"
                    self.deleted = True
            elif action[:2] == ["get", "pods"]:
                assert action[2:] == ["-l", self.controller_label + "=original-uid", "-o", "json"]
                items = [
                    {
                        **self.pod,
                        "metadata": {
                            "name": "original-1",
                            "namespace": "work",
                            "uid": "pod-uid",
                            "ownerReferences": [
                                {
                                    "kind": "Job",
                                    "controller": True,
                                    "uid": "foreign" if self.foreign else "original-uid",
                                }
                            ],
                        }
                    }
                ]
                result = json.dumps({"items": items if self.job is not None or self.pods_linger else []}).encode()
            elif action[:2] == ["logs", "pod/original-1"]:
                assert action[2:4] == ["-c", "job"] and action[-1].startswith("--limit-bytes=")
                result = self.log
            else:
                assert action == ["get", "pod", "original-1", "-o", "json"]
                result = json.dumps({"metadata": {"uid": self.pod_uid}}).encode()
        stdout.write(result)
        return subprocess.CompletedProcess(argv, code)


@pytest.fixture
def cluster(monkeypatch):
    server = Kubectl()
    monkeypatch.setattr(subprocess, "run", server.run)
    runner = get_job_runner("k8s", kubectl="stub-kubectl", namespace="work")
    return runner, server, runner.submit(SPEC)


@pytest.mark.parametrize(
    ("status", "state"),
    [
        ({}, "pending"),
        ({"active": 1}, "running"),
        ({"failed": 1}, "pending"),
        ({"active": 1, "conditions": [{"type": "Complete", "status": "False"}]}, "running"),
        ({"conditions": [{"type": "Complete", "status": "True"}]}, "succeeded"),
        ({"conditions": [{"type": "Failed", "status": "True", "reason": "BackoffLimitExceeded"}]}, "failed"),
        ({"conditions": [{"type": "Failed", "status": "True", "reason": "DeadlineExceeded"}]}, "timed_out"),
        ({"conditions": [{"type": k, "status": "True"} for k in ("Complete", "Failed")]}, "unknown"),
    ],
)
def test_kubernetes_observations_require_terminal_conditions(cluster, status, state):
    runner, server, handle = cluster
    server.job["status"] = status
    observation = runner.observe(handle)
    assert observation.state == state and observation.returncode is None


def test_kubernetes_logs_and_cancellation_wait_for_original_deletion(cluster):
    runner, server, handle = cluster
    files = dict(runner.fetch_artifacts(handle).files)
    assert files["logs/original-1.txt"] == server.log
    assert json.loads(files["job.json"])["metadata"]["uid"] == handle.uid
    assert json.loads(files["pods.json"])["items"][0]["metadata"]["uid"] == "pod-uid"
    assert runner.cancel(handle).state == runner.observe(handle).state == "cancelled"
    assert server.job is None


def test_kubernetes_background_deletion_leaves_original_pods_draining(cluster):
    runner, server, handle = cluster
    server.pods_linger = True
    assert runner.cancel(handle).state == "cancelling"
    assert server.job is None and runner.observe(handle).state == "cancelling"
    server.pods_linger = False
    assert runner.observe(handle).state == "cancelled"


def test_kubernetes_cannot_cancel_replacement_or_treat_missing_as_success(cluster):
    runner, server, handle = cluster
    server.fail_delete = True
    with pytest.raises(RuntimeError, match="precondition"):
        runner.cancel(handle)
    assert runner.observe(handle).state == "pending"
    server.job["metadata"]["uid"] = "replacement"
    for operation in (runner.cancel, runner.observe, runner.fetch_artifacts):
        with pytest.raises(ValueError, match="UID changed"):
            operation(handle)
    server.job = None
    assert runner.cancel(handle).state == "missing"


def test_kubernetes_uses_original_controller_selector_for_pod_discovery(monkeypatch):
    server = Kubectl()
    server.controller_label = "controller-uid"
    monkeypatch.setattr(subprocess, "run", server.run)
    runner = KubernetesJobRunner(kubectl="stub-kubectl", namespace="work")
    handle = runner.submit(SPEC)
    assert handle.controller_label == "controller-uid"
    assert dict(runner.fetch_artifacts(handle).files)["logs/original-1.txt"] == server.log


def test_kubernetes_rejects_foreign_or_replaced_pod_logs(cluster):
    runner, server, handle = cluster
    server.foreign = True
    with pytest.raises(ValueError, match="original Kubernetes Job"):
        runner.fetch_artifacts(handle)
    assert all("logs" not in call for call in server.calls)
    server.foreign = False
    server.pod_uid = "replaced"
    with pytest.raises(ValueError, match="Pod UID changed"):
        runner.fetch_artifacts(handle)


def test_missing_kubectl_fails_visibly(tmp_path):
    with pytest.raises(FileNotFoundError):
        KubernetesJobRunner(kubectl=str(tmp_path / "absent")).submit(SPEC)
    with pytest.raises(ValueError, match="namespace"):
        KubernetesJobRunner(namespace="../other")


@pytest.mark.skipif(sys.platform != "linux", reason="Linux GPU lease coordination")
def test_graph_gpu_probe_queue_stop_release_and_cold_reconciliation(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from uuid import uuid4

    from ergora.agents.tools import job_tool
    from ergora.autopilot.attempts import tool_nodes
    from ergora.autopilot.policy import benchmark
    from ergora.autopilot.state import _store
    from ergora.runtime.gpu import gpu_pool

    repo = tmp_path / "repo"
    repo.mkdir()
    from ergora.storage.state import State
    state = State(tmp_path)
    with state.transaction() as db:
        db.execute("INSERT INTO projects VALUES (?,?)", ("sample", json.dumps({"revision": 2, "repo": str(repo)})))
    with fake_pool(tmp_path / "pool", count=1) as (pool, config, _):
        selection = {"configuration": config, "session_id": pool.session["session_id"], "runtime_sha256": gpu_pool.runtime_source_sha256(),
                     "ordered_device_uuids": config["device_uuids"]}
        parent = uuid4().hex
        run_id = uuid4().hex
        directory = _store.run_dir(cast(Any, state), run_id, create=True)
        probe = {"command": [sys.executable], "timeout_seconds": 30, "gpu_count": 1,
                 "authority": "exploratory", "isolation": "isolated_env", "trusted_host_command": True,
                 "gpu_pool_selection": selection,
                 "executable_sha256": hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest(),
                 "declared_outputs": [{"name": "trace", "rel_path": "trace", "media_type": "text/plain", "max_bytes": 128},
                                      {"name": "idx", "rel_path": "idx", "media_type": "text/plain", "max_bytes": 8}],
                 "derived_index": {"source": "trace", "index": "idx", "indexer_id": "fixture", "indexer_version": "1"}}
        entry = {"node": "root/diagnosis", "role": "diagnosis", "round": 3, "agent_run_id": parent,
                 "window_deadline": time.monotonic() + 60, "probe_request": probe}
        run = {"kind": "autopilot-run", "schema_version": 1, "run_id": run_id, "project": "sample",
               "project_revision": 2, "round": 3, "status": "running", "in_flight_leaves": [entry],
               "config": {"budget": {"wall_seconds": 60}}, "admission": {"tool_clock": tool_nodes.grant_clock(60)}}
        run = persistence.seed_run(directory, run)
        stop_run, stop_queue = threading.Event(), threading.Event()
        pid_file = repo / "pid"
        code = ("import pathlib,subprocess,sys,time;"
                "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'],start_new_session=True);"
                f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid));time.sleep(60)")
        def submit(op, args, stop):
            return tool_nodes.submit_exploratory_probe(state, run_id, parent, ["-c", args], operation_id=op,
                                                     stop_requested=stop.is_set, deadline=time.monotonic() + 30)

        def wait_until(check):
            deadline = time.monotonic() + 10
            while not check() and time.monotonic() < deadline:
                time.sleep(.04)
            assert check()

        with pytest.raises(ValueError, match="live diagnosis"):
            tool_nodes.submit_exploratory_probe(state, run_id, uuid4().hex, [], operation_id=uuid4().hex,
                                                stop_requested=lambda: False, deadline=time.monotonic() + 300)
        expired = _store.save_run_state(directory, {**run, "in_flight_leaves": [{**entry, "window_deadline": time.monotonic() - 1}]})
        with pytest.raises(ValueError, match="deadline expired"):
            submit(uuid4().hex, "", stop_run)
        _store.save_run_state(directory, {**run, "fencing_epoch": expired["fencing_epoch"]})
        with ThreadPoolExecutor(2) as workers:
            running = workers.submit(submit, uuid4().hex, code, stop_run)
            try:
                wait_until(pid_file.exists)
                queued = workers.submit(submit, uuid4().hex, "raise RuntimeError('must stay queued')", stop_queue)
                wait_until(lambda: any(x["state"] == "pending" for x in pool.inspect()["requests"]))
                stop_queue.set()
                assert queued.result(timeout=10)["status"] == "cancelled"
            finally:
                stop_queue.set()
                _store.write_stop_flag(directory, run_id, "operator stop")
            assert running.result(timeout=10)["status"] == "cancelled"
            assert not Path("/proc", pid_file.read_text()).exists()
        with pytest.raises(ValueError, match="live diagnosis"):
            submit(uuid4().hex, "", stop_run)
        # Subsequent probes belong to a new live run. The original remains fenced.
        run_id, parent = uuid4().hex, uuid4().hex
        directory = _store.run_dir(cast(Any, state), run_id, create=True)
        persistence.seed_run(directory, {**run, "run_id": run_id, "in_flight_leaves": [{**entry, "agent_run_id": parent}]})
        unsent_op = uuid4().hex
        unsent_folder = state.root / "graph-jobs" / unsent_op
        early = tool_nodes.submit_exploratory_probe(state, run_id, parent, ["-c", "raise AssertionError()"],
                 operation_id=unsent_op, stop_requested=lambda: any(unsent_folder.glob("*/gpu-request.json")),
                 deadline=time.monotonic() + 10)
        assert early["status"] == "cancelled" and early["gpu_release"]["status"] == "not_requested"
        assert len(pool.inspect()["requests"]) == 2
        op = uuid4().hex
        grant_for_score = {"baseline": "1"*64, "workload": "2"*64, "oracle": "3"*64, "unit": "samples",
                           "constraints": {"devices": "one"}, "seed": "4"*64, "candidates": ["4"*64],
                           "min_relative_improvement": .01}
        rule = {"benchmark": grant_for_score, "metric": "rate", "target": 120, "comparison": "at_least"}
        params = benchmark.data_argument(rule, None)
        trial = {"parameters": params, "authority": "official", "disposition": "measured", "quality_passed": True,
                 "paired_samples": [[100, 105]] * 8, "block_ids": list(range(8)), "profiled": False,
                 "interleaved": True, "window_sha256": "5"*64}
        args = ("import json,os,pathlib;pathlib.Path('idx').write_text('index');"
                "pathlib.Path('trace').write_text(os.environ['CUDA_VISIBLE_DEVICES']);"
                f"print(json.dumps({trial!r}))")
        terminal_result = submit(op, args, threading.Event())
        assert terminal_result["authority"] == "exploratory"
        folder = state.root / "graph-jobs" / op
        identity = json.loads((folder / "intent.json").read_bytes())
        req = {**probe, "command": [*probe["command"], "-c", args]}
        output = job_tool.observe(state, identity, req)["result"]
        assert json.loads((folder / "submit-attempt.json").read_bytes())["authority"] == output["authority"] == "exploratory"
        trace = output["artifact_handles"]["trace"]
        assert trace["provenance"]["parent_operation_id"] == parent
        assert trace["derived_index"]["index_handle"]["provenance"]["authority"] == "exploratory"
        assert trace["sha256"] == hashlib.sha256(config["device_uuids"][0].encode()).hexdigest()
        record = {**identity, "binding": {"intent": identity["intent"]}, "parameters": params}
        record["binding"]["capability"] = "job.local"
        with pytest.raises(ValueError, match="official"):
            tool_nodes._verify_benchmark_result(state, record, output, folder)
        measured = benchmark.measurement(record, output)
        proposal = {"candidate": grant_for_score["seed"]}
        review = benchmark.RoundReview(proposal, {**proposal, "metrics": {"rate": 105}}, True)
        verdict = benchmark.verdict(rule, 1, None, measured, review)
        assert verdict["reason"] == "exploratory_rejected" and verdict["current_best"] is None
        with pytest.raises(ValueError, match="authority"):
            benchmark.measurement(record, {**output, "authority": "official"})
        # Remove an original proof after successful publication. A cold reader must not reissue the lease.
        request, = folder.rglob("gpu-request.json")
        lease_id = json.loads(request.read_bytes())["lease_id"]
        guard = request.with_name("gpu-guard.json")
        before = guard.read_bytes()
        guard.write_text(json.dumps({**json.loads(before), "resource": None}))
        assert job_tool.reconcile(state, identity, req) == {"native_status": "unknown"}
        guard.write_bytes(before)
        (pool.proof_directory(lease_id) / "stopped.json").unlink()
        assert job_tool.reconcile(state, identity, req) == {"native_status": "unknown"}
        assert len(pool.inspect()["requests"]) == 3


@pytest.mark.parametrize("pending", [0, 1])
@pytest.mark.skipif(sys.platform != "linux", reason="Linux physical GPU inventory")
def test_graph_gpu_admission_rejects_mig_inventory(tmp_path, pending):
    from types import SimpleNamespace

    from ergora.agents.tools import job_tool
    from ergora.runtime.gpu import gpu_pool

    setup = "rows=json.loads(inventory_path.read_text());rows[0]['mig_mode']=" + repr(
        {"status": "available", "current": 1 - pending, "pending": pending}) + ";inventory_path.write_text(json.dumps(rows))"
    with fake_pool(tmp_path / "pool", count=1, _setup=setup) as (pool, config, _):
        state = SimpleNamespace(project=lambda _: {"revision": 1, "repo": str(tmp_path)})
        req = {"command": ["unused"], "timeout_seconds": 5, "gpu_count": 1, "gpu_pool_selection": {
            "session_id": pool.session["session_id"], "runtime_sha256": gpu_pool.runtime_source_sha256(),
            "configuration": config, "ordered_device_uuids": config["device_uuids"]}}
        with pytest.raises(ValueError, match="MIG"):
            job_tool.prepare("local", state, "sample", 1, req)
        assert pool.inspect()["requests"] == []


def test_kubernetes_declared_output_needs_uid_scoped_export(tmp_path):
    from ergora.runtime.jobs.contract import DeclaredOutput

    spec = replace(SPEC, image="example/worker@sha256:" + "a" * 64, command=("capture",),
                   declared_outputs=(DeclaredOutput("trace", "out.bin", "application/octet-stream", 128),))
    with pytest.raises(ValueError, match="shared export"):
        render_manifest(spec)
    spec = replace(spec, shared_export={"claim": "outputs", "host_root": str(tmp_path)})
    with pytest.raises(ValueError, match="zero retries"):
        render_manifest(spec)
    pod = render_manifest(replace(spec, backoff_limit=0))["spec"]["template"]["spec"]
    container, = pod["containers"]
    assert pod["volumes"][0]["persistentVolumeClaim"] == {"claimName": "outputs"}
    assert container["volumeMounts"][0]["subPathExpr"] == "$(JOB_UID)"
    assert "controller-uid" in container["env"][0]["valueFrom"]["fieldRef"]["fieldPath"]
    assert container["resources"]["requests"] == {"nvidia.com/gpu": "2"}


@pytest.mark.skipif(sys.platform != "linux", reason="Linux isolation profiles")
def test_blackbox_isolation_probes_only_authorized_profiles(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ergora.runtime.jobs import isolation

    spec = JobSpec("run", "job", (sys.executable, "-c", "pass"), 10, kind="blackbox_node/v1",
                   executable_sha256=hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest())
    monkeypatch.setattr(isolation.landlock, "probe_landlock", lambda: SimpleNamespace(supported=True, handled_access_fs=0x1fff))
    calls = []
    monkeypatch.setattr(isolation, "_profile_runs", lambda prefix, *args: calls.append(prefix) or False)
    which = isolation.shutil.which
    monkeypatch.setattr(isolation.shutil, "which", lambda cmd, *a, **kw: "/usr/bin/bwrap" if cmd == "bwrap" else which(cmd, *a, **kw))
    with pytest.raises(ValueError, match="trusted host"):
        replace(spec, isolation="isolated_env")
    for mode in (None, "isolated_env", "auto_bwrap_or_fallback", "landlock"):
        calls.clear()
        folder = tmp_path / str(mode)
        folder.mkdir()
        selected = replace(spec, isolation=mode, trusted_host_command=mode == "isolated_env")
        launch = local_worker.BlackboxCommandSpec(folder, tmp_path, (), time.monotonic() + 10)
        if mode == "isolated_env":
            local_worker.blackbox_command(selected, launch)
            controls = json.loads((folder / "isolation.json").read_bytes())
            assert controls["effective_isolation"] == mode and controls["confinement_enforced"] is False
        else:
            with pytest.raises(ValueError, match="confinement"):
                local_worker.blackbox_command(selected, launch)
            assert not (folder / "isolation.json").exists()
        assert len(calls) == int(mode in (None, "auto_bwrap_or_fallback"))


@pytest.mark.skipif(sys.platform != "linux", reason="Linux isolation profiles")
def test_blackbox_pinned_executable_probes_memfd_exec_and_falls_back_to_landlock(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ergora.runtime.jobs import isolation

    digest = hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest()
    spec = JobSpec("run", "job", (sys.executable, "-I", "-B", "-c", "pass"), 10, kind="blackbox_node/v1",
                   executable_sha256=digest)
    monkeypatch.setattr(isolation.landlock, "probe_landlock",
                        lambda: SimpleNamespace(supported=True, abi_version=4, handled_access_fs=0x7FFF))
    which = isolation.shutil.which
    monkeypatch.setattr(isolation.shutil, "which",
                        lambda cmd, *a, **kw: "/usr/bin/bwrap" if cmd == "bwrap" else which(cmd, *a, **kw))
    probes = []

    def fake_probe(prefix, cwd, env, deadline, probe_argv=("/bin/true",)):
        probes.append((prefix[0], probe_argv))
        return prefix[0] != "/usr/bin/bwrap"

    monkeypatch.setattr(isolation, "_profile_runs", fake_probe)
    folder = tmp_path / "fallback"
    folder.mkdir()
    launch = local_worker.BlackboxCommandSpec(folder, tmp_path, (), time.monotonic() + 10)
    command, _, _ = local_worker.blackbox_command(spec, launch)
    controls = json.loads((folder / "isolation.json").read_bytes())
    assert controls["effective_isolation"] == "landlock" and controls["confinement_enforced"] is True
    assert len(probes) == 2 and probes[0][0] == "/usr/bin/bwrap" and probes[1][0] == sys.executable
    launcher = (sys.executable, "-I", "-B", "-c", local_worker._PINNED_LINUX, digest)
    assert all(argv == (*launcher, sys.executable, "-I", "-B", "-c", "pass") for _, argv in probes)
    assert command[command.index("--") + 1:][:len(launcher)] == launcher
    assert command[:4] == (sys.executable, "-I", "-B", isolation.landlock.__file__)


@pytest.mark.parametrize("interrupted_file", ["output.json", "terminal.json"])
def test_kubernetes_export_admission_and_recovery_after_original_job_disappears(tmp_path, monkeypatch, interrupted_file):
    from types import SimpleNamespace

    from ergora.agents.tools import job_tool

    root = tmp_path / "mount"
    state = SimpleNamespace(root=tmp_path, project=lambda _: {"revision": 1})
    req = {"kind": "blackbox_node/v1", "command": ["capture", "price $5"], "timeout_seconds": 7, "gpu_count": 2,
           "namespace": "work", "context": "cluster-a", "image": "example/worker@sha256:" + "a"*64,
           "declared_outputs": [{"name": "profile", "rel_path": "report", "media_type": "application/octet-stream", "max_bytes": 64}],
           "shared_export": {"claim": "outputs", "host_root": str(root)}}
    server = Kubectl()
    monkeypatch.setattr(job_tool.shutil, "which", lambda name: name)
    with pytest.raises((FileNotFoundError, ValueError)):
        job_tool.prepare("k8s", state, "sample", 1, req)
    root.mkdir()
    op = "a"*32
    for argument in ("$(HOME)", "$$"):
        with pytest.raises(ValueError, match="kubelet expansion"):
            job_tool.prepare("k8s", state, "sample", 1, {**req, "command": ["capture", argument]})
    identity = {"project": "sample", "project_revision": 1, "operation_id": op,
                "intent": job_tool.prepare("k8s", state, "sample", 1, req)}
    def run_api(argv, **kwargs):
        if "get" in argv and "job" in argv and server.job:
            assert server.job is not None
            server.job["status"] = {"conditions": [{"type": "Complete", "status": "True"}]}
        return server.run(["stub-kubectl", *argv[1:]], **kwargs)
    monkeypatch.setattr(subprocess, "run", run_api)
    for uid in ("original-uid", "foreign-uid"):
        (root / uid).mkdir()
        (root / uid / "report").write_bytes(uid.encode())
    folder = tmp_path / "graph-jobs" / op
    write = job_tool.write_immutable_record
    def lose_terminal(path, value):
        if path == folder / interrupted_file:
            raise OSError("Terminal publication interrupted")
        write(path, value)
    with monkeypatch.context() as m:
        m.setattr(job_tool, "write_immutable_record", lose_terminal)
        with pytest.raises(OSError, match="interrupted"):
            job_tool.run(state, identity, 10, lambda: False, deadline=time.monotonic() + 10)
    if interrupted_file == "output.json":
        assert not (folder / "output.json").exists()
    (root / "original-uid" / "report").unlink()
    server.job = None
    calls = len(server.calls)
    if interrupted_file == "output.json":
        receipt_path = folder / "published/original-uid/receipt.json"
        original = receipt_path.read_bytes()
        receipt = json.loads(original)
        receipt["output"]["artifacts"] = {}
        receipt_path.write_text(json.dumps(receipt))
        with pytest.raises(ValueError, match="output digest"):
            job_tool.reconcile(state, identity, req)
        receipt_path.write_bytes(original)
    output = job_tool.reconcile(state, identity, req)["result"]
    assert job_tool.reconcile(state, identity, req)["result"] == output
    assert len(server.calls) == calls
    handle = output["artifact_handles"]["profile"]
    assert handle["sha256"] == hashlib.sha256(b"original-uid").hexdigest()
    assert handle["provenance"]["job_uid"] == "original-uid"
    assert handle["provenance"]["verifier_sha256"] == output["verifier_sha256"] == "a" * 64
    pod_digest = output["artifacts"]["pods.json"]["sha256"]
    snapshot = folder / f"pods-{pod_digest}.json"
    if interrupted_file == "output.json":
        snapshot.unlink()
    else:
        snapshot.write_bytes(b"{}")
    with pytest.raises(ValueError, match="receipt (is missing|changed)"):
        job_tool.reconcile(state, identity, req)


@pytest.mark.parametrize(("path", "value"), [
    (("status", "containerStatuses", 0, "imageID"), "worker@sha256:" + "b" * 64),
    (("status", "containerStatuses", 0, "imageID"), None),
    (("status", "containerStatuses", 0, "state", "terminated", "exitCode"), 1),
    (("status", "phase"), "Running"),
    (("spec", "containers", 0, "image"), "other"),
    (("spec", "containers", 0, "command"), ["other"]),
    (("spec", "containers", 0, "args"), ["other"]),
    (("spec", "containers"), [{"name": "sidecar", "image": "helper"}]),
    (("spec", "initContainers"), [{"name": "init"}]),
    (("spec", "ephemeralContainers"), [{"name": "debug"}]),
])
def test_kubernetes_blackbox_rejects_unverified_pod(tmp_path, monkeypatch, path, value):
    from types import SimpleNamespace

    from ergora.agents.tools import job_tool

    state = SimpleNamespace(root=tmp_path, project=lambda _: {"revision": 1})
    server = Kubectl()
    image = "worker@sha256:" + "a" * 64
    request = {"kind": "blackbox_node/v1", "command": ["verify"], "timeout_seconds": 10, "image": image,
               "namespace": "work", "context": "cluster-a"}
    monkeypatch.setattr(job_tool.shutil, "which", lambda name: name)
    identity = {"project": "sample", "project_revision": 1, "operation_id": "c" * 32,
                "intent": job_tool.prepare("k8s", state, "sample", 1, request)}

    def run_api(argv, **kwargs):
        response = server.run(["stub-kubectl", *argv[1:]], **kwargs)
        if "create" in argv:
            assert server.job is not None
            server.job["status"] = {"conditions": [{"type": "Complete", "status": "True"}]}
            field = server.pod
            for key in path[:-1]:
                field = field[key]
            if value is None:
                del field[path[-1]]
            elif path == ("spec", "containers"):
                field["containers"].extend(value)
            else:
                field[path[-1]] = value
        return response

    monkeypatch.setattr(subprocess, "run", run_api)
    with pytest.raises(ValueError, match="Pod"):
        job_tool.run(state, identity, 10, lambda: False, deadline=time.monotonic() + 10)
    folder = tmp_path / "graph-jobs" / identity["operation_id"]
    assert not (folder / "output.json").exists() and not (folder / "terminal.json").exists()


@pytest.mark.parametrize("key", ["kind", "authority"])
def test_explicit_null_contract_does_not_dispatch_an_ordinary_job(tmp_path, key):
    from types import SimpleNamespace

    from ergora.agents.tools import job_tool

    state = SimpleNamespace(project=lambda _: {"revision": 1, "repo": str(tmp_path)})
    with pytest.raises(ValueError, match="black-box"):
        job_tool.prepare("local", state, "sample", 1, {"command": ["unused"], "timeout_seconds": 7, key: None})


def test_official_local_job_requires_executable_pin_before_dispatch(tmp_path):
    from types import SimpleNamespace

    from ergora.agents.tools import job_tool

    state = SimpleNamespace(project=lambda _: {"repo": str(tmp_path), "revision": 1})
    for options in ({}, {"driver_sha256": "a" * 64}):
        with pytest.raises(ValueError, match="executable_sha256"):
            job_tool.prepare("local", state, "sample", 1, {
                "command": ["unused"], "timeout_seconds": 2, "authority": "official", **options})


@pytest.mark.parametrize("names, paths", [
    (["NUL.txt"], ["out"]), (["report."], ["out"]), (["a"], ["aux/data"]), (["a"], ["out."]),
    (["Trace", "TRACE"], ["one", "two"]), (["one", "two"], ["data/Trace", "DATA/trace"]),
])
def test_declared_outputs_reject_portable_aliases(names, paths):
    from ergora.runtime.jobs.contract import DeclaredOutput

    with pytest.raises(ValueError):
        outputs = tuple(DeclaredOutput(name, path, "text/plain", 64) for name, path in zip(names, paths, strict=True))
        replace(SPEC, declared_outputs=outputs)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux filesystem confinement")
def test_required_confinement_protects_host_file_or_refuses_launch(tmp_path):
    from ergora.runtime.jobs.contract import resource_name

    host = tmp_path / "owner-record"
    host.write_text("original")
    code = f"""import errno
from pathlib import Path
try:
    Path({str(host)!r}).write_text('changed')
except OSError as exc:
    if exc.errno not in (errno.EACCES, errno.EPERM, errno.EROFS):
        raise
Path('private-output').touch()
"""
    runner = get_job_runner("local", directory=tmp_path / "jobs")
    spec = JobSpec("run", "confined", (sys.executable, "-I", "-c", code), 15, kind="blackbox_node/v1",
                   executable_sha256=hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest())
    root = tmp_path / "jobs" / resource_name(spec.run_id, spec.job_id)
    try:
        handle = runner.submit(spec)
    except ValueError as exc:
        assert "confinement could not be enforced" in str(exc)
        assert not (root / "handle.json").exists()
    else:
        observation = terminal(runner, handle)
        controls = json.loads((root / "isolation.json").read_bytes())
        stderr = (root / "output" / "stderr.txt").read_text(encoding="utf-8", errors="replace")[-4096:]
        assert observation.state == "succeeded", (observation, controls, stderr)
        assert controls["confinement_enforced"] is True and controls["effective_isolation"] in {"bwrap", "landlock"}
        assert (root / "declared-outputs/private-output").is_file()
    assert host.read_text() == "original"


@pytest.mark.skipif(sys.platform != "linux", reason="Local native executable format")
def test_pinned_script_requires_an_explicit_interpreter(tmp_path):
    script = tmp_path / "script"
    script.write_bytes(b"#!/bin/sh\nexit 0\n")
    script.chmod(0o755)
    runner = get_job_runner("local", directory=tmp_path / "jobs")
    spec = JobSpec("run", "script", (str(script),), 5, trusted_host_command=True, isolation="isolated_env",
                   executable_sha256=hashlib.sha256(script.read_bytes()).hexdigest())
    with pytest.raises(ValueError, match="native image"):
        runner.submit(spec)
    assert not list((tmp_path / "jobs").rglob("handle.json"))


def test_stop_fences_private_driver_copy_before_payload(tmp_path):
    from ergora.runtime.jobs.contract import JobPreparationStopped

    driver = tmp_path / "large-driver"
    with driver.open("wb") as stream:
        stream.truncate(4 << 20)
    observed = []
    def stop():
        observed.append(True)
        return len(observed) >= 3
    runner = get_job_runner("local", directory=tmp_path / "jobs", stop_requested=stop)
    spec = JobSpec("run", "job", (sys.executable, str(driver)), 15, driver_sha256="a"*64, driver_arg=1,
                   executable_sha256=hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest())
    with pytest.raises(JobPreparationStopped):
        runner.submit(spec)
    partial, = (tmp_path / "jobs").glob("*/driver/large-driver")
    assert partial.stat().st_size < driver.stat().st_size
    assert not list((tmp_path / "jobs").rglob("handle.json"))


def test_kubernetes_lookup_uses_scoped_operation_label(monkeypatch):
    server = Kubectl()
    monkeypatch.setattr(subprocess, "run", server.run)
    runner = KubernetesJobRunner(kubectl="stub-kubectl", namespace="work")
    key = "dispatch/" + "a" * 80
    original = runner.submit(replace(SPEC, operation_key=key))
    assert server.job and server.job["metadata"]["labels"]["ergora.operation_key"] == hashlib.sha256(key.encode()).hexdigest()[:56]
    assert runner.lookup(key) == original and runner.lookup("different") is None
    assert sum("create" in args for args in server.calls) == 1


@pytest.mark.skipif(sys.platform != "linux", reason="Linux bwrap GPU isolation")
def test_bwrap_gpu_isolation_binds_only_allocated_device_nodes_and_fails_closed(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ergora.runtime.jobs import isolation

    which = isolation.shutil.which
    monkeypatch.setattr(isolation.shutil, "which", lambda cmd, *a, **kw: "/usr/bin/bwrap" if cmd == "bwrap" else which(cmd, *a, **kw))
    monkeypatch.setattr(isolation.landlock, "probe_landlock", lambda: SimpleNamespace(supported=True, abi_version=4, handled_access_fs=0x7FFF))
    probed = []
    monkeypatch.setattr(isolation, "_profile_runs", lambda prefix, *args: probed.append(list(prefix)) or True)

    # CPU-only profile uses real _gpu_device_paths(()), exact --dev /dev pair, and zero --dev-bind mounts.
    cpu_controls, cpu_prefix = isolation.isolation_command(
        "auto_bwrap_or_fallback", isolation.IsolationPaths(tmp_path), {"PATH": os.defpath}, time.monotonic() + 10,
    )
    assert cpu_controls["effective_isolation"] == "bwrap" and cpu_controls["device_control"] == "host"
    assert probed == [cpu_prefix]
    assert "--dev-bind" not in cpu_prefix
    dev_idx = cpu_prefix.index("--dev")
    assert cpu_prefix[dev_idx:dev_idx + 2] == ["--dev", "/dev"]

    # GPU profile binds only allocated device nodes atop --dev /dev (never --dev-bind /dev /dev).
    probed.clear()
    nodes = [Path("/dev/nvidia2"), Path("/dev/nvidiactl"), Path("/dev/nvidia-uvm")]
    monkeypatch.setattr(isolation, "_gpu_device_paths", lambda uuids: nodes if uuids == ("GPU-aaa",) else None)
    paths = isolation.IsolationPaths(tmp_path, devices=("GPU-aaa",))
    controls, prefix = isolation.isolation_command("auto_bwrap_or_fallback", paths, {"PATH": os.defpath}, time.monotonic() + 10)
    assert controls["effective_isolation"] == "bwrap" and controls["device_control"] == "CUDA_VISIBLE_DEVICES"
    assert probed == [prefix]
    pairs = [(prefix[i], prefix[i + 1], prefix[i + 2]) for i in range(len(prefix) - 2) if prefix[i] == "--dev-bind"]
    assert pairs == [("--dev-bind", str(p), str(p)) for p in nodes]
    assert "--dev" in prefix and ("--dev-bind", "/dev", "/dev") not in pairs

    probed.clear()
    with pytest.raises(ValueError, match="confinement"):
        isolation.isolation_command(
            "auto_bwrap_or_fallback", isolation.IsolationPaths(tmp_path, devices=("GPU-missing",)), {"PATH": os.defpath}, time.monotonic() + 10,
        )
    assert probed == []


def test_exploratory_probe_throttles_reservation_polls_survives_sqlite_errors_and_fences_submit(tmp_path, monkeypatch):
    import sqlite3
    from uuid import uuid4

    from ergora.agents.tools import job_tool
    from ergora.autopilot.attempts import tool_nodes
    from ergora.autopilot.state import _store
    from ergora.storage.state import State

    repo = tmp_path / "repo"
    repo.mkdir()
    state = State(tmp_path / "home")
    with state.transaction() as db:
        db.execute("INSERT INTO projects VALUES (?,?)", ("sample", json.dumps({"revision": 1, "repo": str(repo)})))
    run_id = uuid4().hex
    parent = uuid4().hex
    directory = _store.run_dir(state, run_id, create=True)
    probe = {
        "command": [sys.executable],
        "timeout_seconds": 30,
        "authority": "exploratory",
        "isolation": "isolated_env",
        "trusted_host_command": True,
        "executable_sha256": hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest(),
    }
    grant = tool_nodes.grant_clock(120)
    # Capture simulated monotonic time AFTER grant_clock so Windows elapsed time is never negative.
    now_t = [time.monotonic()]
    entry = {
        "node": "root/diagnosis",
        "role": "diagnosis",
        "round": 1,
        "agent_run_id": parent,
        "window_deadline": now_t[0] + 120,
        "probe_request": probe,
    }
    persistence.seed_run(directory, {
        "kind": "autopilot-run",
        "schema_version": 1,
        "run_id": run_id,
        "project": "sample",
        "project_revision": 1,
        "round": 1,
        "status": "running",
        "in_flight_leaves": [entry],
        "config": {"budget": {"wall_seconds": 120}},
        "admission": {"tool_clock": grant},
    })

    local_stop = {"flag": False}
    real_load = _store.load_run_projection
    load_calls = 0
    error_queue: list[sqlite3.OperationalError | None] = [
        None,  # initial pre-launch reservation() check
        sqlite3.OperationalError("disk I/O error"),
        sqlite3.OperationalError("database is locked"),
        None,  # succeeds and resets consecutive transient counter
    ]

    def tracked_load(load_state, rid):
        nonlocal load_calls
        load_calls += 1
        if error_queue:
            err = error_queue.pop(0)
            if err is not None:
                raise err
        return real_load(load_state, rid)

    def fake_job_run(_state, _identity, _timeout, stopped, *, deadline):
        assert deadline > 0 and load_calls == 1
        assert stopped() is False and stopped() is False and load_calls == 2
        local_stop["flag"] = True
        assert stopped() is True and load_calls == 2
        local_stop["flag"] = False
        now_t[0] += _store._STOP_POLL_INTERVAL_SECONDS + 0.1
        assert stopped() is False and load_calls == 3
        now_t[0] += _store._STOP_POLL_INTERVAL_SECONDS + 0.1
        assert stopped() is False and stopped() is False and load_calls == 4
        _store.write_stop_flag(directory, run_id, "operator stop")
        assert stopped() is True and load_calls == 5
        return {"status": "cancelled"}

    with monkeypatch.context() as patch:
        patch.setattr(_store.time, "monotonic", lambda: now_t[0])
        patch.setattr(_store, "load_run_projection", tracked_load)
        patch.setattr(job_tool, "run", fake_job_run)
        result = tool_nodes.submit_exploratory_probe(
            state,
            run_id,
            parent,
            ["-c", "print('ok')"],
            operation_id=uuid4().hex,
            stop_requested=lambda: local_stop["flag"],
            deadline=now_t[0] + 60,
        )
    assert result == {"status": "cancelled"}

    # Real job_tool.run pre-submit fence catches cross-process reservation loss within the 500ms throttle window.
    run_id2 = uuid4().hex
    parent2 = uuid4().hex
    directory2 = _store.run_dir(state, run_id2, create=True)
    entry2 = {**entry, "agent_run_id": parent2, "window_deadline": time.monotonic() + 120}
    persistence.seed_run(directory2, {
        "kind": "autopilot-run",
        "schema_version": 1,
        "run_id": run_id2,
        "project": "sample",
        "project_revision": 1,
        "round": 1,
        "status": "running",
        "in_flight_leaves": [entry2],
        "config": {"budget": {"wall_seconds": 120}},
        "admission": {"tool_clock": tool_nodes.grant_clock(120)},
    })
    real_prepare = job_tool.prepare
    prep_calls = 0
    submit_calls: list[object] = []

    def drop_reservation_during_job_run_prepare(*args, **kwargs):
        nonlocal prep_calls
        prep_calls += 1
        out = real_prepare(*args, **kwargs)
        if prep_calls == 2:
            # Clear in_flight_leaves without bumping _STOP_WRITE_SEQ, simulating cross-process loss.
            _, cur = _store.load_run_projection(state, run_id2)
            _store.save_run_state(directory2, {**cur, "in_flight_leaves": []})
        return out

    with monkeypatch.context() as patch:
        patch.setattr(job_tool, "prepare", drop_reservation_during_job_run_prepare)
        patch.setattr(LocalJobRunner, "submit", lambda self, spec: submit_calls.append(spec))
        result2 = tool_nodes.submit_exploratory_probe(
            state,
            run_id2,
            parent2,
            ["-c", "print('ok')"],
            operation_id=uuid4().hex,
            stop_requested=lambda: False,
            deadline=time.monotonic() + 60,
        )
    assert result2["status"] == "not_dispatched" and submit_calls == []
