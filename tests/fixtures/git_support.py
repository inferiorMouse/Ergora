"""Real repositories for workspace and recovery tests."""

import subprocess
from pathlib import Path


def commit_files(repo: Path, message: str, files: dict[str, str]) -> str:
    for name, text in files.items():
        target = repo / name
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_text(text, encoding="utf-8", newline="\n")
    subprocess.run(["git", "add", "--", *files], cwd=repo, check=True)
    subprocess.run(["git", "-c", "commit.gpgsign=false", "commit", "-qm", message], cwd=repo, check=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()


def init_git_repo(repo: Path, files: dict[str, str] | None = None, *,
                  message: str = "baseline", branch: str | None = None) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", *(["-b", branch] if branch else [])], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    return commit_files(repo, message, files if files is not None else {"model.py": "VALUE = 1\n"})
