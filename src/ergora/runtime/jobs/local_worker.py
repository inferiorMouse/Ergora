"""Dedicated process owner for one bounded local command."""

import errno
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from ergora.runtime import landlock, processes
from ergora.runtime.jobs.contract import JobPreparationStopped, JobSpec


def retry_windows_sharing(operation):
    if os.name != "nt":
        return operation()
    for attempt in range(25):
        try:
            return operation()
        except PermissionError as error:
            winerror = getattr(error, "winerror", None)
            retryable = winerror in (5, 32) or (winerror is None and error.errno == errno.EACCES)
            if not retryable or attempt == 24:
                raise
            time.sleep(0.005 * (attempt + 1))
    raise AssertionError("Unreachable")


def publish(path: Path, value: dict) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(value, allow_nan=False), encoding="utf-8")
    try:
        retry_windows_sharing(lambda: temporary.replace(path))
    finally:
        if temporary.exists():
            retry_windows_sharing(lambda: temporary.unlink(missing_ok=True))


def _profile_runs(prefix, cwd, env, deadline, probe_argv=("/bin/true",)):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise JobPreparationStopped("Job deadline expired before isolation qualification")
    try:
        return subprocess.run([*prefix, *probe_argv], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=min(5, remaining)).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _gpu_device_paths(uuids):
    """Use driver-reported physical UUID to device-minor mappings without opening a GPU."""
    if not uuids:
        return []
    found = {}
    try:
        for info in Path("/proc/driver/nvidia/gpus").glob("*/information"):
            fields = dict(line.split(":", 1) for line in info.read_text().splitlines() if ":" in line)
            minor = fields.get("Device Minor", "").strip()
            uuid = fields.get("GPU UUID", "").strip()
            if uuid in uuids and re.fullmatch("[0-9]+", minor):
                found[uuid] = Path("/dev", "nvidia" + minor)
        if set(found) == set(uuids):
            nodes = [*found.values(), Path("/dev/nvidiactl")]
            nodes.extend(p for p in (Path("/dev/nvidia-uvm"), Path("/dev/nvidia-uvm-tools")) if p.exists())
            if all(p.is_char_device() for p in nodes):
                return nodes
    except OSError:
        pass
    return None


def supports_blackbox_landlock(probe: landlock.LandlockProbe) -> bool:
    return bool(probe.supported and probe.handled_access_fs & landlock.FS_TRUNCATE and (probe.abi_version or 0) >= 3)


def probe_blackbox_isolation(requested: str | None, deadline: float) -> dict:
    """Qualify only a disposable CPU profile. The worker repeats this with actual mounts and devices."""
    with tempfile.TemporaryDirectory(prefix="job-probe-") as scratch:
        controls, _ = _isolation(requested, Path(scratch), (), {"PATH": os.defpath}, (), deadline)
        return controls


def _isolation(requested, cwd, readonly, env, devices, deadline, *, probe_argv=("/bin/true",)):
    controls = {"network_isolated": False, "device_control": "CUDA_VISIBLE_DEVICES" if devices else "host"}
    if requested == "isolated_env":
        return {**controls, "effective_isolation": "isolated_env", "confinement_enforced": False}, []
    requested = requested or "auto_bwrap_or_fallback"
    controls["confinement_enforced"] = True
    if requested == "auto_bwrap_or_fallback" and sys.platform == "linux" and (bwrap := shutil.which("bwrap")):
        prefix = [bwrap, "--die-with-parent", "--unshare-net", "--unshare-pid", "--new-session",
                  "--ro-bind", "/", "/", "--proc", "/proc",
                  *(["--dev-bind", "/dev", "/dev"] if devices else ["--dev", "/dev"]),
                  "--bind", str(cwd), str(cwd), "--chdir", str(cwd), "--"]
        if _profile_runs(prefix, cwd, env, deadline, probe_argv):
            return {**controls, "effective_isolation": "bwrap", "network_isolated": True}, prefix
    if requested in ("auto_bwrap_or_fallback", "landlock"):
        probe = landlock.probe_landlock()
        # Sealed inputs require the kernel to mediate truncation outside the writable workspace.
        if supports_blackbox_landlock(probe):
            nodes = _gpu_device_paths(devices)
            if nodes is not None:
                policy = landlock.build_policy("landlock-workspace", workspace=cwd, extra_readonly_paths=readonly,
                                               extra_writable_paths=nodes)
                prefix = [sys.executable, "-I", landlock.__file__, *landlock.wrap_command(["/bin/true"], policy)[3:-1]]
                if _profile_runs(prefix, cwd, env, deadline, probe_argv):
                    return {**controls, "effective_isolation": "landlock", "abi_version": probe.abi_version,
                            "handled_access_fs": probe.handled_access_fs}, prefix
    raise ValueError("Required filesystem confinement could not be enforced")


# Preserve argv[0] for relocatable interpreters. Seal the exact bytes that will
# execute, including after a GPU queue wait. The original inode may be writable.
_PINNED_LINUX = """import ctypes, fcntl, hashlib, os, shutil, sys
digest, *argv = sys.argv[1:]
# Some supported Python builds omit the Linux constants despite kernel support.
libc = ctypes.CDLL(None, use_errno=True)
fd = libc.memfd_create(b"job-executable", 3)  # MFD_CLOEXEC | MFD_ALLOW_SEALING
if fd < 0:
    raise OSError(ctypes.get_errno(), "Cannot create sealed Job executable")
with open(argv[0], "rb") as source, os.fdopen(fd, "w+b") as image:
    shutil.copyfileobj(source, image, 1048576)
    image.flush()
    fcntl.fcntl(fd, 1033, 15)  # F_ADD_SEALS: SEAL, SHRINK, GROW, WRITE
    image.seek(0)
    if hashlib.file_digest(image, "sha256").hexdigest() != digest:
        raise SystemExit("Job executable digest changed before exec")
    os.execve(fd, argv, os.environ)
"""

# Windows launches by pathname. Hold the resolved ancestors against rename,
# and deny writes and deletion of the verified image until the child exits.
_PINNED_WINDOWS = """import _winapi, contextlib, hashlib, msvcrt, os, pathlib, stat, subprocess, sys
digest, *argv = sys.argv[1:]
path = pathlib.Path(argv[0]).resolve(strict=True)
with contextlib.ExitStack() as stack:
    for parent in reversed(path.parents):
        # FILE_TRAVERSE | FILE_READ_ATTRIBUTES, FILE_SHARE_READ | FILE_SHARE_WRITE (no FILE_SHARE_DELETE),
        # FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT.
        h = _winapi.CreateFile(str(parent), 0xA0, 3, 0, _winapi.OPEN_EXISTING, 0x02200000, 0)
        stack.callback(_winapi.CloseHandle, h)
        if parent.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise SystemExit("Job executable parent changed before launch")
    h = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 1, 0, _winapi.OPEN_EXISTING, 0x00200000, 0)
    image = stack.enter_context(os.fdopen(msvcrt.open_osfhandle(h, os.O_RDONLY | os.O_BINARY), "rb"))
    if (path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or hashlib.file_digest(image, "sha256").hexdigest() != digest):
        raise SystemExit("Job executable changed before launch")
    raise SystemExit(subprocess.call(argv, executable=str(path)))
"""


def _verify_pin(path, digest, check, destination=None, *, executable=False):
    hasher = hashlib.sha256()
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Pinned executable or driver must be a regular file")
        if executable:
            magic = stream.read(4)
            if (os.name == "nt" and not magic.startswith(b"MZ")) or (os.name != "nt" and magic != b"\x7fELF"):
                raise ValueError("Pinned executable must be a native image. Pin the interpreter and its script separately")
            stream.seek(0)
        while True:
            check()
            chunk = stream.read(1_048_576)
            if not chunk:
                break
            hasher.update(chunk)
            if destination is not None:
                destination.write(chunk)
    if hasher.hexdigest() != digest:
        raise ValueError("Pinned job executable or driver digest changed")


def blackbox_command(spec: JobSpec, root: Path, source_cwd: Path, devices: tuple[str, ...], deadline: float,
                     stop_requested=None) -> tuple[tuple[str, ...], Path, dict]:
    """Prepare the same private payload and filesystem profile for CPU and leased launches."""
    def check():
        if time.monotonic() >= deadline or (stop_requested and stop_requested()):
            raise JobPreparationStopped("Black-box payload was stopped during preparation")

    check()
    output = root / "declared-outputs"
    output.mkdir(mode=0o700)
    inputs = root.parent / "inputs"
    env = {name: os.environ[name] for name in spec.env_allowlist or () if name in os.environ}
    env["ERGORA_OUTPUT_DIR"] = str(output)
    env.pop("ERGORA_INPUT_DIR", None)
    if spec.staged_inputs:
        if not inputs.is_dir():
            raise ValueError("Missing staged Job inputs")
        env["ERGORA_INPUT_DIR"] = str(inputs)
    argv = list(spec.command)
    argv[0] = processes.resolve_program(argv[0], source_cwd)
    readonly = [Path(argv[0]).resolve()]
    if spec.staged_inputs:
        readonly.append(inputs)
    executable_digest = spec.executable_sha256
    if spec.driver_sha256 is not None and spec.driver_arg == 0:
        if executable_digest is not None and executable_digest != spec.driver_sha256:
            raise ValueError("Conflicting executable and driver digest")
        executable_digest = spec.driver_sha256
    host_python = os.path.samefile(argv[0], sys.executable)
    verifier = None if host_python else executable_digest
    if spec.driver_sha256 is not None and spec.driver_arg:
        # A data argument can be pinned too. Only the direct, isolated Python
        # script form establishes that the selected driver is the entry point.
        verifier = None
        if (executable_digest and spec.driver_arg == 2 and argv[1] == "-I"
                and host_python and not argv[2].startswith("-")):
            _verify_pin(sys.executable, executable_digest, check)
            verifier = hashlib.sha256(
                json.dumps(
                    {"executable_sha256": executable_digest, "driver_arg": 2, "driver_sha256": spec.driver_sha256},
                    sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
                ).encode("utf-8")
            ).hexdigest()
        source = source_cwd / argv[spec.driver_arg]
        if not source.is_file():
            raise ValueError("Pinned job driver must be a regular file")
        pinned = root / "driver" / source.name
        pinned.parent.mkdir(mode=0o700)
        with pinned.open("xb") as dest:
            _verify_pin(source, spec.driver_sha256, check, dest)
        pinned.chmod(0o555 if source.stat().st_mode & 0o111 else 0o444)
        argv[spec.driver_arg] = str(pinned)
        readonly.append(pinned)
    probe_argv: tuple[str, ...] = ("/bin/true",)
    if executable_digest:
        _verify_pin(argv[0], executable_digest, check, executable=True)
        launcher = _PINNED_WINDOWS if os.name == "nt" else _PINNED_LINUX
        if os.name != "nt" and spec.isolation != "isolated_env":
            # Probe sealed-memfd execution under each confinement backend so hosts where
            # bwrap/AppArmor restricts memfd exec fall back to Landlock cleanly.
            probe_digest = (executable_digest if host_python
                            else hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest())
            probe_argv = (sys.executable, "-I", "-c", _PINNED_LINUX, probe_digest, sys.executable, "-I", "-c", "pass")
        argv = [sys.executable, "-I", "-c", launcher, executable_digest, *argv]
    controls, prefix = _isolation(spec.isolation, output, readonly, env, devices, deadline, probe_argv=probe_argv)
    check()
    publish(root / "isolation.json", {**controls, "verifier_sha256": verifier})
    return tuple([*prefix, *argv]), output, env


def main() -> None:
    request = json.load(sys.stdin)
    root = Path(request["directory"])
    deadline = request["deadline"]
    stop_reason = None

    def stopped():
        nonlocal stop_reason
        if stop_reason is None:
            if (root / "cancel").exists():
                stop_reason = "cancelled"
            elif time.monotonic() >= deadline:
                stop_reason = "timed_out"
        return stop_reason is not None

    supervised = sys.platform == "linux"
    if supervised:

        def stop(signum, frame):
            nonlocal stop_reason
            stop_reason = stop_reason or "cancelled"

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        publish(root / "owner.json", processes.identity(os.getpid()))
    result = processes.run(
        request["command"],
        Path(request["cwd"]),
        root / "output",
        None,
        env=request.get("env"),
        deadline=None if supervised else deadline,
        supervised=supervised,
        record_lifecycle=supervised,
        stop_requested=stopped,
    )
    if result["status"] == "cancelled" and stop_reason:
        result["status"] = stop_reason
    publish(root / "result.json", result)


if __name__ == "__main__":
    main()
