"""Regression tests for autopilot, storage, evidence, and issue-writeback reliability fixes."""

from __future__ import annotations

import errno
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from ergora.evidence import agent_sources, handoff
from ergora.improvement import document_corrections
from ergora.operations import backups
from ergora.storage import assets


def test_backups_and_handoff_open_with_o_binary_flag_when_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Raw binary os.open calls in backups.py and handoff.py must pass O_BINARY when present."""
    synthetic_binary_flag = 0x8000
    seen_flags: list[int] = []
    real_open = os.open

    def spy_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        seen_flags.append(flags)
        return real_open(path, flags & ~synthetic_binary_flag, *args, **kwargs)

    sample = tmp_path / "payload.bin"
    sample.write_bytes(b"PK\x03\x04\x1a\r\nDATA")

    monkeypatch.setattr(os, "O_BINARY", synthetic_binary_flag, raising=False)
    monkeypatch.setattr(os, "open", spy_open)

    with backups._open_regular(sample, "payload.bin") as (stream, _):
        assert stream.read() == b"PK\x03\x04\x1a\r\nDATA"
    assert seen_flags and (seen_flags[-1] & synthetic_binary_flag) == synthetic_binary_flag

    seen_flags.clear()
    with pytest.raises(ValueError, match="Invalid handoff packet"):
        handoff.verify(sample)
    assert seen_flags and (seen_flags[-1] & synthetic_binary_flag) == synthetic_binary_flag


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX exclusive publication semantics")
def test_exclusive_writes_fsync_after_unlinking_temp_leaving_st_nlink_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POSIX exclusive publishes use single-link renameat2 on Linux and fsync-after-unlink on portable fallback."""
    # 1a. Linux native renameat2(RENAME_NOREPLACE) path: zero hard-link window, st_nlink==1.
    if sys.platform == "linux":
        dir_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            assets.write_exclusive_bytes_at(dir_fd, "native.json", b'{"n":1}\n')
        finally:
            os.close(dir_fd)
        native_path = tmp_path / "native.json"
        assert native_path.stat().st_nlink == 1
        assert native_path.read_bytes() == b'{"n":1}\n'
        with pytest.raises(FileExistsError):
            dir_fd2 = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
            try:
                assets.write_exclusive_bytes_at(dir_fd2, "native.json", b'{"n":2}\n')
            finally:
                os.close(dir_fd2)

    # 1b. Portable POSIX fallback (renameat2 unavailable): link -> fsync_dir -> unlink -> fsync_dir.
    events: list[str] = []
    real_link, real_unlink, real_fsync = os.link, os.unlink, os.fsync
    dir_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        def tracked_link(*args: Any, **kwargs: Any) -> None:
            events.append("link")
            real_link(*args, **kwargs)

        def tracked_unlink(*args: Any, **kwargs: Any) -> None:
            events.append("unlink")
            real_unlink(*args, **kwargs)

        def tracked_fsync(fd: int) -> None:
            if fd == dir_fd:
                events.append("fsync_dir")
            real_fsync(fd)

        with monkeypatch.context() as mp:
            mp.setattr(assets, "_linux_renameat2_noreplace", lambda *a, **kw: False)
            mp.setattr(os, "link", tracked_link)
            mp.setattr(os, "unlink", tracked_unlink)
            mp.setattr(os, "fsync", tracked_fsync)
            assets.write_exclusive_bytes_at(dir_fd, "sealed.json", b'{"a":1}\n')
    finally:
        os.close(dir_fd)

    assert events == ["link", "fsync_dir", "unlink", "fsync_dir"]
    sealed = tmp_path / "sealed.json"
    assert sealed.stat().st_nlink == 1
    assert sealed.read_bytes() == b'{"a":1}\n'

    # 2. write_atomic_bytes(..., exclusive=True) portable fallback order.
    atomic_events: list[str] = []
    real_fsync_dir = assets.fsync_directory

    def tracked_link2(*args: Any, **kwargs: Any) -> None:
        atomic_events.append("link")
        real_link(*args, **kwargs)

    def tracked_unlink2(*args: Any, **kwargs: Any) -> None:
        atomic_events.append("unlink")
        real_unlink(*args, **kwargs)

    def tracked_fsync_dir(directory: Path, **kwargs: Any) -> None:
        if directory == tmp_path:
            atomic_events.append("fsync_dir")
        real_fsync_dir(directory, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(assets, "_linux_renameat2_noreplace", lambda *a, **kw: False)
        mp.setattr(os, "link", tracked_link2)
        mp.setattr(os, "unlink", tracked_unlink2)
        mp.setattr(assets, "fsync_directory", tracked_fsync_dir)
        assets.write_atomic_bytes(tmp_path / "atomic.json", b'{"b":2}\n', exclusive=True)

    assert atomic_events == ["link", "fsync_dir", "unlink", "fsync_dir"]
    assert (tmp_path / "atomic.json").stat().st_nlink == 1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 0o111 execute-only ancestor semantics")
def test_sync_directory_chains_tolerate_execute_only_ancestors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """0o111 (search-only) ancestor directories must not break sync_directory_chain or _sync_directory."""
    ancestor = tmp_path / "restricted-root"
    child = ancestor / "state" / "runs"
    child.mkdir(parents=True)

    # Test real filesystem 0o111 behavior if running as non-root (root bypasses DAC read bits).
    ancestor.chmod(0o111)
    try:
        agent_sources.sync_directory_chain(child)
        document_corrections._sync_directory(child)
    finally:
        ancestor.chmod(0o700)

    # Also test deterministic EACCES on ancestor: MUST continue upward to sync ancestor.parent!
    real_open = os.open
    real_fsync = os.fsync
    opened_paths: list[Path] = []
    parent_fds: set[int] = set()

    def deny_ancestor_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        p = Path(path)
        opened_paths.append(p)
        if p == ancestor:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        fd = real_open(path, flags, *args, **kwargs)
        if p == tmp_path:
            parent_fds.add(fd)
        return fd

    with monkeypatch.context() as mp:
        mp.setattr(os, "open", deny_ancestor_open)
        agent_sources.sync_directory_chain(child)
        assert tmp_path in opened_paths, "sync_directory_chain must continue past inaccessible ancestor"
        opened_paths.clear()
        document_corrections._sync_directory(child)
        assert tmp_path in opened_paths, "_sync_directory must continue past inaccessible ancestor"

    # Real fsync failure on an opened ancestor descriptor MUST propagate (never silently swallowed).
    def fail_fsync_on_parent(fd: int) -> None:
        if fd in parent_fds:
            raise OSError(errno.EROFS, "Read-only filesystem")
        real_fsync(fd)

    parent_fds.clear()
    with monkeypatch.context() as mp:
        mp.setattr(os, "open", deny_ancestor_open)
        mp.setattr(os, "fsync", fail_fsync_on_parent)
        with pytest.raises(OSError):
            document_corrections._sync_directory(child)

    # Opening the target directory itself MUST still fail closed on EACCES.
    def deny_target_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if Path(path) == child:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(os, "open", deny_target_open)
        with pytest.raises(PermissionError):
            agent_sources.sync_directory_chain(child)
        with pytest.raises(PermissionError):
            document_corrections._sync_directory(child)


def _init_test_git_repo(repo: Path) -> str:
    import subprocess

    repo.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True, env=env)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True, env=env)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()


def _commit_test_change(repo: Path, filename: str, text: str, message: str = "update") -> str:
    import subprocess

    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }
    (repo / filename).write_text(text, encoding="utf-8", newline="\n")
    subprocess.run(["git", "add", filename], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(["git", "commit", "-m", message], cwd=repo, check=True, capture_output=True, env=env)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()


@pytest.mark.skipif(sys.platform == "win32", reason="Workspace loop sealed artifacts require POSIX")
def test_acceptance_command_pass_fail_dirty_mutation_and_detached_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Host acceptance_command enforces clean-tree guard, fails closed on mutation, and supports detached-worktree."""
    import subprocess

    from ergora.autopilot import engine
    from ergora.configuration import projects
    from ergora.storage.state import State

    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    _init_test_git_repo(repo)
    projects.create(state, "acc-proj", repo)

    # Validation: acceptance_command requires workspace_dir.
    with pytest.raises(ValueError, match="acceptance_command requires workspace_dir"):
        engine.start_run(
            state,
            raw_config={
                "project": "acc-proj",
                "workflow": "dev-loop",
                "goal": "Reject acceptance_command without workspace_dir",
                "acceptance_command": {"argv": [sys.executable, "-c", "print('ok')"]},
            },
            options=engine.StartOptions(auto_advance=False),
        )

    commit_counter = [1]

    def runner_ok(req: dict[str, Any]) -> dict[str, Any]:
        if req["leaf"]["role"] == "implementer":
            commit_counter[0] += 1
            _commit_test_change(repo, "app.py", f"VALUE = {commit_counter[0]}\n", f"impl change {commit_counter[0]}")
            return {"status": "succeeded", "result": {"summary": "implemented"}}
        return {"status": "succeeded", "result": {"summary": "approved", "verdict": "approve"}}

    # 1. Clean passing command -> auto_accept succeeds, sealed acceptance receipt recorded.
    passed_run = engine.start_run(
        state,
        raw_config={
            "project": "acc-proj",
            "workflow": "dev-loop",
            "workspace_dir": str(repo),
            "goal": "Run passing acceptance command",
            "auto_accept": True,
            "acceptance_command": {"argv": [sys.executable, "-c", "import app; assert app.VALUE == 2; print('PASS')"]},
        },
        options=engine.StartOptions(leaf_runner=runner_ok),
    )
    assert passed_run["status"] == "completed"
    dev_receipt = passed_run["node_states"]["root/develop"]["workspace_receipt"]
    assert dev_receipt["acceptance_check"]["passed"] is True
    assert dev_receipt["acceptance_check"]["exit_code"] == 0
    assert dev_receipt["acceptance_check"]["mutated_workspace"] is False

    # 2. Nonzero exit -> gates auto_accept even if reviewer approves.
    failed_cmd_run = engine.start_run(
        state,
        raw_config={
            "project": "acc-proj",
            "workflow": "dev-loop",
            "workspace_dir": str(repo),
            "goal": "Fail acceptance command",
            "auto_accept": True,
            "acceptance_command": {"argv": [sys.executable, "-c", "import sys; print('boom'); sys.exit(3)"]},
        },
        options=engine.StartOptions(leaf_runner=runner_ok),
    )
    assert failed_cmd_run["status"] == "awaiting_acceptance"
    assert failed_cmd_run["acceptance_report"]["acceptance_command"]["passed"] is False
    assert failed_cmd_run["node_states"]["root/develop"]["workspace_receipt"]["acceptance_check"]["exit_code"] == 3

    # 3. Command mutating workspace in 'workspace' mode -> fail closed (Landlock denies write, or mutation check catches).
    from ergora.runtime import landlock

    class _NoLandlock:
        supported = False

    monkeypatch.setenv("OPENAI_API_KEY", "sk-driver-secret-must-not-leak")
    # 3a. Verify sanitized environment strips driver credentials & expose_output defaults to False.
    env_check_run = engine.start_run(
        state,
        raw_config={
            "project": "acc-proj",
            "workflow": "dev-loop",
            "workspace_dir": str(repo),
            "goal": "Verify sanitized acceptance env and default output redaction",
            "auto_accept": True,
            "acceptance_command": {
                "argv": [
                    sys.executable,
                    "-c",
                    "import os; assert 'OPENAI_API_KEY' not in os.environ; "
                    "open(os.path.join(os.environ['TMPDIR'], 'ok.txt'), 'w').write('scratch'); "
                    "print('SEC' + 'RET_OUT')",
                ],
            },
        },
        options=engine.StartOptions(leaf_runner=runner_ok),
    )
    assert env_check_run["status"] == "completed"
    acc_env = env_check_run["node_states"]["root/develop"]["workspace_receipt"]["acceptance_check"]
    assert acc_env["isolation"] == "detached-worktree"
    assert acc_env["expose_output"] is False
    assert acc_env["passed"] is True
    # Output MUST NOT leak into the reviewer-visible Markdown artifact when expose_output=False.
    art_uri = env_check_run["node_states"]["root/develop"]["workspace_artifact"]["uri"]
    art_text = (state.root / "autopilot" / "runs" / env_check_run["run_id"] / "artifacts" / art_uri).read_text(encoding="utf-8")
    assert "SECRET_OUT" not in art_text
    assert "## Host Acceptance Command Stdout" not in art_text

    # 3b. With Landlock disabled (simulating non-Linux hosts), checkout mutation fails closed in BOTH modes.
    with monkeypatch.context() as mp:
        mp.setattr(landlock, "probe_landlock", lambda: _NoLandlock())
        mutating_run = engine.start_run(
            state,
            raw_config={
                "project": "acc-proj",
                "workflow": "dev-loop",
                "workspace_dir": str(repo),
                "goal": "Detect workspace mutation during acceptance_command",
                "auto_accept": True,
                "acceptance_command": {
                    "argv": [sys.executable, "-c", "open('leaked_by_test.txt', 'w').write('dirty')"],
                    "isolation": "workspace",
                },
            },
            options=engine.StartOptions(leaf_runner=runner_ok),
        )
        assert mutating_run["status"] == "awaiting_acceptance"
        acc_mut = mutating_run["node_states"]["root/develop"]["workspace_receipt"]["acceptance_check"]
        assert acc_mut["exit_code"] == 0
        assert acc_mut["mutated_workspace"] is True
        assert acc_mut["passed"] is False
        (repo / "leaked_by_test.txt").unlink()

        # Detached-worktree mutation MUST ALSO fail closed before worktree removal!
        wt_mut_run = engine.start_run(
            state,
            raw_config={
                "project": "acc-proj",
                "workflow": "dev-loop",
                "workspace_dir": str(repo),
                "goal": "Detect detached worktree mutation before removal",
                "auto_accept": True,
                "acceptance_command": {
                    "argv": [sys.executable, "-c", "open('wt_dirty.txt', 'w').write('mutated')"],
                    "isolation": "detached-worktree",
                },
            },
            options=engine.StartOptions(leaf_runner=runner_ok),
        )
        assert wt_mut_run["status"] == "awaiting_acceptance"
        acc_wt_mut = wt_mut_run["node_states"]["root/develop"]["workspace_receipt"]["acceptance_check"]
        assert acc_wt_mut["mutated_workspace"] is True
        assert acc_wt_mut["passed"] is False
        assert not (repo / "wt_dirty.txt").exists()

    # 4. Dirty workspace before acceptance_command -> not executed, auto_accept blocked.
    def runner_dirty(req: dict[str, Any]) -> dict[str, Any]:
        if req["leaf"]["role"] == "implementer":
            (repo / "uncommitted.txt").write_text("dirty\n", encoding="utf-8")
            return {"status": "succeeded", "result": {"summary": "left dirty"}}
        return {"status": "succeeded", "result": {"summary": "approved", "verdict": "approve"}}

    dirty_run = engine.start_run(
        state,
        raw_config={
            "project": "acc-proj",
            "workflow": "dev-loop",
            "workspace_dir": str(repo),
            "goal": "Skip acceptance command on dirty workspace",
            "auto_accept": True,
            "acceptance_command": {"argv": [sys.executable, "-c", "print('should not run')"]},
        },
        options=engine.StartOptions(leaf_runner=runner_dirty),
    )
    assert dirty_run["status"] == "awaiting_acceptance"
    acc_dirty = dirty_run["node_states"]["root/develop"]["workspace_receipt"]["acceptance_check"]
    assert acc_dirty["executed"] is False
    assert acc_dirty["reason"] == "dirty_workspace"
    assert acc_dirty["passed"] is False
    (repo / "uncommitted.txt").unlink()

    # 5. detached-worktree isolation: command writes to isolated TMPDIR scratch without dirtying checkout or main repo.
    wt_run = engine.start_run(
        state,
        raw_config={
            "project": "acc-proj",
            "workflow": "dev-loop",
            "workspace_dir": str(repo),
            "goal": "Run acceptance command inside detached worktree",
            "auto_accept": True,
            "acceptance_command": {
                "argv": [
                    sys.executable,
                    "-c",
                    "import os; open(os.path.join(os.environ['TMPDIR'], 'wt_scratch.txt'), 'w').write('ok'); print('WT_OK')",
                ],
                "isolation": "detached-worktree",
                "expose_output": True,
            },
        },
        options=engine.StartOptions(leaf_runner=runner_ok),
    )
    assert wt_run["status"] == "completed"
    acc_wt = wt_run["node_states"]["root/develop"]["workspace_receipt"]["acceptance_check"]
    assert acc_wt["isolation"] == "detached-worktree"
    assert acc_wt["passed"] is True
    assert acc_wt["mutated_workspace"] is False
    assert not (repo / "wt_scratch.txt").exists()
    wt_list = subprocess.check_output(["git", "worktree", "list", "--porcelain"], cwd=repo, text=True)
    assert wt_list.count("worktree ") == 1


def test_decide_extend_recovers_budget_exhausted_and_max_rounds(tmp_path: Path) -> None:
    """Explicit operator 'decide extend' rescues both wall-exhausted and max_rounds-exhausted runs."""
    from ergora.autopilot import engine
    from ergora.configuration import projects
    from ergora.interfaces import cli
    from ergora.storage.state import State

    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    _init_test_git_repo(repo)
    projects.create(state, "ext-proj", repo)

    # 1. Recover mid-round budget_exhausted via decide extend --wall-seconds.
    now_t = [100.0]
    calls: dict[str, int] = {}

    def runner_wall(req: dict[str, Any]) -> dict[str, Any]:
        path = req["leaf"]["path"]
        calls[path] = calls.get(path, 0) + 1
        if calls[path] == 1 and path == "root/architecture":
            now_t[0] += 15.0  # Exhaust wall_seconds=10 after first leaf
        return {"status": "succeeded", "result": {"summary": f"ok {path}", "verdict": "approve"}}

    paused = engine.start_run(
        state,
        raw_config={
            "project": "ext-proj",
            "workflow": "engineering-review",
            "goal": "Extend wall budget after exhaustion",
            "auto_accept": True,
            "budget": {"wall_seconds": 10, "max_concurrency": 1, "max_rounds": 1},
        },
        options=engine.StartOptions(leaf_runner=runner_wall, clock=lambda: now_t[0], heartbeat_interval_seconds=0),
    )
    assert paused["status"] == "awaiting_decision"
    assert paused["pending_decision"]["kind"] == "budget_exhausted"
    assert "extend" in paused["pending_decision"]["options"]
    decision_id = paused["pending_decision"]["decision_id"]

    # Reject non-increasing wall_seconds.
    with pytest.raises(ValueError, match="must exceed current budget"):
        engine.decide_run(
            state,
            paused["run_id"],
            "extend",
            engine.DecisionOptions(
                expected_decision_id=decision_id, wall_seconds=10, leaf_runner=runner_wall, clock=lambda: now_t[0],
            ),
        )

    # Extend wall_seconds past elapsed (15s) -> completes without re-running completed leaf!
    resumed = engine.decide_run(
        state,
        paused["run_id"],
        "extend",
        engine.DecisionOptions(
            expected_decision_id=decision_id,
            wall_seconds=120,
            note="grant extra wall time",
            leaf_runner=runner_wall,
            clock=lambda: now_t[0],
            heartbeat_interval_seconds=0,
        ),
    )
    assert resumed["status"] == "completed"
    assert resumed["config"]["budget"]["wall_seconds"] == 120
    assert calls["root/architecture"] == 1  # Already-completed leaf preserved!

    # 2. Recover final_acceptance at max_rounds=1 via decide extend --max-rounds (including CLI parser).
    round_calls = [0]

    def runner_reject_once(req: dict[str, Any]) -> dict[str, Any]:
        round_calls[0] += 1
        verdict = "request-changes" if req["round"] == 1 else "approve"
        return {"status": "succeeded", "result": {"summary": f"r{req['round']}", "verdict": verdict}}

    at_max = engine.start_run(
        state,
        raw_config={
            "project": "ext-proj",
            "workflow": "engineering-review",
            "goal": "Extend max_rounds at final acceptance",
            "auto_accept": True,
            "budget": {"wall_seconds": 300, "max_concurrency": 4, "max_rounds": 1},
        },
        options=engine.StartOptions(leaf_runner=runner_reject_once, heartbeat_interval_seconds=0),
    )
    assert at_max["status"] == "awaiting_acceptance"
    assert "extend" in at_max["pending_decision"]["options"]

    # Commit extend via CLI with --no-advance, then advance with leaf_runner.
    rc = cli.main([
        "--home", str(state.root), "workflow", "autopilot", "decide",
        at_max["run_id"], "extend",
        "--decision-id", at_max["pending_decision"]["decision_id"],
        "--max-rounds", "2",
        "--note", "re-run with expanded round budget",
        "--no-advance",
    ])
    assert rc == 0
    extended = engine.inspect_run(state, at_max["run_id"])
    assert extended["status"] == "running"
    assert extended["round"] == 2
    assert extended["config"]["budget"]["max_rounds"] == 2
    done = engine.advance_run(state, at_max["run_id"], leaf_runner=runner_reject_once)
    assert done["status"] == "completed" and done["round"] == 2


def test_retry_failed_run_recovers_cancelled_sibling_and_pre_dispatch_failure(tmp_path: Path) -> None:
    """retry_failed_run must not deadlock on cancelled siblings or pre-dispatch failures."""
    import json

    from ergora.autopilot import _store, engine
    from ergora.configuration import projects
    from ergora.storage.state import State

    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    _init_test_git_repo(repo)
    projects.create(state, "retry-proj", repo)

    # Create a run where one leaf failed with a native record, a sibling was cancelled pre-launch
    # (no native row), and another sibling failed pre-dispatch (attempts=0, last_run_id=None).
    attempt_num = [0]

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        attempt_num[0] += 1
        if req["leaf"]["path"] == "root/architecture" and attempt_num[0] <= 4:
            return {"status": "failed", "error": "boom"}
        return {"status": "succeeded", "result": {"summary": "ok", "verdict": "approve"}}

    failed = engine.start_run(
        state,
        raw_config={
            "project": "retry-proj",
            "workflow": "engineering-review",
            "goal": "Verify cancelled sibling and pre-dispatch retry",
            "auto_accept": True,
            "budget": {"max_concurrency": 4, "max_rounds": 1},
        },
        options=engine.StartOptions(leaf_runner=runner, heartbeat_interval_seconds=0),
    )
    assert failed["status"] == "failed"

    # Seed native failed record for root/architecture, mark root/correctness cancelled (pre-launch),
    # and mark root/code-quality pre-dispatch failed (attempts=0, last_run_id=None).
    run_dir, doc = _store.load_run_state(state, failed["run_id"])
    arch_node = doc["node_states"]["root/architecture"]
    with state.connect() as db:
        db.execute(
            "INSERT OR REPLACE INTO agent_runs VALUES (?, ?, ?)",
            (
                arch_node["last_run_id"],
                "retry-proj",
                json.dumps({
                    "kind": "composition-agent-run",
                    "project": "retry-proj",
                    "id": arch_node["last_run_id"],
                    "input_digest": arch_node["last_input_digest"],
                    "status": "failed",
                }),
            ),
        )
    corr_node = doc["node_states"]["root/correctness"]
    corr_node["status"] = "cancelled"
    corr_node["output_sha256"] = None
    corr_node["verdict"] = None
    corr_node["summary"] = "stopped before leaf dispatch"

    # 1. Wiping attempts/last_run_id on a previously dispatched leaf MUST BE REJECTED (events prove dispatch occurred).
    cq_node = doc["node_states"]["root/code-quality"]
    orig_cq = dict(cq_node)
    cq_node["status"] = "failed"
    cq_node["attempts"] = 0
    cq_node["last_run_id"] = None
    cq_node["last_input_digest"] = None
    cq_node["last_input_dir"] = None
    cq_node["output_sha256"] = None
    cq_node["verdict"] = None
    cq_node["summary"] = "tampered pre-dispatch"
    with _store.state_lock(run_dir):
        _store.save_run_state(run_dir, doc)
    with pytest.raises(ValueError, match="missing original attempt binding"):
        engine.retry_failed_run(state, failed["run_id"], leaf_runner=runner)

    # Restore root/code-quality to completed and verify retry succeeds with failed + pre-launch cancelled sibling!
    doc["node_states"]["root/code-quality"] = orig_cq
    with _store.state_lock(run_dir):
        _store.save_run_state(run_dir, doc)

    resumed = engine.retry_failed_run(state, failed["run_id"], leaf_runner=runner)
    assert resumed["status"] == "completed"

    # 2. Genuine round-2 pre-dispatch failure (lifetime attempts > 0!) IS retryable via durable current-round events.
    from ergora.autopilot import _events

    round2_doc = engine.start_run(
        state,
        raw_config={
            "project": "retry-proj",
            "workflow": "engineering-review",
            "goal": "Verify round-2 pre-dispatch retry despite lifetime attempts > 0",
            "auto_accept": True,
            "budget": {"max_concurrency": 4, "max_rounds": 2},
        },
        options=engine.StartOptions(
            leaf_runner=lambda req: {
                "status": "succeeded",
                "result": {"summary": "r1", "verdict": "request-changes" if req["round"] == 1 else "approve"},
            },
            auto_advance=False,
        ),
    )
    # Drive round 1, then inject a genuine round-2 pre-dispatch leaf_failed event (no round-2 leaf_dispatched).
    r2_dir, r2 = _store.load_run_state(state, round2_doc["run_id"])
    r2["round"] = 2
    r2["status"] = "failed"
    r2["stop_reason"] = "Leaf root/architecture failed: pre-dispatch lock busy"
    for p, node in r2["node_states"].items():
        node["attempts"] = 1
        node["status"] = "failed" if p == "root/architecture" else "pending"
        node["last_run_id"] = None
        node["last_input_digest"] = None
        node["output_sha256"] = None
    _events.append_event(
        r2_dir,
        "leaf_failed",
        {"node": "root/architecture", "short_node": "architecture", "round": 2, "status": "failed", "error": "lock busy"},
    )
    with _store.state_lock(r2_dir):
        _store.save_run_state(r2_dir, r2)
    retried_r2 = engine.retry_failed_run(
        state,
        round2_doc["run_id"],
        leaf_runner=lambda req: {"status": "succeeded", "result": {"summary": "ok", "verdict": "approve"}},
    )
    assert retried_r2["status"] == "completed" and retried_r2["round"] == 2


@pytest.mark.skipif(sys.platform == "win32", reason="Workspace git lock test requires POSIX")
def test_no_git_subprocess_while_holding_state_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neither workspace dispatch reservation nor retry_failed_run may run git subprocesses under .state.lock."""
    from contextlib import contextmanager

    from ergora.autopilot import _store, _workspace, engine
    from ergora.configuration import projects
    from ergora.storage.state import State

    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    _init_test_git_repo(repo)
    projects.create(state, "lock-proj", repo)

    lock_depth = [0]
    real_state_lock = _store.state_lock
    real_run_git = _workspace._run_git
    git_calls_under_lock: list[list[str]] = []

    @contextmanager
    def tracked_state_lock(run_dir: Path):
        with real_state_lock(run_dir):
            lock_depth[0] += 1
            try:
                yield
            finally:
                lock_depth[0] -= 1

    def tracked_run_git(workspace: Path, args: list[str], *a: Any, **kw: Any):
        if lock_depth[0] > 0:
            git_calls_under_lock.append(list(args))
        return real_run_git(workspace, args, *a, **kw)

    monkeypatch.setattr(_store, "state_lock", tracked_state_lock)
    monkeypatch.setattr(_workspace, "_run_git", tracked_run_git)

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        if req["leaf"]["role"] == "implementer":
            _commit_test_change(repo, "app.py", "VALUE = 3\n", "impl")
            return {"status": "succeeded", "result": {"summary": "done"}}
        return {"status": "succeeded", "result": {"summary": "ok", "verdict": "approve"}}

    completed = engine.start_run(
        state,
        raw_config={
            "project": "lock-proj",
            "workflow": "dev-loop",
            "workspace_dir": str(repo),
            "goal": "Verify zero git subprocesses under .state.lock",
            "auto_accept": True,
        },
        options=engine.StartOptions(leaf_runner=runner),
    )
    assert completed["status"] == "completed"
    assert git_calls_under_lock == [], f"Unexpected git subprocesses held .state.lock: {git_calls_under_lock}"


def test_observer_input_single_sources_workspace_mcp_and_enforces_capture_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """observer_input must delegate workspace-task-mcp to runs.verify_task_mcp_receipt and enforce capture caps."""
    from ergora.autopilot import _workspace, observer_input

    called: list[tuple[str, str]] = []

    def fake_verify(state: Any, project: str, attempt: str, **kwargs: Any) -> dict[str, Any]:
        called.append((project, attempt))
        return {"scope_sha256": "a" * 64}

    monkeypatch.setattr(observer_input.runs, "verify_task_mcp_receipt", fake_verify)
    observed = {
        "run": {"project": "demo", "scope_grant_sha256": None},
        "input": {
            "digest": "b" * 64,
            "request": {"attachment_inventory": {"files": {}}},
            "leaf_envelope": {"parent_run_id": "p1", "dispatch_round": 1},
        },
    }
    observer_input._resources(
        object(), observed, {"path": "root/develop"}, "run123456789", "workspace-task-mcp", receipt={},
    )
    assert called == [("demo", "run123456789")]

    called.clear()
    observer_input._verify_workspace_mcp(
        object(), observed["run"], observed["input"], {"path": "root/develop"}, "run123456789", {},
    )
    assert called == [("demo", "run123456789")]

    # Observer-side boundary check rejects oversized (>256 KiB) workspace capture sidecars.
    if sys.platform != "win32":
        run_dir = tmp_path / "run-cap"
        ws_dir = run_dir / "artifacts" / "workspace"
        ws_dir.mkdir(parents=True)
        run_id = "e" * 32
        sidecar = ws_dir / f"ws-{run_id}.receipt.json"
        sidecar.write_bytes(b"{" + b" " * (_workspace._MAX_RECEIPT_SIDECAR_BYTES + 16) + b"}")
        sidecar.chmod(0o400)
        with pytest.raises(ValueError, match="exceeds byte limit"):
            _workspace.load_verified_round_capture(
                run_dir, instance="root/develop", agent_run_id=run_id, expected_round=1,
            )


@pytest.mark.skipif(sys.platform == "win32", reason="Workspace loop sealed artifacts require POSIX")
def test_acceptance_command_frozen_admission_tampering_and_corrupt_capture_block_manual_approve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Frozen admission enforces acceptance_command; corrupt captures block manual approve; final scan runs unlocked."""
    from contextlib import contextmanager

    from ergora.autopilot import _store, engine
    from ergora.autopilot import handoff as autopilot_handoff
    from ergora.configuration import projects
    from ergora.storage.state import State

    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    _init_test_git_repo(repo)
    projects.create(state, "adm-proj", repo)

    counter = [0]

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        if req["leaf"]["role"] == "implementer":
            counter[0] += 1
            _commit_test_change(repo, "app.py", f"VALUE = {10 + counter[0]}\n", f"c{counter[0]}")
            return {"status": "succeeded", "result": {"summary": "implemented"}}
        return {"status": "succeeded", "result": {"summary": "approved", "verdict": "approve"}}

    # 1. Verify final acceptance workspace capture scan happens OUTSIDE .state.lock (STOP contention guard).
    lock_depth = [0]
    verify_depths: list[int] = []
    real_lock = _store.state_lock
    real_verify_ws = _store.verify_completed_workspace_leaf

    @contextmanager
    def tracked_lock(run_dir: Path):
        with real_lock(run_dir):
            lock_depth[0] += 1
            try:
                yield
            finally:
                lock_depth[0] -= 1

    def tracked_verify_ws(*a: Any, **kw: Any):
        verify_depths.append(lock_depth[0])
        return real_verify_ws(*a, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(_store, "state_lock", tracked_lock)
        mp.setattr(_store, "verify_completed_workspace_leaf", tracked_verify_ws)
        ok_run = engine.start_run(
            state,
            raw_config={
                "project": "adm-proj",
                "workflow": "dev-loop",
                "workspace_dir": str(repo),
                "goal": "Verify unlocked pre-verification of workspace captures",
                "auto_accept": True,
                "acceptance_command": {"argv": [sys.executable, "-c", "print('ok')"]},
            },
            options=engine.StartOptions(leaf_runner=runner),
        )
    assert ok_run["status"] == "completed"
    assert verify_depths and all(d == 0 for d in verify_depths), f"Expected unlocked verify, saw depths {verify_depths}"

    # 2. Tampering with config.acceptance_command (removing or replacing) fails closed at dispatch AND report.
    paused = engine.start_run(
        state,
        raw_config={
            "project": "adm-proj",
            "workflow": "dev-loop",
            "workspace_dir": str(repo),
            "goal": "Tamper test",
            "auto_accept": True,
            "acceptance_command": {"argv": [sys.executable, "-c", "print('admitted')"]},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    run_dir, doc = _store.load_run_state(state, paused["run_id"])
    doc["config"]["acceptance_command"] = None
    with _store.state_lock(run_dir):
        _store.save_run_state(run_dir, doc)
    with pytest.raises(ValueError, match="differs from frozen admission"):
        _store.load_admitted_acceptance_command(run_dir, doc)

    # 3. Genuine nonzero exit is manually overridable, whereas corrupt/missing capture blocks manual approve!
    nonzero_run = engine.start_run(
        state,
        raw_config={
            "project": "adm-proj",
            "workflow": "dev-loop",
            "workspace_dir": str(repo),
            "goal": "Check nonzero vs corrupt capture approval rules",
            "auto_accept": True,
            "acceptance_command": {"argv": [sys.executable, "-c", "import sys; sys.exit(2)"]},
        },
        options=engine.StartOptions(leaf_runner=runner),
    )
    assert nonzero_run["status"] == "awaiting_acceptance"
    assert "approve" in nonzero_run["pending_decision"]["options"]

    # Corrupt the sealed workspace receipt sidecar on disk -> manual approve MUST fail closed!
    nz_dir, nz_doc = _store.load_run_state(state, nonzero_run["run_id"])
    dev_id = nz_doc["node_states"]["root/develop"]["last_run_id"]
    sidecar = nz_dir / "artifacts" / "workspace" / f"ws-{dev_id}.receipt.json"
    sidecar.chmod(0o600)
    sidecar.write_text("{corrupt", encoding="utf-8")
    sidecar.chmod(0o400)
    with pytest.raises(ValueError, match="evidence could not be verified"):
        engine.decide_run(
            state,
            nonzero_run["run_id"],
            "approve",
            engine.DecisionOptions(
                expected_decision_id=nonzero_run["pending_decision"]["decision_id"],
                leaf_runner=runner,
            ),
        )

    # 4. Handoff eligibility independently enforces acceptance_command result for auto_accept!
    ok_dir, ok_doc = _store.load_run_state(state, ok_run["run_id"])
    ok_doc["acceptance_report"]["acceptance_command"]["passed"] = False
    with pytest.raises(ValueError, match="lacks verified final acceptance"):
        autopilot_handoff._verify_run_acceptance(ok_dir, ok_doc, ok_run["run_id"])


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX workspace isolation and process groups")
def test_acceptance_command_wall_timeout_seals_capture_ignored_files_and_pgid_cleanup(
    tmp_path: Path,
) -> None:
    """Wall timeout during acceptance_command seals sidecar cleanly; ignored files in workspace mode fail; pgid cleaned."""
    import time

    from ergora.autopilot import _workspace

    repo = tmp_path / "repo"
    head = _init_test_git_repo(repo)
    (repo / ".gitignore").write_text("*.ignored\n", encoding="utf-8")
    head = _commit_test_change(repo, ".gitignore", "*.ignored\n", "ignore pattern")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    ws_id = _workspace.workspace_identity(repo)

    # 1. Pre-existing ignored build product fails closed in 'workspace' mode.
    (repo / "stale.ignored").write_text("stale artifact\n", encoding="utf-8")
    receipt_ig, _ = _workspace.capture_round_evidence(
        run_dir,
        repo,
        _workspace.CaptureRequest(
            instance="root/develop",
            agent_run_id="a" * 32,
            round_num=1,
            baseline_head=head,
            round_start_head=head,
            evidence_drop_dir=None,
            expected_identity=ws_id,
            acceptance_command={
                "argv": [sys.executable, "-c", "print('should not run')"],
                "isolation": "workspace",
                "timeout_seconds": 30,
                "expose_output": False,
            },
        ),
    )
    assert receipt_ig["acceptance_check"]["passed"] is False
    assert receipt_ig["acceptance_check"]["reason"] == "ignored_files_in_workspace"
    (repo / "stale.ignored").unlink()

    # 2. Wall timeout during acceptance_command seals sidecar cleanly (reason='wall_timeout', no CaptureTimeoutError).
    receipt_wt, _ = _workspace.capture_round_evidence(
        run_dir,
        repo,
        _workspace.CaptureRequest(
            instance="root/develop",
            agent_run_id="b" * 32,
            round_num=1,
            baseline_head=head,
            round_start_head=head,
            evidence_drop_dir=None,
            expected_identity=ws_id,
            deadline=time.monotonic() + 0.4,
            acceptance_command={
                "argv": [sys.executable, "-c", "import time; time.sleep(30)"],
                "isolation": "detached-worktree",
                "timeout_seconds": 30,
                "expose_output": False,
            },
        ),
    )
    assert receipt_wt["acceptance_check"]["timed_out"] is True
    assert receipt_wt["acceptance_check"]["passed"] is False
    assert receipt_wt["acceptance_check"]["reason"] == "wall_timeout"
    assert (run_dir / "artifacts" / "workspace" / f"ws-{'b' * 32}.receipt.json").exists()

    # 3. Spawning a detached descendant child still gets killed by process-group cleanup after leader exits 0.
    pid_file = tmp_path / "child.pid"
    child_code = (
        "import os, subprocess, sys; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        "open(os.path.join(os.environ['TMPDIR'], 'child.pid'), 'w').write(str(p.pid)); "
        "print(p.pid)"
    )
    receipt_pg, _ = _workspace.capture_round_evidence(
        run_dir,
        repo,
        _workspace.CaptureRequest(
            instance="root/develop",
            agent_run_id="c" * 32,
            round_num=1,
            baseline_head=head,
            round_start_head=head,
            evidence_drop_dir=None,
            expected_identity=ws_id,
            acceptance_command={
                "argv": [sys.executable, "-c", child_code],
                "isolation": "detached-worktree",
                "timeout_seconds": 15,
                "expose_output": True,
            },
        ),
    )
    assert receipt_pg["acceptance_check"]["passed"] is True
    art_path = run_dir / "artifacts" / receipt_pg["artifact_uri"]
    art_body = art_path.read_text(encoding="utf-8")
    lines = _workspace.render_workspace_receipt_lines(receipt_pg)
    assert any("Host Acceptance Command: passed=True" in line for line in lines)
    assert pid_file.exists() is False  # Child pid was written inside isolated TMPDIR scratch and cleaned up.
    assert "## Host Acceptance Command Stdout" in art_body
    # Confirm the lingering 60s child process was terminated before capture returned.
    child_pid = int(art_body.split("## Host Acceptance Command Stdout\n```text\n", 1)[1].split("\n", 1)[0].strip())
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


def test_decide_extend_scope_guards_dispatch_budget_and_cli_retry_hint(tmp_path: Path) -> None:
    """decide extend enforces checkpoint options, max caps, dispatch-time headers, and CLI retry hint."""
    from ergora.autopilot import _agent_receipts, _checkpoints, engine, profiles
    from ergora.configuration import projects
    from ergora.interfaces import autopilot_cli
    from ergora.storage.state import State

    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    _init_test_git_repo(repo)
    projects.create(state, "guard-proj", repo)

    # 1. At final_acceptance with round=1 < max_rounds=3, extend is NOT offered and MUST be rejected.
    paused = engine.start_run(
        state,
        raw_config={
            "project": "guard-proj",
            "workflow": "engineering-review",
            "goal": "Reject extend before max_rounds",
            "auto_accept": False,
            "budget": {"wall_seconds": 300, "max_concurrency": 4, "max_rounds": 3},
        },
        options=engine.StartOptions(
            leaf_runner=lambda req: {"status": "succeeded", "result": {"summary": "ok", "verdict": "approve"}},
            heartbeat_interval_seconds=0,
        ),
    )
    assert paused["status"] == "awaiting_acceptance"
    assert "extend" not in paused["pending_decision"]["options"]
    with pytest.raises(ValueError, match="not offered"):
        engine.decide_run(
            state,
            paused["run_id"],
            "extend",
            engine.DecisionOptions(
                expected_decision_id=paused["pending_decision"]["decision_id"],
                max_rounds=4,
                note="premature extend",
            ),
        )

    # 2. At MAX_ROUNDS / MAX_WALL_SECONDS, _can_extend_budget returns False (option suppressed).
    at_cap = {
        "config": {"budget": {"wall_seconds": profiles.MAX_WALL_SECONDS, "max_rounds": profiles.MAX_ROUNDS}, "loop": {}},
        "execution_elapsed_seconds": 10.0,
        "admission": {},
    }
    assert _checkpoints._can_extend_budget(at_cap, kind="budget_exhausted") is False
    assert _checkpoints._can_extend_budget(at_cap, kind="final_acceptance") is False

    # 3. Dispatch-time budget snapshot preserves round-1 task_header '1/1' even after max_rounds becomes 2!
    leaf = paused["leaves"][0]
    node = paused["node_states"][leaf["path"]]
    assert node["dispatch_budget"]["max_rounds"] == 3
    paused["config"]["budget"]["max_rounds"] = 5
    hdr = "\n".join(_agent_receipts.task_header(paused, leaf, 1))
    assert "(round 1/3)" in hdr

    # 4. CLI retry hint recognizes cancelled and pre-dispatch failed leaves.
    assert autopilot_cli._node_has_retry_hint_attempt(
        {"round": 1, "project": "guard-proj"},
        {"status": "failed", "last_run_id": None, "last_input_digest": None, "output_sha256": None},
        state,
    ) is True
    assert autopilot_cli._node_has_retry_hint_attempt(
        {"round": 1, "project": "guard-proj"},
        {"status": "cancelled", "last_run_id": "nonexistent1234", "last_input_digest": "a" * 64, "output_sha256": None},
        state,
    ) is True


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX workspace lock and capture boundary test")
def test_gated_workspace_run_skips_workspace_lock_and_observer_capture_size_precheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gated workspace run must not contend on workspace_lock; capture size cap runs before block verify."""
    from ergora.autopilot import _workspace, engine
    from ergora.configuration import projects
    from ergora.storage.artifacts import LocalReadOnlyArtifactStore
    from ergora.storage.state import State

    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    _init_test_git_repo(repo)
    projects.create(state, "gate-proj", repo)

    # 1. Hold workspace_lock from another active writer; gated run with before checkpoint must pause cleanly!
    with _workspace.workspace_lock(repo):
        gated = engine.start_run(
            state,
            raw_config={
                "project": "gate-proj",
                "workflow": "dev-loop",
                "workspace_dir": str(repo),
                "goal": "Wait at human checkpoint without touching workspace_lock",
                "checkpoints": {"develop": {"mode": "human", "when": "before"}},
            },
            options=engine.StartOptions(
                leaf_runner=lambda req: {"status": "succeeded", "result": {"summary": "ok", "verdict": "approve"}},
            ),
        )
    assert gated["status"] == "awaiting_decision"
    assert gated["pending_decision"]["kind"] == "node_checkpoint"

    # 2. load_verified_round_capture rejects >8 MiB BEFORE calling LocalReadOnlyArtifactStore.verify!
    run_dir = tmp_path / "cap-limit"
    ws_dir = run_dir / "artifacts" / "workspace"
    ws_dir.mkdir(parents=True)
    run_id = "f" * 32
    locator = f"ws-{run_id}.md"
    (ws_dir / locator).write_bytes(b"small\n")
    (ws_dir / locator).chmod(0o400)
    real_handle = LocalReadOnlyArtifactStore().register(
        ws_dir,
        locator,
        block_table_dir=run_dir / "artifacts" / "blocks",
        media_type="text/markdown; charset=utf-8",
        format_hint="markdown",
        provenance={"instance": "root/develop", "run_id": run_id, "round": 1},
        sealed_readonly=True,
    )
    oversized = _workspace.MAX_WORKSPACE_ARTIFACT_BYTES + 1024
    handle = {**real_handle, "size_bytes": oversized}
    digest = handle["sha256"]
    receipt = {
        "round": 1,
        "instance": "root/develop",
        "agent_run_id": run_id,
        "workspace_dir": str(repo),
        "round_start_head": None,
        "git_status_ok": True,
        "artifact_uri": f"workspace/{locator}",
        "artifact_sha256": digest,
        "artifact_size": oversized,
    }
    artifact = {
        "instance": "root/develop",
        "run_id": run_id,
        "round": 1,
        "uri": f"workspace/{locator}",
        "sha256": digest,
        "size": oversized,
        "handle": handle,
    }
    import json

    sidecar = ws_dir / f"ws-{run_id}.receipt.json"
    sidecar.write_text(json.dumps({"schema_version": 1, "receipt": receipt, "artifact": artifact}), encoding="utf-8")
    sidecar.chmod(0o400)

    monkeypatch.setattr(
        LocalReadOnlyArtifactStore,
        "verify",
        lambda *a, **kw: pytest.fail("verify() must not run on >8 MiB workspace capture"),
    )
    with pytest.raises(ValueError, match="exceeds maximum byte limit"):
        _workspace.load_verified_round_capture(
            run_dir, instance="root/develop", agent_run_id=run_id, expected_round=1,
        )


def test_observer_retry_costs_replay_grammar_and_unknown_cancelled_metering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Observer replay supports pre-dispatch and budget_extended boundaries and propagates unknown cancelled metering."""
    from ergora.autopilot import _agent_receipts, observer_input
    from ergora.storage.state import State

    state = State(tmp_path / "home")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    leaf = {"path": "root/review", "role": "reviewer", "readonly_safe": True}
    run = {
        "run_id": "run1234",
        "project": "obs-proj",
        "preview_sha256": "p" * 64,
        "config": {"budget": {"wall_seconds": 300, "max_rounds": 1}},
        "node_states": {"root/review": {"attempts": 2}},
    }

    # 1. Pre-dispatch leaf_failed + failed_leaves_retried -> dispatched + completed.
    events_pre = [
        {"event": "leaf_failed", "details": {"round": 1, "node": "root/review", "status": "failed", "error": "lock"}},
        {"event": "failed_leaves_retried", "details": {"round": 1, "retried_leaves": ["root/review"]}},
        {"event": "leaf_dispatched", "details": {"round": 1, "node": "root/review", "agent_run_id": "a1", "input_digest": "d1"}},
        {"event": "leaf_completed", "details": {"round": 1, "node": "root/review", "agent_run_id": "a1"}},
    ]
    run_one = {**run, "node_states": {"root/review": {"attempts": 1}}}
    costs, metered = observer_input._retry_costs(state, run_dir, run_one, [leaf], events_pre)
    assert costs == {} and metered is True

    # 2. Dispatched cancelled attempt reopened by budget_extended with missing metering -> metered=False (NOT 0!).
    events_ext = [
        {"event": "leaf_dispatched", "details": {"round": 1, "node": "root/review", "agent_run_id": "c1", "input_digest": "d1"}},
        {"event": "leaf_failed", "details": {"round": 1, "node": "root/review", "agent_run_id": "c1", "status": "cancelled", "elapsed_seconds": 1.2}},
        {"event": "budget_extended", "details": {"round": 1, "previous_budget": {"wall_seconds": 10}, "updated_budget": {"wall_seconds": 60}}},
        {"event": "leaf_dispatched", "details": {"round": 1, "node": "root/review", "agent_run_id": "c2", "input_digest": "d2"}},
        {"event": "leaf_completed", "details": {"round": 1, "node": "root/review", "agent_run_id": "c2"}},
    ]
    fake_observed = {
        "run": {"id": "c1", "project": "obs-proj", "role": "reviewer", "status": "cancelled", "input_digest": "d1"},
        "input": {"available": True, "digest": "d1", "request": {"instance": "root/review", "preview_sha256": "p" * 64}},
    }
    with monkeypatch.context() as mp:
        mp.setattr(observer_input.agent_sources, "find_run", lambda *a, **kw: fake_observed["run"])
        mp.setattr(observer_input.runs, "inspect_run", lambda *a, **kw: fake_observed)
        mp.setattr(_agent_receipts, "read_bound_leaf_task", lambda *a, **kw: (1, b"task"))
        mp.setattr(observer_input, "_attempt_tokens", lambda *a, **kw: None)
        costs_ext, metered_ext = observer_input._retry_costs(state, run_dir, run, [leaf], events_ext)
    assert costs_ext == {"c1": None}
    assert metered_ext is False

    # 3. Missing-row cancelled attempt MUST be rejected if global run_id_exists is True!
    with monkeypatch.context() as mp:
        mp.setattr(observer_input.agent_sources, "find_run", lambda *a, **kw: None)
        mp.setattr(observer_input.agent_sources, "run_id_exists", lambda *a, **kw: True)
        with pytest.raises(ValueError, match="lacks a readable native run record"):
            observer_input._retry_costs(state, run_dir, run, [leaf], events_ext)
