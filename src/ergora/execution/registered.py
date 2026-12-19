from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ergora._paths import IMPORT_ROOT
from ergora.storage.assets import write_atomic_bytes, write_immutable_record

ROOT = Path(os.environ.get("ERGORA_EXECUTION_INSTALLATION", Path(sys.prefix).parent))
CONFIG = Path(os.environ.get("AGENTFLOW_CONFIG_DIR", Path.home() / ".config/multi-agent-platform"))
STATE = Path(os.environ.get("AGENTFLOW_STATE_DIR", Path.home() / ".local/state/multi-agent-platform"))
RUNTIME = STATE / 'runtime'
PYTHON = ROOT / ".venv/bin/python"


class Blocked(RuntimeError):
    pass


def require(condition: object, message: str) -> None:
    if not condition:
        raise Blocked(message)


def read(path: str | Path) -> Any:
    return json.loads(Path(path).read_text())


def write(path: str | Path, value: Any, *, replace: bool = False) -> None:
    path = Path(path)
    if replace:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        raw = (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
        write_atomic_bytes(path, raw)
    else:
        write_immutable_record(path, value)


def slug(value: str) -> str:
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", value) is not None, "Invalid identifier")
    return value


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def settings() -> dict:
    return read(CONFIG / "platform.json")


def environment() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(IMPORT_ROOT)
    env.update(XDG_RUNTIME_DIR=str(RUNTIME), DO_NOT_TRACK="1", LANGCHAIN_TRACING_V2="false")
    secrets_file = CONFIG / "credentials.json"
    if secrets_file.exists():
        require(secrets_file.stat().st_mode & 0o077 == 0, "credentials.json must have mode 0600")
        for key, value in read(secrets_file).items():
            require(re.fullmatch(r"[A-Z][A-Z0-9_]*", key) is not None and isinstance(value, str), "Invalid credential mapping")
            env.setdefault(key, value)
    return env


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null", GIT_TERMINAL_PROMPT="0",
               GIT_AUTHOR_NAME="Agent Platform", GIT_AUTHOR_EMAIL="agent-platform@localhost",
               GIT_COMMITTER_NAME="Agent Platform", GIT_COMMITTER_EMAIL="agent-platform@localhost")
    result = subprocess.run(["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-c", "protocol.file.allow=always",
                             "-C", str(repo), *args], env=env, capture_output=True, text=True, timeout=120)
    if check:
        require(result.returncode == 0, f"git {args[0]} failed: {result.stderr[:1500]}")
    return result


@contextmanager
def candidate_check_gate(fence: Path | None):
    """Serialize a scoped stop with checker admission and terminal publication."""
    import fcntl
    import stat

    if fence is None:
        raise Blocked('Missing candidate check fence scope')
    require(fence.parent == STATE / 'fences/fixed-candidate-check'
            and re.fullmatch(r'check-[a-f0-9]{40}\.json', fence.name), 'Invalid candidate check fence scope')
    fence.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    gate = fence.with_suffix('.lock')
    descriptor = os.open(gate, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'wb') as lock:
        require(stat.S_ISREG(os.fstat(lock.fileno()).st_mode), 'Invalid candidate check gate')
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
