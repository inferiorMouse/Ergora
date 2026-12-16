"""Bounded repository helper launch, pipe draining and descendant cleanup."""

from __future__ import annotations

import os
import selectors
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ergora._paths import IMPORT_ROOT
from ergora.autopilot.workspace.execution import sandbox as ws_sandbox
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.autopilot.workspace.git import repository as ws_repository
from ergora.runtime.process import subreaper, windows_job
from ergora.storage.git import drain_bounded, kill_session

_MAX_HELPER_ERR_BYTES = 65536
_REPO_VIEW_TIMEOUT_SECONDS = 90.0
_FREEZE_REPO_CLI_SNIPPET = (
    "from ergora.autopilot.workspace.git.repository import _freeze_repo_view_cli; _freeze_repo_view_cli()"
)
_CLEANUP_REPO_CLI_SNIPPET = (
    "from ergora.autopilot.workspace.git.repository import _cleanup_repo_entry_cli; _cleanup_repo_entry_cli()"
)


def _remove_uncommitted_repo_dir(
    repo_root: Path,
    dest: Path,
    *,
    deadline: float | None = None,
    stop_requested: Callable[[], bool] | None = None,
) -> None:
    ws_identity._check_capture_controls(deadline, stop_requested)
    if dest.parent != repo_root:
        return
    if ws_identity._HEX_HASH_RE.fullmatch(dest.name) is None:
        raise ValueError("Refusing to clean up non-commit repository cache entry")
    # Perform all lstat/lock/unlink checks inside the bounded fd-pinned subprocess so STOP/deadline
    # cancels promptly, ancestor symlink swaps fail closed, and helper errors propagate.
    ok, _, _, err = _run_bounded_repo_helper(
        _CLEANUP_REPO_CLI_SNIPPET,
        [str(repo_root), dest.name],
        max_out_bytes=1024,
        deadline=deadline,
        stop_requested=stop_requested,
    )
    if not ok:
        raise OSError(err or "failed to remove uncommitted repository snapshot directory")


def _precheck_repo_tree(
    workspace_dir: Path,
    commit: str,
    *,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
) -> str | None:
    ok, tree_out, truncated, err = ws_identity._run_git(
        workspace_dir,
        ["ls-tree", "-rlz", commit],
        max_bytes=4 << 20,
        deadline=deadline,
        stop_requested=stop_requested,
    )
    if not ok:
        return f"git ls-tree failed: {err}"[:256]
    if truncated:
        return "repository tree inventory exceeds bounded snapshot limit"
    count = 0
    total_bytes = 0
    for entry in tree_out.split("\0"):
        if not entry or "\t" not in entry:
            continue
        header, raw_name = entry.split("\t", 1)
        parts = header.split()
        if len(parts) < 4:
            continue
        mode, kind, _, raw_size = parts[0], parts[1], parts[2], parts[3]
        if mode in ("100644", "100755") and kind == "blob" and ".git" not in raw_name.lower().split("/"):
            count += 1
            try:
                total_bytes += int(raw_size)
            except ValueError:
                continue
            if count > ws_repository._MAX_REPO_VIEW_FILES or total_bytes > ws_repository._MAX_REPO_VIEW_BYTES:
                return f"repository exceeds read-only snapshot limit ({count} files, {total_bytes} bytes)"
    return None


@dataclass(frozen=True)
class HelperLimits:
    max_out_bytes: int
    step_deadline: float
    deadline: float | None
    stop_requested: Callable[[], bool] | None


@dataclass
class _Pipes:
    limit: int
    out: bytearray = field(default_factory=bytearray)
    err: bytearray = field(default_factory=bytearray)
    error: str | None = None

    def read(self, selector: selectors.BaseSelector, timeout: float) -> bool:
        for key, _ in selector.select(timeout):
            try:
                chunk = os.read(key.fd, 65536)
            except (BlockingIOError, InterruptedError):
                continue
            except OSError as exc:
                selector.unregister(key.fd)
                self.error = self.error or f"repository snapshot pipe read error: {exc}"[:256]
                continue
            if not chunk:
                selector.unregister(key.fd)
            elif key.data == "out":
                available = self.limit - len(self.out)
                self.out.extend(chunk[:available])
                if len(chunk) > available:
                    return False
            elif len(self.err) < 8192:
                self.err.extend(chunk[:8192 - len(self.err)])
        return True


def _drain_process_posix(process: subprocess.Popen[Any], limits: HelperLimits, kill_proc: Callable) -> tuple[bytes, bytes, bool, str | None]:
    if process.stdout is None or process.stderr is None:
        raise RuntimeError("Subprocess pipes unavailable for POSIX repo helper drain")
    pipes = _Pipes(limits.max_out_bytes)
    until = limits.step_deadline
    with selectors.DefaultSelector() as selector:
        for stream, channel in ((process.stdout, "out"), (process.stderr, "err")):
            os.set_blocking(stream.fileno(), False)
            selector.register(stream.fileno(), selectors.EVENT_READ, channel)
        while True:
            ws_identity._check_capture_controls(limits.deadline, limits.stop_requested)
            now = time.monotonic()
            exited = process.poll() is not None
            if exited:
                if not selector.get_map():
                    break
                until = min(until, now + ws_identity._READER_JOIN_TIMEOUT)
            if now >= until:
                kill_proc(process)
                msg = "repository snapshot reader timed out" if exited else "repository snapshot timed out"
                return bytes(pipes.out), bytes(pipes.err), False, msg
            timeout = min(0.05, until - now)
            if not selector.get_map():
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=timeout)
            elif not pipes.read(selector, timeout):
                kill_proc(process)
                return bytes(pipes.out), bytes(pipes.err), True, pipes.error
    return bytes(pipes.out), bytes(pipes.err), False, pipes.error


_WINDOWS_GATE_BOOTSTRAP = (
    "import sys\n"
    "if sys.stdin.read(1) != '1':\n"
    "    raise SystemExit(1)\n"
    "import_root = sys.argv.pop(1)\n"
    "import site\n"
    "site.main()\n"
    "sys.path.insert(0, import_root)\n"
    "code = sys.argv.pop(1)\n"
    "exec(compile(code, '<ergora-repo-helper>', 'exec'), {'__name__': '__main__'})\n"
)


def _capture_drain(stream, limit, process, output, errors) -> None:
    try:
        output.append(drain_bounded(stream, limit, process, kill_on_limit=True))
    except BaseException as exc:
        errors.append(f"{type(exc).__name__}: {exc}"[:256])


def _wait_windows(process, readers, limits: HelperLimits) -> str | None:
    while process.poll() is None:
        ws_identity._check_capture_controls(limits.deadline, limits.stop_requested)
        remaining = limits.step_deadline - time.monotonic()
        if remaining <= 0:
            return "repository snapshot timed out"
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=min(0.05, remaining))
    until = min(time.monotonic() + ws_identity._READER_JOIN_TIMEOUT, limits.step_deadline)
    while any(reader.is_alive() for reader in readers) and time.monotonic() < until:
        ws_identity._check_capture_controls(limits.deadline, limits.stop_requested)
        for reader in readers:
            reader.join(timeout=0.05)
    if time.monotonic() >= limits.step_deadline:
        return "repository snapshot timed out"
    if any(reader.is_alive() for reader in readers):
        return "repository snapshot reader timed out"
    return None


def _helper_result(code, raw_out, raw_err, truncated, error):
    if error:
        return False, b"", truncated, error
    if truncated:
        return False, b"", True, "repository view metadata exceeds 2 MiB limit"
    if code != 0:
        detail = raw_err.decode(errors="replace").strip().splitlines()
        return False, b"", False, (detail[-1] if detail else f"snapshot exited {code}")[:256]
    return True, raw_out, False, ""


def _run_bounded_repo_helper_windows(snippet: str, args: list[str], env: dict[str, str], limits: HelperLimits):
    """Assign the Job before releasing the stdin gate and close the Job before joining inherited writers."""
    from contextlib import nullcontext

    job_ctx: Any = windows_job.Job() if sys.platform == "win32" else nullcontext(None)
    cmd = [sys.executable, "-I", "-B", "-S", "-c", _WINDOWS_GATE_BOOTSTRAP, str(IMPORT_ROOT), snippet, *args]
    output, errors, failures = [], [], []
    readers = []
    try:
        with job_ctx as job:
            process = subprocess.Popen(cmd, cwd=str(IMPORT_ROOT), env=env, stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                if job is not None:
                    job.assign(process.pid)
                for stream, limit, results in ((process.stdout, limits.max_out_bytes, output),
                                               (process.stderr, _MAX_HELPER_ERR_BYTES, errors)):
                    reader = threading.Thread(target=_capture_drain, args=(stream, limit, process, results, failures), daemon=True)
                    reader.start()
                    readers.append((reader, stream))
                if process.stdin is None:
                    raise RuntimeError("Missing Windows helper startup gate")
                with process.stdin, suppress(OSError):
                    process.stdin.write(b"1")
                error = _wait_windows(process, [r for r, _ in readers], limits)
            finally:
                if process.poll() is None:
                    kill_session(process)
                with suppress(OSError, subprocess.TimeoutExpired):
                    process.wait(timeout=ws_identity._READER_JOIN_TIMEOUT)
    finally:
        for reader, stream in readers:
            reader.join(timeout=ws_identity._READER_JOIN_TIMEOUT)
            if not reader.is_alive():
                with suppress(OSError):
                    stream.close()
    ws_identity._check_capture_controls(limits.deadline, limits.stop_requested)
    raw, truncated = output[0] if output else (b"", False)
    detail, clipped = errors[0] if errors else (b"", False)
    if failures or not output or not errors:
        reason = failures[0] if failures else "incomplete pipe drain"
        error = error or f"repository snapshot pipe reader failed: {reason}"[:256]
    if clipped:
        error = error or "repository snapshot stderr exceeds limit"
    return _helper_result(process.returncode, raw, detail, truncated, error)


_POSIX_ISOLATED_BOOTSTRAP = (
    "import sys\n"
    "import_root = sys.argv.pop(1)\n"
    "import site\n"
    "site.main()\n"
    "sys.path.insert(0, import_root)\n"
    "code = sys.argv.pop(1)\n"
    "exec(compile(code, '<ergora-repo-helper>', 'exec'), {'__name__': '__main__'})\n"
)


def _sanitized_repo_helper_env() -> dict[str, str]:
    """Minimal allowlisted env for internal repo helper subprocesses (no credentials, loader vars, or PYTHON* vars)."""
    keys = (
        "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "TEMP", "TMP",
        "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "OS",
    )
    env = {key: value for key in keys if (value := os.environ.get(key))}
    if "PATH" in env:
        env["PATH"] = ws_sandbox._sanitize_abs_path_env(env["PATH"])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["HOME"] = os.devnull
    return env


@dataclass
class _HelperOwner:
    control: int | None = None
    cleanup: int | None = None
    confirmed: bool | None = None
    code: int | None = None

    def stop(self, process):
        if sys.platform != "linux":
            kill_session(process)
        elif self.control is not None or self.cleanup is not None:
            writer, reader = self.control, self.cleanup
            self.control = self.cleanup = None
            self.confirmed = subreaper.stop_linux_subreaper_process(process, writer, cleanup_r=reader)
            self.code = subreaper.pop_linux_subreaper_returncode(process)

    def close(self, process):
        if sys.platform == "linux" or process.poll() is None:
            self.stop(process)
        with suppress(OSError, subprocess.TimeoutExpired):
            process.wait(timeout=ws_identity._READER_JOIN_TIMEOUT)
        for stream in (process.stdout, process.stderr):
            with suppress(OSError):
                stream.close()


def _run_bounded_repo_helper(
    snippet: str,
    args: list[str],
    *,
    max_out_bytes: int,
    deadline: float | None,
    stop_requested: Callable[[], bool] | None,
) -> tuple[bool, bytes, bool, str]:
    ws_identity._check_capture_controls(deadline, stop_requested)
    env = _sanitized_repo_helper_env()
    cwd_path = IMPORT_ROOT
    step_deadline = time.monotonic() + _REPO_VIEW_TIMEOUT_SECONDS
    if deadline is not None:
        step_deadline = min(step_deadline, deadline)
    limits = HelperLimits(max_out_bytes, step_deadline, deadline, stop_requested)
    if os.name != "posix":
        return _run_bounded_repo_helper_windows(snippet, args, env, limits)
    # -I -S prevents candidate-cwd module shadowing, user site hooks, and PYTHON* env injection.
    cmd = [sys.executable, "-I", "-B", "-S", "-c", _POSIX_ISOLATED_BOOTSTRAP, str(IMPORT_ROOT), snippet, *args]
    owner = _HelperOwner()
    if sys.platform == "linux":
        process, control_w, cleanup_r, startup_outcome, _, _, _ = subreaper.spawn_linux_subreaper_process(
            cmd,
            cwd_path,
            env,
            stdin_handle=subprocess.DEVNULL,
            stdout_handle=subprocess.PIPE,
            stderr_handle=subprocess.PIPE,
            lock_fd=None,
            deadline=step_deadline,
            should_stop=stop_requested,
            text=False,
            detach_stderr=True,
        )
        owner.control, owner.cleanup = control_w, cleanup_r
    else:
        startup_outcome = "ok"
        process = subprocess.Popen(
            cmd,
            cwd=str(cwd_path),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    if process.stdout is None or process.stderr is None:
        raise RuntimeError("Subprocess pipes unavailable for POSIX repo helper")

    try:
        if startup_outcome != "ok":
            owner.stop(process)
            ws_identity._check_capture_controls(deadline, stop_requested)
            if startup_outcome == "aborted_unconfirmed" or owner.confirmed is False:
                return False, b"", False, "repository snapshot failed with unconfirmed subtree cleanup"
            return False, b"", False, "repository snapshot timed out"
        raw_out, raw_err, truncated, drain_err = _drain_process_posix(process, limits, owner.stop)
    finally:
        owner.close(process)
    ws_identity._check_capture_controls(deadline, stop_requested)
    if sys.platform == "linux" and owner.confirmed is not True:
        drain_err = "repository snapshot subtree cleanup was unconfirmed"
    rc = owner.code if owner.code is not None else process.returncode
    return _helper_result(rc, raw_out, raw_err, truncated, drain_err)


def _parse_freeze_helper_output(raw_out: bytes) -> tuple[str | None, bool]:
    try:
        text = raw_out.decode("ascii").strip()
    except UnicodeDecodeError:
        return None, False
    if text == "MISS":
        return None, True
    if text.startswith("HIT:"):
        sha = text[4:]
        if ws_identity._SHA256_RE.fullmatch(sha) is not None:
            return sha, False
    return None, False


def _materialize_snapshot(run_dir: Path, workspace_dir: Path, commit: str, deadline, stop_requested):
    # Step 2 (cache miss only): precheck live tree size, verify remaining wall margin, materialize.
    precheck_err = _precheck_repo_tree(workspace_dir, commit, deadline=deadline, stop_requested=stop_requested)
    if precheck_err is not None:
        ws_identity._check_capture_controls(deadline, stop_requested)
        return None, precheck_err
    ws_identity._check_capture_controls(deadline, stop_requested)
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            raise ws_identity.CaptureTimeoutError("Wall budget expired before read-only repository snapshot")
        if remaining <= 2.0:
            return None, "insufficient remaining wall deadline for read-only repository snapshot"
    ok, raw_out, _, err = _run_bounded_repo_helper(
        _FREEZE_REPO_CLI_SNIPPET,
        ["--materialize", str(run_dir), str(workspace_dir), commit],
        max_out_bytes=128,
        deadline=deadline,
        stop_requested=stop_requested,
    )
    if not ok:
        cleanup_err: str | None = None
        if err and "timed out" in err:
            repo_root = run_dir / "artifacts" / "workspace-repo"
            try:
                _remove_uncommitted_repo_dir(
                    repo_root, repo_root / commit, deadline=deadline, stop_requested=stop_requested,
                )
            except (OSError, ValueError) as exc:
                cleanup_err = str(exc)[:128]
        ws_identity._check_capture_controls(deadline, stop_requested)
        base_err = err or "repository snapshot failed"
        return None, f"{base_err[:160]}; cleanup: {cleanup_err[:80]}"[:256] if cleanup_err else base_err
    sha, _ = _parse_freeze_helper_output(raw_out)
    if sha is not None:
        return {"commit": commit, "sha256": sha}, None
    return None, "repository snapshot returned malformed output"


def _freeze_workspace_repo_view(
    run_dir: Path,
    workspace_dir: Path,
    commit: str | None,
    *,
    deadline: float | None = None,
    stop_requested: Callable[[], bool] | None = None,
) -> tuple[dict[str, str] | None, str | None]:
    """Materialize or verify a locked, deduplicated read-only Git repo view at commit."""
    ws_identity._check_capture_controls(deadline, stop_requested)
    if not isinstance(commit, str) or ws_identity._HEX_HASH_RE.fullmatch(commit) is None:
        return None, None
    try:
        # Step 1: Verify any already-published snapshot independently of live workspace health or
        # materialization margin so sealed cache hits remain available under tight deadlines.
        ok, raw_out, _, err = _run_bounded_repo_helper(
            _FREEZE_REPO_CLI_SNIPPET,
            ["--check-only", str(run_dir), str(workspace_dir), commit],
            max_out_bytes=128,
            deadline=deadline,
            stop_requested=stop_requested,
        )
        if not ok:
            return None, err or "existing repository snapshot failed verification"
        sha, is_miss = _parse_freeze_helper_output(raw_out)
        if sha is not None:
            return {"commit": commit, "sha256": sha}, None
        if not is_miss:
            return None, "repository snapshot verification returned malformed output"

        return _materialize_snapshot(run_dir, workspace_dir, commit, deadline, stop_requested)
    except (ws_identity.CaptureStoppedError, ws_identity.CaptureTimeoutError):
        raise
    except (OSError, ValueError) as error:
        ws_identity._check_capture_controls(deadline, stop_requested)
        return None, str(error)[:256]
