"""Run trusted local argv once. Digests detect changes, not a hostile host rewriting all copies."""

import hashlib
import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ergora.identity import canonical_json_bytes, git_oid, nonblank_text, sha256, sha256_bytes
from ergora.runtime.budget_clock import MAX_AGENT_WALL_SECONDS
from ergora.runtime.process import processes
from ergora.storage import git
from ergora.storage.assets import decode_record, read_regular_bytes, write_atomic_bytes
from ergora.storage.state import now

from ._records import encode_record, finite, utc_timestamp

_MetricParser = Callable[[str, str, Path], dict[str, Any]]


@dataclass(frozen=True)
class MeasurementReceipt:
    receipt_path: Path
    receipt_sha256: str
    schema_version: int
    name: str
    command: list[str]
    cwd: str
    timestamp: str
    wall_seconds: float
    exit_code: int | None
    status: str
    git_head: str | None
    git_dirty: bool | None
    stdout_sha256: str
    stderr_sha256: str
    metrics: dict[str, Any]
    metadata: dict[str, Any]

    def __post_init__(self) -> None:
        _check_command(self.name, self.command)
        if not (
            type(self.schema_version) is int and self.schema_version == 1
            and nonblank_text(self.cwd) and Path(self.cwd).is_absolute() and utc_timestamp(self.timestamp)
            and finite(self.wall_seconds) and self.wall_seconds >= 0
            and self.status in ('succeeded', 'failed', 'timed_out', 'cancelled')
            and (self.exit_code is None or type(self.exit_code) is int)
            and (self.status != 'succeeded' or self.exit_code == 0)
            and (self.git_head is None or (git_oid(self.git_head) and self.git_dirty is not None))
            and (self.git_dirty is None or type(self.git_dirty) is bool)
            and sha256(self.stdout_sha256) and sha256(self.stderr_sha256)
            and isinstance(self.metrics, dict) and isinstance(self.metadata, dict)
        ):
            raise ValueError('Invalid measurement receipt schema')

    @property
    def stdout_path(self) -> Path:
        return self.receipt_path.parent / 'output/stdout.txt'

    @property
    def stderr_path(self) -> Path:
        return self.receipt_path.parent / 'output/stderr.txt'


def _check_command(name: str, argv: list[str]) -> None:
    if not (nonblank_text(name) and isinstance(argv, list) and argv and nonblank_text(argv[0])
            and all(isinstance(arg, str) and '\0' not in arg for arg in argv)):
        raise ValueError('Expected a measurement name and nonempty argv')


def _git_status(cwd: Path, clean_destination: Path | None) -> tuple[str | None, bool | None]:
    root = next((p for p in (cwd, *cwd.parents) if os.path.lexists(p / '.git')), None)
    if root is None:
        return None, None
    if clean_destination is not None and clean_destination.is_relative_to(root):
        # check-ignore interprets filenames only and rejects Git's global literal pathspec mode.
        check, env = git.offline_git_command(cwd, '--no-literal-pathspecs', 'check-ignore', '--quiet', '--',
                                             str(clean_destination) + os.sep)
        if git.run_bounded(check, env, git.GitLimits(stdout=1024)).code:
            raise ValueError('A clean Git measurement needs an ignored or out-of-tree receipt directory')
    command, env = git.offline_git_command(cwd, 'status', '--porcelain=v2', '--branch', '--untracked-files=normal',
                                           '--ignore-submodules=none')
    result = git.run_bounded(command, env, git.GitLimits(stdout=8_000_000))
    if result.code or result.overflow or not result.stdout.startswith(b'# branch.oid '):
        raise ValueError('Could not establish Git status')
    header, *lines = result.stdout.splitlines()
    oid = header.removeprefix(b'# branch.oid ').decode()
    if oid != '(initial)' and not git_oid(oid):
        raise ValueError('Invalid Git HEAD')
    return (None if oid == '(initial)' else oid), any(not line.startswith(b'# ') for line in lines)


def _digest(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'Expected regular output: {path}')
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def run_measurement(
    name: str, command: Sequence[str], *, cwd: Path, receipt_dir: Path, metric_parser: _MetricParser | None = None,
    env: Mapping[str, str] | None = None, timeout_seconds: float | None = None, metadata: dict[str, Any] | None = None,
    require_clean_git: bool = False,
) -> MeasurementReceipt:
    """Capture a local observation, including failures. The default timeout is the host wall limit.

    Environment overrides are never recorded. The optional pure parser runs only on success.
    Use a new directory for each attempt, including after parser or publication failure.
    """
    if isinstance(command, str | bytes):
        raise ValueError('Pass argv, not a shell string')
    argv = list(command)
    _check_command(name, argv)
    timeout = MAX_AGENT_WALL_SECONDS if timeout_seconds is None else timeout_seconds
    if not finite(timeout) or timeout <= 0:
        raise ValueError('Expected a positive finite timeout')
    cwd = Path(cwd).resolve(strict=True)
    directory = Path(receipt_dir).resolve()
    head, dirty = _git_status(cwd, directory if require_clean_git else None)
    if require_clean_git and (head is None or dirty is not False):
        raise ValueError('A clean Git worktree with a commit is required')
    attempt = dict(schema_version=1, name=name, command=argv, cwd=str(cwd), timestamp=now(),
                   git_head=head, git_dirty=dirty, metadata={} if metadata is None else metadata)
    if not isinstance(attempt['metadata'], dict) or not cwd.is_dir():
        raise ValueError('Expected a working directory and metadata object')
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / 'receipt.json'
    if path.exists() or path.with_suffix('.sha256').exists():
        raise FileExistsError(path)
    attempt_bytes = encode_record(attempt)
    write_atomic_bytes(directory / 'attempt.json', attempt_bytes, exclusive=True, mode=0o444)
    output = directory / 'output'
    started = time.monotonic()
    result = processes.run(argv, cwd, output, timeout, env=None if env is None else {**os.environ, **env})
    elapsed = time.monotonic() - started
    stdout, stderr = output / 'stdout.txt', output / 'stderr.txt'
    metrics = {} if metric_parser is None or result['status'] != 'succeeded' else metric_parser(
        read_regular_bytes(stdout).decode(), read_regular_bytes(stderr).decode(), directory)
    payload = decode_record(attempt_bytes)
    payload.update(wall_seconds=elapsed, exit_code=result['returncode'], status=result['status'],
                   stdout_sha256=_digest(stdout), stderr_sha256=_digest(stderr), metrics=metrics)
    raw = encode_record(payload)
    digest = sha256_bytes(raw)
    receipt = MeasurementReceipt(path, digest, **payload)
    # Publish the receipt last: its presence signals that all supporting files are available.
    write_atomic_bytes(path.with_suffix('.sha256'), (digest + '\n').encode(), exclusive=True, mode=0o444)
    write_atomic_bytes(path, raw, exclusive=True, mode=0o444)
    return receipt


def verify_receipt(receipt_path: Path) -> dict[str, Any]:
    """Verify exact canonical bytes, schema, and both captured streams before returning the payload."""
    path = Path(receipt_path)
    raw = read_regular_bytes(path)
    digest = sha256_bytes(raw)
    if read_regular_bytes(path.with_suffix('.sha256'), max_bytes=65) != (digest + '\n').encode():
        raise ValueError('Measurement receipt SHA-256 mismatch')
    payload = decode_record(raw)
    try:
        receipt = MeasurementReceipt(path, digest, **payload)
    except TypeError as error:
        raise ValueError('Invalid measurement receipt schema') from error
    if (canonical_json_bytes(payload) != raw or _digest(receipt.stdout_path) != receipt.stdout_sha256
            or _digest(receipt.stderr_path) != receipt.stderr_sha256):
        raise ValueError('Measurement receipt or output integrity mismatch')
    return payload
