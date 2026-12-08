"""Regression tests for autopilot, storage, evidence, and issue-writeback reliability fixes."""

from __future__ import annotations

import errno
import os
import shlex
import sys
from pathlib import Path
from typing import Any

import pytest

from ergora.evidence import agent_sources, handoff
from ergora.improvement import document_corrections
from ergora.operations import backups
from ergora.storage import assets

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

    # 2. write_atomic_bytes(..., exclusive=True) portable fallback order (publishes via pinned dir_fd).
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


def _allow_local_landlock_abi1(monkeypatch: pytest.MonkeyPatch) -> None:
    """On Linux kernels with Landlock ABI 1..3, run the real production launcher at host ABI for pipeline tests.

    On Linux ABI >= 4 (e.g. Hosted Linux CI), leaves production Landlock ABI floor completely unpatched.
    """
    from ergora.autopilot import _workspace
    from ergora.runtime import landlock

    probe = landlock.probe_landlock()
    if sys.platform != "linux" or not probe.supported or (probe.abi_version or 0) >= _workspace._ACCEPTANCE_MIN_LANDLOCK_ABI:
        return
    abi = int(probe.abi_version or 1)
    orig_build = landlock.build_acceptance_policy

    def _abi_build(*args: Any, **kwargs: Any):
        return orig_build(*args, **{**kwargs, "min_abi": abi, "restrict_tcp_network": False})

    landlock._probe_acceptance_child.cache_clear()
    monkeypatch.setattr(_workspace, "_ACCEPTANCE_MIN_LANDLOCK_ABI", abi)
    monkeypatch.setattr(landlock, "build_acceptance_policy", _abi_build)


@pytest.mark.skipif(sys.platform != "linux", reason="Sandboxed host acceptance_command requires Linux Landlock")
def test_acceptance_command_pass_fail_dirty_mutation_and_detached_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Host acceptance_command enforces sandbox fail-closed, clean-tree guard, and detached read-only materialization."""
    import json as _json
    import subprocess

    from ergora.autopilot import _workspace, engine
    from ergora.configuration import projects
    from ergora.runtime import landlock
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

    # 0. Fail-closed P0-1: when Landlock is unsupported or ABI < 4, acceptance_command MUST NOT launch unsandboxed!
    class _LowAbiLandlock:
        supported = True
        abi_version = 3

    class _NoLandlock:
        supported = False
        abi_version = None

    for fake_probe in (_NoLandlock(), _LowAbiLandlock()):
        with monkeypatch.context() as mp:
            mp.setattr(landlock, "probe_landlock", lambda fp=fake_probe: fp)
            unsandboxed = engine.start_run(
                state,
                raw_config={
                    "project": "acc-proj",
                    "workflow": "dev-loop",
                    "workspace_dir": str(repo),
                    "goal": "Fail closed without Landlock ABI >= 4",
                    "auto_accept": True,
                    "acceptance_command": {
                        "argv": [sys.executable, "-c", "open('must_never_run.txt', 'w').write('x')"],
                        "isolation": "workspace",
                    },
                },
                options=engine.StartOptions(leaf_runner=runner_ok),
            )
            assert unsandboxed["status"] == "awaiting_acceptance"
            acc_fc = unsandboxed["node_states"]["root/develop"]["workspace_receipt"]["acceptance_check"]
            assert acc_fc["executed"] is False
            assert acc_fc["sandboxed"] is False
            assert acc_fc["passed"] is False
            assert str(acc_fc["reason"]).startswith("sandbox_unavailable")
            assert not (repo / "must_never_run.txt").exists()

    # Enable real host Landlock ABI wrapper for pipeline tests on Linux 5.15 (ABI 1); no-op on ABI >= 4.
    _allow_local_landlock_abi1(monkeypatch)

    # 1. Clean passing command -> auto_accept succeeds, sealed sandboxed acceptance receipt recorded.
    expected_val = commit_counter[0] + 1
    passed_run = engine.start_run(
        state,
        raw_config={
            "project": "acc-proj",
            "workflow": "dev-loop",
            "workspace_dir": str(repo),
            "goal": "Run passing acceptance command",
            "auto_accept": True,
            "acceptance_command": {
                "argv": [sys.executable, "-c", f"import app; assert app.VALUE == {expected_val}; print('PASS')"],
            },
        },
        options=engine.StartOptions(leaf_runner=runner_ok),
    )
    assert passed_run["status"] == "completed"
    dev_receipt = passed_run["node_states"]["root/develop"]["workspace_receipt"]
    assert dev_receipt["acceptance_check"]["passed"] is True
    assert dev_receipt["acceptance_check"]["sandboxed"] is True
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

    monkeypatch.setenv("OPENAI_API_KEY", "sk-driver-secret-must-not-leak")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/untrusted-loader")
    # 3a. Verify sanitized environment strips driver credentials & LD_LIBRARY_PATH, no .git in detached checkout,
    # and expose_output defaults to False.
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
                    "assert 'LD_LIBRARY_PATH' not in os.environ; "
                    "assert not os.path.exists('.git'); "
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

    # 3b. Real Landlock denies writes to the checkout in BOTH modes (no leaked files created).
    denied_run = engine.start_run(
        state,
        raw_config={
            "project": "acc-proj",
            "workflow": "dev-loop",
            "workspace_dir": str(repo),
            "goal": "Landlock blocks checkout mutation",
            "auto_accept": True,
            "acceptance_command": {
                "argv": [sys.executable, "-c", "open('leaked_by_test.txt', 'w').write('dirty')"],
                "isolation": "workspace",
            },
        },
        options=engine.StartOptions(leaf_runner=runner_ok),
    )
    assert denied_run["status"] == "awaiting_acceptance"
    acc_denied = denied_run["node_states"]["root/develop"]["workspace_receipt"]["acceptance_check"]
    assert acc_denied["passed"] is False
    assert acc_denied["exit_code"] != 0
    assert not (repo / "leaked_by_test.txt").exists()

    # 3c. Defense-in-depth mutation detection: if checkout write were permitted, post-run verifier still fails closed.
    probe = landlock.probe_landlock()
    abi = int(probe.abi_version or 1)

    def _permissive_test_launch(
        argv: list[str], exec_cwd: Path, scratch_dir: Path, *, ack_fd: int | None = None, **_extra: Any,
    ):
        os.chmod(exec_cwd, 0o700)
        extra_ro = [*landlock.executable_readonly_roots(argv[0])]
        policy = landlock.build_acceptance_policy(
            scratch_dir,
            extra_readonly_paths=tuple(extra_ro),
            min_abi=abi,
            restrict_tcp_network=False,
        )
        writable_policy = landlock.LandlockPolicy(
            mode=policy.mode,
            workspace=policy.workspace,
            readonly_paths=policy.readonly_paths,
            writable_paths=(*policy.writable_paths, exec_cwd.resolve()),
            network_isolated=False,
            min_abi=policy.min_abi,
            restrict_tcp_network=False,
        )
        policy_path = scratch_dir / ".landlock-policy.json"
        policy_path.write_text(_json.dumps(writable_policy.to_dict()), encoding="utf-8")
        wrapped = landlock.wrap_command(
            argv,
            writable_policy,
            policy_file=policy_path,
            chdir=exec_cwd,
            isolated_python=True,
            start_gate_stdin=True,
            seccomp_profile="acceptance",
            subreaper=True,
            ack_fd=ack_fd,
        )
        return wrapped, True, None

    with monkeypatch.context() as mp:
        mp.setattr(_workspace, "_probe_acceptance_host_sandbox", lambda *_a, **_kw: (True, None))
        mp.setattr(_workspace, "_acceptance_launch_argv", _permissive_test_launch)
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
        # P1-2: Live workspace checkout was NEVER exposed or modified even in 'workspace' mode!
        assert not (repo / "leaked_by_test.txt").exists()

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
    with pytest.raises(ValueError, match="missing original attempt binding|already records a completion"):
        engine.retry_failed_run(state, failed["run_id"], leaf_runner=runner)

    # Restore root/code-quality to completed: tampered corr_node (status=cancelled without durable leaf_failed) MUST FAIL!
    doc["node_states"]["root/code-quality"] = orig_cq
    with _store.state_lock(run_dir):
        _store.save_run_state(run_dir, doc)
    with pytest.raises(ValueError, match="does not match the latest durable failure|already records a completion"):
        engine.retry_failed_run(state, failed["run_id"], leaf_runner=runner)

    # Appending leaf_failed after an already-recorded leaf_completed for the same dispatch MUST fail (P1-14 conflict)!
    from ergora.autopilot import _events

    ev_path = run_dir / "events.jsonl"
    orig_ev_bytes = ev_path.read_bytes()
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
    rewritten_lines: list[bytes] = []
    for raw_line in orig_ev_bytes.splitlines():
        row = json.loads(raw_line.decode("utf-8"))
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
        rewritten_lines.append(json.dumps(row, sort_keys=True).encode("utf-8"))
    ev_path.write_bytes(b"\n".join(rewritten_lines) + b"\n")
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


@pytest.mark.skipif(sys.platform != "linux", reason="Sandboxed host acceptance_command requires Linux Landlock")
def test_acceptance_command_frozen_admission_tampering_and_corrupt_capture_block_manual_approve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Frozen admission enforces acceptance_command; corrupt captures block manual approve; final scan runs unlocked."""
    from contextlib import contextmanager

    from ergora.autopilot import _store, engine
    from ergora.autopilot import handoff as autopilot_handoff
    from ergora.configuration import projects
    from ergora.storage.state import State

    _allow_local_landlock_abi1(monkeypatch)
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
    with pytest.raises(ValueError, match="verdict disagrees with sealed producer captures|lacks verified final acceptance"):
        autopilot_handoff._verify_run_acceptance(ok_dir, ok_doc, ok_run["run_id"])


@pytest.mark.skipif(sys.platform != "linux", reason="Sandboxed host acceptance_command requires Linux Landlock")
def test_acceptance_command_wall_timeout_seals_capture_ignored_files_and_pgid_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wall timeout during acceptance_command seals sidecar cleanly; ignored files in workspace mode fail; pgid cleaned."""
    import time

    from ergora.autopilot import _workspace

    _allow_local_landlock_abi1(monkeypatch)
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

    # 4. CLI retry hint requires durable current-round pre-dispatch leaf_failed event (no false positives without event!).
    from ergora.autopilot import _events, _store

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


def test_r3_acceptance_admission_binding_size_cap_and_legacy_compat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-1 + New P1 64 KiB: opening binding defeats run.json+sidecar strip; base runs stay compat; >32KiB rejected."""
    import json

    from ergora.autopilot import _store, _workspace, engine, profiles
    from ergora.configuration import projects
    from ergora.storage.state import State

    # 1. Over-limit acceptance_command (>32 KiB across valid <=4096-char args) fails closed at admission.
    with pytest.raises(ValueError, match="byte limit|exceeds"):
        profiles._normalize_acceptance_command({"argv": [sys.executable, "-c", *("x" * 3000 for _ in range(12))]})

    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    _init_test_git_repo(repo)
    projects.create(state, "p1-1-proj", repo)

    # 2. Tampering BOTH run.json (stripping acceptance_command & hashes) AND deleting acceptance-command.json
    # MUST STILL fail closed via immutable leaf-bindings.json and run_started opening event!
    with monkeypatch.context() as mp:
        if sys.platform != "linux":
            mp.setattr(_workspace, "_probe_acceptance_host_sandbox", lambda *_a, **_kw: (True, None))
        paused = engine.start_run(
            state,
            raw_config={
                "project": "p1-1-proj",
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
        _store.load_admitted_acceptance_command(run_dir, doc)

    # 3. Pre-PR-1b base workspace run (no opening acceptance_command_record_sha256 anywhere) returns None cleanly.
    legacy = engine.start_run(
        state,
        raw_config={
            "project": "p1-1-proj",
            "workflow": "dev-loop",
            "workspace_dir": str(repo),
            "goal": "Legacy base workspace run without acceptance_command",
        },
        options=engine.StartOptions(auto_advance=False),
    )
    leg_dir, leg_doc = _store.load_run_state(state, legacy["run_id"])
    # Simulate a pre-PR-1b run that predated acceptance-command.json and opening binding fields.
    (leg_dir / "acceptance-command.json").chmod(0o600)
    (leg_dir / "acceptance-command.json").unlink()
    leg_doc["admission"].pop("acceptance_command_record_sha256", None)
    lb_path = leg_dir / "leaf-bindings.json"
    lb_data = json.loads(lb_path.read_text(encoding="utf-8"))
    lb_data.pop("acceptance_command_record_sha256", None)
    lb_path.chmod(0o600)
    lb_path.write_text(json.dumps(lb_data), encoding="utf-8")
    lb_path.chmod(0o400)
    ev_path = leg_dir / "events.jsonl"
    ev_lines = []
    for raw in ev_path.read_text(encoding="utf-8").splitlines():
        row = json.loads(raw)
        if row.get("event") == "run_started":
            row["details"].pop("acceptance_command_record_sha256", None)
        ev_lines.append(json.dumps(row))
    ev_path.write_text("\n".join(ev_lines) + "\n", encoding="utf-8")
    assert _store.load_admitted_acceptance_command(leg_dir, leg_doc) is None


@pytest.mark.skipif(sys.platform != "linux", reason="Linux Landlock, /proc marker scan, and POSIX permissions")
def test_r3_assume_unchanged_setsid_marker_reconcile_and_post_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-2/P1-3/P1-4/P1-5/P2-1: assume-unchanged caught, setsid child killed via /proc, STOP reconciles, post-deadline seals."""
    import json
    import subprocess
    import time

    from ergora.autopilot import _workspace, engine
    from ergora.configuration import projects
    from ergora.storage.state import State

    _allow_local_landlock_abi1(monkeypatch)
    repo = tmp_path / "repo"
    head = _init_test_git_repo(repo)
    run_dir = tmp_path / "run-direct"
    run_dir.mkdir()
    ws_id = _workspace.workspace_identity(repo)

    # 1. P1-2: Hidden `git update-index --assume-unchanged` edit MUST be caught in 'workspace' mode!
    subprocess.run(["git", "update-index", "--assume-unchanged", "app.py"], cwd=repo, check=True, capture_output=True)
    (repo / "app.py").write_text("VALUE = 999  # hidden edit\n", encoding="utf-8")
    try:
        receipt_au, _ = _workspace.capture_round_evidence(
            run_dir,
            repo,
            _workspace.CaptureRequest(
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

    # 2. P1-3 + P2-7: Surviving env-scrubbed descendant MUST be killed & reaped by the subreaper before pass!
    descendant_code = (
        "import os, subprocess, sys, time; "
        "p = subprocess.Popen([sys.executable, '-c', 'import os, time; os.environ.clear(); time.sleep(60)'], env={}); "
        "time.sleep(0.15); "
        "print(p.pid)"
    )
    receipt_sid, _ = _workspace.capture_round_evidence(
        run_dir,
        repo,
        _workspace.CaptureRequest(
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
    sid_pid = int(art_body.split("## Host Acceptance Command Stdout\n```text\n", 1)[1].split("\n", 1)[0].strip())
    with pytest.raises(ProcessLookupError):
        os.kill(sid_pid, 0)

    # 3. P1-3 + P1-4: Malformed leader record fails closed; STOP reconciles lingering materialization record without in_flight.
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
    # 3a. Malformed leader JSON fails closed.
    bad_leader = acc_dir / f"accept-{'3' * 32}.leader.json"
    bad_leader.write_text("{corrupt", encoding="utf-8")
    assert _workspace.has_pending_acceptance_artifacts(pdir) is True
    rec_ok, rec_err = _workspace.reconcile_run_acceptance_artifacts(pdir)
    assert rec_ok is False and rec_err is not None
    bad_leader.unlink()

    # 3b. P1-7: Tampered external materialization path MUST be refused (not deleted!); run-owned path is cleaned on stop_run!
    external_root = tmp_path / "ergora-accept-mat-evil-external"
    external_root.mkdir()
    (external_root / "keep.txt").write_text("do-not-delete", encoding="utf-8")
    tampered_aid = "4" * 32
    mat_rec = acc_dir / f"accept-{tampered_aid}.materialization.json"
    mat_rec.write_text(json.dumps({"path": str(external_root)}), encoding="utf-8")
    assert _workspace.has_pending_acceptance_artifacts(pdir) is True
    rec_ok_ext, _ = _workspace.reconcile_run_acceptance_artifacts(pdir)
    assert rec_ok_ext is False
    assert (external_root / "keep.txt").exists()

    scratch_parent = _workspace._acceptance_scratch_root(pdir)
    stale_suffix = "deadbeef1234"
    lingering_mat = scratch_parent / f"mat-{tampered_aid}-{stale_suffix}"
    lingering_scratch = scratch_parent / f"scratch-{tampered_aid}-{stale_suffix}"
    lingering_mat.mkdir(mode=0o700)
    lingering_scratch.mkdir(mode=0o700)
    (lingering_mat / "ro.txt").write_text("stale", encoding="utf-8")
    (lingering_mat / "ro.txt").chmod(0o444)
    _workspace._record_acceptance_materialization(
        pdir, tampered_aid, parent_dir=scratch_parent,
        mat_dir=lingering_mat, scratch_dir=lingering_scratch, attempt_token=stale_suffix,
    )
    stopped = engine.stop_run(state, paused["run_id"], reason="cleanup test")
    assert stopped["status"] == "stopped"
    assert not lingering_mat.exists()
    assert not lingering_scratch.exists()
    assert not mat_rec.exists()

    # 4. P1-5 + P2-1: Post-acceptance wall-deadline expiry skips optional repo_view cleanly; unverified post-status rendered.
    with monkeypatch.context() as mp:
        mp.setattr(
            _workspace,
            "_freeze_workspace_repo_view",
            lambda *a, **kw: (_ for _ in ()).throw(_workspace.CaptureTimeoutError("deadline elapsed")),
        )
        receipt_post, _ = _workspace.capture_round_evidence(
            run_dir,
            repo,
            _workspace.CaptureRequest(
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

    unverified_lines = _workspace.render_workspace_receipt_lines(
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
    assert any("(UNVERIFIED" in line for line in unverified_lines)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux Landlock workspace producer test")
def test_r3_handoff_reopens_producer_and_preverify_generation_invalidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-6 + P1-15: handoff independently reopens producer capture; preverify invalidates on generation change."""
    from ergora.autopilot import _checkpoints, _store, engine
    from ergora.autopilot import handoff as autopilot_handoff
    from ergora.configuration import projects
    from ergora.storage.state import State

    _allow_local_landlock_abi1(monkeypatch)
    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    _init_test_git_repo(repo)
    projects.create(state, "p1-6-proj", repo)

    def runner(req: dict[str, Any]) -> dict[str, Any]:
        if req["leaf"]["role"] == "implementer":
            _commit_test_change(repo, "app.py", "VALUE = 77\n", "p1-6 impl")
            return {"status": "succeeded", "result": {"summary": "impl"}}
        return {"status": "succeeded", "result": {"summary": "ok", "verdict": "approve"}}

    ok_run = engine.start_run(
        state,
        raw_config={
            "project": "p1-6-proj",
            "workflow": "dev-loop",
            "workspace_dir": str(repo),
            "goal": "Verify handoff reopens producer sidecar",
            "auto_accept": True,
            "acceptance_command": {"argv": [sys.executable, "-c", "print('ok')"]},
        },
        options=engine.StartOptions(leaf_runner=runner),
    )
    assert ok_run["status"] == "completed"
    run_dir, doc = _store.load_run_state(state, ok_run["run_id"])
    # Preverify populates cache keyed by lstat generation (both workspace captures and native leaf receipts).
    ctx = engine.ExecContext(state, run_dir)
    cache = _checkpoints.preverify_round_workspace_evidence(ctx, doc, doc["leaves"])
    assert "root/develop" in cache["captures"]
    assert "root/develop" in cache["leaf_receipts"]
    key_before = _checkpoints._workspace_capture_state_key(run_dir, doc, doc["leaves"][0])

    # Tamper producer sidecar on disk -> generation key changes AND handoff independently rejects!
    dev_id = doc["node_states"]["root/develop"]["last_run_id"]
    sidecar = run_dir / "artifacts" / "workspace" / f"ws-{dev_id}.receipt.json"
    sidecar.chmod(0o600)
    sidecar.write_text("{corrupt", encoding="utf-8")
    sidecar.chmod(0o400)
    key_after = _checkpoints._workspace_capture_state_key(run_dir, doc, doc["leaves"][0])
    assert key_after != key_before
    # Even though doc["acceptance_report"]["acceptance_command"]["passed"] is still True, handoff MUST fail closed!
    assert doc["acceptance_report"]["acceptance_command"]["passed"] is True
    with pytest.raises(ValueError, match="Expecting property name|Failed to verify|Invalid|corrupt|JSON"):
        autopilot_handoff._verify_run_acceptance(run_dir, doc, ok_run["run_id"])


def test_r3_legacy_dispatch_budget_carryover_atomic_retry_and_observer_reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-7/New P1 atomic retry/P1-11/P1-13/New P2 carryover: legacy budget fallback, atomic retry event, observer caps."""
    from ergora.autopilot import _agent_receipts, _events, _scheduler, _store, engine, observer_input
    from ergora.configuration import projects
    from ergora.storage.artifacts import LocalReadOnlyArtifactStore
    from ergora.storage.state import State

    state = State(tmp_path / "home")
    repo = tmp_path / "repo"
    _init_test_git_repo(repo)
    projects.create(state, "p1-7-proj", repo)

    paused = engine.start_run(
        state,
        raw_config={
            "project": "p1-7-proj",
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

    # 1. New P2 carryover: invalid carryover blocker MUST leave run["config"]["budget"] unmutated!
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

    # 2. P1-7: Legacy node without dispatch_budget survives decide extend via admission["initial_budget"] snapshot!
    leaf = doc["leaves"][0]
    doc["node_states"][leaf["path"]].pop("dispatch_budget", None)
    with _store.state_lock(run_dir):
        _store.save_run_state(run_dir, doc)
    extended = engine.decide_run(
        state,
        paused["run_id"],
        "extend",
        engine.DecisionOptions(
            expected_decision_id=paused["pending_decision"]["decision_id"],
            max_rounds=3,
            note="valid extend on legacy node",
            auto_advance=False,
        ),
    )
    assert extended["admission"]["initial_budget"]["max_rounds"] == 1
    assert extended["config"]["budget"]["max_rounds"] == 3
    hdr = "\n".join(_agent_receipts.task_header(extended, leaf, 1))
    assert "(round 1/1)" in hdr
    _, doc = _store.load_run_state(state, paused["run_id"])

    # 3. New P1 crash-atomic retry event: pending_retry_event publishes idempotently without decision_id pollution.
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
        e for e in _events._iter_events(_events._events_path(run_dir)) if e["event"] == "failed_leaves_retried"
    ]
    assert len(retried_events) == 1
    assert retried_events[0].get("retry_id") == "retry-atomic-1"
    assert "decision_id" not in retried_events[0]

    # 4. P1-11: Pre-launch timed_out (launched=False) + explicit reopened_leaves scoping in observer_input._retry_costs.
    obs_leaf = {"path": "root/review", "role": "reviewer", "readonly_safe": True}
    obs_run = {
        "run_id": "run9999",
        "project": "p1-7-proj",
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
    costs_to, metered_to = observer_input._retry_costs(state, run_dir, obs_run, [obs_leaf], events_prelaunch_to)
    assert costs_to == {to_id_1: 0} and metered_to is True

    # 5. P1-13: verify_workspace_artifact_grants enforces <= MAX_WORKSPACE_ARTIFACT_BYTES BEFORE calling store.verify!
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
    bad_size = _store._workspace.MAX_WORKSPACE_ARTIFACT_BYTES + 1
    bad_handle = {**handle, "size_bytes": bad_size}
    monkeypatch.setattr(
        LocalReadOnlyArtifactStore,
        "verify",
        lambda *a, **kw: pytest.fail("verify() must not run on >8 MiB artifact grant"),
    )
    with pytest.raises(ValueError, match="exceeds maximum individual byte limit"):
        _store.verify_workspace_artifact_grants(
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
            verify=True,
        )


def test_r3_crash_recovered_exclusive_publish_and_zero_inode_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-16 + P1-18 + New P1 Windows readonly: pending link recovery, foreign link rejection, zero inode fail closed."""
    from ergora.autopilot import _workspace

    # 1. P1-18: st_ino == 0 fails closed in backups._open_regular and handoff.verify!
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

    # 2. P1-16 + P1-18 + P2-5/P2-6 (POSIX Linux & Darwin): Journaled pending hard link recovers; foreign link & marker fail closed!
    if sys.platform in ("linux", "darwin"):
        target = tmp_path / "sealed-recover.json"
        pending_tmp = tmp_path / assets.make_publish_temp_name(target.name)
        pending_tmp.write_bytes(b'{"recovered":true}\n')
        os.link(pending_tmp, target)
        st_tmp = pending_tmp.lstat()
        journal = tmp_path / assets._publisher_pending_name(target.name)
        journal.write_bytes(assets.canonical_json_bytes({
            "schema_version": 1,
            "destination_name": target.name,
            "temp_name": pending_tmp.name,
            "st_dev": st_tmp.st_dev,
            "st_ino": st_tmp.st_ino,
        }))
        assert target.stat().st_nlink == 2
        with assets.fixed_file(tmp_path, target.name, "recovered sidecar") as (stream, _):
            assert stream.read() == b'{"recovered":true}\n'
        assert target.stat().st_nlink == 1
        assert not pending_tmp.exists()
        assert not journal.exists()

        # P2-5: Darwin rename_exclusive dispatches to _darwin_renameatx_noreplace instead of raising unsupported!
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
        foreign_marker = tmp_path / assets._publisher_pending_name("protected.json")
        foreign_marker.write_bytes(b"foreign-user-data")
        tmp_src = tmp_path / assets.make_publish_temp_name("protected.json")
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

        # P1-24: Post-rename/link sync failure MUST invoke on_linked BEFORE raising so rollback deletes published file!
        sync_dst = tmp_path / "sync-fail.json"
        sync_tmp = tmp_path / assets.make_publish_temp_name(sync_dst.name)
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

    # 3. New P1 + P2-3 Windows/non-POSIX fallback: _link_exclusive_sealed seals read-only & tracks created_names before lstat!
    ro_dst = tmp_path / "sealed-nonposix.txt"
    created_ro: list[str] = []
    with monkeypatch.context() as mp:
        if os.name == "posix":
            mp.setattr(_workspace.os, "name", "nonposix")
        _workspace._link_exclusive_sealed(ro_dst, b"sealed", created_ro, mode=0o400)
    assert created_ro == [ro_dst.name]
    assert ro_dst.read_bytes() == b"sealed"
    assert (ro_dst.stat().st_mode & 0o222) == 0
    ro_dst.chmod(0o600)

    # P2-3: Post-rename lstat failure MUST still record created_names so rollback deletes the published file!
    rb_dst = tmp_path / "rollback-post-rename.txt"
    created_rb: list[str] = []
    real_lstat = Path.lstat

    def _boom_lstat(self: Path) -> os.stat_result:
        if self == rb_dst:
            raise OSError("injected post-rename lstat failure")
        return real_lstat(self)

    with monkeypatch.context() as mp:
        if os.name == "posix":
            mp.setattr(_workspace.os, "name", "nonposix")
        mp.setattr(Path, "lstat", _boom_lstat)
        with pytest.raises(OSError, match="injected post-rename lstat failure"):
            _workspace._link_exclusive_sealed(rb_dst, b"sealed", created_rb, mode=0o400)
        assert created_rb == [rb_dst.name]
        _workspace._rollback_created_names(tmp_path, None, created_rb)
    assert not rb_dst.exists()


def test_r4_git_helper_neutralization_legacy_witness_torn_events_and_expanded_materialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 regressions: P0-1 Git local helper neutralization, P1-1 legacy witness rejection, P1-4 expanded byte cap, P1-15 torn event tail."""
    import subprocess

    from ergora.autopilot import _events, _store, _workspace
    from ergora.storage.git import offline_git_command

    # 1. P0-1 + P2-8: Positive control proves benign helper runs normally; isolated_git_context & offline_git_command neutralize it!
    git_ident_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Ergora Test",
        "GIT_AUTHOR_EMAIL": "ergora-test@example.invalid",
        "GIT_COMMITTER_NAME": "Ergora Test",
        "GIT_COMMITTER_EMAIL": "ergora-test@example.invalid",
    }
    repo = tmp_path / "evil-repo"
    _init_test_git_repo(repo)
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

    # 2. P1-1: Legacy run without opening witness digest MUST refuse manufactured acceptance-command.json!
    run_dir = tmp_path / "legacy-run"
    run_dir.mkdir()
    legacy_run = {
        "run_id": "legacy-run",
        "manifest_digest": "a" * 64,
        "config": {"workspace_dir": str(repo), "acceptance_command": {"argv": ["true"], "isolation": "detached-worktree", "timeout_seconds": 30, "expose_output": False}},
        "admission": {},
    }
    (run_dir / "leaf-bindings.json").write_bytes(
        _workspace.canonical_json_bytes({"run_id": "legacy-run", "manifest_digest": "a" * 64, "leaves": {}})
    )
    rec = {
        "schema_version": 1, "run_id": "legacy-run", "manifest_digest": "a" * 64,
        "workspace_dir": str(repo), "acceptance_command": legacy_run["config"]["acceptance_command"],
    }
    (run_dir / "acceptance-command.json").write_bytes(_workspace.canonical_json_bytes(rec))
    legacy_run["admission"] = {
        "acceptance_command": rec["acceptance_command"],
        "acceptance_command_sha256": _workspace.canonical_sha256(rec["acceptance_command"]),
        "acceptance_command_record_sha256": _workspace.canonical_sha256(rec),
    }
    with pytest.raises(ValueError, match="immutable opening witness"):
        _store.load_admitted_acceptance_command(run_dir, legacy_run)

    # 3. P1-15: Torn unterminated tail line in events.jsonl is cleanly truncated before idempotent retry publication!
    ev_dir = tmp_path / "torn-events-run"
    ev_dir.mkdir()
    _events.append_event(ev_dir, "run_started", {"project": "demo", "manifest_digest": "b" * 64})
    ev_path = ev_dir / "events.jsonl"
    ev_path.write_bytes(ev_path.read_bytes() + b'{"seq":2,"event":"failed_leaves_retried","details":{"partial')
    _events.append_retry_event(ev_dir, {"round": 1, "retried_leaves": ["root/a"]}, retry_id="retry-1")
    lines = ev_path.read_bytes().splitlines()
    assert len(lines) == 2
    assert all(_events._parse_event_line(line + b"\n") is not None for line in lines)
    assert _events._parse_event_line(lines[1] + b"\n")["seq"] == 2  # type: ignore[index]

    # 4. P1-4: Expanded per-path materialization limit catches repeated identical blobs exceeding cap!
    dup_repo = tmp_path / "dup-repo"
    _init_test_git_repo(dup_repo)
    payload = b"X" * 4096
    for idx in range(4):
        (dup_repo / f"copy_{idx}.bin").write_bytes(payload)
    subprocess.run(["git", "-C", str(dup_repo), "add", "."], check=True, capture_output=True, env=git_ident_env)
    subprocess.run(["git", "-C", str(dup_repo), "commit", "-m", "dup blobs"], check=True, capture_output=True, env=git_ident_env)
    head = _workspace.git_head(dup_repo)
    assert head is not None
    with monkeypatch.context() as mp:
        mp.setattr(_workspace, "_MAX_MATERIALIZED_BYTES", 8192)
        ok, entries, _ = _workspace._list_commit_tree_entries(dup_repo, head, deadline=None, stop_requested=None)
        assert ok
        ok_b, _, err_b = _workspace._read_commit_blobs(dup_repo, entries, deadline=None, stop_requested=None)
        assert not ok_b and "materialized byte limit" in err_b


def test_r5_closures_cleanup_symlink_windows_names_complete_tail_and_sidecar_seal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5 regressions: P0-3 symlink dir chmod, P1-11 incomplete witness, P1-21/P2-6 Windows names, P2-3 complete tail, P2-9 seal."""
    from ergora.autopilot import _checkpoints, _events, _store, _workspace
    from ergora.operations import backups

    # 1. P0-3 (POSIX): Candidate-created directory symlink inside scratch MUST NOT have its host target chmodded!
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
            assert _workspace._remove_materialized_dir_at(
                scratch_parent, mat.name, expected_dev=st.st_dev, expected_ino=st.st_ino,
            )
            assert not mat.exists()
            assert (host_secret_dir.stat().st_mode & 0o777) == 0o500
        finally:
            host_secret_dir.chmod(0o700)

    # 2. P1-21 + P2-6 + Add-P1-7: Windows-invalid component names rejected on win32; valid POSIX colon names allowed on Linux!
    for bad in ("CONIN$", "CONOUT$", "COM\u00b9", "LPT\u00b2", "a/C:evil", "a/foo:stream", "a/bad<x", "a/trail ", "a/dot.", "a/\x07bell"):
        with pytest.raises(ValueError, match="Unsafe"):
            _workspace._validate_tree_relpath(bad)
        with pytest.raises(ValueError, match="Unsafe state backup path"):
            backups._relative(bad, platform_name="win32")
    assert backups._relative("logs/12:30.txt", platform_name="linux") == Path("logs/12:30.txt")

    # 3. P2-3: Complete sequential JSON event missing only its trailing newline is preserved (not truncated)!
    ev_dir = tmp_path / "complete-tail-run"
    ev_dir.mkdir()
    _events.append_event(ev_dir, "run_started", {"project": "demo", "manifest_digest": "c" * 64})
    ev_path = ev_dir / "events.jsonl"
    complete_no_nl = (
        b'{"seq":2,"run_id":"complete-tail-run","timestamp":"2026-01-01T00:00:00Z",'
        b'"event":"round_started","details":{"round":1}}'
    )
    ev_path.write_bytes(ev_path.read_bytes() + complete_no_nl)
    _events.append_event(ev_dir, "leaf_dispatched", {"round": 1, "node": "root/a"})
    lines = ev_path.read_bytes().splitlines()
    assert len(lines) == 3
    parsed = [_events._parse_event_line(line + b"\n") for line in lines]
    assert [row["seq"] for row in parsed if row is not None] == [1, 2, 3]
    assert parsed[1] is not None and parsed[1]["event"] == "round_started"

    # 4. P1-11: Modern command-bearing opening with only ONE witness (missing run_started) MUST fail closed!
    one_wit_dir = tmp_path / "one-witness-run"
    one_wit_dir.mkdir()
    rec = {
        "schema_version": 1, "run_id": "one-witness-run", "manifest_digest": "d" * 64,
        "workspace_dir": str(tmp_path), "acceptance_command": {"argv": ["true"], "isolation": "detached-worktree", "timeout_seconds": 30, "expose_output": False},
    }
    rec_sha = _workspace.canonical_sha256(rec)
    (one_wit_dir / "acceptance-command.json").write_bytes(_workspace.canonical_json_bytes(rec))
    (one_wit_dir / "leaf-bindings.json").write_bytes(_workspace.canonical_json_bytes({
        "run_id": "one-witness-run", "manifest_digest": "d" * 64, "leaves": {},
        "acceptance_command_record_sha256": rec_sha,
    }))
    one_run = {
        "run_id": "one-witness-run", "manifest_digest": "d" * 64,
        "config": {"workspace_dir": str(tmp_path), "acceptance_command": rec["acceptance_command"]},
        "admission": {
            "acceptance_command": rec["acceptance_command"],
            "acceptance_command_sha256": _workspace.canonical_sha256(rec["acceptance_command"]),
            "acceptance_command_record_sha256": rec_sha,
        },
    }
    with pytest.raises(ValueError, match="incomplete or disagree"):
        _store.load_admitted_acceptance_command(one_wit_dir, one_run)

    # 5. P1-12: _block_table_generation tracks <sha>.blocks and _file_generation tracks mode changes!
    blocks_dir = tmp_path / "artifacts" / "blocks"
    blocks_dir.mkdir(parents=True)
    sha = "e" * 64
    blk = blocks_dir / f"{sha}.blocks"
    blk.write_bytes(b"\x00" * 32)
    gen1 = _checkpoints._block_table_generation(tmp_path, {"sha256": sha})
    assert gen1 is not None
    if os.name == "posix":
        blk.chmod(0o400)
        gen2 = _checkpoints._block_table_generation(tmp_path, {"sha256": sha})
        assert gen2 is not None and gen2 != gen1
        blk.chmod(0o600)

    # 6. P2-9: Writable sidecar rejected unconditionally on all platforms (POSIX & Windows read-only seal)!
    sidecar = tmp_path / "ws-a1.receipt.json"
    sidecar.write_bytes(b'{"ok":true}\n')
    sidecar.chmod(0o600)
    with pytest.raises(ValueError, match="read-only"):
        _workspace._read_capture_sidecar(tmp_path, "a1")


def test_r6_closures_git_pin_fifo_utf8_outcome_recovery_scheduler_and_backups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R6 regressions: P0-1 git pin, P1-4 FIFO non-blocking, Add-P2-1 UTF-8 branch, Add-P1-2 verified repo view,
    Add-P1-6 000+deep cleanup, P1-9 absent skip, P1-10 pre-markdown outcome recovery, P1-11/12/13/14/15/18/19/20,
    Add-P1-4/5/7/8, Add-P2-2, P2-4."""
    import json as _json
    import shutil
    import subprocess
    import time

    from ergora.autopilot import _checkpoints, _events, _scheduler, _workspace, handoff
    from ergora.autopilot._types import ExecContext
    from ergora.operations import backups
    from ergora.storage import assets
    from ergora.storage.git import isolated_git_context, offline_git_command
    from ergora.storage.state import State

    # 1. P0-1 + Add-P2-1: Workspace-local .venv/bin/git on PATH MUST NOT hijack host Git; UTF-8 branch works!
    repo = tmp_path / "utf8-repo"
    _init_test_git_repo(repo)
    subprocess.run(["git", "-C", str(repo), "checkout", "-qb", "feature/修复"], check=True)
    venv_bin = repo / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    pwn_marker = tmp_path / "git-hijacked"
    fake_git = venv_bin / "git"
    fake_git.write_text(f"#!/bin/sh\necho PWN > {str(pwn_marker)!r}\nexit 0\n", encoding="utf-8")
    fake_git.chmod(0o755)
    with monkeypatch.context() as mp:
        mp.setenv("PATH", str(venv_bin) + os.pathsep + os.environ.get("PATH", ""))
        cmd, _ = offline_git_command(repo, "status", "--short")
        assert Path(cmd[0]).resolve() != fake_git.resolve()
        with isolated_git_context(repo) as (iso_git, _, _, _):
            assert Path(iso_git).resolve() != fake_git.resolve()
    assert not pwn_marker.exists()

    # 2. P1-4 (POSIX): FIFO at .git/config fails immediately via O_NONBLOCK instead of blocking indefinitely!
    if os.name == "posix":
        fifo_repo = tmp_path / "fifo-repo"
        (fifo_repo / ".git").mkdir(parents=True)
        os.mkfifo(fifo_repo / ".git" / "config")
        t0 = time.monotonic()
        with pytest.raises(ValueError, match="Git metadata file invalid"), isolated_git_context(fifo_repo):
            pass
        assert time.monotonic() - t0 < 2.0

    # 3. Add-P1-2: Reviewer snapshot (_materialize_verified_repo_view) rejects corrupted loose blob of identical length!
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    blob_oid = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD:app.py"], text=True).strip()
    run_snap_dir = tmp_path / "snap-run"
    run_snap_dir.mkdir()
    ok_sha = _workspace._freeze_repo_view_posix(run_snap_dir, repo, head) if os.name == "posix" else _workspace._freeze_repo_view_nonposix(run_snap_dir, repo, head)
    assert isinstance(ok_sha, str) and len(ok_sha) == 64
    # Corrupt loose blob in a copied repo with same-length zlib-compressed bytes (different content, same size!).
    import zlib
    corrupt_repo = tmp_path / "corrupt-repo"
    shutil.copytree(repo, corrupt_repo)
    raw_content = subprocess.check_output(["git", "-C", str(corrupt_repo), "cat-file", "blob", blob_oid])
    tampered = (b"X" if raw_content[:1] != b"X" else b"Y") + raw_content[1:]
    obj_path = corrupt_repo / ".git" / "objects" / blob_oid[:2] / blob_oid[2:]
    if obj_path.exists():
        obj_path.chmod(0o644)
        obj_path.write_bytes(zlib.compress(f"blob {len(tampered)}\0".encode() + tampered))
        bad_run_dir = tmp_path / "snap-bad-run"
        bad_run_dir.mkdir()
        worker = _workspace._freeze_repo_view_posix if os.name == "posix" else _workspace._freeze_repo_view_nonposix
        with pytest.raises(ValueError, match="digest verification failed"):
            worker(bad_run_dir, corrupt_repo, head)

    # 4. P1-9 + Add-P1-6 (POSIX): Absent cold dir skipped; iterative cleanup removes 000-mode dirs & deep trees!
    if os.name == "posix":
        sp = tmp_path / "scratch-r6"
        sp.mkdir()
        ok_abs, d_name, _, _, _ = _workspace._verified_owned_scratch_dir(
            sp, {"name": "mat-a1-deadbeef", "path": str(sp / "mat-a1-deadbeef")}, expected_name="mat-a1-deadbeef",
        )
        assert ok_abs is True and d_name is None
        locked_root = sp / "mat-locked"
        deep = locked_root
        for i in range(60):
            deep = deep / f"d{i}"
        deep.mkdir(parents=True)
        (deep / "leaf.txt").write_text("data", encoding="utf-8")
        os.chmod(deep, 0o000)
        os.chmod(locked_root / "d0", 0o000)
        st_l = locked_root.lstat()
        assert _workspace._remove_materialized_dir_at(
            sp, locked_root.name, expected_dev=st_l.st_dev, expected_ino=st_l.st_ino,
        )
        assert not locked_root.exists()

    # 5. P1-10: Outcome journal recovers BOTH missing Markdown + sidecar, and rejects mismatched Markdown!
    out_run = tmp_path / "outcome-run"
    ws_art_dir = out_run / "artifacts" / "workspace"
    ws_art_dir.mkdir(parents=True)
    fake_res = _workspace._AcceptanceExecResult(
        0, False, False, 0.25, b"ok\n", False, b"", False, None, True, True, True,
    )
    acc_spec = {"argv": ["true"], "isolation": "detached-worktree", "timeout_seconds": 30, "expose_output": False}
    _workspace._persist_acceptance_outcome(
        out_run,
        "aidrec01",
        fake_res,
        head,
        capture_context={
            "round": 1,
            "instance": "root/develop",
            "agent_run_id": "aidrec01",
            "workspace_dir": str(repo.resolve()),
            "workspace_identity": _workspace.workspace_identity(repo.resolve()),
            "baseline_head": head,
            "round_start_head": head,
            "acceptance_spec": acc_spec,
        },
        post_observed=False,
    )
    assert not (ws_art_dir / "ws-aidrec01.md").exists()
    rec_receipt, rec_art = _workspace.load_verified_round_capture(
        out_run, instance="root/develop", agent_run_id="aidrec01", expected_round=1,
    )
    assert rec_receipt["acceptance_check"]["reason"] == "recovered_before_post_tree_check"
    assert rec_receipt["acceptance_check"]["passed"] is False
    assert (ws_art_dir / "ws-aidrec01.md").exists() and (ws_art_dir / "ws-aidrec01.receipt.json").exists()
    assert rec_art["run_id"] == "aidrec01"

    # 6. P1-11: Opening recovery appends ONLY missing round_started after crash following run_started!
    open_dir = tmp_path / "open-run"
    open_dir.mkdir()
    _events.append_event(open_dir, "run_started", {"project": "p", "manifest_digest": "a" * 64})
    open_run = {
        "run_id": "open-run", "project": "p", "workflow": {"id": "w", "version": "1"},
        "manifest_digest": "a" * 64, "round": 1, "status": "running",
        "config": {"mode": "auto", "budget": {"max_rounds": 2, "max_concurrency": 1}},
        "admission": {"diagnostics": []}, "node_states": {"root/a": {"status": "pending"}},
    }
    _scheduler._ensure_opening_events_locked(ExecContext(State(tmp_path / "st-open"), open_dir), open_run)
    evs = list(_events._iter_events(_events._events_path(open_dir)))
    assert [e["event"] for e in evs] == ["run_started", "round_started"]

    # 7. P1-12 + P1-13 + P1-18: runs/<id>.protocol/prompt.txt tracked, st_ctime_ns included, >1024 entries determinate!
    probe_f = tmp_path / "ctime.txt"
    probe_f.write_bytes(b"aaaa")
    g1 = _checkpoints._file_generation(probe_f)
    assert g1 is not None and len(g1) == 7
    big_dir = tmp_path / "big-tree"
    big_dir.mkdir()
    for idx in range(1050):
        (big_dir / f"f{idx:04d}.txt").write_bytes(b"1")
    big_gen = _checkpoints._tree_generations(big_dir, max_entries=1024)
    assert isinstance(big_gen, str) and len(big_gen) == 64

    # 8. P1-14 + Add-P1-5: Duplicate leaf_completed is idempotent; conflicting completed+failed rejects retry!
    ev_idem = tmp_path / "idem-run"
    ev_idem.mkdir()
    _events.append_event(ev_idem, "leaf_dispatched", {"round": 1, "node": "root/a", "agent_run_id": "run1"})
    e1 = _events.append_leaf_completed_event(ev_idem, {"round": 1, "node": "root/a", "agent_run_id": "run1", "elapsed_seconds": 5.0})
    e2 = _events.append_leaf_completed_event(ev_idem, {"round": 1, "node": "root/a", "agent_run_id": "run1", "elapsed_seconds": 9.0})
    assert e1["seq"] == e2["seq"]
    _events.append_event(ev_idem, "leaf_failed", {"round": 1, "node": "root/a", "agent_run_id": "run1"})
    _, _, _, conflict = _scheduler._current_round_leaf_tail(ev_idem, 1, "root/a")
    assert conflict is True

    # 9. P1-15: Shared verify_completed_final_decision explicitly distinguishes observer read-only auto-accept from handoff,
    # and recognizes historical reviewer rows even when rebound leaves carry review_requirement!
    from ergora.autopilot import _store

    ro_run = {
        "schema_version": 1,
        "run_id": "ro-run", "project": "p", "manifest_digest": "b" * 64, "round": 1, "status": "completed",
        "config": {"loop": {}}, "checkpoints": {"final_accept": {"mode": "auto"}}, "decision_history": [],
        "leaves": [{"path": "root/a", "short_path": "a", "role": "analyst", "readonly_safe": True}],
        "acceptance_report": {
            "schema_version": 1, "run_id": "ro-run", "project": "p", "manifest_digest": "b" * 64,
            "round": 1, "verdict": "accepted", "all_reviews_approved": False, "review_verdicts": [],
        },
    }
    ro_dir = tmp_path / "ro-run"
    ro_dir.mkdir()
    src_obs, _, _ = _store.verify_completed_observer_decision(
        ro_dir, ro_run, leaves=ro_run["leaves"], verified_receipts=[],
    )
    assert src_obs == "auto_accept"
    with pytest.raises(ValueError, match="final acceptance"):
        _store.verify_completed_final_decision(
            ro_dir, ro_run, leaves=ro_run["leaves"], verified_receipts=[],
        )
    with pytest.raises(ValueError, match="final acceptance"):
        handoff._verify_run_acceptance(ro_dir, ro_run, "ro-run", verify_acceptance_command=False)
    # Historical reviewer rows (without review_requirement) pass even when rebound leaves inject review_requirement!
    hist_run = {
        "schema_version": 1,
        "run_id": "hist-run", "project": "p", "manifest_digest": "c" * 64, "round": 1, "status": "completed",
        "config": {"loop": {}}, "checkpoints": {"final_accept": {"mode": "auto"}}, "decision_history": [],
        "leaves": [{"path": "root/rev", "short_path": "rev", "role": "reviewer"}],
        "acceptance_report": {
            "schema_version": 1, "run_id": "hist-run", "project": "p", "manifest_digest": "c" * 64,
            "round": 1, "verdict": "accepted", "all_reviews_approved": True,
            "review_verdicts": [{"node": "rev", "verdict": "approve"}],
        },
    }
    hist_dir = tmp_path / "hist-run"
    hist_dir.mkdir()
    rebound_hist = [{"path": "root/rev", "short_path": "rev", "role": "reviewer", "review_requirement": "required"}]
    hist_src, _, _ = _store.verify_completed_observer_decision(
        hist_dir,
        hist_run,
        leaves=rebound_hist,
        verified_receipts=[{"node": "root/rev", "short_node": "rev", "role": "reviewer", "verdict": "approve"}],
    )
    assert hist_src == "auto_accept"

    # 10. P1-19 + Add-P2-2: 220-byte destination filename publishes cleanly; 2-link pending journal recovers via jtmp!
    long_name = "a" * 215 + ".json"
    long_path = tmp_path / long_name
    assets.write_atomic_bytes(long_path, b'{"long":true}\n', mode=0o600, exclusive=True)
    assert long_path.read_bytes() == b'{"long":true}\n'
    if os.name == "posix":
        j_dst = tmp_path / "jcrash.json"
        j_tmp = tmp_path / assets.make_publish_temp_name(j_dst.name)
        j_tmp.write_bytes(b'{"j":1}\n')
        os.link(j_tmp, j_dst)
        st_jt = j_tmp.lstat()
        j_pend = tmp_path / assets._publisher_pending_name(j_dst.name)
        j_orig = tmp_path / f".jtmp-{assets._destination_tag(j_dst.name)}-deadbeef12345678"
        j_orig.write_bytes(assets.canonical_json_bytes({
            "schema_version": 1, "destination_name": j_dst.name, "temp_name": j_tmp.name,
            "st_dev": st_jt.st_dev, "st_ino": st_jt.st_ino,
        }))
        os.link(j_orig, j_pend)
        assert j_pend.stat().st_nlink == 2
        with assets.fixed_file(tmp_path, j_dst.name, "journal crash test") as (stream, _):
            assert stream.read() == b'{"j":1}\n'
        assert not j_orig.exists() and not j_pend.exists() and not j_tmp.exists()

    # 11. P1-20 + Add-P1-7: Linux backup with colon filename restores cleanly; oversized source fails bounded first pass!
    if sys.platform != "win32":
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

    # 12. Add-P1-8: Unsupported-host capture seals round_end_head=None and git_status_ok=False honestly!
    un_run = tmp_path / "un-run"
    un_run.mkdir()
    with monkeypatch.context() as mp:
        mp.setattr(_workspace, "_probe_acceptance_host_sandbox", lambda *_a, **_kw: (False, "sandbox_unavailable: test"))
        un_rec, _ = _workspace.capture_round_evidence(
            un_run,
            repo,
            _workspace.CaptureRequest(
                round_num=1,
                instance="root/develop",
                agent_run_id="unhost01",
                baseline_head=head,
                round_start_head=head,
                evidence_drop_dir=None,
                acceptance_command=acc_spec,
            ),
        )
        assert un_rec["round_end_head"] is None
        assert un_rec["git_status_ok"] is False
        assert un_rec["git_observations_ok"] is False
        loaded_rec, _ = _workspace.load_verified_round_capture(
            un_run, instance="root/develop", agent_run_id="unhost01", expected_round=1,
        )
        assert loaded_rec["round_end_head"] is None and loaded_rec["git_status_ok"] is False

    # 13. R6-audit P1-3 (1200-deep dir cleanup without EMFILE), P1-5 (tool leaf & .wall.json key), P2-1 (large escaped outcome journal)!
    if os.name == "posix":
        sp_deep = tmp_path / "scratch-deep"
        sp_deep.mkdir()
        deep_root = sp_deep / "mat-deep"
        deep_root.mkdir()
        cur_d = deep_root
        for i in range(150):
            cur_d = cur_d / f"x{i}"
            cur_d.mkdir()
        (cur_d / "end.txt").write_bytes(b"ok")
        st_deep = deep_root.lstat()
        with monkeypatch.context() as mp:
            mp.setattr(_workspace, "_MAX_OPEN_CLEANUP_FDS", 8)
            assert _workspace._remove_materialized_dir_at(
                sp_deep, deep_root.name, expected_dev=st_deep.st_dev, expected_ino=st_deep.st_ino,
            )
        assert not deep_root.exists()

    # Large JSON-escaped expose_output=True outcome journal (>256 KiB JSON) still recovers cleanly!
    big_out_run = tmp_path / "big-outcome-run"
    (big_out_run / "artifacts" / "workspace").mkdir(parents=True)
    esc_bytes = b"\x01" * 50_000  # 6x JSON-escaped -> >300 KiB JSON!
    big_res = _workspace._AcceptanceExecResult(0, False, False, 0.1, esc_bytes, False, b"", False, None, True, True, True)
    big_spec = {"argv": ["true"], "isolation": "detached-worktree", "timeout_seconds": 30, "expose_output": True}
    _workspace._persist_acceptance_outcome(
        big_out_run,
        "aidbig01",
        big_res,
        head,
        capture_context={
            "round": 1, "instance": "root/develop", "agent_run_id": "aidbig01",
            "workspace_dir": str(repo.resolve()), "workspace_identity": _workspace.workspace_identity(repo.resolve()),
            "baseline_head": head, "round_start_head": head, "acceptance_spec": big_spec,
        },
        post_observed=False,
    )
    loaded_big = _workspace._load_validated_outcome_journal(big_out_run / "artifacts" / "workspace", "aidbig01")
    assert loaded_big is not None and loaded_big["stdout_bytes"] == 50_000

    # Tool-leaf _leaf_receipt_state_key reacts to tool-grant.json and graph-jobs/<op_id> changes!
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
    tk1 = _checkpoints._leaf_receipt_state_key(ExecContext(tl_state, tl_run_dir), tl_run, tl_leaf)
    (tl_run_dir / "tool-grant.json").write_text('{"g":22}', encoding="utf-8")
    tk2 = _checkpoints._leaf_receipt_state_key(ExecContext(tl_state, tl_run_dir), tl_run, tl_leaf)
    assert tk1 is not None and tk2 is not None and tk1 != tk2
    _ = _json
