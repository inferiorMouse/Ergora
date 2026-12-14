"""Committed slice accounting, workspace read obligations and interrupted dispatch."""

import json
import subprocess
from pathlib import Path

import pytest

from ergora.agents import runs
from ergora.autopilot import _agent_receipts, _dispatch, _scheduler, _store, _workspace, engine, profiles, slice_metrics
from ergora.configuration import projects
from ergora.storage.assets import canonical_sha256
from ergora.storage.state import State


def git(repo: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", *args], cwd=repo)


def commit(repo: Path, **files: bytes) -> str:
    for name, data in files.items():
        (repo / name).write_bytes(data)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "update")
    return git(repo, "rev-parse", "HEAD").decode().strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.name", "Tester")
    git(root, "config", "user.email", "test@example.org")
    commit(root, **{"model.py": b"original\n"})
    return root


def config(repo: Path, **extra) -> dict:
    return {"project": "demo", "workflow": "dev-loop", "goal": "Update model", "auto_accept": True,
            "workspace_dir": str(repo), "inputs": {"extra": extra}}


@pytest.mark.parametrize(("lines", "expected"), [(600, "ok"), (601, "advisory"), (1500, "advisory"), (1501, "warning")])
def test_thresholds_and_deduplicated_git_reads(repo, lines, expected):
    base = _workspace.git_head(repo)
    assert base is not None
    head = commit(repo, **{"new.py": b"pass\n" * lines})
    calls = []

    def read(args):
        calls.append(args)
        return True, git(repo, *args), ""

    result = slice_metrics.change_metrics(read, start=base, baseline=base, head=head)
    row = result["round"]
    assert row == result["cumulative"] and len(calls) == 3
    assert row["prod_changed"] == lines and row["budget_status"] == expected
    assert row["patch_bytes"] == len(git(repo, "diff", "--binary", "--full-index", base, head))
    assert ("compaction_advisory" in result) == (lines > 1500)


def test_scopes_deletions_reverts_and_custom_thresholds(repo):
    review = _workspace.git_head(repo)
    baseline = commit(repo, **{"new.py": b"pass\n" * 3000})
    (repo / "new.py").unlink()
    start = commit(repo, **{"test_model.py": b"pass\n" * 4})
    head = commit(repo, **{"extra.py": b"pass\n" * 2})
    policy = slice_metrics.development_policy({
        "review_base": review, "scope": ["src/"],
        "slice_budget": {"warning": {"round": {"prod_changed": 1}}},
        "hard_constraints": {"slice": {"mr": {"files": 2}}},
    })
    result = slice_metrics.change_metrics(lambda args: (True, git(repo, *args), ""), start=start, baseline=baseline,
                                          head=head, policy=policy)
    assert result["round"]["budget_status"] == "warning"
    assert result["cumulative"]["prod_deleted"] == 3000
    assert result["cumulative"]["total_changed"] == 3006
    assert result["mr"]["test_to_code_ratio"] == 2 and result["mr"]["budget_status"] == "ok"
    assert result["compaction_advisory"]["reasons"] == ["round.warning", "cumulative.warning"]


def test_binary_rename_generated_and_noop(repo):
    base = _workspace.git_head(repo)
    (repo / "model.py").rename(repo / "other\tfile.py")
    head = commit(repo, **{"bin": b"\0bytes", "x.generated.py": b"pass\n", "file.md": b"# Title\n"})
    metrics = slice_metrics.change_metrics(lambda args: (True, git(repo, *args), ""), start=head, baseline=base, head=head)
    assert metrics["round"]["files"] == metrics["round"]["patch_bytes"] == 0
    row = metrics["cumulative"]
    assert row["files"] == 4 and row["binary_files"] == 1
    assert row["docs_config"] == row["generated_or_renamed"] == 1
    assert row["test_to_code_ratio"] is None and row["total_added"] == 2


@pytest.mark.parametrize("extra", [
    {"scope": "../"}, {"scope": ["../src"]}, {"review_base": "HEAD"}, {"slice_budget": {}},
    {"slice_budget": {"warning": {"other": {"files": 1}}}}, {"slice_budget": {"round": {"files": False}}},
    {"hard_constraints": {"slice": {"round": {}}}}, {"hard_constraints": {"slice": {"round": {"other": 0}}}},
    {"hard_constraints": {"slice": {"mr": {"files": 1}}}}, {"hard_constraints": {"slice": {"round": {"files": -1}}}},
])
def test_development_admission_only(extra):
    raw = config(Path.cwd(), **extra)
    with pytest.raises(ValueError):
        profiles.normalize_config(raw)
    raw["workflow"] = "training-optimization-loop"
    assert profiles.normalize_config(raw)["inputs"]["extra"] == extra


def test_absent_commit_rejected_at_admission(tmp_path, repo):
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    with pytest.raises(ValueError, match="review_base"):
        engine.start_run(state, raw_config=config(repo, review_base="a" * 40), options=engine.StartOptions(auto_advance=False))


def test_unavailable_inventory_cannot_pass_binding_limits():
    policy = slice_metrics.development_policy({"hard_constraints": {"slice": {"round": {"files": 1}}}})
    result = slice_metrics.change_metrics(lambda args: (False, b"", "failed"), start="a", baseline="a", head="b", policy=policy)
    assert result["round"]["files"] is None
    assert result["round"]["exceeded_limits"] == ["files"]
    assert result["compaction_advisory"]["severity"] == "exceeded"


def test_approved_candidate_requires_audited_budget_waiver(tmp_path, repo):
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)

    def runner(attempt):
        if attempt["workspace_dir"]:
            commit(repo, **{"new.py": b"pass\n"})
        return {"status": "succeeded", "result": {"summary": "Done", "decision": "approve"}}

    raw = config(repo, hard_constraints={"slice": {"round": {"files": 0}}})
    run = engine.start_run(state, raw_config=raw, options=engine.StartOptions(leaf_runner=runner))
    assert run["status"] == "awaiting_acceptance" and run["acceptance_report"]["all_reviews_approved"]
    run_id = run["run_id"]
    receipt = run["node_states"]["root/develop"]["workspace_receipt"]
    path = _store.run_dir(state, run_id) / "artifacts" / receipt["artifact_uri"]
    assert '"change_metrics"' in path.read_text()
    assert engine.inspect_run(state, run_id)["compaction_advisory"]["severity"] == "exceeded"
    for reason in (None, "  "):
        with pytest.raises(ValueError, match="waive-slice-budget"):
            engine.decide_run(state, run_id, "approve", engine.DecisionOptions(leaf_runner=runner, note="OK", slice_budget_waiver=reason))
    reason = "Single atomic change"
    accepted = engine.decide_run(state, run_id, "approve", engine.DecisionOptions(leaf_runner=runner, slice_budget_waiver=reason))
    assert accepted["status"] == "completed" and accepted["decision_history"][-1]["slice_budget_waiver"] == reason
    assert _store._has_human_final_approval(accepted, require_waiver=True)
    accepted["decision_history"][-1].pop("slice_budget_waiver")
    assert not _store._has_human_final_approval(accepted, require_waiver=True)
    accepted["node_states"]["root/develop"]["workspace_receipt"]["change_metrics"]["round"]["files"] = 0
    with pytest.raises(ValueError, match="sealed capture differs"):
        _store.verify_completed_acceptance_command(_store.run_dir(state, run_id), accepted)
    accepted["admission"]["slice_policy"]["caps"].clear()
    with pytest.raises(ValueError, match="frozen admission"):
        _store.load_admitted_acceptance_command(_store.run_dir(state, run_id), accepted)


def external_reads(intervals, *, delivered=True, digest="a" * 64):
    item = {"uri": "workspace/ws-1.md", "sha256": "a" * 64, "size": 100}
    handle = {"size_bytes": 100, "sha256": item["sha256"]}
    events = []
    for a, b in intervals:
        read = {**item, "kind": "external_artifact", "sha256": digest, "offset": a, "bytes": b - a, "slice_sha256": "c" * 64}
        op = {"attempt": "a" * 32, "commit": None, "tool": "read", "success": True, "uri": item["uri"],
              "offset": a, "arguments_sha256": "d" * 64, "output_sha256": "b" * 64}
        events.append(json.dumps({
            "method": "tools/call", "tool": "read", "success": True,
            "operation": op, "operation_sha256": canonical_sha256(op),
            "read": read, "receipt_sha256": canonical_sha256(read),
        }))
    scope = {"external_artifacts": {item["uri"]: {"handle": handle}}}
    reads = runs._external_read_receipts(scope, "\n".join(events).encode(), frozenset(["b" * 64] if delivered else []))
    return {"external_reads": reads}, [item, {"uri": "workspace/evidence-1/raw.log"}]


@pytest.mark.parametrize("intervals", [[(0, 5)], [(0, 50)] * 2, [(0, 60), (20, 90)], [(0, 25), (26, 100)]])
@pytest.mark.parametrize("claim", [
    {"role": "reviewer", "verdict": "approve"},
    {"role": "reviewer", "verdict": "request-changes", "trial": {"measured_delta_summary": "faster"}},
    {"role": "implementer", "verdict": None, "required_coverage": True},
])
def test_incomplete_reads_reject_only_certifying_claims(intervals, claim):
    args = external_reads(intervals)
    with pytest.raises(ValueError, match="read receipt"):
        _agent_receipts.verify_workspace_artifact_reads(*args, **claim)
    _agent_receipts.verify_workspace_artifact_reads(*args, role="reviewer", verdict="request-changes")


def test_complete_out_of_order_and_delivery_identity():
    verify = _agent_receipts.verify_workspace_artifact_reads
    verify(*external_reads([(30, 100), (0, 30)]), role="reviewer", verdict="approve")
    with pytest.raises(ValueError, match="read receipt"):
        verify(*external_reads([(0, 100)], delivered=False), role="reviewer", verdict="approve")
    with pytest.raises(ValueError, match="fixed scope"):
        external_reads([(0, 100)], digest="c" * 64)


@pytest.mark.parametrize(("committed", "evidence"), [(True, False), (False, True), (True, True)])
def test_writer_interruption_seals_surviving_work(tmp_path, repo, committed, evidence):
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    calls = []

    def interrupted(attempt):
        calls.append(attempt["leaf"]["path"])
        if committed:
            commit(repo, **{"new.py": b"pass\n"})
        if evidence:
            (attempt["round_evidence_dir"] / "trial.log").write_text("measured")
        return {"status": "failed", "error": "Process received SIGKILL"}

    run = engine.start_run(state, raw_config=config(repo), options=engine.StartOptions(leaf_runner=interrupted))
    assert calls == ["root/develop"] and run["status"] == "failed" and not run["in_flight_leaves"]
    node = run["node_states"]["root/develop"]
    assert node["output_sha256"] is None and node["status"] == "failed"
    receipt, artifact = _workspace.load_verified_round_capture(
        _store.run_dir(state, run["run_id"]), instance="root/develop", agent_run_id=node["last_run_id"],
    )
    assert receipt == node["workspace_receipt"] and artifact == node["workspace_artifact"]
    assert receipt["native_interruption"]["status"] == "failed"
    assert receipt["round_end_head"] == git(repo, "rev-parse", "HEAD").decode().strip()
    assert (receipt["round_end_head"] != receipt["round_start_head"]) == committed
    assert bool(receipt["captured_evidence_files"]) == evidence


@pytest.mark.parametrize(("error", "persist", "status", "count"), [
    ("SSE EOF", False, "completed", 2),
    ("connection reset by peer", True, "failed", 2),
    ("invalid structured result", True, "failed", 1),
])
def test_readonly_retry_preserves_writer_and_is_bounded(tmp_path, repo, error, persist, status, count):
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    calls = []

    def runner(attempt):
        path = attempt["leaf"]["path"]
        calls.append(path)
        if path == "root/review" and (persist or calls.count(path) == 1):
            return {"status": "failed", "error": error}
        return {"status": "succeeded", "result": {"summary": "Done", "decision": "approve"}}

    run = engine.start_run(state, raw_config=config(repo), options=engine.StartOptions(leaf_runner=runner))
    assert run["status"] == status and calls == ["root/develop"] + ["root/review"] * count
    assert not run["in_flight_leaves"] and run["reconciliation"] is None


def test_restart_captures_orphaned_writer_after_verified_exit(tmp_path, repo):
    from ergora.runtime import processes

    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    opening = engine.start_run(state, raw_config=config(repo), options=engine.StartOptions(auto_advance=False))
    directory, run = _store.load_run_state(state, opening["run_id"])
    with _store.state_lock(directory):
        tickets = _dispatch.prepare_tickets_locked(
            _scheduler.ExecContext(state, directory), run, run["leaves"][:1], verify_leaves=_scheduler.verify_dispatch_leaves,
        )
    assert tickets and tickets[0].round_evidence_dir
    ticket = tickets[0]
    aid = ticket.agent_run_id
    runs._store(state, {
        "kind": "composition-agent-run", "project": "demo", "id": aid, "status": "running",
        "input_digest": ticket.input_digest, "policy": {"mode": ticket.mode},
    })
    output = state.root / "runs" / aid
    output.mkdir(parents=True)
    with subprocess.Popen(["cat"], stdin=subprocess.PIPE, start_new_session=True) as process:
        leader = {"leader": processes.identity(process.pid), "pgid": process.pid, "subreaper": True}
        (output / "process-leader.json").write_text(json.dumps(leader))
        head = commit(repo, **{"candidate.py": b"pass\n"})
        (tickets[0].round_evidence_dir / "trial.log").write_text("measured")
        process.kill()
        process.wait()
    (output / "process-exited.json").write_text(json.dumps({**leader, "subtree_cleanup_confirmed": True}))
    result = engine.advance_run(state, run["run_id"])
    assert result["status"] == "failed" and result["reconciliation"] is None
    node = result["node_states"]["root/develop"]
    assert node["workspace_receipt"]["round_end_head"] == head and node["attempts"] == 1
    assert node["workspace_receipt"]["captured_evidence_files"][0]["path"] == "trial.log"
    assert runs.inspect_run(state, "demo", aid)["run"]["status"] == "failed"
    assert engine.is_retry_target_eligible(state, result, "root/develop")
    assert node["workspace_receipt"]["change_metrics"]["round"]["prod_added"] == 1


@pytest.mark.parametrize("reopen", ["retry", "extend"])
def test_retry_cannot_erase_prior_commits_from_round_cap(tmp_path, repo, reopen):
    from fixtures.autopilot_support import record_native_failure

    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    raw = config(repo, hard_constraints={"slice": {"round": {"files": 0}}})

    def fail(attempt):
        commit(repo, **{"first.py": b"pass\n"})
        (repo / "pending.py").write_text("pass\n")
        (attempt["round_evidence_dir"] / "log").write_text("partial")
        if reopen == "extend":
            return {"status": "timed_out", "timeout_reason": "wall_timeout"}
        return {"status": "failed", "error": "SSE EOF"}

    def finish(_):
        return {"status": "succeeded", "result": {"summary": "OK", "decision": "approve"}}

    run = engine.start_run(state, raw_config=raw, options=engine.StartOptions(leaf_runner=fail))
    commit(repo)
    if reopen == "retry":
        assert run["status"] == "failed"
        record_native_failure(state, run, "root/develop", "failed")
        resumed = engine.retry_failed_run(state, run["run_id"], leaf_runner=finish)
    else:
        options = engine.DecisionOptions(leaf_runner=finish, wall_seconds=8000)
        resumed = engine.decide_run(state, run["run_id"], "extend", options)
    assert resumed["status"] == "awaiting_acceptance"
    assert resumed["node_states"]["root/develop"]["workspace_receipt"]["change_metrics"]["round"]["files"] == 2
