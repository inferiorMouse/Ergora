"""Shared public lifecycle checks for the registered workflow tools."""

import hashlib
import json
import os
import signal
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from fixtures.review_support import make_packet_source, make_restricted_composition_prepared
from fixtures.workflow_support import sha

from ergora.agents.workflows import graph_execution
from ergora.configuration import projects
from ergora.definitions import workflows
from ergora.improvement import kernel
from ergora.interfaces import cli
from ergora.review import packets
from ergora.runtime.process import processes

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Native ForgeKernel and workflow STOP require Linux")


@dataclass(frozen=True)
class SelectedTool:
    capability: str
    request: dict
    terminal_status: str
    evidence_field: str
    launches: list
    read_records: Callable[[], dict]


class InterruptedGraph(BaseException):
    """Stop the test runner at a durable boundary before it can save a final receipt."""


def _files(directory: Path) -> dict:
    return {path.relative_to(directory): path.read_bytes() for path in directory.rglob("*") if path.is_file()}


def _forgekernel(state, tmp_path, monkeypatch, stop_in_source):
    checkout = tmp_path / "tool"
    config = checkout / "global_config"
    config.mkdir(parents=True)
    for name in ("models.toml", "loop.toml", "backends.toml"):
        (config / name).touch()
    projects.bind(state, "demo", "kernel", {
        "tool": "forgekernel", "checkout": str(checkout), "python": sys.executable, "task": str(tmp_path),
    }, state.project("demo")["revision"])
    launches = []

    def source(_checkout, deadline=None, stop_requested=None):
        if stop_in_source and stop_requested is not None:
            assert deadline is not None and not stop_requested()
            os.kill(os.getpid(), signal.SIGTERM)
            assert stop_requested()
            raise KeyboardInterrupt
        return kernel.FORGE_COMMIT, True

    def driver(argv, _cwd, output, _timeout, **_options):
        request = json.loads(Path(argv[-1]).read_bytes())
        native = Path(request["native_root"]) / "campaign"
        (native / "best").mkdir(parents=True, exist_ok=True)
        result = {"campaign": str(native), "native_record": {"status": "created"}}
        if request["action"] == "run":
            launches.append(output.name)
            candidate = native / "best/kernel.py"
            candidate.write_bytes(b"# fixture candidate\n")
            result["native_record"]["status"] = "done"
            result["artifacts"] = {"best/kernel.py": {
                "path": str(candidate), "sha256": hashlib.sha256(candidate.read_bytes()).hexdigest(),
            }}
        output.mkdir()
        (output / "stdout.txt").write_text(json.dumps(result), encoding="utf-8")
        (output / "stderr.txt").touch()
        return {"status": "succeeded", "output": str(output)}

    monkeypatch.setattr(kernel, "_source_identity", source)
    monkeypatch.setattr(kernel.processes, "run", driver)
    campaign = kernel.create(state, "demo", "prepare")["id"]
    return SelectedTool("kernel.generate", {"campaign_id": campaign}, "native_finished", "candidate_evidence",
                        launches, lambda: {"campaign": kernel.get(state, "demo", campaign),
                                           "files": _files(state.root / "kernel" / campaign)})


def _hotspots(state, tmp_path, monkeypatch, stop_in_source):
    repository, _, options = make_packet_source(tmp_path)
    directory = tmp_path / "packet"
    receipt = packets.prepare(repository, destination=directory, **options)
    original_read, original_run = packets.read, processes.run
    launches = []

    def read(*args, **kwargs):
        material = original_read(*args, **kwargs)
        os.kill(os.getpid(), signal.SIGTERM)
        return material

    def run(argv, cwd, output, timeout, **options):
        launches.append(cwd.name)
        return original_run(argv, cwd, output, timeout, **options)

    if stop_in_source:
        monkeypatch.setattr(packets, "read", read)
    monkeypatch.setattr(processes, "run", run)
    return SelectedTool("review.hotspots", {"directory": str(directory), "packet_sha256": receipt["packet_sha256"]},
                        "succeeded", "result_evidence", launches,
                        lambda: _files(state.root / "review-hotspots"))


@pytest.fixture(params=[_forgekernel, _hotspots], ids=["forgekernel", "review.hotspots"])
def workflow_tool(request):
    return request.param


def _commands(state, tmp_path, tool, directory):
    base = workflows.get(state, "structure-review", "1.0.0")
    draft = {**base["definition"], "id": "tool-lifecycle", "inputs": ["request"],
             "outputs": {"evidence": {"node": "tool", "output": "result"}},
             "nodes": [{"id": "tool", "operation": "tool", "capability": tool.capability,
                        "depends_on": [], "inputs": {"request": {"input": "request"}}}]}
    workflows.revise(state, "structure-review", "1.0.0", base["digest"], draft, publish=True)
    grant = {"schema_version": 1, "permissions": draft["permissions"], "limits": draft["limits"]}
    manifest = tmp_path / "manifest"
    frozen = workflows.prepare_manifest(state.root, draft["id"], draft["version"], grant, manifest)
    inputs = tmp_path / "inputs.json"
    inputs.write_text(json.dumps({"request": tool.request}), encoding="utf-8")
    prefix = ["--home", str(state.root)]
    confirmation = ["--manifest-digest", frozen["digest"]]
    dispatch = [*prefix, "workflow", "plumbing", "run", "demo", str(manifest), *confirmation, "--inputs", str(inputs),
                "--directory", str(directory), "--max-prompt-bytes", "100000", "--allow-tool", tool.capability]
    inspect = [*prefix, "workflow", "plumbing", "graph", "inspect", "demo", str(directory), *confirmation]
    return dispatch, inspect


def _interrupt_graph_save(monkeypatch, directory, phase, tool):
    original_save = graph_execution._GraphRun.save

    def save(run):
        attempts = run.receipt.get("tool_runs", [])
        if not attempts or run.directory != directory or run.receipt["status"] != "incomplete":
            original_save(run)
            return
        attempt, = attempts
        if phase == "tool-terminal" and attempt["status"] == tool.terminal_status:
            assert "result_sha256" not in attempt
            raise InterruptedGraph
        original_save(run)
        if attempt["status"] == "attempted":
            assert not tool.launches
            actual, = json.loads((directory / "run.json").read_bytes())["tool_runs"]
            assert actual == attempt
            if phase == "attempt-stop":
                os.kill(os.getpid(), signal.SIGTERM)
            if phase == "graph-attempt":
                raise InterruptedGraph

    monkeypatch.setattr(graph_execution._GraphRun, "save", save)


@pytest.mark.parametrize("lifecycle", [
    pytest.param(("source-stop", "cancelled", 0, None), id="source-stop"),
    pytest.param(("attempt-stop", "cancelled", 0, None), id="attempt-stop"),
    pytest.param(("graph-attempt", "incomplete", 0, None), id="graph-attempt"),
    pytest.param(("tool-terminal", "incomplete", 1, None), id="tool-terminal"),
    pytest.param(("matching", "succeeded", 1, "corroborated"), id="matching-digest"),
    pytest.param(("mismatching", "succeeded", 1, "mismatch"), id="mismatching-digest"),
])
def test_public_workflow_tool_lifecycle(workflow_tool, tmp_path, monkeypatch, capsys, lifecycle):
    phase, graph_status, launches, evidence = lifecycle
    state, _, _ = make_restricted_composition_prepared(tmp_path)()
    tool = workflow_tool(state, tmp_path, monkeypatch, phase == "source-stop")
    directory = tmp_path / "graph-run"
    dispatch, inspect = _commands(state, tmp_path, tool, directory)
    before = tool.read_records()
    _interrupt_graph_save(monkeypatch, directory, phase, tool)

    if phase in ("graph-attempt", "tool-terminal"):
        with pytest.raises(InterruptedGraph):
            cli.main(dispatch)
    else:
        assert cli.main(dispatch) == (0 if graph_status == "succeeded" else 1)
    assert len(tool.launches) == launches
    saved_tool = tool.read_records()
    if launches == 0:
        assert saved_tool == before
    if phase == "source-stop" and tool.capability == "review.hotspots":
        assert "Workflow interrupted" in capsys.readouterr().err
        assert not directory.exists() and not list(tmp_path.glob(".workflow-run-*"))
        return

    path = directory / "run.json"
    receipt = json.loads(path.read_bytes())
    assert receipt["status"] == graph_status
    attempt, = receipt["tool_runs"]
    expected_status = tool.terminal_status if evidence else ("not_dispatched" if phase == "attempt-stop" else "attempted")
    assert attempt["status"] == expected_status
    if evidence:
        assert attempt["result_sha256"] == sha(receipt["outputs"]["evidence"])
        if phase == "mismatching":
            attempt["result_sha256"] = "0" * 64
            path.write_text(json.dumps(receipt), encoding="utf-8")
    else:
        assert "outputs" not in receipt and "result_sha256" not in attempt
    raw = path.read_bytes()

    cold = subprocess.run([sys.executable, "-m", "ergora", *inspect],
                          capture_output=True, text=True, encoding="utf-8", check=True, timeout=30)
    readback = json.loads(cold.stdout)
    assert readback["graph_receipt"]["status"] == graph_status
    assert readback["graph_receipt"]["sha256"] == hashlib.sha256(raw).hexdigest()
    observed, = readback["tool_runs"]
    assert {key: observed[key] for key in attempt} == attempt
    assert observed["native_status"] == (tool.terminal_status if launches else "unconfirmed")
    if evidence is None:
        assert tool.evidence_field not in observed
    else:
        assert observed[tool.evidence_field] == {"status": evidence}
    assert path.read_bytes() == raw and tool.read_records() == saved_tool
