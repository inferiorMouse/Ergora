"""Tests for optional/relaxed Linux Landlock LSM filesystem isolation."""

from __future__ import annotations

import contextlib
import errno
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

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
    assert wrapped[1:4] == ["-I", "-m", "ergora.runtime.landlock"]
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

    # On Linux ABI >= 4 (e.g. Hosted Linux CI), verify real kernel Landlock TCP bind/connect restriction!
    (checkout / "ergora.py").write_text("raise RuntimeError('SHADOWED_BY_CANDIDATE')\n", encoding="utf-8")
    abi4_policy = landlock.build_acceptance_policy(
        scratch,
        extra_readonly_paths=(checkout, *landlock.executable_readonly_roots(sys.executable)),
        min_abi=4,
        restrict_tcp_network=True,
    )
    abi4_file = scratch / ".abi4-policy.json"
    abi4_file.write_text(json.dumps(abi4_policy.to_dict()), encoding="utf-8")
    tcp_check = (
        "import os, socket; "
        "assert os.getcwd() != ''; "
        "s = socket.socket(socket.AF_INET, socket.SOCK_STREAM); "
        "try:\n"
        "    s.bind(('127.0.0.1', 0))\n"
        "    raise SystemExit(2)\n"
        "except PermissionError:\n"
        "    print('TCP_DENIED')\n"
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
    assert "TCP_DENIED" in proc.stdout
