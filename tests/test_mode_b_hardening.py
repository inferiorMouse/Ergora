"""Incumbent, evidence, recovery and dispatch contracts for optimization sprints."""

import hashlib
import json
import re
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path

import pytest
from fixtures import workflow_support
from fixtures.autopilot_support import (
    codex_workspace_reply,
    install_reader,
    measure_request,
    measurement_check,
    measurement_contract,
    paired_measurement,
    record_native_failure,
    require_operator_ingestion,
    trial_review,
    use_host_acceptance_abi,
    workspace_reply,
)
from fixtures.git_support import init_git_repo

from ergora.agents.attempts import run_delivery
from ergora.agents.backend_adapters.antigravity import AntigravityBackend
from ergora.agents.backend_adapters.codex import CodexBackend
from ergora.autopilot import handoff
from ergora.autopilot.attempts import _agent_receipts, _completion, _outcomes, _routing
from ergora.autopilot.coordination import engine, observer_input
from ergora.autopilot.dispatch import _invocation
from ergora.autopilot.inputs import _continuations, _receipt_inputs, _views
from ergora.autopilot.policy import profiles
from ergora.autopilot.policy._types import ExecContext, LeafOutcome
from ergora.autopilot.prompts import _staging, _task_context, _tasks, _tickets
from ergora.autopilot.state import _projections, _rounds, _store, external_ops
from ergora.autopilot.workspace.execution import drops as ws_drops
from ergora.autopilot.workspace.execution import rollback as ws_rollback
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.receipts import acceptance as ws_acceptance
from ergora.autopilot.workspace.receipts import capture as ws_capture
from ergora.autopilot.workspace.receipts import report as ws_report
from ergora.autopilot.workspace.receipts import seal as ws_seal
from ergora.configuration import projects
from ergora.definitions import graph_contracts, workflows
from ergora.evidence import agent_sources, experiments
from ergora.improvement import memory
from ergora.interfaces import cli
from ergora.interfaces.terminal import autopilot_cli
from ergora.runtime import landlock
from ergora.storage.artifacts import LocalReadOnlyArtifactStore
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


def install_trial_workflow(state, directory, *, additional_reviewer=False):
    planner, writer, auditor = workflow_support.trial_control_agents(state)
    permissions = {**workflow_support.READ, "write": ["workspace"], "shell": True}
    definition = workflow_support.definition("latency-study", [
        {**workflow_support.leaf("design", planner), "role": "experiment-planner"},
        {**workflow_support.leaf("run-trial", writer), "role": "implementer",
         "permissions": permissions, "depends_on": ["design"]},
        {**workflow_support.leaf("audit", auditor), "review_requirement": "required", "depends_on": ["run-trial"]},
    ])
    definition["permissions"] = permissions
    if additional_reviewer:
        definition["nodes"].insert(2, {**workflow_support.leaf("check", auditor), "depends_on": ["run-trial"]})
        definition["nodes"][-1]["depends_on"] = ["check"]
    definition["trial_roles"] = {"planner": "root/design", "writer": "root/run-trial", "reviewer": "root/audit"}
    workflows.import_bundle(state, workflow_support.write_bundle(directory, definition, "Measure latency."))
    return definition["id"]


@pytest.mark.usefixtures("source_task_mcp")
@pytest.mark.parametrize("paths", [
    ("root/execute", "root/review"),
    ("root/design", "root/run-trial", "root/audit"),
], ids=["catalog", "custom"])
def test_incumbent_and_rejected_trial_are_independent_across_restart(campaign, monkeypatch, tmp_path, paths):
    state, _, config = campaign
    if paths[0] == "root/design":
        config["workflow"] = install_trial_workflow(state, tmp_path / "workflow")
    done, incumbent = _exercise_trial_restart(campaign, monkeypatch, paths)
    assert done["working_incumbent_head"] == incumbent
    packet = _check_training_handoff(state, done, incumbent)
    if paths[0] == "root/design":
        assert packet["payload"]["predecessor_stages"]["expected"] == ["design", "run-trial", "audit"]
    review = done["leaves"][-1]
    original = _agent_receipts.verify_agent_leaf(state, done, review)
    assert original.dispatch_round == 4
    prior = {**done, **done["round_history"][0]}
    verify = run_delivery.verify_task_mcp_receipt
    monkeypatch.setattr(run_delivery, "verify_task_mcp_receipt", lambda *a, **kw: {**verify(*a, **kw), "external_reads": {}})
    # A verified scope and decision remain replayable without compulsory byte coverage.
    _agent_receipts.verify_agent_leaf(state, prior, review)
    _agent_receipts.verify_agent_leaf(state, done, review)


def _check_training_handoff(state, done, incumbent):
    packet = handoff.export_execution_handoff(state, done["run_id"], kind="training-experiment")
    assert packet["working_incumbent_head"] == incumbent
    assert packet["payload"]["proposed_candidate_summary"]["working_incumbent_head"] == incumbent
    assert handoff.inspect_handoff(state, done["run_id"], packet["handoff_id"]) == packet
    return packet


def _exercise_trial_restart(campaign, monkeypatch, paths):
    state, repo, config = campaign
    config.update(acceptance_command=measurement_check(monkeypatch), measurement_contract=measurement_contract())
    plans, heads, starts, writers = [], [], [], []
    baseline = git(repo, "rev-parse", "HEAD")

    def command(self, request):
        scope = json.loads(Path(request.task_mcp["args"][-3]).read_bytes())
        role = request.role
        if role == "experiment-planner":
            plans.append(scope)
            reply = {"summary": "Plan", "artifacts": {"response": "Measure"}}
        elif role == "implementer":
            writers.append(scope)
            starts.append(git(repo, "rev-parse", "HEAD"))
            heads.append(starts[-1] if len(writers) == 3 else commit(repo, len(writers)))
            reply = {"summary": "Measured", **(measure_request(heads[-1]) if len(heads) != 3 else {"artifacts": {"response": "Done"}})}
        else:
            assert scope["repo_view"]["commit"] == heads[-1]
            disposition = ["advance_incumbent", "discard_to_incumbent", "diagnostic_only", "discard_to_incumbent"][
                len(heads) - 1
            ]
            reply = {
                "summary": "Below target",
                "decision": "request-changes",
                **trial_review(disposition, prompt=request.prompt, delta="2 ms" if len(heads) == 1 else ""),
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
    assert len(heads) == 2
    state = State(state.root)
    run = engine.advance_run(state, run["run_id"])
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    assert starts == [baseline, heads[0], heads[0], heads[0]]
    if plans:
        assert [p["repo_view"]["commit"] for p in plans[1:]] == starts[1:]
    assert all(not w.get("repo_view") for w in writers)
    assert run["initial_context"]["workspace_baseline_head"] == baseline
    if plans:
        assert plans[0]["repo_view"]["commit"] == run["initial_context"]["repo_view"]["commit"] == baseline
    assert tuple(leaf["path"] for leaf in run["leaves"]) == paths
    second = run["round_history"][1]["node_states"][paths[-2]]
    if plans:
        assert second["workspace_artifact"]["uri"] in plans[2]["external_artifacts"]
    for number in (2, 4):
        assert git(repo, "rev-parse", f"refs/ergora/abandoned/{run['run_id']}/r{number}") == heads[number - 1]
    assert run["round_history"][2]["settlement"]["candidate_disposition"] == "diagnostic_only"
    plan = _agent_receipts.verify_agent_leaf(state, {**run, **run["round_history"][2]}, run["leaves"][0])
    supplied, task = plan.supplied_input, plan.task
    ledger = json.loads(task.split(b"Experiment Ledger (host-settled):\n")[1].splitlines()[0])
    assert [row["measured_candidate"] for row in ledger["trajectory"]] == heads[:2]
    assert ledger["working_incumbent_head"] == heads[0]
    assert ledger["prior_trial"]["sha256"] == second["workspace_artifact"]["sha256"]
    assert not supplied["leaf_envelope"]["upstream"]
    if plans:
        assert not supplied["leaf_envelope"].get("workspace_artifacts")
    assert run["working_incumbent_head"] == git(repo, "rev-parse", "HEAD") == heads[0]
    assert not list(directory.glob("*rollback*json"))
    done = engine.decide_run(
        state,
        run["run_id"],
        "approve",
        engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"]),
    )
    assert done["acceptance_report"]["working_incumbent_head"] == heads[0]
    return done, heads[0]


@pytest.mark.usefixtures("source_task_mcp")
@pytest.mark.parametrize("claim", ["delta", "constraint", "advance"])
def test_live_actionable_rejection_does_not_require_full_read(campaign, monkeypatch, claim):
    state, repo, config = campaign

    def command(self, request):
        reply = {"summary": "Trial", "artifacts": {"response": "ok"}}
        if request.role == "reviewer":
            reply = {
                "summary": "Rejected",
                "decision": "request-changes",
                **trial_review(
                    "advance_incumbent" if claim == "advance" else "discard_to_incumbent",
                    measurement_ref="f" * 64 if claim == "advance" else None,
                    constraints=["No gain"] if claim == "constraint" else [],
                    delta="2 ms" if claim == "delta" else "",
                ),
            }
        return workspace_reply(request, reply, read=False)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    run = engine.start_run(state, raw_config={**config, "budget": {"max_rounds": 1}})
    assert not run["node_states"]["root/review"].get("failure_kind")
    if claim == "advance":
        assert run["status"] == "needs_reconciliation" and "verified comparison" in run["stop_reason"]
    else:
        assert run["status"] == "awaiting_acceptance" and not run["reconciliation"]
        assert run["settlement"]["candidate_disposition"] == "discard_to_incumbent"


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
    if drift == "before_execute":
        config["workflow"] = workflow_support.install_trial_control(state, repo.parent)["id"]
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
        review = trial_review("discard_to_incumbent") if path == "root/review" else {}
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
    config["workflow"] = workflow_support.install_trial_control(state, repo.parent)["id"]
    config["budget"] = {"max_rounds": 10, "max_prompt_bytes": 32_768}
    config["inputs"] = {"extra": {"hard_constraints": ["Preserve summation order"]}}
    plans = []

    def runner(req):
        path, text = req["leaf"]["path"], req["task_text"]
        assert "Treat independent-reviewer notes" not in text and "Revision-round scope freeze" not in text
        if path == "root/plan":
            plans.append(text)
            return {"status": "succeeded", "summary": "Plan"}
        if path == "root/execute":
            sample = {key: float(value) for key, value in re.findall(r"(\w+_seconds)=([\d.]+)", text)}
            capture = sample["capture_teardown_reserve_seconds"]
            verification = sample["downstream_verification_reserve_seconds"]
            assert min(capture, verification) > 0
            assert 0 < req["hard_timeout_seconds"] <= sample["effective_leaf_seconds"] + 0.001
            assert req["hard_timeout_seconds"] + capture <= sample["leaf_timeout_seconds"] + 0.001
            assert req["hard_timeout_seconds"] + capture + verification <= sample["remaining_wall_seconds"] + 0.002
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
                **trial_review("diagnostic_only", constraints=scope),
            },
        }

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    assert len(plans) == 10
    assert sum(len(note["note"]) for note in run["feedback_notes"]) > config["budget"]["max_prompt_bytes"]
    ledger = json.loads(plans[-1].split("Experiment Ledger (host-settled):\n")[1].splitlines()[0])
    assert ledger["contract"]["hard_constraints"] == ["Preserve summation order"]
    assert "advisory_observations" not in ledger["prior_trial"] and "lead-9" not in plans[-1]
    assert "evidence_files" not in ledger["prior_trial"]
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
    assert len(ranges) == 6
    assert "sample.log" not in "\n".join(lines) and "sample one" not in "\n".join(lines)
    assert "first" in lines and "second" in lines and "warning" in lines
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
    assert "UNVERIFIED" in "\n".join(ws_report.workspace_summary(failed))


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

    if case == "unverified_check":
        capture = ws_capture.capture_round_evidence

        def capture_other_command(run_dir, workspace, request):
            assert request.acceptance_command["argv"] == ["/bin/sh", "-c", "exit 0"]
            command = {**request.acceptance_command, "argv": ["/bin/sh", "-c", "true"]}
            return capture(run_dir, workspace, replace(request, acceptance_command=command))

        monkeypatch.setattr(ws_capture, "capture_round_evidence", capture_other_command)

    def runner(req):
        if req["leaf"]["path"] == "root/execute":
            commit(repo, 1)
        extra = {}
        if case in {"wrong_comparator", "wrong_candidate"}:
            extra["comparator_commit" if case == "wrong_comparator" else "measured_candidate"] = baseline
        if case == "failed_check":
            result = trial_review("discard_to_incumbent")
        else:
            result = trial_review("diagnostic_only" if case == "diagnostic" else "advance_incumbent",
                                  measurement_ref="e"*64, **extra)
        return {"status": "succeeded", "verdict": "approve", "result": {} if case == "missing" else result}

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    if case != "failed_check":
        assert git(repo, "rev-parse", "HEAD") != baseline
        assert not run.get("settlement")
        if case == "unverified_check":
            assert run["status"] == "needs_reconciliation"
            writer = run["node_states"]["root/execute"]
            receipt, _ = ws_seal.load_verified_round_capture(
                _store.run_dir(state, run["run_id"]), instance="root/execute", agent_run_id=writer["last_run_id"],
                expected_round=1, expected_start_head=baseline, expected_artifact_sha256=writer["workspace_artifact"]["sha256"],
            )
            check = receipt["acceptance_check"]
            assert check["passed"] and check["sandboxed"] and check["executed"]
            assert check["argv"] == ["/bin/sh", "-c", "true"]
            admitted = run["admission"]["acceptance_command"]
            assert admitted["argv"] == ["/bin/sh", "-c", "exit 0"]
            with pytest.raises(ValueError, match="lacks matching sealed acceptance_command receipt"):
                ws_acceptance.producer_acceptance_passed(receipt, admitted, "root/execute")
            assert ws_acceptance.producer_acceptance_passed(receipt, {**admitted, "argv": check["argv"]}, "root/execute")
        else:
            assert run["status"] == "failed"
            assert run["node_states"]["root/review"]["failure_kind"] == "invalid_trial_feedback"
        return
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    assert git(repo, "rev-parse", "HEAD") == run["working_incumbent_head"] == baseline
    assert run["acceptance_report"]["candidate_disposition"] == "discard_to_incumbent"
    assert run["acceptance_report"]["acceptance_command"]["checks"][0]["reason"] == "nonzero_exit:1"


def _write_verifier(repo):
    path = repo.parent / "verifier.py"
    path.write_text(
        "import json, os\n"
        + "result = json.load(open(os.environ['ERGORA_MEASUREMENT_CONTRACT']))\n"
        "for key in ('verifier_sha256','operation_key','configuration_ref','configuration_sha256','purpose','amendable_rules'):\n"
        "    result.pop(key, None)\n"
        "assert result['candidate_commit'] == os.environ['ERGORA_MEASURED_CANDIDATE']\n"
        "assert result['comparator_commit'] == os.environ['ERGORA_COMPARATOR_COMMIT']\n"
        "result.update(status='measured', cleanup_confirmed=True, quality_passed=True, profiled=False, paired_samples=[[20,18],[21,19]])\n"
        "print(json.dumps(result))\n"
    )
    return [sys.executable, "-I", "-B", str(path)]


def test_another_venv_is_an_ordinary_check_even_when_python_is_a_symlink(campaign, monkeypatch):
    import venv

    state, repo, config = campaign
    use_host_acceptance_abi(monkeypatch)
    comparator = git(repo, "rev-parse", "HEAD")
    environment = repo.parent / "other"
    venv.EnvBuilder(symlinks=True).create(environment)
    python = environment / "bin/python"
    assert python.is_symlink() and python.samefile(sys.executable)
    script = environment / "check.py"
    script.write_text(f"import sys\nassert sys.prefix == {str(environment)!r}\nassert 'VALUE = 1' in open('model.py').read()\n")
    config.update(auto_accept=True, acceptance_command={"argv": [str(python), "-I", "-B", str(script)]})

    def runner(req):
        if req["leaf"]["path"] == "root/execute":
            commit(repo, 1)
        if req["leaf"]["path"] == "root/review":
            result = trial_review(measurement_ref="d" * 64)
            return {"status": "succeeded", "verdict": "approve", "result": result}
        return {"status": "succeeded", "summary": "Done"}

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert run["status"] == "needs_reconciliation", run.get("stop_reason")
    check = run["node_states"]["root/execute"]["workspace_receipt"]["acceptance_check"]
    assert check["passed"] and "verifier_sha256" not in check and "measured_gain" not in check
    assert run["working_incumbent_head"] == comparator != git(repo, "rev-parse", "HEAD")


@pytest.mark.usefixtures("source_task_mcp")
@pytest.mark.parametrize("pinned", [True, False])
def test_automatic_advance_reopens_original_measurement_after_restart(campaign, monkeypatch, pinned):
    state, repo, config = campaign
    use_host_acceptance_abi(monkeypatch)
    comparator = git(repo, "rev-parse", "HEAD")
    argv = _write_verifier(repo) if pinned else ["/bin/sh", "-c", "test -f model.py"]
    config.update(auto_accept=True, acceptance_command={"argv": argv})
    forged = {"provenance": "host_verified", "producer_kind": "pinned_local_verifier", "receipt_sha256": "f" * 64}
    config["inputs"] = {"extra": {"measurement": forged}}
    manifests = []
    if pinned:
        config["measurement_contract"] = measurement_contract()

    def command(self, request):
        if request.role == "implementer":
            candidate = commit(repo, 1)
            request_body = measure_request(candidate) if pinned else {"artifacts": {"response": json.dumps({"measurement": forged})}}
            return _metered_workspace_reply(request, {"summary": "Done", **request_body},
                                            drop_file=("metrics.json", json.dumps(paired_measurement(candidate, comparator))))
        if request.role == "reviewer":
            manifests.append(json.loads(request.prompt.split(_projections.REVIEWER_MANIFEST_HEADING + "\n")[1].splitlines()[0]))
            trial = trial_review(prompt=request.prompt, measurement_ref=None if pinned else "f" * 64)
            return _metered_workspace_reply(request, {"summary": "Verified", "decision": "approve", **trial})
        return _metered_workspace_reply(request, {"summary": "Plan", "artifacts": {"response": "Measure"}})

    monkeypatch.setattr(AntigravityBackend, "command", command)
    completed = engine.start_run(state, raw_config=config)
    manifest, = manifests
    if not pinned:
        assert manifest["measurement"] == {}
        assert completed["status"] == "needs_reconciliation"
        assert "verified paired measurement" in completed["stop_reason"]
        assert completed["working_incumbent_head"] == comparator != git(repo, "rev-parse", "HEAD")
        return
    assert completed["status"] == "completed", completed.get("stop_reason")
    reopened = State(state.root)
    directory, run = _store.load_run_state(reopened, completed["run_id"])
    receipts = [_agent_receipts.verify_agent_leaf(reopened, run, leaf).receipt for leaf in run["leaves"]]

    def verify():
        return _completion.verify_completed_final_decision(directory, run, leaves=run["leaves"], verified_receipts=receipts)

    assert verify().source == "auto_accept"
    settled = run["settlement"]
    original_ref = settled["measurement_ref"]
    settled["measurement_ref"] = "0" * 64
    with pytest.raises(ValueError, match="measurement"):
        verify()
    settled["measurement_ref"] = original_ref
    receipt = run["node_states"]["root/execute"]["workspace_receipt"]
    check = receipt["acceptance_check"]
    assert settled["measurement_sha256"] == check["measurement_ref"] != check["stdout_sha256"]
    assert manifest["measurement"] == {
        "provenance": "host_verified", "receipt_sha256": original_ref, "producer_kind": "pinned_local_verifier",
        "status": "measured", "candidate_commit": manifest["subject"]["candidate_digest"], "comparator_commit": comparator,
    }
    with pytest.raises(ValueError, match="verified writer capture"):
        _projections.project_reviewer_factual_manifest(
            run, run["leaves"][-1], workspace_receipts=[{**receipt, "git_status_ok": False}],
            dispatch_round=run["round"], host_check_receipts=[],
        )
    check["measurement_ref"] = forged["receipt_sha256"]
    with pytest.raises(ValueError, match="original journal entry"):
        _task_context._projected_tail_context_lines(run, run["leaves"][-1])
    check["measurement_ref"] = original_ref
    settled["measurement_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="verified incumbent measurement"):
        verify()


@pytest.mark.parametrize("reason", ["infra_env_abort", "local_preflight_aborted"])
def test_verifier_aborts_preserve_original_evidence_and_cannot_teach_falsifications(campaign, monkeypatch, reason):
    state, repo, config = campaign
    baseline = git(repo, "rev-parse", "HEAD")
    config.update(measurement_contract=measurement_contract(),
                  acceptance_command=measurement_check(monkeypatch, status="infra_failed", quality_passed=False))

    def runner(req):
        if req["leaf"]["path"] == "root/execute":
            return {"status": "succeeded", "result": measure_request(commit(repo, 1))}
        claim = {"hypothesis": "Kernel fusion reduces latency", "observation": "Latency rose instead"}
        review = trial_review("discard_to_incumbent", prompt=req["task_text"], constraints=[claim])
        return {"status": "succeeded", "verdict": "request-changes", "result": review}

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert run["status"] == "needs_reconciliation", run.get("stop_reason")
    assert not run.get("stagnation_advisory") and not run.get("settlement")
    _, cold = _store.load_run_state(State(state.root), run["run_id"])
    assert cold["working_incumbent_head"] == baseline != git(repo, "rev-parse", "HEAD")
    assert cold["trial_measurements"][0]["status"] == "infra_failed"
    assert not _rounds.experiment_ledger(cold, 1, {})["falsified_constraints"]
    assert _agent_receipts.trial_observations({"outcome_reason": reason})["evidence_incomplete"]


@pytest.fixture
def codex_planner(campaign, source_task_mcp):
    state, repo, config = campaign
    config.pop("workspace_dir")
    config.update(workflow=install_reader(state, repo.parent, "plan"), mode="task-mcp", auto_accept=True)
    config["routing"].update(backend="codex", model="gpt-6.3-astra")
    return state, config


def _malformed_planner_result(request, *, read=False):
    argv, stdin = codex_workspace_reply(request, {}, read=read)
    bad = '{"private":1 "next":2}'
    argv[2] += f"; pathlib.Path({str(request.protocol / 'result.json')!r}).write_text({bad!r})"
    return argv, stdin


def test_malformed_planner_result_without_native_mcp_fails_without_repair(codex_planner, monkeypatch):
    state, config = codex_planner

    def command(self, request):
        return _malformed_planner_result(replace(request, task_mcp=None))

    monkeypatch.setattr(CodexBackend, "command", command)
    run = engine.start_run(state, raw_config=config)
    assert run["status"] == "failed", run.get("stop_reason")
    node = run["node_states"]["root/plan"]
    assert node["attempts"] == 1
    cold = State(state.root)
    record = agent_sources.record(cold, run["project"], node["last_run_id"])
    assert record["stage_timing"]["stages"]["structured_result"]["error_kind"] == "MalformedResultJSON"
    assert "native task MCP connection receipt is missing" in record["error"]
    assert "native" not in record["task_mcp"]
    assert not {"failure_kind", "failure_diagnostic", "rejected_result_sha256"} & record.keys()
    assert engine.is_run_retry_eligible(cold, run)
    assert observer_input.read_incident_projection(cold, run["run_id"])["completeness"] == "verified"


@pytest.mark.parametrize("read_on_retry", [True, False])
def test_malformed_planner_result_defers_exhaustive_reads_to_retry(codex_planner, tmp_path, monkeypatch, read_on_retry):
    state, config = codex_planner
    require_operator_ingestion(monkeypatch)
    evidence = tmp_path / "metrics.txt"
    evidence.write_bytes(b"latency 17 ms")
    scopes = []

    def command(self, request):
        scopes.append(json.loads(Path(request.task_mcp["args"][-3]).read_bytes()))
        if len(scopes) == 1:
            return _malformed_planner_result(request)
        return codex_workspace_reply(request, {"summary": "Plan", "artifacts": {"response": "Measure"}}, read=read_on_retry)

    monkeypatch.setattr(CodexBackend, "command", command)
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(evidence_files=(evidence,)))
    assert run["status"] == ("completed" if read_on_retry else "failed"), run.get("stop_reason")
    first, second = scopes
    uri, = first["exhaustive_ingestion"]
    assert second["exhaustive_ingestion"] == [uri]
    cold = State(state.root)
    rejected = agent_sources.record(cold, run["project"], first["run_id"])
    assert rejected["failure_kind"] == "invalid_result_json" and rejected["task_mcp"]["native"]["ready"]
    node = run["node_states"]["root/plan"]
    assert node["attempts"] == 2 and node["last_run_id"] == second["run_id"]
    if read_on_retry:
        receipt = run_delivery.verify_task_mcp_receipt(
            cold, run["project"], node["last_run_id"], instance="root/plan", input_digest=node["last_input_digest"],
            parent_run_id=run["run_id"], dispatch_round=run["round"], grant_sha256=node["grant_sha256"],
        )
        assert receipt["coverage"]["attachments"][uri]["covered_bytes"] == evidence.stat().st_size
    else:
        assert node["failure_kind"] == "incomplete_evidence_delivery"
    assert observer_input.read_incident_projection(cold, run["run_id"])["completeness"] == "verified"


@pytest.mark.parametrize("outer", [True, False])
def test_readonly_planner_repairs_json_once_and_replays_original_failure(codex_planner, monkeypatch, outer):
    state, config = codex_planner
    prompts = []

    def command(self, request):
        prompts.append(request.prompt)
        if len(prompts) == 1 and outer:
            return _malformed_planner_result(request, read=True)
        response = '{"private":1 "next":2}' if len(prompts) == 1 else '{"next":2}'
        return codex_workspace_reply(request, {"summary": "Plan", "artifacts": {"response": response}})

    monkeypatch.setattr(CodexBackend, "command", command)
    run = engine.start_run(state, raw_config=config)
    assert run["status"] == "completed", run.get("stop_reason")
    assert len(prompts) == 2 and "reason=invalid_json, line=1, column=14" in prompts[1]
    assert '"private"' not in prompts[1]
    events = engine.read_run_events(state, run["run_id"])["events"]
    first, second = [e["details"] for e in events if e["event"] == "leaf_dispatched"]
    assert first["timeout_grant"] == second["timeout_grant"]
    assert first["grant_sha256"] == second["grant_sha256"]
    assert first["agent_run_id"] != second["agent_run_id"]
    cold = State(state.root)
    assert observer_input.read_incident_projection(cold, run["run_id"])["completeness"] == "verified"
    attempt = first["agent_run_id"]
    original = state.root / "runs" / (f"{attempt}.protocol/rejected-result.txt" if outer else f"{attempt}/result.json")
    original.write_bytes(original.read_bytes() + b" ")
    with pytest.raises(ValueError, match="digest|receipt"):
        observer_input.read_incident_projection(cold, run["run_id"])


@pytest.mark.parametrize(("response", "status", "count"), [
    ('{"x":1 "y":2}', "failed", 2),
    ("[1] See the first measurement.", "completed", 1),
    ("[32 GPUs] memory 10GB", "completed", 1),
    ("[2026-05-02] Check passed", "completed", 1),
    ("[1/2] Checking model", "completed", 1),
])
def test_planner_repair_stops_at_budget_and_preserves_prose(campaign, response, status, count):
    state, repo, config = campaign
    config.pop("workspace_dir")
    config.update(workflow=install_reader(state, repo.parent, "plan"), mode="task-mcp", auto_accept=True)
    calls = []

    def runner(req):
        calls.append(req["agent_run_id"])
        return {"status": "succeeded", "result": {"artifacts": {"response": response}}}

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert run["status"] == status, run.get("stop_reason")
    assert len(calls) == count


def test_malformed_trial_json_retries_only_the_readonly_reviewer(campaign):
    state, _, config = campaign
    calls = []

    def runner(req):
        path = req["leaf"]["path"]
        calls.append(path)
        if path == "root/review" and calls.count(path) == 1:
            return {"status": "succeeded", "verdict": "approve", "result": {"artifacts": {"response": '{"bad":}'}}}
        if path == "root/review":
            assert "reason=invalid_json, line=1, column=8" in req["task_text"]
        return {"status": "succeeded", "verdict": "approve", "result": trial_review("diagnostic_only")}

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert calls == ["root/execute", "root/review", "root/review"]
    assert run["settlement"]["candidate_disposition"] == "diagnostic_only"


def test_custom_trial_settlement_preserves_full_verified_constraints(campaign):
    state, repo, config = campaign
    constraints = ["a" * 900] * 11

    def runner(req):
        result = trial_review("diagnostic_only", constraints=constraints)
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
    writer = run["leaves"][0]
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
    ("discard", "discard", "advance"), ("discard", "discard", "discard"),
    ("diagnostic", "diagnostic"), ("discard", "diagnostic", "discard"),
])
def test_stagnation_is_observational_and_resets_on_advance(campaign, sequence, capsys, monkeypatch):
    state, repo, config = campaign
    baseline = git(repo, "rev-parse", "HEAD")
    config.update(budget={"max_rounds": len(sequence)}, measurement_contract=measurement_contract())
    samples = [[18, 20], [19, 21]]
    config["acceptance_command"] = measurement_check(monkeypatch, paired_samples=samples)
    calls = []

    def runner(req):
        path, number = req["leaf"]["path"], req["round"]
        calls.append(path)
        kind = sequence[number - 1]
        if path == "root/execute":
            if kind == "diagnostic":
                return {"status": "succeeded", "summary": "Profiled"}
            if kind == "advance":
                samples[:] = [[21, 18], [22, 19]]
            return {"status": "succeeded", "result": measure_request(commit(repo, number))}
        disposition = {"advance": "advance_incumbent", "diagnostic": "diagnostic_only"}.get(kind, "discard_to_incumbent")
        response = trial_review(disposition, prompt=req["task_text"], constraints=["A falsified idea"],
                                delta="Measured but inconclusive, remains unverified.")
        return {"status": "succeeded", "verdict": "request-changes", "result": {} if kind == "invalid" else response}

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner, clock=lambda: 1000.0))
    expected = []
    for idx, kind in enumerate(sequence, 1):
        expected.append("root/execute")
        # Non-final host-verified non-advancing milestones fast-settle directly without an LLM reviewer turn.
        if kind != "discard" or idx == len(sequence):
            expected.append("root/review")
    if sequence[-1] == "invalid":
        expected.append("root/review")
    assert calls == expected
    assert run["status"] == ("failed" if "invalid" in sequence else "awaiting_acceptance"), run.get("stop_reason")
    events = engine.read_run_events(state, run["run_id"], after_seq=0, limit=500)["events"]
    notices = [e["details"] for e in events if e["event"] == "stagnation_advisory"]
    misses = sum(kind in ("discard", "invalid") for kind in sequence)
    assert len(notices) == int(misses >= 2)
    if "advance" in sequence:
        assert run["working_incumbent_head"] != baseline and not run.get("stagnation_advisory")
    elif misses >= 2:
        advisory = run["stagnation_advisory"]
        assert run["measurement_cohort"]["comparable_non_improvements"] == misses
        assert advisory["advisory_only"] and notices[0]["key"] == advisory["key"]
        assert advisory["cohort_id"] == run["measurement_cohort"]["cohort_id"]
        assert cli.main(["--home", str(state.root), "run", "status", run["run_id"], "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["stagnation_advisory"] == advisory
    else:
        assert "stagnation_advisory" not in run


def _metered_workspace_reply(request, reply, *, drop_file: tuple[str, str] | None = None):
    usage = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}
    prefix = ""
    if drop_file is not None:
        name, text = drop_file
        prefix += (
            f"import os, pathlib; (pathlib.Path(os.environ['ERGORA_ROUND_EVIDENCE_DIR']) / {name!r}).write_text({text!r}, encoding='utf-8'); "
        )
    return workspace_reply(request, reply, usage=usage, prelude=prefix)


@pytest.mark.usefixtures("source_task_mcp")
def test_workspace_external_wait_pauses_resolves_resumes_and_advances_incumbent(campaign, monkeypatch, capsys):
    state, repo, config = campaign
    baseline = git(repo, "rev-parse", "HEAD")
    config["budget"] = {"max_rounds": 1, "wall_seconds": 60}
    config.update(acceptance_command=measurement_check(monkeypatch), measurement_contract=measurement_contract())
    now_t = [1000.0]
    exec_calls: list[dict[str, object]] = []
    candidate_head: list[str] = []
    run_id_holder: list[str] = []
    summary = "Queued 8xGPU benchmark".ljust(500, ".")
    hint = ("Read metrics.json\n" + "previous checks " * 48
            + "\nActive hypothesis: contention\nRuled out: fused path")
    note = "Benchmark finished\n" + "检查原始记录。" * 96 + "\nPARITY_POLICY_CHANGED: use the approved tolerance"

    def metrics():
        return paired_measurement(candidate_head[0], baseline, metric="throughput", unit="samples/s",
                                  comparison="at_least", paired_samples=[[100, 112]])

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
                        "summary": summary,
                        "resume_hint": hint,
                    }
                }
                return _metered_workspace_reply(
                    request,
                    {"summary": "Queued", "artifacts": {"response": json.dumps(payload)}},
                    drop_file=("pre_pause_receipt.txt", "pinned-candidate=C1\n"),
                )
            packed = experiments.load_catalog(scope["external_artifacts"]["experiments"])
            assert packed.index["audience"] == "writer"
            grant = scope["external_artifacts"]["continuation/resume.json"]
            raw = LocalReadOnlyArtifactStore().read_slice(
                grant["handle"], grant_root=Path(grant["grant_root"]), block_table_dir=Path(grant["block_table_dir"]),
                offset=0, max_bytes=grant["handle"]["size_bytes"],
            )
            assert hashlib.sha256(raw).hexdigest() in request.prompt
            operation, = json.loads(raw)["operations"]
            assert operation["summary"] == summary
            assert operation["resume_hint"] == hint and operation["note"] == note
            wait_dir, = experiments.list_catalog_path(packed, "experiments/r1")
            prior = experiments.resolve_catalog_uri(packed, wait_dir["uri"] + "/pre_pause_receipt.txt")
            assert LocalReadOnlyArtifactStore().read_slice(
                prior["handle"], grant_root=Path(prior["grant_root"]), block_table_dir=Path(prior["block_table_dir"]),
                offset=0, max_bytes=1024,
            ) == b"pinned-candidate=C1\n"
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
                {"summary": "Measured", **measure_request(candidate_head[0])},
                drop_file=("metrics.json", json.dumps(metrics())),
            )
        now_t[0] += 3.0
        assert scope["repo_view"]["commit"] == candidate_head[0]
        reply = {
            "summary": "Verified improvement",
            "decision": "approve",
            **trial_review(prompt=request.prompt, delta="+12% throughput"),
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
        "--home", str(state.root), "run", "resolve", op["op_id"], "--complete", "--note", note, "--json",
    ]) == 0
    resolved = json.loads(capsys.readouterr().out)
    assert resolved["state"] == "succeeded" and resolved["result_document"]["resolved_note"] == note
    assert cli.main(["--home", str(state.root), "run", "resolve", op["op_id"], "--complete", "--note", "Duplicate"]) == 2
    assert "in state succeeded" in capsys.readouterr().err
    op_after = external_ops.operation_for_attempt(state, paused["run_id"], attempt1_id)
    assert op_after is not None and op_after["result_document"]["resolved_note"] == note

    # The original sealed grant survives the wait without becoming a submission by the resumed writer.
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
    assert "PARITY_POLICY_CHANGED" in prompt2 and "Ruled out: fused path" in prompt2
    assert "Active hypothesis: contention" in prompt2 and c1 in prompt2 and "continuation/resume.json" in prompt2
    assert "active_contract" in prompt2 and "effective_leaf_seconds" in prompt2
    assert attempt2["agent_run_id"] in settled["dispatched_retry_diagnostics_by_attempt"]

    receipt = settled["node_states"]["root/execute"]["workspace_receipt"]
    assert receipt["round_start_head"] == baseline and receipt["round_end_head"] == c1
    assert "pre_pause_receipt.txt" not in receipt["evidence_paths"]
    assert "experiments" in prompt2
    assert not (Path(paused["in_flight"]["round_evidence_dir"]).parent
                / f"r0001-{attempt2['agent_run_id']}" / "pre_pause_receipt.txt").exists()
    assert "metrics.json" in receipt["evidence_paths"]
    assert settled["settlement"]["measurement_sha256"] == receipt["acceptance_check"]["measurement_ref"]
    assert settled["settlement"]["measurement_sha256"] != workflow_support.sha(metrics())
    assert settled["working_incumbent_head"] == c1

    # Accepting produces a completed run verifiable by observer_input.read and observer_input.lesson_evidence.
    completed = engine.decide_run(state, paused["run_id"], action="approve")
    assert completed["status"] == "completed"
    run_dir = state.root / "autopilot" / "runs" / paused["run_id"]
    snapshot = workflows.inspect_manifest(run_dir / "manifest")["manifest"]["root"]["digest"]
    observed = observer_input.read(state, "demo", paused["run_id"], snapshot)
    assert observed["tokens"] == 360 and attempt1_id in observed["failed_attempts"]
    lessons = observer_input.lesson_evidence(state, "demo", paused["run_id"], snapshot)
    assert lessons["verified"] is True and lessons["metered_tokens"] == 360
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
            payload = {"external_wait": {"provider": "p" * 64, "external_handle": "j" * 256, "summary": "Queued job"}}
            return {"status": "succeeded", "result": {"artifacts": {"response": json.dumps(payload)}}}
        return {"status": "succeeded", "summary": "Done"}

    paused = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert paused["status"] == "waiting_external" and exec_calls == 1
    op = external_ops.operation_for_attempt(state, paused["run_id"], paused["in_flight"]["agent_run_id"])
    assert op is not None
    assert op["provider"] == "p" * 64 and op["external_handle"] == "j" * 256
    assert op["operation_key"].endswith(":" + workflow_support.sha([op["provider"], op["external_handle"]]))
    assert engine.advance_run(State(state.root), paused["run_id"])["status"] == "waiting_external"

    c2 = commit(repo, 2)
    external_ops.resolve_external_operation(state, op["op_id"], action="complete")
    resumed = engine.advance_run(state, paused["run_id"], leaf_runner=runner)
    assert resumed["status"] == "needs_reconciliation"
    assert "Workspace HEAD differs from the expected trial commit" in (resumed.get("stop_reason") or "")
    assert exec_calls == 1 and git(repo, "rev-parse", "HEAD") == c2


@pytest.mark.parametrize("length", [500, 2000])
def test_external_wait_preserves_single_line_summary(length):
    summary = "排队" * (length // 2)
    wait = {"provider": "slurm", "external_handle": "j1", "summary": summary}
    document = {"artifacts": {"response": json.dumps({"external_wait": wait})}}
    handoff = external_ops.extract_agent_external_wait(document)
    assert handoff is not None and handoff["summary"] == summary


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
        json.dumps({"external_wait": {"provider": "slurm", "external_handle": "j1", "summary": "x" * 2001}}),
        json.dumps({"external_wait": {"provider": "slurm", "external_handle": "j1", "summary": "bad\0summary"}}),
        json.dumps({"external_wait": {"provider": "slurm", "external_handle": "j1", "summary": "x" * 33_000}}),
        '{"external_wait": {"provider": "slurm", "external_handle": "j1", "summary": "bad \\ud800 surrogate"}}',
        '{"external_\\u0077ait": {"provider": "a", "external_handle": "1", "summary": "x"}, "external_\\u0077ait": {"provider": "b", "external_handle": "2", "summary": "y"}}',
        '{"external_\\u0077ait": {"provider": "slurm", "external_handle": "j1", "summary": "' + "x" * 33_000 + '"}}',
        json.dumps({"external_wait": {"provider": "queue", "external_handle": "j1", "summary": "queued"},
                    "measure_request": {"purpose": "trial"}}),
    ],
    ids=[
        "unknown_key", "bad_provider_slug", "control_char", "json_handle", "non_dict",
        "null_handoff", "false_op_key", "zero_op_key", "duplicate_key", "summary_too_long",
        "summary_nul", "oversized", "lone_surrogate",
        "escaped_duplicate_key", "escaped_oversized", "wait_and_measure",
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


@pytest.mark.parametrize("failure", ["invalid_external_wait", "timed_out", "failed"])
def test_writer_failure_warns_about_unreconciled_submission_without_resending(campaign, failure):
    state, _, config = campaign
    calls = []

    def runner(req):
        calls.append(req["agent_run_id"])
        (req["round_evidence_dir"] / "submit_intent.json").write_text('{"state":"submitted","job_id":"private-job"}')
        if failure == "invalid_external_wait":
            return {"status": "succeeded", "result": {"artifacts": {"response": '{"external_wait":null "next":2}'}}}
        return {"status": failure, "error": "nonzero exit"}

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    attempt, = calls
    cold = engine.inspect_run(State(state.root), run["run_id"])
    warning = cold["active_external_submission_warning"]
    assert attempt in warning and "watchdog" in warning and "private-job" not in warning
    assert warning in autopilot_cli.format_run_human(cold)
    events = engine.read_run_events(state, run["run_id"])["events"]
    failed, = [e for e in events if e["event"] == "leaf_failed"]
    assert failed["details"]["active_external_submission_warning"] == warning
    assert warning in autopilot_cli.format_stream_event_line(failed)
    assert external_ops.operation_for_attempt(state, run["run_id"], attempt) is None


def test_submission_hint_uses_bounded_nofollow_reads_and_matching_terminal_receipt(tmp_path):
    attempt = "a" * 32
    drop = ws_drops.round_evidence_dir(tmp_path, 1, attempt)
    intent = drop / "submit_intent.json"
    receipt = drop / "watchdog_receipt.json"
    outside = tmp_path / "outside"
    outside.write_text('{"job_id":"one"}')
    intent.symlink_to(outside)
    assert not ws_drops.unresolved_submission(tmp_path, 1, attempt)
    intent.unlink()
    intent.write_text(outside.read_text() + " " * 65536)
    assert not ws_drops.unresolved_submission(tmp_path, 1, attempt)
    intent.write_text(outside.read_text())
    outside.write_text('{"job_id":"one","state":"completed"}')
    receipt.symlink_to(outside)
    assert ws_drops.unresolved_submission(tmp_path, 1, attempt)
    receipt.unlink()
    for text in ("{", '{"job_id":"two","state":"completed"}', '{"job_id":"one","state":"running"}'):
        receipt.write_text(text)
        assert ws_drops.unresolved_submission(tmp_path, 1, attempt)
    receipt.write_text(outside.read_text())
    assert not ws_drops.unresolved_submission(tmp_path, 1, attempt)
    assert not ws_drops.unresolved_submission(tmp_path, 2, attempt)
    assert not (drop.parent / f"r0002-{attempt}").exists()


@pytest.mark.parametrize("indicator", [
    {"cleanup_confirmed": False}, {"reconciliation_required": True}, {"owned_workers_reaped": False},
    {"gpu_release_confirmed": False}, {"teardown_verified": False}, {"cleanup_confirmed": 1},
    {"reconciliation_required": 0}, {"teardown_verified": None},
])
def test_pending_submission_requires_terminal_watchdog_and_complete_teardown(tmp_path, indicator):
    attempt = "pending"
    drop = ws_drops.round_evidence_dir(tmp_path, 1, attempt)
    (drop / "submit_intent.json").write_text('{"state":"submit_pending"}')
    assert ws_drops.unresolved_submission(tmp_path, 1, attempt)
    receipt = drop / "watchdog_receipt.json"
    for terminal in ("Completed", "SUCCEEDED", "failed", "Cancelled", "canceled", "Stopped", "Timed_Out"):
        receipt.write_text(json.dumps({"terminal_state": terminal, "reconciliation_required": False}))
        assert not ws_drops.unresolved_submission(tmp_path, 1, attempt)
    receipt.write_text(json.dumps({"terminal_state": "Completed", **indicator}))
    assert ws_drops.unresolved_submission(tmp_path, 1, attempt)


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
    assert "active_external_submission_warning" not in persisted
    assert persisted["node_states"]["root/execute"]["failure_kind"] == "invalid_external_wait"
    assert "Invalid external_wait" in persisted["stop_reason"] == run["stop_reason"]
    with state.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM external_operations WHERE run_id=?", (run["run_id"],)).fetchone()[0] == 0


def test_readonly_leaf_external_wait_cannot_suspend_run(campaign):
    state, repo, config = campaign
    config["budget"] = {"max_rounds": 1}
    seen: list[str] = []
    config["workflow"] = workflow_support.install_trial_control(state, repo.parent)["id"]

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
                "result": trial_review("diagnostic_only", delta="noop"),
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
        assert cli.main(["--home", str(state.root), "run", "resolve", op["op_id"], "--abandon"]) == 0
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
            {"summary": "Reviewed", "decision": "approve", **trial_review("diagnostic_only", delta="noop")},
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
            {"summary": "Reviewed", "decision": "approve", **trial_review("diagnostic_only", delta="noop")},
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

    # A crash before the seal cannot authorize an external wait, even with an empty drop and unchanged HEAD.
    mark = _store.run_dir(state, failed_live["run_id"]) / "artifacts/experiments" / f"wait-{attempt_id}"
    parked = mark.rename(mark.with_suffix(".parked"))
    unsealed = engine.advance_run(State(state.root), failed_live["run_id"], clock=lambda: now_t[0])
    assert unsealed["status"] == "needs_reconciliation" and "wait snapshot" in unsealed["stop_reason"]
    assert external_ops.operation_for_attempt(state, failed_live["run_id"], attempt_id) is None
    parked.rename(mark)
    # If workspace HEAD changed after the unregistered crash, reopened recovery fails closed.
    c1 = commit(repo, 1)
    tampered = engine.advance_run(State(state.root), failed_live["run_id"], clock=lambda: now_t[0])
    assert tampered["status"] == "needs_reconciliation"
    assert "HEAD" in tampered["stop_reason"] and git(repo, "rev-parse", "HEAD") == c1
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

    # 1) The calibration writer pins paused HEAD, rejects tamper, reopens cleanly on ordinary advance,
    #    survives transient workspace lock contention via --retry-failed, and preserves mandatory retry diagnostics.
    fork_cfg = {**base_config, "workflow": "training-optimization-fork", "budget": {"max_rounds": 1},
                "acceptance_command": measurement_check(monkeypatch), "measurement_contract": measurement_contract()}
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
            return {"status": "succeeded", "summary": "Resumed fork", "result": measure_request(ws_identity.git_head(repo))}
        if req["leaf"]["path"] == "root/review":
            return {"status": "succeeded", "verdict": "approve", "result": trial_review(prompt=req["task_text"])}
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
    assert "expected trial commit" in (fork_tampered.get("stop_reason") or "")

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

    # 2) A large pre-pause drop stays byte-exact on its original inode. No copying budget applies.
    src_drop, identity = ws_drops.create_round_evidence_dir(fork_dir, 2, "f" * 32)
    big_payload = b"a" * (8 * ws_drops.MAX_SINGLE_EVIDENCE_BYTES + 32)
    source = src_drop / "candidate.diff"
    source.write_bytes(big_payload)
    inode = source.stat().st_ino
    tables = fork_dir / "artifacts/blocks"
    sealed = ws_drops.seal_evidence_drops(src_drop, identity, tables, attempt_id="f" * 32)
    assert source.stat().st_ino == inode and not source.stat().st_mode & 0o222
    member = sealed["candidate.diff"]["handle"]
    assert member["sha256"] == hashlib.sha256(big_payload).hexdigest()
    assert LocalReadOnlyArtifactStore().read_slice(
        member, grant_root=src_drop, block_table_dir=tables, offset=len(big_payload) - 17, max_bytes=20,
    ) == b"a" * 17

    # 3) Native resumed run that fails on attempt 2 remains verifiable by observer_input.lesson_evidence.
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
        return _metered_workspace_reply(request, {"summary": "Rev", "decision": "approve", **trial_review("diagnostic_only")})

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
    assert lessons2["metered_tokens"] == 240


@pytest.mark.parametrize("before_writer", [True, False])
def test_four_leaf_trial_replays_only_authorized_workspace_views(base, before_writer):
    from ergora.autopilot.coordination import _scheduler
    from ergora.autopilot.inputs import _admission, _views

    state, extra, directory = base
    planner, writer, auditor = workflow_support.trial_control_agents(state)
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
    resolved = graph_contracts.resolve_trial_roles(list(reversed(leaves)), declared=roles)
    assert resolved is not None and resolved.bindings() == roles
    assert graph_contracts.compiled_semantic_summary(composition)["trial_slots"] == roles
    historical = {key: value for key, value in composition.items() if key != "trial_roles"}
    replay = engine._admission_stub_run({}, leaves, admission={"coverage": {"kind": "custom-unclassified"}})
    replay["workflow"] = historical["root"]
    _admission.verify_manifest_roles(historical, replay, leaves)
    assert _rounds.trial_slots(replay) is None
    assert not _views.is_round_planner(replay, leaves[0])
    inferred = engine._admission_stub_run({}, leaves, admission={})
    inferred["workflow"] = composition["root"]
    engine._admit_topology(inferred, historical, {})
    assert "trial_roles" not in inferred["admission"]
    inferred["workflow"] = historical["root"]
    _admission.verify_manifest_roles(historical, inferred, leaves)
    run = engine._admission_stub_run({}, leaves, admission={})
    run["workflow"] = composition["root"]
    slots, kind = engine._admit_topology(run, composition, {})
    assert slots == _rounds.trial_slots(run) and kind == "optimization-loop"
    assert run["admission"]["trial_roles"] == roles
    run["workflow"] = composition["root"]
    _admission.verify_manifest_roles(composition, run, leaves)
    with pytest.raises(ValueError, match="trial_roles"):
        _admission.verify_manifest_roles(composition, {**run, "admission": {}}, leaves)
    aux = next(item for item in leaves if item["path"] == "root/inspect")
    assert aux["stage"] == "contract"
    assert _views.is_candidate_reviewer(run, aux) is not before_writer
    assert _views.is_pre_writer_workspace_reader(run, aux) is before_writer
    capture = {"workspace_receipt": {"round_start_head": "old", "round_end_head": "new",
                                     "git_status_ok": True, "git_status_short": [], "git_observations_ok": True,
                                     "artifact_sha256": "artifact",
                                     "workspace_repo_view": {"commit": "new"}},
               "workspace_artifact": {"sha256": "artifact", "run_id": "a" * 16}}
    run["admission"]["acceptance_command"] = {
        "verifier_sha256": "f" * 64, "argv": [sys.executable, "-I", "-B", str(directory / "verifier.py")],
        "timeout_seconds": 5, "isolation": "detached-worktree", "expose_output": False,
        "acceptance_profile": "pinned_offline_verifier", "min_abi": 1,
    }
    run["run_id"] = "b" * 16
    capture["workspace_receipt"].update(round=1, agent_run_id="a" * 32, post_acceptance_status_ok=True)
    capture["workspace_artifact"]["run_id"] = capture["workspace_receipt"]["agent_run_id"]
    capture["workspace_receipt"]["acceptance_check"] = {
        **run["admission"]["acceptance_command"], "head": "new", "passed": True, "measured_gain": True,
        **landlock.acceptance_controls(1, 1, 0), "requested_isolation": "pinned_offline_verifier",
        "tree_clean": True, "wall_timed_out": False, "workspace_sha256": "d" * 64,
        "op_id": f"measurement:{run['run_id']}:1:1", "ordinal": 1, "measurement_status": "measured",
        "contract_sha256": "1" * 64, "package_sha256": "2" * 64, "request_sha256": "3" * 64,
        "verifier_inputs": {"contract": "4" * 64},
        "producer_kind": "pinned_local_verifier", "measurement_ref": "e" * 64, "is_promotion_eligible_measurement": True,
        "stdout_truncated": False, "stdout_sha256": "e" * 64, "executed": True, "sandboxed": True,
        "exit_code": 0, "timed_out": False, "mutated_workspace": False, "post_head": "new",
    }
    nodes = {"root/edit": capture, "root/judge": {"output_sha256": "approval"}}
    decision = {"comparator_commit": "old", "measured_candidate": "new", "working_incumbent_head": "new",
                "working_incumbent_view": capture["workspace_receipt"]["workspace_repo_view"],
                "candidate_disposition": "advance_incumbent", "artifact_sha256": "artifact", "review_sha256": "approval",
                "measurement_sha256": "e" * 64, "measurement_ref": "e" * 64}
    shot = {"measurement_ref": "e" * 64, "op_id": f"measurement:{run['run_id']}:1:1",
            "status": "measured", "round": 1, "contract_sha256": "1"*64, "attempt_id": "a"*32,
            "request_sha256": "3" * 64, "package_sha256": "2" * 64, "candidate_commit": "new",
            "comparator_commit": "old", "verified_gain": True}
    run.update(initial_context={"workspace_baseline_head": "old"}, round=2, node_states=nodes,
               round_history=[{"node_states": nodes, "round": 1, "settlement": decision, "trial_measurements": [shot]}])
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


@pytest.mark.parametrize("path", ["root/review", "root/execute", "root/plan"])
def test_trial_metric_feedback_conflict_rejected_before_launch(campaign, monkeypatch, path):
    state, repo, config = campaign
    if path == "root/plan":
        config["workflow"] = workflow_support.install_trial_control(state, repo.parent)["id"]
    rule = {"feedback_node": path, "metric": "latency", "comparison": "at_most", "target": 10}
    config.update(auto_accept=True, acceptance_command=measurement_check(monkeypatch, paired_samples=[[20, 18]]),
                  measurement_contract=measurement_contract())
    baseline = git(repo, "rev-parse", "HEAD")
    calls = []

    def runner(req):
        calls.append(req["leaf"]["path"])
        if calls[-1] == "root/execute":
            commit(repo, 1)
            feedback = {"metrics": {"latency": 1}, "experiment_cards": [], "falsified_constraints": []}
            return {"status": "succeeded", "result": {"artifacts": {"response": json.dumps(feedback)}}}
        if calls[-1] == "root/review":
            return {"status": "succeeded", "verdict": "approve", "result": trial_review(prompt=req["task_text"])}
        return {"status": "succeeded", "summary": "Plan"}

    with pytest.raises(ValueError, match="feedback_node.*trial"):
        engine.start_run(state, raw_config={**config, "loop": rule}, options=engine.StartOptions(leaf_runner=runner))
    assert not calls and not engine.list_runs(state) and git(repo, "rev-parse", "HEAD") == baseline
    admitted = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    assert admitted["admission"]["trial_roles"]["reviewer"] == "root/review"


@pytest.mark.parametrize("case", [
    "absent", "incomplete", "writer_incomplete", "oversized_tree", "writer_abort", "unmatched", "regression", "candidate_local",
    "approved", "below_target", "host_verifier", "host_no_bytecode", "verifier_drift", "local_script",
    "reviewed", "shell", "reviewed_below_target", "reviewed_unmatched", "reviewed_regression", "reviewed_abort",
    "reviewed_writer_incomplete", "reviewed_incomplete",
])
def test_advancement_requires_original_matched_measurement(campaign, monkeypatch, case):
    from ergora.autopilot.settlement import _settlement

    state, repo, config = campaign
    config.update(auto_accept=True, budget={"max_rounds": 1})
    comparator = git(repo, "rev-parse", "HEAD")
    changes = {"unmatched": {"comparator_commit": "f" * 40}, "regression": {"paired_samples": [[18, 20]]},
               "candidate_local": {"verifier": "./paired-verifier"}}
    if case in {"host_verifier", "host_no_bytecode", "verifier_drift", "local_script", "shell"}:
        use_host_acceptance_abi(monkeypatch)
        if case == "shell":
            check = ["/bin/sh", "-c", "test -f model.py"]
        elif case == "local_script":
            # Precompute the exact trial pair. A matching result from candidate code is still untrusted.
            branch = git(repo, "branch", "--show-current")
            git(repo, "switch", "-c", "candidate")
            (repo / "verify.py").write_text("import sys\nprint(sys.argv[1])\n")
            git(repo, "add", "verify.py")
            candidate_head = commit(repo, 1)
            git(repo, "switch", branch)
            check = [sys.executable, "-I", "verify.py", json.dumps(paired_measurement(candidate_head, comparator))]
        else:
            check = _write_verifier(repo)
            if case == "host_no_bytecode":
                check.append("argument")
        config["acceptance_command"] = {"argv": check}
    elif case not in {"absent", "writer_incomplete", "oversized_tree", "writer_abort"} and not case.startswith("reviewed"):
        config["acceptance_command"] = measurement_check(monkeypatch, **changes.get(case, {}))

    measured = case in {"approved", "below_target", "host_verifier", "host_no_bytecode", "verifier_drift", "regression", "unmatched", "incomplete"}
    if measured:
        config["measurement_contract"] = measurement_contract()

    def runner(req):
        if req["leaf"]["path"] == "root/execute":
            if case == "local_script":
                git(repo, "merge", "--ff-only", "candidate")
                head = git(repo, "rev-parse", "HEAD")
            else:
                head = commit(repo, 1)
            if case == "verifier_drift":
                Path(config["acceptance_command"]["argv"][3]).write_text("raise SystemExit(3)")
            # A writer-controlled copy of an otherwise convincing metric cannot certify itself.
            path = req["round_evidence_dir"] / "result.json"
            path.write_text(json.dumps(paired_measurement(head, comparator)))
            if case in {"writer_incomplete", "reviewed_writer_incomplete"}:
                response = json.dumps({"observations": "partial " * 5000, "evidence_incomplete": True})
                return {"status": "succeeded", "result": {"artifacts": {"response": response}}}
            if case == "oversized_tree":
                response = json.dumps({"evidence_incomplete": True, "samples": [0] * 100_000})
                return {"status": "succeeded", "result": {"artifacts": {"response": response}}}
            if case == "writer_abort":
                return {"status": "succeeded", "result": {"summary": "Finished", "outcome_reason": "infra_env_abort"}}
            return {"status": "succeeded", "result": measure_request(head) if measured else {"summary": "Done"}}
        candidate = git(repo, "rev-parse", "HEAD")
        extra = {}
        if case.startswith("reviewed"):
            extra["measurement"] = paired_measurement(candidate, comparator, **changes.get(case.removeprefix("reviewed_"), {}))
        if case in {"incomplete", "reviewed_incomplete"}:
            extra["evidence_incomplete"] = True
        if case == "reviewed_abort":
            extra["outcome_reason"] = "infra_env_abort"
        result = trial_review(prompt=req["task_text"], measurement_ref=None if measured else "e" * 64,
                              delta="Paired measurements confirm a 10% improvement.", **extra)
        verdict = "request-changes" if case.endswith("below_target") else "approve"
        return {"status": "succeeded", "verdict": verdict, "result": result}

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    candidate = git(repo, "rev-parse", "HEAD")
    assert candidate != comparator
    if case == "local_script":
        check = run["node_states"]["root/execute"]["workspace_receipt"]["acceptance_check"]
        assert check["passed"] and not check.get("measured_gain") and "verifier_sha256" not in check
        assert check["stdout_sha256"] == hashlib.sha256((json.dumps(paired_measurement(candidate, comparator)) + "\n").encode()).hexdigest()
    if case == "verifier_drift":
        assert "verifier differs" in run["stop_reason"]
    if case.startswith("reviewed") or case == "incomplete":
        assert run["status"] == "failed" and run["node_states"]["root/review"]["failure_kind"] == "invalid_trial_feedback"
        assert run["working_incumbent_head"] == comparator and not run.get("settlement")
        return
    if case not in {"approved", "below_target", "host_verifier", "host_no_bytecode"}:
        assert run["status"] == "needs_reconciliation" and not run.get("settlement"), run.get("stop_reason")
        assert run["working_incumbent_head"] == comparator
        return
    report = run["acceptance_report"]
    settlement = run["settlement"]
    receipt = run["node_states"]["root/execute"]["workspace_receipt"]
    assert run["working_incumbent_head"] == candidate and settlement["candidate_disposition"] == "advance_incumbent"
    assert run["status"] == ("awaiting_acceptance" if case.endswith("below_target") else "completed")
    assert settlement["measurement_sha256"] == receipt["acceptance_check"]["measurement_ref"]
    assert receipt["acceptance_check"]["is_promotion_eligible_measurement"]
    if case in {"host_verifier", "host_no_bytecode"}:
        assert receipt["acceptance_check"]["sandboxed"] and not receipt["acceptance_check"]["expose_output"]
        pin = hashlib.sha256((repo.parent / "verifier.py").read_bytes()).hexdigest()
        assert receipt["acceptance_check"]["verifier_sha256"] == run["admission"]["acceptance_command"]["verifier_sha256"] == pin
        (repo.parent / "verifier.py").unlink()
        assert _completion.verify_completed_acceptance_command(_store.run_dir(state, run["run_id"]), run)
        assert settlement["measurement_sha256"] != receipt["acceptance_check"]["stdout_sha256"]
        assert "paired_samples" not in json.dumps(report["acceptance_command"]["checks"])
    if case == "approved":
        def eligible():
            return _settlement._can_auto_accept(run, run["leaves"], report, None)

        assert eligible()
        review = next(row["trial"] for row in report["leaf_results"] if row.get("trial"))
        writer = next(row for row in report["leaf_results"] if row["node"] == "root/execute")
        for record, field, changed in (
            (receipt, "git_observations_ok", False),
            (receipt, "git_status_short", [" M model.py"]),
            (receipt, "workspace_repo_view", {**receipt["workspace_repo_view"], "commit": comparator}),
            (settlement, "working_incumbent_view", {**receipt["workspace_repo_view"], "sha256": "0" * 64}),
            (settlement, "artifact_sha256", "0" * 64),
            (settlement, "review_sha256", "0" * 64),
            (run, "working_incumbent_head", comparator),
            (report, "working_incumbent_head", comparator),
        ):
            saved, record[field] = record[field], changed
            assert not eligible(), field
            record[field] = saved
        assert eligible()
        for record in (settlement, review, report, writer, receipt, receipt["acceptance_check"]):
            record["evidence_incomplete"] = True
            assert not eligible()
            record.pop("evidence_incomplete")
            record["outcome_reason"] = "local_preflight_aborted"
            assert not eligible()
            record.pop("outcome_reason")
        assert eligible()
        for key in ("measurement_ref", "producer_kind", "is_promotion_eligible_measurement", "measured_gain",
                    "measurement_status", "ordinal", "op_id", "request_sha256", "package_sha256", "contract_sha256", "verifier_inputs"):
            original = receipt["acceptance_check"].pop(key)
            assert not eligible()
            receipt["acceptance_check"][key] = original
        checks = report["acceptance_command"]["checks"]
        for row in (checks[0], receipt["acceptance_check"], run["admission"]["acceptance_command"]):
            original = row.pop("verifier_sha256")
            assert not eligible()
            row["verifier_sha256"] = "0" * 64
            assert not eligible()
            row["verifier_sha256"] = original
        assert checks[0].pop("measurement_sha256") == settlement["measurement_sha256"]
        assert not eligible()
        checks[0]["measurement_sha256"] = settlement["measurement_sha256"]
        assert eligible()
        settlement["measurement_sha256"] = "a" * 64
        assert not eligible()
        with pytest.raises(ValueError, match="measurement"):
            _completion.verify_settled_incumbent(run, report)
        settlement.pop("measurement_sha256")
        assert not eligible()


def test_ambiguous_writer_evidence_never_silences_an_exclusion():
    from ergora.autopilot.settlement import _resolution_signals

    def eligible(text):
        result = {"artifacts": {"response": text}}
        observed = _agent_receipts.trial_observations(result)
        assert _resolution_signals.response_eligible({"result": result}) is (not observed.get("evidence_incomplete"))
        return not observed.get("evidence_incomplete")

    assert eligible("Trial complete") and eligible("[OK] complete") and eligible('{"evidence_incomplete":false}')
    assert not eligible('{"measurement":{"evidence_incomplete":true}}')
    assert not eligible('{"measurement":{"outcome_reason":"infra_env_abort"}}')
    assert not eligible('{"evidence_incomplete":true, "evidence_incomplete":false}')
    assert not eligible('{"evidence_incomplete":true,"nested":' + "[" * 80 + "]" * 80 + "}")
    assert not eligible('{"evidence_incomplete":true,')


def test_host_measurement_rejects_confounded_or_non_numeric_trials():
    from ergora.autopilot.policy import paired
    from ergora.autopilot.workspace.receipts import acceptance

    end, start = "a" * 40, "b" * 40

    def valid(**changes):
        raw = json.dumps(paired_measurement(end, start, **changes)).encode()
        observation = acceptance.verifier_observations(raw, end, start)
        assert observation["producer_kind"] == "unverified_observation"
        assert not observation["is_promotion_eligible_measurement"]
        return paired.measured_workspace_gain(json.loads(raw), end, start)

    assert valid() and valid(comparison="at_least", paired_samples=[[1, 2]])
    for change in ({"profiled": True}, {"confounded": True}, {"quality_passed": False}, {"window_sha256": ""},
                   {"outcome_reason": "infra_env_abort"}, {"outcome_reason": "local_preflight_aborted"},
                   {"measured_candidate": start}, {"paired_samples": [[1, True]]}, {"paired_samples": [[2, 2]]},
                   {"paired_samples": [[1, float("nan")]]}, {"paired_samples": []}, {"comparison": "at_least"}):
        assert not valid(**change)
    assert not acceptance.verifier_observations(b"verified gain", end, start).get("measured_gain")
    raw = json.dumps(paired_measurement(end, start)).encode()
    assert not acceptance.verifier_observations(raw[:-1] + b', "quality_passed": true}', end, start).get("measured_gain")
    assert not acceptance.verifier_observations(raw, end, end).get("measured_gain")


@pytest.mark.parametrize(("remaining", "hard", "downstream", "command", "expected"), [
    (2400, 60, "review", 0, (54, 6, 480, 0)),
    (2400, 60, "host_check", 12, (42, 6, 600, 12)),
    (2400, 60, None, 0, (54, 6, 0, 0)),
    (300, 600, "review", 0, (165, 30, 105, 0)),
    (300, 600, "host_check", 10, (140, 30, 120, 10)),
    (300, 600, None, 10, (260, 30, 0, 10)),
    (2400, 2400, "review", 80, (1720, 120, 480, 80)),
    (2400, 2400, "host_check", 80, (1600, 120, 600, 80)),
    (600, 600, "review", 0, (330, 60, 210, 0)),
    (720, 720, "review", 0, (396, 72, 252, 0)),
    (900, 900, "review", 0, (495, 90, 315, 0)),
    (900, 900, "host_check", 0, (450, 90, 360, 0)),
    (10, 10, "review", 0, (5.5, 1, 3.5, 0)),
    (0, 120, "review", 120, (0, 0, 0, 0)),
])
def test_workspace_writer_reservation_arithmetic(remaining, hard, downstream, command, expected):
    writer, capture, verification, acceptance = expected
    assert profiles.writer_reservation(remaining, hard, downstream=downstream, acceptance_seconds=command) == {
        "remaining_wall_seconds": remaining, "effective_leaf_seconds": writer,
        "capture_teardown_reserve_seconds": capture, "downstream_verification_reserve_seconds": verification,
        "acceptance_command_reserve_seconds": acceptance,
    }


@pytest.mark.parametrize(("workflow", "done", "verification"), [
    ("dev-loop", False, 480), ("troubleshoot-loop", False, 480), ("template-forge", False, 600),
    ("template-forge", True, 0), ("dev-loop", True, 0),
])
def test_workspace_writer_budget_reaches_prompt_ticket_and_invocation(campaign, monkeypatch, workflow, done, verification):
    state, workspace, config = campaign
    config.update(workflow=workflow, budget={"wall_seconds": 2400, "leaf_timeout_seconds": 60})
    script = workspace.parent / "inspect.py"
    script.write_text("pass\n")
    config["acceptance_command"] = {"argv": [sys.executable, "-I", "-B", str(script)],
                                    "read_only_detached": True, "timeout_seconds": 10}
    if workflow == "template-forge":
        config.pop("routing")  # Preserve the preset's independent writer and auditor families.
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    directory = _store.run_dir(state, run["run_id"])
    now = 10.0
    ctx = ExecContext(state, directory, clock=lambda: now)
    writer = next(item for item in run["leaves"] if ws_identity.workspace_authorized(run["config"], item))
    reviewers = [item for item in run["leaves"] if item.get("review_requirement") == "required"]
    reviewer = reviewers[0]
    if done:
        for rev in reviewers:
            run["node_states"][rev["path"]].update(status="completed", completed_round=run["round"])
    policies = run["admission"]["resolved_timeouts"]
    policy = policies[writer["path"]]
    _staging._sample_campaign_time(run, ctx, writer, policy, now)
    _staging._sample_campaign_time(run, ctx, reviewer, policies[reviewer["path"]], now)
    assert "campaign_time" not in run["node_states"][reviewer["path"]]
    sample = run["node_states"][writer["path"]]["campaign_time"]
    assert sample == {"effective_leaf_seconds": 44, "remaining_wall_seconds": 2400, "capture_teardown_reserve_seconds": 6,
                      "downstream_verification_reserve_seconds": verification, "acceptance_command_reserve_seconds": 10}
    task = _tasks.build_leaf_task(run, writer).content
    for key, value in sample.items():
        assert f"{key}={value:.3f}".encode() in task
    assert b"PATH present" in task and b"Working incumbent" not in task
    entry = {"input_dir": str(directory / "inputs" / "writer"), "input_digest": "b" * 64,
             "agent_run_id": "c" * 32, "remaining_seconds": 2400, "window_deadline": now + 2400,
             "campaign_time": sample, "used_custom_runner": True}
    ticket = _tickets._dispatch_ticket(run, writer, entry, (task, [], []), _tickets.TicketBinding({}, policy))
    reserved, grant = _tickets._reserve_deadline(ticket, run, now, now)
    assert reserved.hard_timeout_seconds == 60 and reserved.capture_reserve_seconds == 16
    assert reserved.campaign_time == sample and reserved.workspace_dir == workspace
    launched, captured = [], []

    def launch(_ctx, current, _monitor):
        launched.append(current)
        return LeafOutcome(status="succeeded", summary="Done")

    def capture(_ctx, current, result, _started, _stop):
        captured.append(current)
        return result

    monkeypatch.setattr(_invocation, "_invoke_agent_backend", launch)
    monkeypatch.setattr(_invocation, "_capture_workspace_outcome", capture)
    _invocation._dispatch_leaf_body(ctx, reserved, now, _invocation._AttemptMonitor(lambda: False))
    assert captured == [reserved] and launched[0].timeout == launched[0].hard_timeout_seconds == 44
    assert launched[0].window_deadline + 6 + 10 == grant["deadline"]
    run["node_states"][writer["path"]]["timeout_grant"] = grant
    now += 40
    _staging._sample_campaign_time(run, ctx, writer, policy, now)
    retry = run["node_states"][writer["path"]]["campaign_time"]
    assert retry["capture_teardown_reserve_seconds"] == 2
    assert retry["effective_leaf_seconds"] + retry["acceptance_command_reserve_seconds"] == 18
    assert _tickets._reserve_deadline(ticket, run, now, now)[0].window_deadline == grant["deadline"]


@pytest.mark.parametrize(("hard_cap", "idle_cap", "custom"), [(None, None, False), (1500, 81, False), (None, None, True)])
def test_persistent_trial_writer_default_admission_cold_policy_and_explicit_caps(campaign, tmp_path, hard_cap, idle_cap, custom):
    state, _, config = campaign
    path = "root/run-trial" if custom else "root/execute"
    if custom:
        config["workflow"] = install_trial_workflow(state, tmp_path / "workflow", additional_reviewer=True)
    route = {"backend": "codex", "model": "gpt-6.3-astra", "effort": "persistent"}
    if hard_cap:
        route.update(leaf_timeout_seconds=hard_cap, inactivity_timeout_seconds=idle_cap)
    config["routing"] = {"node_overrides": {path: route}, "allow_provider_switch": True, "backend_reason": "Trial executor"}
    opened = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    directory, run = _store.load_run_state(State(state.root), opened["run_id"])
    writer = next(leaf for leaf in run["leaves"] if leaf["path"] == path)
    routes = {row["path"]: row for row in run["admission"]["routes"]}
    assert routes[path]["requested_effort"] == routes[path]["effective_effort"] == "persistent"
    reviewer = run["admission"]["trial_roles"]["reviewer"]
    assert routes[reviewer]["effective_effort"] != "persistent"
    policy = _tickets._frozen_timeout_policy(run, path, run_dir=directory)
    assert policy["leaf_timeout_seconds"]["value"] == (hard_cap or 14_400)
    assert policy["inactivity_timeout_seconds"]["value"] == (idle_cap or 14_400)
    assert _receipt_inputs.extended_wall_grant(run, writer) == (None if hard_cap else 14_400)
    assert profiles.workflow_default_ceiling(run["admission"], reviewer) < 14_400
    if not hard_cap:
        routes[path]["tool"] = "antigravity-cli"
        assert _receipt_inputs.extended_wall_grant(run, writer) is None
        with pytest.raises(ValueError, match="workflow default"):
            _tickets._frozen_timeout_policy(run, path, run_dir=directory)


def test_persistent_fork_grants_trial_ceiling_only_to_calibration(campaign):
    state, _, config = campaign
    path = "root/calibrate"
    config["workflow"] = "training-optimization-fork"
    config["routing"] = {
        "node_overrides": {path: {"backend": "codex", "model": "gpt-6.3-astra", "effort": "persistent"}},
        "allow_provider_switch": True, "backend_reason": "Calibration",
    }
    opened = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    directory, run = _store.load_run_state(State(state.root), opened["run_id"])
    assert _rounds.trial_slots(run) == graph_contracts.TrialRoles(writer=path, reviewer="root/review")
    writer = next(leaf for leaf in run["leaves"] if leaf["path"] == path)
    policy = _tickets._frozen_timeout_policy(run, path, run_dir=directory)
    assert policy["leaf_timeout_seconds"]["value"] == policy["inactivity_timeout_seconds"]["value"] == 14_400
    assert _receipt_inputs.extended_wall_grant(run, writer) == 14_400
    for reader in ("root/propose", "root/review"):
        assert profiles.workflow_default_ceiling(run["admission"], reader) == 7_200


def test_active_sprint_charges_cumulative_work_without_replenishment():
    original = profiles.sprint_budget(60.0004)
    assert original == {"active_limit_ms": 60_000, "active_spent_ms": 0}
    paused = profiles.charge_sprint_budget(original, 2.0001)
    resumed = profiles.charge_sprint_budget(json.loads(json.dumps(paused)), 3)
    assert profiles.remaining_sprint_seconds(resumed) == 54.999
    spent = profiles.charge_sprint_budget(resumed, 55)
    assert profiles.remaining_sprint_seconds(spent) == 0 and spent["active_spent_ms"] == 60_001
    assert original["active_spent_ms"] == 0
    for invalid in (True, -1, float("inf"), float("nan"), 86_401):
        with pytest.raises(ValueError):
            profiles.charge_sprint_budget(spent, invalid)
    with pytest.raises(ValueError):
        profiles.remaining_sprint_seconds({**spent, "active_spent_ms": -1})


def test_writer_drops_frozen_lesson_before_binding_evidence_at_exact_prompt_limit(campaign):
    state, _, config = campaign
    config["workflow"] = "dev-loop"
    opts = engine.StartOptions(auto_advance=False)
    baseline = engine.start_run(state, raw_config=config, options=opts)
    source = {"uri": "runs/original", "revision": "d" * 64}
    card = {"category": "failure_signature", "repo_scope": baseline["initial_context"]["repo_scope"],
            "run_id": "original", "statement": "Optional advice.", "terminal_at": datetime.now(UTC).isoformat(),
            "evidence_sha256": source["revision"]}
    memory.record_lesson_card(state, "demo", card, source)
    opened = engine.start_run(state, raw_config=config, options=opts)
    directory, run = _store.load_run_state(State(state.root), opened["run_id"])
    composition = workflows.inspect_manifest(directory / "manifest", material=True)["composition"]
    writer, reviewer, *_ = run["leaves"]
    upstream = ["", _tasks.UPSTREAM_HEADING, "Original evidence 证据" * 64]
    context = (upstream, {}, None)
    full = _tasks._fit_leaf_task(run, composition, writer, context)
    assert card["statement"].encode() in full.content
    assert card["statement"].encode() not in _tasks.build_leaf_task(run, reviewer).content
    required = _tasks.build_leaf_task(_tasks._without_lessons(run), writer, upstream=upstream)
    limit = _routing._compiled_prompt_bytes(composition, writer["path"], required)
    run["config"]["budget"]["max_prompt_bytes"] = limit
    exact = _tasks._fit_leaf_task(run, composition, writer, context)
    assert exact.content == required.content and upstream[-1].encode() in exact.content
    assert card["statement"].encode() not in exact.content
    _tasks.verify_leaf_task_prefix(exact.content, run, writer, 1, upstream)
    run["config"]["budget"]["max_prompt_bytes"] -= 1
    with pytest.raises(workflows.PromptCapacityError, match="shortfall 1 bytes"):
        _tasks._fit_leaf_task(run, composition, writer, context)


def test_dev_dispatch_selects_optional_cases_once_after_admission_and_replays_frozen_advice(campaign, monkeypatch):
    state, repo, config = campaign
    home = state.root.parent / "ambient"
    (home / "shared-cases").mkdir(parents=True)
    library = state.root / "shared-cases"
    library.mkdir()
    monkeypatch.setenv("ERGORA_HOME", str(home))
    config.update(workflow="dev-loop", goal="Investigate\n[rank17 07:57:11] WARNING: kernel is falling back", auto_accept=True)
    calls, tasks = [], {}

    def select(path, **options):
        calls.append(path)
        assert "kernel is falling back" in options["error_signatures"]
        return [{"case_id": "peer", "revision": 1, "sha256": "a" * 64, "uri": "shared-case://peer/1",
                 "keyword": "kernel", "match": "error_signature"}]

    def runner(attempt):
        path = attempt["leaf"]["path"]
        tasks[path] = attempt["task_text"]
        if path == "root/develop":
            commit(repo, 1)
            return {"status": "succeeded", "result": {"summary": "Updated candidate"}}
        return {
            "status": "succeeded",
            "result": {
                "summary": "Reviewed",
                "decision": "approve",
                "artifacts": {"response": json.dumps({"findings": [], "evidence": ["verified"], "limitations": []})},
            },
        }

    monkeypatch.setattr(_task_context.shared_cases, "sibling_pointers", select)
    opened = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False, leaf_runner=runner))
    assert not calls
    run = engine.advance_run(state, opened["run_id"], leaf_runner=runner)
    assert run["status"] == "completed", run.get("stop_reason")
    marker = "[ADVISORY ONLY] shared-case://peer/1"
    assert marker in tasks["root/develop"]
    assert all(marker not in tasks[p] for p in ("root/review/structure-and-quality", "root/review/correctness-and-tests"))
    _, cold = _store.load_run_state(State(state.root), opened["run_id"])
    writer = next(leaf for leaf in cold["leaves"] if leaf["path"] == "root/develop")
    attempt = cold["node_states"][writer["path"]]["last_run_id"]
    _tasks.verify_leaf_task_prefix(tasks[writer["path"]].encode(), cold, writer, _tasks.OpeningAttempt(1, attempt), [])
    assert calls == [library]


@pytest.mark.parametrize("severity", ["P0", "P1"])
def test_mutable_feedback_blocker_preserves_paragraphs_until_next_finding_or_eof(severity):
    blocker = (f"1. **[{severity}] Recovery fails**\n\nTrigger: wait returns success.\n\n"
               "Consequence: duplicate launch.\n\nFix: reconcile original attempt.")
    required, optional = _projections.split_reviewer_feedback("Notes\n" + blocker + "\n\n- [P2] Formatting\nDetails")
    assert required == blocker and "Formatting" in optional and "Fix:" not in optional
    assert _projections.split_reviewer_feedback(blocker) == (blocker, "")
    second = "P1 Preserve state\n\nTrigger: no receipt\n\nFix: refuse settlement"
    assert _projections.reviewer_blockers(blocker + "\n\n" + second) == blocker + "\n\n" + second
    titled = (f"## {severity} Lost operation\n\n### Trigger\nRestart\n\n### Notes\n\n### Consequence\nDuplicate send"
              "\n\n### Fix\nResume the original operation.")
    notes = "## Notes\nConsider a rename."
    plain = f"{severity} Missing state\n\n## Notes\n\n## Trigger\nRestart\n\n## Consequence\nLost update\n\n## Fix\nReconcile."
    middle = f"{severity} Lost operation\n\nTrigger: restart\n\n## Notes\n\nConsequence: duplicate.\n\nFix: reconcile."
    for finding in (blocker, titled, plain, "## " + plain, "### " + plain, middle, "## " + middle):
        assert _projections.split_reviewer_feedback(finding + "\n\n" + notes) == (finding, notes)
        assert _projections.reviewer_blockers(finding) == finding


@pytest.mark.parametrize("fence", ["```", "~~~~"])
@pytest.mark.parametrize("title", ["P1 duplicate send", "## __P1__ duplicate send", "### [P0] duplicate send"])
def test_blockers_keep_nested_sections_and_literal_reproduction_steps(title, fence):
    blocker = (f"{title}\n\n#### Reproduction\nRestart\n\n{fence}python\n# comment\nP2 is sample output\n"
               f"{fence[0] * 3}text\n{fence}{fence[0]}\n\n#### 后果\nDuplicate send.\n\n#### 修复建议\nReconcile first.")
    for next_section in ("## Notes", "#### P2 Naming", "- [P3] Other"):
        assert _projections.split_reviewer_feedback(f"{blocker}\n\n{next_section}") == (blocker, next_section)
    assert _projections.split_reviewer_feedback(blocker) == (blocker, "")
    example = f"{fence}\n## P0 example only\n{fence}"
    assert _projections.split_reviewer_feedback(example) == ("", example)


@pytest.mark.parametrize("workflow", ["dev-loop", "template-forge"])
def test_revision_preserves_multiline_obligation_and_frozen_candidate_without_static_essays(campaign, workflow, forge_host):
    state, repo, config = campaign
    config.update(workflow=workflow, auto_accept=True, budget={"max_rounds": 2})
    prompts = {}
    finding = ("P1 model.py:1 loses state\n\nTrigger: restart\n\n### Notes\n\n"
               "Consequence: duplicate send\n\nFix: restore the original ID.")

    def runner(attempt):
        number, path = attempt["round"], attempt["leaf"]["path"]
        prompts[number, path] = attempt["task_text"]
        if attempt["workspace_dir"] is not None:
            commit(repo, number)
            return {"status": "succeeded", "result": {"summary": "Updated candidate"}}
        if workflow == "dev-loop":
            if number == 1 and path.endswith("correctness-and-tests"):
                resp = json.dumps({
                    "findings": [{
                        "axis": "correctness", "severity": "P1", "file": "model.py", "line": 1,
                        "summary": finding, "trigger": "restart", "fix": "restore the original ID.",
                    }],
                    "evidence": ["checked model.py"], "limitations": [],
                })
                return {"status": "succeeded", "result": {"summary": "Reviewed", "decision": "request-changes", "artifacts": {"response": resp}}}
            return {"status": "succeeded", "result": {
                "summary": "Reviewed", "decision": "approve",
                "artifacts": {"response": json.dumps({"findings": [], "evidence": ["verified"], "limitations": []})},
            }}
        return {"status": "succeeded", "result": {
            "summary": "Reviewed", "decision": "request-changes" if number == 1 else "approve",
            "artifacts": {"response": ("Context\n" * 1800 + finding + "\n\nP2 Optional refactor") if number == 1 else "Fixed"},
        }}

    options = engine.StartOptions(leaf_runner=runner)
    if workflow == "template-forge":
        config.pop("routing")
        options = replace(options, acceptance_command=forge_host.command, counterfactual_provider=forge_host)
    finished = engine.start_run(state, raw_config=config, options=options)
    directory, run = _store.load_run_state(State(state.root), finished["run_id"])
    assert run["status"] == "completed" and run["round"] == 2, run.get("stop_reason")
    bound, = [item["note"] for item in run["feedback_notes"] if _projections.binding_note(item)]
    expected_finding = json.dumps(finding)[1:-1] if workflow == "dev-loop" else finding
    assert expected_finding in bound and "Optional refactor" not in bound
    writer, reviewer, *_ = run["leaves"]
    for leaf in (writer, reviewer):
        prompt = prompts[2, leaf["path"]]
        assert expected_finding in prompt
        assert "Revision-round scope freeze" not in prompt and "Treat independent-reviewer notes" not in prompt
    _tasks.verify_leaf_task_prefix(prompts[2, writer["path"]].encode(), run, writer, 2, [])
    artifact = run["node_states"][writer["path"]]["workspace_artifact"]
    grants, view = _views.leaf_read_grants(directory, run, reviewer, extra_grants=(None, [artifact]), verify=True)
    assert grants and artifact["uri"] in grants
    assert view and view["commit"] == git(repo, "rev-parse", "HEAD")
    assert view["commit"] in prompts[2, reviewer["path"]]


@pytest.mark.parametrize("custom_writer", [False, True], ids=["developer", "writable-inspector"])
def test_repeated_waits_reuse_original_grants_and_reject_wrong_operation_or_selection(campaign, tmp_path, custom_writer):
    state, repo, config = campaign
    config.update(workflow="dev-loop", budget={"max_rounds": 1})
    if custom_writer:
        inspector = workflow_support.analysis_agent(state, tmp_path, "inspector")
        _, reviewer, _ = workflows.install_preset(state, "dev-loop")["agents"]
        permissions = {**workflow_support.READ, "write": ["workspace"], "shell": True}
        definition = workflow_support.definition("custom-inspection", [
            {**workflow_support.leaf("develop", inspector), "role": "inspector", "permissions": permissions},
            {**workflow_support.leaf("review", reviewer), "depends_on": ["develop"], "review_requirement": "required"},
        ])
        definition["permissions"] = permissions
        workflows.import_bundle(state, workflow_support.write_bundle(tmp_path / "workflow", definition, "Inspect and repair."))
        config["workflow"] = definition["id"]
    calls = []
    paths = []

    def runner(req):
        leaf = req["leaf"]
        if leaf["path"] != "root/develop":
            return {
                "status": "succeeded",
                "summary": "Done",
                "verdict": "approve",
                "result": {
                    "summary": "Done",
                    "decision": "approve",
                    "artifacts": {"response": json.dumps({"findings": [], "evidence": ["verified"], "limitations": []})},
                },
            }
        drop = Path(req["round_evidence_dir"])
        assert not any(drop.iterdir())
        calls.append(req["task_text"])
        assert "effective_leaf_seconds=" in calls[-1] and "Round Evidence Drop Directory" in calls[-1]
        if len(calls) <= 2:
            number = len(calls)
            commit(repo, number)
            path = drop / f"private-name-{number}.log"
            path.write_text("private bytes 1" if number == 1 else '{"private": 2}')
            (drop / "notes").mkdir()
            (drop / "notes/argument.txt").write_text("PRIVATE COMMENTARY")
            paths.append((path, path.stat().st_ino))
            wait = {"provider": "slurm", "external_handle": f"job-{number}", "summary": "Queued",
                    "resume_hint": f"Check operation {number}"}
            return {"status": "succeeded", "result": json.dumps({"external_wait": wait})}
        return {"status": "succeeded", "summary": "Done"}

    policy = "PARITY_POLICY_CHANGED: use verified tolerance 0.003"
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    for number in (1, 2):
        assert run["status"] == "waiting_external", run.get("stop_reason")
        op = external_ops.operation_for_attempt(state, run["run_id"], run["in_flight"]["agent_run_id"])
        assert op and op["external_handle"] == f"job-{number}"
        external_ops.resolve_external_operation(state, op["op_id"], action="complete", note=policy if number == 1 else "Resolution 2")
        run = engine.advance_run(state, run["run_id"], leaf_runner=runner)
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    assert len(calls) == 3 and "Resolution 2" in calls[-1] and "Check operation 2" in calls[-1]
    directory, run = _store.load_run_state(State(state.root), run["run_id"])
    writer, reviewer, *_ = run["leaves"]
    ctx = ExecContext(state, directory)

    def grants(leaf):
        return _continuations.read_grants(directory, run, leaf, _projections.effective_run_projection(run, leaf))

    assert policy in calls[1] and policy in calls[2]
    writer_grants = grants(writer)
    resume = writer_grants["continuation/resume.json"]
    material = LocalReadOnlyArtifactStore().read_slice(
        resume["handle"], grant_root=Path(resume["grant_root"]), block_table_dir=Path(resume["block_table_dir"]),
        offset=0, max_bytes=resume["handle"]["size_bytes"],
    )
    assert hashlib.sha256(material).hexdigest() in calls[-1]
    operations = json.loads(material)["operations"]
    assert [entry["note"] for entry in operations] == [policy, "Resolution 2"]
    assert [entry["resume_hint"] for entry in operations] == ["Check operation 1", "Check operation 2"]
    packed = experiments.load_catalog(writer_grants["experiments"])
    for index, (path, inode) in enumerate(paths, 1):
        grant = experiments.resolve_catalog_uri(packed, f"experiments/r1/m{index}/{path.name}")
        assert Path(grant["grant_root"]) / grant["handle"]["locator"] == path
        assert path.stat().st_ino == inode and not path.stat().st_mode & 0o222
        assert LocalReadOnlyArtifactStore().read_slice(
            grant["handle"], grant_root=Path(grant["grant_root"]), block_table_dir=Path(grant["block_table_dir"]),
            offset=0, max_bytes=100,
        ) == (b"private bytes 1" if index == 1 else b'{"private": 2}')
    initial = grants(reviewer)
    assert set(initial) == {"experiments"}
    public = experiments.load_catalog(initial["experiments"])
    assert "private-name" not in json.dumps(public.index) and "argument.txt" not in json.dumps(public.index)
    inventory = [public.manifest(key)["opaque_inventory"][0] for key in public.index["experiments"]]
    assert [item["detected_format"] for item in inventory] == ["text", "json"]
    first, second = [item["opaque_id"] for item in inventory]
    assert experiments.resolve_catalog_uri(public, f"experiments/r1/m2/{second}")["untrusted_writer_submission"]
    with pytest.raises(ValueError, match="Unknown experiment"):
        experiments.resolve_catalog_uri(public, f"experiments/r1/m2/{first}")
    node = run["node_states"][writer["path"]]
    node["wait_evidence"]["snapshots"].reverse()
    with pytest.raises(ValueError, match="original grants"):
        grants(writer)
    node["wait_evidence"]["snapshots"].reverse()
    original_notes = node["wait_evidence"]["prior_resolutions"]
    node["wait_evidence"]["prior_resolutions"] = []
    with pytest.raises(ValueError, match="resolved operations"):
        grants(writer)
    node["wait_evidence"]["prior_resolutions"] = original_notes
    node["resume_handle"] = _continuations._freeze(ctx, run, writer, "continuation/resume.json", {"operations": operations[1:]})
    with pytest.raises(ValueError, match="resolved operations"):
        grants(writer)
    # Rebuilding after a later wait must not silently rewrite or drop the first resolution.
    with state.transaction() as db:
        db.execute("UPDATE external_operations SET result_document=json_set(result_document, '$.resume_hint', ?) WHERE op_id=?",
                   ("Rewritten hint", operations[0]["op_id"]))
    with pytest.raises(ValueError, match="original operator event"):
        _continuations._resolved_history(ctx, run, writer["path"])
    with state.transaction() as db:
        db.execute("DELETE FROM external_operations WHERE op_id=?", (operations[0]["op_id"],))
    with pytest.raises(ValueError, match="Incomplete external wait history"):
        _continuations._resolved_history(ctx, run, writer["path"])


def test_wait_catalog_checks_attachment_exclusions_before_opaque_ids_and_again_on_selection(campaign):
    state, repo, config = campaign
    config.update(workflow="dev-loop", budget={"max_rounds": 1},
                  inputs={"extra": {"author_narrative_attachments": ["reports/private.log"]}})
    attempts = []

    def runner(req):
        if req["leaf"]["role"] == "reviewer":
            return {
                "status": "succeeded",
                "summary": "Done",
                "verdict": "approve",
                "result": {
                    "summary": "Done",
                    "decision": "approve",
                    "artifacts": {"response": json.dumps({"findings": [], "evidence": ["verified"], "limitations": []})},
                },
            }
        attempts.append(req["task_text"])
        if len(attempts) == 1:
            commit(repo, 1)
            drop = Path(req["round_evidence_dir"])
            (drop / "reports").mkdir()
            (drop / "reports/private.log").write_text("PRIVATE")
            (drop / "reports/allowed.log").write_text("public")
            wait = {"provider": "slurm", "external_handle": "job-1", "summary": "Running"}
            return {"status": "succeeded", "result": json.dumps({"external_wait": wait})}
        return {"status": "succeeded", "summary": "Done"}

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert run["status"] == "waiting_external", run.get("stop_reason")
    operation = external_ops.operation_for_attempt(state, run["run_id"], run["in_flight"]["agent_run_id"])
    assert operation
    external_ops.resolve_external_operation(state, operation["op_id"], action="complete")
    run = engine.advance_run(state, run["run_id"], leaf_runner=runner)
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    directory, run = _store.load_run_state(state, run["run_id"])
    writer, reviewer, *_ = run["leaves"]
    ctx = ExecContext(state, directory)

    def catalog_for(leaf):
        projection = _projections.effective_run_projection(run, leaf)
        grants = _continuations.read_grants(directory, run, leaf, projection)
        return experiments.load_catalog(grants["experiments"])

    source = catalog_for(writer).manifest("r1/m1")
    assert {"reports/private.log", "reports/allowed.log"} <= source["members"].keys()
    initial = catalog_for(reviewer).manifest("r1/m1")
    only, = initial["opaque_inventory"]
    assert only["size_bytes"] == len(b"public")
    selected = initial["members"]
    assert list(selected) == [only["opaque_id"]]
    assert selected[only["opaque_id"]]["handle"]["locator"] == "reports/allowed.log"
    # Case-insensitive subdirectories can change the decision on replay.
    run["initial_context"]["case_insensitive_dirs"] = ["reports"]
    for extra in (run["config"]["inputs"]["extra"], run["initial_context"].get("extra", {})):
        extra["author_narrative_attachments"] = ["reports/private.log", "reports/ALLOWED.log"]
    with pytest.raises(ValueError, match="original grants"):
        catalog_for(reviewer)
    _continuations.prepare(ctx, run, reviewer)
    assert not run["node_states"][reviewer["path"]].get("experiment_catalog")


def test_compact_continuation_retains_operator_resolution_and_authenticated_overflow(campaign):
    state, _, config = campaign
    config["workflow"] = "dev-loop"
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    writer = run["leaves"][0]
    node = run["node_states"][writer["path"]]
    directory = _store.run_dir(state, run["run_id"])
    note = "PARITY_POLICY_CHANGED: matched sample tolerance"
    hint = "prior observations " * 1200 + "\nActive hypothesis: cache. Ruled out: IO."
    diagnostic = {"resume_hint": hint, "note": note, "op_id": "operation", "provider": "slurm",
                  "external_handle": "job-1", "paused_head": git(Path(config["workspace_dir"]), "rev-parse", "HEAD")}
    node["retry_context"] = {"round": 1, "previous_run_id": "b" * 32,
                             "failure_kind": external_ops.EXTERNAL_WAIT_RESOLVED, "failure_diagnostic": diagnostic}
    node["resume_handle"] = handle = _continuations._freeze(
        ExecContext(state, directory), run, writer, "continuation/resume.json", diagnostic,
    )
    node["verifier_inputs"] = {"contract": "e" * 64, "receipt": "f" * 64}
    node["campaign_time"] = {"remaining_wall_seconds": 100}
    prior = [{"op_id": "previous", "note": "PARITY_POLICY_CHANGED: preserve reference precision"}]
    node["wait_evidence"] = {"round": 1, "prior_resolutions": prior}
    line = _tasks._compact_retry_line(run, writer)
    structured = json.loads(line.removeprefix(_tasks._RETRY_DIAGNOSTIC_PREFIX))
    assert structured["note"] == note and structured["prior_resolutions"] == prior
    assert structured["paused_head"] == diagnostic["paused_head"]
    assert structured["active_contract"] == "e" * 64 and structured["latest_measurement"] == "f" * 64
    assert structured["budget"] == node["campaign_time"] and "resume_hint" not in structured
    ref = structured["resume_ref"]
    assert ref["uri"] == "continuation/resume.json" and ref["sha256"] == handle["sha256"]
    original = LocalReadOnlyArtifactStore().read_slice(
        handle, grant_root=directory / "artifacts/experiments", block_table_dir=directory / "artifacts/blocks",
        offset=0, max_bytes=ref["size"],
    )
    assert hashlib.sha256(original).hexdigest() == ref["sha256"] and json.loads(original) == diagnostic
    task = _tasks._compose_leaf_task(run, writer, (None, None, None), compact=True)
    _tasks.verify_leaf_task_prefix(task.content, run, writer, 1, [])
    forged = task.content.replace(ref["sha256"].encode(), b"0" * 64)
    with pytest.raises(ValueError, match="generated parameters"):
        _tasks.verify_leaf_task_prefix(forged, run, writer, 1, [])
