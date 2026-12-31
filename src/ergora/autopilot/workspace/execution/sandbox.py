"""Isolated acceptance environment, launcher handshake and process lifecycle."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import nullcontext, suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ergora.autopilot.workspace.execution import supervision as ws_supervision
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.identity import sha256
from ergora.runtime import landlock
from ergora.runtime.process import windows_job
from ergora.storage.assets import fixed_file
from ergora.storage.git import drain_bounded, kill_session

_MAX_ACCEPTANCE_OUTPUT_BYTES = 65_536
_ACCEPTANCE_POSIX_ENV_ALLOWLIST = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ")
_ACCEPTANCE_WIN_ENV_ALLOWLIST = (
    "PATH", "SYSTEMROOT", "COMSPEC", "PATHEXT", "WINDIR", "OS",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
)
_ACCEPTANCE_MIN_LANDLOCK_ABI = 4


def _sanitize_abs_path_env(raw_path: str) -> str:
    return os.pathsep.join(part for part in raw_path.split(os.pathsep) if part and os.path.isabs(part))


def _sanitized_acceptance_env(scratch_dir: Path, marker: str) -> dict[str, str]:
    """Build a minimal allowlisted subprocess environment free of driver credentials, loader vars, and state paths."""
    keys = _ACCEPTANCE_WIN_ENV_ALLOWLIST if os.name == "nt" else _ACCEPTANCE_POSIX_ENV_ALLOWLIST
    env = {k: os.environ[k] for k in keys if k in os.environ}
    if "PATH" in env:
        env["PATH"] = _sanitize_abs_path_env(env["PATH"])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["ERGORA_ACCEPTANCE_MARKER"] = marker
    scratch = str(scratch_dir)
    env["TMPDIR"] = scratch
    env["TEMP"] = scratch
    env["TMP"] = scratch
    if os.name == "nt":
        env["USERPROFILE"] = scratch
        env["LOCALAPPDATA"] = scratch
    else:
        env["HOME"] = scratch
        env["XDG_CACHE_HOME"] = str(scratch_dir / ".cache")
        env["XDG_CONFIG_HOME"] = str(scratch_dir / ".config")
        env["XDG_DATA_HOME"] = str(scratch_dir / ".local")
    return env


def _resolve_acceptance_command_argv(
    argv: list[str],
    exec_cwd: Path,
    workspace_dir: Path | None,
    safe_path: str,
) -> tuple[list[str], tuple[Path, ...]]:
    """Resolve argv[0] without granting live workspace checkout or ambient driver CWD under Landlock."""
    prog = argv[0]
    excluded = (workspace_dir.resolve(),) if workspace_dir is not None else ()
    has_sep = (os.sep in prog) or (os.altsep is not None and os.altsep in prog)
    if has_sep:
        if os.path.isabs(prog):
            resolved_prog = Path(prog).resolve()
            if any(resolved_prog == ex or resolved_prog.is_relative_to(ex) for ex in excluded):
                raise ValueError(f"Acceptance command executable must not target live workspace checkout: {prog!r}")
            # A venv's Python symlink also needs its own pyvenv.cfg and site-packages.
            executable = Path(prog)
            venv = executable.parent.name == "bin" and (executable.parent.parent / "pyvenv.cfg").is_file()
            roots = landlock.executable_readonly_roots(
                executable if venv else resolved_prog, excluded_roots=excluded, allow_relative=False,
            )
            return list(argv), roots
        mat_root = exec_cwd.resolve()
        candidate = (mat_root / prog).resolve()
        if candidate != mat_root and not candidate.is_relative_to(mat_root):
            raise ValueError(f"Relative acceptance executable escapes materialized tree: {prog!r}")
        return [str(candidate), *argv[1:]], ()
    roots = landlock.executable_readonly_roots(
        prog, excluded_roots=excluded, search_path=safe_path, allow_relative=False,
    )
    return list(argv), roots


def host_script_index(argv: list[str]) -> int:
    return 3 if argv[2:3] == ["-B"] else 2


def acceptance_profile(command: dict, *, measurement_inputs: bool | None = None) -> str:
    """Resolve authority from the operator choice and host pins, independently of kernel support."""
    if measurement_inputs is None:
        measurement_inputs = bool(command.get("verifier_inputs") or command.get("reused_check"))
    argv = command.get("argv")
    isolated = (isinstance(argv, list) and len(argv) >= 4 and argv[1:3] == ["-I", "-B"]
                and isinstance(argv[3], str) and Path(argv[3]).is_absolute())
    packaging = command.get("read_only_detached", False)
    if type(packaging) is not bool:
        raise ValueError("read_only_detached must be a boolean")
    if packaging:
        if (command.get("isolation") != "detached-worktree" or not isolated or not sha256(command.get("packager_sha256"))
                or measurement_inputs or any(key in command for key in ("verifier_sha256", "verifier_inputs", "reused_check"))):
            raise ValueError("read_only_detached requires a pinned detached packager without measurement authority")
        profile = "read_only_detached"
    elif "packager_sha256" in command:
        raise ValueError("Unexpected packager pin without read_only_detached")
    elif measurement_inputs and isolated and sha256(command.get("verifier_sha256")):
        profile = "pinned_offline_verifier"
    else:
        profile = "strict_acceptance"
    if profile != "strict_acceptance" and (
        command.get("min_tests_executed") is not None or command.get("junit_xml_relpath") is not None
    ):
        raise ValueError(
            f"acceptance_command.min_tests_executed and junit_xml_relpath require strict_acceptance profile, not {profile}"
        )
    if command.get("acceptance_profile", profile) != profile:
        raise ValueError("Acceptance profile differs from frozen admission")
    return profile


def host_script_digest(
    argv: list[str], workspace: Path, *, packager: bool = False, stage: Path | None = None,
    request: ws_identity.CaptureRequest | None = None,
) -> str | None:
    """Pin the same external regular script that will be copied into the private policy directory."""
    index = host_script_index(argv)
    # Distinct virtual environments can symlink to the same Python binary.
    if len(argv) <= index or argv[1] != "-I" or argv[0] != sys.executable or (packager and index != 3):
        return None
    script = Path(argv[index])
    if (not script.is_absolute() or (not packager and script.suffix != ".py") or script.is_relative_to(workspace)
            or script != script.resolve() or Path(argv[0]).is_relative_to(workspace) or (packager and not script.is_file())):
        return None
    digest = hashlib.sha256()
    with (
        fixed_file(script.parent, script.name, "Host acceptance script") as (source, info),
        stage.open("xb") if stage else nullcontext() as output,
    ):
        remaining = info.st_size
        while remaining:
            if request:
                ws_identity._check_capture_controls(request.deadline, request.stop_requested)
            block = source.read(min(remaining, 65_536))
            if not block:
                raise ValueError("Host acceptance script truncated during capture")
            remaining -= len(block)
            digest.update(block)
            if output:
                output.write(block)
        if source.read(1):
            raise ValueError("Host acceptance script changed during capture")
    if stage:
        stage.chmod(0o400)
    return digest.hexdigest()


@dataclass(frozen=True)
class AcceptanceLaunch:
    run_dir: Path
    request: ws_identity.CaptureRequest
    workspace: Path
    exec_cwd: Path
    scratch_dir: Path
    policy_dir: Path
    timeout_seconds: int
    candidate: str
    verifier: Path | None = None
    measurement_contract: Path | None = None
    measurement_receipt: Path | None = None
    packager: Path | None = None
    junit_xml: Path | None = None

    def validate_staged(self, argv: list[str]) -> str:
        spec = self.request.acceptance_command or {}
        profile = acceptance_profile(spec, measurement_inputs=self.measurement_contract is not None)
        if profile == "strict_acceptance":
            if self.packager is not None:
                raise ValueError("Unexpected packager for strict acceptance")
            return profile
        packaging = profile == "read_only_detached"
        if packaging and (self.verifier or self.measurement_contract or self.measurement_receipt):
            raise ValueError("read_only_detached cannot access measurement inputs")
        role = "packager" if packaging else "verifier"
        script = self.policy_dir / f"{role}.py"
        if ((self.packager if packaging else self.verifier) != script or (not packaging and self.packager is not None)
                or spec["argv"][:3] != [sys.executable, "-I", "-B"]
                or argv != [*spec["argv"][:3], str(script), *spec["argv"][4:]]):
            raise ValueError(f"Staged {role} differs from the admitted launcher")
        refs = spec.get("verifier_inputs") or {}
        for name, path, digest in (
            (script.name, script, spec[f"{role}_sha256"]),
            ("contract.json", self.measurement_contract, refs.get("contract")),
            ("receipt.json", self.measurement_receipt, refs.get("receipt")),
        ):
            if digest is None and path is None:
                continue
            if path != self.policy_dir / name or not sha256(digest):
                raise ValueError("Read-only acceptance requires frozen host inputs")
            with fixed_file(self.policy_dir, name, "Host acceptance input") as (stream, info):
                observed = hashlib.sha256()
                for block in iter(lambda: stream.read(65536), b""):
                    ws_identity._check_capture_controls(self.request.deadline, self.request.stop_requested)
                    observed.update(block)
                if info.st_mode & 0o7777 != 0o400 or observed.hexdigest() != digest:
                    raise ValueError(f"Read-only acceptance requires exact mode 0400 and pinned bytes for {name}")
        return profile


def _acceptance_launch_argv(
    argv: list[str], launch: AcceptanceLaunch, *, ack_fd: int | None, safe_path: str, reap_receipt: Path,
) -> tuple[list[str] | None, dict[str, Any] | None, str | None]:
    """Build a fail-closed Landlock and seccomp launcher with a trusted subreaper."""
    exec_cwd, scratch_dir, workspace_dir = launch.exec_cwd, launch.scratch_dir, launch.workspace
    excluded = (workspace_dir.resolve(),)
    profile = launch.validate_staged(argv)
    spec = launch.request.acceptance_command or {}
    observed = landlock.probe_landlock().abi_version or 0
    abi = _acceptance_abi(profile, observed)
    if spec.get("min_abi", abi) != abi:
        return None, None, "sandbox_unavailable: acceptance ABI tier changed since admission"
    supported, sandbox_err = probe_acceptance_host_sandbox(workspace_dir, profile=profile, min_abi=abi)
    if not supported:
        return None, None, sandbox_err or "sandbox_unavailable"
    if profile == "pinned_offline_verifier":
        # No candidate code, live checkout or materialized checkout in this profile.
        exec_cwd = scratch_dir
    try:
        exec_argv, exe_roots = _resolve_acceptance_command_argv(argv, exec_cwd, workspace_dir, safe_path)
    except ValueError as error:
        return None, None, f"unsafe_acceptance_executable: {error}"
    extra_ro: list[Path] = [exec_cwd, *exe_roots]
    if launch.packager is not None:
        extra_ro.append(launch.packager)
    if launch.verifier is not None:
        extra_ro.append(launch.verifier)
        for name, path in (("contract", launch.measurement_contract), ("receipt", launch.measurement_receipt)):
            if path is not None:
                if path != launch.policy_dir / f"{name}.json":
                    raise ValueError("Measurement verifier inputs must be host-staged regular files")
                with fixed_file(launch.policy_dir, path.name, "Measurement verifier input") as (_, info):
                    if info.st_mode & 0o222:
                        raise ValueError("Measurement verifier inputs must be read-only")
                extra_ro.append(path)
    elif launch.measurement_contract or launch.measurement_receipt:
        raise ValueError("Only a pinned verifier may read measurement inputs")
    try:
        policy = landlock.build_acceptance_policy(
            scratch_dir,
            extra_readonly_paths=tuple(extra_ro),
            excluded_roots=excluded,
            min_abi=abi,
            restrict_tcp_network=abi >= 4,
            read_only=profile != "strict_acceptance",
        )
        controls = acceptance_controls(profile, observed, len(policy.writable_paths))
    except ValueError as error:
        return None, None, f"sandbox_unavailable: {error}"
    policy_path = launch.policy_dir / f".landlock-policy-{uuid.uuid4().hex[:12]}.json"
    policy_path.write_text(json.dumps(policy.to_dict()), encoding="utf-8")
    with suppress(OSError):
        os.chmod(policy_path, 0o400)
    wrapped = landlock.wrap_command(
        exec_argv,
        policy,
        policy_file=policy_path,
        chdir=exec_cwd,
        isolated_python=True,
        start_gate_stdin=True,
        seccomp_profile="acceptance",
        acceptance_controls=controls,
        subreaper=True,
        ack_fd=ack_fd,
        timeout_seconds=launch.timeout_seconds,
        limits=landlock.SubreaperLimits(reap_receipt=reap_receipt),
    )
    return wrapped, controls, None


def _wait_acceptance_process(
    process: subprocess.Popen[bytes],
    step_deadline: float,
    wall_deadline: float | None,
    stop_requested: Callable[[], bool] | None,
) -> tuple[bool, bool]:
    """Wait for acceptance subprocess; return (timed_out, wall_timed_out) without raising on wall expiry."""
    while True:
        if stop_requested is not None and stop_requested():
            raise ws_identity.CaptureStoppedError("Stopped during host acceptance_command execution")
        if process.poll() is not None:
            return False, False
        now = time.monotonic()
        if wall_deadline is not None and now >= wall_deadline:
            return True, True
        if now >= step_deadline:
            return True, False
        time.sleep(min(0.05, max(0.005, step_deadline - now)))


def _read_ack_fd_bounded(fd: int, limit: int = 64) -> bytes:
    buf = bytearray()
    try:
        while len(buf) < limit:
            chunk = os.read(fd, limit - len(buf))
            if not chunk:
                break
            buf.extend(chunk)
    except OSError:
        pass
    finally:
        with suppress(OSError):
            os.close(fd)
    return bytes(buf)


def _interpret_launcher_ack(
    ack_bytes: bytes | None, *, expect_ack: bool, err_bytes: bytes,
) -> tuple[bool, bool, bool, str | None, str | None, str | None]:
    """Return (sandbox_verified, exec_ok, reaped_to_echild, sandbox_err, spawn_err, limit_reason) from ACK pipe."""
    if not expect_ack:
        return False, False, False, "sandbox_enforcement_failed: missing trusted launcher ACK channel", None, None
    lines = [line.strip() for line in (ack_bytes or b"").splitlines() if line.strip()]
    reaped = b"R" in lines
    limit_reason: str | None = None
    for line in lines:
        if line.startswith(b"L") and len(line) > 1:
            limit_reason = line[1:].decode("ascii", errors="ignore").strip()
            break
    if b"E" in lines and not any(line.startswith(b"EX") for line in lines):
        return True, True, reaped, None, None, limit_reason
    if b"P" in lines:
        return True, False, reaped, "sandbox_pre_exec_termination: child exited after confinement before execve", None, limit_reason
    for line in lines:
        if line.startswith(b"EX"):
            code_text = line[2:].decode("ascii", errors="ignore").strip()
            detail = os.strerror(int(code_text)) if code_text.isdigit() and int(code_text) > 0 else "exec failed"
            return True, False, reaped, None, f"execvp failed: {detail}", limit_reason
    detail_err = err_bytes.decode("utf-8", errors="replace").strip().splitlines()
    hint = detail_err[-1][:160] if detail_err else "launcher exited before sandbox ACK"
    return False, False, reaped, f"sandbox_enforcement_failed: {hint}", None, limit_reason


@dataclass(frozen=True)
class _AcceptanceExecResult:
    exit_code: int | None
    timed_out: bool
    wall_timed_out: bool
    elapsed: float
    out_bytes: bytes
    out_trunc: bool
    err_bytes: bytes
    err_trunc: bool
    spawn_err: str | None
    tree_clean: bool
    sandboxed: bool
    executed: bool = False
    sandbox_err: str | None = None
    limit_reason: str | None = None
    controls: dict[str, Any] | None = None


def _acceptance_abi(profile: str, observed_abi: int) -> int:
    if profile == "strict_acceptance":
        return _ACCEPTANCE_MIN_LANDLOCK_ABI
    if profile in ("pinned_offline_verifier", "read_only_detached"):
        return landlock.acceptance_tier(observed_abi)
    raise ValueError("Unknown acceptance profile")


def acceptance_controls(profile: str, observed_abi: int, writable_grants: int) -> dict[str, Any]:
    """Validate the same control tuple at launch and on cold read."""
    controls = landlock.acceptance_controls(observed_abi, _acceptance_abi(profile, observed_abi), writable_grants)
    if controls["read_only_seccomp"] != (profile != "strict_acceptance"):
        raise ValueError("Writable grants differ from the selected acceptance profile")
    return controls


def selected_abi(profile: str) -> int:
    return _acceptance_abi(profile, landlock.probe_landlock().abi_version or 0)


def probe_acceptance_host_sandbox(
    workspace: Path, *, profile: str = "strict_acceptance", min_abi: int | None = None,
) -> tuple[bool, str | None]:
    """Exclude candidate paths when selecting tools for the required sandbox ABI."""
    selected = selected_abi(profile)
    if min_abi is not None and (type(min_abi) is not int or min_abi != selected):
        return False, "sandbox_unavailable: acceptance ABI tier changed since admission"
    return landlock.probe_acceptance_sandbox(
        min_abi=selected, read_only=profile != "strict_acceptance", excluded_roots=(workspace.resolve(),),
    )


def should_skip_candidate_git_for_acceptance(
    workspace: Path, acceptance_command: dict | None, *, measurement_inputs: bool | None = None,
) -> bool:
    """Return True when acceptance_command is configured on a host unable to enforce the acceptance sandbox."""
    if acceptance_command is None:
        return False
    try:
        profile = acceptance_profile(acceptance_command, measurement_inputs=measurement_inputs)
    except ValueError:
        return True
    if profile != "strict_acceptance" and acceptance_command["argv"][0] != sys.executable:
        return True
    ok, _ = probe_acceptance_host_sandbox(workspace, profile=profile, min_abi=acceptance_command.get("min_abi"))
    return not ok


def should_skip_candidate_git_for_admission(workspace: Path, admission: dict) -> bool:
    return should_skip_candidate_git_for_acceptance(
        workspace, admission.get("acceptance_command"), measurement_inputs="measurement_contract" in admission,
    )


@dataclass
class _Launcher:
    launch: AcceptanceLaunch
    marker: str
    reap_receipt: Path
    started: float
    deadline: float
    ack_r: int | None = None
    ack_w: int | None = None
    ack_future: Any = None
    ack: bytes | None = None
    leader: Path | None = None
    leader_start: int | None = None
    subreaper: bool = False
    expect_ack: bool = False

    def close_pipe(self) -> None:
        for fd in (self.ack_r, self.ack_w):
            if fd is not None:
                with suppress(OSError):
                    os.close(fd)
        self.ack_r = self.ack_w = None

    def spawn(self, args: list[str], env: dict[str, str]) -> subprocess.Popen[bytes]:
        self.subreaper = "--subreaper" in args
        self.expect_ack = self.ack_w is not None and "--ack-fd" in args
        if not self.expect_ack:
            self.close_pipe()
        try:
            return subprocess.Popen(
                args, cwd=str(self.launch.scratch_dir if "--chdir" in args else self.launch.exec_cwd), env=env,
                stdin=subprocess.PIPE if "--start-gate-stdin" in args else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=os.name == "posix", pass_fds=(self.ack_w,) if self.ack_w is not None else (),
            )
        finally:
            if self.ack_w is not None:
                with suppress(OSError):
                    os.close(self.ack_w)
                self.ack_w = None

    def release(self, process: subprocess.Popen[bytes]) -> None:
        self.leader, identity = ws_supervision._record_acceptance_leader(
            self.launch.run_dir, self.launch.request.agent_run_id, process.pid, self.marker, reap_receipt=self.reap_receipt,
        )
        start = identity.get("start_ticks")
        if isinstance(start, int) or (isinstance(start, str) and start.isdigit()):
            self.leader_start = int(start)
        if process.stdin is not None:
            try:
                process.stdin.write(b"G")
                process.stdin.flush()
            except BrokenPipeError:
                pass
            finally:
                with suppress(OSError):
                    process.stdin.close()

    def stop(self, process: subprocess.Popen[bytes]) -> None:
        if self.subreaper and os.name == "posix" and process.poll() is None:
            with suppress(OSError):
                process.terminate()
            with suppress(OSError, subprocess.TimeoutExpired):
                process.wait(timeout=1.5)
        if process.poll() is None:
            kill_session(process)
            with suppress(OSError, subprocess.TimeoutExpired):
                process.wait(timeout=ws_identity._READER_JOIN_TIMEOUT)

    def collect(self, process: subprocess.Popen[bytes]):
        if process.stdout is None or process.stderr is None:
            raise RuntimeError("Subprocess pipes unavailable for acceptance_command")
        request = self.launch.request
        out = err = b"", False
        readers = ThreadPoolExecutor(max_workers=3)
        try:
            stdout = readers.submit(drain_bounded, process.stdout, _MAX_ACCEPTANCE_OUTPUT_BYTES, process, kill_on_limit=False)
            stderr = readers.submit(drain_bounded, process.stderr, _MAX_ACCEPTANCE_OUTPUT_BYTES, process, kill_on_limit=False)
            if self.ack_r is not None:
                self.ack_future = readers.submit(_read_ack_fd_bounded, self.ack_r)
                self.ack_r = None
            timed_out, wall = _wait_acceptance_process(process, self.deadline, request.deadline, request.stop_requested)
            if timed_out:
                self.stop(process)
            try:
                out = stdout.result(timeout=ws_identity._READER_JOIN_TIMEOUT)
                err = stderr.result(timeout=ws_identity._READER_JOIN_TIMEOUT)
                if self.ack_future is not None:
                    self.ack = self.ack_future.result(timeout=ws_identity._READER_JOIN_TIMEOUT)
            except FutureTimeoutError:
                timed_out = True
        finally:
            readers.shutdown(wait=False, cancel_futures=True)
        return None if timed_out else process.returncode, timed_out, wall, out, err

    def confirm(self, process: subprocess.Popen[bytes]) -> bool:
        if process.stdin is not None:
            with suppress(OSError):
                process.stdin.close()
        self.stop(process)
        if self.ack is None and self.ack_future is not None:
            with suppress(Exception):
                self.ack = self.ack_future.result(timeout=1.0)
        if process.poll() is None:
            return False
        if os.name != "posix":
            return True
        if self.subreaper and self.expect_ack:
            return any(line.strip() == b"R" for line in (self.ack or b"").splitlines())
        return ws_supervision._terminate_and_confirm_marker_descendants(self.marker, min_starttime=self.leader_start)

    def run(self, args: list[str], env: dict[str, str]) -> _AcceptanceExecResult:
        win_job = windows_job.Job() if sys.platform == "win32" else None
        process = None
        clean = False
        try:
            try:
                process = self.spawn(args, env)
            except OSError as error:
                return _AcceptanceExecResult(None, False, False, self.elapsed(), b"", False, b"", False,
                                             str(error)[:256], True, False, False)
            if win_job is not None:
                win_job.assign(process.pid)
            self.release(process)
            code, timed_out, wall, out, err = self.collect(process)
        finally:
            self.close_pipe()
            if process is not None:
                clean = self.confirm(process)
            if win_job is not None:
                try:
                    win_job.__exit__(None, None, None)
                except (OSError, TimeoutError):
                    clean = False
            if self.leader is not None and clean:
                with suppress(OSError):
                    self.leader.unlink(missing_ok=True)
                with suppress(OSError):
                    self.reap_receipt.unlink(missing_ok=True)
        sandboxed, executed, reaped, sandbox_err, spawn_err, limit = _interpret_launcher_ack(
            self.ack, expect_ack=self.expect_ack or self.subreaper, err_bytes=err[0],
        )
        return _AcceptanceExecResult(
            code, timed_out, wall, self.elapsed(), *out, *err, spawn_err, clean and (not self.subreaper or reaped),
            sandboxed, sandboxed and executed and spawn_err is None, sandbox_err=sandbox_err, limit_reason=limit,
        )

    def elapsed(self) -> float:
        return round(max(0.0, time.monotonic() - self.started), 4)


def _execute_acceptance_subprocess(launch: AcceptanceLaunch, argv: list[str]) -> _AcceptanceExecResult:
    request = launch.request
    if request.stop_requested is not None and request.stop_requested():
        raise ws_identity.CaptureStoppedError("Stopped before host acceptance_command execution")
    started = time.monotonic()
    deadline = started + launch.timeout_seconds
    if request.deadline is not None:
        deadline = min(deadline, request.deadline)
        if deadline <= started:
            return _AcceptanceExecResult(None, True, True, 0.0, b"", False, b"", False, None, True, False, False)
    marker = f"ergora-accept-{request.agent_run_id}-{uuid.uuid4().hex[:12]}"
    env = _sanitized_acceptance_env(launch.scratch_dir, marker)
    if launch.junit_xml is not None:
        env["ERGORA_ACCEPTANCE_JUNIT_XML"] = str(launch.junit_xml)
    if launch.verifier is not None:
        env["ERGORA_MEASURED_CANDIDATE"] = launch.candidate
        env["ERGORA_COMPARATOR_COMMIT"] = request.round_start_head or ""
        if launch.measurement_contract is not None:
            env["ERGORA_MEASUREMENT_CONTRACT"] = str(launch.measurement_contract)
        if launch.measurement_receipt is not None:
            env["ERGORA_MEASUREMENT_RECEIPT"] = str(launch.measurement_receipt)
    receipt = ws_supervision._acceptance_reap_receipt_path(launch.run_dir, request.agent_run_id)
    receipt.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with suppress(OSError):
        receipt.unlink(missing_ok=True)
    launcher = _Launcher(launch, marker, receipt, started, deadline)
    if os.name == "posix":
        launcher.ack_r, launcher.ack_w = os.pipe()
    try:
        args, controls, error = _acceptance_launch_argv(
            argv, launch, ack_fd=launcher.ack_w, safe_path=env.get("PATH", ""), reap_receipt=receipt,
        )
        if args is None or not controls:
            return _AcceptanceExecResult(None, False, False, launcher.elapsed(), b"", False, b"", False, None,
                                         True, False, False, sandbox_err=error or "sandbox_unavailable")
        result = launcher.run(args, env)
        return replace(result, controls=controls) if result.sandboxed else result
    finally:
        launcher.close_pipe()
