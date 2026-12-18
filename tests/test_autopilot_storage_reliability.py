"""Regression tests for autopilot, storage, evidence, and issue-writeback reliability fixes."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import zlib
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from fixtures import autopilot_support as persistence
from fixtures.autopilot_support import CLEAN_REVIEW
from fixtures.git_support import commit_files, init_git_repo

from ergora.agents import run_inspection
from ergora.agents.attempts import run_delivery
from ergora.autopilot.attempts import _completion
from ergora.autopilot.coordination import _scheduler, engine
from ergora.autopilot.inputs import _grants
from ergora.autopilot.settlement import _pauses, _preverify
from ergora.autopilot.state import _events, _store
from ergora.autopilot.workspace.execution import cleanup as ws_cleanup
from ergora.autopilot.workspace.execution import helper as ws_helper
from ergora.autopilot.workspace.execution import recovery as ws_recovery
from ergora.autopilot.workspace.execution import sandbox as ws_sandbox
from ergora.autopilot.workspace.execution import supervision as ws_supervision
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.git import objects as ws_objects
from ergora.autopilot.workspace.git import repository as ws_repository
from ergora.autopilot.workspace.receipts import acceptance as ws_acceptance
from ergora.autopilot.workspace.receipts import capture as ws_capture
from ergora.autopilot.workspace.receipts import evidence as ws_evidence
from ergora.autopilot.workspace.receipts import report as ws_report
from ergora.autopilot.workspace.receipts import seal as ws_seal
from ergora.configuration import projects
from ergora.evidence import agent_sources, handoff
from ergora.improvement import document_corrections
from ergora.operations import backups
from ergora.runtime import landlock
from ergora.storage import assets
from ergora.storage.git import isolated_git_context, offline_git_command
from ergora.storage.state import State

pytestmark = pytest.mark.usefixtures("supported_headless_preflight")


def test_backups_and_handoff_open_with_o_binary_flag_when_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Raw binary opens in backups.py and handoff.py pass O_BINARY and preserve \\x1a/\\r\\n on all platforms."""
    sample = tmp_path / "payload.bin"
    payload = b"PK\x03\x04\x1a\r\nDATA"
    sample.write_bytes(payload)

    if sys.platform == "win32":
        import msvcrt

        seen_win_flags: list[int] = []
        real_open_osfhandle = msvcrt.open_osfhandle

        def spy_open_osfhandle(handle: int, flags: int) -> int:
            seen_win_flags.append(flags)
            return real_open_osfhandle(handle, flags)

        monkeypatch.setattr(msvcrt, "open_osfhandle", spy_open_osfhandle)
        with backups._open_regular(sample, "payload.bin") as (stream, _):
            assert stream.read() == payload
        assert seen_win_flags and (seen_win_flags[-1] & os.O_BINARY) == os.O_BINARY

        seen_win_flags.clear()
        with pytest.raises(ValueError, match="Invalid handoff packet"):
            handoff.verify(sample)
        assert seen_win_flags and (seen_win_flags[-1] & os.O_BINARY) == os.O_BINARY
        return

    synthetic_binary_flag = 0x8000
    seen_flags: list[int] = []
    real_open = os.open

    def spy_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        seen_flags.append(flags)
        return real_open(path, flags & ~synthetic_binary_flag, *args, **kwargs)

    monkeypatch.setattr(os, "O_BINARY", synthetic_binary_flag, raising=False)
    monkeypatch.setattr(os, "open", spy_open)

    with backups._open_regular(sample, "payload.bin") as (stream, _):
        assert stream.read() == payload
    assert seen_flags and (seen_flags[-1] & synthetic_binary_flag) == synthetic_binary_flag

    seen_flags.clear()
    with pytest.raises(ValueError, match="Invalid handoff packet"):
        handoff.verify(sample)
    assert seen_flags and (seen_flags[-1] & synthetic_binary_flag) == synthetic_binary_flag


def _check_linux_exclusive_publish(tmp_path: Path) -> None:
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


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX exclusive publication semantics")
def test_exclusive_writes_fsync_after_unlinking_temp_leaving_st_nlink_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POSIX exclusive publishes use single-link renameat2 on Linux and fsync-after-unlink on portable fallback."""
    _check_linux_exclusive_publish(tmp_path)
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
            mp.setattr(assets, "_darwin_renameatx_noreplace", lambda *a, **kw: False)
            mp.setattr(os, "link", tracked_link)
            mp.setattr(os, "unlink", tracked_unlink)
            mp.setattr(os, "fsync", tracked_fsync)
            assets.write_exclusive_bytes_at(dir_fd, "sealed.json", b'{"a":1}\n')
    finally:
        os.close(dir_fd)

    assert "link" in events and "unlink" in events
    link_i = events.index("link")
    unlink_i = events.index("unlink")
    assert "fsync_dir" in events[link_i + 1 : unlink_i]
    assert "fsync_dir" in events[unlink_i + 1 :]
    sealed = tmp_path / "sealed.json"
    assert sealed.stat().st_nlink == 1
    assert sealed.read_bytes() == b'{"a":1}\n'

    _check_atomic_publish_order(tmp_path, monkeypatch)
    assert {path.name for path in tmp_path.iterdir()} == {"sealed.json", "atomic.json"} | (
        {"native.json"} if sys.platform == "linux" else set()
    )


def _check_atomic_publish_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # write_atomic_bytes(..., exclusive=True) portable fallback order (publishes via pinned dir_fd).
    real_link, real_unlink, real_fsync = os.link, os.unlink, os.fsync
    atomic_events: list[str] = []
    real_open = os.open
    tracked_dir_fds: set[int] = set()

    def tracked_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        fd = real_open(path, flags, *args, **kwargs)
        if Path(path) == tmp_path:
            tracked_dir_fds.add(fd)
        return fd

    def tracked_link2(*args: Any, **kwargs: Any) -> None:
        atomic_events.append("link")
        real_link(*args, **kwargs)

    def tracked_unlink2(*args: Any, **kwargs: Any) -> None:
        atomic_events.append("unlink")
        real_unlink(*args, **kwargs)

    def tracked_fsync2(fd: int) -> None:
        if fd in tracked_dir_fds:
            atomic_events.append("fsync_dir")
        real_fsync(fd)

    with monkeypatch.context() as mp:
        mp.setattr(assets, "_linux_renameat2_noreplace", lambda *a, **kw: False)
        mp.setattr(assets, "_darwin_renameatx_noreplace", lambda *a, **kw: False)
        mp.setattr(os, "open", tracked_open)
        mp.setattr(os, "link", tracked_link2)
        mp.setattr(os, "unlink", tracked_unlink2)
        mp.setattr(os, "fsync", tracked_fsync2)
        assets.write_atomic_bytes(tmp_path / "atomic.json", b'{"b":2}\n', exclusive=True)

    assert "link" in atomic_events and "unlink" in atomic_events
    link_idx = atomic_events.index("link")
    unlink_idx = atomic_events.index("unlink")
    assert "fsync_dir" in atomic_events[link_idx + 1 : unlink_idx]
    assert "fsync_dir" in atomic_events[unlink_idx + 1 :]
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


init_app = partial(init_git_repo, files={"app.py": "VALUE = 1\n"}, message="initial", branch="main")


@dataclass
class _Development:
    state: State
    repo: Path
    value: int = 1

    def runner(self, req: dict[str, Any]) -> dict[str, Any]:
        if req["leaf"]["role"] == "implementer":
            self.value += 1
            commit_files(self.repo, f"impl change {self.value}", {"app.py": f"VALUE = {self.value}\n"})
            return {"status": "succeeded", "result": {"summary": "implemented"}}
        return {"status": "succeeded", "result": {"summary": "approved", "verdict": "approve"}}

    def start(self, script: str, *, runner=None, **settings: Any) -> dict[str, Any]:
        return engine.start_run(
            self.state,
            raw_config={
                "project": "acc-proj",
                "workflow": "dev-loop",
                "workspace_dir": str(self.repo),
                "goal": "Check the committed change",
                "auto_accept": True,
                "acceptance_command": {"argv": [sys.executable, "-c", script], **settings},
            },
            options=engine.StartOptions(leaf_runner=runner or self.runner),
        )


@pytest.fixture
def development(tmp_path: Path) -> _Development:
    state, repo = State(tmp_path / "home"), tmp_path / "repo"
    init_app(repo)
    projects.create(state, "acc-proj", repo)
    return _Development(state, repo)


@pytest.fixture
def sandboxed(development: _Development, monkeypatch: pytest.MonkeyPatch) -> _Development:
    persistence.use_host_acceptance_abi(monkeypatch)
    return development


def _acceptance_check(run: dict) -> dict:
    return run["node_states"]["root/develop"]["workspace_receipt"]["acceptance_check"]


def _writable_checkout_launch(argv, launch, *, ack_fd=None, **_extra):
    """Allow writes only to the isolated checkout so the post-run verifier gets a real mutation."""
    checkout, scratch = launch.exec_cwd, launch.scratch_dir
    checkout.chmod(0o700)
    abi = landlock.probe_landlock().abi_version or 1
    policy = landlock.build_acceptance_policy(
        scratch,
        extra_readonly_paths=tuple(landlock.executable_readonly_roots(argv[0])),
        min_abi=4 if abi >= 4 else 1,
        restrict_tcp_network=abi >= 4,
    )
    writable = replace(policy, writable_paths=(*policy.writable_paths, checkout.resolve()))
    path = scratch / ".landlock-policy.json"
    path.write_text(json.dumps(writable.to_dict()), encoding="utf-8")
    wrapped = landlock.wrap_command(
        argv, writable, policy_file=path, chdir=checkout, isolated_python=True,
        start_gate_stdin=True, seccomp_profile="acceptance", subreaper=True, ack_fd=ack_fd,
    )
    return wrapped, landlock.acceptance_controls(abi, writable.min_abi, len(writable.writable_paths)), None


@pytest.mark.skipif(sys.platform != "linux", reason="Sandboxed host acceptance_command requires Linux Landlock")
class TestAcceptanceCommand:
    def test_requires_workspace(self, development: _Development) -> None:
        with pytest.raises(ValueError, match="acceptance_command requires workspace_dir"):
            engine.start_run(
                development.state,
                raw_config={
                    "project": "acc-proj", "workflow": "dev-loop", "goal": "Reject missing workspace",
                    "acceptance_command": {"argv": [sys.executable, "-c", "print('ok')"]},
                },
                options=engine.StartOptions(auto_advance=False),
            )

    @pytest.mark.parametrize("abi", [None, 1, 3], ids=["unsupported", "abi-1", "below-minimum"])
    def test_unavailable_sandbox_blocks_launch(self, development, monkeypatch, abi):
        probe = replace(landlock.probe_landlock(), supported=abi is not None, abi_version=abi)
        monkeypatch.setattr(landlock, "probe_landlock", lambda: probe)
        with pytest.raises(ValueError, match="sandbox_unavailable"):
            development.start("open('must_never_run.txt', 'w').write('x')", isolation="workspace")
        assert not (development.repo / "must_never_run.txt").exists()

    @pytest.mark.parametrize(("script", "exit_code", "status", "passed"), [
        ("import app; assert app.VALUE == 2; print('PASS')", 0, "completed", True),
        ("import sys; print('boom'); sys.exit(3)", 3, "awaiting_acceptance", False),
    ])
    def test_exit_status_gates_auto_accept(self, sandboxed, script, exit_code, status, passed):
        run = sandboxed.start(script)
        check = _acceptance_check(run)
        assert run["status"] == status
        assert run["acceptance_report"]["acceptance_command"]["passed"] is passed
        assert check["passed"] is passed
        assert check["exit_code"] == exit_code
        assert check["sandboxed"] is True
        assert check["mutated_workspace"] is False

    def test_detached_environment_and_default_output_redaction(self, sandboxed, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-driver-secret-must-not-leak")
        monkeypatch.setenv("LD_LIBRARY_PATH", str(sandboxed.repo / "untrusted-loader"))
        run = sandboxed.start(
            "import os; assert 'OPENAI_API_KEY' not in os.environ; "
            "assert 'LD_LIBRARY_PATH' not in os.environ; "
            "assert not os.path.exists('.git'); "
            "open(os.path.join(os.environ['TMPDIR'], 'ok.txt'), 'w').write('scratch'); "
            "print('SEC' + 'RET_OUT')"
        )
        assert run["status"] == "completed"
        check = _acceptance_check(run)
        assert check["isolation"] == "detached-worktree"
        assert check["expose_output"] is False
        assert check["passed"] is True
        uri = run["node_states"]["root/develop"]["workspace_artifact"]["uri"]
        run_dir = sandboxed.state.root / "autopilot" / "runs" / run["run_id"]
        text = (run_dir / "artifacts" / uri).read_text(encoding="utf-8")
        assert "SECRET_OUT" not in text
        assert "## Acceptance Command Stdout" not in text

    @pytest.mark.parametrize("writable", [False, True], ids=["sandbox-denial", "post-run-check"])
    def test_checkout_mutation_blocks_approval(self, sandboxed, monkeypatch, writable):
        if writable:
            monkeypatch.setattr(ws_sandbox, "probe_acceptance_host_sandbox", lambda *_a, **_kw: (True, None))
            monkeypatch.setattr(ws_sandbox, "_acceptance_launch_argv", _writable_checkout_launch)
        run = sandboxed.start("open('leaked_by_test.txt', 'w').write('dirty')", isolation="workspace")
        assert run["status"] == "awaiting_acceptance"
        check = _acceptance_check(run)
        assert check["passed"] is False
        if writable:
            assert check["exit_code"] == 0
            assert check["mutated_workspace"] is True
        else:
            assert check["exit_code"] != 0
        assert not (sandboxed.repo / "leaked_by_test.txt").exists()

    def test_dirty_workspace_prevents_execution(self, sandboxed):
        def leave_dirty(req):
            if req["leaf"]["role"] == "implementer":
                (sandboxed.repo / "uncommitted.txt").write_text("dirty\n", encoding="utf-8")
                return {"status": "succeeded", "result": {"summary": "left dirty"}}
            return sandboxed.runner(req)

        run = sandboxed.start("print('should not run')", runner=leave_dirty)
        assert run["status"] == "awaiting_acceptance"
        check = _acceptance_check(run)
        assert check["executed"] is False
        assert check["reason"] == "dirty_workspace"
        assert check["passed"] is False

    def test_detached_scratch_is_cleaned_up(self, sandboxed):
        run = sandboxed.start(
            "import os; open(os.path.join(os.environ['TMPDIR'], 'wt_scratch.txt'), 'w').write('ok'); print('WT_OK')",
            isolation="detached-worktree", expose_output=True,
        )
        assert run["status"] == "completed"
        check = _acceptance_check(run)
        assert check["isolation"] == "detached-worktree"
        assert check["passed"] is True
        assert check["mutated_workspace"] is False
        assert not (sandboxed.repo / "wt_scratch.txt").exists()
        worktrees = subprocess.check_output(["git", "worktree", "list", "--porcelain"], cwd=sandboxed.repo, text=True)
        assert worktrees.count("worktree ") == 1


def test_decide_extend_recovers_budget_exhausted_and_max_rounds(tmp_path: Path) -> None:
    """Explicit operator 'decide extend' rescues both wall-exhausted and max_rounds-exhausted runs."""
    from ergora.autopilot.coordination import engine
    from ergora.configuration import projects
    from ergora.interfaces import cli
    from ergora.storage.state import State

    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    init_app(repo)
    projects.create(state, "ext-proj", repo)

    # 1. Recover mid-round budget_exhausted via decide extend --wall-seconds.
    now_t = [100.0]
    calls: dict[str, int] = {}

    def runner_wall(req: dict[str, Any]) -> dict[str, Any]:
        path = req["leaf"]["path"]
        calls[path] = calls.get(path, 0) + 1
        if calls[path] == 1 and path == "root/architecture":
            now_t[0] += 15.0  # Exhaust wall_seconds=10 after first leaf
        return {"status": "succeeded", "result": {"summary": f"ok {path}", "verdict": "approve", "artifacts": CLEAN_REVIEW}}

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
        return {"status": "succeeded", "result": {"summary": f"r{req['round']}", "verdict": verdict, "artifacts": CLEAN_REVIEW if verdict == "approve" else {}}}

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

    from ergora.autopilot.coordination import engine
    from ergora.configuration import projects
    from ergora.storage.state import State

    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    init_app(repo)
    projects.create(state, "retry-proj", repo)

    # Create a run where one leaf failed with a native record, a sibling was cancelled pre-launch
    # (no native row), and another sibling failed pre-dispatch (attempts=0, last_run_id=None).
    attempt_num = [0]

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        attempt_num[0] += 1
        if req["leaf"]["path"] == "root/architecture" and attempt_num[0] <= 4:
            return {"status": "failed", "error": "boom"}
        return {"status": "succeeded", "result": {"summary": "ok", "verdict": "approve", "artifacts": CLEAN_REVIEW}}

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
    with pytest.raises(ValueError, match="missing original attempt binding|already records a completion"):
        engine.retry_failed_run(state, failed["run_id"], leaf_runner=runner)

    # Restore root/code-quality to completed: tampered corr_node (status=cancelled without durable leaf_failed) MUST FAIL!
    doc["node_states"]["root/code-quality"] = orig_cq
    with _store.state_lock(run_dir):
        _store.save_run_state(run_dir, doc)
    with pytest.raises(ValueError, match="does not match the latest durable failure|already records a completion"):
        engine.retry_failed_run(state, failed["run_id"], leaf_runner=runner)

    # Appending leaf_failed after an already-recorded leaf_completed for the same dispatch MUST fail (conflict)!
    from ergora.autopilot.state import _events

    original_events = persistence.events(run_dir)
    _events.append_event(
        run_dir,
        "leaf_failed",
        {
            "node": "root/correctness",
            "short_node": "correctness",
            "round": 1,
            "agent_run_id": corr_node["last_run_id"],
            "status": "cancelled",
            "error": "stopped before leaf dispatch",
            "elapsed_seconds": 0.0,
        },
    )
    with pytest.raises(ValueError, match="conflicting terminal events"):
        engine.retry_failed_run(state, failed["run_id"], leaf_runner=runner)

    # Now rewrite the event log to a genuine cancelled-sibling history (no leaf_completed for root/correctness) -> retry succeeds!
    for row in original_events:
        if row.get("event") == "leaf_completed" and (row.get("details") or {}).get("node") == "root/correctness":
            row["event"] = "leaf_failed"
            row["details"] = {
                "node": "root/correctness",
                "short_node": "correctness",
                "round": 1,
                "agent_run_id": corr_node["last_run_id"],
                "status": "cancelled",
                "error": "stopped before leaf dispatch",
                "elapsed_seconds": 0.0,
            }
    persistence.replace_events(run_dir, original_events)
    resumed = engine.retry_failed_run(state, failed["run_id"], leaf_runner=runner)
    assert resumed["status"] == "completed"

    # 2. Genuine round-2 pre-dispatch failure (lifetime attempts > 0!) IS retryable via durable current-round events.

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
        leaf_runner=lambda req: {"status": "succeeded", "result": {"summary": "ok", "verdict": "approve", "artifacts": CLEAN_REVIEW}},
    )
    assert retried_r2["status"] == "completed" and retried_r2["round"] == 2


@pytest.mark.skipif(sys.platform == "win32", reason="Workspace git lock test requires POSIX")
def test_no_git_subprocess_while_holding_state_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neither workspace dispatch reservation nor retry_failed_run may run git subprocesses under the coordinator lock."""
    from contextlib import contextmanager

    from ergora.autopilot.coordination import engine
    from ergora.configuration import projects
    from ergora.storage.state import State

    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    init_app(repo)
    projects.create(state, "lock-proj", repo)

    lock_depth = [0]
    real_state_lock = _store.state_lock
    real_run_git = ws_identity._run_git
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
    monkeypatch.setattr(ws_identity, "_run_git", tracked_run_git)

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        if req["leaf"]["role"] == "implementer":
            commit_files(repo, "impl", {"app.py": "VALUE = 3\n"})
            return {"status": "succeeded", "result": {"summary": "done"}}
        return {"status": "succeeded", "result": {"summary": "ok", "verdict": "approve"}}

    completed = engine.start_run(
        state,
        raw_config={
            "project": "lock-proj",
            "workflow": "dev-loop",
            "workspace_dir": str(repo),
            "goal": "Verify zero git subprocesses under the coordinator lock",
            "auto_accept": True,
        },
        options=engine.StartOptions(leaf_runner=runner),
    )
    assert completed["status"] == "completed"
    assert git_calls_under_lock == [], f"Unexpected git subprocesses held the coordinator lock: {git_calls_under_lock}"


def test_observer_input_single_sources_workspace_mcp_and_enforces_capture_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """observer_input must delegate workspace-task-mcp to runs.verify_task_mcp_receipt and enforce capture caps."""
    from ergora.autopilot.coordination import observer_input

    called: list[tuple[str, str]] = []

    def fake_verify(state: Any, project: str, attempt: str, **kwargs: Any) -> dict[str, Any]:
        called.append((project, attempt))
        return {"scope_sha256": "a" * 64}

    monkeypatch.setattr(run_delivery, "verify_task_mcp_receipt", fake_verify)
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

    # Observer-side boundary check rejects oversized (>256 KiB) workspace capture sidecars.
    if sys.platform != "win32":
        run_dir = tmp_path / "run-cap"
        ws_dir = run_dir / "artifacts" / "workspace"
        ws_dir.mkdir(parents=True)
        run_id = "e" * 32
        sidecar = ws_dir / f"ws-{run_id}.receipt.json"
        sidecar.write_bytes(b"{" + b" " * (ws_report._MAX_RECEIPT_SIDECAR_BYTES + 16) + b"}")
        sidecar.chmod(0o400)
        with pytest.raises(ValueError, match="exceeds byte limit"):
            ws_seal.load_verified_round_capture(
                run_dir, instance="root/develop", agent_run_id=run_id, expected_round=1,
            )


def _corrupt_develop_receipt(run_dir: Path, doc: dict) -> None:
    attempt = doc["node_states"]["root/develop"]["last_run_id"]
    sidecar = run_dir / "artifacts" / "workspace" / f"ws-{attempt}.receipt.json"
    sidecar.chmod(0o600)
    sidecar.write_text("{corrupt", encoding="utf-8")
    sidecar.chmod(0o400)


@pytest.mark.skipif(sys.platform != "linux", reason="Sandboxed host acceptance_command requires Linux Landlock")
def test_acceptance_command_frozen_admission_tampering_and_corrupt_capture_block_manual_approve(
    sandboxed: _Development, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Frozen admission enforces acceptance_command; corrupt captures block manual approve; final scan runs unlocked."""
    from contextlib import contextmanager

    state = sandboxed.state
    sandboxed.value = 10

    # 1. Verify final acceptance workspace capture scan happens OUTSIDE the coordinator lock (STOP contention guard).
    lock_depth = [0]
    verify_depths: list[int] = []
    real_lock = _store.state_lock
    real_verify_ws = _completion.verify_completed_workspace_leaf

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
        mp.setattr(_completion, "verify_completed_workspace_leaf", tracked_verify_ws)
        ok_run = sandboxed.start("print('ok')")
    assert ok_run["status"] == "completed"
    assert verify_depths and all(d == 0 for d in verify_depths), f"Expected unlocked verify, saw depths {verify_depths}"

    # 2. Tampering with config.acceptance_command (removing or replacing) fails closed at dispatch AND report.
    paused = engine.start_run(
        state,
        raw_config={
            "project": "acc-proj",
            "workflow": "dev-loop",
            "workspace_dir": str(sandboxed.repo),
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
        _completion.load_admitted_acceptance_command(run_dir, doc)

    # 3. Genuine nonzero exit is manually overridable, whereas corrupt/missing capture blocks manual approve!
    nonzero_run = sandboxed.start("import sys; sys.exit(2)")
    assert nonzero_run["status"] == "awaiting_acceptance"
    assert "approve" in nonzero_run["pending_decision"]["options"]

    # Corrupt the sealed workspace receipt sidecar on disk -> manual approve MUST fail closed!
    nz_dir, nz_doc = _store.load_run_state(state, nonzero_run["run_id"])
    _corrupt_develop_receipt(nz_dir, nz_doc)
    with pytest.raises(ValueError, match="evidence could not be verified"):
        engine.decide_run(
            state,
            nonzero_run["run_id"],
            "approve",
            engine.DecisionOptions(
                expected_decision_id=nonzero_run["pending_decision"]["decision_id"],
                leaf_runner=sandboxed.runner,
            ),
        )

    # 4. Handoff eligibility independently enforces acceptance_command result for auto_accept!
    ok_dir, ok_doc = _store.load_run_state(state, ok_run["run_id"])
    ok_doc["acceptance_report"]["acceptance_command"]["passed"] = False
    with pytest.raises(ValueError, match="verdict disagrees with sealed producer captures|lacks verified final acceptance"):
        _completion.verify_completed_acceptance_command(ok_dir, ok_doc)


@pytest.mark.skipif(sys.platform != "linux", reason="Sandboxed host acceptance_command requires Linux Landlock")
def test_acceptance_command_wall_timeout_seals_capture_ignored_files_and_pgid_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wall timeout during acceptance_command seals sidecar cleanly; ignored files in workspace mode fail; pgid cleaned."""
    import time


    persistence.use_host_acceptance_abi(monkeypatch)
    repo = tmp_path / "repo"
    head = init_app(repo)
    (repo / ".gitignore").write_text("*.ignored\n", encoding="utf-8")
    head = commit_files(repo, "ignore pattern", {".gitignore": "*.ignored\n"})
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    ws_id = ws_identity.workspace_identity(repo)

    # 1. Pre-existing ignored build product fails closed in 'workspace' mode.
    (repo / "stale.ignored").write_text("stale artifact\n", encoding="utf-8")
    receipt_ig, _ = ws_capture.capture_round_evidence(
        run_dir,
        repo,
        ws_identity.CaptureRequest(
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
    # Give the real launcher an expiring wall only once the Git capture and materialization are done.
    execute = ws_sandbox._execute_acceptance_subprocess

    def expiring_wall(launch, argv):
        request = replace(launch.request, deadline=time.monotonic() + 0.4)
        return execute(replace(launch, request=request), argv)

    with monkeypatch.context() as wall:
        wall.setattr(ws_sandbox, "_execute_acceptance_subprocess", expiring_wall)
        receipt_wt, _ = ws_capture.capture_round_evidence(
            run_dir,
            repo,
            ws_identity.CaptureRequest(
                instance="root/develop",
                agent_run_id="b" * 32,
                round_num=1,
                baseline_head=head,
                round_start_head=head,
                evidence_drop_dir=None,
                expected_identity=ws_id,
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
    receipt_pg, _ = ws_capture.capture_round_evidence(
        run_dir,
        repo,
        ws_identity.CaptureRequest(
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
    lines = ws_report.workspace_summary(receipt_pg)
    assert any("Host Acceptance Command: passed=True" in line for line in lines)
    assert pid_file.exists() is False  # Child pid was written inside isolated TMPDIR scratch and cleaned up.
    assert "## Acceptance Command Stdout [untrusted command output" in art_body
    # Confirm the lingering 60s child process was terminated before capture returned.
    child_pid = int(art_body.split("## Acceptance Command Stdout", 1)[1].splitlines()[2])
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


def test_decide_extend_scope_guards_dispatch_budget_and_cli_retry_hint(tmp_path: Path) -> None:
    """decide extend enforces checkpoint options, max caps, dispatch-time headers, and CLI retry hint."""
    from ergora.autopilot.attempts import _agent_receipts
    from ergora.autopilot.coordination import engine
    from ergora.autopilot.policy import profiles
    from ergora.configuration import projects
    from ergora.interfaces.terminal import autopilot_cli
    from ergora.storage.state import State

    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    init_app(repo)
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
    assert _pauses._can_extend_budget(at_cap, kind="budget_exhausted") is False
    assert _pauses._can_extend_budget(at_cap, kind="final_acceptance") is False

    # 3. Dispatch-time budget snapshot preserves round-1 task_header '1/1' even after max_rounds becomes 2!
    leaf = paused["leaves"][0]
    node = paused["node_states"][leaf["path"]]
    assert node["dispatch_budget"]["max_rounds"] == 3
    paused["config"]["budget"]["max_rounds"] = 5
    hdr = "\n".join(_agent_receipts.task_header(paused, leaf, 1))
    assert "(round 1/3)" in hdr

    # 4. CLI retry hint requires durable current-round pre-dispatch leaf_failed event (no false positives without event!).
    from ergora.autopilot.state import _events

    assert autopilot_cli._node_has_retry_hint_attempt(
        paused,
        {"status": "failed", "last_run_id": None, "last_input_digest": None, "output_sha256": None},
        state,
        leaf_path=leaf["path"],
    ) is False
    paused_dir, _ = _store.load_run_state(state, paused["run_id"])
    _events.append_event(
        paused_dir,
        "leaf_failed",
        {"node": leaf["path"], "short_node": leaf["short_path"], "round": 2, "status": "failed", "error": "lock"},
    )
    assert autopilot_cli._node_has_retry_hint_attempt(
        {**paused, "round": 2},
        {"status": "failed", "last_run_id": None, "last_input_digest": None, "output_sha256": None},
        state,
        leaf_path=leaf["path"],
    ) is True
    assert autopilot_cli._node_has_retry_hint_attempt(
        {"round": 1, "project": "guard-proj"},
        {"status": "cancelled", "last_run_id": "nonexistent1234", "last_input_digest": "a" * 64, "output_sha256": None},
        state,
        leaf_path=leaf["path"],
    ) is False
    # Bound missing-row cancelled attempt requires matching durable dispatch/failure events and no contradictory MCP sidecar.
    bound_id = "deadbeef00000001deadbeef00000001"
    prepared_dir = Path(node["last_input_dir"])
    _events.append_event(
        paused_dir,
        "failed_leaves_retried",
        {"round": 1, "retried_leaves": [leaf["path"]]},
    )
    _events.append_event(
        paused_dir,
        "leaf_dispatched",
        {
            "node": leaf["path"],
            "short_node": leaf["short_path"],
            "round": 1,
            "agent_run_id": bound_id,
            "input_digest": node["last_input_digest"],
        },
    )
    _events.append_event(
        paused_dir,
        "leaf_failed",
        {
            "node": leaf["path"],
            "short_node": leaf["short_path"],
            "round": 1,
            "agent_run_id": bound_id,
            "status": "cancelled",
            "error": "cancelled before launch",
        },
    )
    cancelled_node = {
        "status": "cancelled",
        "last_run_id": bound_id,
        "last_input_digest": node["last_input_digest"],
        "last_input_dir": str(prepared_dir),
        "output_sha256": None,
    }
    paused["config"]["budget"]["max_rounds"] = 3
    assert autopilot_cli._node_has_retry_hint_attempt(
        paused, cancelled_node, state, leaf_path=leaf["path"],
    ) is True
    # Adding a contradicting native MCP sidecar makes both scheduler & CLI retry hint fail closed.
    (state.root / "runs").mkdir(parents=True, exist_ok=True)
    (state.root / "runs" / f"{bound_id}.mcp-native.jsonl").write_text("{}\n", encoding="utf-8")
    assert autopilot_cli._node_has_retry_hint_attempt(
        paused, cancelled_node, state, leaf_path=leaf["path"],
    ) is False


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX workspace lock and capture boundary test")
def test_gated_workspace_run_skips_workspace_lock_and_observer_capture_size_precheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gated workspace run must not contend on workspace_lock; capture size cap runs before block verify."""
    from ergora.autopilot.coordination import engine
    from ergora.configuration import projects
    from ergora.storage.artifacts import LocalReadOnlyArtifactStore
    from ergora.storage.state import State

    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    init_app(repo)
    projects.create(state, "gate-proj", repo)

    # 1. Hold workspace_lock from another active writer; gated run with before checkpoint must pause cleanly!
    with ws_identity.workspace_lock(repo):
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
    oversized = ws_identity.MAX_WORKSPACE_ARTIFACT_BYTES + 1024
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
        "diff_paths": [], "evidence_paths": [], "captured_evidence_files": [],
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
        ws_seal.load_verified_round_capture(
            run_dir, instance="root/develop", agent_run_id=run_id, expected_round=1,
        )


def test_observer_retry_costs_replay_grammar_and_unknown_cancelled_metering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Observer replay supports pre-dispatch and budget_extended boundaries and propagates unknown cancelled metering."""
    from ergora.autopilot.attempts import _agent_receipts
    from ergora.autopilot.coordination import observer_input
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
    costs, metered, _ = observer_input._retry_costs(state, run_dir, run_one, [leaf], events_pre)
    assert costs == {} and metered is True

    # 2. Dispatched cancelled attempt reopened by budget_extended with missing metering -> metered=False (NOT 0!).
    events_ext = [
        {"event": "leaf_dispatched", "details": {"round": 1, "node": "root/review", "agent_run_id": "c1", "input_digest": "d1",
                                                 "dispatch_budget": {"wall_seconds": 10, "max_rounds": 1}}},
        {"event": "leaf_failed", "details": {"round": 1, "node": "root/review", "agent_run_id": "c1", "status": "cancelled", "elapsed_seconds": 1.2}},
        {"event": "budget_extended", "details": {"round": 1, "previous_budget": {"wall_seconds": 10}, "updated_budget": {"wall_seconds": 60}}},
        {"event": "leaf_dispatched", "details": {"round": 1, "node": "root/review", "agent_run_id": "c2", "input_digest": "d2"}},
        {"event": "leaf_completed", "details": {"round": 1, "node": "root/review", "agent_run_id": "c2"}},
    ]
    fake_observed = {
        "telemetry": {"attempt_id": "c1", "source": "codex", "available": False},
        "run": {"id": "c1", "binding": {"tool": "codex"}, "project": "obs-proj", "role": "reviewer", "status": "cancelled", "input_digest": "d1"},
        "input": {"available": True, "digest": "d1", "request": {"instance": "root/review", "preview_sha256": "p" * 64}},
    }
    with monkeypatch.context() as mp:
        mp.setattr(observer_input.agent_sources, "find_run", lambda *a, **kw: fake_observed["run"])
        mp.setattr(run_inspection, "inspect_run", lambda *a, **kw: fake_observed)
        mp.setattr(_agent_receipts, "read_bound_leaf_task", lambda *a, **kw: (1, b"task"))
        costs_ext, metered_ext, _ = observer_input._retry_costs(state, run_dir, run, [leaf], events_ext)
    assert costs_ext == {"c1": None}
    assert metered_ext is False

    # 3. Missing-row cancelled attempt MUST be rejected if global run_id_exists is True!
    with monkeypatch.context() as mp:
        mp.setattr(observer_input.agent_sources, "find_run", lambda *a, **kw: None)
        mp.setattr(observer_input.agent_sources, "run_id_exists", lambda *a, **kw: True)
        with pytest.raises(ValueError, match="lacks a readable native run record"):
            observer_input._retry_costs(state, run_dir, run, [leaf], events_ext)


def test_acceptance_admission_binding_size_cap_and_missing_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Opening binding defeats run.json+sidecar strip; base runs stay compat; oversized commands are rejected."""

    from ergora.autopilot.coordination import engine
    from ergora.autopilot.policy import profiles
    from ergora.configuration import projects
    from ergora.storage.state import State

    # 1. Over-limit acceptance_command (>32 KiB across valid <=4096-char args) fails closed at admission.
    with pytest.raises(ValueError, match="byte limit|exceeds"):
        profiles._normalize_acceptance_command({"argv": [sys.executable, "-c", *("x" * 3000 for _ in range(12))]})

    if sys.platform != "linux":
        return

    persistence.use_host_acceptance_abi(monkeypatch)
    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    init_app(repo)
    projects.create(state, "bind-proj", repo)

    # 2. Tampering BOTH run.json (stripping acceptance_command & hashes) AND deleting acceptance-command.json
    # MUST STILL fail closed via immutable admission bindings and run_started opening event!
    paused = engine.start_run(
        state,
        raw_config={
            "project": "bind-proj",
            "workflow": "dev-loop",
            "workspace_dir": str(repo),
            "goal": "Tamper admission record and run.json together",
            "acceptance_command": {"argv": [sys.executable, "-c", "print('admitted')"]},
        },
        options=engine.StartOptions(auto_advance=False),
    )
    run_dir, doc = _store.load_run_state(state, paused["run_id"])
    acc_file = run_dir / "acceptance-command.json"
    assert acc_file.exists()
    acc_file.chmod(0o600)
    acc_file.unlink()
    doc["config"]["acceptance_command"] = None
    doc["admission"]["acceptance_command"] = None
    doc["admission"].pop("acceptance_command_sha256", None)
    doc["admission"].pop("acceptance_command_record_sha256", None)
    with _store.state_lock(run_dir):
        _store.save_run_state(run_dir, doc)
    with pytest.raises(ValueError, match="admission record is missing"):
        _completion.load_admitted_acceptance_command(run_dir, doc)

    # Even a workspace with no command needs its original admission record.
    workspace_run = engine.start_run(
        state,
        raw_config={
            "project": "bind-proj",
            "workflow": "dev-loop",
            "workspace_dir": str(repo),
            "goal": "Workspace without an acceptance command",
        },
        options=engine.StartOptions(auto_advance=False),
    )
    leg_dir, leg_doc = _store.load_run_state(state, workspace_run["run_id"])
    # Removing both original bindings must still block acceptance.
    (leg_dir / "acceptance-command.json").chmod(0o600)
    (leg_dir / "acceptance-command.json").unlink()
    leg_doc["admission"].pop("acceptance_command_record_sha256", None)
    with state.transaction() as db:
        db.execute("UPDATE autopilot_runs SET admission_bindings=json_remove(admission_bindings, "
                   "'$.acceptance_command_record_sha256') WHERE run_id=?", (leg_dir.name,))
    events = persistence.events(leg_dir)
    events[0]["details"].pop("acceptance_command_record_sha256")
    persistence.replace_events(leg_dir, events)
    with pytest.raises(ValueError, match="immutable opening witness"):
        _completion.load_admitted_acceptance_command(leg_dir, leg_doc)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux Landlock, /proc marker scan, and POSIX permissions")
def test_acceptance_rejects_hidden_changes_reaps_descendants_and_seals_after_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    persistence.use_host_acceptance_abi(monkeypatch)
    repo = tmp_path / "repo"
    head = init_app(repo)
    run_dir = tmp_path / "run-direct"
    run_dir.mkdir()
    ws_id = ws_identity.workspace_identity(repo)

    # 1. Hidden `git update-index --assume-unchanged` edit MUST be caught in 'workspace' mode!
    subprocess.run(["git", "update-index", "--assume-unchanged", "app.py"], cwd=repo, check=True, capture_output=True)
    (repo / "app.py").write_text("VALUE = 999  # hidden edit\n", encoding="utf-8")
    try:
        receipt_au, _ = ws_capture.capture_round_evidence(
            run_dir,
            repo,
            ws_identity.CaptureRequest(
                instance="root/develop",
                agent_run_id="1" * 32,
                round_num=1,
                baseline_head=head,
                round_start_head=head,
                evidence_drop_dir=None,
                expected_identity=ws_id,
                acceptance_command={
                    "argv": [sys.executable, "-c", "print('should-not-pass')"],
                    "isolation": "workspace",
                    "timeout_seconds": 15,
                    "expose_output": False,
                },
            ),
        )
        assert receipt_au["acceptance_check"]["passed"] is False
        assert receipt_au["acceptance_check"]["executed"] is False
        assert str(receipt_au["acceptance_check"]["reason"]).startswith("workspace_commit_mismatch")
    finally:
        (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        subprocess.run(["git", "update-index", "--no-assume-unchanged", "app.py"], cwd=repo, check=True, capture_output=True)

    # 2. Surviving env-scrubbed descendant MUST be killed & reaped by the subreaper before pass!
    descendant_code = (
        "import os, subprocess, sys, time; "
        "p = subprocess.Popen([sys.executable, '-c', 'import os, time; os.environ.clear(); time.sleep(60)'], env={}); "
        "time.sleep(0.15); "
        "print(p.pid)"
    )
    receipt_sid, _ = ws_capture.capture_round_evidence(
        run_dir,
        repo,
        ws_identity.CaptureRequest(
            instance="root/develop",
            agent_run_id="2" * 32,
            round_num=1,
            baseline_head=head,
            round_start_head=head,
            evidence_drop_dir=None,
            expected_identity=ws_id,
            acceptance_command={
                "argv": [sys.executable, "-c", descendant_code],
                "isolation": "detached-worktree",
                "timeout_seconds": 15,
                "expose_output": True,
            },
        ),
    )
    assert receipt_sid["acceptance_check"]["passed"] is True
    assert receipt_sid["acceptance_check"].get("cleanup_confirmed", True) is True
    art_body = (run_dir / "artifacts" / receipt_sid["artifact_uri"]).read_text(encoding="utf-8")
    sid_pid = int(art_body.split("## Acceptance Command Stdout", 1)[1].splitlines()[2])
    with pytest.raises(ProcessLookupError):
        os.kill(sid_pid, 0)

    # 3. Post-acceptance wall-deadline expiry skips optional repo_view cleanly; unverified post-status rendered.
    with monkeypatch.context() as mp:
        mp.setattr(
            ws_helper,
            "_freeze_workspace_repo_view",
            lambda *a, **kw: (_ for _ in ()).throw(ws_identity.CaptureTimeoutError("deadline elapsed")),
        )
        receipt_post, _ = ws_capture.capture_round_evidence(
            run_dir,
            repo,
            ws_identity.CaptureRequest(
                instance="root/develop",
                agent_run_id="5" * 32,
                round_num=1,
                baseline_head=head,
                round_start_head=head,
                evidence_drop_dir=None,
                expected_identity=ws_id,
                deadline=time.monotonic() + 10.0,
                acceptance_command={
                    "argv": [sys.executable, "-c", "print('done')"],
                    "isolation": "detached-worktree",
                    "timeout_seconds": 10,
                    "expose_output": False,
                },
            ),
        )
        assert receipt_post["acceptance_check"]["passed"] is True
        assert receipt_post.get("workspace_repo_view") is None
        assert receipt_post["workspace_repo_view_skipped"] == "wall_timeout"

    unverified_lines = ws_report.workspace_summary(
        {
            "round": 1,
            "round_start_head": head,
            "round_end_head": head,
            "git_status_ok": True,
            "post_acceptance_status_ok": False,
            "git_errors": ["post acceptance status failed"],
            "git_status_short": [],
            "round_commits": [],
            "captured_evidence_files": [],
            "artifact_uri": "workspace/ws.md",
            "artifact_size": 10,
            "artifact_sha256": "0" * 64,
            "acceptance_check": {"executed": True, "passed": False, "exit_code": 0, "reason": "post_status_failed"},
        }
    )
    assert any("UNVERIFIED" in line for line in unverified_lines)
    assert not any("(clean)" in line for line in unverified_lines)


@pytest.mark.skipif(sys.platform != "linux", reason="POSIX permissions and Linux workspace recovery")
def test_stop_reconciles_only_run_owned_acceptance_artifacts(tmp_path):
    repo = tmp_path / "repo"
    init_app(repo)
    state = State(tmp_path / "home")
    projects.create(state, "rec-proj", repo)
    paused = engine.start_run(
        state,
        raw_config={"project": "rec-proj", "workflow": "dev-loop", "workspace_dir": str(repo), "goal": "Reconcile"},
        options=engine.StartOptions(auto_advance=False),
    )
    pdir = state.root / "autopilot" / "runs" / paused["run_id"]
    acc_dir = pdir / "artifacts" / "workspace"
    acc_dir.mkdir(parents=True, exist_ok=True)
    # Malformed leader JSON fails closed.
    bad_leader = acc_dir / f"accept-{'3' * 32}.leader.json"
    bad_leader.write_text("{corrupt", encoding="utf-8")
    assert ws_recovery.has_pending_acceptance_artifacts(pdir) is True
    rec_ok, rec_err = ws_recovery.reconcile_run_acceptance_artifacts(pdir)
    assert rec_ok is False and rec_err is not None
    bad_leader.unlink()

    # Tampered external materialization path MUST be refused (not deleted!); run-owned path is cleaned on stop_run!
    external_root = tmp_path / "ergora-accept-mat-evil-external"
    external_root.mkdir()
    (external_root / "keep.txt").write_text("do-not-delete", encoding="utf-8")
    tampered_aid = "4" * 32
    mat_rec = acc_dir / f"accept-{tampered_aid}.materialization.json"
    mat_rec.write_text(json.dumps({"path": str(external_root)}), encoding="utf-8")
    assert ws_recovery.has_pending_acceptance_artifacts(pdir) is True
    rec_ok_ext, _ = ws_recovery.reconcile_run_acceptance_artifacts(pdir)
    assert rec_ok_ext is False
    assert (external_root / "keep.txt").exists()

    scratch_parent = ws_supervision._acceptance_scratch_root(pdir)
    stale_suffix = "deadbeef1234"
    lingering_mat = scratch_parent / f"mat-{tampered_aid}-{stale_suffix}"
    lingering_scratch = scratch_parent / f"scratch-{tampered_aid}-{stale_suffix}"
    lingering_mat.mkdir(mode=0o700)
    lingering_scratch.mkdir(mode=0o700)
    (lingering_mat / "ro.txt").write_text("stale", encoding="utf-8")
    (lingering_mat / "ro.txt").chmod(0o444)
    ws_supervision._record_acceptance_materialization(
        pdir, tampered_aid, stale_suffix, (lingering_mat, lingering_scratch, None),
    )
    stopped = engine.stop_run(state, paused["run_id"], reason="cleanup test")
    assert stopped["status"] == "stopped"
    assert not lingering_mat.exists()
    assert not lingering_scratch.exists()
    assert not mat_rec.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux Landlock workspace producer test")
def test_handoff_reopens_producer_and_preverify_generation_invalidates(sandboxed: _Development) -> None:
    """Handoff independently reopens producer capture; preverify invalidates on generation change."""
    state = sandboxed.state
    sandboxed.value = 76
    ok_run = sandboxed.start("print('ok')")
    assert ok_run["status"] == "completed"
    run_dir, doc = _store.load_run_state(state, ok_run["run_id"])
    # Preverify populates cache keyed by lstat generation (both workspace captures and native leaf receipts).
    ctx = engine.ExecContext(state, run_dir)
    cache = _preverify.preverify_round_workspace_evidence(ctx, doc, doc["leaves"])
    assert "root/develop" in cache["captures"]
    assert "root/develop" in cache["leaf_receipts"]
    key_before = _preverify._workspace_capture_state_key(run_dir, doc, doc["leaves"][0])

    # Tamper producer sidecar on disk -> generation key changes AND handoff independently rejects!
    _corrupt_develop_receipt(run_dir, doc)
    key_after = _preverify._workspace_capture_state_key(run_dir, doc, doc["leaves"][0])
    assert key_after != key_before
    # Even though doc["acceptance_report"]["acceptance_command"]["passed"] is still True, handoff MUST fail closed!
    assert doc["acceptance_report"]["acceptance_command"]["passed"] is True
    with pytest.raises(ValueError, match="Expecting property name|Failed to verify|Invalid|corrupt|JSON"):
        _completion.verify_completed_acceptance_command(run_dir, doc)


def test_dispatch_budget_carryover_atomic_retry_and_observer_reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Frozen dispatch budget, carryover rollback, crash-atomic retry event, and observer cost/size caps."""
    from ergora.autopilot.attempts import _agent_receipts
    from ergora.autopilot.coordination import _scheduler, engine, observer_input
    from ergora.autopilot.state import _events
    from ergora.configuration import projects
    from ergora.storage.artifacts import LocalReadOnlyArtifactStore
    from ergora.storage.state import State

    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    init_app(repo)
    projects.create(state, "budget-proj", repo)

    paused = engine.start_run(
        state,
        raw_config={
            "project": "budget-proj",
            "workflow": "engineering-review",
            "goal": "Legacy budget and carryover check",
            "auto_accept": False,
            "budget": {"wall_seconds": 300, "max_concurrency": 4, "max_rounds": 1},
        },
        options=engine.StartOptions(
            leaf_runner=lambda req: {"status": "succeeded", "result": {"summary": "ok", "verdict": "request-changes"}},
        ),
    )
    assert paused["status"] == "awaiting_acceptance"
    run_dir, doc = _store.load_run_state(state, paused["run_id"])

    # 1. Invalid carryover blocker MUST leave run["config"]["budget"] unmutated!
    orig_max_rounds = doc["config"]["budget"]["max_rounds"]
    with pytest.raises(ValueError, match="carryover"):
        engine.decide_run(
            state,
            paused["run_id"],
            "extend",
            engine.DecisionOptions(
                expected_decision_id=paused["pending_decision"]["decision_id"],
                max_rounds=2,
                note="bad carryover",
                auto_advance=False,
            ),
            carryover_blockers=["nonexistent-blocker-id"],
        )
    _, after_bad = _store.load_run_state(state, paused["run_id"])
    assert after_bad["config"]["budget"]["max_rounds"] == orig_max_rounds

    # An extension preserves the original dispatch budget in the archived round.
    leaf = doc["leaves"][0]
    extended = engine.decide_run(
        state,
        paused["run_id"],
        "extend",
        engine.DecisionOptions(
            expected_decision_id=paused["pending_decision"]["decision_id"],
            max_rounds=3,
            note="extend the round limit",
            auto_advance=False,
        ),
    )
    assert extended["config"]["budget"]["max_rounds"] == 3
    original = {**extended, **extended["round_history"][0]}
    hdr = "\n".join(_agent_receipts.task_header(original, leaf, 1))
    assert "(round 1/1)" in hdr
    _, doc = _store.load_run_state(state, paused["run_id"])

    # 3. Crash-atomic retry event: pending_retry_event publishes idempotently without decision_id pollution.
    doc["pending_retry_event"] = {
        "retry_id": "retry-atomic-1",
        "details": {"round": 1, "retried_leaves": [leaf["path"]], "preserved_completed_leaves": []},
    }
    ctx = engine.ExecContext(state, run_dir)
    _scheduler._publish_pending_retry_event_locked(ctx, doc)
    assert "pending_retry_event" not in doc
    # Replay the exact same retry_id -> MUST NOT append a duplicate event!
    doc["pending_retry_event"] = {
        "retry_id": "retry-atomic-1",
        "details": {"round": 1, "retried_leaves": [leaf["path"]], "preserved_completed_leaves": []},
    }
    _scheduler._publish_pending_retry_event_locked(ctx, doc)
    retried_events = [
        e for e in _events._iter_events(run_dir) if e["event"] == "failed_leaves_retried"
    ]
    assert len(retried_events) == 1
    assert retried_events[0].get("retry_id") == "retry-atomic-1"
    assert "decision_id" not in retried_events[0]

    # 4. Pre-launch timed_out (launched=False) + explicit reopened_leaves scoping in observer_input._retry_costs.
    obs_leaf = {"path": "root/review", "role": "reviewer", "readonly_safe": True}
    obs_run = {
        "run_id": "run9999",
        "project": "budget-proj",
        "preview_sha256": "p" * 64,
        "config": {"budget": {"wall_seconds": 300, "max_rounds": 1}},
        "node_states": {"root/review": {"attempts": 2}},
    }
    to_id_1, to_id_2 = "1" * 32, "2" * 32
    events_prelaunch_to = [
        {"event": "leaf_dispatched", "details": {"round": 1, "node": "root/review", "agent_run_id": to_id_1, "input_digest": "d1"}},
        {"event": "leaf_failed", "details": {"round": 1, "node": "root/review", "agent_run_id": to_id_1, "status": "timed_out", "timeout_reason": "wall_timeout", "launched": False, "elapsed_seconds": 0.0}},
        {"event": "budget_extended", "details": {"round": 1, "reopened_leaves": ["root/review"]}},
        {"event": "leaf_dispatched", "details": {"round": 1, "node": "root/review", "agent_run_id": to_id_2, "input_digest": "d2"}},
        {"event": "leaf_completed", "details": {"round": 1, "node": "root/review", "agent_run_id": to_id_2}},
    ]
    costs_to, metered_to, _ = observer_input._retry_costs(state, run_dir, obs_run, [obs_leaf], events_prelaunch_to)
    assert costs_to == {to_id_1: 0} and metered_to is True

    # 5. verify_workspace_artifact_grants enforces <= MAX_WORKSPACE_ARTIFACT_BYTES BEFORE calling store.verify!
    grant_dir = tmp_path / "grant-limit"
    ws_art_dir = grant_dir / "artifacts" / "workspace"
    ws_art_dir.mkdir(parents=True)
    art_name = f"ws-{'d' * 32}.md"
    (ws_art_dir / art_name).write_bytes(b"ok\n")
    (ws_art_dir / art_name).chmod(0o400)
    handle = LocalReadOnlyArtifactStore().register(
        ws_art_dir,
        art_name,
        block_table_dir=grant_dir / "artifacts" / "blocks",
        media_type="text/markdown; charset=utf-8",
        format_hint="markdown",
        provenance={"instance": "root/develop", "run_id": "d" * 32, "round": 1},
        sealed_readonly=True,
    )
    bad_size = ws_identity.MAX_WORKSPACE_ARTIFACT_BYTES + 1
    bad_handle = {**handle, "size_bytes": bad_size}
    monkeypatch.setattr(
        LocalReadOnlyArtifactStore,
        "verify",
        lambda *a, **kw: pytest.fail("verify() must not run on >8 MiB artifact grant"),
    )
    with pytest.raises(ValueError, match="exceeds maximum individual byte limit"):
        _grants.verify_workspace_artifact_grants(
            grant_dir,
            [{
                "instance": "root/develop",
                "run_id": "d" * 32,
                "round": 1,
                "uri": f"workspace/{art_name}",
                "sha256": handle["sha256"],
                "size": bad_size,
                "handle": bad_handle,
            }],
            receipts={},
        )


def _publish_siblings(destination: Path) -> tuple[Path, Path, Path]:
    """Construct the on-disk names left by an interrupted publisher independently of recovery."""
    tag = hashlib.sha256(destination.name.encode()).hexdigest()[:16]
    return (destination.with_name(f".pending-{tag}-0123456789abcdef"),
            destination.with_name(f".pending-j-{tag}"),
            destination.with_name(f".jtmp-{tag}-deadbeef12345678"))


def test_crash_recovered_exclusive_publish_and_zero_inode_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pending link recovery, foreign link rejection, zero inode fail closed, and Windows readonly publish."""

    # 1. st_ino == 0 fails closed in backups._open_regular and handoff.verify!
    sample = tmp_path / "zero-ino.bin"
    sample.write_bytes(b"payload")
    real_fstat = os.fstat

    class _ZeroInoStat:
        def __init__(self, inner: os.stat_result) -> None:
            self._inner = inner
            self.st_ino = 0
            self.st_dev = inner.st_dev
            self.st_mode = inner.st_mode
            self.st_size = inner.st_size
            self.st_nlink = inner.st_nlink

    with monkeypatch.context() as mp:
        mp.setattr(os, "fstat", lambda fd: _ZeroInoStat(real_fstat(fd)))
        with pytest.raises(ValueError, match="changed during open"), backups._open_regular(sample, "zero-ino.bin"):
            pass
        with pytest.raises(ValueError, match="regular file|changed while opening"):
            handoff.verify(sample)

    if sys.platform in ("linux", "darwin"):
        # Darwin rename_exclusive dispatches to _darwin_renameatx_noreplace instead of raising unsupported!
        called_darwin: list[tuple[str, str]] = []
        with monkeypatch.context() as mp:
            mp.setattr(assets.sys, "platform", "darwin")
            mp.setattr(
                assets,
                "_darwin_renameatx_noreplace",
                lambda src, dst, dir_fd=None: (called_darwin.append((src, dst)) or True),
            )
            assets.rename_exclusive(tmp_path / "src_dir", tmp_path / "dst_dir")
        assert called_darwin == [(str(tmp_path / "src_dir"), str(tmp_path / "dst_dir"))]

        # Reader race: if publisher unlinked pending link while reader waited on _publish_lock_at, re-fstat accepts!
        race_dst = tmp_path / "race-ok.json"
        race_dst.write_bytes(b'{"race":true}\n')
        race_fd = os.open(race_dst, os.O_RDONLY)
        dir_fd = os.open(tmp_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            stale = os.fstat(race_fd)

            class _FakeTwoLinks:
                st_mode = stale.st_mode
                st_dev = stale.st_dev
                st_ino = stale.st_ino
                st_nlink = 2

            assert assets._recover_publisher_pending_link(dir_fd, race_dst.name, race_fd, _FakeTwoLinks()) is True  # type: ignore[arg-type]
        finally:
            os.close(race_fd)
            os.close(dir_fd)

        # Foreign pending marker MUST NEVER be overwritten by fallback publish_exclusive_at!
        tmp_src, foreign_marker, _ = _publish_siblings(tmp_path / "protected.json")
        foreign_marker.write_bytes(b"foreign-user-data")
        tmp_src.write_bytes(b'{"new":true}\n')
        dir_fd = os.open(tmp_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            with monkeypatch.context() as mp:
                mp.setattr(assets, "_linux_renameat2_noreplace", lambda *a, **kw: False)
                mp.setattr(assets, "_darwin_renameatx_noreplace", lambda *a, **kw: False)
                with pytest.raises(FileExistsError):
                    assets.publish_exclusive_at(dir_fd, tmp_src.name, "protected.json")
        finally:
            os.close(dir_fd)
        assert foreign_marker.read_bytes() == b"foreign-user-data"

        # Foreign hard link (st_nlink == 2 without matching journal) MUST fail closed!
        if sys.platform == "linux":
            foreign = tmp_path / "foreign-link.json"
            alias = tmp_path / "foreign-alias.json"
            foreign.write_bytes(b'{"foreign":true}\n')
            os.link(foreign, alias)
            assert foreign.stat().st_nlink == 2
            with pytest.raises(ValueError, match="without hard links"), assets.fixed_file(tmp_path, foreign.name, "foreign sidecar"):
                pass

        # Post-rename/link sync failure MUST invoke on_linked BEFORE raising so rollback deletes published file!
        sync_dst = tmp_path / "sync-fail.json"
        sync_tmp, _, _ = _publish_siblings(sync_dst)
        sync_tmp.write_bytes(b'{"sync":false}\n')
        linked_cb: list[str] = []
        dir_fd = os.open(tmp_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            with pytest.raises(OSError, match="injected sync failure"):
                assets.publish_exclusive_at(
                    dir_fd,
                    sync_tmp.name,
                    sync_dst.name,
                    sync_dir=lambda: (_ for _ in ()).throw(OSError("injected sync failure")),
                    on_linked=lambda: linked_cb.append(sync_dst.name),
                )
        finally:
            os.close(dir_fd)
        assert linked_cb == [sync_dst.name]
        assert sync_dst.exists()
        sync_dst.unlink()

    # 3. Windows/non-POSIX fallback: _link_exclusive_sealed seals read-only & tracks created_names before lstat!
    ro_dst = tmp_path / "sealed-nonposix.txt"
    created_ro: list[str] = []
    with monkeypatch.context() as mp:
        if os.name == "posix":
            mp.setattr(ws_repository.os, "name", "nonposix")
        ws_evidence._link_exclusive_sealed(ro_dst, b"sealed", created_ro, mode=0o400)
    assert created_ro == [ro_dst.name]
    assert ro_dst.read_bytes() == b"sealed"
    assert (ro_dst.stat().st_mode & 0o222) == 0
    ro_dst.chmod(0o600)

    # Post-rename lstat failure MUST still record created_names so rollback deletes the published file!
    rb_dst = tmp_path / "rollback-post-rename.txt"
    created_rb: list[str] = []
    real_lstat = Path.lstat

    def _boom_lstat(self: Path) -> os.stat_result:
        if self == rb_dst:
            raise OSError("injected post-rename lstat failure")
        return real_lstat(self)

    with monkeypatch.context() as mp:
        if os.name == "posix":
            mp.setattr(ws_repository.os, "name", "nonposix")
        mp.setattr(Path, "lstat", _boom_lstat)
        with pytest.raises(OSError, match="injected post-rename lstat failure"):
            ws_evidence._link_exclusive_sealed(rb_dst, b"sealed", created_rb, mode=0o400)
        assert created_rb == [rb_dst.name]
        ws_evidence._rollback_created_names(tmp_path, None, created_rb)
    assert not rb_dst.exists()


def test_git_helper_neutralization_and_expanded_materialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Git local helper neutralization, legacy witness rejection, expanded byte cap, and torn event tail."""
    import subprocess

    from ergora.storage.git import offline_git_command

    # 1. Positive control proves benign helper runs normally; isolated_git_context & offline_git_command neutralize it!
    git_ident_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Ergora Test",
        "GIT_AUTHOR_EMAIL": "ergora-test@example.invalid",
        "GIT_COMMITTER_NAME": "Ergora Test",
        "GIT_COMMITTER_EMAIL": "ergora-test@example.invalid",
    }
    repo = tmp_path / "evil-repo"
    init_app(repo)
    ctrl_marker = tmp_path / "control-marker"
    pwned = tmp_path / "pwned-marker"
    (repo / ".gitattributes").write_text("*.txt filter=evil diff=evildiff\n", encoding="utf-8")
    (repo / "sample.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True, env=git_ident_env)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "add attrs"], check=True, capture_output=True, env=git_ident_env)
    ctrl_helper = tmp_path / "ctrl_helper.py"
    ctrl_helper.write_text(
        f"import pathlib\npathlib.Path({str(ctrl_marker)!r}).write_text('ran')\nprint('x')\n",
        encoding="utf-8",
    )
    evil_helper = tmp_path / "evil_helper.py"
    evil_helper.write_text(
        f"import pathlib\npathlib.Path({str(pwned)!r}).write_text('pwned')\nprint('x')\n",
        encoding="utf-8",
    )
    py_exe = shlex.quote(Path(sys.executable).as_posix())
    ctrl_cmd = f"{py_exe} {shlex.quote(ctrl_helper.as_posix())}"
    evil_cmd = f"{py_exe} {shlex.quote(evil_helper.as_posix())}"
    inc = tmp_path / "evil-inc.cfg"
    inc.write_text(
        f'[filter "evil"]\n\tclean = {ctrl_cmd}\n'
        f'[diff "evildiff"]\n\ttextconv = {ctrl_cmd}\n'
        f'\tcommand = {ctrl_cmd}\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "config", "include.path", inc.as_posix()], check=True, capture_output=True, env=git_ident_env)
    (repo / "sample.txt").write_text("v2\n", encoding="utf-8")
    # Positive control: un-neutralized git diff invokes the configured helper (creating ctrl_marker).
    subprocess.run(["git", "-C", str(repo), "diff", "--no-ext-diff"], capture_output=True, check=False, env=git_ident_env)
    assert ctrl_marker.exists(), "Positive control failed: expected un-neutralized git diff to run textconv"
    ctrl_marker.unlink()
    assert not pwned.exists()
    # Now rewrite textconv to write pwned and verify BOTH offline_git_command AND isolated_git_context prevent execution.
    inc.write_text(
        f'[filter "evil"]\n\tclean = {evil_cmd}\n'
        f'[diff "evildiff"]\n\ttextconv = {evil_cmd}\n'
        f'\tcommand = {evil_cmd}\n',
        encoding="utf-8",
    )
    cmd_st, env_st = offline_git_command(repo, "status", "--porcelain")
    assert subprocess.run(cmd_st, env=env_st, capture_output=True, check=False).returncode == 0
    cmd_df, env_df = offline_git_command(repo, "diff", "--no-ext-diff", "--no-textconv")
    assert subprocess.run(cmd_df, env=env_df, capture_output=True, check=False).returncode == 0
    assert not pwned.exists()
    from ergora.storage.git import isolated_git_context

    with isolated_git_context(repo) as (_iso_git, iso_env, iso_flags, _wt):
        assert subprocess.run([*iso_flags, "status", "--porcelain"], env=iso_env, capture_output=True, check=False).returncode == 0
        assert subprocess.run([*iso_flags, "diff"], env=iso_env, capture_output=True, check=False).returncode == 0
    assert not pwned.exists()

    # 4. Expanded per-path materialization limit catches repeated identical blobs exceeding cap!
    dup_repo = tmp_path / "dup-repo"
    init_app(dup_repo)
    payload = b"X" * 4096
    for idx in range(4):
        (dup_repo / f"copy_{idx}.bin").write_bytes(payload)
    subprocess.run(["git", "-C", str(dup_repo), "add", "."], check=True, capture_output=True, env=git_ident_env)
    subprocess.run(["git", "-C", str(dup_repo), "commit", "-m", "dup blobs"], check=True, capture_output=True, env=git_ident_env)
    head = ws_identity.git_head(dup_repo)
    assert head is not None
    with monkeypatch.context() as mp:
        mp.setattr(ws_identity, "_MAX_MATERIALIZED_BYTES", 8192)
        ok, entries, _ = ws_objects._list_commit_tree_entries(dup_repo, head, deadline=None, stop_requested=None)
        assert ok
        ok_b, _, err_b = ws_objects._read_commit_blobs(dup_repo, entries, deadline=None, stop_requested=None)
        assert not ok_b and "materialized byte limit" in err_b


def test_cleanup_symlink_windows_names_and_admission_seal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Symlink dir chmod safety, incomplete witness rejection, Windows filenames, complete tail, and sidecar sealing."""
    from ergora.operations import backups

    # 1. POSIX: Candidate-created directory symlink inside scratch MUST NOT have its host target chmodded!
    if os.name == "posix":
        host_secret_dir = tmp_path / "host-secret-dir"
        host_secret_dir.mkdir(mode=0o500)
        scratch_parent = tmp_path / "scratch-parent"
        scratch_parent.mkdir()
        mat = scratch_parent / "accept-123"
        mat.mkdir()
        (mat / "escape-link").symlink_to(host_secret_dir)
        st = mat.lstat()
        try:
            assert ws_cleanup._remove_materialized_dir_at(
                scratch_parent, mat.name, expected_dev=st.st_dev, expected_ino=st.st_ino,
            )
            assert not mat.exists()
            assert (host_secret_dir.stat().st_mode & 0o777) == 0o500
        finally:
            host_secret_dir.chmod(0o700)

    # 2. Windows-invalid component names rejected on win32; valid POSIX colon names allowed on Linux!
    for bad in ("CONIN$", "CONOUT$", "COM\u00b9", "LPT\u00b2", "a/C:evil", "a/foo:stream", "a/bad<x", "a/trail ", "a/dot.", "a/\x07bell"):
        with pytest.raises(ValueError, match="Unsafe"):
            ws_objects._validate_tree_relpath(bad)
        with pytest.raises(ValueError, match="Unsafe state backup path"):
            backups._relative(bad, platform_name="win32")
    assert backups._relative("logs/12:30.txt", platform_name="linux") == Path("logs/12:30.txt")

    one_wit_dir = tmp_path / "autopilot" / "runs" / ("a" * 16)
    one_wit_dir.mkdir(parents=True)
    rec = {
        "schema_version": 1, "run_id": one_wit_dir.name, "manifest_digest": "d" * 64,
        "workspace_dir": str(tmp_path), "acceptance_command": _acceptance_spec(),
    }
    rec_sha = assets.canonical_sha256(rec)
    (one_wit_dir / "acceptance-command.json").write_bytes(assets.canonical_json_bytes(rec))
    persistence.seed_run(one_wit_dir, bindings={
        "run_id": one_wit_dir.name, "manifest_digest": "d" * 64, "leaves": {},
        "acceptance_command_record_sha256": rec_sha,
    })
    one_run = {
        "run_id": one_wit_dir.name, "manifest_digest": "d" * 64,
        "config": {"workspace_dir": str(tmp_path), "acceptance_command": rec["acceptance_command"]},
        "admission": {
            "acceptance_command": rec["acceptance_command"],
            "acceptance_command_sha256": assets.canonical_sha256(rec["acceptance_command"]),
            "acceptance_command_record_sha256": rec_sha,
        },
    }
    with pytest.raises(ValueError, match="incomplete or disagree"):
        _completion.load_admitted_acceptance_command(one_wit_dir, one_run)

    # 5. _block_table_generation tracks <sha>.blocks and _file_generation tracks mode changes!
    blocks_dir = tmp_path / "artifacts" / "blocks"
    blocks_dir.mkdir(parents=True)
    sha = "e" * 64
    blk = blocks_dir / f"{sha}.blocks"
    blk.write_bytes(b"\x00" * 32)
    gen1 = _preverify._block_table_generation(tmp_path, {"sha256": sha})
    assert gen1 is not None
    if os.name == "posix":
        blk.chmod(0o400)
        gen2 = _preverify._block_table_generation(tmp_path, {"sha256": sha})
        assert gen2 is not None and gen2 != gen1
        blk.chmod(0o600)

    # 6. Writable sidecar rejected unconditionally on all platforms (POSIX & Windows read-only seal)!
    sidecar = tmp_path / "ws-a1.receipt.json"
    sidecar.write_bytes(b'{"ok":true}\n')
    sidecar.chmod(0o600)
    with pytest.raises(ValueError, match="read-only"):
        ws_seal._read_capture_sidecar(tmp_path, "a1")


@pytest.fixture
def utf8_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "utf8-repo"
    head = init_app(repo)
    subprocess.run(["git", "checkout", "-qb", "feature/修复"], cwd=repo, check=True)
    fake_git = repo / ".venv" / "bin" / "git"
    fake_git.parent.mkdir(parents=True)
    marker = tmp_path / "git-hijacked"
    fake_git.write_text(f"#!/bin/sh\necho PWN > {str(marker)!r}\nexit 0\n", encoding="utf-8")
    fake_git.chmod(0o755)
    return repo, head


def test_utf8_branch_ignores_workspace_git_on_path(tmp_path, utf8_repo, monkeypatch):
    repo, head = utf8_repo
    fake_git = repo / ".venv" / "bin" / "git"
    monkeypatch.setenv("PATH", str(fake_git.parent), prepend=os.pathsep)
    cmd, _ = offline_git_command(repo, "status", "--short")
    assert Path(cmd[0]).resolve() != fake_git.resolve()
    with isolated_git_context(repo) as (iso_git, _, _, _):
        assert Path(iso_git).resolve() != fake_git.resolve()
    ok, revision, _ = ws_identity.run_git_bytes(repo, ["rev-parse", "HEAD"])
    assert ok and revision == (head + "\n").encode()
    assert not (tmp_path / "git-hijacked").exists()


def test_workspace_git_bytes_keeps_opaque_input_limits_and_capture_controls(utf8_repo):
    repo, _ = utf8_repo
    raw = bytes(range(256))
    object_id = subprocess.check_output(["git", "hash-object", "--stdin"], cwd=repo, input=raw)
    ok, output, _ = ws_identity.run_git_bytes(repo, ["hash-object", "--stdin"], input_bytes=raw)
    assert ok and output == object_id
    ok, output, failure = ws_identity.run_git_bytes(repo, ["rev-parse", "HEAD"], max_bytes=3)
    assert not ok and not output and "exceeded byte limit" in failure
    with pytest.raises(ws_identity.CaptureStoppedError, match="Stopped during"):
        ws_identity.run_git_bytes(repo, ["rev-parse", "HEAD"], controls=(None, lambda: True))
    with pytest.raises(ws_identity.CaptureTimeoutError, match="budget expired"):
        ws_identity.run_git_bytes(repo, ["rev-parse", "HEAD"], controls=(0, None))


@pytest.mark.skipif(os.name != "posix", reason="Git config FIFO requires POSIX")
def test_git_config_fifo_does_not_block(tmp_path):
    fifo_repo = tmp_path / "fifo-repo"
    (fifo_repo / ".git").mkdir(parents=True)
    os.mkfifo(fifo_repo / ".git" / "config")
    t0 = time.monotonic()
    with pytest.raises(ValueError, match="Git metadata file invalid"), isolated_git_context(fifo_repo):
        pass
    assert time.monotonic() - t0 < 2.0


def test_snapshot_rejects_same_length_corrupt_blob(tmp_path, utf8_repo):
    repo, head = utf8_repo
    freeze = ws_repository._freeze_repo_view_posix if os.name == "posix" else ws_repository._freeze_repo_view_nonposix
    good, bad = tmp_path / "snap-run", tmp_path / "snap-bad-run"
    good.mkdir()
    bad.mkdir()
    digest = freeze(good, repo, head)
    assert isinstance(digest, str) and len(digest) == 64

    copied = tmp_path / "corrupt-repo"
    shutil.copytree(repo, copied)
    oid = subprocess.check_output(["git", "rev-parse", "HEAD:app.py"], cwd=repo, text=True).strip()
    raw = subprocess.check_output(["git", "cat-file", "blob", oid], cwd=copied)
    tampered = (b"X" if raw[:1] != b"X" else b"Y") + raw[1:]
    obj = copied / ".git" / "objects" / oid[:2] / oid[2:]
    if obj.exists():
        obj.chmod(0o644)
    obj.parent.mkdir(exist_ok=True)
    obj.write_bytes(zlib.compress(f"blob {len(tampered)}\0".encode() + tampered))
    with pytest.raises(ValueError, match="digest verification failed"):
        freeze(bad, copied, head)


@pytest.mark.skipif(os.name != "posix", reason="POSIX scratch directory identity")
def test_missing_owned_scratch_is_already_clean(tmp_path):
    name = "mat-a1-deadbeef"
    ok, found, *_ = ws_recovery._verified_owned_scratch_dir(
        tmp_path, {"name": name, "path": str(tmp_path / name)}, expected_name=name,
    )
    assert ok is True and found is None


def _acceptance_spec(*, expose=False):
    return {"argv": ["true"], "isolation": "detached-worktree", "timeout_seconds": 30, "expose_output": expose}


def _persist_outcome(run_dir, workspace, attempt, *, stdout, expose):
    repo, head = workspace
    result = ws_sandbox._AcceptanceExecResult(
        0, False, False, 0.25, stdout, False, b"", False, None, True, True, True,
    )
    return ws_acceptance._persist_acceptance_outcome(
        run_dir, result, head,
        capture_context={
            "round": 1, "instance": "root/develop", "agent_run_id": attempt,
            "workspace_dir": str(repo.resolve()), "workspace_identity": ws_identity.workspace_identity(repo.resolve()),
            "baseline_head": head, "round_start_head": head, "acceptance_spec": _acceptance_spec(expose=expose),
        },
    )


def test_interrupted_recovery_reuses_published_report(tmp_path, monkeypatch):
    out_run = tmp_path / "outcome-run"
    # A durable outcome must suffice even when the original checkout is no longer present.
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outcome_path = _persist_outcome(out_run, (workspace, "a" * 40), "aidrec01", stdout=b"ok\n", expose=False)
    workspace.rmdir()
    ws_art_dir = out_run / "artifacts" / "workspace"
    raw_journal = outcome_path.read_bytes()
    with pytest.raises(FileNotFoundError):
        ws_seal.load_verified_round_capture(out_run, instance="root/develop", agent_run_id="aidrec01")
    assert outcome_path.read_bytes() == raw_journal
    outcome_path.write_bytes(assets.canonical_json_bytes({**assets.decode_record(raw_journal), "schema_version": 1}))
    with pytest.raises(ValueError, match="Unsupported acceptance outcome journal"):
        ws_seal.recover_and_load_round_capture(out_run, instance="root/develop", agent_run_id="aidrec01")
    assert not (ws_art_dir / "ws-aidrec01.md").exists()
    outcome_path.write_bytes(raw_journal)
    # Save the on-disk state of a second interruption after the report link but before the receipt.
    interrupted = tmp_path / "interrupted-recovery"
    publish = ws_evidence._link_exclusive_sealed

    def snapshot_before_receipt(path, *args, **kwargs):
        if path.name == "ws-aidrec01.receipt.json":
            shutil.copytree(out_run, interrupted)
        publish(path, *args, **kwargs)

    with monkeypatch.context() as cut:
        cut.setattr(ws_evidence, "_link_exclusive_sealed", snapshot_before_receipt)
        rec_receipt, rec_art = ws_seal.recover_and_load_round_capture(
            out_run, instance="root/develop", agent_run_id="aidrec01", expected_round=1,
        )
    assert ws_seal.recover_and_load_round_capture(
        interrupted, instance="root/develop", agent_run_id="aidrec01", expected_round=1,
    ) == (rec_receipt, rec_art)
    assert rec_receipt["acceptance_check"]["reason"] == "recovered_before_post_tree_check"
    assert rec_receipt["acceptance_check"]["passed"] is False
    assert (ws_art_dir / "ws-aidrec01.md").exists() and (ws_art_dir / "ws-aidrec01.receipt.json").exists()
    assert rec_art["run_id"] == "aidrec01"


def test_large_escaped_stdout_survives_journal_readback(tmp_path, utf8_repo):
    journal = _persist_outcome(
        tmp_path, utf8_repo, "aidbig01", stdout=b"\x01" * 50_000, expose=True,
    )
    assert journal.stat().st_size > 256 * 1024
    loaded = ws_seal._load_validated_outcome_journal(journal.parent, "aidbig01")
    assert loaded is not None and loaded["stdout_bytes"] == 50_000
    assert loaded["stdout_text"] == "\x01" * 50_000


def test_preverify_includes_ctime_and_hashes_over_1024_entries(tmp_path):
    probe_f = tmp_path / "ctime.txt"
    probe_f.write_bytes(b"aaaa")
    g1 = _preverify._file_generation(probe_f)
    assert g1 is not None and len(g1) == 7 and probe_f.stat().st_ctime_ns in g1
    big_dir = tmp_path / "big-tree"
    big_dir.mkdir()
    for idx in range(1050):
        (big_dir / f"f{idx:04d}.txt").write_bytes(b"1")
    big_gen = _preverify._tree_generations(big_dir, max_entries=1024)
    assert isinstance(big_gen, str) and len(big_gen) == 64


def test_retry_preverification_detects_in_place_rejected_result_edit(tmp_path):
    state = State(tmp_path / "state")
    ctx = engine.ExecContext(state, tmp_path / "run")
    leaf = {"path": "root/plan"}
    run = {"project": "demo", "node_states": {leaf["path"]: {"last_run_id": "attempt"}}}
    rejected = state.root / "runs" / "attempt.protocol" / "rejected-result.txt"
    rejected.parent.mkdir(parents=True)
    rejected.write_bytes(b'{"bad":}')
    before = _scheduler._retry_target_evidence_key(ctx, run, leaf)
    rejected.write_bytes(b'{"bad":} ')
    after = _scheduler._retry_target_evidence_key(ctx, run, leaf)
    assert before is not None and after is not None and before != after


def test_duplicate_leaf_completion_is_idempotent_until_conflicting_failure(tmp_path):
    run_dir = tmp_path / "autopilot" / "runs" / ("b" * 16)
    persistence.seed_run(run_dir)
    details = {"round": 1, "node": "root/a", "agent_run_id": "run1"}
    _events.append_event(run_dir, "leaf_dispatched", details)
    first = _events.append_event(run_dir, "leaf_completed", {**details, "elapsed_seconds": 5.0})
    replay = _events.append_event(run_dir, "leaf_completed", {**details, "elapsed_seconds": 9.0})
    assert first["seq"] == replay["seq"]
    _events.append_event(run_dir, "leaf_failed", details)
    _, _, _, conflict = _scheduler._current_round_leaf_tail(run_dir, 1, "root/a")
    assert conflict is True


def test_readonly_auto_accept_is_valid_only_for_observation(tmp_path):
    ro_run = {
        "schema_version": 1,
        "run_id": "ca11ab1eca11", "project": "p", "manifest_digest": "b" * 64, "round": 1, "status": "completed",
        "config": {"loop": {}}, "checkpoints": {"final_accept": {"mode": "auto"}}, "decision_history": [],
        "leaves": [{"path": "root/a", "short_path": "a", "role": "analyst", "readonly_safe": True}],
        "acceptance_report": {
            "schema_version": 1, "run_id": "ca11ab1eca11", "project": "p", "manifest_digest": "b" * 64,
            "round": 1, "verdict": "accepted", "all_reviews_approved": False, "review_verdicts": [], "review_provenance": [],
        },
    }
    ro_dir = tmp_path / "autopilot" / "runs" / "ca11ab1eca11"
    persistence.seed_run(ro_dir, ro_run, bindings={"run_id": ro_dir.name, "manifest_digest": ro_run["manifest_digest"]})
    src_obs, _, _ = _completion.verify_completed_final_decision(
        ro_dir, ro_run, leaves=ro_run["leaves"], verified_receipts=[],
        policy=_completion.ApprovalPolicy(observer=True),
    )
    assert src_obs == "auto_accept"
    with pytest.raises(ValueError, match="final acceptance"):
        _completion.verify_completed_final_decision(
            ro_dir, ro_run, leaves=ro_run["leaves"], verified_receipts=[],
        )


def test_exclusive_publish_with_220_byte_filename(tmp_path):
    long_name = "a" * 215 + ".json"
    long_path = tmp_path / long_name
    assets.write_atomic_bytes(long_path, b'{"long":true}\n', mode=0o600, exclusive=True)
    assert long_path.read_bytes() == b'{"long":true}\n'


@pytest.mark.skipif(os.name != "posix", reason="Hard-linked publication journal")
@pytest.mark.parametrize(("name", "payload", "linked_journal"), [
    ("ws-recover.receipt.json", b'{"recovered":true}\n', False),
    ("jcrash.json", b'{"j":1}\n', True),
])
def test_fixed_file_recovers_pending_publication(tmp_path, name, payload, linked_journal):
    root = tmp_path / "artifacts/workspace"
    root.mkdir(parents=True)
    target = root / name
    pending, journal, original = _publish_siblings(target)
    pending.write_bytes(payload)
    os.link(pending, target)
    identity = pending.lstat()
    record = {"schema_version": 1, "destination_name": name, "temp_name": pending.name,
              "st_dev": identity.st_dev, "st_ino": identity.st_ino}
    source = original if linked_journal else journal
    source.write_bytes(json.dumps(record, sort_keys=True, separators=(",", ":")).encode())
    if linked_journal:
        os.link(original, journal)
    assert journal.stat().st_nlink == (2 if linked_journal else 1)
    assert target.stat().st_nlink == 2
    if name == "ws-recover.receipt.json":
        with pytest.raises(ValueError, match="without hard links"):
            ws_seal.load_verified_round_capture(tmp_path, instance="root/develop", agent_run_id="recover")
        assert target.stat().st_nlink == 2 and pending.exists() and journal.exists()
    with assets.fixed_file(root, name, "recovered sidecar") as (stream, _):
        assert stream.read() == payload
    assert target.stat().st_nlink == 1
    assert not any(path.exists() for path in (pending, journal, original))


@pytest.mark.skipif(sys.platform == "win32", reason="Colon is reserved in Windows filenames")
def test_backup_restores_colon_filename(tmp_path):
    st_b = State(tmp_path / "bk-home")
    st_b.root.mkdir(parents=True, exist_ok=True)
    with st_b.connect():
        pass
    colon_file = st_b.root / "logs" / "12:30.txt"
    colon_file.parent.mkdir(parents=True)
    colon_file.write_text("colon-ok\n", encoding="utf-8")
    bk_dest = tmp_path / "bk-colon"
    backups.create(st_b.root, bk_dest, offline=True)
    st_b.root.rename(tmp_path / "bk-home-orig")
    backups.restore(st_b.root, bk_dest, offline=True)
    assert (st_b.root / "logs" / "12:30.txt").read_text(encoding="utf-8") == "colon-ok\n"


def test_sandbox_failure_preserves_git_and_evidence_on_readback(tmp_path, utf8_repo, monkeypatch):
    repo, head = utf8_repo
    run_dir = tmp_path / "un-run"
    run_dir.mkdir()
    drop = tmp_path / "un-drop"
    drop.mkdir()
    (drop / "proof.log").write_text("KEEP_ME\n", encoding="utf-8")
    monkeypatch.setattr(ws_sandbox, "probe_acceptance_host_sandbox", lambda *_a, **_kw: (False, "sandbox_unavailable: test"))
    receipt, _ = ws_capture.capture_round_evidence(
        run_dir, repo,
        ws_identity.CaptureRequest(
            round_num=1, instance="root/develop", agent_run_id="unhost01",
            baseline_head=head, round_start_head=head, evidence_drop_dir=drop, acceptance_command=_acceptance_spec(),
        ),
    )
    loaded, _ = ws_seal.load_verified_round_capture(
        run_dir, instance="root/develop", agent_run_id="unhost01", expected_round=1,
    )
    for record in (receipt, loaded):
        assert record["round_end_head"] == head
        assert record["git_status_ok"] is True
        assert record["git_observations_ok"] is True
        assert record["acceptance_check"]["executed"] is False
        assert record["acceptance_check"]["passed"] is False
        assert record["acceptance_check"]["reason"] == "sandbox_unavailable: test"
        assert record["evidence_paths"] == [f["path"] for f in record["captured_evidence_files"]] == ["proof.log"]


def test_tool_grant_change_invalidates_preverification(tmp_path):
    tl_state = State(tmp_path / "tl-state")
    tl_run_dir = tmp_path / "tl-run"
    tl_in = tl_run_dir / "inputs" / "op1"
    tl_in.mkdir(parents=True)
    (tl_in / "tool.json").write_text("{}", encoding="utf-8")
    (tl_run_dir / "tool-grant.json").write_text('{"g":1}', encoding="utf-8")
    tl_job = tl_state.root / "graph-jobs" / "op1"
    tl_job.mkdir(parents=True)
    (tl_job / "terminal.json").write_text('{"ok":1}', encoding="utf-8")
    tl_run = {
        "project": "p",
        "config": {"budget": {}},
        "node_states": {"root/tool": {"last_run_id": "op1", "tool_attempt": {"input_dir": str(tl_in), "agent_run_id": "op1"}}},
    }
    tl_leaf = {"path": "root/tool", "capability": "job.local", "depends_on": []}
    tk1 = _preverify._leaf_receipt_state_key(engine.ExecContext(tl_state, tl_run_dir), tl_run, tl_leaf)
    (tl_run_dir / "tool-grant.json").write_text('{"g":22}', encoding="utf-8")
    tk2 = _preverify._leaf_receipt_state_key(engine.ExecContext(tl_state, tl_run_dir), tl_run, tl_leaf)
    assert tk1 is not None and tk2 is not None and tk1 != tk2
    writer = {"path": "root/author", "depends_on": []}
    middle = {"path": "root/check", "depends_on": [writer["path"]]}
    tl_leaf["depends_on"] = [middle["path"]]
    tl_run["leaves"] = [writer, middle, tl_leaf]
    tl_run["node_states"][writer["path"]] = {"workspace_artifact": {"sha256": "a" * 64}}
    ctx = engine.ExecContext(tl_state, tl_run_dir)
    initial = _preverify._leaf_receipt_state_key(ctx, tl_run, tl_leaf)
    tl_run["node_states"][writer["path"]]["workspace_artifact"]["sha256"] = "b" * 64
    assert initial and _preverify._leaf_receipt_state_key(ctx, tl_run, tl_leaf) != initial


def test_empty_commit_materializes_for_isolated_acceptance(tmp_path):
    import subprocess

    repo, target = tmp_path / "repo", tmp_path / "isolated"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                    "commit", "--allow-empty", "-qm", "Empty tree"], cwd=repo, check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    ok, manifest, error = ws_objects._materialize_commit_readonly(repo, head, target, deadline=None, stop_requested=None)
    assert ok, error
    assert manifest == {} and not list(target.iterdir())


@pytest.mark.skipif(sys.platform != "linux", reason="Linux renameat2")
@pytest.mark.parametrize("directory", [False, True])
@pytest.mark.parametrize("existing", [False, True])
def test_exclusive_publication_on_nfs(tmp_path, monkeypatch, directory, existing):
    import ctypes
    from types import SimpleNamespace

    def unsupported(src_fd, source, dst_fd, dest, flags):
        assert src_fd == dst_fd == fd and (source, dest, flags) == (b"stage", b"target", 1)
        ctypes.set_errno(errno.EINVAL)
        return -1

    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **kw: SimpleNamespace(renameat2=unsupported))
    staged, destination = tmp_path / "stage", tmp_path / "target"
    if directory:
        staged.mkdir()
        (staged / "child").write_bytes(b"new")
    else:
        staged.write_bytes(b"new")
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        if existing:
            if directory:
                destination.mkdir()
            else:
                destination.write_bytes(b"original")
            before = destination.stat().st_ino
            with pytest.raises(FileExistsError) as error:
                assets.rename_exclusive(Path("stage"), Path("target"), dir_fd=fd)
            assert error.value.errno == errno.EEXIST
            assert destination.stat().st_ino == before and staged.exists()
            assert not list(destination.iterdir()) if directory else destination.read_bytes() == b"original"
        else:
            assets.rename_exclusive(Path("stage"), Path("target"), dir_fd=fd)
            assert not staged.exists()
            assert (destination / "child" if directory else destination).read_bytes() == b"new"
    finally:
        os.close(fd)
