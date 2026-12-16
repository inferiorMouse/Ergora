"""Incumbent, evidence, recovery and dispatch contracts for three-role optimization."""

import json
import subprocess
import sys
from itertools import pairwise
from pathlib import Path

import pytest
from fixtures import workflow_support
from fixtures.autopilot_support import (
    install_reader,
    record_native_failure,
    trial_review,
    use_host_acceptance_abi,
    workspace_reply,
)
from fixtures.git_support import init_git_repo

from ergora.agents.attempts import run_delivery
from ergora.agents.backend_adapters.antigravity import AntigravityBackend
from ergora.autopilot import handoff
from ergora.autopilot.attempts import _agent_receipts, _outcomes
from ergora.autopilot.coordination import engine, observer_input
from ergora.autopilot.prompts import _task_context, _tasks, _tickets
from ergora.autopilot.state import _projections, _rounds, _store, external_ops
from ergora.autopilot.workspace.execution import drops as ws_drops
from ergora.autopilot.workspace.execution import rollback as ws_rollback
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.receipts import capture as ws_capture
from ergora.autopilot.workspace.receipts import seal as ws_seal
from ergora.configuration import projects
from ergora.definitions import workflows
from ergora.interfaces import cli
from ergora.storage.state import State

pytestmark = [
    pytest.mark.usefixtures("supported_headless_preflight"),
    pytest.mark.skipif(
        sys.platform != "linux",
        reason="Native workspace routes require Linux",
    ),
]


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


@pytest.fixture
def campaign(tmp_path):
    repo = tmp_path / "repo"
    init_git_repo(repo, {"model.py": "VALUE = 0\n"}, message="Baseline")
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    return (
        state,
        repo,
        {
            "project": "demo",
            "workflow": "training-optimization-loop",
            "workspace_dir": str(repo),
            "goal": "Reduce latency",
            "budget": {"max_rounds": 4},
            "routing": {
                "backend": "antigravity-cli",
                "model": "gemini-4-neon-xhigh",
                "effort": "xhigh",
                "allow_provider_switch": True,
                "backend_reason": "Local CLI fixture",
            },
        },
    )


def commit(repo, n):
    (repo / "model.py").write_text(f"VALUE = {n}\n")
    git(repo, "commit", "-qam", f"Trial {n}")
    return git(repo, "rev-parse", "HEAD")


def install_trial_workflow(state, directory):
    planner, writer, auditor = workflows.install_preset(state, "training-optimization-loop")["agents"]
    permissions = {**workflow_support.READ, "write": ["workspace"], "shell": True}
    definition = workflow_support.definition("latency-study", [
        {**workflow_support.leaf("design", planner), "role": "experiment-planner"},
        {**workflow_support.leaf("run-trial", writer), "role": "implementer",
         "permissions": permissions, "depends_on": ["design"]},
        {**workflow_support.leaf("audit", auditor), "review_requirement": "required", "depends_on": ["run-trial"]},
    ])
    definition["permissions"] = permissions
    workflows.import_bundle(state, workflow_support.write_bundle(directory, definition, "Measure latency."))
    return definition["id"]


@pytest.mark.usefixtures("source_task_mcp")
def test_incumbent_and_rejected_trial_are_independent_across_restart(campaign, monkeypatch):
    paths = ("root/plan", "root/execute", "root/review")
    done = _exercise_trial_restart(campaign, monkeypatch, paths)
    state, _, _ = campaign
    _check_training_handoff(state, done, done["working_incumbent_head"])
    review = done["leaves"][-1]
    original = _agent_receipts.verify_agent_leaf(state, done, review)
    assert original.dispatch_round == 4
    prior = {**done, **done["round_history"][0]}
    verify = run_delivery.verify_task_mcp_receipt
    monkeypatch.setattr(run_delivery, "verify_task_mcp_receipt", lambda *a, **kw: {**verify(*a, **kw), "external_reads": {}})
    with pytest.raises(ValueError, match="read receipt"):
        _agent_receipts.verify_agent_leaf(state, prior, review)
    _agent_receipts.verify_agent_leaf(state, done, review)


def test_custom_trial_paths_across_restart(campaign, monkeypatch, tmp_path):
    state, _, config = campaign
    config["workflow"] = install_trial_workflow(state, tmp_path / "workflow")
    paths = ("root/design", "root/run-trial", "root/audit")
    done = _exercise_trial_restart(campaign, monkeypatch, paths, custom=True)

    # A live runner can settle a round but cannot authorize a handoff without original Agent receipts.
    with pytest.raises(_agent_receipts.ReceiptVerificationError, match="root/design original result receipt is missing"):
        handoff.export_execution_handoff(state, done["run_id"], kind="training-experiment")


@pytest.mark.usefixtures("source_task_mcp")
def test_custom_trial_handoff_uses_verified_workflow_paths(campaign, monkeypatch, tmp_path):
    state, repo, config = campaign
    config.update(workflow=install_trial_workflow(state, tmp_path / "workflow"), budget={"max_rounds": 1})
    baseline = git(repo, "rev-parse", "HEAD")

    def command(self, request):
        scope = json.loads(Path(request.task_mcp["args"][-3]).read_bytes())
        reply = {"summary": "Trial", "artifacts": {"response": "ok"}}
        if request.role == "experiment-planner":
            assert scope["repo_view"]["commit"] == baseline
        elif request.role == "implementer":
            assert not scope.get("repo_view")
            commit(repo, 1)
        else:
            candidate = git(repo, "rev-parse", "HEAD")
            assert scope["repo_view"]["commit"] == candidate
            reply = {"summary": "Rejected", "decision": "request-changes",
                     **trial_review(candidate, baseline, "discard_to_incumbent", delta="2 ms")}
        return workspace_reply(request, reply)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    run = engine.start_run(state, raw_config=config)
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    assert run["initial_context"]["repo_view"]["commit"] == baseline
    done = engine.decide_run(state, run["run_id"], "approve",
                             engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"]))
    packet = _check_training_handoff(state, done, baseline)
    assert packet["payload"]["predecessor_stages"]["expected"] == ["design", "run-trial", "audit"]
    verify = run_delivery.verify_task_mcp_receipt
    monkeypatch.setattr(run_delivery, "verify_task_mcp_receipt", lambda *a, **kw: {**verify(*a, **kw), "external_reads": {}})
    with pytest.raises(ValueError, match="read receipt"):
        _agent_receipts.verify_agent_leaf(state, done, done["leaves"][-1])


def _check_training_handoff(state, done, incumbent):
    packet = handoff.export_execution_handoff(state, done["run_id"], kind="training-experiment")
    assert packet["working_incumbent_head"] == incumbent
    assert packet["payload"]["proposed_candidate_summary"]["working_incumbent_head"] == incumbent
    assert handoff.inspect_handoff(state, done["run_id"], packet["handoff_id"]) == packet
    return packet


def _exercise_trial_restart(campaign, monkeypatch, paths, *, custom=False):
    from ergora.autopilot.inputs import _views

    state, repo, config = campaign
    plans, heads, starts, writers = [], [], [], []
    baseline = git(repo, "rev-parse", "HEAD")

    def respond(role, scope):
        if role == "experiment-planner":
            plans.append(scope)
            reply = {"summary": "Plan", "artifacts": {"response": "Measure"}}
        elif role == "implementer":
            writers.append(scope)
            starts.append(git(repo, "rev-parse", "HEAD"))
            heads.append(starts[-1] if len(plans) == 3 else commit(repo, len(plans)))
            reply = {"summary": "Measured", "artifacts": {"response": "Done"}}
        else:
            assert scope["repo_view"]["commit"] == heads[-1]
            disposition = ["advance_incumbent", "discard_to_incumbent", "diagnostic_only", "discard_to_incumbent"][
                len(heads) - 1
            ]
            reply = {
                "summary": "Below target",
                "decision": "request-changes",
                **trial_review(heads[-1], starts[-1], disposition, delta="2 ms" if len(heads) == 1 else ""),
            }
        return reply

    def command(self, request):
        scope = json.loads(Path(request.task_mcp["args"][-3]).read_bytes())
        return workspace_reply(request, respond(request.role, scope))

    planner_inputs = []

    def runner(req):
        directory, current = _store.load_run_state(state, req["run_id"])
        leaf = req["leaf"]
        writer = current["node_states"][paths[1]]
        artifacts = [writer["workspace_artifact"]] if leaf["path"] == paths[2] else []
        external, view = _views.leaf_read_grants(directory, current, leaf, extra_grants=(None, artifacts))
        if leaf["path"] == paths[0]:
            planner_inputs.append(req)
        reply = respond(leaf["role"], {"repo_view": view, "external_artifacts": external})
        return {"status": "succeeded", "verdict": reply.get("decision"), "result": reply}

    leaf_runner = runner if custom else None
    if not custom:
        monkeypatch.setattr(AntigravityBackend, "command", command)
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False, leaf_runner=leaf_runner))
    directory = _store.run_dir(state, run["run_id"])
    rollback = ws_rollback.rollback_workspace_to_commit

    def crash_after_reset(*args, **kwargs):
        rollback(*args, **kwargs)
        raise RuntimeError("Interrupted after reset")

    with monkeypatch.context() as patch:
        patch.setattr(ws_rollback, "rollback_workspace_to_commit", crash_after_reset)
        with pytest.raises(RuntimeError, match="Interrupted after reset"):
            engine.advance_run(state, run["run_id"], leaf_runner=leaf_runner)
    assert git(repo, "rev-parse", "HEAD") == heads[0]
    if custom:
        # Settle the interrupted round with its live runner before reopening the durable state.
        clear = ws_rollback.clear_rollback_intent

        def interrupt_after_clear(*args, **kwargs):
            clear(*args, **kwargs)
            raise RuntimeError("Interrupted after settlement")

        with monkeypatch.context() as patch:
            patch.setattr(ws_rollback, "clear_rollback_intent", interrupt_after_clear)
            with pytest.raises(RuntimeError, match="Interrupted after settlement"):
                engine.advance_run(state, run["run_id"], leaf_runner=runner)
    state = State(state.root)
    run = engine.advance_run(state, run["run_id"], leaf_runner=leaf_runner)
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    assert starts == [baseline, heads[0], heads[0], heads[0]]
    assert [p["repo_view"]["commit"] for p in plans[1:]] == starts[1:]
    assert all(not w.get("repo_view") for w in writers)
    assert run["initial_context"]["workspace_baseline_head"] == baseline
    if not custom:
        assert plans[0]["repo_view"]["commit"] == run["initial_context"]["repo_view"]["commit"] == baseline
    assert tuple(leaf["path"] for leaf in run["leaves"]) == paths
    second = run["round_history"][1]["node_states"][paths[1]]
    assert list(plans[2]["external_artifacts"]) == [second["workspace_artifact"]["uri"]]
    for number in (2, 4):
        assert git(repo, "rev-parse", f"refs/ergora/abandoned/{run['run_id']}/r{number}") == heads[number - 1]
    assert run["round_history"][2]["settlement"]["candidate_disposition"] == "diagnostic_only"
    if custom:
        req = planner_inputs[2]
        supplied = workflows.inspect_input(req["input_dir"], material=True, expected_digest=req["input_digest"])
        _, task = _agent_receipts.read_bound_leaf_task(supplied, run, run["leaves"][0], 3, directory)
        assert task == req["task_text"].encode()
    else:
        plan = _agent_receipts.verify_agent_leaf(state, {**run, **run["round_history"][2]}, run["leaves"][0])
        supplied, task = plan.supplied_input, plan.task
    ledger = json.loads(task.split(b"Experiment Ledger (host-settled):\n")[1].splitlines()[0])
    assert [row["measured_candidate"] for row in ledger["trajectory"]] == heads[:2]
    assert ledger["working_incumbent_head"] == heads[0]
    assert ledger["prior_trial"]["sha256"] == second["workspace_artifact"]["sha256"]
    assert not supplied["leaf_envelope"]["upstream"]
    assert not supplied["leaf_envelope"].get("workspace_artifacts")
    assert run["working_incumbent_head"] == git(repo, "rev-parse", "HEAD") == heads[0]
    assert not list(directory.glob("*rollback*json"))
    done = engine.decide_run(
        state,
        run["run_id"],
        "approve",
        engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"], leaf_runner=leaf_runner),
    )
    assert done["acceptance_report"]["working_incumbent_head"] == heads[0]
    return done


@pytest.mark.parametrize("claim", ["delta", "constraint"])
def test_actionable_discard_needs_workspace_read(claim):
    from ergora.agents.mcp.audit import IncompleteResourceCoverageError

    head = "a" * 40
    reply = trial_review(head, head, "discard_to_incumbent", constraints=["No gain"] if claim == "constraint" else [],
                         delta="2 ms" if claim == "delta" else "")
    verdict = "request-changes"
    trial = _agent_receipts.validate_trial_review_document(
        {"decision": verdict, **reply}, expected_candidate=head, expected_comparator=head,
    )
    artifact = {"uri": "workspace/ws-trial.md", "size": 10, "sha256": "b" * 64}

    def verify(reads):
        _agent_receipts.verify_workspace_artifact_reads(
            {"external_reads": reads}, [artifact], role="reviewer", verdict=verdict, trial=trial,
            require_repo_view=True, repo_view_granted=True,
        )

    with pytest.raises(IncompleteResourceCoverageError, match="read receipt for workspace artifact") as rejected:
        verify({})
    assert rejected.value.missing == [{"uri": artifact["uri"], "size": 10, "covered_bytes": 0, "missing_bytes": 10}]
    verify({artifact["uri"]: {**artifact, "intervals": [(0, 10)]}})


@pytest.mark.usefixtures("source_task_mcp")
def test_live_actionable_rejection_needs_read(campaign, monkeypatch):
    state, repo, config = campaign
    head = git(repo, "rev-parse", "HEAD")

    def command(self, request):
        reply = {"summary": "Trial", "artifacts": {"response": "ok"}}
        if request.role == "reviewer":
            reply = {
                "summary": "Rejected",
                "decision": "request-changes",
                **trial_review(head, head, "advance_incumbent"),
            }
        return workspace_reply(request, reply, read=False)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    run = engine.start_run(state, raw_config={**config, "budget": {"max_rounds": 1}})
    assert run["status"] == "failed" and not run["reconciliation"], run["stop_reason"]
    assert run["node_states"]["root/review"]["failure_kind"] == "incomplete_evidence_delivery"
    assert "read receipt" in run["stop_reason"]
    assert engine.is_retry_target_eligible(state, run, "root/review")


def test_rollback_checks_abandoned_head_under_lock(campaign):
    state, repo, _ = campaign
    base = git(repo, "rev-parse", "HEAD")
    candidate = commit(repo, 1)
    drift = commit(repo, 2)
    with pytest.raises(ValueError, match="HEAD"):
        ws_rollback.rollback_workspace_to_commit(
            repo,
            ws_rollback.WorkspaceRollbackRequest(
                target_head=base,
                run_id="a" * 16,
                decision_id="b" * 16,
                from_round=1,
                expected_abandoned_head=candidate,
                intent_dir=state.root,
            ),
        )
    assert git(repo, "rev-parse", "HEAD") == drift
    assert not git(repo, "for-each-ref", "refs/ergora")
    assert not ws_rollback.has_pending_rollback_intent(state.root, "b" * 16)


@pytest.mark.parametrize("drift", ["branch", "dirty", "head", "before_execute", "retry", "retry_identity"])
def test_workspace_drift_pauses_without_reset(campaign, drift):
    state, repo, config = campaign
    baseline = git(repo, "rev-parse", "HEAD")
    executed = []
    preserved = []

    def runner(req):
        path = req["leaf"]["path"]
        if path == "root/execute":
            executed.append(commit(repo, 1))
            if drift.startswith("retry"):
                return {"status": "failed", "error": "Interrupted trial"}
        if path == ("root/plan" if drift == "before_execute" else "root/review"):
            if drift == "dirty":
                (repo / "model.py").write_text("work in progress")
            elif drift == "branch":
                git(repo, "switch", "-qc", "external")
            else:
                commit(repo, 2)
            preserved.append(git(repo, "rev-parse", "HEAD"))
        review = trial_review(executed[0], baseline, "discard_to_incumbent") if path == "root/review" else {}
        return {"status": "succeeded", "summary": "Test", "verdict": "request-changes", "result": review}

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    if drift.startswith("retry"):
        assert run["status"] == "failed"
        if drift == "retry_identity":
            original = repo.rename(repo.with_name("original"))
            git(original, "clone", "--quiet", ".", str(repo))
        preserved.extend(executed)
        record_native_failure(state, run, "root/execute", "failed")
        run = engine.retry_failed_run(state, run["run_id"], leaf_runner=runner)
    assert run["status"] == "needs_reconciliation", run.get("stop_reason")
    assert len(executed) == int(drift != "before_execute")
    assert git(repo, "rev-parse", "HEAD") == preserved[0]
    assert not git(repo, "for-each-ref", "refs/ergora/abandoned")
    if drift == "dirty":
        assert (repo / "model.py").read_text() == "work in progress"


def test_ten_round_ledger_pressure_and_frozen_allowance(campaign):
    state, repo, config = campaign
    opening = git(repo, "rev-parse", "HEAD")
    config["budget"] = {"max_rounds": 10, "max_prompt_bytes": 32_768}
    config["inputs"] = {"extra": {"hard_constraints": ["Preserve summation order"]}}
    plans = []

    def runner(req):
        path, text = req["leaf"]["path"], req["task_text"]
        assert _projections.AUTHOR_REVISION_GUARD not in text and _projections.REVIEWER_REVISION_GUARD not in text
        if path == "root/plan":
            plans.append(text)
            return {"status": "succeeded", "summary": "Plan"}
        if path == "root/execute":
            assert 0 < req["hard_timeout_seconds"] <= 7080
            assert "remaining_wall_seconds=" in text and "capture_teardown_reserve_seconds=120" in text
            assert "effective_leaf_seconds=7080" in text
            observations = [f"lead-{req['round']}", "second idea", "third idea"]
            return {
                "status": "succeeded",
                "result": {
                    "summary": "Diagnostic",
                    "artifacts": {"response": json.dumps({"advisory_observations": observations})},
                },
            }
        assert "lead-" not in text and "advisory_observations" not in text
        scope = [{"workload": "short sequences", "finding": "launch bound falsified"}] if req["round"] == 1 else []
        return {
            "status": "succeeded",
            "verdict": "request-changes",
            "result": {
                "summary": "Below target " + "x" * 5000,
                **trial_review(opening, opening, "diagnostic_only", constraints=scope),
            },
        }

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    assert len(plans) == 10
    assert sum(len(note["note"]) for note in run["feedback_notes"]) > config["budget"]["max_prompt_bytes"]
    ledger = json.loads(plans[-1].split("Experiment Ledger (host-settled):\n")[1].splitlines()[0])
    assert ledger["contract"]["hard_constraints"] == ["Preserve summation order"]
    assert ledger["prior_trial"]["advisory_observations"] == ["lead-9", "second idea"]
    assert ledger["falsified_constraints"][0]["round"] == 1
    assert "launch bound falsified" in plans[-1] and "short sequences" in plans[-1]
    assert [item["round"] for item in ledger["trajectory"]] == [6, 7, 8, 9]

    original = {**run, "admission": {k: v for k, v in run["admission"].items() if k != "ledger_window"}}
    full = _rounds.experiment_ledger(original, 10, ledger["contract"])
    assert len(full["trajectory"]) == 9
    assert ledger["archived_trajectory"] == {"count": 5, "sha256": workflow_support.sha(full["trajectory"][:5])}
    planner = run["leaves"][0]
    node = run["round_history"][1]["node_states"]["root/plan"]
    attempt = _tasks.OpeningAttempt(2, node["last_run_id"])
    opening_bytes = _task_context.shared_task_prefix(run, "root/plan", dispatch_round=2)
    request = {"shared_task_bytes": len(opening_bytes)}
    _tasks.verify_opening_rendering(plans[1].encode(), run, planner, attempt, request)
    with pytest.raises(ValueError, match="opening"):
        _tasks.verify_opening_rendering(
            plans[1].replace("launch bound", "wrong").encode(), run, planner, attempt, request
        )
    directory = _store.run_dir(state, run["run_id"])
    composition = workflows.inspect_manifest(directory / "manifest", material=True)["composition"]
    run["config"]["budget"]["max_prompt_bytes"] = run["admission"]["prompt_budgets"]["root/plan"]["base_compiled_bytes"]
    with pytest.raises(workflows.PromptCapacityError, match="protected Experiment Ledger"):
        _tasks._fit_leaf_task(run, composition, planner, ([], {}, None), run_dir=directory)


def test_capture_index_and_post_acceptance_failure(campaign, tmp_path, monkeypatch):
    import re

    state, repo, _ = campaign
    baseline = git(repo, "rev-parse", "HEAD")
    git(repo, "commit", "--allow-empty", "-qm", "Same tree")
    start = git(repo, "rev-parse", "HEAD")
    candidate = commit(repo, 2)
    directory = _store.run_dir(state, "a" * 16, create=True)
    attempt = "b" * 32
    drop, ident = ws_drops.create_round_evidence_dir(directory, 1, attempt, exclusive=True)
    (drop / "sample.log").write_bytes(b"sample one\rprogress\r\n## Embedded heading\nsample two\n")
    use_host_acceptance_abi(monkeypatch)
    check = {
        "argv": ["/bin/sh", "-c", "printf 'first\nsecond'; printf warning >&2"],
        "timeout_seconds": 10,
        "expose_output": True,
    }
    receipt, artifact = ws_capture.capture_round_evidence(
        directory,
        repo,
        ws_identity.CaptureRequest(
            "root/execute",
            attempt,
            1,
            baseline,
            start,
            drop,
            expected_drop_identity=ident,
            acceptance_command=check,
        ),
    )
    assert receipt["acceptance_check"]["passed"] and receipt["acceptance_check"]["head"] == candidate
    lines = (directory / "artifacts/workspace" / artifact["handle"]["locator"]).read_text().splitlines()
    assert "## Section Index" in lines[:10] and "Cumulative Diff" not in "\n".join(lines)
    ranges = re.findall(r"^- L(\d+)-L(\d+) (.+)$", "\n".join(lines), re.M)
    assert len(ranges) == 7
    assert "sample.log" in "\n".join(lines)
    last = 0
    for first, end, label in ranges:
        assert int(first) == last + 1
        assert lines[int(first) - 1].startswith("# " if label == "Header" else "## " + label)
        last = int(end)
        assert lines[last - 1] == "```"
    assert last == len(lines)
    assert (
        ws_seal.load_verified_round_capture(
            directory, instance="root/execute", agent_run_id=attempt, expected_round=1
        )[0]
        == receipt
    )
    failed = {**receipt, "post_acceptance_status_ok": False}
    projected = _task_context._workspace_receipt_entry(
        "root/execute", {"workspace_receipt": failed, "workspace_artifact": artifact}
    )
    assert projected is not None
    assert projected["working_tree_dirty"] is True
    assert "UNVERIFIED" in "\n".join(ws_capture.render_workspace_receipt_lines(failed))


@pytest.mark.parametrize(
    "case", ["missing", "diagnostic", "wrong_comparator", "wrong_candidate", "failed_check", "unverified_check"]
)
def test_invalid_advance_requires_verified_trial_before_rollback(campaign, monkeypatch, case):
    state, repo, config = campaign
    baseline = git(repo, "rev-parse", "HEAD")
    config.update(auto_accept=True, budget={"max_rounds": 1})
    if case.endswith("check"):
        use_host_acceptance_abi(monkeypatch)
        config["acceptance_command"] = {"argv": ["/bin/sh", "-c", "exit 1" if case == "failed_check" else "exit 0"]}

    def runner(req):
        if req["leaf"]["path"] == "root/execute":
            commit(repo, 1)
        if case == "unverified_check" and req["leaf"]["path"] == "root/review":
            directory = _store.run_dir(state, req["run_id"])
            sidecar, = (directory / "artifacts/workspace").glob("ws-*.receipt.json")
            document = json.loads(sidecar.read_bytes())
            check = document["receipt"]["acceptance_check"]
            assert check["passed"] and check["sandboxed"]
            check["argv"] = ["other"]
            sidecar.chmod(0o600)
            sidecar.write_text(json.dumps(document), encoding="utf-8")
            sidecar.chmod(0o400)
        candidate = git(repo, "rev-parse", "HEAD")
        result = trial_review(
            baseline if case == "wrong_candidate" else candidate,
            candidate if case == "wrong_comparator" else baseline,
            "diagnostic_only" if case == "diagnostic" else "advance_incumbent",
        )
        return {"status": "succeeded", "verdict": "approve", "result": {} if case == "missing" else result}

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    if case != "failed_check":
        assert git(repo, "rev-parse", "HEAD") != baseline
        assert not run.get("settlement")
        if case == "unverified_check":
            assert run["status"] == "needs_reconciliation"
        else:
            assert run["status"] == "failed"
            assert run["node_states"]["root/review"]["failure_kind"] == "invalid_trial_feedback"
        return
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    assert run["settlement"]["downgrade_reason"] == "acceptance_command_failed:nonzero_exit:1"
    assert git(repo, "rev-parse", "HEAD") == run["working_incumbent_head"] == baseline
    assert run["acceptance_report"]["candidate_disposition"] == "discard_to_incumbent"
    assert run["acceptance_report"]["acceptance_command"]["checks"][0]["reason"] == "nonzero_exit:1"
    from ergora.autopilot.state import _events

    directory = _store.run_dir(state, run["run_id"])
    events = list(_events._iter_events(directory))
    names = [e["event"] for e in events]
    event, = [e for e in events if e["event"] == "trial_disposition_downgraded"]
    assert event["details"]["downgrade_reason"] == run["settlement"]["downgrade_reason"]
    assert names.index("trial_disposition_downgraded") < names.index("checkpoint_waiting")


def test_trial_downgrade_event_persists_across_continuing_round(campaign, monkeypatch):
    from ergora.autopilot.state import _events

    state, repo, config = campaign
    use_host_acceptance_abi(monkeypatch)
    check = ["/bin/sh", "-c", 'read -r line < model.py && test "$line" = "VALUE = 2"']
    config.update(budget={"max_rounds": 2}, acceptance_command={"argv": check})
    baseline = git(repo, "rev-parse", "HEAD")

    def runner(req):
        if req["leaf"]["path"] == "root/execute":
            commit(repo, req["round"])
            return {"status": "succeeded", "result": {"summary": "Edited"}}
        if req["leaf"]["path"] == "root/review":
            head = git(repo, "rev-parse", "HEAD")
            verdict = "request-changes" if req["round"] == 1 else "approve"
            return {"status": "succeeded", "verdict": verdict, "result": trial_review(head, baseline, "advance_incumbent")}
        return {"status": "succeeded", "result": {"summary": "Plan"}}

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert run["round"] == 2
    assert run["settlement"]["candidate_disposition"] == "advance_incumbent"
    events = list(_events._iter_events(_store.run_dir(state, run["run_id"])))
    downgrades = [e for e in events if e["event"] == "trial_disposition_downgraded"]
    assert len(downgrades) == 1 and downgrades[0]["details"]["round"] == 1
    assert downgrades[0]["details"]["downgrade_reason"] == "acceptance_command_failed:nonzero_exit:1"
    r2_start = next(e for e in events if e["event"] == "round_started" and e["details"]["round"] == 2)
    assert downgrades[0]["seq"] < r2_start["seq"]


def test_custom_trial_settlement_preserves_full_verified_constraints(campaign):
    state, repo, config = campaign
    head = git(repo, "rev-parse", "HEAD")
    constraints = ["a" * 900] * 11

    def runner(req):
        result = trial_review(head, head, "diagnostic_only", constraints=constraints)
        return {"status": "succeeded", "verdict": "approve", "result": result}

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert run["settlement"]["falsified_constraints"] == constraints
    assert len(run["node_states"]["root/review"]["response_excerpt"]) <= 8192


def test_custom_leaf_timeout_uses_the_admitted_workflow_wall(campaign, tmp_path):
    state, _, config = campaign
    config["workflow"] = install_trial_workflow(state, tmp_path / "study")
    config["budget"] = {"leaf_timeout_seconds": 2400}
    options = engine.StartOptions(auto_advance=False)
    run = engine.start_run(state, raw_config=config, options=options)
    assert run["config"]["budget"]["wall_seconds"] == 28800
    assert run["admission"]["resolved_timeouts"]["root/run-trial"]["leaf_timeout_seconds"]["value"] == 2400
    with pytest.raises(ValueError, match="must not exceed budget.wall_seconds"):
        engine.start_run(state, raw_config={**config, "budget": {**config["budget"], "wall_seconds": 1800}}, options=options)
    config["workflow"] = install_reader(state, tmp_path, "plan")
    with pytest.raises(ValueError, match="must not exceed budget.wall_seconds"):
        engine.start_run(state, raw_config=config, options=options)


def test_pre_policy_executor_grant_and_new_admission(campaign):
    state, _, config = campaign
    config.pop("budget")
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    budget = run["config"]["budget"]
    assert [
        budget[k] for k in ("wall_seconds", "leaf_timeout_seconds", "inactivity_timeout_seconds", "max_rounds")
    ] == [
        28800,
        7200,
        1800,
        12,
    ]
    writer = run["leaves"][1]
    assert _agent_receipts.extended_wall_grant(run, writer) == 7200
    path = writer["path"]
    run_dir = _store.run_dir(state, run["run_id"])
    policy = run["admission"]["resolved_timeouts"][path]
    assert _tickets._frozen_timeout_policy(run, path, run_dir=run_dir) == policy
    with pytest.raises(ValueError, match="requires a frozen timeout policy"):
        _tickets._frozen_timeout_policy(run, path)
    policy["leaf_timeout_seconds"]["value"] = 4200
    with pytest.raises(ValueError, match="timeout policies differ from the original admission"):
        _tickets._frozen_timeout_policy(run, path, run_dir=run_dir)


@pytest.mark.parametrize("sequence", [("discard", "discard"), ("discard", "discard", "advance")])
def test_stagnation_is_observational_and_resets_on_advance(campaign, sequence, capsys):
    from ergora.autopilot import supervisor
    from ergora.interfaces.cli import main

    state, repo, config = campaign
    baseline = git(repo, "rev-parse", "HEAD")
    config["budget"] = {"max_rounds": len(sequence)}
    calls = []

    def runner(req):
        path, number = req["leaf"]["path"], req["round"]
        calls.append(path)
        kind = sequence[number - 1]
        if path == "root/execute":
            commit(repo, number)
        if path != "root/review":
            assert "stagnation_advisory" not in req["task_text"]
            return {"status": "succeeded", "summary": "Done"}
        disposition = "advance_incumbent" if kind == "advance" else "discard_to_incumbent"
        response = trial_review(git(repo, "rev-parse", "HEAD"), baseline, disposition, delta="Regression of 3 ms")
        return {"status": "succeeded", "verdict": "request-changes", "result": response}

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert calls == ["root/plan", "root/execute", "root/review"] * len(sequence)
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    events = engine.read_run_events(state, run["run_id"], after_seq=0, limit=500)["events"]
    notices = [e["details"] for e in events if e["event"] == "stagnation_advisory"]
    assert len(notices) == 1 and notices[0]["round"] == 2
    if sequence == ("discard", "discard"):
        advisory = run["stagnation_advisory"]
        assert advisory["consecutive_non_advancing"] == 2 and advisory["triggered"]
        assert advisory["working_incumbent_head"] == baseline and advisory["reasons"]
        assert advisory["recommended_action"] == "consider_training_optimization_fork"
        assert notices == [{"round": 2, **advisory}]
        # A rollback boundary must split the window even when it restores the same head.
        reset = {**run, "rollback_history": [{"new_round": 2, "target_head": baseline, "to_round": 1}]}
        assert _rounds.stagnation_advisory(reset) is None
        assert "training-optimization-fork" in supervisor._format_run_summary(run)[0]
        assert main(["--home", str(state.root), "workflow", "autopilot", "status", run["run_id"], "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["stagnation_advisory"] == advisory
    else:
        assert "stagnation_advisory" not in run
        assert run["working_incumbent_head"] != baseline


def _advisory_round(number, kind, baseline):
    diagnostic = kind in {"diagnostic", "pure_diagnostic", "falsified_diagnostic"}
    candidate = baseline if diagnostic else f"{number:040x}"
    delta = "Regression of 3 ms"
    if kind == "incomplete":
        delta = ""
    elif kind == "prose":
        delta = ("Measured +0.6 pp MFU but failed parity; causal attribution of drift remains unverified and inconclusive."
                 if number == 1 else "Measured -0.2 pp MFU regression.")
    elif diagnostic:
        delta = f"Round {number} measured delta"
    constraints = [f"Candidate {number} regressed throughput by 4%"] if kind == "falsified_diagnostic" else []
    review = trial_review(candidate, baseline, "diagnostic_only" if diagnostic else "discard_to_incumbent",
                          constraints=constraints, delta=delta)
    if kind in {"confounded", "evidence_incomplete"}:
        payload = json.loads(review["artifacts"]["response"])
        review["artifacts"]["response"] = json.dumps({**payload, kind: True})
    artifact = workflow_support.sha({"candidate": candidate, "round": number})
    writer = {"workspace_receipt": {"round_start_head": baseline, "round_end_head": candidate},
              "workspace_artifact": {"sha256": artifact}}
    if kind == "invalid":
        with pytest.raises(_agent_receipts.InvalidTrialFeedbackError, match="artifacts.response"):
            _agent_receipts.validate_trial_review_document({"decision": "request-changes"})
        return {"round": number, "node_states": {"root/execute": writer, "root/review": {"status": "failed"}}}
    trial = _agent_receipts.validate_trial_review_document(
        {"decision": "request-changes", **review}, expected_candidate=candidate, expected_comparator=baseline,
    )
    digest = workflow_support.sha(review)
    return {
        "round": number,
        "settlement": {**trial, "round": number, "working_incumbent_head": baseline,
                       "artifact_sha256": artifact, "review_sha256": digest},
        "node_states": {"root/execute": writer, "root/review": {"output_sha256": digest}},
    }


@pytest.mark.parametrize(("sequence", "triggered"), [
    (("diagnostic", "discard"), False),
    (("discard", "invalid"), False),
    (("discard", "confounded"), False),
    (("incomplete", "discard"), False),
    (("discard", "evidence_incomplete"), False),
    (("discard", "discard", "invalid"), False),
    (("prose", "prose"), True),
    (("falsified_diagnostic", "falsified_diagnostic"), True),
    (("falsified_diagnostic", "discard"), True),
    (("pure_diagnostic", "pure_diagnostic"), False),
], ids=["diagnostic_then_discard", "invalid", "confounded", "missing_delta", "evidence_incomplete",
        "invalid_after_trigger", "prose_keywords", "two_falsified_diagnostics", "falsified_then_discard",
        "two_pure_profiling_diagnostics"])
def test_stagnation_advisory_requires_consecutive_measured_trials(sequence, triggered):
    baseline = "a" * 40
    leaves = [
        {"path": "root/plan", "role": "experiment-planner", "readonly_safe": True, "permissions": {"read": ["workspace"]}},
        {"path": "root/execute", "role": "implementer", "depends_on": ["root/plan"], "ref": {"id": "writer"},
         "permissions": {"write": ["workspace"], "shell": True}},
        {"path": "root/review", "role": "reviewer", "depends_on": ["root/execute"], "ref": {"id": "auditor"},
         "readonly_safe": True, "review_requirement": "required"},
    ]
    run = {"working_incumbent_head": baseline, "leaves": leaves}
    history = []
    for number, kind in enumerate(sequence, 1):
        entry = _advisory_round(number, kind, baseline)
        advisory = _rounds.stagnation_advisory({**run, **entry, "round_history": history})
        if number == 2 and (triggered or sequence[:2] == ("discard", "discard")):
            assert advisory and advisory["triggered"] is True and advisory["consecutive_non_advancing"] == 2
        else:
            assert advisory is None
        history.append(entry)


def _metered_workspace_reply(request, reply, *, drop_file: tuple[str, str] | None = None, require_file: tuple[str, str] | None = None):
    usage = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}
    argv, stdin_text = workspace_reply(request, reply, usage=usage)
    prefix = ""
    if drop_file is not None:
        name, text = drop_file
        prefix += (
            f"import os, pathlib; (pathlib.Path(os.environ['ERGORA_ROUND_EVIDENCE_DIR']) / {name!r}).write_text({text!r}, encoding='utf-8'); "
        )
    if require_file is not None:
        name, expected = require_file
        prefix += (
            f"import os, pathlib; "
            f"actual = (pathlib.Path(os.environ['ERGORA_ROUND_EVIDENCE_DIR']) / {name!r}).read_text(encoding='utf-8'); "
            f"assert actual == {expected!r}, actual; "
        )
    argv[2] = prefix + argv[2]
    return argv, stdin_text


@pytest.mark.usefixtures("source_task_mcp")
def test_workspace_external_wait_pauses_resolves_resumes_and_advances_incumbent(campaign, monkeypatch, capsys):
    state, repo, config = campaign
    baseline = git(repo, "rev-parse", "HEAD")
    config["budget"] = {"max_rounds": 1, "wall_seconds": 60}
    now_t = [1000.0]
    exec_calls: list[dict[str, object]] = []
    candidate_head: list[str] = []
    run_id_holder: list[str] = []

    def command(self, request):
        scope = json.loads(Path(request.task_mcp["args"][-3]).read_bytes())
        if request.role == "experiment-planner":
            now_t[0] += 2.0
            return _metered_workspace_reply(request, {"summary": "Plan", "artifacts": {"response": "Test candidate"}})
        if request.role == "implementer":
            attempt_idx = len(exec_calls) + 1
            if attempt_idx == 1:
                now_t[0] += 12.0
                c1 = commit(repo, 1)
                candidate_head.append(c1)
                exec_calls.append({"attempt": 1, "prompt": request.prompt})
                payload = {
                    "external_wait": {
                        "provider": "slurm-gpu",
                        "external_handle": "job-42",
                        "summary": "Queued 8xGPU benchmark",
                        "resume_hint": "Read metrics.json",
                    }
                }
                return _metered_workspace_reply(
                    request,
                    {"summary": "Queued", "artifacts": {"response": json.dumps(payload)}},
                    drop_file=("pre_pause_receipt.txt", "pinned-candidate=C1\n"),
                )
            now_t[0] += 5.0
            live = engine.inspect_run(state, run_id_holder[0])
            exec_calls.append({
                "attempt": attempt_idx,
                "prompt": request.prompt,
                "retry_context": dict(live["node_states"]["root/execute"].get("retry_context") or {}),
                "agent_run_id": live["in_flight"]["agent_run_id"],
                "diag_map": dict(live.get("dispatched_retry_diagnostics_by_attempt") or {}),
            })
            return _metered_workspace_reply(
                request,
                {"summary": "Measured", "artifacts": {"response": "Completed external benchmark"}},
                require_file=("pre_pause_receipt.txt", "pinned-candidate=C1\n"),
            )
        now_t[0] += 3.0
        assert scope["repo_view"]["commit"] == candidate_head[0]
        reply = {
            "summary": "Verified improvement",
            "decision": "approve",
            **trial_review(candidate_head[0], baseline, "advance_incumbent", delta="+12% throughput"),
        }
        return _metered_workspace_reply(request, reply)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    paused = engine.start_run(state, raw_config=config, options=engine.StartOptions(clock=lambda: now_t[0]))
    run_id_holder.append(paused["run_id"])
    assert paused["status"] == "waiting_external", paused.get("stop_reason")
    assert len(exec_calls) == 1
    c1 = candidate_head[0]
    attempt1_id = paused["in_flight"]["agent_run_id"]
    op = external_ops.operation_for_attempt(state, paused["run_id"], attempt1_id)
    assert op is not None and op["state"] == "running_external"
    assert op["provider"] == "slurm-gpu" and op["external_handle"] == "job-42"
    assert op["result_document"]["kind"] == "agent_external_wait" and op["result_document"]["paused_head"] == c1

    exec_node = paused["node_states"]["root/execute"]
    assert exec_node["workspace_round"]["start_head"] == baseline and exec_node["workspace_round"]["interrupted_head"] == c1
    assert exec_node.get("workspace_receipt") is None
    assert paused["pending_window_seconds"] >= 12.0
    assert paused["resource_meter"]["attempt_total_leaf_wall_ms"] is not None

    events = engine.read_run_events(state, paused["run_id"], after_seq=0, limit=500)["events"]
    wait_events = [e["details"] for e in events if e["event"] == "external_wait_recorded"]
    assert len(wait_events) == 1 and wait_events[0]["op_id"] == op["op_id"] and wait_events[0]["elapsed_seconds"] >= 12.0

    # Advance clock by 400s (> 60s wall_seconds budget): wait time is NOT charged and idempotent advance stays paused.
    now_t[0] += 400.0
    still_waiting = engine.advance_run(state, paused["run_id"], clock=lambda: now_t[0])
    assert still_waiting["status"] == "waiting_external" and len(exec_calls) == 1
    assert still_waiting["fencing_epoch"] == paused["fencing_epoch"]
    assert still_waiting["execution_elapsed_seconds"] == paused["execution_elapsed_seconds"]

    # Operator resolves complete via CLI; repeated --complete returns exit code 2 without altering state.
    assert cli.main([
        "--home", str(state.root), "resolve", op["op_id"], "--complete", "--note", "Benchmark finished", "--json",
    ]) == 0
    resolved = json.loads(capsys.readouterr().out)
    assert resolved["state"] == "succeeded" and resolved["result_document"]["resolved_note"] == "Benchmark finished"
    assert cli.main(["--home", str(state.root), "resolve", op["op_id"], "--complete", "--note", "Duplicate"]) == 2
    assert "in state succeeded" in capsys.readouterr().err
    op_after = external_ops.operation_for_attempt(state, paused["run_id"], attempt1_id)
    assert op_after is not None and op_after["result_document"]["resolved_note"] == "Benchmark finished"

    # Resuming runs within remaining budget, carries pre-pause drop into final capture, and advances incumbent.
    settled = engine.advance_run(state, paused["run_id"], clock=lambda: now_t[0])
    assert settled["status"] == "awaiting_acceptance", settled.get("stop_reason")
    assert len(exec_calls) == 2
    assert 18.0 <= settled["execution_elapsed_seconds"] < 40.0
    assert settled["resource_meter"]["attempt_total_leaf_wall_ms"] is not None
    attempt2 = exec_calls[1]
    retry_ctx = attempt2["retry_context"]
    assert isinstance(retry_ctx, dict) and retry_ctx["failure_kind"] == "external_wait_resolved" and retry_ctx["head_changed"] is True
    prompt2 = str(attempt2["prompt"])
    assert "Retry Failure Diagnostic:" in prompt2 and op["op_id"] in prompt2 and "slurm-gpu:job-42" in prompt2
    assert "Read metrics.json" in prompt2 and "Benchmark finished" in prompt2
    assert attempt2["agent_run_id"] in settled["dispatched_retry_diagnostics_by_attempt"]

    receipt = settled["node_states"]["root/execute"]["workspace_receipt"]
    assert receipt["round_start_head"] == baseline and receipt["round_end_head"] == c1
    assert "pre_pause_receipt.txt" in (receipt.get("evidence_paths") or ())
    assert settled["working_incumbent_head"] == c1

    # Accepting produces a completed run verifiable by observer_input.read and observer_input.lesson_evidence.
    completed = engine.decide_run(state, paused["run_id"], action="approve")
    assert completed["status"] == "completed"
    run_dir = state.root / "autopilot" / "runs" / paused["run_id"]
    snapshot = workflows.inspect_manifest(run_dir / "manifest")["manifest"]["root"]["digest"]
    observed = observer_input.read(state, "demo", paused["run_id"], snapshot)
    assert observed["tokens"] == 480 and attempt1_id in observed["failed_attempts"]
    lessons = observer_input.lesson_evidence(state, "demo", paused["run_id"], snapshot)
    assert lessons["verified"] is True and lessons["metered_tokens"] == 480
    assert observer_input.read_incident_projection(state, paused["run_id"])["completeness"] == "verified"
    (run_dir / "artifacts/workspace" / f"ws-{attempt1_id}.md").write_text("Unexpected pre-resume report")
    assert observer_input.read_incident_projection(state, paused["run_id"])["completeness"] == "incomplete"


def test_workspace_external_wait_tamper_while_paused_fails_closed(campaign):
    state, repo, config = campaign
    config["budget"] = {"max_rounds": 1}
    exec_calls = 0

    def runner(req):
        nonlocal exec_calls
        if req["leaf"]["path"] == "root/execute":
            exec_calls += 1
            commit(repo, 1)
            payload = {"external_wait": {"provider": "slurm", "external_handle": "job-99", "summary": "Queued job"}}
            return {"status": "succeeded", "result": {"artifacts": {"response": json.dumps(payload)}}}
        return {"status": "succeeded", "summary": "Done"}

    paused = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert paused["status"] == "waiting_external" and exec_calls == 1
    op = external_ops.operation_for_attempt(state, paused["run_id"], paused["in_flight"]["agent_run_id"])
    assert op is not None

    c2 = commit(repo, 2)
    external_ops.resolve_external_operation(state, op["op_id"], action="complete")
    resumed = engine.advance_run(state, paused["run_id"], leaf_runner=runner)
    assert resumed["status"] == "needs_reconciliation"
    assert "Workspace HEAD differs from the expected trial commit" in (resumed.get("stop_reason") or "")
    assert exec_calls == 1 and git(repo, "rev-parse", "HEAD") == c2


@pytest.mark.parametrize(
    "raw_response",
    [
        json.dumps({"external_wait": {"provider": "slurm", "external_handle": "j1", "summary": "wait", "extra": 1}}),
        json.dumps({"external_wait": {"provider": "../bad slug", "external_handle": "j1", "summary": "wait"}}),
        json.dumps({"external_wait": {"provider": "slurm", "external_handle": "j1\x07", "summary": "wait"}}),
        json.dumps({"external_wait": {"provider": "slurm", "external_handle": '{"id": 1}', "summary": "wait"}}),
        json.dumps({"external_wait": "not-a-dict"}),
        json.dumps({"external_wait": None}),
        json.dumps({"external_wait": {"provider": "slurm", "external_handle": "j1", "operation_key": False, "summary": "wait"}}),
        json.dumps({"external_wait": {"provider": "slurm", "external_handle": "j1", "operation_key": 0, "summary": "wait"}}),
        '{"external_wait": {"provider": "a", "external_handle": "1", "summary": "x"}, "external_wait": {"provider": "b", "external_handle": "2", "summary": "y"}}',
        json.dumps({"external_wait": {"provider": "slurm", "external_handle": "j1", "summary": "x" * 33_000}}),
        '{"external_wait": {"provider": "slurm", "external_handle": "j1", "summary": "bad \\ud800 surrogate"}}',
        '{"external_\\u0077ait": {"provider": "a", "external_handle": "1", "summary": "x"}, "external_\\u0077ait": {"provider": "b", "external_handle": "2", "summary": "y"}}',
        '{"external_\\u0077ait": {"provider": "slurm", "external_handle": "j1", "summary": "' + "x" * 33_000 + '"}}',
    ],
    ids=[
        "unknown_key", "bad_provider_slug", "control_char", "json_handle", "non_dict",
        "null_handoff", "false_op_key", "zero_op_key", "duplicate_key", "oversized", "lone_surrogate",
        "escaped_duplicate_key", "escaped_oversized",
    ],
)
def test_external_wait_malformed_payloads_fail_with_invalid_external_wait(raw_response):
    document = {"artifacts": {"response": raw_response}}
    with pytest.raises(ValueError, match="external_wait") as rejected:
        external_ops.extract_agent_external_wait(document)
    outcome = _outcomes.apply_external_wait(_outcomes.LeafOutcome(status="succeeded", summary="Done"), document)
    assert outcome.status == "failed" and outcome.failure_kind == "invalid_external_wait"
    assert outcome.external_wait_handoff is None
    assert outcome.error == str(rejected.value) and outcome.failure_diagnostic == {"error": outcome.error}


def test_invalid_external_wait_persists_failure_without_operation(campaign):
    raw_response = '{"external_wait": null}'
    state, _, config = campaign
    config["budget"] = {"max_rounds": 1}

    def runner(req):
        if req["leaf"]["path"] == "root/execute":
            return {"status": "succeeded", "result": {"artifacts": {"response": raw_response}}}
        return {"status": "succeeded", "summary": "Done"}

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert run["status"] == "failed"
    assert run["node_states"]["root/execute"]["failure_kind"] == "invalid_external_wait"
    _, persisted = _store.load_run_state(State(state.root), run["run_id"])
    assert persisted["status"] == "failed"
    assert persisted["node_states"]["root/execute"]["failure_kind"] == "invalid_external_wait"
    assert "Invalid external_wait" in persisted["stop_reason"] == run["stop_reason"]
    with state.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM external_operations WHERE run_id=?", (run["run_id"],)).fetchone()[0] == 0


def test_readonly_leaf_external_wait_cannot_suspend_run(campaign):
    state, repo, config = campaign
    baseline = git(repo, "rev-parse", "HEAD")
    config["budget"] = {"max_rounds": 1}
    seen: list[str] = []

    def runner(req):
        path = req["leaf"]["path"]
        seen.append(path)
        if path == "root/plan":
            payload = {"external_wait": {"provider": "slurm", "external_handle": "j1", "summary": "Should be ignored"}}
            return {"status": "succeeded", "result": {"artifacts": {"response": json.dumps(payload)}}}
        if path == "root/review":
            return {
                "status": "succeeded",
                "verdict": "request-changes",
                "result": trial_review(baseline, baseline, "diagnostic_only", delta="noop"),
            }
        return {"status": "succeeded", "summary": "Done"}

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    assert seen == ["root/plan", "root/execute", "root/review"]
    with state.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM external_operations WHERE run_id=?", (run["run_id"],)).fetchone()[0] == 0


@pytest.mark.parametrize("mode", ["abandon", "stop_idle", "stop_race", "complete_before_stop"])
def test_external_wait_abandon_stop_and_stop_race_transitions(campaign, capsys, mode):
    state, repo, config = campaign
    config["budget"] = {"max_rounds": 1}
    now_t = [500.0]

    def runner(req):
        if req["leaf"]["path"] == "root/execute":
            now_t[0] += 9.0
            commit(repo, 1)
            if mode == "stop_race":
                engine.stop_run(state, req["run_id"], reason="operator race stop")
            payload = {"external_wait": {"provider": "slurm", "external_handle": "job-7", "summary": "Queued job"}}
            return {"status": "succeeded", "result": {"artifacts": {"response": json.dumps(payload)}}}
        return {"status": "succeeded", "summary": "Done"}

    run = engine.start_run(
        state, raw_config=config, options=engine.StartOptions(leaf_runner=runner, clock=lambda: now_t[0]),
    )
    if mode == "stop_race":
        assert run["status"] == "stopped" and not run["in_flight"]
        assert run["node_states"]["root/execute"]["status"] == "cancelled"
        assert run["execution_elapsed_seconds"] >= 9.0
        with state.connect() as db:
            assert db.execute("SELECT COUNT(*) FROM external_operations WHERE run_id=?", (run["run_id"],)).fetchone()[0] == 0
        return

    assert run["status"] == "waiting_external"
    attempt_id = run["in_flight"]["agent_run_id"]
    op = external_ops.operation_for_attempt(state, run["run_id"], attempt_id)
    assert op is not None

    if mode == "abandon":
        assert cli.main(["--home", str(state.root), "resolve", op["op_id"], "--abandon"]) == 0
        capsys.readouterr()
        stopped = engine.advance_run(state, run["run_id"], leaf_runner=runner, clock=lambda: now_t[0])
        events = engine.read_run_events(state, run["run_id"], after_seq=0, limit=500)["events"]
        resolved_ev = [e["details"] for e in events if e["event"] == "external_operation_resolved"]
        assert len(resolved_ev) == 1 and resolved_ev[0]["cleanup"] == "operator_managed"
        expected_op_state = "abandoned"
    elif mode == "complete_before_stop":
        # Competing resolution: --complete commits before stop_run refreshes; stop_run still cancels cleanly.
        external_ops.resolve_external_operation(state, op["op_id"], action="complete", note="raced complete")
        stopped = engine.stop_run(state, run["run_id"], reason="stop beat advance")
        events = engine.read_run_events(state, run["run_id"], after_seq=0, limit=500)["events"]
        assert len([e for e in events if e["event"] == "external_operation_resolved"]) == 1
        expected_op_state = "succeeded"
    else:
        # Durable STOP blocks a subsequent --complete.
        _store.write_stop_flag(_store.run_dir(state, run["run_id"]), run["run_id"], "operator idle stop")
        with pytest.raises(ValueError, match="has been stopped"):
            external_ops.resolve_external_operation(state, op["op_id"], action="complete")
        stopped = engine.stop_run(state, run["run_id"], reason="operator idle stop")
        expected_op_state = "abandoned"

    assert stopped["status"] == "stopped" and not stopped["in_flight"]
    assert stopped["reconciliation"] is None
    assert stopped["execution_elapsed_seconds"] >= 9.0
    assert stopped["node_states"]["root/execute"]["status"] == "cancelled"
    assert "external_wait" not in stopped["node_states"]["root/execute"]
    op_after = external_ops.operation_for_attempt(state, run["run_id"], attempt_id)
    assert op_after is not None and op_after["state"] == expected_op_state and external_ops.is_agent_external_wait(op_after)


@pytest.mark.usefixtures("source_task_mcp")
def test_native_malformed_external_wait_supports_retry_failed_and_lesson_evidence(campaign, monkeypatch):
    state, repo, config = campaign
    baseline = git(repo, "rev-parse", "HEAD")
    config["budget"] = {"max_rounds": 1}
    attempts = 0

    def command(self, request):
        nonlocal attempts
        if request.role == "implementer":
            attempts += 1
            if attempts == 1:
                # Lone surrogate INSIDE first 500 chars + >500-char unknown key tests both sanitization and truncation parity.
                bad_raw = '{"external_wait": {"provider": "slurm", "external_handle": "j1", "summary": "w", "\\ud800' + ("k" * 560) + '": 1}}'
                return _metered_workspace_reply(request, {"summary": "Bad wait", "artifacts": {"response": bad_raw}},
                                                drop_file=("progress.txt", "Partial result"))
            return _metered_workspace_reply(request, {"summary": "Fixed", "artifacts": {"response": "Recovered cleanly"}})
        if request.role == "experiment-planner":
            return _metered_workspace_reply(request, {"summary": "Plan", "artifacts": {"response": "Proceed"}})
        return _metered_workspace_reply(
            request,
            {"summary": "Reviewed", "decision": "approve", **trial_review(baseline, baseline, "diagnostic_only", delta="noop")},
        )

    monkeypatch.setattr(AntigravityBackend, "command", command)
    run = engine.start_run(state, raw_config=config)
    assert run["status"] == "failed"
    assert run["node_states"]["root/execute"]["failure_kind"] == "invalid_external_wait"
    with state.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM external_operations WHERE run_id=?", (run["run_id"],)).fetchone()[0] == 0

    run_dir = state.root / "autopilot" / "runs" / run["run_id"]
    snapshot = workflows.inspect_manifest(run_dir / "manifest")["manifest"]["root"]["digest"]
    lessons = observer_input.lesson_evidence(state, "demo", run["run_id"], snapshot)
    assert lessons["verified"] is True and lessons["signals"][0]["signature"] == "host_validation/invalid_external_wait"

    retried = engine.retry_failed_run(state, run["run_id"])
    assert retried["status"] == "awaiting_acceptance", retried.get("stop_reason")
    assert attempts == 2
    prior = run["node_states"]["root/execute"]["last_run_id"]
    projection = observer_input.read_incident_projection(state, run["run_id"])
    assert projection["completeness"] == "verified"
    assert {row["attempt"] for row in projection["captures"]} == {prior, retried["node_states"]["root/execute"]["last_run_id"]}
    (run_dir / "artifacts/workspace" / f"ws-{prior}.receipt.json").unlink()
    assert observer_input.read_incident_projection(state, run["run_id"])["completeness"] == "incomplete"


@pytest.mark.usefixtures("source_task_mcp")
def test_external_wait_crash_recovery_reopened_state_and_tamper_boundaries(campaign, monkeypatch):
    state, repo, config = campaign
    baseline = git(repo, "rev-parse", "HEAD")
    config["budget"] = {"max_rounds": 1, "wall_seconds": 60, "min_leaf_start_seconds": 55}
    now_t = [2000.0]
    exec_calls = 0

    def command(self, request):
        nonlocal exec_calls
        if request.role == "experiment-planner":
            now_t[0] += 1.0
            return _metered_workspace_reply(request, {"summary": "Plan", "artifacts": {"response": "Run"}})
        if request.role == "implementer":
            exec_calls += 1
            if exec_calls == 1:
                now_t[0] += 11.0
                payload = {"external_wait": {"provider": "slurm", "external_handle": "job-crash", "summary": "Queued"}}
                return _metered_workspace_reply(request, {"summary": "Wait", "artifacts": {"response": json.dumps(payload)}})
            now_t[0] += 4.0
            return _metered_workspace_reply(request, {"summary": "Done", "artifacts": {"response": "Finished"}})
        now_t[0] += 1.0
        return _metered_workspace_reply(
            request,
            {"summary": "Reviewed", "decision": "approve", **trial_review(baseline, baseline, "diagnostic_only", delta="noop")},
        )

    monkeypatch.setattr(AntigravityBackend, "command", command)
    # Simulate a live HEAD inspection failure right after attempt 1 emits external_wait (before DB registration).
    real_git_head = ws_identity.git_head
    fail_once = {"armed": True}

    def flaky_git_head(ws: Path) -> str | None:
        if exec_calls == 1 and fail_once["armed"]:
            fail_once["armed"] = False
            raise OSError("transient git error")
        return real_git_head(ws)

    with monkeypatch.context() as patch:
        patch.setattr(ws_identity, "git_head", flaky_git_head)
        failed_live = engine.start_run(state, raw_config=config, options=engine.StartOptions(clock=lambda: now_t[0]))
    assert failed_live["status"] == "needs_reconciliation" and exec_calls == 1
    assert failed_live["execution_elapsed_seconds"] >= 11.0
    attempt_id = failed_live["in_flight"]["agent_run_id"]
    assert external_ops.operation_for_attempt(state, failed_live["run_id"], attempt_id) is None

    # If workspace HEAD changed after the unregistered crash, reopened recovery fails closed.
    c1 = commit(repo, 1)
    tampered = engine.advance_run(State(state.root), failed_live["run_id"], clock=lambda: now_t[0])
    assert tampered["status"] == "needs_reconciliation"
    assert "workspace HEAD changed" in (tampered.get("stop_reason") or "")
    assert external_ops.operation_for_attempt(state, failed_live["run_id"], attempt_id) is None

    # Restoring exact round_start_head recovers needs_reconciliation -> waiting_external WITHOUT double-charging elapsed time.
    git(repo, "reset", "--hard", baseline)
    recovered = engine.advance_run(State(state.root), failed_live["run_id"], clock=lambda: now_t[0])
    assert recovered["status"] == "waiting_external", recovered.get("stop_reason")
    op = external_ops.operation_for_attempt(state, recovered["run_id"], attempt_id)
    assert op is not None and op["state"] == "running_external" and op["result_document"]["paused_head"] == baseline
    assert recovered.get("pending_window_seconds", 0.0) == 0.0

    # Tampering persisted external_handle OR paused_head fails closed during reconciliation.
    with state.transaction() as db:
        db.execute("UPDATE external_operations SET external_handle=? WHERE op_id=?", ("hijacked-job", op["op_id"]))
    bad_handle = engine.advance_run(State(state.root), recovered["run_id"], clock=lambda: now_t[0])
    assert bad_handle["status"] == "needs_reconciliation" and "differs from the original" in (bad_handle.get("stop_reason") or "")
    with state.transaction() as db:
        bad_doc = {**op["result_document"], "paused_head": c1}
        db.execute(
            "UPDATE external_operations SET external_handle=?, result_document=? WHERE op_id=?",
            (op["external_handle"], json.dumps(bad_doc), op["op_id"]),
        )
    bad_rec = engine.advance_run(State(state.root), recovered["run_id"], clock=lambda: now_t[0])
    assert bad_rec["status"] == "needs_reconciliation" and "differs from the original" in (bad_rec.get("stop_reason") or "")

    # Restoring original op row, completing, and advancing finishes cleanly without double-charging attempt 1.
    with state.transaction() as db:
        db.execute("UPDATE external_operations SET result_document=? WHERE op_id=?", (json.dumps(op["result_document"]), op["op_id"]))
    external_ops.resolve_external_operation(State(state.root), op["op_id"], action="complete")
    paused = engine.advance_run(State(state.root), recovered["run_id"], clock=lambda: now_t[0])
    assert paused["pending_decision"]["reason"] == "insufficient_leaf_headroom"
    view = observer_input.read_incident_projection(state, paused["run_id"])
    assert view["completeness"] == "verified" and not view["captures"]
    assert any(item["attempt"] == attempt_id and item["verified"] for item in view["attempts"])
    decision = engine.DecisionOptions(expected_decision_id=paused["pending_decision"]["decision_id"],
                                      clock=lambda: now_t[0], wall_seconds=120)
    settled = engine.decide_run(state, paused["run_id"], "extend", decision)
    assert settled["status"] == "awaiting_acceptance", settled.get("stop_reason")
    assert exec_calls == 2
    assert 16.0 <= settled["execution_elapsed_seconds"] < 23.0


@pytest.mark.usefixtures("source_task_mcp")
def test_external_wait_fork_head_check_prompt_capacity_custom_string_and_failed_resume(campaign, monkeypatch):
    state, repo, base_config = campaign

    # 1) Non-trial training-optimization-fork pins paused HEAD, rejects tamper, reopens cleanly on ordinary advance,
    #    survives transient workspace lock contention via --retry-failed, and preserves mandatory retry diagnostics.
    fork_cfg = {**base_config, "workflow": "training-optimization-fork", "budget": {"max_rounds": 1}}
    fork_calls = 0
    seen_resumed_task: list[str] = []

    def fork_runner(req):
        nonlocal fork_calls
        if req["leaf"]["path"] == "root/calibrate":
            fork_calls += 1
            if fork_calls == 1:
                commit(repo, 1)
                return {
                    "status": "succeeded",
                    "result": json.dumps({"external_wait": {"provider": "slurm", "external_handle": "fork-1", "summary": "Queued"}}),
                }
            seen_resumed_task.append(req["task_text"])
            return {"status": "succeeded", "summary": "Resumed fork"}
        return {"status": "succeeded", "summary": "Done"}

    fork_paused = engine.start_run(state, raw_config=fork_cfg, options=engine.StartOptions(leaf_runner=fork_runner))
    assert fork_paused["status"] == "waiting_external" and fork_calls == 1
    fork_op = external_ops.operation_for_attempt(state, fork_paused["run_id"], fork_paused["in_flight"]["agent_run_id"])
    assert fork_op is not None
    c1 = fork_op["result_document"]["paused_head"]
    commit(repo, 2)
    external_ops.resolve_external_operation(state, fork_op["op_id"], action="complete")
    fork_tampered = engine.advance_run(state, fork_paused["run_id"], leaf_runner=fork_runner)
    assert fork_tampered["status"] == "needs_reconciliation" and fork_calls == 1
    assert "expected paused commit" in (fork_tampered.get("stop_reason") or "")

    # Restoring exact paused HEAD + transient workspace contention fails pre-dispatch, then --retry-failed succeeds!
    git(repo, "reset", "--hard", c1)
    real_ws_lock = ws_identity.workspace_lock
    lock_calls = 0

    def contend_on_dispatch_lock(ws: Path):
        nonlocal lock_calls
        lock_calls += 1
        if lock_calls == 2:
            raise BlockingIOError("workspace busy")
        return real_ws_lock(ws)

    with monkeypatch.context() as patch:
        patch.setattr(ws_identity, "workspace_lock", contend_on_dispatch_lock)
        contended = engine.advance_run(state, fork_paused["run_id"], leaf_runner=fork_runner)
    assert contended["status"] == "failed" and fork_calls == 1
    assert "workspace busy" in (contended.get("stop_reason") or "")

    # Verify mandatory EXTERNAL_WAIT_RESOLVED diagnostic cannot be dropped when capacity sits strictly between
    # the trimmed prompt size (without diagnostic) and the full prompt size (with diagnostic).
    fork_dir = _store.run_dir(state, fork_paused["run_id"])
    _, live_fork = _store.load_run_state(state, fork_paused["run_id"])
    cal_leaf = next(item for item in live_fork["leaves"] if item["path"] == "root/calibrate")
    comp = workflows.inspect_manifest(fork_dir / "manifest", material=True)["composition"]
    full_task = _tasks.build_leaf_task(live_fork, cal_leaf, upstream=[], diagnostic={})
    trimmed_run = _tasks._without_retry_diagnostic(live_fork, cal_leaf["path"])
    trimmed_task = _tasks.build_leaf_task(trimmed_run, cal_leaf, upstream=[], diagnostic={})
    from ergora.autopilot.attempts import _routing
    with_diag_compiled = _routing._compiled_prompt_bytes(comp, cal_leaf["path"], full_task)
    without_diag_compiled = _routing._compiled_prompt_bytes(comp, cal_leaf["path"], trimmed_task)
    assert with_diag_compiled > without_diag_compiled
    tight_run = {**live_fork, "config": {**live_fork["config"], "budget": {**live_fork["config"]["budget"], "max_prompt_bytes": without_diag_compiled + 4}}}
    with pytest.raises(workflows.PromptCapacityError, match="cannot fit its complete prompt"):
        _tasks._fit_leaf_task(tight_run, comp, cal_leaf, ([], {}, None), run_dir=fork_dir)

    # Now ordinary --retry-failed after transient lock contention succeeds with full resolved-wait diagnostic intact!
    fork_retried = engine.retry_failed_run(state, fork_paused["run_id"], leaf_runner=fork_runner)
    assert fork_retried["status"] == "awaiting_acceptance", fork_retried.get("stop_reason")
    assert fork_calls == 2 and fork_op["op_id"] in seen_resumed_task[0]

    # 2) Pre-pause drop > 1 MiB is carried forward intact (not silently dropped); >8 MiB fails closed.
    src_drop = fork_dir / "workspace-evidence" / "src-large"
    dst_drop = fork_dir / "workspace-evidence" / "dst-large"
    src_drop.mkdir(parents=True, exist_ok=True)
    dst_drop.mkdir(parents=True, exist_ok=True)
    big_payload = b"a" * (ws_drops.MAX_SINGLE_EVIDENCE_BYTES + 32)
    (src_drop / "candidate.diff").write_bytes(big_payload)
    assert ws_drops.carry_forward_evidence_drops(src_drop, None, dst_drop) == 1
    assert (dst_drop / "candidate.diff").read_bytes() == big_payload
    (src_drop / "huge.bin").write_bytes(b"z" * (ws_drops._MAX_CARRY_FORWARD_BYTES + 1))
    with pytest.raises(ValueError, match="exceed carry-forward budget"):
        ws_drops.carry_forward_evidence_drops(src_drop, None, fork_dir / "workspace-evidence" / "dst-overflow")

    # 3) Native resumed run that fails on attempt 2 remains verifiable by observer_input.lesson_evidence.
    baseline2 = git(repo, "rev-parse", "HEAD")
    cfg2 = {**base_config, "budget": {"max_rounds": 1}}
    impl_calls = 0

    def failing_resume_command(self, request):
        nonlocal impl_calls
        if request.role == "experiment-planner":
            return _metered_workspace_reply(request, {"summary": "Plan", "artifacts": {"response": "Run"}})
        if request.role == "implementer":
            impl_calls += 1
            if impl_calls == 1:
                payload = {"external_wait": {"provider": "slurm", "external_handle": "job-f2", "summary": "Queued"}}
                return _metered_workspace_reply(request, {"summary": "Wait", "artifacts": {"response": json.dumps(payload)}})
            bad = {"external_wait": {"provider": "bad slug", "external_handle": "x", "summary": "bad"}}
            return _metered_workspace_reply(request, {"summary": "Bad", "artifacts": {"response": json.dumps(bad)}})
        return _metered_workspace_reply(request, {"summary": "Rev", "decision": "approve", **trial_review(baseline2, baseline2, "diagnostic_only")})

    monkeypatch.setattr(AntigravityBackend, "command", failing_resume_command)
    paused2 = engine.start_run(state, raw_config=cfg2)
    assert paused2["status"] == "waiting_external"
    op2 = external_ops.operation_for_attempt(state, paused2["run_id"], paused2["in_flight"]["agent_run_id"])
    assert op2 is not None
    external_ops.resolve_external_operation(state, op2["op_id"], action="complete")
    failed2 = engine.advance_run(state, paused2["run_id"])
    assert failed2["status"] == "failed" and impl_calls == 2
    run_dir2 = state.root / "autopilot" / "runs" / paused2["run_id"]
    snap2 = workflows.inspect_manifest(run_dir2 / "manifest")["manifest"]["root"]["digest"]
    lessons2 = observer_input.lesson_evidence(state, "demo", paused2["run_id"], snap2)
    assert lessons2["verified"] is True and lessons2["terminal_status"] == "failed"
    assert lessons2["signals"][0]["signature"] == "host_validation/invalid_external_wait"
    assert lessons2["metered_tokens"] == 360


@pytest.mark.parametrize("before_writer", [True, False])
def test_four_leaf_trial_replays_only_authorized_workspace_views(base, before_writer):
    from ergora.autopilot.coordination import _scheduler
    from ergora.autopilot.inputs import _admission, _views
    from ergora.definitions import graph_contracts

    state, extra, directory = base
    planner, writer, auditor = workflows.install_preset(state, "training-optimization-loop")["agents"]
    permissions = {**workflow_support.READ, "write": ["workspace"], "shell": True}
    plan = {**workflow_support.leaf("choose", planner), "role": "experiment-planner"}
    execute = {**workflow_support.leaf("edit", writer), "role": "implementer", "permissions": permissions}
    helper = {**workflow_support.leaf("inspect", extra), "stage": "contract", "review_requirement": "advisory"}
    review = workflow_support.leaf("judge", auditor)
    chain = [plan, helper, execute, review] if before_writer else [plan, execute, helper, review]
    for predecessor, successor in pairwise(chain):
        successor["depends_on"] = [predecessor["id"]]
    document = workflow_support.definition("four-step", chain)
    roles = {"planner": "root/choose", "writer": "root/edit", "reviewer": "root/judge"}
    document.update(permissions=permissions, trial_roles=roles)
    workflow_support.imported(base, document)
    grant = {**workflow_support.grant(), "permissions": permissions}
    destination = directory / "frozen"
    workflows.prepare_manifest(state.root, document["id"], document["version"], grant, destination)
    composition = workflows.inspect_manifest(destination, material=True)["composition"]
    leaves = _scheduler.extract_leaves(composition)
    assert graph_contracts.resolve_trial_roles(list(reversed(leaves))) == tuple(roles.values())
    assert graph_contracts.compiled_semantic_summary(composition)["trial_slots"] == roles
    historical = {key: value for key, value in composition.items() if key != "trial_roles"}
    replay = engine._admission_stub_run({}, leaves, admission={"coverage": {"kind": "custom-unclassified"}})
    _admission.verify_manifest_roles(historical, replay, leaves)
    assert _rounds.trial_slots(replay) is None
    assert not _views.is_round_planner(replay, leaves[0])
    inferred = engine._admission_stub_run({}, leaves, admission={})
    engine._admit_topology(inferred, historical, {})
    assert inferred["admission"]["trial_roles"] == roles
    _admission.verify_manifest_roles(historical, inferred, leaves)
    run = engine._admission_stub_run({}, leaves, admission={})
    slots, kind = engine._admit_topology(run, composition, {})
    assert slots == _rounds.trial_slots(run) and kind == "optimization-loop"
    assert run["admission"]["trial_roles"] == roles
    _admission.verify_manifest_roles(composition, run, leaves)
    with pytest.raises(ValueError, match="trial_roles"):
        _admission.verify_manifest_roles(composition, {**run, "admission": {}}, leaves)
    aux = next(item for item in leaves if item["path"] == "root/inspect")
    assert aux["stage"] == "contract"
    assert _views.is_candidate_reviewer(run, aux) is not before_writer
    assert _views.is_pre_writer_workspace_reader(run, aux) is before_writer
    capture = {"workspace_receipt": {"round_start_head": "old", "round_end_head": "new",
                                     "workspace_repo_view": {"commit": "new"}},
               "workspace_artifact": {"sha256": "artifact", "run_id": "a" * 16}}
    nodes = {"root/edit": capture, "root/judge": {"output_sha256": "approval"}}
    decision = {"comparator_commit": "old", "measured_candidate": "new", "working_incumbent_head": "new",
                "candidate_disposition": "advance_incumbent", "artifact_sha256": "artifact", "review_sha256": "approval"}
    run.update(initial_context={"workspace_baseline_head": "old"}, round=2, node_states=nodes,
               round_history=[{"node_states": nodes, "round": 1, "settlement": decision}])
    prior = _views.planning_inputs(run, aux, 2)
    assert prior.execution is None and prior.snapshot == (capture if before_writer else None)
    if not before_writer:
        target = next(item for item in leaves if item["path"] == "root/judge")
        views = _views.WorkspaceViews(directory, {}, prior)
        stale = {"instance": "root/edit", "run_id": "b" * 16, "uri": "wrong", "round": 1}
        assert _views._resolve_leaf_repo_view(views, run, target, [stale], verify=True) is None
        from ergora.agents.repository import repo_views
        from ergora.storage.assets import canonical_sha256, write_immutable_record

        commit = "a" * 40
        root = directory / "artifacts/workspace-repo" / commit
        root.parent.mkdir(parents=True, mode=0o700)
        repo = directory / "repository"
        repo.mkdir()
        view = repo_views._publish_repo_descriptor(repo, root, lambda _: {
            "repository": str(repo), "root": str(root), "commit": commit, "paths": None, "files": {},
        })
        write_immutable_record(root.with_suffix(".json"), view)
        views.receipts["valid"] = {"round_end_head": commit, "workspace_repo_view": {
            "commit": commit, "sha256": canonical_sha256(view),
        }}
        fresh = {**stale, **capture["workspace_artifact"], "uri": "valid"}
        with pytest.raises(ValueError, match="differs from recorded direct producer head"):
            _views._resolve_leaf_repo_view(views, run, target, [fresh], verify=True)
        capture["workspace_receipt"] = views.receipts["valid"]
        assert _views._resolve_leaf_repo_view(views, run, target, [fresh], verify=True) == view
