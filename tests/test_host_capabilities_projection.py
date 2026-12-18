"""Admission freezes host capabilities once. Rendering must work on a different host."""

import json
import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ergora.autopilot.dispatch import _invocation
from ergora.autopilot.prompts import _tasks
from ergora.autopilot.state import _projections
from ergora.execution import capabilities

_MOUNTS = Path("/proc/mounts")
_PARAMS = Path("/proc/driver/nvidia/params")
_STATUS = Path("/proc/self/status")


def _mounts(monkeypatch, table, *, params=None, status=None):
    files = {_MOUNTS: table, _PARAMS: params, _STATUS: status}
    reads = []

    def read(path, **kwargs):
        reads.append(path)
        content = files.get(path)
        if content is None:
            raise FileNotFoundError(path)
        if isinstance(content, OSError):
            raise content
        return content

    monkeypatch.setattr(capabilities, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(Path, "read_text", read)
    return reads


def _render(snapshot):
    lines = capabilities.render_host_workbench_lines(snapshot)
    assert all(line.isprintable() for line in lines)
    return "\n".join(lines)


def test_network_workspace_local_tmp_and_effective_path_frozen_for_cold_replay(monkeypatch, tmp_path):
    workspace = tmp_path / "project with spaces"
    runner = workspace / "scripts/ci/qualify.py"
    runner.parent.mkdir(parents=True)
    runner.touch()
    mount = str(workspace.resolve()).replace(" ", r"\040")
    reads = _mounts(monkeypatch, f"root / overlay rw 0 0\nserver {mount} nfs rw 0 0\nscratch /tmp xfs rw 0 0",
                    params="RmProfilingAdminOnly: 1\n", status="CapEff:\t0000000000000000\n")
    calls = []

    def which(tool):
        calls.append(tool)
        return "/tools/" + tool if tool in {"rg", "ast-grep", "nsys", "ncu", "sg"} else None

    def forbidden(*args, **kwargs):
        pytest.fail("This operation must not probe the live host")

    monkeypatch.setattr(capabilities.shutil, "which", which)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    snapshot = capabilities.probe_host_workbench(workspace)
    assert reads == [_MOUNTS, _PARAMS, _STATUS] and "sg" not in calls
    assert snapshot["profiler_counters"] == "admin-only"
    assert snapshot["tools"]["ast-grep"] and snapshot["tools"]["nsys"] and not snapshot["tools"]["jq"]
    assert snapshot["scratch_selection"] == "private" and snapshot["grouped_ci"]
    assert snapshot["workspace"] == {"fs_type": "nfs", "tier": "network"}
    assert snapshot["tmp"] == {"fs_type": "xfs", "tier": "local"}
    encoded = json.dumps(snapshot, allow_nan=False, sort_keys=True)
    assert str(workspace) not in encoded and "/tools" not in encoded and "/proc/" not in encoded
    assert encoded == json.dumps(capabilities.probe_host_workbench(str(workspace)), allow_nan=False, sort_keys=True)
    prompt = _render(snapshot)
    assert "NVIDIA performance counters: admin-only (ncu cannot collect hardware counters without elevated privilege)." in prompt
    assert "workspace=nfs" in prompt and "/tmp=xfs" in prompt
    assert "scripts/ci/qualify.py" in prompt
    monkeypatch.setattr(Path, "read_text", forbidden)
    monkeypatch.setattr(capabilities.os.path, "isfile", forbidden)
    monkeypatch.setattr(capabilities.shutil, "which", forbidden)
    assert _render(json.loads(encoded)) == prompt
    del snapshot["profiler_counters"]
    assert _render(snapshot) == "\n".join(line for line in prompt.splitlines() if "NVIDIA performance counters" not in line)


@pytest.mark.parametrize(("policy", "status"), [
    ("0", None),
    ("1", "Name:\tworker\nCapEff:\t0000000000200000\n"),
])
def test_ncu_counters_permitted_by_driver_or_effective_capability(monkeypatch, policy, status):
    reads = _mounts(monkeypatch, "", params=f"RmProfilingAdminOnly: {policy}\n", status=status)
    monkeypatch.setattr(capabilities.shutil, "which", lambda tool: "/bin/ncu" if tool == "ncu" else None)
    snapshot = capabilities.probe_host_workbench(".")
    assert reads == ([_MOUNTS, _PARAMS] if policy == "0" else [_MOUNTS, _PARAMS, _STATUS])
    assert snapshot["profiler_counters"] == "allowed"
    assert "NVIDIA performance counters: permitted (isolate high-overhead ncu profiling from timed windows)." in _render(snapshot)


@pytest.mark.parametrize("status", [
    "Name:\tworker\nCapEff:\t0000000000000000\n",
    "Name:\tcontainer\nCapEff:\t00000000a80425fb\n",
    "Name:\tnearly-all\nCapEff:\t00000000ffdfffff\n",
])
def test_ncu_counters_remain_admin_only_without_cap_sys_admin_bit(monkeypatch, status):
    _mounts(monkeypatch, "", params="RmProfilingAdminOnly: 1\n", status=status)
    monkeypatch.setattr(capabilities.shutil, "which", lambda tool: "/bin/ncu" if tool == "ncu" else None)
    snapshot = capabilities.probe_host_workbench(".")
    assert snapshot["profiler_counters"] == "admin-only"
    assert "NVIDIA performance counters: admin-only" in _render(snapshot)


@pytest.mark.parametrize(("params", "status"), [
    (None, None),
    ("unrelated: 0", None),
    ("RmProfilingAdminOnly: 1", PermissionError()),
    ("RmProfilingAdminOnly: 1", "CapPrm: 0000000000200000"),
])
def test_unknown_ncu_counter_policy_stays_silent(monkeypatch, params, status):
    _mounts(monkeypatch, "", params=params, status=status)
    monkeypatch.setattr(capabilities.shutil, "which", lambda tool: "/bin/ncu" if tool == "ncu" else None)
    snapshot = capabilities.probe_host_workbench(".")
    assert snapshot["profiler_counters"] == "unknown"
    assert "NVIDIA performance counters" not in _render(snapshot)


def test_absent_ncu_skips_counter_probe(monkeypatch):
    reads = _mounts(monkeypatch, "")
    monkeypatch.setattr(capabilities.shutil, "which", lambda tool: None)
    snapshot = capabilities.probe_host_workbench(".")
    assert reads == [_MOUNTS]
    assert "profiler_counters" not in snapshot
    assert "NVIDIA performance counters" not in _render(snapshot)


def test_longest_mount_component_and_symlink_target_override_parent(monkeypatch, tmp_path):
    local = tmp_path / "home" / "train"
    local.mkdir(parents=True)
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(local, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"Directory symlinks unavailable: {error}")
    network = local.parent.resolve()
    _mounts(monkeypatch, f"dev {local.resolve()} ext4 rw 0 0\nserver {network} nfs4 rw 0 0\ndev / overlay rw 0 0")
    snapshot = capabilities.probe_host_workbench(alias, tmp_dir=network / "training")
    assert snapshot["workspace"] == {"fs_type": "ext4", "tier": "local"}
    assert snapshot["tmp"] == {"fs_type": "nfs4", "tier": "network"}
    text = _render(snapshot)
    assert "scratch=nfs4" in text and "/tmp=" not in text and "--basetemp" not in text
    assert "qualify.py" not in text


@pytest.mark.parametrize("filesystem", ["nfs", "nfs4", "gpfs", "lustre", "ceph", "fuse.juicefs", "cifs", "smb3"])
def test_network_workspace_does_not_assume_tmp_is_local(monkeypatch, filesystem):
    _mounts(monkeypatch, f"dev / {filesystem} rw 0 0")
    monkeypatch.setattr(capabilities.shutil, "which", lambda tool: "/bin/sg" if tool == "sg" else None)
    snapshot = capabilities.probe_host_workbench("/checkout")
    assert snapshot["workspace"]["tier"] == snapshot["tmp"]["tier"] == "network"
    assert not any(snapshot["tools"].values())
    prompt = _render(snapshot)
    assert snapshot["scratch_selection"] == "unavailable" and filesystem in prompt


@pytest.mark.parametrize("filesystem", ["xfs", "ext4", "tmpfs", "overlay", "btrfs"])
def test_local_workspace_preserves_inherited_environment(monkeypatch, filesystem):
    _mounts(monkeypatch, f"dev / {filesystem} rw 0 0")
    monkeypatch.setattr(capabilities.shutil, "which", lambda tool: f"/tools/{tool}")
    snapshot = capabilities.probe_host_workbench("/checkout")
    assert snapshot["workspace"]["tier"] == snapshot["tmp"]["tier"] == "local"
    assert all(snapshot["tools"].values()) and snapshot["scratch_selection"] == "inherited"


@pytest.mark.parametrize("table", [PermissionError("no procfs"), "", "malformed\nbad relative ext4"])
def test_unavailable_or_malformed_linux_mounts_are_unknown(monkeypatch, table):
    _mounts(monkeypatch, table)
    snapshot = capabilities.probe_host_workbench("/checkout")
    assert snapshot["workspace"] == snapshot["tmp"] == {"fs_type": "unknown", "tier": "unknown"}
    assert "--basetemp" not in _render(snapshot)


def test_non_linux_never_reads_procfs_and_missing_ast_grep_cannot_be_supplied_by_sg(monkeypatch):
    monkeypatch.setattr(capabilities, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(Path, "read_text", lambda *a, **kw: pytest.fail("Unexpected procfs lookup"))
    monkeypatch.setattr(capabilities.shutil, "which", lambda tool: None if tool == "ast-grep" else "/bin/" + tool)
    snapshot = capabilities.probe_host_workbench(".")
    assert snapshot["workspace"] == snapshot["tmp"] == {"fs_type": "unknown", "tier": "unknown"}
    assert not snapshot["tools"]["ast-grep"]
    assert snapshot["profiler_counters"] == "unknown"


def test_unfamiliar_filesystem_preserves_type_without_leaking_unbounded_mount_text(monkeypatch):
    _mounts(monkeypatch, "dev / zfs rw 0 0\nother /tmp " + "x" * 1024 + " rw 0 0")
    snapshot = capabilities.probe_host_workbench("/checkout")
    assert snapshot["workspace"] == {"fs_type": "zfs", "tier": "unknown"}
    assert "workspace=zfs /tmp=unknown" in _render(snapshot)


@pytest.mark.parametrize("filesystem", ["nfs4", "gpfs", "lustre"])
@pytest.mark.parametrize("override", ["unset", "network", "local"])
def test_workspace_launcher_private_tmp_selection_cleanup_and_parent_environment(monkeypatch, tmp_path, filesystem, override):
    workspace = tmp_path / "remote"
    workspace.mkdir()
    scratch = workspace / "scratch" if override == "network" else tmp_path / "operator"
    scratch.mkdir()
    mounts = {Path("/tmp"): "ext4", workspace: filesystem}
    monkeypatch.setattr(capabilities, "_mount_types", lambda: mounts)
    if override == "unset":
        monkeypatch.delenv("TMPDIR", raising=False)
    else:
        monkeypatch.setenv("TMPDIR", str(scratch))
    inherited = os.getenv("TMPDIR")
    for abort in (False, True):
        try:
            with _invocation._workspace_environment(workspace, workspace / "drop") as env:
                assert env is not None
                current = Path(env["TMPDIR"])
                assert os.getenv("TMPDIR") == inherited
                assert env["ERGORA_WORKSPACE_DIR"] == str(workspace)
                assert env["ERGORA_ROUND_EVIDENCE_DIR"] == str(workspace / "drop")
                if override == "local":
                    assert current == scratch
                else:
                    assert current.parent == Path("/tmp")
                    assert stat.S_IMODE(current.stat().st_mode) == 0o700
                    (current / "owned").write_bytes(b"temporary")
                if abort:
                    raise InterruptedError("STOP")
        except InterruptedError:
            assert abort
        assert current.exists() is (override == "local")
        assert scratch.is_dir() and os.getenv("TMPDIR") == inherited


def test_network_launcher_resolves_relative_tmpdir_from_the_workspace(monkeypatch, tmp_path):
    workspace = tmp_path / "remote"
    scratch = workspace / "tmp"
    scratch.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(capabilities, "_mount_types", lambda: {workspace: "nfs", scratch: "xfs", Path("/tmp"): "ext4"})
    snapshot = capabilities.probe_host_workbench(workspace, "tmp")
    assert snapshot["scratch_selection"] == "inherited" and snapshot["tmp"]["tier"] == "local"
    with capabilities.workspace_scratch(workspace, "tmp") as selected:
        assert selected == "tmp"
    assert scratch.exists()


def test_launcher_preserves_local_workspace_and_reports_missing_local_scratch(monkeypatch, tmp_path):
    monkeypatch.delenv("TMPDIR", raising=False)
    for fs in ("xfs", "nfs"):
        monkeypatch.setattr(capabilities, "_mount_types", lambda fs=fs: {Path("/"): fs})
        with _invocation._workspace_environment(tmp_path) as env:
            assert env is not None and "TMPDIR" not in env
        snapshot = capabilities.probe_host_workbench(tmp_path)
        assert (snapshot["scratch_selection"] == "unavailable") is (fs == "nfs")
    with _invocation._workspace_environment(None) as env:
        assert env is None


def test_prompt_freezes_effective_launcher_path_and_projects_only_for_authorized_shell(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", "/custom/bin:/bin")
    monkeypatch.delenv("TMPDIR", raising=False)
    monkeypatch.setattr(capabilities, "_mount_types", lambda: {tmp_path: "nfs", Path("/tmp"): "tmpfs"})
    calls = []

    def which(tool, *, path):
        calls.append((tool, path))
        return f"/custom/bin/{tool}" if tool in {"ast-grep", "rg", "jq"} else None

    monkeypatch.setattr(capabilities.shutil, "which", which)
    leaf = {"path": "root/develop", "role": "implementer",
            "permissions": {"write": ["workspace"], "shell": True, "network": []}}
    readonly = {**leaf, "permissions": {**leaf["permissions"], "shell": False}}
    run = {"config": {"workspace_dir": str(tmp_path)}, "admission": {}, "round": 1, "initial_context": {},
           "leaves": [leaf], "node_states": {leaf["path"]: {}}, "projection_policy": _projections.PROJECTION_POLICY_V1}
    _tasks.freeze_host_workbench(run, readonly)
    assert not calls and not run["admission"]
    route = {"path": leaf["path"], "mode": "task-mcp", "tool": "antigravity-cli"}
    run["admission"]["routes"] = [route]
    _tasks.freeze_host_workbench(run, leaf)
    assert not calls
    route["mode"] = "workspace-task-mcp"
    _tasks.freeze_host_workbench(run, leaf)
    assert calls and all(path == os.environ["PATH"] for _, path in calls)
    snapshot = run["admission"]["host_workbench"]
    assert snapshot["scratch_selection"] == "private" and snapshot["tools"]["rg"]
    monkeypatch.setenv("PATH", "/changed")
    monkeypatch.setattr(capabilities, "probe_host_workbench", lambda *a, **kw: pytest.fail("re-probed"))
    _tasks.freeze_host_workbench(run, leaf)
    assert not _tasks._workspace_env_prefix_lines(run, readonly, 1)
    rendered = "\n".join(_tasks._workspace_env_prefix_lines(json.loads(json.dumps(run)), leaf, 1))
    assert _render(snapshot) in rendered
    assert "advisory_observations" not in rendered and "incumbent" not in rendered


def test_effective_path_resolves_from_workspace_and_separates_inaccessible_files(tmp_path, monkeypatch):
    workspace = tmp_path / "project"
    (workspace / "tools").mkdir(parents=True)
    (workspace / "tools/rg").touch(mode=0o600)
    (workspace / "jq").touch(mode=0o700)
    (tmp_path / "fd").touch(mode=0o700)
    monkeypatch.chdir(tmp_path)
    snapshot = capabilities.probe_host_workbench(workspace, launcher_path="tools" + os.pathsep)
    assert snapshot["inaccessible"] == ["rg"]
    assert snapshot["tools"]["jq"] and not snapshot["tools"]["fd"]
    view = _render(snapshot)
    assert "Inaccessible: rg" in view and "Missing: fd" in view and str(tmp_path) not in view


def test_workspace_scratch_creation_failure_is_visible_and_keeps_the_override(monkeypatch, tmp_path, caplog):
    workspace = tmp_path / "remote"
    workspace.mkdir()
    monkeypatch.setattr(capabilities, "_mount_types", lambda: {workspace: "nfs4", Path("/tmp"): "ext4"})

    def unavailable(**kwargs):
        raise OSError("device is full")

    monkeypatch.setattr(capabilities, "TemporaryDirectory", unavailable)
    with capabilities.workspace_scratch(workspace, str(workspace)) as current:
        assert current == str(workspace)
    assert "device is full" in caplog.text or any(record.levelname == "WARNING" for record in caplog.records)
