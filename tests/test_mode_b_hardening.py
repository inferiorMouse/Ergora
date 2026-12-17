"""Incumbent, evidence, recovery and dispatch contracts for three-role optimization."""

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
    analysis_agent,
    forge_writer_check,
    install_reader,
    measurement_check,
    paired_measurement,
    record_native_failure,
    reserve_local_measurement,
    trial_review,
    use_host_acceptance_abi,
    workspace_reply,
)
from fixtures.git_support import init_git_repo

from ergora.agents.attempts import run_delivery
from ergora.agents.backend_adapters.antigravity import AntigravityBackend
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
from ergora.autopilot.workspace.receipts import seal as ws_seal
from ergora.configuration import projects
from ergora.definitions import workflows
from ergora.evidence import experiments
from ergora.improvement import memory
from ergora.interfaces import cli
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
    planner, writer, auditor = workflows.install_preset(state, "training-optimization-loop")["agents"]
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
    ("root/plan", "root/execute", "root/review"),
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
    config["acceptance_command"] = measurement_check(monkeypatch)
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
    assert len(heads) == 2
    state = State(state.root)
    run = engine.advance_run(state, run["run_id"])
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    assert starts == [baseline, heads[0], heads[0], heads[0]]
    assert [p["repo_view"]["commit"] for p in plans[1:]] == starts[1:]
    assert all(not w.get("repo_view") for w in writers)
    assert run["initial_context"]["workspace_baseline_head"] == baseline
    assert plans[0]["repo_view"]["commit"] == run["initial_context"]["repo_view"]["commit"] == baseline
    assert tuple(leaf["path"] for leaf in run["leaves"]) == paths
    second = run["round_history"][1]["node_states"][paths[1]]
    assert list(plans[2]["external_artifacts"]) == [second["workspace_artifact"]["uri"]]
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
    assert not run["node_states"]["root/review"].get("failure_kind")
    if claim == "advance":
        assert run["status"] == "needs_reconciliation" and "verified paired measurement" in run["stop_reason"]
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
                **trial_review(opening, opening, "diagnostic_only", constraints=scope),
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


def _write_verifier(repo, monkeypatch, *, prerequisite=""):
    reserve_local_measurement(monkeypatch)
    path = repo.parent / "verifier.py"
    path.write_text(
        "import json, os\n" + prerequisite
        + "result = json.load(open(os.environ['ERGORA_MEASUREMENT_CONTRACT']))\n"
        "result.pop('verifier_sha256')\n"
        "assert result['candidate_commit'] == os.environ['ERGORA_MEASURED_CANDIDATE']\n"
        "assert result['comparator_commit'] == os.environ['ERGORA_COMPARATOR_COMMIT']\n"
        "result.update(status='measured', cleanup_confirmed=True, quality_passed=True, profiled=False, paired_samples=[[20,18],[21,19]])\n"
        "print(json.dumps(result))\n"
    )
    return [sys.executable, "-I", str(path)]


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
            candidate = git(repo, "rev-parse", "HEAD")
            result = trial_review(candidate, comparator, measurement=paired_measurement(candidate, comparator))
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
    argv = _write_verifier(repo, monkeypatch) if pinned else ["/bin/sh", "-c", "test -f model.py"]
    config.update(auto_accept=True, acceptance_command={"argv": argv})

    def command(self, request):
        if request.role == "implementer":
            candidate = commit(repo, 1)
            return _metered_workspace_reply(request, {"summary": "Done", "artifacts": {"response": "Committed"}},
                                            drop_file=("metrics.json", json.dumps(paired_measurement(candidate, comparator))))
        if request.role == "reviewer":
            candidate = git(repo, "rev-parse", "HEAD")
            trial = trial_review(candidate, comparator, measurement=None if pinned else paired_measurement(candidate, comparator))
            return _metered_workspace_reply(request, {"summary": "Verified", "decision": "approve", **trial})
        return _metered_workspace_reply(request, {"summary": "Plan", "artifacts": {"response": "Measure"}})

    monkeypatch.setattr(AntigravityBackend, "command", command)
    completed = engine.start_run(state, raw_config=config)
    if not pinned:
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
    reviewer = run["node_states"]["root/review"]
    reviewer["trial_measurement_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="original trial review"):
        _agent_receipts.verify_agent_leaf(reopened, run, run["leaves"][-1])
    reviewer.pop("trial_measurement_sha256")
    check = run["node_states"]["root/execute"]["workspace_receipt"]["acceptance_check"]
    assert settled["measurement_sha256"] == check["measurement_ref"] != check["stdout_sha256"]
    settled["measurement_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="verified incumbent measurement"):
        verify()


@pytest.mark.usefixtures("source_task_mcp")
def test_verifier_aborts_cannot_teach_falsifications_or_trigger_stagnation_after_restart(campaign, monkeypatch):
    state, repo, config = campaign
    baseline = git(repo, "rev-parse", "HEAD")
    use_host_acceptance_abi(monkeypatch)
    verifier = repo.parent / "abort.py"
    verifier.write_text(
        'import json\n'
        'reason = "infra_env_abort" if "VALUE = 1" in open("model.py").read() else "local_preflight_aborted"\n'
        'print(json.dumps({"outcome_reason": reason, "evidence_incomplete": True}))\n'
    )
    config.update(budget={"max_rounds": 2}, acceptance_command={"argv": [sys.executable, "-I", "-B", str(verifier)]})
    heads = []

    def command(self, request):
        if request.role == "implementer":
            heads.append(commit(repo, len(heads) + 1))
        if request.role != "reviewer":
            return _metered_workspace_reply(request, {"summary": "Done", "artifacts": {"response": "Probe"}})
        assert "paired_gain_verified=false" in request.prompt
        assert "evidence_incomplete=true" in request.prompt
        claim = {"hypothesis": "Kernel fusion reduces latency", "observation": "Latency rose instead"}
        review = trial_review(heads[-1], baseline, "discard_to_incumbent", constraints=[claim])
        return _metered_workspace_reply(request, {"summary": "Discard", "decision": "request-changes", **review})

    monkeypatch.setattr(AntigravityBackend, "command", command)
    run = engine.start_run(state, raw_config=config)
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    assert not run.get("stagnation_advisory") and len(heads) == 2
    reasons = ["infra_env_abort", "local_preflight_aborted"]
    for entry, reason in zip([*run["round_history"], run], reasons, strict=True):
        check = entry["node_states"]["root/execute"]["workspace_receipt"]["acceptance_check"]
        assert check["passed"] and not check.get("measured_gain") and not check["expose_output"]
        for row in (check, entry["settlement"]):
            assert row["outcome_reason"] == reason and row["evidence_incomplete"] is True
    assert run["acceptance_report"]["outcome_reason"] == reasons[-1]
    done = engine.decide_run(State(state.root), run["run_id"], action="approve")
    assert done["status"] == "completed"
    state = State(state.root)
    directory, cold = _store.load_run_state(state, run["run_id"])
    assert not _rounds.experiment_ledger(cold, 2, {})["falsified_constraints"]
    projection = observer_input.read_incident_projection(state, run["run_id"])
    assert projection["completeness"] == "verified"
    assert [row["outcome_reason"] for row in projection["settlements"]] == reasons
    snapshot = workflows.inspect_manifest(directory / "manifest")["manifest"]["root"]["digest"]
    lessons = observer_input.lesson_evidence(state, "demo", run["run_id"], snapshot)
    assert lessons["verified"] and not lessons["signals"]
    cold["round_history"][0]["settlement"].pop("outcome_reason")
    with pytest.raises(ValueError, match="lost an exclusion"):
        _rounds.experiment_ledger(cold, 2, {})


def test_trial_downgrade_event_persists_across_continuing_round(campaign, monkeypatch):
    from ergora.autopilot.state import _events

    state, repo, config = campaign
    use_host_acceptance_abi(monkeypatch)
    check = _write_verifier(repo, monkeypatch, prerequisite='if open("model.py").read().strip() != "VALUE = 2": raise SystemExit(1)\n')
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


@pytest.mark.parametrize("sequence", [
    ("discard", "discard"), ("diagnostic", "discard"), ("discard", "invalid"),
    ("discard", "discard", "advance"), ("discard", "confounded"), ("incomplete", "discard"),
    ("discard", "evidence_incomplete"), ("discard", "discard", "invalid"),
    ("discard", "infra_env_abort"), ("local_preflight_aborted", "discard"),
])
def test_stagnation_is_observational_and_resets_on_advance(campaign, sequence, capsys, monkeypatch):
    from ergora.autopilot import supervisor
    from ergora.interfaces.cli import main

    state, repo, config = campaign
    baseline = git(repo, "rev-parse", "HEAD")
    config["budget"] = {"max_rounds": len(sequence)}
    if "advance" in sequence:
        config["acceptance_command"] = measurement_check(monkeypatch)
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
                                delta="" if kind == "discard" else "Regression of 3 ms")
        payload = json.loads(response["artifacts"]["response"])
        if kind in {"incomplete", "confounded", "evidence_incomplete"}:
            payload[kind] = True
        if kind in {"local_preflight_aborted", "infra_env_abort"}:
            payload.update(outcome_reason=kind, falsified_constraints=["Unverified hypothesis"])
        response["artifacts"]["response"] = json.dumps(payload)
        return {"status": "succeeded", "verdict": "request-changes", "result": {} if kind == "invalid" else response}

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert calls == ["root/plan", "root/execute", "root/review"] * len(sequence)
    assert run["status"] == ("failed" if "invalid" in sequence else "awaiting_acceptance"), run.get("stop_reason")
    events = engine.read_run_events(state, run["run_id"], after_seq=0, limit=500)["events"]
    notices = [e["details"] for e in events if e["event"] == "stagnation_advisory"]
    assert len(notices) == int(sequence[:2] == ("discard", "discard"))
    for record, kind in zip((*run["round_history"], run), sequence, strict=True):
        if kind in {"local_preflight_aborted", "infra_env_abort"}:
            assert record["settlement"]["outcome_reason"] == kind
            assert record["settlement"]["evidence_incomplete"] is True
            if record is not run:
                ledger = _rounds.experiment_ledger(run, run["round"], {})
                assert ledger["trajectory"][0]["outcome_reason"] == kind and not ledger["falsified_constraints"]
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
        elif "invalid" in sequence:
            assert run["node_states"]["root/review"]["failure_kind"] == "invalid_trial_feedback"
            if sequence[:2] == ("discard", "discard"):
                assert notices[0]["round"] == 2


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


@pytest.mark.parametrize(
    ("sequence", "expect_triggered"),
    [
        (("falsified_diagnostic", "falsified_diagnostic"), True),
        (("falsified_diagnostic", "discard"), True),
        (("pure_diagnostic", "pure_diagnostic"), False),
    ],
    ids=["two_falsified_diagnostics", "falsified_then_discard", "two_pure_profiling_diagnostics"],
)
def test_stagnation_advisory_counts_falsified_diagnostic_rounds_but_not_pure_profiling(campaign, sequence, expect_triggered):
    state, repo, config = campaign
    baseline = git(repo, "rev-parse", "HEAD")
    config["budget"] = {"max_rounds": len(sequence)}

    def runner(req):
        path, number = req["leaf"]["path"], req["round"]
        kind = sequence[number - 1]
        if path == "root/execute" and kind == "discard":
            commit(repo, number)
        if path != "root/review":
            return {"status": "succeeded", "summary": "Done"}
        disposition = "discard_to_incumbent" if kind == "discard" else "diagnostic_only"
        constraints = [f"Candidate {number} regressed throughput by 4%"] if kind == "falsified_diagnostic" else []
        review = trial_review(
            git(repo, "rev-parse", "HEAD"),
            baseline,
            disposition,
            constraints=constraints,
            delta=f"Round {number} measured delta",
        )
        return {"status": "succeeded", "verdict": "request-changes", "result": review}

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    events = engine.read_run_events(state, run["run_id"], after_seq=0, limit=500)["events"]
    notices = [e["details"] for e in events if e["event"] == "stagnation_advisory"]
    if expect_triggered:
        advisory = run.get("stagnation_advisory")
        assert advisory and advisory["triggered"] is True and advisory["consecutive_non_advancing"] == 2
        assert len(notices) == 1
    else:
        assert "stagnation_advisory" not in run and notices == []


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
    config["acceptance_command"] = measurement_check(monkeypatch)
    now_t = [1000.0]
    exec_calls: list[dict[str, object]] = []
    candidate_head: list[str] = []
    run_id_holder: list[str] = []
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
                        "summary": "Queued 8xGPU benchmark",
                        "resume_hint": hint,
                    }
                }
                return _metered_workspace_reply(
                    request,
                    {"summary": "Queued", "artifacts": {"response": json.dumps(payload)}},
                    drop_file=("pre_pause_receipt.txt", "pinned-candidate=C1\n"),
                )
            packed = experiments.load_catalog(scope["external_artifacts"]["experiments"])
            assert packed["audience"] == "writer"
            grant = scope["external_artifacts"]["continuation/resume.json"]
            raw = LocalReadOnlyArtifactStore().read_slice(
                grant["handle"], grant_root=Path(grant["grant_root"]), block_table_dir=Path(grant["block_table_dir"]),
                offset=0, max_bytes=grant["handle"]["size_bytes"],
            )
            assert hashlib.sha256(raw).hexdigest() in request.prompt
            operation, = json.loads(raw)["operations"]
            assert operation["resume_hint"] == hint and operation["note"] == note
            prior = experiments.resolve_catalog_uri(packed, "experiments/r1/m1/pre_pause_receipt.txt")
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
                {"summary": "Measured", "artifacts": {"response": "Completed external benchmark"}},
                drop_file=("metrics.json", json.dumps(metrics())),
            )
        now_t[0] += 3.0
        assert scope["repo_view"]["commit"] == candidate_head[0]
        reply = {
            "summary": "Verified improvement",
            "decision": "approve",
            **trial_review(candidate_head[0], baseline, delta="+12% throughput", measurement=metrics()),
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
        "--home", str(state.root), "resolve", op["op_id"], "--complete", "--note", note, "--json",
    ]) == 0
    resolved = json.loads(capsys.readouterr().out)
    assert resolved["state"] == "succeeded" and resolved["result_document"]["resolved_note"] == note
    assert cli.main(["--home", str(state.root), "resolve", op["op_id"], "--complete", "--note", "Duplicate"]) == 2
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
    replay["workflow"] = historical["root"]
    _admission.verify_manifest_roles(historical, replay, leaves)
    assert _rounds.trial_slots(replay) is None
    assert not _views.is_round_planner(replay, leaves[0])
    inferred = engine._admission_stub_run({}, leaves, admission={})
    inferred["workflow"] = composition["root"]
    engine._admit_topology(inferred, historical, {})
    assert inferred["admission"]["trial_roles"] == roles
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
        "verifier_sha256": "f" * 64, "argv": ["python", "-I", "/verifier.py"], "timeout_seconds": 5,
        "isolation": "detached-worktree",
    }
    run["run_id"] = "b" * 16
    capture["workspace_receipt"]["round"] = 1
    capture["workspace_receipt"]["acceptance_check"] = {
        **run["admission"]["acceptance_command"], "head": "new", "passed": True, "measured_gain": True,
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
                "measurement_sha256": "e" * 64}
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


@pytest.mark.parametrize("path", ["root/review", "root/execute", "root/plan"])
def test_trial_metric_feedback_conflict_rejected_before_launch(campaign, monkeypatch, path):
    state, repo, config = campaign
    rule = {"feedback_node": path, "metric": "latency", "comparison": "at_most", "target": 10}
    config.update(auto_accept=True, acceptance_command=measurement_check(monkeypatch, paired_samples=[[20, 18]]))
    baseline = git(repo, "rev-parse", "HEAD")
    calls = []

    def runner(req):
        calls.append(req["leaf"]["path"])
        if calls[-1] == "root/execute":
            commit(repo, 1)
            feedback = {"metrics": {"latency": 1}, "experiment_cards": [], "falsified_constraints": []}
            return {"status": "succeeded", "result": {"artifacts": {"response": json.dumps(feedback)}}}
        if calls[-1] == "root/review":
            return {"status": "succeeded", "verdict": "approve", "result": trial_review(git(repo, "rev-parse", "HEAD"), baseline)}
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
            check = _write_verifier(repo, monkeypatch)
            if case == "host_no_bytecode":
                check[2:2] = ["-B"]
                check.append("argument")
        config["acceptance_command"] = {"argv": check}
    elif case != "absent" and not case.startswith("reviewed"):
        config["acceptance_command"] = measurement_check(monkeypatch, **changes.get(case, {}))

    def runner(req):
        if req["leaf"]["path"] == "root/execute":
            if case == "local_script":
                git(repo, "merge", "--ff-only", "candidate")
                head = git(repo, "rev-parse", "HEAD")
            else:
                head = commit(repo, 1)
            if case == "verifier_drift":
                Path(config["acceptance_command"]["argv"][2]).write_text("raise SystemExit(3)")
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
        if req["leaf"]["path"] != "root/review":
            return {"status": "succeeded", "summary": "Done"}
        candidate = git(repo, "rev-parse", "HEAD")
        result = trial_review(candidate, comparator, delta="Paired measurements confirm a 10% improvement.")
        review = json.loads(result["artifacts"]["response"])
        review.update(evidence_incomplete=case in {"incomplete", "reviewed_incomplete"})
        if case not in {"absent", "candidate_local", "local_script"}:
            overrides = changes.get(case.removeprefix("reviewed_"), {}) if case.startswith("reviewed_") else {}
            review.update(measurement=paired_measurement(candidate, comparator, **overrides))
        if case == "reviewed_abort":
            review["outcome_reason"] = "infra_env_abort"
        result["artifacts"]["response"] = json.dumps(review)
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
    from ergora.autopilot.policy import benchmark

    end, start = "a" * 40, "b" * 40

    def valid(**changes):
        raw = json.dumps(paired_measurement(end, start, **changes)).encode()
        observation = benchmark.verifier_observations(raw, end, start)
        assert observation["producer_kind"] == "unverified_observation"
        assert not observation["is_promotion_eligible_measurement"]
        return benchmark.measured_workspace_gain(json.loads(raw), end, start)

    assert valid() and valid(comparison="at_least", paired_samples=[[1, 2]])
    for change in ({"profiled": True}, {"confounded": True}, {"quality_passed": False}, {"window_sha256": ""},
                   {"outcome_reason": "infra_env_abort"}, {"outcome_reason": "local_preflight_aborted"},
                   {"measured_candidate": start}, {"paired_samples": [[1, True]]}, {"paired_samples": [[2, 2]]},
                   {"paired_samples": [[1, float("nan")]]}, {"paired_samples": []}, {"comparison": "at_least"}):
        assert not valid(**change)
    assert not benchmark.verifier_observations(b"verified gain", end, start).get("measured_gain")
    raw = json.dumps(paired_measurement(end, start)).encode()
    assert not benchmark.verifier_observations(raw[:-1] + b', "quality_passed": true}', end, start).get("measured_gain")
    assert not benchmark.verifier_observations(raw, end, end).get("measured_gain")


@pytest.mark.parametrize(("remaining", "hard", "downstream", "command", "expected"), [
    (2400, 60, "review", 0, (54, 6, 360, 0)),
    (2400, 60, "host_check", 12, (42, 6, 480, 12)),
    (2400, 60, None, 0, (54, 6, 0, 0)),
    (300, 600, "review", 0, (195, 30, 75, 0)),
    (300, 600, "host_check", 10, (170, 30, 90, 10)),
    (300, 600, None, 10, (260, 30, 0, 10)),
    (2400, 2400, "review", 80, (1840, 120, 360, 80)),
    (2400, 2400, "host_check", 80, (1720, 120, 480, 80)),
    (10, 10, "review", 0, (6.5, 1, 2.5, 0)),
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
    ("dev-loop", False, 360), ("troubleshoot-loop", False, 360), ("template-forge", False, 480),
    ("template-forge", True, 0), ("dev-loop", True, 0),
])
def test_workspace_writer_budget_reaches_prompt_ticket_and_invocation(campaign, monkeypatch, workflow, done, verification):
    state, workspace, config = campaign
    config.update(workflow=workflow, budget={"wall_seconds": 2400, "leaf_timeout_seconds": 60})
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    directory = _store.run_dir(state, run["run_id"])
    now = 10.0
    ctx = ExecContext(state, directory, clock=lambda: now)
    writer = next(item for item in run["leaves"] if ws_identity.workspace_authorized(run["config"], item))
    reviewer = next(item for item in run["leaves"] if item.get("review_requirement") == "required")
    if done:
        run["node_states"][reviewer["path"]].update(status="completed", completed_round=run["round"])
    policies = run["admission"]["resolved_timeouts"]
    policy = policies[writer["path"]]
    run["config"]["acceptance_command"] = {"timeout_seconds": 10}
    monkeypatch.setattr(_completion, "load_admitted_acceptance_command", lambda _path, run: run["config"]["acceptance_command"])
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


def test_persistent_procedural_fork_keeps_nontrial_ceiling(campaign):
    state, _, config = campaign
    path = "root/calibrate"
    config["workflow"] = "training-optimization-fork"
    config["routing"] = {
        "node_overrides": {path: {"backend": "codex", "model": "gpt-6.3-astra", "effort": "persistent"}},
        "allow_provider_switch": True, "backend_reason": "Calibration",
    }
    opened = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    directory, run = _store.load_run_state(State(state.root), opened["run_id"])
    assert _rounds.trial_slots(run) is None
    writer = next(leaf for leaf in run["leaves"] if leaf["path"] == path)
    policy = _tickets._frozen_timeout_policy(run, path, run_dir=directory)
    assert policy["leaf_timeout_seconds"]["value"] == policy["inactivity_timeout_seconds"]["value"] == 7_200
    assert _receipt_inputs.extended_wall_grant(run, writer) == 7_200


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
    writer, reviewer = run["leaves"]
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
    home = state.root.parent / "home"
    library = home / "shared-cases"
    library.mkdir(parents=True)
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
        return {"status": "succeeded", "result": {"summary": "Reviewed", "decision": "approve"}}

    monkeypatch.setattr(_task_context.shared_cases, "sibling_pointers", select)
    opened = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False, leaf_runner=runner))
    assert not calls
    run = engine.advance_run(state, opened["run_id"], leaf_runner=runner)
    assert run["status"] == "completed", run.get("stop_reason")
    marker = "[ADVISORY ONLY] shared-case://peer/1"
    assert marker in tasks["root/develop"] and marker not in tasks["root/review"]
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
def test_revision_preserves_multiline_obligation_and_frozen_candidate_without_static_essays(campaign, workflow):
    state, repo, config = campaign
    config.update(workflow=workflow, auto_accept=True, budget={"max_rounds": 2})
    prompts = {}
    finding = ("P1 model.py:1 loses state\n\nTrigger: restart\n\n### Notes\n\n"
               "Consequence: duplicate send\n\nFix: restore the original ID.")

    def runner(attempt):
        number, path = attempt["round"], attempt["leaf"]["path"]
        prompts[number, path] = attempt["task_text"]
        if attempt["workspace_dir"] is not None:
            head = commit(repo, number)
            if workflow == "template-forge":
                engine.record_host_check_receipt(state, attempt["run_id"], forge_writer_check(attempt, head))
            return {"status": "succeeded", "result": {"summary": "Updated candidate"}}
        return {"status": "succeeded", "result": {
            "summary": "Reviewed", "decision": "request-changes" if number == 1 else "approve",
            "artifacts": {"response": ("Context\n" * 1800 + finding + "\n\nP2 Optional refactor") if number == 1 else "Fixed"},
        }}

    finished = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    directory, run = _store.load_run_state(State(state.root), finished["run_id"])
    assert run["status"] == "completed" and run["round"] == 2, run.get("stop_reason")
    bound, = [item["note"] for item in run["feedback_notes"] if _projections.binding_note(item)]
    assert finding in bound and "Optional refactor" not in bound
    writer, reviewer = run["leaves"]
    for leaf in (writer, reviewer):
        prompt = prompts[2, leaf["path"]]
        assert finding in prompt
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
        inspector = analysis_agent(state, tmp_path, "inspector")
        _, reviewer = workflows.install_preset(state, "dev-loop")["agents"]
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
            return {"status": "succeeded", "summary": "Done", "verdict": "approve"}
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
    writer, reviewer = run["leaves"]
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
    assert all(not entry["manifest"]["members"] for entry in public["experiments"].values())
    assert "private-name" not in json.dumps(public) and "argument.txt" not in json.dumps(public)
    inventory = [entry["manifest"]["opaque_inventory"][0] for entry in public["experiments"].values()]
    assert [item["detected_format"] for item in inventory] == ["text", "json"]
    first, second = [item["opaque_id"] for item in inventory]
    review_node = run["node_states"][reviewer["path"]]
    review_node["supplemental_experiments"] = [second]
    _continuations.prepare(ctx, run, reviewer)
    followup = experiments.load_catalog(grants(reviewer)["experiments"])
    assert list(followup["experiments"]) == ["r1/m2"] and first not in json.dumps(followup)
    assert experiments.resolve_catalog_uri(followup, f"experiments/r1/m2/{second}")["untrusted_writer_submission"]
    review_node["supplemental_experiments"] = [first]
    with pytest.raises(ValueError, match="original grants"):
        grants(reviewer)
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
        if req["leaf"]["path"] == "root/review":
            return {"status": "succeeded", "summary": "Done", "verdict": "approve"}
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
    writer, reviewer = run["leaves"]
    ctx = ExecContext(state, directory)

    def catalog_for(leaf):
        projection = _projections.effective_run_projection(run, leaf)
        grants = _continuations.read_grants(directory, run, leaf, projection)
        return experiments.load_catalog(grants["experiments"])

    source = catalog_for(writer)["experiments"]["r1/m1"]["manifest"]
    assert {"reports/private.log", "reports/allowed.log"} <= source["members"].keys()
    initial = catalog_for(reviewer)["experiments"]["r1/m1"]["manifest"]
    only, = initial["opaque_inventory"]
    assert only["size_bytes"] == len(b"public") and not initial["members"]
    review_node = run["node_states"][reviewer["path"]]
    review_node["supplemental_experiments"] = [only["opaque_id"]]
    _continuations.prepare(ctx, run, reviewer)
    selected = catalog_for(reviewer)["experiments"]["r1/m1"]["manifest"]["members"]
    assert selected[only["opaque_id"]]["handle"]["locator"] == "reports/allowed.log"
    # Case-insensitive subdirectories can change the decision on replay.
    run["initial_context"]["case_insensitive_dirs"] = ["reports"]
    for extra in (run["config"]["inputs"]["extra"], run["initial_context"].get("extra", {})):
        extra["author_narrative_attachments"] = ["reports/private.log", "reports/ALLOWED.log"]
    with pytest.raises(ValueError, match="absent from the frozen"):
        catalog_for(reviewer)
    with pytest.raises(ValueError, match="absent from the frozen"):
        _continuations.prepare(ctx, run, reviewer)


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
