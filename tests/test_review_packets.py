"""Exact local Git material and offline packet integrity, using real objects."""

import hashlib
import json
import os
import runpy
import shutil
import signal
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

import pytest
from fixtures.review_support import (
    make_packet_source,
    make_restricted_composition_prepared,
)
from fixtures.review_support import (
    packet_commit as commit,
)
from fixtures.review_support import (
    packet_git as git,
)

import ergora.agents.backends as agent_backends
import ergora.agents.invocation as agents
import ergora.agents.review_requests as review_requests
import ergora.agents.runs as agent_runs
import ergora.configuration.projects as projects
import ergora.definitions.workflows as workflows
import ergora.development.review.packets as review_packets
import ergora.evidence.agent_sources as agent_sources
import ergora.interfaces.cli as cli
from ergora.agents import graph_execution, graph_recovery, graphs, run_inspection, workflow_tools
from ergora.autopilot import _patches, _settlement, _snapshots
from ergora.runtime import processes
from ergora.storage.state import State


@pytest.fixture
def restricted_input(tmp_path):
    return make_restricted_composition_prepared(tmp_path)


@pytest.fixture
def source(tmp_path):
    return make_packet_source(tmp_path)


def test_review_hotspots_cli_reads_the_exact_packet(source, tmp_path, capsys):
    repository, _, options = source
    target = repository / "src/train.py"
    target.write_bytes(b"def choose_step(flag):\n    if flag:\n        return 1\n    return 0\n")
    git(repository, "add", "src/train.py")
    candidate = commit(repository, "add one branch")
    packet = tmp_path / "hotspot-packet"
    receipt = review_packets.prepare(repository, destination=packet, **{**options, "head": candidate})
    original = (packet / "packet.json").read_bytes()

    command = ["run", "review", "hotspots", str(packet), "--sha256"]
    assert cli.main([*command, receipt["packet_sha256"]]) == 0
    output = capsys.readouterr().out
    assert cli.main(["run", "review", "hotspots", str(packet / "packet.json")]) == 0
    assert capsys.readouterr().out == output
    report = json.loads(output)
    assert len(output.encode("utf-8")) <= 2048
    assert report["packet_sha256"] == receipt["packet_sha256"]
    assert report["authority_effect"] == "none" and report["language_scope"] == "python-only"
    assert any(item["path"] == "src/train.py" and item["qualname"] == "choose_step"
               for item in report["hotspots"])
    assert (packet / "packet.json").read_bytes() == original
    assert cli.main([*command, "0" * 64]) == 2


def test_review_packet_scan_checks_at_most_two_directory_members(tmp_path, monkeypatch):
    for name in ("packet.json", "extra", "another"):
        (tmp_path / name).touch()
    real_scan = os.scandir
    seen = []

    @contextmanager
    def bounded_scan(directory):
        with real_scan(directory) as entries:
            def limited():
                for index, entry in enumerate(entries):
                    assert index < 2, "Packet membership check consumed a third entry"
                    seen.append(entry.name)
                    yield entry

            yield limited()

    with monkeypatch.context() as patch:
        patch.setattr(review_packets.os, "scandir", bounded_scan)
        with pytest.raises(ValueError, match="exactly one ordinary packet.json"):
            review_packets.read(tmp_path)
    assert 1 <= len(seen) <= 2


@pytest.mark.skipif(sys.platform != "linux", reason="Replace the selected packet with a POSIX FIFO during open")
def test_review_packet_reader_rejects_regular_file_replaced_by_fifo(tmp_path, monkeypatch):
    packet = tmp_path / "packet.json"
    packet.write_bytes(b"{}")
    real_open = os.open

    def replace_on_open(path, flags, *args, **kwargs):
        if path == packet or (path == packet.name and kwargs.get("dir_fd") is not None):
            assert flags & os.O_NONBLOCK
            packet.unlink()
            os.mkfifo(packet)
        return real_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", replace_on_open)
        with pytest.raises(ValueError, match="regular file"):
            review_packets.read(tmp_path)


def test_hotspots_normalizes_windows_drive_letter_only(monkeypatch):
    from ergora.development.review import hotspot_tool

    monkeypatch.setattr(hotspot_tool, "Path", PureWindowsPath)
    for original, canonical in (
        ("c:/MixedCase/Packet/.", r"C:\MixedCase\Packet"),
        (r"\\?\c:\MixedCase\Packet", r"\\?\C:\MixedCase\Packet"),
        (r"\\Host\Share\MixedCase\Packet", r"\\Host\Share\MixedCase\Packet"),
    ):
        request = {"directory": original, "packet_sha256": "a" * 64}
        expected = {**request, "directory": canonical}
        assert hotspot_tool._selection(request) == hotspot_tool._selection(expected) == expected


def test_hotspot_child_requires_an_absolute_packet_selection(monkeypatch):
    from ergora.development.review import hotspot_tool

    def unexpected_render(*args, **kwargs):
        pytest.fail("An invalid selection must not reach the packet reader")

    monkeypatch.setattr(sys, "argv", ["hotspot-child", "relative-packet", "a" * 64])
    monkeypatch.setattr(hotspot_tool, "render", unexpected_render)
    with pytest.raises(ValueError, match="Select an absolute review packet directory"):
        hotspot_tool.main()


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_hotspot_child_environment_keeps_only_required_platform_values(monkeypatch, platform):
    from types import SimpleNamespace

    from ergora.development.review import hotspot_tool

    monkeypatch.setattr(hotspot_tool, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setenv("SYSTEMROOT", r"C:\Windows")
    monkeypatch.setenv("WINDIR", r"C:\Windows")
    assert hotspot_tool._child_environment() == (
        {"SYSTEMROOT": r"C:\Windows", "WINDIR": r"C:\Windows"} if platform == "win32" else {}
    )


def test_hotspot_readback_checks_saved_attempt_and_result_shapes(tmp_path):
    from ergora.development.review import hotspot_tool

    operation = "a" * 32
    terminal = {"operation_id": operation, "status": "succeeded", "returncode": 0, "output_sha256": "b" * 64}
    assert hotspot_tool._saved_terminal(json.dumps(terminal).encode(), operation) == terminal
    cancelled = {"operation_id": operation, "status": "cancelled", "returncode": None}
    assert hotspot_tool._saved_terminal(json.dumps(cancelled).encode(), operation) == cancelled
    failed = {"operation_id": operation, "status": "failed", "returncode": 2}
    assert hotspot_tool._saved_terminal(json.dumps(failed).encode(), operation) == failed
    for code in (None, 0):
        with pytest.raises(ValueError, match="requires a nonzero return code"):
            hotspot_tool._saved_terminal(json.dumps({**failed, "returncode": code}).encode(), operation)

    with pytest.raises(ValueError, match="Execution record must be a JSON object"):
        hotspot_tool._saved_terminal(b"[]", operation)
    for field in ("returncode", "output_sha256"):
        incomplete = {key: value for key, value in terminal.items() if key != field}
        with pytest.raises(ValueError, match="Saved hotspot result differs"):
            hotspot_tool._saved_terminal(json.dumps(incomplete).encode(), operation)
    with pytest.raises(ValueError, match="invalid return code"):
        hotspot_tool._saved_terminal(json.dumps({**terminal, "returncode": False}).encode(), operation)

    state = State(tmp_path)
    request = {"directory": str(tmp_path), "packet_sha256": "b" * 64}
    identity = {"project": "review", "project_revision": 1, "intent": request, "operation_id": operation}
    with pytest.raises(ValueError, match="Invalid saved hotspot intent"):
        hotspot_tool.observe(state, identity, request)


def test_workflow_tool_registry_rejects_duplicate_capabilities():
    tool = workflow_tools.resolve("review.hotspots")
    with pytest.raises(ValueError, match=r"Duplicate workflow tool capability: review\.hotspots"):
        workflow_tools._build_tool_registry((tool, tool))


@pytest.fixture
def hotspot_workflow(source, restricted_input, tmp_path):
    repository, _, options = source
    state, _, _ = restricted_input()
    packet = tmp_path / "packet"
    selected = review_packets.prepare(repository, destination=packet, **options)
    request = {"directory": str(packet) + "/.", "packet_sha256": selected["packet_sha256"]}
    base = workflows.get(state, "structure-review", "1.0.0")
    draft = {**base["definition"], "id": "hotspot-review", "inputs": ["request"],
             "outputs": {"report": {"node": "hotspots", "output": "result"}},
             "nodes": [{"id": "hotspots", "operation": "tool", "capability": "review.hotspots",
                        "depends_on": [], "inputs": {"request": {"input": "request"}}}]}
    workflows.revise(state, "structure-review", "1.0.0", base["digest"], draft, publish=True)
    grant = {"schema_version": 1, "permissions": draft["permissions"], "limits": draft["limits"]}
    manifest = tmp_path / "manifest"
    frozen = workflows.prepare_manifest(state.root, draft["id"], draft["version"], grant, manifest)
    prefix = ["--home", str(state.root)]
    inputs = tmp_path / "inputs.json"
    inputs.write_text(json.dumps({"request": request}), encoding="utf-8")
    dispatch = [*prefix, "workflow", "run", "demo", str(manifest), "--manifest-digest", frozen["digest"],
                "--max-prompt-bytes", "100000"]
    dispatch.extend(["--inputs", str(inputs)])
    inspect = [*prefix, "run", "graph", "inspect", "demo", "--manifest-digest", frozen["digest"]]
    return state, packet, request, base, draft, grant, dispatch, inspect


@pytest.mark.skipif(sys.platform != "linux", reason="Observe the real local process-group STOP on Linux")
def test_review_hotspots_workflow_run_and_original_readback(hotspot_workflow, tmp_path, monkeypatch, capsys):
    state, packet, request, base, draft, grant, dispatch, inspect = hotspot_workflow
    original = (packet / "packet.json").read_bytes()
    assert cli.main(["run", "review", "hotspots", str(packet), "--sha256", request["packet_sha256"]]) == 0
    report = json.loads(capsys.readouterr().out)

    prefix = dispatch[:2]
    assert cli.main([*prefix, "tools", "show", "review-hotspots"]) == 0
    catalog = json.loads(capsys.readouterr().out)
    assert catalog["installed"] is True and catalog["workflow_nodes"][0]["capability"] == "review.hotspots"
    invalid = tmp_path / "invalid.json"
    invalid.write_text(json.dumps({"request": {**request, "packet_sha256": "0" * 64}}), encoding="utf-8")
    allow = ["--allow-tool", "review.hotspots"]
    blocked = tmp_path / "blocked"
    for extra in ([], ["--inputs", str(invalid), *allow], [*allow, "--recoverable"]):
        assert cli.main([*dispatch, "--directory", str(blocked), *extra]) == 2
        assert not blocked.exists()
    assert not (state.root / "review-hotspots").exists()
    capsys.readouterr()

    duplicate = {**draft, "id": "duplicate-hotspots", "inputs": ["request", "alias"],
                 "nodes": [*draft["nodes"], {**draft["nodes"][0], "id": "again",
                                            "inputs": {"request": {"input": "alias"}}}]}
    workflows.revise(state, "structure-review", "1.0.0", base["digest"], duplicate, publish=True)
    duplicate_manifest = tmp_path / "duplicate-manifest"
    duplicate_frozen = workflows.prepare_manifest(state.root, duplicate["id"], duplicate["version"], grant, duplicate_manifest)
    duplicates = tmp_path / "duplicates.json"
    duplicates.write_text(json.dumps({"request": request, "alias": {**request, "directory": str(packet)}}), encoding="utf-8")
    assert cli.main([*prefix, "workflow", "run", "demo", str(duplicate_manifest),
                     "--manifest-digest", duplicate_frozen["digest"], "--max-prompt-bytes", "100000",
                     "--inputs", str(duplicates), "--directory", str(blocked), *allow]) == 2
    assert "only one instance" in capsys.readouterr().err
    assert not blocked.exists() and not (state.root / "review-hotspots").exists()

    success = tmp_path / "success"
    assert cli.main([*dispatch, "--directory", str(success), *allow]) == 0
    run = json.loads(capsys.readouterr().out)
    assert run["outputs"]["report"] == report and not run["formal_execution_authorized"]
    assert not run["leaves"] and len(run["tool_runs"]) == 1
    assert run["tool_runs"][0]["intent"]["directory"] == str(packet)
    assert run["tool_runs"][0]["input_sha256"] == agent_sources.sha(request)

    stopped = tmp_path / "stopped"
    original_popen = subprocess.Popen
    children = []

    def stop_started_report(argv, *args, **kwargs):
        attempt = json.loads((stopped / "run.json").read_bytes())["tool_runs"][0]
        assert attempt["status"] == "attempted"
        assert (state.root / "review-hotspots" / attempt["operation_id"] / "intent.json").is_file()
        child = original_popen(argv, *args, **kwargs)
        children.append(child)
        os.kill(os.getpid(), signal.SIGTERM)
        return child

    with monkeypatch.context() as patch:
        patch.setattr(processes.subprocess, "Popen", stop_started_report)
        assert cli.main([*dispatch, "--directory", str(stopped), *allow]) == 1
    cancelled = json.loads(capsys.readouterr().out)
    assert cancelled["status"] == "cancelled" and "outputs" not in cancelled
    assert len(children) == 1 and children[0].returncode is not None
    assert (packet / "packet.json").read_bytes() == original

    # Cold observation uses the original report even with the selected packet offline.
    (packet / "packet.json").unlink()
    assert cli.main([*inspect, str(success)]) == 0
    observed = json.loads(capsys.readouterr().out)["tool_runs"][0]
    assert observed["result_evidence"] == {"status": "corroborated"}

    graph_path = success / "run.json"
    saved_graph = graph_path.read_bytes()
    late = json.loads(saved_graph)
    late["status"] = "incomplete"
    late.pop("outputs")
    late.pop("finished", None)
    late_attempt = late["tool_runs"][0]
    late_attempt.pop("result_sha256")
    for recorded_status in ("attempted", "succeeded"):
        late_attempt["status"] = recorded_status
        graph_path.write_text(json.dumps(late), encoding="utf-8")
        assert cli.main([*inspect, str(success)]) == 0
        observed = json.loads(capsys.readouterr().out)["tool_runs"][0]
        assert observed["status"] == recorded_status and observed["native_status"] == "succeeded"
        assert "result_evidence" not in observed

    late_attempt["result_sha256"] = "0" * 64
    graph_path.write_text(json.dumps(late), encoding="utf-8")
    assert cli.main([*inspect, str(success)]) == 0
    assert json.loads(capsys.readouterr().out)["tool_runs"][0]["result_evidence"] == {"status": "mismatch"}
    graph_path.write_bytes(saved_graph)

    assert cli.main([*inspect, str(stopped)]) == 0
    assert json.loads(capsys.readouterr().out)["tool_runs"][0]["native_status"] == "cancelled"
    assert len(list((state.root / "review-hotspots").iterdir())) == 2
    operation = state.root / "review-hotspots" / run["tool_runs"][0]["operation_id"]
    (operation / "process" / "stdout.txt").write_text("{}", encoding="utf-8")
    assert cli.main([*inspect, str(success)]) == 0
    changed = json.loads(capsys.readouterr().out)["tool_runs"][0]["result_evidence"]
    assert changed["status"] == "unavailable" and "saved digest" in changed["reason"]


def test_review_hotspots_workflow_keeps_the_original_deadline(hotspot_workflow, tmp_path, monkeypatch, capsys):
    from ergora.development.review import hotspot_tool

    state, packet, _, _, _, _, dispatch, inspect = hotspot_workflow
    dispatch.extend(["--allow-tool", "review.hotspots", "--timeout", "2"])
    delayed = tmp_path / "delayed"
    dispatch_clock = [10.0]
    write_graph_record = graph_execution.write_atomic_bytes

    def publish_slowly(path, data):
        write_graph_record(path, data)
        if path == delayed / "run.json" and json.loads(data).get("tool_runs"):
            dispatch_clock[0] = 11.25

    def unexpected_dispatch(*args, **kwargs):
        pytest.fail("The tool must not start with less than one second of graph budget")

    with monkeypatch.context() as patch:
        for owner in (graphs, graph_execution, graph_recovery):
            patch.setattr(owner, "time", SimpleNamespace(**{**vars(graphs.time), "monotonic": lambda: dispatch_clock[0]}))
        patch.setattr(graph_execution, "write_atomic_bytes", publish_slowly)
        patch.setattr(processes, "run", unexpected_dispatch)
        assert cli.main([*dispatch, "--directory", str(delayed)]) == 1
    delayed_run = json.loads(capsys.readouterr().out)
    assert delayed_run["status"] == "timed_out"
    delayed_attempt = delayed_run["tool_runs"][0]
    assert delayed_attempt["status"] == "attempted"
    assert not (state.root / "review-hotspots" / delayed_attempt["operation_id"]).exists()

    expired = tmp_path / "expired"
    clock = [10.0]

    write_atomic = hotspot_tool.write_atomic_bytes

    def write_with_setup_time(path, data):
        write_atomic(path, data)
        if path.name == "intent.json":
            clock[0] += 0.5

    def finish_at_deadline(*args, stop_requested, deadline: float | None = None, **options):
        assert deadline is not None and clock[0] == 10.5 and deadline == 12.0
        clock[0] = deadline
        return {"status": "cancelled" if stop_requested() else "timed_out", "returncode": None}

    with monkeypatch.context() as patch:
        for owner in (graphs, graph_execution, graph_recovery):
            patch.setattr(owner, "time", SimpleNamespace(**{**vars(graphs.time), "monotonic": lambda: clock[0]}))
        patch.setattr(hotspot_tool, "write_atomic_bytes", write_with_setup_time)
        patch.setattr(processes, "run", finish_at_deadline)
        assert cli.main([*dispatch, "--directory", str(expired)]) == 1
    timed_out = json.loads(capsys.readouterr().out)
    assert timed_out["status"] == "timed_out"
    assert timed_out["tool_runs"][0]["status"] == "timed_out"

    (packet / "packet.json").unlink()
    for target, status in ((delayed, "unconfirmed"), (expired, "timed_out")):
        assert cli.main([*inspect, str(target)]) == 0
        assert json.loads(capsys.readouterr().out)["tool_runs"][0]["native_status"] == status

    # The native terminal record may already exist when the graph saves only its attempt.
    expired_record_path = expired / "run.json"
    expired_record = expired_record_path.read_bytes()
    interrupted = json.loads(expired_record)
    interrupted["tool_runs"][0]["status"] = "attempted"
    expired_record_path.write_text(json.dumps(interrupted), encoding="utf-8")
    assert cli.main([*inspect, str(expired)]) == 0
    observed = json.loads(capsys.readouterr().out)["tool_runs"][0]
    assert observed["status"] == "attempted" and observed["native_status"] == "timed_out"
    expired_record_path.write_bytes(expired_record)

    operation_id = timed_out["tool_runs"][0]["operation_id"]
    result_path = state.root / "review-hotspots" / operation_id / "result.json"
    for extra, message in (({}, "differs from its original operation"), ({"returncode": 0}, "nonzero return code")):
        native_record = {"operation_id": operation_id, "status": "failed", **extra}
        result_path.write_text(json.dumps(native_record), encoding="utf-8")
        assert cli.main([*inspect, str(expired)]) == 2
        output = capsys.readouterr()
        assert not output.out and message in output.err

    graph_path = delayed / "run.json"
    graph_record = json.loads(graph_path.read_bytes())
    original_attempt = graph_record["tool_runs"][0]
    for fields in (
        {"returncode": 0}, {"status": "bogus"}, {"result_sha256": "a" * 64},
        {"status": "succeeded", "result_sha256": True}, {"status": "succeeded", "result_sha256": "incomplete"},
    ):
        graph_record["tool_runs"][0] = {**original_attempt, **fields}
        graph_path.write_text(json.dumps(graph_record), encoding="utf-8")
        assert cli.main([*inspect, str(delayed)]) == 2
        output = capsys.readouterr()
        assert not output.out and "Invalid saved workflow tool attempt" in output.err
    assert len(list((state.root / "review-hotspots").iterdir())) == 1


@pytest.mark.parametrize("domain", ["pretraining", "posttraining"])
def test_source_bound_domain_input_preserves_complete_material_and_frozen_ancestors(source, review_manifest, tmp_path,
                                                                                  monkeypatch, capsys, domain):
    repository, _, options = source
    packet, destination = tmp_path / "packet", tmp_path / "source-input"
    receipt = review_packets.prepare(repository, destination=packet, **options)
    manifest = review_manifest(domain)
    originals = {str(path): path.read_bytes() for directory in (packet, Path(manifest["path"]))
                 for path in directory.rglob("*") if path.is_file()}
    selected = review_requests.prepare(packet, source_kind="local", source_sha256=receipt["packet_sha256"],
        manifest=Path(manifest["path"]), manifest_digest=manifest["digest"], instance="root/domain/review",
        destination=destination, max_prompt_bytes=1_000_000)
    frozen = workflows.inspect_input(destination, material=True)
    task = json.loads((destination / "task.txt").read_bytes())
    assert task["material"] == review_packets.read(packet, sha256=receipt["packet_sha256"])
    leaf = next(item for item in frozen["composition"]["instances"] if item["path"] == selected["instance"])
    assert leaf["ref"]["id"] == "fixture-" + domain + "-reviewer"
    skill, = (resource for resource in leaf["resources"] if resource["kind"] == "skill")
    assert skill["skill"]["name"] == "ergora-" + domain + "-reviewer"
    assert all(resource["text"] in frozen["prompt"] for resource in leaf["resources"])
    assert any(source["instance"] == "root" for resource in leaf["resources"] for source in resource["sources"])
    monkeypatch.setenv("PATH", "")
    unused_home = tmp_path / "unused-home"
    assert cli.main(["--home", str(unused_home), "run", "review", "verify-input", str(packet), "--source-kind", "local",
        "--source-sha256", receipt["packet_sha256"], "--input", str(destination),
        "--input-digest", selected["input_digest"], "--manifest-digest", manifest["digest"]]) == 0
    assert json.loads(capsys.readouterr().out)["input_digest"] == selected["input_digest"] and not unused_home.exists()
    for original in (packet, Path(manifest["path"])):
        with pytest.raises(ValueError, match="inside its immutable source or manifest"):
            review_requests.prepare(packet, source_kind="local", source_sha256=receipt["packet_sha256"],
                manifest=Path(manifest["path"]), manifest_digest=manifest["digest"], instance=selected["instance"],
                destination=original / "unwanted" / "input", max_prompt_bytes=1_000_000)
        assert not (original / "unwanted").exists()
    assert {name: Path(name).read_bytes() for name in originals} == originals
    # A different valid packet for the same commits is still a different original request.
    monkeypatch.undo()
    request = tmp_path / "different-request.md"
    request.write_text("A different original requirement.", encoding="utf-8")
    other = tmp_path / "other-packet"
    other_receipt = review_packets.prepare(repository, destination=other, **{**options, "requirements": request})
    with pytest.raises(ValueError, match="complete selected source or manifest identity"):
        review_requests.verify(destination, input_digest=selected["input_digest"], source=other,
            source_kind="local", source_sha256=other_receipt["packet_sha256"], manifest_digest=manifest["digest"])


@pytest.mark.parametrize("permission", [("read", ["definitions"]), ("shell", True)])
def test_source_bound_inputs_refuse_valid_templates_with_incompatible_permissions(source, restricted_input, tmp_path, permission):
    repository, _, options = source
    state, _, original_input = restricted_input(permission=permission)
    grant = workflows.inspect_input(original_input)["request"]["grant"]
    manifest = workflows.prepare_manifest(state.root, "structure-review", "1.0.0", grant, tmp_path / "restricted-manifest")
    packet = tmp_path / "packet"
    receipt = review_packets.prepare(repository, destination=packet, **options)
    destination = tmp_path / "denied"
    with pytest.raises(ValueError, match="read ceiling|read-only leaf"):
        review_requests.prepare(packet, source_kind="local", source_sha256=receipt["packet_sha256"],
            manifest=Path(manifest["path"]), manifest_digest=manifest["digest"], instance="root/review",
            destination=destination, max_prompt_bytes=1_000_000)
    assert not destination.exists()


def test_source_bound_inputs_refuse_a_different_manifest_used_during_preparation(source, review_manifest, tmp_path, monkeypatch):
    repository, _, options = source
    before, switched = review_manifest("pretraining"), review_manifest("posttraining")
    packet = tmp_path / "packet"
    receipt = review_packets.prepare(repository, destination=packet, **options)
    original = workflows.prepare_input_from_manifest

    def replace_manifest(manifest, *args, **kwargs):
        return original(Path(switched["path"]), *args, **kwargs)

    monkeypatch.setattr(workflows, "prepare_input_from_manifest", replace_manifest)
    destination = tmp_path / "changed-manifest"
    with pytest.raises(ValueError, match="manifest changed while preparing"):
        review_requests.prepare(packet, source_kind="local", source_sha256=receipt["packet_sha256"],
            manifest=Path(before["path"]), manifest_digest=before["digest"], instance="root/domain/review",
            destination=destination, max_prompt_bytes=1_000_000)
    assert not destination.exists()


def test_source_bound_input_does_not_skip_unexecuted_ancestor_dependencies(source, review_manifest, tmp_path):
    repository, _, options = source
    packet = tmp_path / "packet"
    receipt = review_packets.prepare(repository, destination=packet, **options)
    manifest = review_manifest("pretraining", after_general=True)
    destination = tmp_path / "not-executed"
    with pytest.raises(ValueError, match="direct root task"):
        review_requests.prepare(packet, source_kind="local", source_sha256=receipt["packet_sha256"],
            manifest=Path(manifest["path"]), manifest_digest=manifest["digest"], instance="root/domain/review",
            destination=destination, max_prompt_bytes=1_000_000)
    assert not destination.exists()


def test_source_bound_input_exceeding_full_prompt_capacity_is_not_truncated_or_published(source, review_manifest, tmp_path):
    repository, _, options = source
    packet = tmp_path / "packet"
    receipt = review_packets.prepare(repository, destination=packet, **options)
    manifest = review_manifest("pretraining")
    destination = tmp_path / "too-small"
    with pytest.raises(ValueError, match="Complete composition prompt exceeds"):
        review_requests.prepare(packet, source_kind="local", source_sha256=receipt["packet_sha256"],
            manifest=Path(manifest["path"]), manifest_digest=manifest["digest"], instance="root/domain/review",
            destination=destination, max_prompt_bytes=100)
    assert not destination.exists() and not list(tmp_path.glob(".review-input-*"))


@pytest.fixture
def reviewed_source(source, review_manifest, tmp_path, monkeypatch):
    repository, _, options = source
    state = State(tmp_path / "review-runs")
    projects.create(state, "demo", repository)

    def native(argv, cwd, output, timeout, stdin, env, **kwargs):
        run = run_inspection.runs(state, "demo")[0]
        path = run["input_request"]["instance"]
        response = "Original reply for " + path + ":\n````\nUnicode: \u0085\u2028\u2029\r\n" + "完整审查意见。" * 10000
        if path.count("/") == 1 and path.split("/")[-1] in {"architecture", "correctness", "code-quality", "test-quality"}:
            row = {"axis": "correctness", "file": "src/train.py", "line": 1, "severity": "P1",
                   "trigger": "Empty batch reaches division", "summary": "Zero divisor", "fix": "Guard empty batch"}
            rows = [row] if path == "root/correctness" and decision != "approve" else []
            response = json.dumps({"findings": rows, "evidence": [response], "limitations": []}, ensure_ascii=False, indent=2)
        result = {"summary": path, "artifacts": {"response": response},
                  "decision": decision if path in ("root/domain/review", "root/correctness") else "approve"}
        Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps(result), encoding="utf-8")
        output.mkdir()
        return {"status": "succeeded", "returncode": 0, "output": str(output)}

    monkeypatch.setattr(processes, "run", native)
    decision = "request-changes"

    def build(domain="pretraining", domain_decision="request-changes"):
        nonlocal decision
        decision = domain_decision
        packet = tmp_path / "report-packet"
        receipt = review_packets.prepare(repository, destination=packet, **options)
        manifest = review_manifest(domain)
        graph = workflows.inspect_manifest(Path(manifest["path"]), material=True)["composition"]
        selections = {}
        for number, leaf in enumerate(item for item in graph["instances"] if item["kind"] == "agent"):
            directory = tmp_path / ("report-input-" + str(number))
            review_requests.prepare(packet, source_kind="local", source_sha256=receipt["packet_sha256"],
                manifest=Path(manifest["path"]), manifest_digest=manifest["digest"], instance=leaf["path"],
                destination=directory, max_prompt_bytes=1_000_000)
            run = agent_runs.run_input(
                state, "demo", directory, mode="text-only", backend="codex", model="gpt-6.2-astra", effort="xhigh",
                allow_provider_switch=True, reason="Explicit fixture backend",
            )
            assert run["status"] == "succeeded"
            selections[leaf["path"]] = run["id"]
        return state, packet, {"source_kind": "local", "source_sha256": receipt["packet_sha256"],
            "manifest": Path(manifest["path"]), "manifest_digest": manifest["digest"], "runs": selections}

    return build


@pytest.mark.parametrize("domain,decision", [("pretraining", "request-changes"), ("posttraining", "request-changes"),
                                            ("pretraining", "approve"), ("engineering", "request-changes")])
def test_complete_review_report_retains_each_original_and_minority_without_redispatch(reviewed_source, tmp_path,
                                                                                    monkeypatch, capsys, domain, decision):
    state, packet, options = reviewed_source(domain, decision)
    with state.connect() as db:
        before = list(db.iterdump())
    originals = {str(p): p.read_bytes() for directory in (packet, options["manifest"], state.root / "runs")
                 for p in directory.rglob("*") if p.is_file()}
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(agent_backends, "for_binding", lambda *a, **k: pytest.fail("Report must not readmit a backend"))
    monkeypatch.setattr(agents, "invoke", lambda *a, **k: pytest.fail("Report must not redispatch"))
    observed = review_requests.report(state, "demo", packet, **options)
    count = len(options["runs"])
    assert observed["coverage"] == {"expected": count, "selected": count, "verified": count, "completed": count, "complete": True}
    assert observed["decision"] == decision and not observed["formal_execution_authorized"]
    opposed = "root/correctness" if domain == "engineering" else "root/domain/review"
    assert observed["request_changes"] == ([opposed] if decision == "request-changes" else [])
    for branch in observed["branches"]:
        original = branch["observation"]
        assert original["result"]["bytes"] > 65536 and original["run"]["id"] == options["runs"][branch["instance"]]
        assert original["run"]["binding"]["tool"] == "codex" and branch["agent"]["specialties"]
        assert original["input"]["composition"] == observed["manifest"]["composition"]
        assert original["result"]["document"]["summary"] == branch["instance"]
    mapping = tmp_path / "runs.json"
    mapping.write_text(json.dumps(options["runs"]), encoding="utf-8")
    argv = ["--home", str(state.root), "run", "review", "report", "demo", str(packet), "--source-kind", "local",
            "--source-sha256", options["source_sha256"], "--manifest", str(options["manifest"]),
            "--manifest-digest", options["manifest_digest"], "--runs", str(mapping)]
    assert cli.main(argv) == 0 and json.loads(capsys.readouterr().out) == observed
    assert cli.main([*argv, "--format", "markdown"]) == 0
    rendered = capsys.readouterr().out
    assert "Decision: " + decision in rendered and ("````" if domain == "engineering" else "    ````") in rendered
    encoded = rendered.split("## Complete source and original observations\n\n", 1)[1]
    recovered = "\n".join(line[4:] for line in encoded.split("\n") if line.startswith("    "))
    assert json.loads(recovered) == observed
    for branch in observed["branches"]:
        response = branch["observation"]["result"]["document"]["artifacts"]["response"]
        assert all("    " + line in rendered for line in response.replace("\r\n", "\n").replace("\r", "\n").split("\n"))
    with state.connect() as db:
        assert list(db.iterdump()) == before
    assert {name: Path(name).read_bytes() for name in originals} == originals


@pytest.mark.parametrize("expected,fault", [
    ("confirmed", None), ("disproved", None), ("inconclusive", None),
    ("confirmed", "selector"), ("confirmed", "reason"), ("confirmed", "binding"), ("confirmed", "recipe"),
    ("confirmed", "unknown-run"), ("confirmed", "unsupported-mode"), ("confirmed", "saved-unicode"),
], ids=["confirmed", "disproved", "inconclusive", "invalid-selector", "invalid-reason", "invalid-binding", "same-recipe",
        "unknown-validator-run", "unsupported-saved-mode", "malformed-saved-unicode"])
def test_finding_validation_binds_one_original_reply_to_a_cpu_case(expected, fault, review_manifest, tmp_path, monkeypatch, capsys):
    def call(*arguments, exit_code=0):
        assert cli.main(["--home", str(state.root), *map(str, arguments)]) == exit_code
        output = capsys.readouterr()
        if exit_code:
            return output.err
        return json.loads(output.out)

    def save(path, value):
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        return path

    examples = Path(__file__).resolve().parents[1] / "examples" / "review" / "training_domains.py"
    oracle_directory = tmp_path / "oracles"
    example = runpy.run_path(str(examples))["build"](oracle_directory, "pretraining")
    root = oracle_directory / "pretraining"
    repository = root / "source"
    assert example["values"] == pytest.approx({"base": 7.5, "regression": 16 / 3, "valid": 7.5})
    case = "regression" if expected == "confirmed" else "valid"
    receipt = example["packets"][case]
    if expected == "inconclusive":
        receipt = review_packets.prepare(repository, repository_id="example/pretraining", base=example["base"],
            head=example["valid"], requirements=root / "request.md", context_paths=["loss.py", "config.json"],
            destination=root / "missing-caller")
    source = receipt["directory"]
    state = State(tmp_path / "finding-state")
    projects.create(state, "demo", repository)

    agent = tmp_path / "validator-agent"
    agent.mkdir()
    instructions = b"Independently validate the selected finding using only the supplied task.\n"
    (agent / "instructions.md").write_bytes(instructions)
    save(agent / "agent.json", {"schema_version": 1, "id": "finding-inspector", "version": "1.0.0",
        "description": "Check the selected finding", "roles": ["inspector", "reviewer"], "specialties": ["finding-validation"],
        "backend": {"tool": "codex"}, "resources": [{"id": "finding-instructions", "kind": "instructions",
            "path": "instructions.md", "sha256": hashlib.sha256(instructions).hexdigest()}]})
    imported = call("workflow", "agents", "import", agent)
    policy = {"read": ["workspace", "definitions"], "write": [], "shell": False, "network": []}
    limits = {"depth": 2, "instances": 4, "concurrency": 1, "material_bytes": 8192}
    workflow = tmp_path / "validator-workflow"
    workflow.mkdir()
    save(workflow / "workflow.json", {"schema_version": 1, "id": "finding-validation", "version": "1.0.0",
        "description": "One independent inspector", "resources": [], "permissions": policy, "limits": limits,
        "inputs": ["task"], "outputs": {"result": {"node": "inspect", "output": "result"}},
        "nodes": [{"id": "inspect", "ref": {"kind": "agent", "id": "finding-inspector", "version": "1.0.0",
            "digest": imported["digest"]}, "role": "inspector", "depends_on": [],
            "inputs": {"task": {"input": "task"}}, "permissions": policy}]})
    call("workflow", "import", workflow)
    grant = save(tmp_path / "grant.json", {"schema_version": 1, "permissions": policy, "limits": limits})
    validator = call("workflow", "prepare-manifest", "finding-validation", "1.0.0",
                     "--grant", grant, "--directory", tmp_path / "validator")
    validator_scope = ["--validator-manifest", validator["path"], "--validator-manifest-digest", validator["digest"]]
    if fault == "recipe":
        recipe = json.loads((workflow / "workflow.json").read_bytes())
        recipe["id"] = "same-recipe-review"
        recipe["nodes"][0]["role"] = "reviewer"
        recipe["nodes"][0]["review_requirement"] = "required"
        call("workflow", "import", save(workflow / "workflow.json", recipe).parent)
        manifest = call("workflow", "prepare-manifest", recipe["id"], "1.0.0",
                        "--grant", grant, "--directory", tmp_path / "same-recipe-review")
        instance = "root/inspect"
    else:
        manifest = review_manifest("pretraining")
        instance = "root/domain/review"
    scope = ["--source-kind", "local", "--source-sha256", receipt["packet_sha256"],
             "--manifest", manifest["path"], "--manifest-digest", manifest["digest"]]
    exercise_r1_controls = expected == "confirmed" and fault is None

    claim = ("The head caller reweights the selected tokens before invoking objective." if expected == "inconclusive"
             else "The head's reduction changes the equally weighted all-token mean.")
    prefix, quote = "审查结果\r\n", "发现：" + claim
    original_reply = prefix + quote + "\r\n\r\nThe original evidence and remaining scope are retained."
    calls = []
    invalid_citation = False

    def native(argv, cwd, output, timeout, stdin, env, **kwargs):
        task = json.loads(stdin.rsplit("Operator supplied task:\n", 1)[1])
        calls.append(task["kind"])
        if task["kind"] == "source-bound-advisory-review":
            result = {"summary": "Original review", "decision": "request-changes", "artifacts": {"response": original_reply}}
        else:
            assert task["kind"] == "source-bound-finding-validation"
            assert task["finding"] == prepared["finding"]
            assert task["material"] == review_packets.read(Path(source), sha256=receipt["packet_sha256"])
            packet = task["material"]["packet"]
            files, blobs = packet["source"]["head"]["files"], packet["source"]["blobs"]
            if "run.py" not in files:
                reply = {"verdict": "inconclusive", "reason": "The original caller run.py is absent.", "evidence": []}
            else:
                batches = json.loads(blobs[files["config.json"]["git_object"]]["text"])["batches"]
                code = blobs[files["loss.py"]["git_object"]]["text"]
                if "sum(sum(batch) / len(batch) for batch in batches) / len(batches)" in code:
                    value = sum(sum(batch) / len(batch) for batch in batches) / len(batches)
                else:
                    assert "sum(sum(batch) for batch in batches) / sum(len(batch) for batch in batches)" in code
                    value = sum(sum(batch) for batch in batches) / sum(len(batch) for batch in batches)
                reply = {"verdict": "disproved" if value == 7.5 else "confirmed",
                         "reason": f"The selected source computes {value} with an all-token oracle of 7.5. 🧪",
                         "evidence": [{"side": "head", "path": "loss.py",
                                       "start_line": 4 if invalid_citation else 3, "end_line": 4 if invalid_citation else 3}]}
            if fault == "reason":
                reply["reason"] = "\ud800"
            result = {"summary": "Independent finding validation", "artifacts": {"response": json.dumps(reply)}}
        Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps(result), encoding="utf-8")
        output.mkdir()
        return {"status": "succeeded", "returncode": 0, "output": str(output)}

    monkeypatch.setattr(processes, "run", native)
    original = call("run", "review", "prepare-input", source, *scope, "--instance", instance,
                    "--directory", tmp_path / "original", "--max-prompt-bytes", 1000000)
    review_run = call("workflow", "run-input", "demo", original["path"], "--mode", "text-only", "--input-digest", original["input_digest"])
    selector = {"instance": instance, "run_id": review_run["id"], "result_sha256": review_run["result_sha256"],
                "response_span": [len(prefix.encode()), len((prefix + quote).encode())]}
    finding = save(tmp_path / "finding.json", selector)
    prepare_args = ["run", "review", "prepare-finding", "demo", source, *scope, *validator_scope,
                    "--directory", tmp_path / "prepared-validator", "--max-prompt-bytes", 1000000]
    if exercise_r1_controls:
        split = {**selector, "response_span": [selector["response_span"][0] + 1, selector["response_span"][1]]}
        error = call(*prepare_args, "--finding", save(tmp_path / "split.json", split), exit_code=2)
        assert "splits a UTF-8 character" in error
        assert not (tmp_path / "prepared-validator").exists()
    target = {**selector, "quote": quote, "project": "demo",
        "input_digest": original["input_digest"], "source_kind": "local", "source_sha256": receipt["packet_sha256"],
        "head": example[case], "manifest_digest": manifest["digest"]}
    if fault == "recipe":
        prepare_exit = cli.main(["--home", str(state.root), *map(str, prepare_args), "--finding", str(finding)])
        prepare_error = capsys.readouterr().err
        material = review_packets.read(Path(source), sha256=receipt["packet_sha256"])
        task = tmp_path / "same-recipe-task.json"
        task.write_bytes(review_requests._finding_task(material, target, validator["digest"]))
        forced = call("workflow", "prepare-from-manifest", validator["path"], "root/inspect", "--task", task,
                      "--directory", tmp_path / "forced-validator", "--max-prompt-bytes", 1000000)
        prepared = {"finding": target, "path": forced["path"], "input_digest": forced["digest"]}
    else:
        prepared = call(*prepare_args, "--finding", finding)
        assert prepared["finding"] == target
        assert prepared["execution_authorized"] is False and prepared["instance"] == "root/inspect"
    validation_args = ["workflow", "run-input", "demo", prepared["path"], "--mode", "text-only", "--model", "fixture-selected", "--input-digest"]
    if exercise_r1_controls:
        assert "explicitly selected digest" in call(*validation_args, "0" * 64, exit_code=2)
        assert len(calls) == 1 and len(run_inspection.runs(state, "demo")) == 1
    admission = call("workflow", "check-input", "demo", prepared["path"], "--mode", "text-only", "--input-digest", prepared["input_digest"])
    assert admission["role"] == "inspector" and admission["policy"]["mode"] == "text-only"
    validation_run = call(*validation_args, prepared["input_digest"])
    assert validation_run["binding"] == {"tool": "codex", "model": "fixture-selected"}
    assert validation_run["requested_binding"] == {"tool": "codex"}
    selected = {"finding": selector, "validator_manifest": validator["path"], "validator_manifest_digest": validator["digest"],
                "input_digest": prepared["input_digest"], "run_id": validation_run["id"]}
    if exercise_r1_controls:
        invalid_citation = True
        malformed = call(*validation_args, prepared["input_digest"])
        assert malformed["status"] == "succeeded"
        another = example["packets"]["valid"]
        another_scope = scope.copy()
        another_scope[3] = another["packet_sha256"]
        another_input = call("run", "review", "prepare-input", another["directory"], *another_scope, "--instance", instance,
                             "--directory", tmp_path / "another-original", "--max-prompt-bytes", 1000000)
        another_run = call("workflow", "run-input", "demo", another_input["path"], "--mode", "text-only")
        assert another_run["result_sha256"] == review_run["result_sha256"]
    assert calls == ["source-bound-advisory-review", "source-bound-finding-validation"] + (
        ["source-bound-finding-validation", "source-bound-advisory-review"] if exercise_r1_controls else [])

    originals = {path: path.read_bytes() for path in (state.root / "runs").rglob("*") if path.is_file()}
    before_runs = run_inspection.runs(state, "demo")
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(agent_backends, "for_binding", lambda *a, **k: pytest.fail("Report must not readmit a backend"))
    monkeypatch.setattr(processes, "run", lambda *a, **k: pytest.fail("Report must not invoke"))
    runs = save(tmp_path / "runs.json", {instance: review_run["id"]})
    args = ["run", "review", "report", "demo", source, *scope, "--runs", runs]
    base = call(*args)
    assert base["decision"] == ("request-changes" if fault == "recipe" else "incomplete")
    assert base["request_changes"] == [instance]
    selection = save(tmp_path / "validation.json", selected)

    def invalid_report(error, *, raw_available=True, quote_available=True):
        for output_format in ("json", "markdown"):
            options = [*args, "--finding-validation", selection, "--format", output_format]
            if output_format == "json":
                document = call(*options)
            else:
                assert cli.main(["--home", str(state.root), *map(str, options)]) == 0
                rendered = capsys.readouterr().out
                assert "## Finding validation\n\nStatus: incomplete" in rendered
                encoded = rendered.split("## Complete source and original observations\n\n", 1)[1]
                document = json.loads("\n".join(line[4:] for line in encoded.split("\n") if line.startswith("    ")))
            validation = document.pop("finding_validation")
            assert document == base
            assert validation["status"] == "incomplete" and validation["verdict"] is None
            assert error in validation["error"]
            if quote_available:
                assert validation["finding"]["quote"] == quote
            if raw_available:
                raw = validation["observation"]["result"]
                assert raw["available"] and raw["sha256"] == validation_run["result_sha256"]
                assert raw["document"] == json.loads((state.root / "runs" / validation_run["id"] / "result.json").read_bytes())

    if fault == "selector":
        save(selection, {**selected, "finding": {**selector, "response_span": [-1, 1]}})
        invalid_report("nonempty half-open UTF-8 byte range", quote_available=False)
        selection.write_text("{", encoding="utf-8")
        invalid_report("Expecting property name", raw_available=False, quote_available=False)
    elif fault == "reason":
        invalid_report("valid UTF-8 text")
    elif fault == "unknown-run":
        save(selection, {**selected, "run_id": "unknown-validation"})
        invalid_report("Unknown agent run", raw_available=False)
    elif fault in ("binding", "unsupported-mode", "saved-unicode"):
        if fault == "binding":
            alternatives = [
                ({}, "validation run backend binding"),
                ({"binding": {"tool": "codex", "reasoning_effort": 42}}, "validation run backend binding"),
                ({"binding": validation_run["binding"], "requested_binding": {"tool": "codex", "model": "other"}},
                 "requested binding differs"),
            ]
        elif fault == "unsupported-mode":
            alternatives = [({"binding": {"tool": "command", "argv": ["must-not-run"], "protocol": "stage-json",
                            "capabilities": ["baseline-inspection", "repository-read"]}}, "does not support recorded text-only mode")]
        else:
            alternatives = [({"binding": {"tool": "codex", "model": "\ud800"}}, "saved validation observation")]
        with state.connect() as db:
            saved = db.execute("SELECT document FROM agent_runs WHERE id=?", (validation_run["id"],)).fetchone()[0]
        try:
            for changed, error in alternatives:
                record = json.loads(saved)
                del record["binding"]
                record.update(changed)
                encoded = json.dumps(record)
                with state.connect() as db:
                    db.execute("UPDATE agent_runs SET document=? WHERE id=?", (encoded, validation_run["id"]))
                invalid_report(error)
                with state.connect() as db:
                    assert db.execute("SELECT document FROM agent_runs WHERE id=?", (validation_run["id"],)).fetchone()[0] == encoded
        finally:
            with state.connect() as db:
                db.execute("UPDATE agent_runs SET document=? WHERE id=?", (saved, validation_run["id"]))
        assert call(*args, "--finding-validation", selection)["finding_validation"]["verdict"] == "confirmed"
    elif fault == "recipe":
        invalid_report("different frozen Agent definition")
        assert prepare_exit == 2 and "different frozen Agent definition" in prepare_error
    if fault is not None:
        assert run_inspection.runs(state, "demo") == before_runs
        assert {path: path.read_bytes() for path in originals} == originals
        return

    report = call(*args, "--finding-validation", selection)
    finding_report = report.pop("finding_validation")
    assert report == base
    assert finding_report["status"] == "completed" and finding_report["verdict"] == expected
    assert finding_report["finding"]["quote"] == quote
    assert finding_report["observation"]["run"]["id"] == validation_run["id"]
    if expected != "inconclusive":
        assert finding_report["evidence"][0]["commit"] == example[case]
        assert finding_report["reason"].endswith("🧪")
    else:
        assert finding_report["evidence"] == [] and "run.py" in finding_report["reason"]
    if exercise_r1_controls:
        different_span = {**selector, "response_span": [selector["response_span"][0], len(original_reply.encode())]}
        for replacement, error in (
            ({"finding": different_span}, "selected validator"),
            ({"run_id": malformed["id"]}, "outside its selected blob"),
            ({"run_id": "unknown-validation"}, "Unknown agent run"),
        ):
            invalid = call(*args, "--finding-validation", save(selection, {**selected, **replacement}))
            finding_report = invalid.pop("finding_validation")
            assert invalid == base and finding_report["verdict"] is None
            assert finding_report["status"] == "incomplete" and error in finding_report["error"]
        other_selection = {**selected, "finding": {**selector, "run_id": another_run["id"]}}
        moved = call("run", "review", "report", "demo", another["directory"], *another_scope,
                     "--runs", save(tmp_path / "another-runs.json", {instance: another_run["id"]}),
                     "--finding-validation", save(selection, other_selection))
        assert moved["coverage"]["completed"] == 1 and moved["request_changes"] == [instance]
        mismatch = moved["finding_validation"]
        assert mismatch["finding"]["head"] == example["valid"] and mismatch["verdict"] is None
        assert "selected validator" in mismatch["error"]
        save(selection, selected)
        argv = ["--home", str(state.root), *map(str, args), "--finding-validation", str(selection), "--format", "markdown"]
        assert cli.main(argv) == 0
        validation_section = capsys.readouterr().out.split("## Finding validation\n", 1)[1]
        assert "    " + quote in validation_section
    assert run_inspection.runs(state, "demo") == before_runs
    assert {path: path.read_bytes() for path in originals} == originals


def test_review_report_keeps_original_unfinished_states_separate_from_evidence_and_opinion(reviewed_source):
    state, packet, options = reviewed_source()
    run_id = options["runs"]["root/general/structure/review"]
    for status in ("failed", "running", "preparing", "unknown"):
        with state.connect() as db:
            run = json.loads(db.execute("SELECT document FROM agent_runs WHERE id=?", (run_id,)).fetchone()[0])
            run["status"] = status
            db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(run), run_id))
        observed = review_requests.report(state, "demo", packet, **options)
        branch = next(item for item in observed["branches"] if item["run_id"] == run_id)
        assert branch["verified"] and not branch["completed"] and branch["observation"]["run"] == run
        assert observed["coverage"]["verified"] == 4 and observed["coverage"]["completed"] == 3
        assert observed["decision"] == "incomplete" and observed["request_changes"] == ["root/domain/review"]


@pytest.mark.parametrize("fault", ["missing", "unknown", "invalid-id", "wrong-instance", "bad-result", "nonfinite-result", "nonfinite-record", "nested-result",
                                   "missing-input", "capacity"])
def test_review_report_preserves_other_branches_and_raw_results_when_one_selection_is_unverifiable(reviewed_source, fault):
    state, packet, options = reviewed_source()
    path = "root/general/structure/review"
    run_id = options["runs"][path]
    if fault == "missing":
        del options["runs"][path]
    elif fault == "unknown":
        options["runs"][path] = "not-a-saved-run"
    elif fault == "invalid-id":
        options["runs"][path] = 'not-a-run\n<img src=x onerror=alert(1)>\r<script>alert(1)</script>'
    elif fault == "wrong-instance":
        other = "root/general/correctness/review"
        options["runs"][path], options["runs"][other] = options["runs"][other], run_id
    elif fault == "missing-input":
        (state.root / "runs" / (run_id + ".input") / "task.txt").unlink()
    elif fault == "nonfinite-record":
        with state.connect() as db:
            run = json.loads(db.execute("SELECT document FROM agent_runs WHERE id=?", (run_id,)).fetchone()[0])
            run["reported_detail"] = float("nan")
            db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(run), run_id))
    elif fault in ("bad-result", "nonfinite-result", "nested-result"):
        raw = (b'{"decision":"approve","artifacts":{"response":NaN},"summary":"Non-finite result"}'
               if fault == "nonfinite-result" else
               b'{"extra":' + b'[' * 990 + b'0' + b']' * 990 + b'}' if fault == "nested-result" else
               json.dumps({"decision": "approve", "artifacts": {}, "summary": "No required response"}).encode())
        (state.root / "runs" / run_id / "result.json").write_bytes(raw)
        (state.root / "runs" / (run_id + ".protocol") / "schema.json").write_text("{}", encoding="utf-8")
        with state.connect() as db:
            run = json.loads(db.execute("SELECT document FROM agent_runs WHERE id=?", (run_id,)).fetchone()[0])
            run["result_sha256"] = hashlib.sha256(raw).hexdigest()
            db.execute("UPDATE agent_runs SET document=? WHERE id=?", (json.dumps(run), run_id))
    else:
        options["max_result_bytes"] = 1
    observed = review_requests.report(state, "demo", packet, **options)
    branch = next(item for item in observed["branches"] if item["instance"] == path)
    assert not branch["verified"] and branch["error"] and observed["decision"] == "incomplete"
    if fault != "capacity":
        domain = next(item for item in observed["branches"] if item["instance"] == "root/domain/review")
        assert domain["completed"] and observed["request_changes"] == ["root/domain/review"]
    if fault in ("wrong-instance", "bad-result", "missing-input"):
        assert branch["observation"]["result"]["available"]
    if fault == "invalid-id":
        rendered = review_requests.markdown(observed)
        assert all(line.startswith("    ") for line in rendered.split("\n") if "<img" in line or "<script" in line)
    if fault in ("nonfinite-result", "nested-result"):
        rendered = review_requests.markdown(observed)
        assert "root/domain/review" in rendered and not branch["observation"]["result"]["available"]


@pytest.mark.parametrize("fault", ["source", "manifest", "duplicate-run", "unknown-instance"])
def test_review_report_rejects_ambiguous_selection_instead_of_silently_changing_scope(source, review_manifest, tmp_path, fault):
    repository, _, original = source
    state = State(tmp_path / "report-state")
    projects.create(state, "demo", repository)
    packet = tmp_path / "report-packet"
    receipt = review_packets.prepare(repository, destination=packet, **original)
    manifest = review_manifest("pretraining")
    options = {"source_kind": "local", "source_sha256": receipt["packet_sha256"],
               "manifest": Path(manifest["path"]), "manifest_digest": manifest["digest"],
               "runs": {"root/domain/review": "domain", "root/general/structure/review": "structure"}}
    if fault == "source":
        options["source_sha256"] = "0" * 64
    elif fault == "manifest":
        options["manifest_digest"] = "0" * 64
    elif fault == "duplicate-run":
        options["runs"]["root/general/structure/review"] = options["runs"]["root/domain/review"]
    else:
        options["runs"]["root/not-declared"] = "not-a-run"
    with pytest.raises(ValueError):
        review_requests.report(state, "demo", packet, **options)


@pytest.mark.parametrize("changed", ["source", "manifest"])
def test_review_report_does_not_attribute_valid_original_runs_to_a_different_valid_source_or_manifest(
        reviewed_source, source, review_manifest, tmp_path, changed):
    state, packet, options = reviewed_source()
    if changed == "source":
        repository, _, original = source
        request = tmp_path / "other-request.md"
        request.write_text("A different complete original requirement", encoding="utf-8")
        packet = tmp_path / "other-source"
        receipt = review_packets.prepare(repository, destination=packet, **{**original, "requirements": request})
        options["source_sha256"] = receipt["packet_sha256"]
    else:
        manifest = review_manifest("posttraining")
        options.update(manifest=Path(manifest["path"]), manifest_digest=manifest["digest"])
    observed = review_requests.report(state, "demo", packet, **options)
    assert observed["decision"] == "incomplete" and observed["coverage"]["verified"] == 0
    assert observed["request_changes"] == []
    for branch in observed["branches"]:
        assert branch["error"] and not branch["verified"]
        assert all(branch["observation"][name]["available"] for name in ("input", "prompt", "result"))


def test_complete_diverged_sources_ignore_worktree_and_survive_repository_removal(source, tmp_path):
    repository, anchor, options = source
    (repository / "src/train.py").write_text("uncommitted content")
    (repository / "AGENTS.md").write_text("uncommitted instructions")
    (repository / "untracked.txt").write_text("untracked")
    destination = tmp_path / "review"
    result = review_packets.prepare(repository, destination=destination, **options)
    material = review_packets.read(destination, sha256=result["packet_sha256"])
    packet = material["packet"]
    assert packet["repository"] == {"id": options["repository_id"], "object_format": "sha1",
        "base": options["base"], "head": options["head"], "diff_base": anchor, "comparison": "merge-base"}
    assert [(item["path"], item["status"]) for item in packet["changes"]] == [
        ("src/deleted.py", "D"), ("src/old.py", "D"), ("src/renamed.py", "A"), ("src/train.py", "M")]
    assert packet["requirements"]["text"].encode() == options["requirements"].read_bytes()
    assert packet["evidence"][0]["text"].encode() == options["evidence"][0].read_bytes()
    source_material = packet["source"]
    for label in ("base", "diff_base", "head"):
        files = source_material[label]["files"]
        assert {"AGENTS.md", "src/AGENTS.md", "caller.py", "config.toml"} <= files.keys()
        for path, file in files.items():
            assert source_material["blobs"][file["git_object"]]["text"].encode() == git(
                repository, "cat-file", "blob", source_material[label]["commit"] + ":" + path)
    old_oid = source_material["diff_base"]["files"]["src/old.py"]["git_object"]
    assert old_oid == source_material["head"]["files"]["src/renamed.py"]["git_object"]
    assert "uncommitted" not in json.dumps(packet) and "untracked.txt" not in source_material["scope"]
    direct = review_packets.prepare(repository, destination=tmp_path / "direct", comparison="base", **options)
    assert direct["repository"]["diff_base"] == options["base"] and direct["changes"] == result["changes"] + 1
    # Git creates read-only loose objects; Windows requires writable files for deletion.
    for object_file in (repository / ".git/objects").rglob("*"):
        if object_file.is_file():
            object_file.chmod(0o600)
    shutil.rmtree(repository)
    assert review_packets.verify(destination, sha256=result["packet_sha256"]) == {key: value for key, value in result.items()
                                                                            if key != "directory"}


def test_cli_is_state_free_and_publication_never_replaces_an_existing_directory(source, tmp_path):
    repository, _, options = source
    destination, home = tmp_path / "packet", tmp_path / "unused-home"
    command = [sys.executable, "-m", "ergora", "--home", str(home), "run", "review"]
    prepared = subprocess.run([*command, "prepare", str(repository), "--base", options["base"][:9], "--head", options["head"][:8],
        "--repository-id", options["repository_id"], "--requirements", str(options["requirements"]),
        "--directory", str(destination), "--context", "caller.py"], capture_output=True, text=True)
    assert prepared.returncode == 0, prepared.stderr
    digest = json.loads(prepared.stdout)["packet_sha256"]
    assert json.loads(prepared.stdout)["repository"]["head"] == options["head"]
    environment = dict(os.environ, PATH="")
    for operation in ("verify", "read"):
        result = subprocess.run([*command, operation, str(destination), "--sha256", digest],
                                env=environment, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["packet_sha256"] == digest
    assert not home.exists()
    original = (destination / "packet.json").read_bytes()
    with pytest.raises(OSError):
        review_packets.prepare(repository, destination=destination, **options)
    assert (destination / "packet.json").read_bytes() == original
    empty = tmp_path / "already-empty"
    empty.mkdir()
    with pytest.raises(OSError):
        review_packets.prepare(repository, destination=empty, **options)
    assert list(empty.iterdir()) == []
    with pytest.raises(ValueError, match="expected SHA256"):
        review_packets.verify(destination, sha256="0" * 64)


def test_git_environment_replacements_and_executable_repository_configuration_are_ignored(source, tmp_path, monkeypatch):
    repository, anchor, options = source
    marker, helper = tmp_path / "executed", tmp_path / "forbidden.py"
    helper.write_text(f"from pathlib import Path\nPath({str(marker)!r}).write_text('executed')\n")
    command = f'"{Path(sys.executable).as_posix()}" "{helper.as_posix()}"'
    for key in ("diff.external", "diff.probe.textconv", "filter.probe.clean", "filter.probe.smudge"):
        git(repository, "config", key, command)
    (repository / ".git/info/attributes").write_text("* diff=probe filter=probe\n")
    git(repository, "replace", anchor, options["head"])
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "unrelated"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "diff.external")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", command)
    result = review_packets.prepare(repository, destination=tmp_path / "safe", **options)
    assert result["repository"]["diff_base"] == anchor
    packet = review_packets.read(tmp_path / "safe")["packet"]
    assert "VALUE = 1" in packet["source"]["diff"] and "VALUE = 2" in packet["source"]["diff"]
    assert not marker.exists()


@pytest.mark.parametrize("kind", ["binary", "non-utf8", "lfs", "symlink", "gitlink"])
def test_unsupported_source_rejects_the_whole_packet_with_known_uncovered_paths(source, tmp_path, kind):
    repository, _, options = source
    content = {"binary": b"zero\0byte", "non-utf8": b"\xff", "lfs": (
        b"version https://git-lfs.github.com/spec/v1\n" + b"oid sha256:" + b"0" * 64 + b"\nsize 20\n"),
        "symlink": b"elsewhere"}
    if kind == "gitlink":
        oid, mode = options["head"], "160000"
    else:
        oid = git(repository, "hash-object", "-w", "--stdin", input=content[kind]).decode().strip()
        mode = "120000" if kind == "symlink" else "100644"
    git(repository, "update-index", "--add", "--cacheinfo", mode, oid, "unsupported")
    options["head"] = commit(repository, "unsupported material")
    destination = tmp_path / "unsupported-packet"
    with pytest.raises(ValueError, match="no coverage claimed.*unsupported"):
        review_packets.prepare(repository, destination=destination, **options)
    assert not destination.exists()


def test_unchanged_ancestor_agents_symlink_is_skipped_while_changed_or_context_symlink_fails_closed(source, tmp_path):
    repository, _, options = source
    (repository / "CLAUDE.md").write_text("Repo rules.\n", encoding="utf-8")
    git(repository, "add", "CLAUDE.md")
    oid = git(repository, "hash-object", "-w", "--stdin", input=b"CLAUDE.md").decode().strip()
    git(repository, "update-index", "--add", "--cacheinfo", "120000", oid, "AGENTS.md")
    base = commit(repository, "add symlinked AGENTS.md")
    (repository / "src/train.py").write_text("VALUE = 3\n", encoding="utf-8")
    git(repository, "add", "src/train.py")
    head = commit(repository, "update train.py")

    destination = tmp_path / "symlink-agents-ok"
    result = review_packets.prepare(
        repository,
        destination=destination,
        **{**options, "base": base, "head": head, "context_paths": ["CLAUDE.md"]},
    )
    packet = review_packets.read(destination, sha256=result["packet_sha256"])["packet"]
    assert "AGENTS.md" in packet["source"]["scope"]
    assert "AGENTS.md" not in packet["source"]["head"]["files"]
    assert "CLAUDE.md" in packet["source"]["head"]["files"]

    # Explicit --context on a symlink must still fail closed.
    with pytest.raises(ValueError, match="ordinary Git file: AGENTS.md"):
        review_packets.prepare(
            repository,
            destination=tmp_path / "explicit-context-symlink",
            **{**options, "base": base, "head": head, "context_paths": ["AGENTS.md"]},
        )

    # Modifying a symlinked AGENTS.md in the diff must still fail closed.
    oid2 = git(repository, "hash-object", "-w", "--stdin", input=b"OTHER.md").decode().strip()
    git(repository, "update-index", "--cacheinfo", "120000", oid2, "AGENTS.md")
    changed_head = commit(repository, "repoint AGENTS.md symlink")
    with pytest.raises(ValueError, match="ordinary Git file: AGENTS.md"):
        review_packets.prepare(
            repository,
            destination=tmp_path / "changed-agents-symlink",
            **{**options, "base": base, "head": changed_head},
        )

    # A symlink-to-regular transition on base (base != diff_base in merge-base mode) must fail closed.
    git(repository, "checkout", "-q", "-f", "-B", "base-regular", base)
    git(repository, "rm", "-q", "AGENTS.md")
    (repository / "AGENTS.md").write_text("Regular instructions on base.\n", encoding="utf-8")
    git(repository, "add", "AGENTS.md")
    base_with_regular = commit(repository, "replace AGENTS.md symlink with regular file on base")
    with pytest.raises(ValueError, match="ordinary Git file: AGENTS.md"):
        review_packets.prepare(
            repository,
            destination=tmp_path / "base-transition-fail",
            **{**options, "base": base_with_regular, "head": head, "comparison": "merge-base"},
        )

    # A gitlink (160000) or directory at AGENTS.md must still fail closed.
    git(repository, "checkout", "-q", "-f", "-B", "gitlink-agents", base)
    git(repository, "rm", "-q", "AGENTS.md")
    git(repository, "update-index", "--add", "--cacheinfo", "160000", base, "AGENTS.md")
    gitlink_base = commit(repository, "gitlink AGENTS.md")
    (repository / "src/train.py").write_text("VALUE = 4\n", encoding="utf-8")
    git(repository, "add", "src/train.py")
    gitlink_head = commit(repository, "change train under gitlink AGENTS.md")
    with pytest.raises(ValueError, match="ordinary Git file: AGENTS.md"):
        review_packets.prepare(
            repository,
            destination=tmp_path / "gitlink-agents-fail",
            **{**options, "base": gitlink_base, "head": gitlink_head},
        )


def test_missing_promisor_blob_does_not_fetch_even_with_an_available_local_remote(source, tmp_path):
    repository, _, options = source
    remote = tmp_path / "remote.git"
    git(repository, "clone", "-q", "--bare", "--no-hardlinks", str(repository), str(remote))
    git(repository, "config", "remote.origin.url", str(remote))
    git(repository, "config", "remote.origin.promisor", "true")
    git(repository, "config", "remote.origin.partialclonefilter", "blob:none")
    git(repository, "config", "extensions.partialClone", "origin")
    git(repository, "config", "protocol.file.allow", "always")
    oid = git(repository, "rev-parse", options["head"] + ":src/train.py").decode().strip()
    object_file = repository / ".git/objects" / oid[:2] / oid[2:]
    object_file.chmod(0o600)
    object_file.unlink()
    with pytest.raises(ValueError, match="local Git blob"):
        review_packets.prepare(repository, destination=tmp_path / "missing", **options)
    assert not object_file.exists() and not (tmp_path / "missing").exists()


@pytest.mark.parametrize("payload_size", [2048, 8192])
def test_source_limits_follow_the_configured_budget_without_truncating(source, tmp_path, payload_size):
    repository, _, options = source
    (repository / "src/train.py").write_bytes(b"x" * payload_size)
    git(repository, "add", "src/train.py")
    options["head"] = commit(repository, "large candidate")
    first = tmp_path / "full"
    review_packets.prepare(repository, destination=first, **options)
    packet = review_packets.read(first)["packet"]
    total = sum(len(blob["text"].encode()) + len(f'{oid} blob {len(blob["text"].encode())}') + 2
                for oid, blob in packet["source"]["blobs"].items())
    configured = max(total, len(packet["source"]["diff"].encode())) + 512
    review_packets.prepare(repository, destination=tmp_path / "configured", max_source_bytes=configured, **options)
    rejected = tmp_path / "too-small"
    with pytest.raises(ValueError, match="no coverage claimed.*input byte limit"):
        review_packets.prepare(repository, destination=rejected, max_source_bytes=total - 1, **options)
    assert not rejected.exists()


def test_document_budget_stops_aggregate_reads_before_building_an_oversized_packet(source, tmp_path, monkeypatch):
    repository, _, options = source
    evidence = [tmp_path / "large-baseline.txt", tmp_path / "large-candidate.txt"]
    for path in evidence:
        path.write_bytes(b"x" * (review_packets.MAX_PACKET_BYTES * 3 // 5))
    options["evidence"] = evidence
    observed, original = [], Path.open
    documents = {options["requirements"], *evidence}

    class ObservedReader:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def read(self, size):
            raw = self.stream.read(size)
            observed.append(len(raw))
            return raw

        def __exit__(self, *args):
            self.stream.close()

    def opening(path, *args, **kwargs):
        stream = original(path, *args, **kwargs)
        return ObservedReader(stream) if path in documents and args == ("rb",) else stream

    monkeypatch.setattr(Path, "open", opening)
    with pytest.raises(ValueError, match="packet.*byte|10 MB"):
        review_packets.prepare(repository, destination=tmp_path / "over-budget", **options)
    assert sum(observed) <= review_packets.MAX_PACKET_BYTES + 1
    assert not (tmp_path / "over-budget").exists()


@pytest.mark.parametrize("tamper", ["blob", "dangling", "change", "scope", "document", "diff"])
def test_offline_verification_checks_content_and_reference_consistency(source, tmp_path, tamper):
    repository, _, options = source
    destination = tmp_path / "review"
    review_packets.prepare(repository, destination=destination, **options)
    packet = json.loads((destination / "packet.json").read_bytes())
    oid = next(iter(packet["source"]["blobs"]))
    if tamper == "blob":
        packet["source"]["blobs"][oid]["text"] += "modified"
    elif tamper == "dangling":
        del packet["source"]["blobs"][oid]
    elif tamper == "change":
        packet["changes"].pop()
    elif tamper == "scope":
        packet["source"]["scope"].remove("AGENTS.md")
    elif tamper == "document":
        packet["requirements"]["text"] += "modified"
    else:
        packet["source"]["diff"] = "there are no changes"
    (destination / "packet.json").write_bytes(json.dumps(packet).encode())
    with pytest.raises(ValueError):
        review_packets.verify(destination)


def test_one_commit_cannot_have_conflicting_file_tables_in_different_labels(source, tmp_path):
    repository, _, options = source
    destination = tmp_path / "review"
    review_packets.prepare(repository, comparison="base", destination=destination, **options)
    packet = json.loads((destination / "packet.json").read_bytes())
    packet["source"]["base"]["files"]["src/train.py"] = packet["source"]["head"]["files"]["src/train.py"]
    (destination / "packet.json").write_bytes(json.dumps(packet).encode())
    with pytest.raises(ValueError, match="same commit"):
        review_packets.verify(destination)


def test_offline_diff_cannot_exceed_the_collected_material_budget(source, tmp_path):
    repository, _, options = source
    destination = tmp_path / "review"
    review_packets.prepare(repository, destination=destination, **options)
    packet = json.loads((destination / "packet.json").read_bytes())
    packet["source"]["diff"] += "x" * packet["limits"]["max_source_bytes"]
    packet["source"]["diff_sha256"] = hashlib.sha256(packet["source"]["diff"].encode()).hexdigest()
    (destination / "packet.json").write_bytes(json.dumps(packet).encode())
    with pytest.raises(ValueError, match="diff exceeds.*byte limit"):
        review_packets.verify(destination)


def test_ambiguous_merge_base_requires_explicit_direct_comparison(source, tmp_path):
    repository, anchor, options = source
    tree = git(repository, "rev-parse", anchor + "^{tree}").decode().strip()
    def node(parents, message):
        args = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit-tree", tree]
        for parent in parents:
            args.extend(["-p", parent])
        return git(repository, *args, input=message.encode()).decode().strip()
    left, right = node([anchor], "left"), node([anchor], "right")
    options.update(base=node([left, right], "merge-left"), head=node([right, left], "merge-right"))
    with pytest.raises(ValueError, match="unique merge-base"):
        review_packets.prepare(repository, destination=tmp_path / "ambiguous", **options)
    result = review_packets.prepare(repository, comparison="base", destination=tmp_path / "explicit", **options)
    assert result["changes"] == 0 and result["repository"]["diff_base"] == options["base"]


def test_sha256_git_objects_are_verified_without_assuming_sha1_width(tmp_path):
    repository = tmp_path / "sha256"
    repository.mkdir()
    git(repository, "init", "-q", "--initial-branch=main", "--object-format=sha256")
    (repository / "source.txt").write_bytes(b"old\n")
    git(repository, "add", ".")
    base = commit(repository, "base")
    (repository / "source.txt").write_bytes(b"new\r\n")
    git(repository, "add", ".")
    head = commit(repository, "head")
    requirements = tmp_path / "request.md"
    requirements.write_text("Preserve behavior")
    result = review_packets.prepare(repository, repository_id="local/sha256", base=base, head=head,
                                    requirements=requirements, destination=tmp_path / "review")
    assert result["repository"]["object_format"] == "sha256" and len(head) == 64
    assert review_packets.verify(tmp_path / "review")["packet_sha256"] == result["packet_sha256"]


def test_review_prepare_5mb_default_measured_overflow_hint_and_cli_help(tmp_path, capsys):
    """Default review preparation succeeds up to 5 MB and reports exact/lower-bound measured bytes on overflow."""
    from ergora.interfaces import cli
    from ergora.storage.git import GitMaterials, GitMaterialSizeError

    parser = cli.parser()
    with pytest.raises(SystemExit) as help_exc:
        parser.parse_args(["run", "review", "prepare", "--help"])
    assert help_exc.value.code == 0
    help_text = capsys.readouterr().out
    assert "UTF-8 requirements file" in help_text
    assert "5000000" in help_text

    # Keep the diff small while exercising a deduplicated blob batch just under 5 MB.
    repo = tmp_path / "repo-5mb"
    repo.mkdir()
    git(repo, "init", "-q", "--initial-branch=main")
    (repo / "module_a.txt").write_text("a" * 2_140_000 + "\n" + "row\n" * 10 + "old\n", encoding="utf-8")
    git(repo, "add", ".")
    base = commit(repo, "base")
    (repo / "module_a.txt").write_text("a" * 2_140_000 + "\n" + "row\n" * 10 + "new\n", encoding="utf-8")
    (repo / "module_b.txt").write_text("b" * 700_000 + "\n", encoding="utf-8")
    git(repo, "add", ".")
    head = commit(repo, "head")
    req = tmp_path / "requirements.md"
    req.write_text("Review large change cleanly.\n", encoding="utf-8")

    packet_dir = tmp_path / "packet-default"
    prepared = review_packets.prepare(
        repo, repository_id="local/large", base=base, head=head, requirements=req, destination=packet_dir,
    )
    assert prepared["changes"] == 2
    assert review_packets.read(packet_dir)["packet"]["limits"]["max_source_bytes"] == 5_000_000
    for object_file in (repo / ".git/objects").rglob("*"):
        if object_file.is_file():
            object_file.chmod(0o600)
    shutil.rmtree(repo)
    verified = review_packets.verify(packet_dir, sha256=prepared["packet_sha256"])
    assert verified["packet_sha256"] == prepared["packet_sha256"]

    # Exact overflow hint from repository_sources (--batch-check) and lower-bound overflow from streaming read.
    repo_over = tmp_path / "repo-over"
    repo_over.mkdir()
    git(repo_over, "init", "-q", "--initial-branch=main")
    (repo_over / "f.txt").write_text("x" * 12_000 + "\n", encoding="utf-8")
    git(repo_over, "add", ".")
    b2 = commit(repo_over, "base")
    (repo_over / "f.txt").write_text("y" * 12_000 + "\n", encoding="utf-8")
    git(repo_over, "add", ".")
    h2 = commit(repo_over, "head")

    out_fail = tmp_path / "packet-over"
    with pytest.raises(ValueError) as exc_exact:
        review_packets.prepare(
            repo_over, repository_id="local/over", base=b2, head=h2, requirements=req,
            destination=out_fail, max_source_bytes=5_000,
        )
    msg_exact = str(exc_exact.value)
    assert "requires " in msg_exact and "5,000 bytes" in msg_exact and "--max-source-bytes 5000000" in msg_exact
    assert not out_fail.exists()

    # Streaming lower-bound overflow on GitMaterials.read().
    reader = GitMaterials(repo_over, max_bytes=4_096)
    with pytest.raises(GitMaterialSizeError) as exc_stream:
        reader.read("diff", "--no-ext-diff", "--no-textconv", b2, h2, "--")
    assert exc_stream.value.is_lower_bound is True
    assert exc_stream.value.limit_bytes == 4_096
    assert (exc_stream.value.measured_bytes or 0) > 4_096
    assert "at least " in str(exc_stream.value) and "--max-source-bytes" not in str(exc_stream.value)


def test_review_prepare_bounded_rename_aware_diff_preserves_canonical_inventory_and_sha256(tmp_path):
    """Textual diff uses bounded rename detection while canonical changes, old/new blobs, and ancestor AGENTS.md stay intact."""
    for fmt in ("sha1", "sha256"):
        repo = tmp_path / f"rename-{fmt}"
        repo.mkdir()
        git(repo, "init", "-q", "--initial-branch=main", f"--object-format={fmt}")
        (repo / "old_dir").mkdir()
        (repo / "old_dir" / "AGENTS.md").write_text("Old directory guidance.\n", encoding="utf-8")
        pure_body = "".join(f"line_{i:04d} = {i}\n" for i in range(400))
        edited_body = "".join(f"item_{i:04d} = {i * 2}\n" for i in range(400))
        (repo / "old_dir" / "pure.py").write_text(pure_body, encoding="utf-8")
        (repo / "old_dir" / "edited.py").write_text(edited_body, encoding="utf-8")
        git(repo, "add", ".")
        base = commit(repo, "base")

        (repo / "new_dir").mkdir()
        (repo / "new_dir" / "AGENTS.md").write_text("New directory guidance.\n", encoding="utf-8")
        (repo / "old_dir" / "pure.py").rename(repo / "new_dir" / "pure.py")
        (repo / "old_dir" / "edited.py").unlink()
        (repo / "new_dir" / "edited.py").write_text(
            edited_body.replace("item_0010 = 20\n", "item_0010 = 999\n"), encoding="utf-8",
        )
        git(repo, "add", ".")
        head = commit(repo, "rename pure and edited")
        req = tmp_path / f"req-{fmt}.md"
        req.write_text("Verify bounded rename-aware diff.\n", encoding="utf-8")
        pkt_dir = tmp_path / f"pkt-{fmt}"
        prepared = review_packets.prepare(
            repo, repository_id=f"local/rename-{fmt}", base=base, head=head, requirements=req, destination=pkt_dir,
        )
        loaded = review_packets.read(pkt_dir, sha256=prepared["packet_sha256"])["packet"]
        # Canonical changes inventory keeps D/A entries with no R status.
        statuses = {(c["path"], c["status"]) for c in loaded["changes"]}
        assert ("old_dir/pure.py", "D") in statuses and ("new_dir/pure.py", "A") in statuses
        assert ("old_dir/edited.py", "D") in statuses and ("new_dir/edited.py", "A") in statuses
        assert all(c["status"] in ("A", "D", "M") for c in loaded["changes"])
        # Both old and new ancestor AGENTS.md and full before/after blobs are preserved.
        assert "old_dir/AGENTS.md" in loaded["source"]["scope"]
        assert "new_dir/AGENTS.md" in loaded["source"]["scope"]
        assert "old_dir/pure.py" in loaded["source"]["diff_base"]["files"]
        assert "new_dir/pure.py" in loaded["source"]["head"]["files"]
        for revision, path in (("diff_base", "old_dir/edited.py"), ("head", "new_dir/edited.py")):
            ref = base if revision == "diff_base" else head
            oid = git(repo, "rev-parse", f"{ref}:{path}").decode().strip()
            assert loaded["source"][revision]["files"][path]["git_object"] == oid
            assert loaded["source"]["blobs"][oid]["text"].encode() == git(repo, "cat-file", "blob", oid)

        entries, _ = _snapshots._snapshot_review_packet(pkt_dir)
        assert any("new_dir/pure.py" in item["source_paths"] and item["text"] == pure_body for item in entries)
        # Textual diff uses rename headers and is far smaller than uncompacted delete+add (~12 KB -> < 2 KB).
        diff_text = loaded["source"]["diff"]
        assert "rename from old_dir/pure.py" in diff_text and "rename to new_dir/pure.py" in diff_text
        assert "rename from old_dir/edited.py" in diff_text and "rename to new_dir/edited.py" in diff_text
        assert "-item_0010 = 20" in diff_text and "+item_0010 = 999" in diff_text
        assert len(diff_text.encode("utf-8")) < len(pure_body.encode("utf-8"))


def test_review_preflight_offline_binding_and_provenance(source, tmp_path, capsys):
    from ergora.development.review import preflight

    repo, _, options = source
    packet = tmp_path / "packet"
    receipt = review_packets.prepare(repo, destination=packet, **options)
    sarif, checks, output = (tmp_path / name for name in ("report.sarif", "checks.json", "bundle.json"))
    location = {"physicalLocation": {"artifactLocation": {"uri": "src/train.py"}, "region": {"startLine": 5}}}
    run = {"tool": {"driver": {"name": "analyzer", "version": "1"}},
           "results": [{"ruleId": "rule", "message": {"text": "Check input"}, "locations": [location]}]}
    sarif.write_text(json.dumps({"version": "2.1.0", "runs": [run]}))
    check = {"check_id": "tests", "status": "passed", "collected": 0, "executed": 0,
             "certifies_candidate": True, "authority_effect": "verified_host_check"}
    checks.write_text(json.dumps({"checks": [check]}))
    assert cli.main(["run", "review", "import-preflight", "--packet", str(packet), "--sarif", str(sarif),
                     "--checks", str(checks), "--checks", str(tmp_path / "missing"), "--output", str(output)]) == 0
    bundle = json.loads(capsys.readouterr().out)
    assert bundle == json.loads(output.read_bytes())
    assert bundle["subject_digest"] == receipt["packet_sha256"] == review_packets.read(packet)["packet_sha256"]
    assert bundle["provenance"] == "operator_attestation" and bundle["authority_effect"] == "none"
    assert bundle["unavailable"] == 1 and len(bundle["evidence_sha256"]) == 2
    rule, tests = bundle["summary"]["items"]
    assert (rule["file"], rule["line"], rule["tool_version"]) == ("src/train.py", 5, "1")
    assert tests == {"check_id": "tests", "status": "passed", "collected": 0, "executed": 0}
    with pytest.raises(ValueError, match="mismatch"):
        preflight.read(output, {"candidate_head": "0" * 40})
    with pytest.raises(ValueError, match="outside"):
        preflight.import_preflight(packet, packet / "bad", sarif=[], checks=[])
    empty = preflight.import_preflight(packet, tmp_path / "empty", sarif=[], checks=[])
    assert empty["unavailable"] == 1 and not empty["evidence_sha256"]
    with pytest.raises(ValueError):
        preflight.verify({**bundle, "authority_effect": "verified_host_check"}, {})
    tests["executed"] = 10
    with pytest.raises(ValueError, match="digest"):
        preflight.verify(bundle, {})
    checks.write_text(json.dumps({**check, "candidate_head": "0" * 40}))
    with pytest.raises(ValueError, match="candidate_head"):
        preflight.import_preflight(packet, tmp_path / "stale", sarif=[], checks=[checks])


def test_review_preflight_combined_utf8_limit_and_order():
    from ergora.development.review import preflight
    from ergora.identity import canonical_json_bytes

    row = {"check_id": "a", "status": "blocked", "message": "界"}
    available = 16_384 - len(canonical_json_bytes({"items": [row], "omitted": 0}))
    row["message"] += "x" * available
    assert len(canonical_json_bytes(preflight.summarize([row]))) == 16_384
    larger = {**row, "message": row["message"] + "x"}
    assert preflight.summarize([larger]) == {"items": [], "omitted": 1}
    small = {"check_id": "b", "status": "failed"}
    assert preflight.summarize([row, small]) == preflight.summarize([small, row]) == {"items": [row], "omitted": 1}


def test_diff_index_covers_canonical_rename_deletion_empty_mode_and_utf8(source, tmp_path):

    repo, _, options = source
    (repo / "empty").touch()
    (repo / "src/train.py").write_text("π = 1\n--- marker\n+++ marker\n")
    git(repo, "add", ".")
    git(repo, "update-index", "--chmod=+x", "caller.py")
    options["head"] = commit(repo, "Change modes and content")
    target = tmp_path / "material"
    review_packets.prepare(repo, destination=target, **options)
    packet = review_packets.read(target)["packet"]
    patch = packet["source"]["diff"].encode()
    index = _patches.diff_index(packet)
    rows = {row["path"]: row for row in index["files"]}
    assert [*rows] == sorted(item["path"] for item in packet["changes"])
    assert rows["src/old.py"]["ranges"] == rows["src/renamed.py"]["ranges"]
    assert rows["src/deleted.py"]["deleted"] == 1
    assert rows["caller.py"]["hunks"] == rows["empty"]["hunks"] == 0
    assert rows["src/train.py"]["added"] == 3
    sections = sorted({tuple(row["ranges"][0]) for row in rows.values()})
    assert all(patch[a:b].startswith(b"diff --git ") for a, b in sections)
    assert b"".join(patch[a:b] for a, b in sections) == patch
    packet["source"]["diff"] += "diff --git a/unknown b/unknown\n"
    assert "complete patch" in _patches.diff_index(packet)["fallback"]


def test_review_ledger_identity_spans_collisions_and_followup_evidence():
    from ergora.development.review import findings, ledger
    from ergora.identity import canonical_sha256

    row = {"axis": "correctness", "severity": "P1", "file": "src/a.py", "line": 2,
           "trigger": "Empty input", "summary": "Division by zero", "fix": "Check length",
           "anchor_kind": "symbol", "anchor": "mean"}
    identity = {"source_digest": "1" * 64, "manifest_digest": "2" * 64, "reviewer_instance": "root/correctness",
                "run_id": "3" * 32, "result_sha256": "4" * 64}
    preference = {**row, "severity": "P2", "summary": "Prefer another name"}
    response = json.dumps({"evidence": ["证据"], "limitations": [], "findings": [row, preference]}, ensure_ascii=False, indent=2)
    review = ledger.observation(response, identity, "request-changes")
    first, second = review["findings"]
    a, b = first["response_span"]
    assert json.loads(response.encode()[a:b]) == row
    key, hint = first["finding_id"], second["finding_id"]
    assert key == canonical_sha256({**identity, "response_span": [a, b]}) and key != hint
    assert first["location_fingerprint"] == second["location_fingerprint"] == ledger.location_fingerprint({**row, "line": 55})
    prior = ledger.assigned([{"reviews": [review]}], "root/correctness")
    assert set(prior) == {key, hint}

    def gap(rows, dispositions, decision="request-changes"):
        reply = json.dumps({"findings": rows, "evidence": [], "limitations": [], "dispositions": dispositions})
        return findings.interpret(reply, axis="correctness", verdict=decision, prior=prior)[1]

    resolution = {"finding_id": key, "state": "verified", "evidence_refs": ["a.py:55"]}
    assert gap([], [], "approve") and not gap([], [resolution], "approve")
    for state in ("open", "fixed", "disputed", "deferred"):
        unresolved = {**resolution, "state": state}
        assert gap([], [unresolved], "approve") and not gap([], [unresolved])
        assert not gap([{**row, "origin_id": key, "basis": "unresolved"}], [unresolved])
    escalation = {**row, "origin_id": hint, "basis": "new-evidence"}
    assert gap([escalation], [resolution])
    evidence = {"justification": "Changed public keyword", "contract_violation": "Keyword no longer accepted",
                "material_consequence": "Existing caller raises", "evidence_refs": ["caller.py:3"]}
    assert not gap([{**escalation, **evidence}], [resolution])
    assert gap([{**escalation, **evidence, "basis": "regression"}], [resolution])
    assert not gap([{**row, **evidence, "basis": "regression"}], [resolution])


def test_ledger_keeps_shared_evidence_once_for_large_reviews():
    from ergora.development.review import ledger
    from ergora.identity import canonical_json_bytes

    row = {"file": "module.py", "axis": "architecture", "severity": "P2", "summary": "Unclear owner", "fix": "Name owner"}
    document = {"findings": [{**row, "line": n} for n in range(120)], "evidence": ["x" * 18_000], "limitations": []}
    source = {"source_digest": "a" * 64, "manifest_digest": "b" * 64, "reviewer_instance": "root/architecture",
              "run_id": "c" * 32, "result_sha256": "d" * 64}
    observed = ledger.observation(json.dumps(document), source, "approve")
    assert len(observed["findings"]) == 120
    assert canonical_json_bytes(observed).count(document["evidence"][0].encode()) == 1


@pytest.mark.parametrize("raw", [
    "", "[]", "{}", '{"findings": [', '{"findings": [1]}', '{"findings": {}, "evidence":[]}',
    '{"findings": [{} {}]}', '{"findings": [{},]}', '{"findings":[] "evidence":[]}',
    '{"findings":[],"findings":[]}', '{"findings":[],"evidence":[]} trailing',
])
def test_ledger_rejects_malformed_finding_spans(raw):
    from ergora.development.review import ledger

    with pytest.raises(ValueError):
        ledger.observation(raw, {}, "approve")


@pytest.mark.parametrize("severity", ["P0", "P1"])
@pytest.mark.parametrize("state", ["open", "fixed", "deferred", "disputed", "verified"])
def test_historical_blockers_require_verified_resolution_even_with_unanimous_approval(severity, state):

    finding = {"finding_id": "f", "severity": severity, "reviewer_instance": "root/original"}
    first = {"reviews": [{"findings": [finding], "dispositions": []}]}
    followup = {"reviews": [{"reviewer_instance": "root/original", "findings": [],
                             "dispositions": [{"finding_id": "f", "state": state}]}]}
    current = {"reviews": [{"reviewer_instance": "root/renamed", "findings": [], "dispositions": []}]}
    run = {"initial_context": {"prior_review": [first, followup]}, "config": {}}
    report: dict = {"all_reviews_approved": True}
    assert not _settlement._can_auto_accept(run, [], report, None)
    report["review_ledger"] = {"rounds": [first, followup, current], "states": {"f": state}}
    assert _settlement._can_auto_accept(run, [], report, None) is (state == "verified")


def test_ledger_rejects_cross_reviewer_disposition_ownership():
    from ergora.development.review import ledger

    first = {"reviews": [{"findings": [{"finding_id": "f", "severity": "P1", "reviewer_instance": "root/correctness"}],
                          "dispositions": []}]}
    hijack = {"reviews": [{"reviewer_instance": "root/architecture", "findings": [],
                           "dispositions": [{"finding_id": "f", "state": "verified"}]}]}
    with pytest.raises(ValueError, match="does not belong to this reviewer"):
        ledger.latest([first, hijack])

def test_missing_requirements_reported_before_inventory(source, tmp_path, capsys):
    repository, _, options = source
    args = ["run", "review", "prepare", str(repository), "--base", options["base"], "--head", options["head"],
            "--repository-id", "example", "--requirements", str(tmp_path / "absent.md"), "--directory", str(tmp_path / "out")]
    assert cli.main(args) == 2
    error = capsys.readouterr().err
    assert "absent.md" in error and "src/train.py" not in error and "coverage" not in error
