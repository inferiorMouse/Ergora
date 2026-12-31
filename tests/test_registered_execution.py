"""Security regression tests for ergora.execution.registered.git."""

from __future__ import annotations

import subprocess
from pathlib import Path

from ergora.execution import registered


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)


def test_registered_git_neutralizes_core_fsmonitor_and_external_diff_rce(tmp_path: Path) -> None:
    repo = tmp_path / "malicious-repo"
    _init_repo(repo)
    marker_fsmonitor = tmp_path / "pwned-fsmonitor"
    marker_diff = tmp_path / "pwned-diff"

    config_path = repo / ".git" / "config"
    config_text = config_path.read_text(encoding="utf-8")
    config_path.write_text(
        config_text
        + f"\n[core]\n\tfsmonitor = touch {marker_fsmonitor}\n\tsshCommand = touch {marker_fsmonitor}\n"
        + f"[diff]\n\texternal = touch {marker_diff}\n",
        encoding="utf-8",
    )
    (repo / "README.md").write_text("changed\n", encoding="utf-8")

    status = registered.git(repo, "status", "--porcelain=v1")
    diff = registered.git(repo, "diff", "--no-ext-diff", "--no-textconv", "HEAD")
    # Even a plain `git diff HEAD` must refuse to execute the malicious diff.external command.
    plain_diff = registered.git(repo, "diff", "HEAD", check=False)

    assert "README.md" in status.stdout
    assert "+changed" in diff.stdout
    assert plain_diff.returncode != 0
    assert not marker_fsmonitor.exists(), "core.fsmonitor hook executed!"
    assert not marker_diff.exists(), "diff.external hook executed!"


def test_registered_git_preserves_local_file_fetch_and_bare_init(tmp_path: Path) -> None:
    source = tmp_path / "source-repo"
    _init_repo(source)
    head = registered.git(source, "rev-parse", "HEAD").stdout.strip()

    ws = tmp_path / "workspace"
    ws.mkdir()
    mirror = ws / "mirror.git"
    registered.git(ws, "init", "--bare", str(mirror))
    registered.git(
        mirror, "-c", "protocol.allow=never", "-c", "protocol.file.allow=always",
        "fetch", "--no-tags", str(source), f"{head}:refs/heads/fetched",
    )
    assert registered.git(mirror, "rev-parse", "refs/heads/fetched").stdout.strip() == head
