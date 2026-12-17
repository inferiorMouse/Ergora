"""Committed slice accounting, workspace read obligations and interrupted dispatch."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
from fixtures.autopilot_support import mutate_run, native_development_config, workspace_reply
from fixtures.git_support import init_git_repo

import ergora.agents.mcp.audit as mcp_audit
from ergora.agents import run_inspection
from ergora.agents.attempts import run_delivery, run_records
from ergora.agents.backend_adapters.antigravity import AntigravityBackend
from ergora.autopilot import handoff
from ergora.autopilot.attempts import _agent_receipts, _completion
from ergora.autopilot.coordination import _scheduler, engine
from ergora.autopilot.dispatch import _dispatch
from ergora.autopilot.policy import profiles, slice_metrics
from ergora.autopilot.state import _store
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.git import objects as ws_objects
from ergora.autopilot.workspace.receipts import capture as ws_capture
from ergora.autopilot.workspace.receipts import seal as ws_seal
from ergora.configuration import projects
from ergora.interfaces.terminal import autopilot_cli
from ergora.review import hygiene
from ergora.review.compaction_index import build_compaction_index
from ergora.storage.assets import canonical_sha256
from ergora.storage.state import State, owner_epoch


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
    init_git_repo(root, {"model.py": "original\n"}, message="update")
    return root


def config(repo: Path, **extra) -> dict:
    return {"project": "demo", "workflow": "dev-loop", "goal": "Update model", "auto_accept": True,
            "workspace_dir": str(repo), "inputs": {"extra": extra}}


@pytest.mark.parametrize(("lines", "expected"), [(600, "ok"), (601, "advisory"), (1500, "advisory"), (1501, "warning")])
def test_thresholds_and_deduplicated_git_reads(repo, lines, expected):
    base = ws_identity.git_head(repo)
    assert base is not None
    head = commit(repo, **{"new.py": b"pass\n" * lines})
    calls = []

    def read(args):
        calls.append(args)
        return True, git(repo, *args), ""

    result = slice_metrics.change_metrics(read, start=base, baseline=base, head=head)
    row = result["round"]
    assert row["test_hygiene"]["analyzed_paths"] == 0
    assert {k: v for k, v in row.items() if k != "test_hygiene"} == result["cumulative"] and len(calls) == 1
    assert row["prod_changed"] == lines and row["budget_status"] == expected
    assert row["patch_bytes"] == len(git(repo, "diff", "--binary", "--full-index", base, head))
    assert ("compaction_advisory" in result) == (lines > 1500)


def test_round_hygiene_reads_only_regular_python_endpoints(repo):
    body = b"def test_renamed():\n    assert True\n" * 10
    base = commit(repo, **{"old.txt": body, "test_old.py": b"def test_existing(): pass\n"})
    (repo / "old.txt").rename(repo / "test_renamed.py")
    (repo / "test_renamed.py").write_bytes(body + b"pass\n")
    (repo / "test_old.py").write_bytes(b"def test_existing(): assert True\n")
    git(repo, "add", "-A")
    target = git(repo, "rev-parse", "HEAD:model.py").decode().strip()
    git(repo, "update-index", "--add", "--cacheinfo", f"120000,{target},test_link.py")
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{base},test_gitlink.py")
    git(repo, "update-index", "--chmod=+x", "test_renamed.py")
    git(repo, "commit", "-qm", "mixed endpoints")
    head = git(repo, "rev-parse", "HEAD").decode().strip()
    assert b"old.txt\ttest_renamed.py" in git(repo, "diff", "-M", "--name-status", base, head)
    seen = {}

    def read_tests(changes, summary):
        for change in changes:
            seen[change.path] = change.before
            blobs = {oid: git(repo, "cat-file", "blob", oid).decode() for oid in (change.before, change.after) if oid}
            summary.analyze(change, blobs)

    metrics = slice_metrics.change_metrics(lambda args: (True, git(repo, *args), ""), start=base, baseline=base,
                                           head=head, read_tests=read_tests)
    assert seen == {"test_renamed.py": None, "test_old.py": git(repo, "rev-parse", f"{base}:test_old.py").decode().strip()}
    hints = metrics["round"]["test_hygiene"]
    assert (hints["analyzed_paths"], hints["omitted_paths"]) == (2, 2)
    assert hints["limitations"] == ["non-regular-test-file"]


def test_scopes_deletions_reverts_and_custom_thresholds(repo):
    review = ws_identity.git_head(repo)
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
    assert "index_with_compaction_index" in result["compaction_advisory"]["suggested_actions"]


@pytest.mark.parametrize(("changed", "severity"), [(1, None), (2, "warning"), (3, "exceeded")])
def test_preflight_compaction_before_dispatch(tmp_path, repo, changed, severity):
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    base = ws_identity.git_head(repo)
    commit(repo, **{"new.py": b"pass\n" * changed})
    raw = config(repo, review_base=base, slice_budget={"warning": {"mr": {"prod_changed": 1}}},
                 hard_constraints={"slice": {"mr": {"prod_changed": 2}}})
    run = engine.start_run(state, raw_config=raw, options=engine.StartOptions(auto_advance=False))
    seen = engine.inspect_run(state, run["run_id"])
    if severity is None:
        assert "preflight_compaction_advisory" not in run["admission"]
        assert "compaction_advisory" not in run and "compaction_advisory" not in seen
        return
    advisory = run["admission"]["preflight_compaction_advisory"]
    assert advisory == run["compaction_advisory"] == seen["compaction_advisory"]
    assert advisory["preflight"] and advisory["recommended"] and advisory["severity"] == severity
    assert advisory["reasons"] == [f"mr.{severity}"]
    assert "index_with_compaction_index" in advisory["suggested_actions"]
    line, = [line for line in autopilot_cli.format_run_human(seen).splitlines() if "ergora run review plan" in line]
    assert "ergora run review compaction-index" in line and "root/develop=ergora-mr-compaction" in line
    assert f"mr.{severity}" in line
    runtime = {"severity": "warning", "reasons": ["round.warning"]}
    seen["node_states"]["root/develop"]["workspace_receipt"] = {"change_metrics": {"compaction_advisory": runtime}}
    assert slice_metrics.status_advisory(seen) == runtime


@pytest.mark.parametrize("name", ["other file.py", pytest.param("other\tfile.py", marks=pytest.mark.skipif(
    sys.platform == "win32", reason="Tabs are not portable filenames"))])
def test_binary_rename_generated_and_noop(repo, name):
    base = ws_identity.git_head(repo)
    (repo / "model.py").rename(repo / name)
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


def test_compaction_advisory_clears_after_writer_reduces_mr(tmp_path, repo):
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    base = ws_identity.git_head(repo)
    commit(repo, **{"new.py": b"pass\n" * 3})

    def compact(attempt):
        if attempt["workspace_dir"]:
            commit(repo, **{"new.py": b"pass\n"})
        return {"status": "succeeded", "result": {"summary": "Done", "decision": "approve"}}

    raw = config(repo, review_base=base, slice_budget={"warning": {"mr": {"prod_changed": 1}}})
    raw.update(auto_accept=False, budget={"max_rounds": 2})
    run = engine.start_run(state, raw_config=raw, options=engine.StartOptions(leaf_runner=compact))
    assert run["status"] == "awaiting_acceptance"
    assert run["admission"]["preflight_compaction_advisory"]["reasons"] == ["mr.warning"]
    assert slice_metrics.current_metrics(run)[0]["mr"]["budget_status"] == "ok"
    assert slice_metrics.status_advisory(run) is None
    assert "compaction_advisory" not in engine.inspect_run(state, run["run_id"])
    options = engine.DecisionOptions(auto_advance=False, note="Recheck the compact change", leaf_runner=compact)
    paused = engine.decide_run(state, run["run_id"], "revise", options)
    assert paused["round"] == 2 and not slice_metrics.current_metrics(paused)
    assert slice_metrics.current_metrics(paused["round_history"][0])[0]["mr"]["budget_status"] == "ok"
    assert "compaction_advisory" not in paused
    assert "compaction_advisory" not in engine.inspect_run(state, run["run_id"])


def test_compaction_advisory_handles_partial_and_multiline_fields():
    assert "unknown" in slice_metrics.format_advisory_line({"reasons": None})
    line = slice_metrics.format_advisory_line({"severity": "warning\nnow", "reasons": ["mr.\twarning", None],
                                              "suggested_leaf_skill": "root\x00/develop\rnext"})
    assert line.isprintable() and "warning now (mr. warning)" in line and "root /develop next" in line


def test_unavailable_inventory_cannot_pass_binding_limits():
    policy = slice_metrics.development_policy({"hard_constraints": {"slice": {"round": {"files": 1}}}})
    result = slice_metrics.change_metrics(lambda args: (False, b"", "failed"), start="a", baseline="a", head="b", policy=policy)
    assert result["round"]["test_hygiene"]["status"] == "unavailable"
    assert result["round"]["files"] is None
    assert result["round"]["exceeded_limits"] == ["files"]
    assert result["compaction_advisory"]["severity"] == "exceeded"
    assert "suggested_leaf_skill" not in result["compaction_advisory"]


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
    assert _completion._has_human_final_approval(accepted, require_waiver=True)
    accepted["decision_history"][-1].pop("slice_budget_waiver")
    assert not _completion._has_human_final_approval(accepted, require_waiver=True)
    accepted["node_states"]["root/develop"]["workspace_receipt"]["change_metrics"]["round"]["files"] = 0
    with pytest.raises(ValueError, match="sealed capture differs"):
        _completion.verify_completed_acceptance_command(_store.run_dir(state, run_id), accepted)
    accepted["admission"]["slice_policy"]["caps"].clear()
    with pytest.raises(ValueError, match="frozen admission"):
        _completion.load_admitted_acceptance_command(_store.run_dir(state, run_id), accepted)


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
    reads = run_delivery._external_read_receipts(scope, "\n".join(events).encode(), frozenset(["b" * 64] if delivered else []))
    return {"external_reads": reads}, [item]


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
    receipt, artifact = ws_seal.load_verified_round_capture(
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


@pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux process identity from /proc")
@pytest.mark.parametrize("cleanup", [True, False])
def test_restart_captures_orphaned_writer_after_verified_exit(tmp_path, repo, cleanup):
    from ergora.runtime.process import process_identity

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
    run_records._store(state, {
        "kind": "composition-agent-run", "project": "demo", "id": aid, "status": "running",
        "input_digest": ticket.input_digest, "policy": {"mode": ticket.mode},
    })
    output = state.root / "runs" / aid
    output.mkdir(parents=True)
    with subprocess.Popen(["cat"], stdin=subprocess.PIPE, start_new_session=True) as process:
        leader = {"leader": process_identity.identity(process.pid), "pgid": process.pid, "subreaper": True}
        (output / "process-leader.json").write_text(json.dumps(leader))
        head = commit(repo, **{"candidate.py": b"pass\n"})
        (tickets[0].round_evidence_dir / "trial.log").write_text("measured")
        process.kill()
        process.wait()
    (output / "process-exited.json").write_text(json.dumps({**leader, "subtree_cleanup_confirmed": cleanup}))
    def unexpected_dispatch(_):
        pytest.fail("Surviving work must be captured without a second model invocation")

    result = engine.advance_run(state, run["run_id"], leaf_runner=unexpected_dispatch)
    with state.connect() as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        owner, epoch = db.execute("SELECT owner_epoch, fencing_epoch FROM autopilot_runs WHERE run_id=?",
                                  (run["run_id"],)).fetchone()
    assert tuple(json.loads(owner)) == owner_epoch() and epoch == result["fencing_epoch"] > opening["fencing_epoch"]
    if not cleanup:
        assert result["status"] == "needs_reconciliation" and result["reconciliation"]
        node = result["node_states"]["root/develop"]
        assert node["attempts"] == 1 and node["last_run_id"] == aid and not node.get("workspace_receipt")
        assert ws_identity.git_head(repo) == head and not list((directory / "artifacts/workspace").glob("ws-*.md"))
        assert not result["node_states"]["root/review"]["attempts"]
        return
    assert result["status"] == "failed" and result["reconciliation"] is None
    node = result["node_states"]["root/develop"]
    assert node["workspace_receipt"]["round_end_head"] == head and node["attempts"] == 1
    assert node["workspace_receipt"]["captured_evidence_files"][0]["path"] == "trial.log"
    assert run_inspection.inspect_run(state, "demo", aid)["run"]["status"] == "failed"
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


def test_edited_rename_counts_against_target_budget(repo, tmp_path):
    body = b"".join(f"v{i} = {i}\n".encode() for i in range(400))
    base = commit(repo, **{"old.py": body})
    (repo / "old.py").rename(repo / "renamed.py")
    (repo / "model.py").rename(repo / "unchanged.py")
    head = commit(repo, **{"renamed.py": body + b"pass\n" * 3})
    names = git(repo, "diff", "-M", "--name-status", base, head)
    assert b"R099" in names and b"R100" in names
    policy = slice_metrics.development_policy({"hard_constraints": {"slice": {"round": {"prod_changed": 2}}}})
    request = ws_identity.CaptureRequest(instance="root/author-and-pack", agent_run_id="a" * 32, round_num=1,
        baseline_head=base, round_start_head=base, evidence_drop_dir=None, slice_policy=policy,
        expected_identity=ws_identity.workspace_identity(repo))
    receipt, _ = ws_capture.capture_round_evidence(tmp_path / "run", repo, request)
    result = receipt["change_metrics"]
    row = result["round"]
    assert row["prod_changed"] == row["prod_added"] == 3 and row["files"] == 2
    assert row["budget_status"] == "exceeded" and row["exceeded_limits"] == ["prod_changed"]
    assert result["compaction_advisory"]["suggested_leaf_skill"] == "root/author-and-pack=ergora-mr-compaction"


def test_doc_filename_prefixes_do_not_hide_production_source_budget(repo):
    from ergora.storage.git import classify_change_path

    for prod_path in ("src/license_manager.py", "src/LicenseService.java", "src/license.py", "src/dockerfile.py"):
        assert classify_change_path(prod_path) == "prod_code"
    for doc_path in ("LICENSE", "LICENSE-MIT", "LICENSE.md", "Dockerfile", "Dockerfile.prod", "README.zh-CN", "Makefile"):
        assert classify_change_path(doc_path) == "docs_config"
    (repo / "src").mkdir()
    base = commit(repo, **{"src/license_manager.py": b"x = 1\n"})
    head = commit(repo, **{"src/license_manager.py": b"x = 1\ny = 2\nz = 3\nw = 4\n"})
    policy = slice_metrics.development_policy({"hard_constraints": {"slice": {"round": {"prod_changed": 2}}}})
    metrics = slice_metrics.change_metrics(lambda args: (True, git(repo, *args), ""), start=base, baseline=base,
                                           head=head, policy=policy)
    assert metrics["round"]["prod_changed"] == 3 and metrics["round"]["budget_status"] == "exceeded"


def test_empty_evidence_file_is_sealed_without_omission(tmp_path, repo):
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)

    def runner(attempt):
        if attempt["workspace_dir"]:
            (attempt["round_evidence_dir"] / "empty.log").touch()
        return {"status": "succeeded", "result": {"summary": "Done", "decision": "approve"}}

    run = engine.start_run(state, raw_config=config(repo), options=engine.StartOptions(leaf_runner=runner))
    receipt = run["node_states"]["root/develop"]["workspace_receipt"]
    assert not receipt["evidence_collection_limit_reached"]
    assert receipt["evidence_omitted_files"] == receipt["evidence_omitted_during_fitting"] == 0
    assert receipt["captured_evidence_files"] == [{"path": "empty.log", "included": True, "bytes": 0, "truncated": False}]


def test_one_unread_workspace_byte_is_a_confirmed_coverage_gap():
    with pytest.raises(mcp_audit.IncompleteResourceCoverageError) as failure:
        _agent_receipts.verify_workspace_artifact_reads(*external_reads([(0, 99)]), role="reviewer", verdict="approve")
    assert failure.value.missing == [dict(uri="workspace/ws-1.md", size=100, covered_bytes=99, missing_bytes=1)]


@pytest.mark.skipif(sys.platform != "linux", reason="Native workspace dispatch requires Linux")
@pytest.mark.parametrize("fault", ["gap", "tampered", "missing"])
def test_native_approval_gap_and_waiver_replay(tmp_path, repo, monkeypatch, source_task_mcp, fault):
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    raw = native_development_config(repo)
    raw["inputs"] = {"extra": {"hard_constraints": {"slice": {"round": {"files": 0}}}}}
    calls = []

    def command(self, request):
        calls.append(request.role)
        reply = {"summary": "Complete", "artifacts": {"response": "Checked"}}
        if request.role == "reviewer":
            reply["decision"] = "approve"
        else:
            commit(repo, **{"new.py": b"pass\n"})
        return workspace_reply(request, reply, omit_last_byte=len(calls) == 2)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    settle = _scheduler.commit_single_leaf_in_batch_locked

    def interrupt(ctx, latest, ticket, outcome, elapsed, **kwargs):
        if ticket.leaf["role"] == "reviewer":
            assert outcome.failure_kind == "incomplete_evidence_delivery", outcome
            missing, = outcome.failure_diagnostic["missing_resources"]
            assert missing["covered_bytes"] == missing["size"] - 1
            audit = state.root / "runs" / (ticket.agent_run_id + ".mcp-native.jsonl")
            if fault == "tampered":
                audit.chmod(0o600)
                audit.write_bytes(b"invalid\n")
            elif fault == "missing":
                audit.unlink()
            raise RuntimeError("Interrupt after native rejection")
        return settle(ctx, latest, ticket, outcome, elapsed, **kwargs)

    run = engine.start_run(state, raw_config=raw, options=engine.StartOptions(auto_advance=False))
    rid = run["run_id"]
    with monkeypatch.context() as patch:
        patch.setattr(_scheduler, "commit_single_leaf_in_batch_locked", interrupt)
        with pytest.raises(RuntimeError, match="Interrupt after native rejection"):
            engine.advance_run(state, rid)
    failed = engine.advance_run(state, rid)
    if fault != "gap":
        assert failed["status"] == "needs_reconciliation"
        assert not engine.is_retry_target_eligible(state, failed, "root/review")
        return
    assert failed["status"] == "failed" and not failed["reconciliation"], failed["stop_reason"]
    assert engine.is_retry_target_eligible(state, failed, "root/review")
    pending = engine.retry_failed_run(state, rid)
    assert pending["status"] == "awaiting_acceptance" and len(calls) == 3, pending["stop_reason"]
    accepted = engine.decide_run(state, rid, "approve", engine.DecisionOptions(slice_budget_waiver="Atomic change"))
    assert accepted["status"] == "completed"
    exported = handoff.export_execution_handoff(state, rid, kind="development-work")
    assert handoff.inspect_handoff(state, rid, exported["handoff_id"]) == exported
    mutate_run(state, rid, lambda doc: doc["decision_history"][-1].pop("slice_budget_waiver"))
    with pytest.raises(ValueError, match="audited final waiver"):
        handoff.inspect_handoff(state, rid, exported["handoff_id"])


def test_scoped_decisive_members_and_explicit_index_require_complete_delivery():
    delivery, workspace = external_reads([(0, 100)])
    verify = _agent_receipts.verify_workspace_artifact_reads
    item = workspace[0]
    index = {**item, "uri": "workspace/evidence-1/INDEX.md"}
    log = {**item, "uri": "workspace/evidence-1/check.log"}
    other = {**item, "uri": "workspace/evidence-11/check.log"}
    with pytest.raises(mcp_audit.IncompleteResourceCoverageError, match=index["uri"]):
        verify(delivery, [item, index], role="reviewer", verdict="approve")
    delivery = {**delivery, "required_workspace_evidence": [other, log]}
    verify(delivery, workspace, role="reviewer", verdict="request-changes")
    with pytest.raises(mcp_audit.IncompleteResourceCoverageError, match=log["uri"]):
        verify(delivery, workspace, role="reviewer", verdict="approve")
    with pytest.raises(mcp_audit.IncompleteResourceCoverageError) as failure:
        verify(delivery, [item, index], role="reviewer", verdict="approve")
    assert [row["uri"] for row in failure.value.missing] == [index["uri"], log["uri"]]
    delivery["external_reads"][log["uri"]] = {**delivery["external_reads"][item["uri"]], "size": 99}
    with pytest.raises(ValueError, match="differs from sealed artifact"):
        verify(delivery, [item, index], role="reviewer", verdict="approve")
    delivery["external_reads"][log["uri"]] = delivery["external_reads"][item["uri"]]
    verify(delivery, workspace, role="reviewer", verdict="approve")
    with pytest.raises(mcp_audit.IncompleteResourceCoverageError, match=other["uri"]):
        verify(delivery, [], role="reviewer", verdict="approve")


@pytest.mark.skipif(sys.platform != "linux", reason="Native workspace dispatch requires Linux")
@pytest.mark.parametrize("decision", ["approve", "request-changes"])
def test_native_approval_requires_spilled_log_and_retries_only_reviewer(tmp_path, repo, monkeypatch, source_task_mcp, decision):
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    calls = []

    def command(self, request):
        calls.append(request.role)
        reply = {"summary": "Complete", "artifacts": {"response": "Checked"}}
        if request.role == "reviewer":
            reply["decision"] = decision
            return workspace_reply(request, reply, omit_evidence=len(calls) == 2)
        commit(repo, **{"new.py": b"pass\n"})
        argv, stdin = workspace_reply(request, reply)
        argv[2] = ("import os, pathlib; drop = pathlib.Path(os.environ['ERGORA_ROUND_EVIDENCE_DIR']); "
                   "(drop / 'check.log').write_bytes(b'check passed\\n' * 400); "
                   "(drop / 'parity.tsv').write_bytes(b'a\\tb\\n0\\t\\n'); " + argv[2])
        return argv, stdin

    monkeypatch.setattr(AntigravityBackend, "command", command)
    run = engine.start_run(state, raw_config=native_development_config(repo))
    if decision == "request-changes":
        review = run["node_states"]["root/review"]
        assert review["status"] == "completed" and review["verdict"] == decision, run["stop_reason"]
        assert calls == ["implementer", "reviewer"]
        return
    assert run["status"] == "failed", run["stop_reason"]
    writer = run["node_states"]["root/develop"]["last_run_id"]
    prefix = f"workspace/evidence-{writer}/"
    required = {prefix + "check.log", prefix + "parity.tsv"}
    directory = _store.run_dir(state, run["run_id"]) / "artifacts"
    assert (directory / prefix / "parity.tsv").read_bytes() == b"a\tb\n0\t\n"
    manifest = json.loads((directory / f"workspace/evidence-{writer}.json").read_bytes())
    assert manifest["parity.tsv"]["provenance"]["required_read"] is True
    markdown = (directory / run["node_states"]["root/develop"]["workspace_artifact"]["uri"]).read_bytes()
    assert b"a\tb\n0\n" in markdown and b"a\tb\n0\t\n" not in markdown
    node = run["node_states"]["root/review"]
    assert node["failure_kind"] == "incomplete_evidence_delivery"
    missing = node["failure_diagnostic"]["missing_resources"]
    assert {row["uri"] for row in missing} == required
    assert all(row["covered_bytes"] == 0 for row in missing)
    assert engine.is_retry_target_eligible(state, run, "root/review")
    accepted = engine.retry_failed_run(state, run["run_id"])
    assert accepted["status"] == "completed", accepted["stop_reason"]
    assert calls == ["implementer", "reviewer", "reviewer"]
    review = next(leaf for leaf in accepted["leaves"] if leaf["role"] == "reviewer")
    receipt = _agent_receipts.verify_agent_leaf(state, accepted, review)
    assert all(uri.encode() in receipt.task for uri in required)


def test_round_hygiene_backfills_missing_oversized_objects_without_weakening_materialization(repo):
    files = {f"test_valid_{i:02}.py": b"def test_step(): assert done\n" for i in range(64)}
    head = commit(repo, **files, **{"test_large.py": b"#" * (hygiene.MAX_FILE_BYTES + 1)})
    large = git(repo, "rev-parse", f"{head}:test_large.py").decode().strip()
    oid = git(repo, "rev-parse", f"{head}:test_valid_00.py").decode().strip()
    missing = "0" * len(oid)
    changes = [hygiene.Change("test_00.py", missing, oid), hygiene.Change("test_01.py", large, oid)]
    changes.extend(hygiene.Change(name, None, oid) for name in files)
    summary = hygiene.Summary()
    ws_capture._read_tests(repo, (None, None), changes, summary)
    report = summary.report()
    assert report["status"] == "partial" and report["new_defs"] == report["analyzed_paths"] == 64
    assert report["skip_counts"] == {"file-too-large": 1, "blob-unavailable": 1}
    ok, _, reason = ws_objects._blob_sizes(repo, [oid, missing], (None, None))
    assert not ok and missing in reason


def test_round_inline_rust_does_not_move_production_lines_to_test_budget(repo):
    base = git(repo, "rev-parse", "HEAD").decode().strip()
    head = commit(repo, **{"lib.rs": b"#[cfg(test)]\nmod tests {}\n", "api.rs": b"// #[test]\n",
                          "tests.rs": b"#[test]\nfn check() {}\n", "test_ok.py": b"def test_ok(): assert True\n"})
    metrics = slice_metrics.change_metrics(
        lambda args: (True, git(repo, *args), ""), start=base, baseline=base, head=head,
        read_tests=lambda changes, summary: ws_capture._read_tests(repo, (None, None), changes, summary),
    )
    row = metrics["round"]
    assert row["prod_changed"] == 3
    hints = row["test_hygiene"]
    assert hints["status"] == "partial" and hints["analyzed_paths"] == 1
    assert hints["omitted_examples"] == {"non-python-test-files": ["lib.rs", "tests.rs"]}


def test_rust_probes_accept_bom_and_invalid_bytes_without_relaxing_python_decoding(repo):
    base = git(repo, "rev-parse", "HEAD").decode().strip()
    shared = b"#[test]\n#\xff\n"
    head = commit(repo, **{"bom.rs": b"\xef\xbb\xbf#[cfg(test)]\nmod checks {}\n",
                           "other.rs": shared, "test_shared.py": shared})
    metrics = slice_metrics.change_metrics(
        lambda args: (True, git(repo, *args), ""), start=base, baseline=base, head=head,
        read_tests=lambda changes, summary: ws_capture._read_tests(repo, (None, None), changes, summary),
    )
    index = build_compaction_index(repo, base, head)
    for hints in (metrics["round"]["test_hygiene"], index["test_hygiene"]):
        assert hints["status"] == "error" and hints["analyzed_paths"] == 0
        assert hints["omitted_examples"] == {"non-python-test-files": ["bom.rs", "other.rs"],
                                             "invalid-source": ["test_shared.py"]}
