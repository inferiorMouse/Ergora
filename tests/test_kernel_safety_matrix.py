"""Kernel safety invariants at durable execution and readback boundaries."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fixtures.review_support import make_restricted_composition_prepared
from fixtures.workflow_support import EXAMPLES, child, definition, grant, imported, leaf, ref

from ergora.agents import graphs, runs, workflow_tools
from ergora.autopilot import _events, engine, handoff
from ergora.configuration import projects
from ergora.definitions import agents, workflows
from ergora.definitions.graph_contracts import RouteBlocked
from ergora.graph import task_acceptance
from ergora.runtime import budget_clock, processes
from ergora.storage.assets import canonical_sha256
from ergora.storage.state import State

EPOCH = 1_700_000_000


def _no_dispatch(*args: Any, **kwargs: Any) -> Any:
    pytest.fail("The fenced operation dispatched work")


@pytest.mark.parametrize("artifact", ["input", "prompt", "result"])
def test_original_evidence_invalidates_and_recovers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    artifact: str,
) -> None:
    state, _, source = make_restricted_composition_prepared(tmp_path)()
    result = {"summary": "Original review", "artifacts": {"response": "Verified evidence"}, "decision": "approve"}

    def finish(argv: list[str], cwd: Path, output: Path, *args: Any, **kwargs: Any) -> dict:
        Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps(result), encoding="utf-8")
        output.mkdir()
        return {"status": "succeeded", "returncode": 0, "output": str(output)}

    monkeypatch.setattr(processes, "run", finish)
    request = workflows.inspect_input(source)["request"]
    frozen_dir = tmp_path / "manifest"
    frozen = workflows.prepare_manifest(state.root, "structure-review", "1.0.0", request["grant"], frozen_dir)
    leaf_input = tmp_path / "frozen-input"
    prepared = workflows.prepare_input_from_manifest(
        frozen_dir,
        request["instance"],
        (source / "task.txt").read_bytes(),
        leaf_input,
        request["max_prompt_bytes"],
        manifest_digest=frozen["digest"],
    )
    attempt = runs.run_input(state, "demo", leaf_input, input_digest=prepared["digest"])
    monkeypatch.setattr(processes, "run", _no_dispatch)

    run_id = attempt["id"]
    # Readback must use the archived input even after the submitted input changes.
    (leaf_input / "task.txt").write_bytes(b"A different candidate")
    original = runs.inspect_run(state, "demo", run_id)
    assert original["input"]["digest"] == prepared["digest"] == attempt["input_digest"]
    assert original["prompt"]["input_compared"]
    assert original["result"]["document"] == result
    reference = workflows.OriginalEvidenceRef(run_id, prepared["digest"], original["result"]["sha256"])
    assert runs._original_evidence_response(state, "demo", reference) == b"Verified evidence"

    storage = state.root / "runs"
    path = {
        "input": storage / (run_id + ".input") / "task.txt",
        "prompt": storage / (run_id + ".protocol") / "prompt.txt",
        "result": storage / run_id / "result.json",
    }[artifact]
    raw = path.read_bytes()
    path.write_bytes(raw + b"\n")
    damaged = runs.inspect_run(state, "demo", run_id)
    assert damaged[artifact]["available"] is False
    assert damaged["run"] == original["run"]
    with pytest.raises(ValueError, match="did not verify its selected input and result"):
        runs._original_evidence_response(state, "demo", reference)

    path.write_bytes(raw)
    assert runs.inspect_run(state, "demo", run_id) == original
    assert runs._original_evidence_response(state, "demo", reference) == b"Verified evidence"


@pytest.fixture
def project_base(base: tuple[State, dict, Path]) -> tuple[State, dict, Path]:
    state, _, directory = base
    workspace = directory / "workspace"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q", str(workspace)], check=True, capture_output=True)
    projects.create(state, "demo", workspace)
    return base


@pytest.mark.parametrize(
    ("leaf_write", "ancestor_write", "error"),
    [
        ("", "workspace/src", None),
        ("workspace/src/kernel", "workspace/src", None),
        ("workspace/src-other", "workspace/src", "root/review"),
        ("workspace", "workspace/src", "root/review"),
        ("workspace/src-other/kernel", "workspace/src-other", "root/nested"),
    ],
    ids=["read-only", "strict-subtree", "prefix-sibling", "parent-widening", "child-widening"],
)
def test_write_scope_narrows_at_every_boundary(
    project_base: tuple[State, dict, Path],
    monkeypatch: pytest.MonkeyPatch,
    leaf_write: str,
    ancestor_write: str,
    error: str | None,
) -> None:
    state, reviewer, directory = project_base
    node = leaf("review", reviewer)
    node["permissions"]["write"] = [leaf_write] if leaf_write else []
    nested = definition("nested-review", [node])
    nested["permissions"]["write"] = [ancestor_write]
    if error == "root/review":
        with pytest.raises(ValueError, match="Permission exceeds ancestor/project at root/review: write"):
            imported(project_base, nested)
        assert workflows.definitions(state) == []
        return

    selected = imported(project_base, nested)
    parent = definition("scoped-review", [child("nested", ref(selected, "workflow"))])
    parent["permissions"]["write"] = ["workspace/src"]
    if error == "root/nested":
        with pytest.raises(ValueError, match="Permission exceeds ancestor/project at root/nested: write"):
            imported(project_base, parent)
        assert [item["id"] for item in workflows.definitions(state)] == ["nested-review"]
        return

    imported(project_base, parent)
    supplied = grant()
    supplied["permissions"]["write"] = ["workspace"]
    manifest = directory / "manifest"
    with pytest.raises(ValueError, match="Permission exceeds ancestor/project at root: write"):
        workflows.prepare_manifest(state.root, "scoped-review", "1.0.0", grant(), manifest)
    assert not manifest.exists()
    frozen = workflows.prepare_manifest(state.root, "scoped-review", "1.0.0", supplied, manifest)
    target = directory / "prepared"
    workflows.prepare_input_from_manifest(
        manifest, "root/nested/review", b"Review.", target, 30_000, manifest_digest=frozen["digest"]
    )
    monkeypatch.setattr(processes, "run", _no_dispatch)
    if leaf_write:
        for mode in ("text-only", "task-mcp", "readonly-tools"):
            with pytest.raises(ValueError, match="cannot satisfy write"):
                runs.run_input(state, "demo", target, mode=mode)
    else:
        policy = runs.check_input(state, "demo", target)["policy"]
        assert [row["permissions"]["write"] for row in policy["permission_ceilings"]] == [
            ["workspace"],
            ["workspace/src"],
            ["workspace/src"],
            [],
        ]
    assert runs.runs(state, "demo") == []


@pytest.mark.parametrize(
    ("permission", "ceiling", "requested"),
    [("shell", False, True), ("network", ["https://review.example"], ["https://review.example:8443"])],
)
def test_shell_and_network_permissions_cannot_widen(
    base: tuple[State, dict, Path], permission: str, ceiling: bool | list[str], requested: bool | list[str]
) -> None:
    state, reviewer, _ = base
    node = leaf("review", reviewer)
    node["permissions"][permission] = requested
    document = definition("scoped-review", [node])
    document["permissions"][permission] = ceiling
    with pytest.raises(ValueError, match=f"Permission exceeds ancestor/project at root/review: {permission}"):
        imported(base, document)

    document["permissions"][permission] = requested
    imported(base, document)
    supplied = grant()
    supplied["permissions"][permission] = ceiling
    with pytest.raises(ValueError, match=f"Permission exceeds ancestor/project at root: {permission}"):
        workflows.preview(state.root, "scoped-review", "1.0.0", supplied)


@pytest.mark.parametrize("capability", ["kernel.generate", "review.hotspots"])
def test_tool_route_blocks_unapproved_and_agent_origin_calls(base: tuple[State, dict, Path], capability: str) -> None:
    state, reviewer, _ = base
    tool = {
        "id": "tool",
        "operation": "tool",
        "capability": capability,
        "depends_on": ["agent"],
        "inputs": {"request": {"node": "agent", "output": "result"}},
    }
    imported(base, definition("tool-review", [leaf("agent", reviewer), tool]))
    composition = workflows.preview(state.root, "tool-review", "1.0.0", grant())
    project = {"id": "demo", "revision": 1}
    with pytest.raises(RouteBlocked, match="Confirm tool execution with --allow-tool") as unapproved:
        workflow_tools.admit_tools(state, project, composition, {"task": "Review."}, set())
    assert unapproved.value.instance == "root/tool"
    assert unapproved.value.reason.endswith(f"--allow-tool {capability}")
    with pytest.raises(RouteBlocked, match="Tool request must come from a selected root input") as agent_origin:
        workflow_tools.admit_tools(state, project, composition, {"task": "Review."}, {capability})
    assert agent_origin.value.instance == "root/tool"


def test_saved_experiment_selection_has_no_tool_owner():
    node = {"path": "root/select", "kind": "tool", "capability": "experiment.selection"}
    with pytest.raises(RouteBlocked, match="Unknown workflow tool capability") as blocked:
        workflow_tools.admit_tools(None, {}, {"instances": [node]}, {}, {"experiment.selection"})
    assert blocked.value.instance == node["path"]
    receipt = {"status": "incomplete", "tool_bindings": {"root/select": {"capability": "experiment.selection"}}}
    with pytest.raises(ValueError, match="Unknown workflow tool capability"):
        graphs._tool_observations(None, "demo", receipt, [node])


def _install_workflow(base: tuple[State, dict, Path], nodes: list[dict]) -> None:
    imported(base, definition("safety-review", nodes))


def _config(**changes: Any) -> dict:
    return {
        "project": "demo",
        "workflow": "safety-review",
        "goal": "Review the frozen candidate",
        "auto_accept": True,
        "budget": {"max_rounds": 1, "max_concurrency": 1},
        **changes,
    }


def _review(verdict: str | None = "approve") -> dict:
    return {"status": "succeeded", "result": {"summary": "Review finished", "verdict": verdict}}


@pytest.mark.parametrize(
    ("verdicts", "measured", "status"),
    [
        ((), False, "completed"),
        (("approve",), False, "completed"),
        (("approve", "request-changes"), False, "awaiting_acceptance"),
        (("approve", None), False, "awaiting_acceptance"),
        (("approve",), True, "awaiting_acceptance"),
    ],
    ids=["no-reviewer", "independent-approval", "veto", "missing-verdict", "untrusted-measurement"],
)
def test_auto_accept_requires_independent_review(
    project_base: tuple[State, dict, Path],
    verdicts: tuple[str | None, ...],
    measured: bool,
    status: str,
) -> None:
    state, reviewer, directory = project_base
    author = agents.import_bundle(state, EXAMPLES / "agents/kernel-implementer")
    proposal = {**leaf("proposal", ref(author, "agent")), "role": "implementer"}
    reviewers = [{**leaf(f"review-{i}", reviewer), "review_requirement": "required"} for i in range(len(verdicts))]
    _install_workflow(project_base, [proposal, *reviewers])
    replies = {
        "proposal": "approve",
        **{node["id"]: verdict for node, verdict in zip(reviewers, verdicts, strict=True)},
    }
    evidence = directory / "measurement.txt"
    evidence.write_bytes(b"Operator-attested measurement")
    extra = {"review_stage": "measured-adoption"} if measured else {}
    run = engine.start_run(
        state,
        raw_config=_config(inputs={"extra": extra}),
        options=engine.StartOptions(
            clock=lambda: EPOCH,
            evidence_files=(evidence,) if measured else (),
            leaf_runner=lambda request: _review(replies[request["leaf"]["short_path"]]),
        ),
    )
    assert run["status"] == status
    report = run["acceptance_report"]
    assert [item["verdict"] for item in report["review_verdicts"]] == [verdict or "unknown" for verdict in verdicts]
    if not verdicts:
        assert report["all_reviews_approved"] is False
        with pytest.raises(ValueError, match="final acceptance|independent reviewer approval"):
            handoff.export_execution_handoff(state, run["run_id"], kind="development-work")
    if measured:
        assert report["all_reviews_approved"] and report["evidence_trust"]["tier"] == 2
        assert "approve" not in run["pending_decision"]["options"]
        with pytest.raises(ValueError, match="Cannot approve measured-adoption acceptance"):
            engine.decide_run(state, run["run_id"], "approve", engine.DecisionOptions(leaf_runner=_no_dispatch))
        assert engine.inspect_run(state, run["run_id"])["status"] == "awaiting_acceptance"
    if status == "completed" and verdicts:
        run_id = run["run_id"]
        path = state.root / "autopilot" / "runs" / run_id / "state.json"
        reordered = json.loads(path.read_bytes())
        reordered.pop("state_sha256")
        reordered["leaves"].reverse()
        path.write_text(json.dumps({**reordered, "state_sha256": canonical_sha256(reordered)}), encoding="utf-8")
        with pytest.raises(ValueError, match="leaves do not match frozen manifest agent instance order"):
            handoff.export_execution_handoff(state, run_id, kind="development-work")


def test_campaign_acceptance_requires_the_exact_human_approval() -> None:
    path = (
        Path(__file__).with_name("fixtures") / "task_acceptance_cases" / "delivery_human_approval_and_fixed_graph.json"
    )
    case = json.loads(path.read_bytes())["formal_delivery"]
    contract = case["task_contract"]
    initial = task_acceptance.initial_projection(contract)
    waiting, _ = task_acceptance.apply_decision(contract, initial, case["valid_wait_for_human_approval"])
    assert waiting["parent_outcome"] == "open_waiting"
    for command, error in [
        ("reviewer_cannot_approve_as_human", "cannot forge human_plan_approval"),
        ("author_self_report_cannot_approve", "cannot forge human_plan_approval"),
        ("wrong_candidate_human_approval", "requires authorized human approval"),
    ]:
        with pytest.raises(ValueError, match=error):
            task_acceptance.apply_decision(contract, waiting, case[command])
        assert waiting["parent_outcome"] == "open_waiting"
    accepted, replayed = task_acceptance.apply_decision(contract, waiting, case["valid_human_approval"])
    assert not replayed and accepted["parent_outcome"] == "accepted" and accepted["explicit_wait"] is None


@pytest.mark.parametrize("stop_at", ["before-driver", "active-leaf"])
def test_autopilot_stop_fences_next_dispatch(project_base: tuple[State, dict, Path], stop_at: str) -> None:
    state, reviewer, _ = project_base
    followup = {**leaf("followup", reviewer), "depends_on": ["first"]}
    _install_workflow(project_base, [leaf("first", reviewer), followup])
    initial = engine.start_run(state, raw_config=_config(), options=engine.StartOptions(auto_advance=False))
    run_id = initial["run_id"]
    calls: list[str] = []

    def stop() -> dict:
        return engine.stop_run(state, run_id, reason="Operator STOP", clock=lambda: EPOCH)

    def interrupted(request: dict) -> dict:
        calls.append(request["leaf"]["short_path"])
        assert calls == ["first"] and stop_at == "active-leaf"
        assert stop()["status"] == "stopping"
        assert request["stop_requested"]()
        return _review()

    if stop_at == "before-driver":
        assert stop()["status"] == "stopped"
    stopped = engine.advance_run(state, run_id, leaf_runner=interrupted, clock=lambda: EPOCH)
    assert stopped["status"] == "stopped" and stopped["stop_reason"] == "Operator STOP"
    assert stopped["node_states"]["root/followup"]["attempts"] == 0
    assert stopped["in_flight_leaves"] == []
    assert calls == (["first"] if stop_at == "active-leaf" else [])
    assert engine.advance_run(state, run_id, leaf_runner=_no_dispatch) == stopped


def test_revision_keeps_the_original_wall_budget_under_clock_rollback(
    project_base: tuple[State, dict, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, reviewer, _ = project_base
    followup = {**leaf("followup", reviewer), "depends_on": ["review"]}
    _install_workflow(project_base, [leaf("review", reviewer), followup])
    tick = float(EPOCH)
    calls: list[tuple[int, str, float]] = []

    def clock() -> float:
        return tick

    def review(argv, _cwd, output, _timeout, stdin, *_args, **_kwargs):
        nonlocal tick
        lines = stdin.splitlines()
        header = next(line for line in lines if line.startswith("Autopilot Run: "))
        round_num = int(header.split("(round ")[1].split("/")[0])
        path = next(line.split()[2] for line in lines if line.startswith("Target Leaf: ")).removeprefix("root/")
        calls.append((round_num, path, tick))
        elapsed = {(1, "review"): 6, (1, "followup"): -5, (2, "review"): 4}
        tick += elapsed[round_num, path]
        result = {"summary": "Review finished", "decision": "approve" if path == "followup" else "request-changes",
                  "artifacts": {"response": "Review evidence"}}
        Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps(result), encoding="utf-8")
        output.mkdir()
        return {"status": "succeeded", "returncode": 0, "output": str(output)}

    monkeypatch.setattr(processes, "run", review)
    paused = engine.start_run(
        state,
        raw_config=_config(
            budget={"wall_seconds": 10, "max_rounds": 2, "max_concurrency": 1},
            checkpoints={
                "review": {"mode": "human", "when": "after"},
                "followup": {"mode": "human", "when": "after"},
            },
        ),
        options=engine.StartOptions(clock=clock),
    )
    assert paused["status"] == "awaiting_decision" and paused["execution_elapsed_seconds"] == 6
    tick += 30  # Operator wait is outside the execution-time budget.

    def resume(snapshot: dict) -> dict:
        return engine.decide_run(
            State(state.root),
            snapshot["run_id"],
            "approve",
            engine.DecisionOptions(
                expected_decision_id=snapshot["pending_decision"]["decision_id"], clock=clock
            ),
        )

    rolled_back = resume(paused)
    assert rolled_back["status"] == "awaiting_decision"
    assert rolled_back["execution_elapsed_seconds"] == paused["execution_elapsed_seconds"]
    second = resume(rolled_back)
    assert calls == [(1, "review", EPOCH), (1, "followup", EPOCH + 36), (2, "review", EPOCH + 31)]
    assert second["status"] == "awaiting_decision" and second["execution_elapsed_seconds"] == 10
    monkeypatch.setattr(processes, "run", _no_dispatch)
    failed = resume(second)
    assert failed["status"] == "awaiting_decision"
    assert failed["pending_decision"]["kind"] == "budget_exhausted"
    assert "budget_exhausted" in (failed["stop_reason"] or "")
    assert failed["round"] == 2 and failed["execution_elapsed_seconds"] == 10
    assert engine.advance_run(State(state.root), paused["run_id"], clock=clock) == failed


def test_budget_clock_rejects_boot_mismatch_negative_jump_and_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_boot = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    started = datetime.fromtimestamp(EPOCH, UTC)
    initial_ticks = 10_000_000_000
    reading, wall = (original_boot, initial_ticks), started
    monkeypatch.setattr(budget_clock, "_clock", lambda: reading)
    monkeypatch.setattr(
        budget_clock, "datetime", SimpleNamespace(now=lambda _: wall, fromisoformat=datetime.fromisoformat)
    )
    instance = budget_clock.authorize(10)
    assert budget_clock.remaining(instance, 10, 2) == 8
    for boot_id, ticks, wall_delta, error in [
        ("11111111-2222-3333-4444-555555555555", initial_ticks, 0, "across boot"),
        (original_boot, initial_ticks - 1, 0, "clock discontinuity"),
        (original_boot, initial_ticks, 6, "clock discontinuity"),
    ]:
        reading = boot_id, ticks
        wall = started + timedelta(seconds=wall_delta)
        with pytest.raises(ValueError, match=error):
            budget_clock.remaining(instance, 10)

    reading, wall = (original_boot, initial_ticks + 8_000_000_000), started + timedelta(seconds=8)
    assert budget_clock.remaining(instance, 10) == 2
    assert budget_clock.remaining(instance, 10, 2) == 0


def test_bounded_readback_keeps_deterministic_cursors(project_base: tuple[State, dict, Path]) -> None:
    state, reviewer, _ = project_base
    _install_workflow(project_base, [leaf("review", reviewer)])
    run = engine.start_run(state, raw_config=_config(), options=engine.StartOptions(auto_advance=False))
    run_id = run["run_id"]
    directory = state.root / "autopilot" / "runs" / run_id
    journal = directory / "events.jsonl"
    first = _events.append_event(directory, "matrix", {"summary": "first"})
    oversized = {**first, "seq": first["seq"] + 1, "event": "oversized", "details": {"pad": "x" * 300_000}}
    with journal.open("ab") as stream:
        stream.write((json.dumps(oversized) + "\n").encode("utf-8"))
    second = _events.append_event(directory, "matrix", {"summary": "second"})
    third = _events.append_event(directory, "matrix", {"summary": "third"})
    assert first["seq"] < oversized["seq"] < second["seq"] < third["seq"]
    raw = journal.read_bytes()

    cursor = first["seq"]
    for expected, has_more in [(second, True), (third, False)]:
        page = engine.read_run_events(state, run_id, after_seq=cursor, limit=1)
        assert page == engine.read_run_events(State(state.root), run_id, after_seq=cursor, limit=1)
        assert page["events"] == [expected] and page["has_more"] is has_more
        assert page["last_seq"] == expected["seq"] > cursor
        assert page["latest_seq"] == third["seq"]
        cursor = page["last_seq"]
    empty = engine.read_run_events(state, run_id, after_seq=cursor, limit=1)
    assert empty["events"] == [] and empty["last_seq"] == cursor
    assert engine.read_recent_run_events(state, run_id, limit=3) == [first, second, third]
    assert journal.read_bytes() == raw
