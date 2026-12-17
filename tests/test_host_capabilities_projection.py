"""Admission freezes host capabilities once. Rendering must work on a different host."""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ergora.execution import capabilities

_TOOLS = {
    "rg", "fd", "ast-grep", "jq", "duckdb", "yq", "difft", "html-to-markdown", "nsys", "ncu", "py-spy", "hyperfine",
    "ruff", "pyright", "pytest", "uv", "uvx", "gitleaks",
}


def _mounts(monkeypatch, table):
    reads = []

    def read(path, **kwargs):
        assert path == Path("/proc/mounts")
        reads.append(path)
        if isinstance(table, OSError):
            raise table
        return table

    monkeypatch.setattr(capabilities, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(Path, "read_text", read)
    return reads


def _render(snapshot):
    lines = capabilities.render_host_workbench_lines(snapshot)
    assert all(line.isprintable() for line in lines)
    prompt = "\n".join(lines)
    assert len(prompt.encode("utf-8")) <= 450
    return prompt


def test_network_workspace_local_tmp_and_effective_path_frozen_for_cold_replay(monkeypatch, tmp_path):
    workspace = tmp_path / "project with spaces"
    runner = workspace / "scripts/ci/qualify.py"
    runner.parent.mkdir(parents=True)
    runner.touch()
    mount = str(workspace.resolve()).replace(" ", r"\040")
    reads = _mounts(monkeypatch, f"root / overlay rw 0 0\nserver {mount} nfs rw 0 0\nscratch /tmp xfs rw 0 0")
    calls = []

    def which(tool):
        calls.append(tool)
        return "/tools/" + tool if tool in {"rg", "ast-grep", "nsys", "ncu", "sg"} else None

    def forbidden(*args, **kwargs):
        pytest.fail("This operation must not probe the live host")

    monkeypatch.setattr(capabilities.shutil, "which", which)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    snapshot = capabilities.probe_host_workbench(workspace)
    assert len(reads) == 1 and set(calls) == _TOOLS and len(calls) == len(_TOOLS)
    assert snapshot["tools"] == {tool: tool in {"rg", "ast-grep", "nsys", "ncu"} for tool in _TOOLS}
    assert snapshot["workspace"] == {"fs_type": "nfs", "tier": "network"}
    assert snapshot["tmp"] == {"fs_type": "xfs", "tier": "local"}
    encoded = json.dumps(snapshot, allow_nan=False, sort_keys=True)
    assert str(workspace) not in encoded and "/tools" not in encoded
    assert encoded == json.dumps(capabilities.probe_host_workbench(str(workspace)), allow_nan=False, sort_keys=True)
    prompt = _render(snapshot)
    assert "workspace=nfs" in prompt and "/tmp=xfs" in prompt
    assert "TMPDIR" in prompt and "pytest --basetemp" in prompt and "local scratch" in prompt
    assert "ast-grep outline/run" in prompt and "sg may invoke newgrp" in prompt
    assert "scripts/ci/qualify.py" in prompt
    monkeypatch.setattr(Path, "read_text", forbidden)
    monkeypatch.setattr(capabilities.os.path, "isfile", forbidden)
    monkeypatch.setattr(capabilities.shutil, "which", forbidden)
    assert _render(json.loads(encoded)) == prompt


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
    assert "ast-grep unavailable" in prompt and "sg may invoke newgrp" in prompt
    assert "Find private local scratch" in prompt


@pytest.mark.parametrize("filesystem", ["xfs", "ext4", "tmpfs", "overlay", "btrfs"])
def test_local_workspace_projection_with_all_tools_is_compact(monkeypatch, filesystem):
    _mounts(monkeypatch, f"dev / {filesystem} rw 0 0")
    monkeypatch.setattr(capabilities.shutil, "which", lambda tool: f"/tools/{tool}")
    snapshot = capabilities.probe_host_workbench("/checkout")
    assert snapshot["workspace"]["tier"] == snapshot["tmp"]["tier"] == "local"
    assert all(snapshot["tools"].values()) and set(snapshot["tools"]) == _TOOLS
    assert "TMPDIR" not in _render(snapshot)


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
    assert "ast-grep unavailable" in _render(snapshot)


def test_unfamiliar_filesystem_preserves_type_without_leaking_unbounded_mount_text(monkeypatch):
    _mounts(monkeypatch, "dev / zfs rw 0 0\nother /tmp " + "x" * 1024 + " rw 0 0")
    snapshot = capabilities.probe_host_workbench("/checkout")
    assert snapshot["workspace"] == {"fs_type": "zfs", "tier": "unknown"}
    assert "workspace=zfs /tmp=unknown" in _render(snapshot)
