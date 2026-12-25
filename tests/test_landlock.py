"""Tests for optional/relaxed Linux Landlock LSM filesystem isolation."""

from __future__ import annotations

import contextlib
import errno
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from ergora.agents.backend_adapters import antigravity, grant_walk
from ergora.autopilot.workspace.execution import recovery as ws_recovery
from ergora.autopilot.workspace.execution import supervision as ws_supervision
from ergora.definitions import packages
from ergora.runtime import landlock

_CHILD_PROBE_SCRIPT = """
import json, os, socket, sys
from pathlib import Path

workspace = Path(sys.argv[1])
collab = Path(sys.argv[2])
readonly_dir = Path(sys.argv[3])
forbidden = Path(sys.argv[4])
tmp_probe = Path(sys.argv[5])

out = {}

# 1. Workspace write/read/delete must succeed
ws_file = workspace / "ok.txt"
ws_file.write_text("workspace-ok", encoding="utf-8")
out["workspace_write"] = ws_file.read_text(encoding="utf-8") == "workspace-ok"
ws_file.unlink()

# 2. Extra whitelisted writable dir (e.g. coordination dir) must succeed
collab_file = collab / "note.txt"
collab_file.write_text("collab-ok", encoding="utf-8")
out["collab_write"] = collab_file.read_text(encoding="utf-8") == "collab-ok"

# 3. Read-only allowlisted dir: read succeeds, write denied
out["readonly_read"] = (readonly_dir / "info.txt").read_text(encoding="utf-8") == "ro-data"
try:
    (readonly_dir / "mut.txt").write_text("nope", encoding="utf-8")
    out["readonly_write_denied"] = False
except PermissionError:
    out["readonly_write_denied"] = True

# 4. Forbidden sibling dir: both read and write denied
try:
    (forbidden / "secret.txt").read_text(encoding="utf-8")
    out["forbidden_read_denied"] = False
except PermissionError:
    out["forbidden_read_denied"] = True
try:
    (forbidden / "escape.txt").write_text("escape", encoding="utf-8")
    out["forbidden_write_denied"] = False
except PermissionError:
    out["forbidden_write_denied"] = True

# 5. Ambient /tmp probe
try:
    tmp_probe.write_text("tmp-ok", encoding="utf-8")
    tmp_probe.unlink()
    out["tmp_writable"] = True
except PermissionError:
    out["tmp_writable"] = False

# 6. Network must NOT be isolated (real loopback TCP roundtrip)
srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.bind(("127.0.0.1", 0))
srv.listen(1)
port = srv.getsockname()[1]
cli = socket.create_connection(("127.0.0.1", port), timeout=2)
conn, _ = srv.accept()
cli.sendall(b"ping")
out["network_unrestricted"] = conn.recv(4) == b"ping"
cli.close()
conn.close()
srv.close()

print(json.dumps(out, sort_keys=True))
"""


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    src_dir = str(Path(landlock.__file__).resolve().parents[2])
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_dir}:{existing}" if existing else src_dir
    return env


def _pick_non_tmp_probe_root(tmp_path: Path) -> Path:
    policy = landlock.build_policy("landlock-relaxed")
    allowed_roots = (*policy.readonly_paths, *policy.writable_paths)
    candidates = [
        tmp_path,
        Path.home() / ".cache" / "ergora-landlock-probe",
        Path(__file__).resolve().parents[1] / ".pytest-landlock-probe",
    ]
    for candidate in candidates:
        if any(candidate.resolve().is_relative_to(root) for root in allowed_roots):
            continue
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            return candidate
        except OSError:
            continue
    pytest.skip("No writable probe directory outside the default Landlock roots")


def test_probe_and_policy_validation_and_roundtrip(tmp_path):
    probe = landlock.probe_landlock()
    payload = probe.to_dict()
    assert set(payload) == {"supported", "abi_version", "platform", "machine", "handled_access_fs", "reason"}
    if sys.platform == "linux" and probe.supported:
        assert probe.abi_version is not None and probe.abi_version >= 1
        assert probe.handled_access_fs >= 0x1FFF

    ws = tmp_path / "ws"
    ws.mkdir()
    extra = tmp_path / "coord"
    extra.mkdir()
    policy = landlock.build_policy("landlock-relaxed", workspace=ws, extra_writable_paths=[extra])
    assert policy.network_isolated is False
    assert ws.resolve() in policy.writable_paths
    assert extra.resolve() in policy.writable_paths
    assert landlock.LandlockPolicy.from_dict(policy.to_dict()) == policy

    with pytest.raises(ValueError, match="Unsupported isolation mode"):
        landlock.build_policy("bubblewrap", workspace=ws)
    with pytest.raises(ValueError, match="requires an explicit workspace"):
        landlock.build_policy("landlock-workspace")
    with pytest.raises(ValueError, match="network_isolated must be False"):
        landlock.LandlockPolicy(mode="landlock-relaxed", workspace=ws, network_isolated=True)
    with pytest.raises(ValueError, match="sequence of paths"):
        landlock.build_policy("landlock-relaxed", workspace=ws, extra_writable_paths=str(extra))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Invalid path"):
        landlock.build_policy("landlock-relaxed", workspace="bad\x00path")
    with pytest.raises(ValueError, match="schema_version"):
        landlock.LandlockPolicy.from_dict({"schema_version": True, "mode": "off"})
    with pytest.raises(ValueError, match="sequence of paths"):
        landlock.LandlockPolicy.from_dict({"mode": "off", "writable_paths": None})
    with pytest.raises(ValueError, match="requires an explicit workspace"):
        landlock.LandlockPolicy.from_dict({"mode": "landlock-workspace"})


def test_off_and_advisory_modes_do_not_enforce_and_wrap_is_noop(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    off_policy = landlock.build_policy("off", workspace=ws)
    assert landlock.apply_landlock(off_policy) == {"mode": "off", "enforced": False, "network_isolated": False}
    assert landlock.make_preexec_fn(off_policy) is None
    assert landlock.wrap_command(["echo", "hi"], off_policy) == ["echo", "hi"]

    adv_policy = landlock.build_policy("advisory", workspace=ws)
    receipt = landlock.apply_landlock(adv_policy)
    assert receipt["mode"] == "advisory" and receipt["enforced"] is False and receipt["network_isolated"] is False
    assert str(ws.resolve()) in receipt["planned_writable"]
    assert landlock.make_preexec_fn(adv_policy) is None
    assert landlock.wrap_command(["echo", "hi"], adv_policy) == ["echo", "hi"]


def test_apply_landlock_fails_closed_when_unsupported_or_required_path_missing(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    policy = landlock.build_policy("landlock-relaxed", workspace=ws)
    monkeypatch.setattr(
        landlock,
        "probe_landlock",
        lambda: landlock.LandlockProbe(False, None, "linux", "x86_64", 0, "simulated disabled"),
    )
    with pytest.raises(RuntimeError, match="cannot be enforced"):
        landlock.apply_landlock(policy)

    missing_policy = landlock.build_policy("landlock-relaxed", workspace=tmp_path / "does-not-exist")
    monkeypatch.setattr(
        landlock,
        "probe_landlock",
        lambda: landlock.LandlockProbe(True, 1, "linux", "x86_64", 0x1FFF, "simulated abi v1"),
    )
    with pytest.raises(FileNotFoundError, match="does not exist"):
        landlock.apply_landlock(missing_policy)


@pytest.mark.skipif(not landlock.probe_landlock().supported, reason="Requires Linux kernel with Landlock LSM")
@pytest.mark.parametrize("use_policy_file", [False, True])
def test_kernel_enforces_landlock_relaxed_with_extra_writable_and_unrestricted_network(tmp_path, use_policy_file):
    # Relaxed mode allows /tmp; place the probe root outside /tmp so forbidden_dir is genuinely outside allowed roots.
    base_root = _pick_non_tmp_probe_root(tmp_path)
    run_dir = base_root / f"relaxed-{os.getpid()}-{int(use_policy_file)}"
    ws = run_dir / "workspace"
    collab = run_dir / "collab"
    ro_dir = run_dir / "readonly"
    forbidden = run_dir / "forbidden"
    for directory in (ws, collab, ro_dir, forbidden):
        directory.mkdir(parents=True, exist_ok=True)
    (ro_dir / "info.txt").write_text("ro-data", encoding="utf-8")
    (forbidden / "secret.txt").write_text("top-secret", encoding="utf-8")

    try:
        policy = landlock.build_policy(
            "landlock-relaxed",
            workspace=ws,
            extra_writable_paths=[collab],
            extra_readonly_paths=[ro_dir],
        )
        policy_file = None
        if use_policy_file:
            policy_file = run_dir / "policy.json"
            policy_file.write_text(json.dumps(policy.to_dict()), encoding="utf-8")

        tmp_probe = Path("/tmp") / f"ergora-landlock-relaxed-probe-{os.getpid()}-{int(use_policy_file)}.txt"
        child_cmd = [sys.executable, "-c", _CHILD_PROBE_SCRIPT, str(ws), str(collab), str(ro_dir), str(forbidden), str(tmp_probe)]
        wrapped = landlock.wrap_command(child_cmd, policy, policy_file=policy_file)
        proc = subprocess.run(wrapped, capture_output=True, text=True, env=_child_env(), check=True, timeout=30)
        result = json.loads(proc.stdout)
        assert result == {
            "collab_write": True,
            "forbidden_read_denied": True,
            "forbidden_write_denied": True,
            "network_unrestricted": True,
            "readonly_read": True,
            "readonly_write_denied": True,
            "tmp_writable": True,
            "workspace_write": True,
        }
        assert not (forbidden / "escape.txt").exists()
        assert not (ro_dir / "mut.txt").exists()
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)
        if base_root != tmp_path:
            with contextlib.suppress(OSError):
                base_root.rmdir()


@pytest.mark.skipif(not landlock.probe_landlock().supported, reason="Requires Linux kernel with Landlock LSM")
def test_kernel_enforces_landlock_workspace_blocks_ambient_tmp_and_supports_preexec(tmp_path):
    ws = tmp_path / "workspace"
    collab = tmp_path / "collab"
    ro_dir = tmp_path / "readonly"
    forbidden = tmp_path / "forbidden"
    for directory in (ws, collab, ro_dir, forbidden):
        directory.mkdir(parents=True, exist_ok=True)
    (ro_dir / "info.txt").write_text("ro-data", encoding="utf-8")
    (forbidden / "secret.txt").write_text("top-secret", encoding="utf-8")

    policy = landlock.build_policy(
        "landlock-workspace",
        workspace=ws,
        extra_writable_paths=[collab],
        extra_readonly_paths=[ro_dir],
    )
    tmp_probe = Path("/tmp") / f"ergora-landlock-ws-probe-{os.getpid()}.txt"
    child_cmd = [sys.executable, "-c", _CHILD_PROBE_SCRIPT, str(ws), str(collab), str(ro_dir), str(forbidden), str(tmp_probe)]
    proc = subprocess.run(
        child_cmd,
        capture_output=True,
        text=True,
        env=_child_env(),
        preexec_fn=landlock.make_preexec_fn(policy),
        check=True,
        timeout=30,
    )
    result = json.loads(proc.stdout)
    assert result == {
        "collab_write": True,
        "forbidden_read_denied": True,
        "forbidden_write_denied": True,
        "network_unrestricted": True,
        "readonly_read": True,
        "readonly_write_denied": True,
        "tmp_writable": False,
        "workspace_write": True,
    }
    assert not tmp_probe.exists()


@pytest.mark.skipif(not landlock.probe_landlock().supported, reason="Requires Linux kernel with Landlock LSM")
def test_landlock_cli_probe_subcommand():
    proc = subprocess.run(
        [sys.executable, "-m", "ergora.runtime.landlock", "--probe"],
        capture_output=True,
        text=True,
        env=_child_env(),
        check=True,
        timeout=15,
    )
    data = json.loads(proc.stdout)
    assert data["supported"] is True and data["abi_version"] >= 1


def test_executable_readonly_roots_resolves_prefix_without_exposing_home(tmp_path):
    prefix = tmp_path / "toolchain-v1"
    bin_dir = prefix / "bin"
    lib_dir = prefix / "lib" / "pkg"
    bin_dir.mkdir(parents=True)
    lib_dir.mkdir(parents=True)
    target = lib_dir / "tool.js"
    target.write_text("#!/bin/sh\n", encoding="utf-8")
    link = bin_dir / "tool"
    link.symlink_to(target)

    roots = landlock.executable_readonly_roots(link)
    assert prefix.resolve() in roots
    assert Path.home().resolve() not in roots
    assert Path("/") not in roots
    assert landlock.executable_readonly_roots("definitely-nonexistent-binary-ergora") == ()


def test_runtime_roots_never_expose_root_or_home_and_workspace_excludes_dev_pts(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    ws_policy = landlock.build_policy("landlock-workspace", workspace=ws)
    assert Path("/dev/pts") not in ws_policy.writable_paths

    monkeypatch.setattr(sys, "prefix", "/")
    monkeypatch.setattr(sys, "base_prefix", str(Path.home()))
    monkeypatch.setattr(sys, "executable", str(Path.home() / "bin" / "python3"))
    roots = [path.resolve() for path in landlock._runtime_readonly_roots()]
    assert Path("/") not in roots
    assert Path.home().resolve() not in roots


@pytest.mark.skipif(not landlock.probe_landlock().supported, reason="Requires Linux kernel with Landlock LSM")
def test_enforce_rejects_symlinks_and_missing_directly_constructed_workspace(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "symlink_ws"
    link.symlink_to(target)

    direct_symlink_policy = landlock.LandlockPolicy(
        mode="landlock-workspace",
        workspace=link,
        writable_paths=(link,),
        required_paths=(link,),
    )
    with pytest.raises(OSError) as exc_info:
        landlock.apply_landlock(direct_symlink_policy)
    assert exc_info.value.errno == errno.ELOOP

    missing = tmp_path / "never-created"
    direct_missing = landlock.LandlockPolicy(
        mode="landlock-workspace",
        workspace=missing,
        writable_paths=(missing,),
        required_paths=(),
    )
    with pytest.raises(FileNotFoundError, match="does not exist"):
        landlock.apply_landlock(direct_missing)

    unlisted = landlock.LandlockPolicy(
        mode="landlock-workspace",
        workspace=target,
        writable_paths=(),
        required_paths=(),
    )
    with pytest.raises(ValueError, match="must be present in writable_paths"):
        landlock.apply_landlock(unlisted)


@pytest.mark.skipif(not landlock.probe_landlock().supported, reason="Requires Linux kernel with Landlock LSM")
def test_acceptance_probe_installs_each_filter_once_at_the_same_floor(monkeypatch, tmp_path):
    run = subprocess.run
    requests = []

    def observe(argv, **options):
        if "--probe-acceptance" in argv:
            requests.append((argv[argv.index("--min-abi") + 1], "--read-only" in argv))
        return run(argv, **options)

    monkeypatch.setattr(subprocess, "run", observe)
    landlock._probe_acceptance_child.cache_clear()
    for _ in range(2):
        assert landlock.probe_acceptance_sandbox(min_abi=1) == (True, None)
        assert landlock.probe_acceptance_sandbox(min_abi=1, read_only=True, excluded_roots=(tmp_path,)) == (True, None)
    assert requests == [("1", False), ("1", True)]
    assert not landlock.probe_acceptance_sandbox(min_abi=1, excluded_roots=(Path(sys.prefix),), read_only=True)[0]


@pytest.mark.parametrize("floor", [1, 4])
@pytest.mark.parametrize("read_only", [False, True])
def test_acceptance_probe_tier_is_independent_of_write_permissions(tmp_path, monkeypatch, floor, read_only):
    installed = []
    monkeypatch.setattr(landlock, "_install_confinement", lambda policy, config: installed.append(policy))
    args = ["--probe-acceptance", "--min-abi", str(floor), "--workspace", str(tmp_path)]
    assert landlock.main(args + (["--read-only"] if read_only else [])) == 0
    policy, = installed
    assert policy.min_abi == floor and policy.restrict_tcp_network is (floor == 4)
    assert (not policy.writable_paths) is read_only


@pytest.mark.parametrize(("component", "field", "value"), [
    ("landlock", "enforced", False), ("landlock", "handled_access_fs", 8191), ("landlock", "handled_access_net", 0),
    ("landlock", "tcp_network_restricted", False), ("landlock", "writable_paths", ["unexpected"]),
    ("landlock", "readonly_paths", []), ("seccomp", "enforced", False), ("seccomp", "read_only", False),
])
def test_probe_and_launch_reject_incomplete_installation(tmp_path, monkeypatch, component, field, value):
    def apply(policy):
        installed = {"mode": policy.mode, "enforced": True, "abi_version": 4, "handled_access_fs": 32767,
                     "handled_access_net": 3, "tcp_network_restricted": True, "writable_paths": [],
                     "readonly_paths": list(map(str, policy.readonly_paths))}
        if component == "landlock":
            installed[field] = value
        return installed

    def seccomp(*, read_only):
        assert read_only
        installed = {"profile": "acceptance", "enforced": True, "read_only": True}
        if component == "seccomp":
            installed[field] = value
        return installed

    monkeypatch.setattr(landlock, "apply_landlock", apply)
    monkeypatch.setattr(landlock, "apply_acceptance_rlimits", lambda **kw: None)
    monkeypatch.setattr(landlock, "apply_acceptance_seccomp", seccomp)
    with pytest.raises(RuntimeError, match="Installed acceptance controls differ"):
        landlock.main(["--probe-acceptance", "--min-abi", "4", "--read-only", "--workspace", str(tmp_path)])


@pytest.mark.skipif(not landlock.probe_landlock().supported, reason="Requires Linux kernel with Landlock LSM")
def test_complete_locked_library_checks_without_any_writable_grant(tmp_path):
    library, lock = tmp_path / "library", tmp_path / "lock.json"
    packages.write_preset_lock("template-forge", lock)
    assert packages.sync(library, lock)["installed"]
    abi = landlock.probe_landlock().abi_version
    assert abi is not None
    floor = 4 if abi >= 4 else 1
    source = Path(landlock.__file__).resolve().parents[2]
    policy = landlock.build_acceptance_policy(
        tmp_path, extra_readonly_paths=(source, *landlock.executable_readonly_roots(sys.executable)),
        min_abi=floor, restrict_tcp_network=floor == 4, read_only=True,
    )
    assert not policy.writable_paths
    policy_file = tmp_path / "policy.json"
    policy_file.write_text(json.dumps(policy.to_dict()))
    script = """
import sys, tempfile
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from ergora.definitions import packages
try:
    tempfile.TemporaryDirectory()
except OSError:
    pass
else:
    raise AssertionError("scratch available")
result = packages.sync(Path("library"), Path("lock.json"), check=True)
assert result["status"] == "ready" and not result["installed"] and not result["missing"]
"""
    argv = landlock.wrap_command(
        [sys.executable, "-I", "-B", "-c", script, str(source)], policy, policy_file=policy_file,
        isolated_python=True, seccomp_profile="acceptance", acceptance_controls=landlock.acceptance_controls(abi, floor, 0),
    )
    result = subprocess.run(argv, cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(not landlock.probe_landlock().supported, reason="Requires Linux kernel with Landlock LSM")
@pytest.mark.parametrize("same_mode", [True, False])
def test_changed_grants_cannot_earn_exec_ack(tmp_path, same_mode):
    abi = landlock.probe_landlock().abi_version
    assert abi is not None
    floor = 4 if abi >= 4 else 1
    original = tmp_path / "original"
    original.mkdir()
    policy = landlock.build_acceptance_policy(original, min_abi=floor, restrict_tcp_network=floor == 4, read_only=True)
    policy_file = tmp_path / "policy.json"
    read, write = os.pipe()
    argv = landlock.wrap_command(
        [sys.executable, "-I", "-B", "-c", "print('payload')"], policy, policy_file=policy_file,
        isolated_python=True, seccomp_profile="acceptance", subreaper=True, ack_fd=write, start_gate_stdin=True,
        acceptance_controls=landlock.acceptance_controls(abi, floor, 0),
    )
    substituted = landlock.build_acceptance_policy(tmp_path, min_abi=floor, restrict_tcp_network=floor == 4, read_only=same_mode)
    if same_mode:
        assert policy.writable_paths == substituted.writable_paths == ()
        assert len(policy.readonly_paths) == len(substituted.readonly_paths) and policy.readonly_paths != substituted.readonly_paths
    policy_file.write_text(json.dumps(substituted.to_dict()))
    with os.fdopen(read, "rb") as ack:
        with os.fdopen(write, "wb"):
            result = subprocess.run(argv, cwd=tmp_path, capture_output=True, input=b"G", pass_fds=(write,), timeout=10)
        assert result.returncode != 0 and not result.stdout and b"controls differ" in result.stderr
        assert ack.read(64).splitlines() == [b"F", b"R"]


def test_acceptance_policy_minimal_roots_isolated_python_and_abi4_tcp_restriction(tmp_path):
    """Acceptance Landlock policy uses minimal RO roots, isolated -I launcher, --chdir, and ABI v4 TCP deny."""
    scratch = tmp_path / "scratch"
    checkout = tmp_path / "checkout"
    scratch.mkdir()
    checkout.mkdir()

    policy = landlock.build_acceptance_policy(scratch, extra_readonly_paths=(checkout,))
    assert policy.min_abi == 4
    assert policy.restrict_tcp_network is True
    assert policy.network_isolated is False
    assert scratch.resolve() in policy.writable_paths
    assert checkout.resolve() in policy.readonly_paths
    for sensitive in (Path("/etc"), Path("/run"), Path("/sys"), Path.home()):
        assert sensitive not in policy.readonly_paths
        assert sensitive not in policy.writable_paths
    assert landlock.LandlockPolicy.from_dict(policy.to_dict()) == policy

    policy_file = scratch / ".policy.json"
    policy_file.write_text(json.dumps(policy.to_dict()), encoding="utf-8")
    wrapped = landlock.wrap_command(
        [sys.executable, "-c", "print('ok')"],
        policy,
        policy_file=policy_file,
        chdir=checkout,
        isolated_python=True,
        start_gate_stdin=True,
    )
    assert wrapped[1:5] == ["-I", "-B", "-S", str(Path(landlock.__file__).resolve())]
    assert "--chdir" in wrapped and "--start-gate-stdin" in wrapped

    if sys.platform != "linux":
        return
    probe = landlock.probe_landlock()
    if not probe.supported:
        return
    if (probe.abi_version or 0) < 4:
        with pytest.raises(RuntimeError, match="ABI >= 4"):
            landlock.apply_landlock(policy)
        # Plant malicious ergora.py inside checkout: python -I + cwd=scratch + --chdir checkout MUST NOT import it!
        (checkout / "ergora.py").write_text("raise RuntimeError('SHADOWED_BY_CANDIDATE')\n", encoding="utf-8")
        abi_policy = landlock.build_acceptance_policy(
            scratch,
            extra_readonly_paths=(checkout, *landlock.executable_readonly_roots(sys.executable)),
            min_abi=int(probe.abi_version or 1),
            restrict_tcp_network=False,
        )
        abi_file = scratch / ".abi-policy.json"
        abi_file.write_text(json.dumps(abi_policy.to_dict()), encoding="utf-8")
        cmd = landlock.wrap_command(
            [sys.executable, "-c", "import os; print(os.getcwd())"],
            abi_policy,
            policy_file=abi_file,
            chdir=checkout,
            isolated_python=True,
            start_gate_stdin=True,
        )
        proc = subprocess.run(cmd, cwd=str(scratch), input="G", capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr
        assert Path(proc.stdout.strip()).resolve() == checkout.resolve()
        return

    # On Linux ABI >= 4 (e.g. Hosted Linux CI), verify real kernel Landlock TCP bind AND connect restriction!
    import socket as _socket

    (checkout / "ergora.py").write_text("raise RuntimeError('SHADOWED_BY_CANDIDATE')\n", encoding="utf-8")
    abi4_policy = landlock.build_acceptance_policy(
        scratch,
        extra_readonly_paths=(checkout, *landlock.executable_readonly_roots(sys.executable)),
        min_abi=4,
        restrict_tcp_network=True,
    )
    abi4_file = scratch / ".abi4-policy.json"
    abi4_file.write_text(json.dumps(abi4_policy.to_dict()), encoding="utf-8")
    with _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        srv_port = srv.getsockname()[1]
        tcp_check = (
            "import os, socket\n"
            "assert os.getcwd() != ''\n"
            "s1 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
            "try:\n"
            "    s1.bind(('127.0.0.1', 0))\n"
            "    raise SystemExit(2)\n"
            "except PermissionError:\n"
            "    print('TCP_BIND_DENIED')\n"
            "finally:\n"
            "    s1.close()\n"
            "s2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
            "try:\n"
            f"    s2.connect(('127.0.0.1', {srv_port}))\n"
            "    raise SystemExit(3)\n"
            "except PermissionError:\n"
            "    print('TCP_CONNECT_DENIED')\n"
            "finally:\n"
            "    s2.close()\n"
        )
        cmd = landlock.wrap_command(
            [sys.executable, "-c", tcp_check],
            abi4_policy,
            policy_file=abi4_file,
            chdir=checkout,
            isolated_python=True,
            start_gate_stdin=True,
        )
        proc = subprocess.run(cmd, cwd=str(scratch), input="G", capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert "TCP_BIND_DENIED" in proc.stdout
    assert "TCP_CONNECT_DENIED" in proc.stdout


@pytest.mark.skipif(sys.platform != "linux" or not landlock.probe_landlock().supported, reason="Linux Landlock + seccomp test")
def test_acceptance_seccomp_subreaper_and_exec_ack_enforced(tmp_path: Path) -> None:
    """Verify seccomp-BPF blocks same-UID host authority, subreaper reaps env-scrubbed descendants, and ACK is kernel-atomic."""
    probe = landlock.probe_landlock()
    assert probe.abi_version is not None
    scratch = tmp_path / "scratch"
    checkout = tmp_path / "checkout"
    host_file = tmp_path / "host-owned.txt"
    scratch.mkdir()
    checkout.mkdir()
    host_file.write_text("do-not-chmod\n", encoding="utf-8")
    host_file.chmod(0o600)

    policy = landlock.build_acceptance_policy(
        scratch,
        extra_readonly_paths=(checkout, *landlock.executable_readonly_roots(sys.executable)),
        min_abi=probe.abi_version,
        restrict_tcp_network=(probe.abi_version >= 4),
    )
    # Policy must NOT expose parent-resolved /proc/self.
    assert not any(str(p).startswith("/proc") for p in policy.readonly_paths)
    pfile = scratch / ".seccomp-policy.json"
    pfile.write_text(json.dumps(policy.to_dict()), encoding="utf-8")

    # 1. Seccomp-BPF blocks chmod on host file, kill on driver PID, setsid, and sockets (TCP/UDP/AF_UNIX), while ACK == b"E".
    ack_r, ack_w = os.pipe()
    check_script = (
        "import errno, os, socket\n"
        f"host_path = {str(host_file)!r}\n"
        f"driver_pid = {os.getpid()}\n"
        "for label, fn in [\n"
        "    ('chmod', lambda: os.chmod(host_path, 0o777)),\n"
        "    ('kill', lambda: os.kill(driver_pid, 0)),\n"
        "    ('setsid', lambda: os.setsid()),\n"
        "    ('unix_sock', lambda: socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)),\n"
        "    ('udp_sock', lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM)),\n"
        "]:\n"
        "    try:\n"
        "        fn()\n"
        "        raise SystemExit(f'{label}_ALLOWED')\n"
        "    except PermissionError:\n"
        "        print(f'{label}_DENIED')\n"
    )
    cmd = landlock.wrap_command(
        [sys.executable, "-c", check_script],
        policy,
        policy_file=pfile,
        chdir=checkout,
        isolated_python=True,
        start_gate_stdin=True,
        seccomp_profile="acceptance",
        subreaper=True,
        ack_fd=ack_w,
    )
    proc = subprocess.Popen(
        cmd, cwd=str(scratch), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=(ack_w,),
    )
    os.close(ack_w)
    out, err = proc.communicate(input=b"G", timeout=15)
    ack = os.read(ack_r, 64)
    os.close(ack_r)
    assert proc.returncode == 0, err.decode("utf-8", errors="replace")
    assert ack.splitlines() == [b"E", b"R"]
    text = out.decode("utf-8", errors="replace")
    for label in ("chmod", "kill", "setsid", "unix_sock", "udp_sock"):
        assert f"{label}_DENIED" in text
    assert (host_file.stat().st_mode & 0o777) == 0o600

    # 2. Failed execvp reports b"EX..." on ack_fd (distinguished from sandbox enforcement failure and payload exit).
    ack_r2, ack_w2 = os.pipe()
    cmd_bad = landlock.wrap_command(
        ["/nonexistent-ergora-binary-xyz"],
        policy,
        policy_file=pfile,
        chdir=checkout,
        isolated_python=True,
        start_gate_stdin=True,
        seccomp_profile="acceptance",
        subreaper=True,
        ack_fd=ack_w2,
    )
    proc2 = subprocess.Popen(
        cmd_bad, cwd=str(scratch), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=(ack_w2,),
    )
    os.close(ack_w2)
    proc2.communicate(input=b"G", timeout=15)
    ack2 = os.read(ack_r2, 64)
    os.close(ack_r2)
    assert any(line.startswith(b"EX") for line in ack2.splitlines())

    # 3. Real surviving, environment-scrubbed descendant is reaped by subreaper on normal exit AND on SIGTERM!
    import signal
    import time

    pid_file = scratch / "descendant.pid"
    spawn_script = (
        "import os, subprocess, sys, time\n"
        f"pid_file = {str(pid_file)!r}\n"
        "child = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import os, time; os.environ.clear(); time.sleep(60)'],\n"
        "    env={},\n"
        ")\n"
        "open(pid_file, 'w').write(str(child.pid))\n"
        "if len(sys.argv) > 1 and sys.argv[1] == 'stay':\n"
        "    time.sleep(60)\n"
    )
    # 3a. Parent exits immediately while env-scrubbed descendant tries to survive: subreaper kills & reaps before R!
    ack_r3, ack_w3 = os.pipe()
    cmd_desc = landlock.wrap_command(
        [sys.executable, "-c", spawn_script],
        policy,
        policy_file=pfile,
        chdir=checkout,
        isolated_python=True,
        start_gate_stdin=True,
        seccomp_profile="acceptance",
        subreaper=True,
        ack_fd=ack_w3,
    )
    proc3 = subprocess.Popen(
        cmd_desc, cwd=str(scratch), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=(ack_w3,),
    )
    os.close(ack_w3)
    proc3.communicate(input=b"G", timeout=15)
    ack3 = os.read(ack_r3, 64)
    os.close(ack_r3)
    assert ack3.splitlines() == [b"E", b"R"]
    desc_pid = int(pid_file.read_text(encoding="utf-8").strip())
    with pytest.raises(ProcessLookupError):
        os.kill(desc_pid, 0)

    # 3b. STOP / SIGTERM sent to subreaper while parent + env-scrubbed descendant are running kills whole tree and emits R!
    pid_file.unlink()
    ack_r4, ack_w4 = os.pipe()
    cmd_stop = landlock.wrap_command(
        [sys.executable, "-c", spawn_script, "stay"],
        policy,
        policy_file=pfile,
        chdir=checkout,
        isolated_python=True,
        start_gate_stdin=True,
        seccomp_profile="acceptance",
        subreaper=True,
        ack_fd=ack_w4,
    )
    proc4 = subprocess.Popen(
        cmd_stop, cwd=str(scratch), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=(ack_w4,),
    )
    os.close(ack_w4)
    assert proc4.stdin is not None
    proc4.stdin.write(b"G")
    proc4.stdin.flush()
    proc4.stdin.close()
    deadline = time.monotonic() + 10.0
    while not pid_file.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert pid_file.exists()
    desc_pid2 = int(pid_file.read_text(encoding="utf-8").strip())
    proc4.send_signal(signal.SIGTERM)
    proc4.wait(timeout=15)
    ack4 = os.read(ack_r4, 64)
    os.close(ack_r4)
    assert ack4.splitlines() == [b"E", b"R"]
    with pytest.raises(ProcessLookupError):
        os.kill(desc_pid2, 0)

    # 4. Default-deny seccomp-BPF blocks unshare(CLONE_NEWUSER) with EPERM!
    unshare_script = (
        "import ctypes, errno\n"
        "libc = ctypes.CDLL(None, use_errno=True)\n"
        "rc = libc.unshare(0x10000000)\n"
        "assert rc == -1 and ctypes.get_errno() == errno.EPERM, (rc, ctypes.get_errno())\n"
        "print('UNSHARE_DENIED')\n"
    )
    ack_r5, ack_w5 = os.pipe()
    cmd_un = landlock.wrap_command(
        [sys.executable, "-c", unshare_script],
        policy,
        policy_file=pfile,
        chdir=checkout,
        isolated_python=True,
        start_gate_stdin=True,
        seccomp_profile="acceptance",
        subreaper=True,
        ack_fd=ack_w5,
    )
    proc5 = subprocess.Popen(
        cmd_un, cwd=str(scratch), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=(ack_w5,),
    )
    os.close(ack_w5)
    out5, err5 = proc5.communicate(input=b"G", timeout=15)
    ack5 = os.read(ack_r5, 64)
    os.close(ack_r5)
    assert proc5.returncode == 0, err5.decode("utf-8", errors="replace")
    assert b"UNSHARE_DENIED" in out5
    assert ack5.splitlines() == [b"E", b"R"]


@pytest.mark.skipif(not landlock.probe_landlock().supported, reason="Requires Linux kernel with Landlock LSM")
def test_fcntl_filter_launcher_overlap_aggregate_limits_and_subreaper_loss(tmp_path):
    """Regressions: fcntl BPF filter, launcher overlap, RO overlap, aggregate limits, PF_FORKNOEXEC, and subreaper loss."""
    import signal
    import time


    probe = landlock.probe_landlock()
    abi = int(probe.abi_version or 1)
    scratch = tmp_path / "scratch"
    checkout = tmp_path / "checkout"
    scratch.mkdir()
    checkout.mkdir()

    # 1. Launcher runtime overlapping workspace is rejected fail-closed!
    ok_rt, err_rt = landlock.validate_acceptance_launcher_runtime([Path(sys.prefix)])
    assert not ok_rt and err_rt is not None and err_rt.startswith("sandbox_unavailable:")

    # 2. Effective Landlock RO grant set overlapping excluded workspace (e.g. /usr/src/repo) fails closed!
    with pytest.raises(ValueError, match="overlaps excluded root"):
        landlock.build_acceptance_policy(
            scratch,
            excluded_roots=(Path("/usr/src/example-repo"),),
            min_abi=abi,
            restrict_tcp_network=False,
        )

    policy = landlock.build_acceptance_policy(
        scratch,
        extra_readonly_paths=(checkout, *landlock.executable_readonly_roots(sys.executable)),
        min_abi=abi,
        restrict_tcp_network=abi >= 4,
    )
    pfile = tmp_path / "seccomp-policy.json"
    pfile.write_text(json.dumps(policy.to_dict()), encoding="utf-8")

    # 3. fcntl allows F_GETFL / F_SETFL(O_NONBLOCK), denies F_SETOWN / F_SETSIG / F_SETFL(O_ASYNC) & memfd_create with EPERM!
    fcntl_script = (
        "import ctypes, errno, fcntl, os, platform\n"
        "r, w = os.pipe()\n"
        "flags = fcntl.fcntl(r, fcntl.F_GETFL)\n"
        "fcntl.fcntl(r, fcntl.F_SETFL, flags | os.O_NONBLOCK)\n"
        "for op, arg in ((fcntl.F_SETOWN, os.getpid()), (10, 10), (fcntl.F_SETFL, flags | 0x2000)):\n"
        "    try:\n"
        "        fcntl.fcntl(r, op, arg)\n"
        "        raise AssertionError(f'op {op} unexpectedly succeeded')\n"
        "    except OSError as exc:\n"
        "        assert exc.errno == errno.EPERM, (op, exc.errno)\n"
        "libc = ctypes.CDLL(None, use_errno=True)\n"
        "m_nr = 319 if platform.machine().lower() in ('x86_64', 'amd64') else 279\n"
        "assert libc.syscall(ctypes.c_long(m_nr), b'x', ctypes.c_uint(0)) == -1 and ctypes.get_errno() == errno.EPERM\n"
        "print('FCNTL_OK')\n"
    )
    ack_r, ack_w = os.pipe()
    reap_rcpt = tmp_path / "accept-r6ok.reaped.json"
    cmd_fcntl = landlock.wrap_command(
        [sys.executable, "-c", fcntl_script],
        policy,
        policy_file=pfile,
        chdir=checkout,
        isolated_python=True,
        start_gate_stdin=True,
        seccomp_profile="acceptance",
        subreaper=True,
        ack_fd=ack_w,
        limits=landlock.SubreaperLimits(reap_receipt=reap_rcpt),
    )
    proc = subprocess.Popen(
        cmd_fcntl, cwd=str(scratch), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=(ack_w,),
    )
    os.close(ack_w)
    out, err = proc.communicate(input=b"G", timeout=15)
    ack = os.read(ack_r, 64)
    os.close(ack_r)
    assert proc.returncode == 0, err.decode("utf-8", errors="replace")
    assert b"FCNTL_OK" in out
    assert ack.splitlines() == [b"E", b"R"]
    assert reap_rcpt.is_file() and json.loads(reap_rcpt.read_text(encoding="utf-8"))["reaped"] is True

    # 4. Aggregate scratch byte limit kills multi-file output exceeding cap while each file stays under RLIMIT_FSIZE!
    scratch_fill = (
        "import os, time\n"
        "root = os.environ['TMPDIR']\n"
        "for i in range(6):\n"
        "    open(os.path.join(root, f'chunk-{i}.bin'), 'wb').write(b'x' * 24576)\n"
        "time.sleep(5)\n"
    )
    ack_r2, ack_w2 = os.pipe()
    cmd_lim = landlock.wrap_command(
        [sys.executable, "-c", scratch_fill],
        policy,
        policy_file=pfile,
        chdir=checkout,
        isolated_python=True,
        start_gate_stdin=True,
        seccomp_profile="acceptance",
        subreaper=True,
        ack_fd=ack_w2,
        limits=landlock.SubreaperLimits(max_scratch_bytes=65_536),
    )
    proc2 = subprocess.Popen(
        cmd_lim,
        cwd=str(scratch),
        env={**os.environ, "TMPDIR": str(scratch)},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        pass_fds=(ack_w2,),
    )
    os.close(ack_w2)
    proc2.communicate(input=b"G", timeout=15)
    ack2 = os.read(ack_r2, 64).splitlines()
    os.close(ack_r2)
    assert b"Lmax_scratch" in ack2 and b"R" in ack2

    # 5. _child_executed_execve distinguishes pre-exec zombie (PF_FORKNOEXEC set) from exec'd process!
    pid_pre = os.fork()
    if pid_pre == 0:
        os._exit(0)
    os.waitid(os.P_PID, pid_pre, os.WEXITED | os.WNOWAIT)
    assert landlock._child_executed_execve(pid_pre) is False
    os.waitpid(pid_pre, 0)

    # 6. Abrupt SIGKILL of subreaper while env-scrubbed grandchild survives -> cold recovery MUST refuse cleanup!
    run_dir = tmp_path / "run-sigkill"
    pid_file = scratch / "orphan.pid"
    spawn_orphan = (
        "import os, subprocess, sys, time\n"
        f"pid_file = {str(pid_file)!r}\n"
        "c = subprocess.Popen([sys.executable, '-c', 'import os, time; os.environ.clear(); time.sleep(60)'], env={})\n"
        "open(pid_file, 'w').write(str(c.pid))\n"
        "time.sleep(60)\n"
    )
    reap_kill = ws_supervision._acceptance_reap_receipt_path(run_dir, "aidkill1")
    reap_kill.parent.mkdir(parents=True, exist_ok=True)
    ack_r3, ack_w3 = os.pipe()
    cmd_kill = landlock.wrap_command(
        [sys.executable, "-c", spawn_orphan],
        policy,
        policy_file=pfile,
        chdir=checkout,
        isolated_python=True,
        start_gate_stdin=True,
        seccomp_profile="acceptance",
        subreaper=True,
        ack_fd=ack_w3,
        limits=landlock.SubreaperLimits(reap_receipt=reap_kill),
    )
    proc3 = subprocess.Popen(
        cmd_kill, cwd=str(scratch), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=(ack_w3,),
    )
    os.close(ack_w3)
    leader_path, _ = ws_supervision._record_acceptance_leader(
        run_dir, "aidkill1", proc3.pid, "ergora-accept-sigkill-marker", reap_receipt=reap_kill,
    )
    assert proc3.stdin is not None
    proc3.stdin.write(b"G")
    proc3.stdin.flush()
    proc3.stdin.close()
    deadline = time.monotonic() + 10.0
    while not pid_file.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert pid_file.exists()
    orphan_pid = int(pid_file.read_text(encoding="utf-8").strip())
    try:
        proc3.send_signal(signal.SIGKILL)
        proc3.wait(timeout=10)
        os.close(ack_r3)
        assert not reap_kill.exists()
        ok_rec, detail_rec = ws_recovery._reconcile_acceptance_leader_file(leader_path)
        assert ok_rec is False and "durable whole-tree ECHILD receipt" in detail_rec
        assert leader_path.exists()
    finally:
        with contextlib.suppress(ProcessLookupError, OSError):
            os.kill(orphan_pid, signal.SIGKILL)


def _root_mount(path: Path, fstype: str = "xfs") -> str:
    dev = path.stat().st_dev
    return f"1 0 {os.major(dev)}:{os.minor(dev)} / / rw - {fstype} disk rw\n"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux mount namespace and dir_fd semantics")
@pytest.mark.parametrize("workers", [1, 4, 8, 16])
def test_grant_walk_counts_once_and_never_cancels_user_hardlinks(tmp_path, workers):
    """Measure syscall work, including the explicit-file + enclosing-directory case."""
    store = tmp_path / "checkout"
    store.mkdir()
    grant = tmp_path / "environment"
    packages = grant / ".venv" / "site-packages"
    packages.mkdir(parents=True)
    for number in range(12):
        package = packages / f"package{number}"
        package.mkdir()
        for index in range(24):
            (package / f"module{index}.py").touch()
    package = packages / "package11"
    (package / "cycle").symlink_to(grant, target_is_directory=True)
    limits = grant_walk.Limits(workers=workers)
    mounts = antigravity._parse_mountinfo_entries(_root_mount(grant))
    targets = {(store.stat().st_dev, store.stat().st_ino)}
    report = grant_walk.Scan(mounts, targets, limits).check([packages, package], [store])
    assert report["entries"] == 12 * 25 + 1
    assert not report["store_walk_activated"] and report["lstats"] == report["entries"] + 2
    assert report["elapsed_ms"] >= 0
    clean = antigravity._check_landlock_excludes_git_store((store,), [grant, grant], limits=limits)
    assert clean["entries"] == 303
    file = package / "module0.py"
    # Linking *from* the already visited tree leaves the grant parent timestamps unchanged.
    os.link(file, store / "secret")
    for grants in ([grant, file], [file, grant], [grant], [file]):
        with pytest.raises(ValueError, match="exposes a hard link"):
            antigravity._check_landlock_excludes_git_store((store,), grants, limits=limits)
    alias = tmp_path / "alias"
    alias.symlink_to(store, target_is_directory=True)
    with pytest.raises(ValueError, match="overlaps raw Git"):
        antigravity._check_landlock_excludes_git_store((store,), [alias], limits=limits)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux mountinfo")
@pytest.mark.parametrize("fstype", ["binfmt_misc", "nfs4", "xfs"])
def test_stacked_mounts_keep_visible_type_and_unrelated_local_deduplication(tmp_path, fstype):
    local, stacked = tmp_path / "local", tmp_path / "mounts" / "stacked"
    child = local / "child"
    child.mkdir(parents=True)
    stacked.mkdir(parents=True)
    (child / "file").touch()
    (stacked / "file").touch()
    dev = local.stat().st_dev
    visible = "0:10002" if fstype == "binfmt_misc" else f"{os.major(dev)}:{os.minor(dev)}"
    table = (_root_mount(local) + f"2 1 0:10001 / {stacked} rw - autofs systemd rw\n"
             f"3 2 {visible} / {stacked} rw - {fstype} visible rw\n")
    mounts = antigravity._parse_mountinfo_entries(table)
    scan = grant_walk.Scan(mounts, {(dev, 0)}, grant_walk.Limits())
    assert scan.mounts.filesystem(stacked / "file") == mounts[-1]
    assert str(stacked.parent) in scan.mounts.ancestors
    report = scan.check([local, child], [])
    assert report["entries"] == 2
    assert not report["store_walk_activated"]
    remote = grant_walk.Scan(mounts, {(dev, 0)}, grant_walk.Limits())
    assert remote.check([stacked], [])["store_walk_activated"]
    assert remote.workers == (16 if fstype == "nfs4" else 1)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux mountinfo")
@pytest.mark.parametrize("fstype", ["stacked-nfs4", "fuse.sshfs", "incomplete"])
def test_grant_walk_compares_single_link_inodes_on_untrusted_mounts(tmp_path, monkeypatch, fstype):
    store, grant = tmp_path / "checkout", tmp_path / "environment"
    store.mkdir()
    packages = grant / ".venv" / "site-packages"
    packages.mkdir(parents=True)
    (packages / "clean").touch()
    secret = store / "secret"
    secret.touch()
    inode = secret.stat().st_dev, secret.stat().st_ino
    targets = {(store.stat().st_dev, store.stat().st_ino)}
    table = _root_mount(store) + "torn-record\n" if fstype == "incomplete" else _root_mount(store, fstype)
    if fstype == "stacked-nfs4":
        table = _root_mount(store) + _root_mount(store, "nfs4").replace("1 0 ", "2 1 ")
    mounts = antigravity._parse_mountinfo_entries(table)

    def single_link(read_stat):
        def read(*args, **kwargs):
            info = read_stat(*args, **kwargs)
            if (info.st_dev, info.st_ino) != inode:
                return info
            fields = list(info)
            fields[stat.ST_NLINK] = 1
            return os.stat_result(fields)
        return read

    monkeypatch.setattr(os.DirEntry, "stat", single_link(os.DirEntry.stat))
    monkeypatch.setattr(Path, "lstat", single_link(Path.lstat))
    limits = grant_walk.Limits()
    clean = grant_walk.Scan(mounts, targets, limits).check([grant, packages], [store])
    assert clean["store_walk_activated"] and clean["entries"] >= 4
    linked = packages / "linked"
    os.link(secret, linked)
    assert linked.lstat().st_nlink == 1
    for path in (grant, linked):
        with pytest.raises(ValueError, match="exposes a hard link"):
            grant_walk.Scan(mounts, targets, limits).check([path], [store])


@pytest.mark.skipif(sys.platform != "linux", reason="Linux mountinfo")
@pytest.mark.parametrize("fstype", ["xfs", "overlay", "btrfs", "fuse.sshfs", "nfs4", "unknown", "incomplete", "mixed"])
def test_device_pruning_requires_valid_mount_and_no_return_route(tmp_path, fstype):
    grant = tmp_path / "grant"
    grant.mkdir()
    (grant / "child").mkdir()
    (grant / "child" / "leaf").touch()
    device = grant.stat().st_dev
    other = os.makedev(0, 10001)
    target = {(other, 42)}
    header = _root_mount(grant, fstype)
    records = header + f"2 1 0:10001 / {tmp_path}/protected rw - ext4 disk rw\n"
    if fstype == "incomplete":
        records = records.replace(fstype, "xfs") + "torn-record\n"
    if fstype == "mixed":
        records = records.replace(fstype, "xfs") + (
            f"4 1 {os.major(device)}:{os.minor(device)} / /other rw - fuse.sshfs disk rw\n")
    mounts = antigravity._parse_mountinfo_entries(records)
    result = grant_walk.Scan(mounts, target, grant_walk.Limits()).check([grant], [])
    assert result["entries"] == (0 if fstype in {"xfs", "nfs4"} else 2)
    # Even on an unknown grant mount, the observed leaf device is disjoint
    # from the known store. An incomplete mount table cannot prove that.
    assert result["store_walk_activated"] is (fstype == "incomplete")
    # A mount returning to a target device below a different device keeps all its ancestors.
    records += f"3 1 0:10001 /other {grant}/child rw - ext4 disk rw\n"
    mounts = antigravity._parse_mountinfo_entries(records)
    result = grant_walk.Scan(mounts, target, grant_walk.Limits()).check([grant], [])
    assert result["entries"] == 2


@pytest.mark.skipif(sys.platform != "linux", reason="Linux mountinfo")
def test_mixed_launcher_roots_skip_only_files_disjoint_from_the_nfs_store(tmp_path, monkeypatch):
    store, runtime = tmp_path / "checkout", tmp_path / "runtime"
    store.mkdir()
    runtime.mkdir()
    protected = store / "private"
    protected.touch()
    tool = runtime / "binary"
    tool.touch()
    os.link(tool, runtime / "other-name")
    dev = store.stat().st_dev
    table = (f"1 0 0:10001 / / rw - overlay overlay rw\n"
             f"2 1 {os.major(dev)}:{os.minor(dev)} /repository {store} rw - nfs disk rw\n")
    stat_entry = os.DirEntry.stat

    def mixed_mount(entry, **kwargs):
        info = stat_entry(entry, **kwargs)
        if entry.name in ("binary", "other-name"):
            fields = list(info)
            fields[stat.ST_DEV] = os.makedev(0, 10001)
            return os.stat_result(fields)
        return info

    monkeypatch.setattr(os.DirEntry, "stat", mixed_mount)
    monkeypatch.setattr(antigravity, "_read_mountinfo", lambda: antigravity._parse_mountinfo_entries(table))
    report = antigravity._check_landlock_excludes_git_store((store,), [runtime])
    assert report["entries"] == 2 and not report["store_walk_activated"]
    nested = runtime / "mount"
    nested.mkdir()
    table += f"3 1 {os.major(dev)}:{os.minor(dev)} /runtime {nested} rw - nfs disk rw\n"
    os.link(protected, nested / "alias")
    with pytest.raises(ValueError, match="exposes a hard link"):
        antigravity._check_landlock_excludes_git_store((store,), [runtime])


@pytest.mark.skipif(sys.platform != "linux", reason="Linux directory descriptors")
def test_grant_walk_fails_closed_on_bounds_and_worker_errors(tmp_path, monkeypatch):
    grant, store = tmp_path / "environment", tmp_path / "checkout"
    store.mkdir()
    grant.mkdir()
    for index in range(8):
        (grant / str(index)).touch()
    for limits, reason in [(grant_walk.Limits(4, 30, 4), "entry limit.*5 entries"),
                           (grant_walk.Limits(timeout_seconds=0), "deadline.*0 entries")]:
        with pytest.raises(ValueError, match=reason + ".*largest root.*environment.*Reduce"):
            antigravity._check_landlock_excludes_git_store((store,), [grant], limits=limits)

    original = os.scandir

    def denied(fd):
        if isinstance(fd, int) and os.fstat(fd).st_ino == grant.stat().st_ino:
            raise PermissionError("denied")
        return original(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", denied)
        with pytest.raises(ValueError, match="Unable to verify hard-link isolation") as exc:
            antigravity._check_landlock_excludes_git_store((store,), [grant], limits=grant_walk.Limits(workers=4))
        assert isinstance(exc.value.__cause__, PermissionError)
    # When a hard-linked grant activates the store walk, bounds errors identify the triggering file.
    trigger = grant / "linked"
    trigger.touch()
    alias_dir = tmp_path / "other"
    alias_dir.mkdir()
    os.link(trigger, alias_dir / "alias")
    for i in range(6):
        (store / f"s{i}").touch()
    with pytest.raises(ValueError, match=r"first trigger '.*linked'"):
        antigravity._check_landlock_excludes_git_store(
            (store,), [trigger], limits=grant_walk.Limits(max_entries=3, workers=1)
        )
    with monkeypatch.context() as patch:
        def unreadable(entry, **kwargs):
            raise PermissionError("metadata unavailable")

        patch.setattr(os.DirEntry, "stat", unreadable)
        with pytest.raises(ValueError, match=r"environment/[0-7]: metadata unavailable"):
            antigravity._check_landlock_excludes_git_store((store,), [grant], limits=grant_walk.Limits(workers=4))
    assert not any(thread.name.startswith("landlock_") for thread in threading.enumerate())


@pytest.mark.skipif(sys.platform != "linux", reason="Linux O_NOFOLLOW and directory descriptors")
@pytest.mark.parametrize("replacement", ["symlink", "directory"])
def test_grant_walk_rejects_replacement_between_entry_stat_and_open(tmp_path, monkeypatch, replacement):
    root = tmp_path / "env"
    child = root / "nested"
    child.mkdir(parents=True)
    protected = tmp_path / "source"
    protected.mkdir()
    original = os.open
    opened = []

    def swap(path, flags, *args, **kwargs):
        if path == str(child):
            assert flags & os.O_NOFOLLOW and flags & os.O_DIRECTORY
            opened.append(path)
            child.rename(root / "previous")
            if replacement == "symlink":
                child.symlink_to(protected, target_is_directory=True)
            else:
                child.mkdir()
        return original(path, flags, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", swap)
        with pytest.raises(ValueError, match="Unable to verify hard-link isolation"):
            antigravity._check_landlock_excludes_git_store((protected,), [root], limits=grant_walk.Limits(workers=4))
    assert opened == [str(child)]
    assert not any(t.name.startswith("landlock_") for t in threading.enumerate())


@pytest.mark.skipif(sys.platform != "linux" or os.geteuid() == 0, reason="Unprivileged Linux directory search")
def test_grant_walk_does_not_use_d_type_in_place_of_entry_stat(tmp_path):
    root, protected = tmp_path / "env", tmp_path / "source"
    root.mkdir()
    protected.mkdir()
    (root / "unsearchable").touch()
    root.chmod(0o400)
    try:
        assert os.listdir(root) == ["unsearchable"]
        with pytest.raises(ValueError, match="Unable to verify hard-link isolation") as denied:
            antigravity._check_landlock_excludes_git_store((protected,), [root])
        assert isinstance(denied.value.__cause__, PermissionError)
    finally:
        root.chmod(0o700)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux mount namespace")
def test_grant_walk_still_checks_a_nested_alias_before_pruning(tmp_path):
    root = tmp_path / "grant"
    child = root / "alias"
    child.mkdir(parents=True)
    info = child.stat()
    dev = info.st_dev
    table = f"1 0 {os.major(dev)}:{os.minor(dev)} / / rw - xfs device rw\n"
    scan = grant_walk.Scan(antigravity._parse_mountinfo_entries(table), {(dev, info.st_ino)}, grant_walk.Limits())
    with pytest.raises(ValueError, match="overlaps raw Git"):
        scan.check([root], [])
    assert scan.entries == 1
