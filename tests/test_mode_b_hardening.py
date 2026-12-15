"""Incumbent, evidence, recovery and dispatch contracts for three-role optimization."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
from fixtures import workflow_support
from fixtures.autopilot_support import install_reader, record_native_failure, trial_review, workspace_reply
from fixtures.git_support import init_git_repo

from ergora.agents import run_delivery
from ergora.agents.backend_adapters.antigravity import AntigravityBackend
from ergora.autopilot import (
    _agent_receipts,
    _projections,
    _store,
    _task_context,
    _tasks,
    _tickets,
    engine,
    handoff,
)
from ergora.autopilot.workspace import acceptance as ws_acceptance
from ergora.autopilot.workspace import capture as ws_capture
from ergora.autopilot.workspace import drops as ws_drops
from ergora.autopilot.workspace import identity as ws_identity
from ergora.autopilot.workspace import rollback as ws_rollback
from ergora.autopilot.workspace import sandbox as ws_sandbox
from ergora.autopilot.workspace import seal as ws_seal
from ergora.configuration import projects
from ergora.definitions import workflows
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
@pytest.mark.parametrize("paths", [("root/plan", "root/execute", "root/review"),
                                   ("root/design", "root/run-trial", "root/audit")], ids=["catalog", "custom"])
def test_incumbent_and_rejected_trial_are_independent_across_restart(campaign, monkeypatch, paths, tmp_path):
    state, repo, config = campaign
    if paths[0] == "root/design":
        config["workflow"] = install_trial_workflow(state, tmp_path / "workflow")
    plans, heads, starts, writers = [], [], [], []
    baseline = git(repo, "rev-parse", "HEAD")

    def command(self, request):
        scope = json.loads(Path(request.task_mcp["args"][-3]).read_bytes())
        if request.role == "experiment-planner":
            plans.append(scope)
            reply = {"summary": "Plan", "artifacts": {"response": "Measure"}}
        elif request.role == "implementer":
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
        return workspace_reply(request, reply)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    directory = _store.run_dir(state, run["run_id"])
    rollback = ws_rollback.rollback_workspace_to_commit

    def crash_after_reset(*args, **kwargs):
        rollback(*args, **kwargs)
        raise RuntimeError("Interrupted after reset")

    with monkeypatch.context() as patch:
        patch.setattr(ws_rollback, "rollback_workspace_to_commit", crash_after_reset)
        with pytest.raises(RuntimeError, match="Interrupted after reset"):
            engine.advance_run(state, run["run_id"])
    assert git(repo, "rev-parse", "HEAD") == heads[0]
    run = engine.advance_run(State(state.root), run["run_id"])
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    assert starts == [baseline, heads[0], heads[0], heads[0]]
    assert [p["repo_view"]["commit"] for p in plans] == starts
    assert all(not w.get("repo_view") for w in writers)
    assert run["initial_context"]["repo_view"]["commit"] == baseline
    assert tuple(leaf["path"] for leaf in run["leaves"]) == paths
    second = run["round_history"][1]["node_states"][paths[1]]
    assert list(plans[2]["external_artifacts"]) == [second["workspace_artifact"]["uri"]]
    for number in (2, 4):
        assert git(repo, "rev-parse", f"refs/ergora/abandoned/{run['run_id']}/r{number}") == heads[number - 1]
    assert run["round_history"][2]["settlement"]["candidate_disposition"] == "diagnostic_only"
    plan = _agent_receipts.verify_agent_leaf(state, {**run, **run["round_history"][2]}, run["leaves"][0])
    ledger = json.loads(plan.task.split(b"Experiment Ledger (host-settled):\n")[1].splitlines()[0])
    assert [row["measured_candidate"] for row in ledger["trajectory"]] == heads[:2]
    assert ledger["working_incumbent_head"] == heads[0]
    assert ledger["prior_trial"]["sha256"] == second["workspace_artifact"]["sha256"]
    assert not plan.supplied_input["leaf_envelope"]["upstream"]
    assert not plan.supplied_input["leaf_envelope"].get("workspace_artifacts")
    assert run["working_incumbent_head"] == git(repo, "rev-parse", "HEAD") == heads[0]
    assert not list(directory.glob("*rollback*json"))
    done = engine.decide_run(
        state,
        run["run_id"],
        "approve",
        engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"]),
    )
    assert done["acceptance_report"]["working_incumbent_head"] == heads[0]
    packet = handoff.export_execution_handoff(state, run["run_id"], kind="training-experiment")
    assert packet["working_incumbent_head"] == heads[0]
    assert packet["payload"]["proposed_candidate_summary"]["working_incumbent_head"] == heads[0]
    assert handoff.inspect_handoff(state, run["run_id"], packet["handoff_id"]) == packet
    review = done["leaves"][-1]
    original = _agent_receipts.verify_agent_leaf(state, done, review)
    assert original.dispatch_round == 4
    prior = {**done, **done["round_history"][0]}
    verify = run_delivery.verify_task_mcp_receipt
    monkeypatch.setattr(run_delivery, "verify_task_mcp_receipt", lambda *a, **kw: {**verify(*a, **kw), "external_reads": {}})
    with pytest.raises(ValueError, match="read receipt"):
        _agent_receipts.verify_agent_leaf(state, prior, review)
    _agent_receipts.verify_agent_leaf(state, done, review)


@pytest.mark.usefixtures("source_task_mcp")
@pytest.mark.parametrize("claim", ["delta", "constraint", "advance"])
def test_live_actionable_rejection_needs_read(campaign, monkeypatch, claim):
    state, repo, config = campaign
    head = git(repo, "rev-parse", "HEAD")

    def command(self, request):
        reply = {"summary": "Trial", "artifacts": {"response": "ok"}}
        if request.role == "reviewer":
            reply = {
                "summary": "Rejected",
                "decision": "request-changes",
                **trial_review(
                    head,
                    head,
                    "advance_incumbent" if claim == "advance" else "discard_to_incumbent",
                    constraints=["No gain"] if claim == "constraint" else [],
                    delta="2 ms" if claim == "delta" else "",
                ),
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
    from ergora.autopilot import _rounds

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
    check = {
        "argv": ["check"],
        "isolation": "test",
        "head": candidate,
        "executed": True,
        "passed": True,
        "reason": "passed",
        "exit_code": 0,
        "timed_out": False,
        "mutated_workspace": False,
    }
    monkeypatch.setattr(ws_acceptance, "_run_acceptance_command", lambda *a, **kw: (check, "first\nsecond", "warning"))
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
            acceptance_command={},
        ),
    )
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
        config["acceptance_command"] = {"argv": ["check"]}
        monkeypatch.setattr(ws_sandbox, "probe_acceptance_host_sandbox", lambda ws: (True, None))

        def acceptance(directory, request, workspace, end, context):
            spec = context["acceptance_spec"]
            check = ws_acceptance._acceptance_base_receipt(spec, end)
            check.update(
                executed=True, sandboxed=True, passed=case != "failed_check", exit_code=1 if case == "failed_check" else 0,
                reason="nonzero_exit:1" if case == "failed_check" else "passed", post_head=end,
            )
            if case == "unverified_check":
                check["argv"] = ["other"]
            return check, "", ""

        monkeypatch.setattr(ws_acceptance, "_run_acceptance_command", acceptance)

    def runner(req):
        if req["leaf"]["path"] == "root/execute":
            commit(repo, 1)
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
    from ergora.autopilot import _events

    directory = _store.run_dir(state, run["run_id"])
    events = list(_events._iter_events(directory))
    names = [e["event"] for e in events]
    event, = [e for e in events if e["event"] == "trial_disposition_downgraded"]
    assert event["details"]["downgrade_reason"] == run["settlement"]["downgrade_reason"]
    assert names.index("trial_disposition_downgraded") < names.index("checkpoint_waiting")


def test_trial_downgrade_event_persists_across_continuing_round(campaign, monkeypatch):
    from ergora.autopilot import _events
    from ergora.autopilot.workspace import acceptance as ws_acceptance
    from ergora.autopilot.workspace import sandbox as ws_sandbox

    state, repo, config = campaign
    config.update(budget={"max_rounds": 2}, acceptance_command={"argv": ["check"]})
    monkeypatch.setattr(ws_sandbox, "probe_acceptance_host_sandbox", lambda ws: (True, None))
    baseline = git(repo, "rev-parse", "HEAD")

    def acceptance(directory, request, workspace, end, context):
        spec = context["acceptance_spec"]
        failed = request.round_num == 1
        check = ws_acceptance._acceptance_base_receipt(spec, end)
        check.update(executed=True, sandboxed=True, passed=not failed, exit_code=1 if failed else 0,
                     reason="nonzero_exit:1" if failed else "passed", post_head=end)
        return check, "", ""

    monkeypatch.setattr(ws_acceptance, "_run_acceptance_command", acceptance)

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


@pytest.mark.parametrize("sequence", [
    ("discard", "discard"), ("diagnostic", "discard"), ("discard", "invalid"),
    ("discard", "discard", "advance"), ("discard", "confounded"), ("incomplete", "discard"),
    ("discard", "evidence_incomplete"), ("discard", "discard", "invalid"),
])
def test_stagnation_is_observational_and_resets_on_advance(campaign, sequence, capsys):
    from ergora.autopilot import _rounds, supervisor
    from ergora.interfaces.cli import main

    state, repo, config = campaign
    baseline = git(repo, "rev-parse", "HEAD")
    config["budget"] = {"max_rounds": len(sequence)}
    calls = []

    def runner(req):
        path, number = req["leaf"]["path"], req["round"]
        calls.append(path)
        kind = sequence[number - 1]
        if path == "root/execute" and kind != "diagnostic":
            commit(repo, number)
        if path != "root/review":
            assert "stagnation_advisory" not in req["task_text"]
            return {"status": "succeeded", "summary": "Done"}
        disposition = {"advance": "advance_incumbent", "diagnostic": "diagnostic_only"}.get(kind, "discard_to_incumbent")
        response = trial_review(git(repo, "rev-parse", "HEAD"), baseline, disposition,
                                delta="" if kind == "incomplete" else "Regression of 3 ms")
        if kind in {"confounded", "evidence_incomplete"}:
            payload = json.loads(response["artifacts"]["response"])
            response["artifacts"]["response"] = json.dumps({**payload, kind: True})
        return {"status": "succeeded", "verdict": "request-changes", "result": {} if kind == "invalid" else response}

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert calls == ["root/plan", "root/execute", "root/review"] * len(sequence)
    assert run["status"] == ("failed" if "invalid" in sequence else "awaiting_acceptance"), run.get("stop_reason")
    events = engine.read_run_events(state, run["run_id"], after_seq=0, limit=500)["events"]
    notices = [e["details"] for e in events if e["event"] == "stagnation_advisory"]
    assert len(notices) == int(sequence[:2] == ("discard", "discard"))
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
        if "advance" in sequence:
            assert run["working_incumbent_head"] != baseline


def test_stagnation_advisory_ignores_prose_keywords_on_valid_measured_discards(campaign):
    state, repo, config = campaign
    baseline = git(repo, "rev-parse", "HEAD")
    config["budget"] = {"max_rounds": 2}

    def runner(req):
        path, number = req["leaf"]["path"], req["round"]
        if path == "root/execute":
            commit(repo, number)
        if path != "root/review":
            return {"status": "succeeded", "summary": "Done"}
        delta = (
            "Measured +0.6 pp MFU but failed parity; causal attribution of drift remains unverified and inconclusive."
            if number == 1
            else "Measured -0.2 pp MFU regression."
        )
        return {
            "status": "succeeded",
            "verdict": "request-changes",
            "result": trial_review(git(repo, "rev-parse", "HEAD"), baseline, "discard_to_incumbent", delta=delta),
        }

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert run["status"] == "awaiting_acceptance"
    advisory = run.get("stagnation_advisory")
    assert advisory and advisory["triggered"] is True and advisory["consecutive_non_advancing"] == 2
