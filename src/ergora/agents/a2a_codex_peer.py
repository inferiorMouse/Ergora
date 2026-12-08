"""Standalone loopback A2A 1.0 JSON-RPC peer wrapping an independent local Codex worker.

Implements the A2A 1.0 JSON-RPC transport guard (`/.well-known/agent-card.json`,
`/a2a`, `SendMessage`, `GetTask`, `ListTasks`, `CancelTask`), idempotent `messageId`
handling, 300-second inactivity/liveness monitoring, optional Linux Landlock
filesystem isolation, and real OS process-group termination on `CancelTask`.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import hashlib
import hmac
import json
import os
import re
import selectors
import shutil
import signal
import socket
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ergora.agents.a2a_client import (
    A2A_PROTOCOL_VERSION,
    DEFAULT_INACTIVITY_TIMEOUT_SECONDS,
    TERMINAL_TASK_STATES,
    require_positive_finite,
    strict_json_loads,
    validate_bearer_token,
)
from ergora.runtime import landlock
from ergora.storage.assets import write_atomic_bytes

MAX_REQUEST_BYTES = 65_536
DEFAULT_MAX_OUTPUT_BYTES = 32_768
CONTRACT_URI = "urn:ergora:a2a:codex-peer:1"

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_SANDBOX_MODES = frozenset({"read-only", "workspace-write", "danger-full-access"})
_PRINCIPAL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}")
_SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
_VERSION_RE = re.compile(r"1\.0(?:\.\d+)?")
_ENV_NAME_RE = re.compile(r"[A-Z][A-Z0-9_]{0,79}")


class _RPCMethodError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class _HTTPReject(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class _SecurityOutputError(Exception):
    """Raised when a worker attempts to return output via a symlink or non-regular file."""


@dataclass(frozen=True)
class _WorkerOutcome:
    exit_code: int
    final_text: str
    truncated: bool
    timed_out: bool
    stop_confirmed: bool
    security_error: str | None = None


def _utc_iso(ts: float | None = None) -> str:
    moment = datetime.fromtimestamp(time.time() if ts is None else ts, UTC)
    return moment.isoformat().replace("+00:00", "Z")


def _canonical_sha(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _format_origin(host: str, port: int) -> str:
    bracketed = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"http://{bracketed}:{port}"


def _require_peer_platform() -> None:
    if os.name != "posix":
        raise ValueError(
            "The local Codex A2A peer requires POSIX process groups and directory descriptors. "
            "Start the peer on Linux or in WSL2."
        )


@dataclass(frozen=True)
class CodexPeerConfig:
    workspace: Path
    bearer_token: str
    host: str = "127.0.0.1"
    port: int = 0
    principal: str = "ergora"
    token_env_name: str | None = None
    sandbox: str = "read-only"
    isolation_mode: str = "off"
    extra_writable_paths: tuple[Path, ...] = ()
    extra_readonly_paths: tuple[Path, ...] = ()
    codex_executable: str = "codex"
    model: str | None = None
    worker_command_override: tuple[str, ...] | None = None
    inactivity_timeout: float = DEFAULT_INACTIVITY_TIMEOUT_SECONDS
    cancel_grace_seconds: float = 2.0
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES

    def __post_init__(self) -> None:
        if self.host not in _LOOPBACK_HOSTS:
            raise ValueError("Codex A2A peer binds loopback hosts only (127.0.0.1, localhost, ::1)")
        if type(self.port) is not int or not (0 <= self.port <= 65535):
            raise ValueError("Peer port must be an integer between 0 and 65535")
        if not self.workspace.is_dir():
            raise ValueError(f"Peer workspace directory does not exist: {self.workspace}")
        validate_bearer_token(self.bearer_token)
        if not _PRINCIPAL_RE.fullmatch(self.principal):
            raise ValueError("Invalid A2A peer principal name")
        if self.sandbox not in _SANDBOX_MODES:
            raise ValueError(f"Unsupported Codex sandbox mode: {self.sandbox!r}")
        if self.isolation_mode not in landlock.ISOLATION_MODES:
            raise ValueError(f"Unsupported Landlock isolation mode: {self.isolation_mode!r}")
        require_positive_finite(self.inactivity_timeout, name="inactivity_timeout")
        require_positive_finite(self.cancel_grace_seconds, name="cancel_grace_seconds")
        if type(self.max_output_bytes) is not int or self.max_output_bytes <= 0:
            raise ValueError("max_output_bytes must be a positive integer")


@dataclass
class _TaskRecord:
    id: str
    context_id: str
    principal: str
    domain_task_id: str
    request_sha256: str
    state: str = "TASK_STATE_SUBMITTED"
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    status_message: str = "Task accepted by local Codex A2A peer."
    worker_pid: int | None = None
    worker_pgid: int | None = None
    exit_code: int | None = None
    cancel_requested: bool = False
    stop_confirmed: bool = False
    output_text: str = ""
    output_bytes: int = 0
    truncated: bool = False
    proc: subprocess.Popen[bytes] | None = None
    done_event: threading.Event = field(default_factory=threading.Event)

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_TASK_STATES


def build_agent_card(origin: str, *, sandbox: str, isolation_mode: str) -> dict[str, Any]:
    """Construct the A2A 1.0 Agent Card advertised at /.well-known/agent-card.json."""
    return {
        "name": "Ergora local Codex A2A peer",
        "version": "1.0.0",
        "description": (
            "Independent-process loopback A2A 1.0 JSON-RPC peer backed by local Codex execution. "
            "Completion produces a review artifact and never authorizes merge."
        ),
        "supportedInterfaces": [
            {
                "url": f"{origin}/a2a",
                "protocolBinding": "JSONRPC",
                "protocolVersion": A2A_PROTOCOL_VERSION,
            }
        ],
        "capabilities": {
            "streaming": False,
            "pushNotifications": False,
            "extendedAgentCard": False,
        },
        "securitySchemes": {
            "bearer": {
                "httpAuthSecurityScheme": {
                    "scheme": "Bearer",
                }
            }
        },
        "securityRequirements": [{"schemes": {"bearer": {"list": []}}}],
        "defaultInputModes": ["application/json"],
        "defaultOutputModes": ["application/json"],
        "skills": [
            {
                "id": "local-codex-task",
                "name": "Delegate a scoped task to the local Codex peer",
                "description": (
                    f"Accepts JSON data {{prompt, task_id?}} under sandbox={sandbox} "
                    f"and isolation={isolation_mode}. Profile: {CONTRACT_URI}"
                ),
                "tags": ["codex", "a2a-1.0", "loopback"],
                "inputModes": ["application/json"],
                "outputModes": ["application/json"],
            }
        ],
    }


def _extract_data_payload(message: dict[str, Any]) -> tuple[dict[str, Any], str, str | None]:
    parts = message.get("parts")
    if not isinstance(parts, list) or len(parts) != 1 or not isinstance(parts[0], dict):
        raise _RPCMethodError(-32602, "SendMessage requires exactly one JSON data part")
    data = parts[0].get("data")
    if not isinstance(data, dict):
        raise _RPCMethodError(-32602, "SendMessage part must contain a JSON data object")
    prompt = data.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise _RPCMethodError(-32602, "SendMessage data.prompt must be a non-empty string")
    domain_task_id = data.get("task_id")
    if domain_task_id is not None and (not isinstance(domain_task_id, str) or not _SLUG_RE.fullmatch(domain_task_id)):
        raise _RPCMethodError(-32602, "SendMessage data.task_id must be a valid slug")
    return dict(data), prompt, domain_task_id


def _extract_send_payload(params: Any) -> tuple[str, str | None, str | None, dict[str, Any], str, str | None, bool]:
    if not isinstance(params, dict):
        raise _RPCMethodError(-32602, "SendMessage params must be an object")
    message = params.get("message")
    if not isinstance(message, dict) or message.get("role") != "ROLE_USER":
        raise _RPCMethodError(-32602, "SendMessage requires a ROLE_USER message")
    message_id = message.get("messageId")
    if not isinstance(message_id, str) or not message_id.strip():
        raise _RPCMethodError(-32602, "SendMessage requires a non-empty messageId")
    config = params.get("configuration", {})
    if not isinstance(config, dict):
        raise _RPCMethodError(-32602, "SendMessage configuration must be an object")
    context_id = message.get("contextId")
    if context_id is not None and not isinstance(context_id, str):
        raise _RPCMethodError(-32602, "message.contextId must be a string")
    task_id = message.get("taskId")
    if task_id is not None and not isinstance(task_id, str):
        raise _RPCMethodError(-32602, "message.taskId must be a string")
    raw_data, prompt, domain_task_id = _extract_data_payload(message)
    return (
        message_id,
        context_id,
        task_id,
        raw_data,
        prompt,
        domain_task_id,
        bool(config.get("returnImmediately", True)),
    )


def _pgid_alive(pgid: int) -> bool:
    if not hasattr(os, "killpg"):
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _group_terminated(proc: subprocess.Popen[bytes], pgid: int | None) -> bool:
    return proc.poll() is not None and (pgid is None or not _pgid_alive(pgid))


def _terminate_process_group(proc: subprocess.Popen[bytes], pgid: int | None, grace_seconds: float) -> bool:
    """Terminate an entire worker process group (leader + descendants) with SIGTERM -> grace -> SIGKILL."""
    if _group_terminated(proc, pgid):
        return True
    _signal_group_or_proc(proc, pgid, signal.SIGTERM)
    deadline = time.monotonic() + grace_seconds
    while time.monotonic() < deadline:
        if _group_terminated(proc, pgid):
            return True
        time.sleep(0.05)
    _signal_group_or_proc(proc, pgid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=max(grace_seconds, 1.0))
    kill_deadline = time.monotonic() + 1.0
    while pgid is not None and _pgid_alive(pgid) and time.monotonic() < kill_deadline:
        time.sleep(0.05)
    return _group_terminated(proc, pgid)


def _signal_group_or_proc(proc: subprocess.Popen[bytes], pgid: int | None, sig: int) -> None:
    if pgid is not None and hasattr(os, "killpg"):
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(pgid, sig)
    if proc.poll() is None:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            proc.send_signal(sig)


def _read_safe_result_file(result_name: str, max_bytes: int, *, dir_fd: int) -> tuple[str | None, bool]:
    """Read worker output strictly from a pinned dir_fd non-symlink regular file with O_NONBLOCK."""
    open_flags = os.O_RDONLY | os.O_CLOEXEC | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(result_name, open_flags, dir_fd=dir_fd)
    except FileNotFoundError:
        return None, False
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise _SecurityOutputError("Refused symlinked worker output file") from error
        raise _SecurityOutputError(
            f"Refused inaccessible or special worker output file: {error.strerror or error}"
        ) from error
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _SecurityOutputError("Refused non-regular worker output file")
        buf = bytearray()
        limit = max_bytes + 1
        while len(buf) < limit:
            chunk = os.read(fd, min(8192, limit - len(buf)))
            if not chunk:
                break
            buf.extend(chunk)
    except OSError as error:
        raise _SecurityOutputError(f"Failed reading worker output file safely: {error.strerror or error}") from error
    finally:
        os.close(fd)
    truncated = len(buf) > max_bytes
    text = bytes(buf[:max_bytes]).decode("utf-8", errors="replace").strip()
    return text, truncated


def _safe_cleanup_scratch_dir(scratch_dir: Path, scratch_dir_fd: int | None = None) -> None:
    if scratch_dir_fd is not None:
        with contextlib.suppress(OSError):
            os.fchmod(scratch_dir_fd, 0o700)
        with contextlib.suppress(OSError):
            os.close(scratch_dir_fd)
    if scratch_dir.is_symlink():
        with contextlib.suppress(OSError):
            scratch_dir.unlink()
        return
    shutil.rmtree(scratch_dir, ignore_errors=True)


def _cleanup_failed_spawn(
    proc: subprocess.Popen[bytes] | None,
    pgid: int | None,
    scratch_dir: Path,
    scratch_dir_fd: int | None,
    grace_seconds: float,
) -> None:
    if proc is not None:
        _terminate_process_group(proc, pgid, grace_seconds)
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()
    _safe_cleanup_scratch_dir(scratch_dir, scratch_dir_fd)


class CodexPeerRuntime:
    """Thread-safe A2A 1.0 task coordinator backed by local Codex child processes."""

    def __init__(self, config: CodexPeerConfig) -> None:
        _require_peer_platform()
        self.config = config
        self._lock = threading.Lock()
        self._tasks: dict[str, _TaskRecord] = {}
        self._messages: dict[tuple[str, str], tuple[str, str]] = {}

    def _build_worker_command(self, result_file: Path, scratch_dir: Path) -> list[str]:
        if self.config.worker_command_override is not None:
            base_cmd = list(self.config.worker_command_override)
        else:
            base_cmd = [
                self.config.codex_executable,
                "exec",
                "--ephemeral",
                "--skip-git-repo-check",
                "--sandbox",
                self.config.sandbox,
                "--color",
                "never",
                "--output-last-message",
                str(result_file),
            ]
            if self.config.model:
                base_cmd.extend(["--model", self.config.model])
            base_cmd.append("-")
        if self.config.isolation_mode in ("off", "advisory"):
            return base_cmd
        extra_rw = [*self.config.extra_writable_paths, scratch_dir]
        extra_ro = [*self.config.extra_readonly_paths, *landlock.executable_readonly_roots(base_cmd[0])]
        policy = landlock.build_policy(
            self.config.isolation_mode,
            workspace=self.config.workspace,
            extra_writable_paths=extra_rw,
            extra_readonly_paths=extra_ro,
        )
        return landlock.wrap_command(base_cmd, policy)

    def _sanitized_worker_env(self) -> dict[str, str]:
        token_name = self.config.token_env_name
        secret = self.config.bearer_token
        return {k: v for k, v in os.environ.items() if k != token_name and secret not in v}

    def _fail_before_monitor(self, record: _TaskRecord, message: str, *, canceled: bool = False) -> None:
        with self._lock:
            record.state = "TASK_STATE_CANCELED" if canceled else "TASK_STATE_FAILED"
            record.status_message = message
            record.stop_confirmed = True
            record.updated_at = time.time()
            record.done_event.set()

    def _spawn_worker(self, record: _TaskRecord, prompt: str) -> None:
        with self._lock:
            if record.cancel_requested:
                record.state = "TASK_STATE_CANCELED"
                record.status_message = "Canceled before worker launch."
                record.stop_confirmed = True
                record.updated_at = time.time()
                record.done_event.set()
                return

        try:
            prompt_bytes = prompt.encode("utf-8")
        except UnicodeEncodeError as error:
            self._fail_before_monitor(record, f"Invalid UTF-8 prompt payload: {error}")
            return

        scratch_dir = Path(tempfile.mkdtemp(prefix="ergora-a2a-codex-"))
        result_file = scratch_dir / "last_message.txt"
        dir_flags = os.O_RDONLY | os.O_CLOEXEC | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        scratch_dir_fd: int | None = None
        proc: subprocess.Popen[bytes] | None = None
        pgid: int | None = None
        try:
            scratch_dir_fd = os.open(scratch_dir, dir_flags)
            argv = self._build_worker_command(result_file, scratch_dir)
            proc = subprocess.Popen(
                argv,
                cwd=str(self.config.workspace),
                env=self._sanitized_worker_env(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            if hasattr(os, "getpgid"):
                with contextlib.suppress(OSError):
                    pgid = os.getpgid(proc.pid)
            if proc.stdin is None:
                raise RuntimeError("Worker subprocess stdin pipe unavailable")
            try:
                proc.stdin.write(prompt_bytes)
                proc.stdin.close()
            except OSError:
                with contextlib.suppress(OSError):
                    proc.stdin.close()
            with self._lock:
                record.proc = proc
                record.worker_pid = proc.pid
                record.worker_pgid = pgid
                cancel_now = record.cancel_requested
                if not cancel_now:
                    record.state = "TASK_STATE_WORKING"
                    record.status_message = "Codex worker process is executing."
                record.updated_at = time.time()
            thread = threading.Thread(
                target=self._monitor_worker,
                args=(record, proc, pgid, (scratch_dir, scratch_dir_fd, result_file.name)),
                daemon=True,
            )
            thread.start()
        except Exception as error:
            _cleanup_failed_spawn(proc, pgid, scratch_dir, scratch_dir_fd, self.config.cancel_grace_seconds)
            self._fail_before_monitor(record, f"Failed to launch Codex worker: {error}")
            return

        if cancel_now:
            _terminate_process_group(proc, pgid, self.config.cancel_grace_seconds)

    def _drain_worker(
        self,
        record: _TaskRecord,
        proc: subprocess.Popen[bytes],
    ) -> tuple[bytearray, bool, bool]:
        output_buf = bytearray()
        truncated = False
        timed_out = False
        eof = False
        last_activity = time.monotonic()
        if proc.stdout is None:
            raise RuntimeError("Worker subprocess stdout pipe unavailable")
        selector = selectors.DefaultSelector()
        selector.register(proc.stdout, selectors.EVENT_READ)
        try:
            while True:
                if record.cancel_requested:
                    break
                if not eof and selector.select(timeout=0.1):
                    chunk = os.read(proc.stdout.fileno(), 4096)
                    if not chunk:
                        selector.unregister(proc.stdout)
                        eof = True
                    else:
                        last_activity = time.monotonic()
                        truncated = self._append_output(output_buf, chunk, truncated)
                        with self._lock:
                            record.output_bytes += len(chunk)
                            record.updated_at = time.time()
                        continue
                elif eof:
                    time.sleep(0.05)
                if proc.poll() is not None:
                    break
                if time.monotonic() - last_activity >= self.config.inactivity_timeout:
                    timed_out = True
                    break
        finally:
            selector.close()
        return output_buf, truncated, timed_out

    def _monitor_worker(
        self,
        record: _TaskRecord,
        proc: subprocess.Popen[bytes],
        pgid: int | None,
        scratch_info: tuple[Path, int, str],
    ) -> None:
        scratch_dir, scratch_dir_fd, result_name = scratch_info
        if proc.stdout is None:
            raise RuntimeError("Worker subprocess stdout pipe unavailable")
        try:
            output_buf, truncated, timed_out = self._drain_worker(record, proc)
            stop_ok = True
            if timed_out or record.cancel_requested or (pgid is not None and _pgid_alive(pgid)):
                stop_ok = _terminate_process_group(proc, pgid, self.config.cancel_grace_seconds)
            exit_code = proc.wait() if proc.poll() is not None or stop_ok else -1
            security_error: str | None = None
            final_text = ""
            if not record.cancel_requested and not timed_out:
                try:
                    final_text, truncated = self._collect_final_text(result_name, scratch_dir_fd, output_buf, truncated)
                except _SecurityOutputError as error:
                    security_error = str(error)
            self._finalize_task(
                record,
                _WorkerOutcome(
                    exit_code=exit_code,
                    final_text=final_text,
                    truncated=truncated,
                    timed_out=timed_out,
                    stop_confirmed=stop_ok,
                    security_error=security_error,
                ),
            )
        except Exception as error:
            stop_ok = _terminate_process_group(proc, pgid, self.config.cancel_grace_seconds)
            self._finalize_task(
                record,
                _WorkerOutcome(
                    exit_code=proc.returncode if proc.returncode is not None else -1,
                    final_text="",
                    truncated=False,
                    timed_out=False,
                    stop_confirmed=stop_ok,
                    security_error=f"Internal worker monitor error: {error}",
                ),
            )
        finally:
            with contextlib.suppress(OSError):
                proc.stdout.close()
            _safe_cleanup_scratch_dir(scratch_dir, scratch_dir_fd)
            record.done_event.set()

    def _append_output(self, buffer: bytearray, chunk: bytes, already_truncated: bool) -> bool:
        remaining = self.config.max_output_bytes - len(buffer)
        if remaining > 0:
            buffer.extend(chunk[:remaining])
        return already_truncated or len(chunk) > remaining

    def _collect_final_text(
        self,
        result_name: str,
        scratch_dir_fd: int,
        output_buf: bytearray,
        already_truncated: bool,
    ) -> tuple[str, bool]:
        file_text, file_truncated = _read_safe_result_file(
            result_name, self.config.max_output_bytes, dir_fd=scratch_dir_fd
        )
        if file_text:
            return file_text, file_truncated
        return output_buf.decode("utf-8", errors="replace").strip(), already_truncated

    def _finalize_task(self, record: _TaskRecord, outcome: _WorkerOutcome) -> None:
        with self._lock:
            record.exit_code = outcome.exit_code
            record.output_text = "" if outcome.security_error else outcome.final_text
            record.truncated = outcome.truncated
            record.stop_confirmed = outcome.stop_confirmed
            record.updated_at = time.time()
            if record.cancel_requested and outcome.stop_confirmed:
                record.state = "TASK_STATE_CANCELED"
                record.status_message = "Worker process group terminated and reaped."
            elif outcome.security_error:
                record.state = "TASK_STATE_FAILED"
                record.status_message = outcome.security_error
            elif outcome.timed_out:
                record.state = "TASK_STATE_FAILED"
                record.status_message = (
                    f"Worker exceeded {self.config.inactivity_timeout:.1f}s inactivity timeout and was stopped."
                )
            elif outcome.exit_code == 0 and not record.cancel_requested:
                record.state = "TASK_STATE_COMPLETED"
                record.status_message = "REVIEW_READY: Codex peer produced a result artifact; no merge authorized."
            else:
                record.state = "TASK_STATE_FAILED"
                record.status_message = f"Codex worker exited with code {outcome.exit_code}."

    def serialize_task(self, record: _TaskRecord, *, include_artifacts: bool = True) -> dict[str, Any]:
        metadata: dict[str, Any] = {
            "contract_uri": CONTRACT_URI,
            "domain_task_id": record.domain_task_id,
            "request_sha256": record.request_sha256,
            "merge_authorized": False,
            "cancel_requested": record.cancel_requested,
            "stop_confirmed": record.stop_confirmed,
            "sandbox": self.config.sandbox,
            "isolation_mode": self.config.isolation_mode,
            "output_bytes": record.output_bytes,
        }
        if record.worker_pid is not None:
            metadata["worker_pid"] = record.worker_pid
        if record.exit_code is not None:
            metadata["exit_code"] = record.exit_code
        payload: dict[str, Any] = {
            "id": record.id,
            "contextId": record.context_id,
            "status": {
                "state": record.state,
                "timestamp": _utc_iso(record.updated_at),
                "message": {
                    "role": "ROLE_AGENT",
                    "parts": [{"text": record.status_message}],
                },
            },
            "metadata": metadata,
            "artifacts": [],
        }
        if include_artifacts and record.state == "TASK_STATE_COMPLETED":
            output_sha = hashlib.sha256(record.output_text.encode("utf-8")).hexdigest()
            artifact_data = {
                "task_id": record.domain_task_id,
                "request_sha256": record.request_sha256,
                "output_sha256": output_sha,
                "output_text": record.output_text,
                "exit_code": record.exit_code,
                "truncated": record.truncated,
                "merge_authorized": False,
            }
            payload["artifacts"] = [
                {
                    "artifactId": f"artifact-{_canonical_sha(artifact_data)[:16]}",
                    "name": "codex-peer-result",
                    "description": "Local Codex peer output artifact; merge_authorized is always false.",
                    "parts": [{"mediaType": "application/json", "data": artifact_data}],
                }
            ]
        return payload

    def send_message(self, principal: str, params: Any) -> dict[str, Any]:
        message_id, context_id, explicit_task_id, raw_data, prompt, domain_task_id, return_immediately = (
            _extract_send_payload(params)
        )
        request_sha = _canonical_sha({"data": raw_data, "contextId": context_id, "taskId": explicit_task_id})
        msg_key = (principal, message_id)
        with self._lock:
            existing = self._messages.get(msg_key)
            if existing is not None:
                prev_task_id, prev_sha = existing
                if prev_sha != request_sha:
                    raise _RPCMethodError(-32602, "messageId already used with a different request payload")
                return {"task": self.serialize_task(self._tasks[prev_task_id])}
            if explicit_task_id is not None:
                target = self._tasks.get(explicit_task_id)
                if target is None or target.principal != principal:
                    raise _RPCMethodError(-32001, "Task not found")
                raise _RPCMethodError(-32004, "Existing A2A tasks cannot receive follow-up messages; create a new task")
            task_id = f"a2a-{uuid.uuid4().hex[:12]}"
            record = _TaskRecord(
                id=task_id,
                context_id=context_id or f"ctx-{uuid.uuid4().hex[:12]}",
                principal=principal,
                domain_task_id=domain_task_id or f"codex-{uuid.uuid4().hex[:8]}",
                request_sha256=request_sha,
            )
            self._tasks[task_id] = record
            self._messages[msg_key] = (task_id, request_sha)

        self._spawn_worker(record, prompt)
        if not return_immediately:
            record.done_event.wait(timeout=self.config.inactivity_timeout + self.config.cancel_grace_seconds + 5.0)
        with self._lock:
            return {"task": self.serialize_task(record)}

    def get_task(self, principal: str, params: Any) -> dict[str, Any]:
        if not isinstance(params, dict) or not isinstance(params.get("id"), str) or not params["id"]:
            raise _RPCMethodError(-32602, "GetTask requires a non-empty id")
        with self._lock:
            record = self._tasks.get(params["id"])
            if record is None or record.principal != principal:
                raise _RPCMethodError(-32001, "Task not found")
            return self.serialize_task(record)

    def list_tasks(self, principal: str, params: Any) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise _RPCMethodError(-32602, "ListTasks params must be an object")
        page_size = params.get("pageSize", 50)
        if type(page_size) is not int or not (1 <= page_size <= 100):
            raise _RPCMethodError(-32602, "ListTasks pageSize must be an integer between 1 and 100")
        include_artifacts = bool(params.get("includeArtifacts", True))
        offset = self._parse_page_token(params.get("pageToken", ""))
        with self._lock:
            owned = [rec for rec in self._tasks.values() if rec.principal == principal]
            owned.sort(key=lambda rec: (rec.updated_at, rec.id), reverse=True)
            selected = [
                self.serialize_task(rec, include_artifacts=include_artifacts)
                for rec in owned[offset : offset + page_size]
            ]
            next_token = str(offset + page_size) if offset + page_size < len(owned) else ""
            return {
                "tasks": selected,
                "nextPageToken": next_token,
                "pageSize": page_size,
                "totalSize": len(owned),
            }

    @staticmethod
    def _parse_page_token(raw_token: Any) -> int:
        if raw_token == "":
            return 0
        if not isinstance(raw_token, str) or not (raw_token.isascii() and raw_token.isdigit()):
            raise _RPCMethodError(-32602, "Invalid ListTasks pageToken")
        return int(raw_token)

    def cancel_task(self, principal: str, params: Any) -> dict[str, Any]:
        if not isinstance(params, dict) or not isinstance(params.get("id"), str) or not params["id"]:
            raise _RPCMethodError(-32602, "CancelTask requires a non-empty id")
        with self._lock:
            record = self._tasks.get(params["id"])
            if record is None or record.principal != principal:
                raise _RPCMethodError(-32001, "Task not found")
            if record.is_terminal:
                raise _RPCMethodError(-32002, "Task is already terminal and cannot be canceled")
            record.cancel_requested = True
            proc, pgid, done_event = record.proc, record.worker_pgid, record.done_event
        if proc is not None:
            _terminate_process_group(proc, pgid, self.config.cancel_grace_seconds)
        done_event.wait(timeout=self.config.cancel_grace_seconds + 2.0)
        with self._lock:
            if record.state != "TASK_STATE_CANCELED" or not record.stop_confirmed:
                raise _RPCMethodError(-32002, "Cancellation requested; worker stop not yet confirmed")
            return self.serialize_task(record)

    def shutdown_all(self) -> None:
        with self._lock:
            active = [(rec, rec.proc, rec.worker_pgid) for rec in self._tasks.values() if not rec.is_terminal]
            for rec, _, _ in active:
                rec.cancel_requested = True
        for rec, proc, pgid in active:
            if proc is not None:
                _terminate_process_group(proc, pgid, self.config.cancel_grace_seconds)
            rec.done_event.wait(timeout=self.config.cancel_grace_seconds + 1.0)


class CodexA2AServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, config: CodexPeerConfig) -> None:
        self.peer_config = config
        self.runtime = CodexPeerRuntime(config)
        if ":" in config.host:
            self.address_family = socket.AF_INET6
        super().__init__((config.host, config.port), _A2ARequestHandler)
        bound_port = int(self.server_address[1])
        self.origin = _format_origin(config.host, bound_port)

    def close_peer(self) -> None:
        self.runtime.shutdown_all()
        self.shutdown()
        self.server_close()


class _A2ARequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: CodexA2AServer  # type: ignore[assignment]

    def setup(self) -> None:
        super().setup()
        self.request.settimeout(30.0)

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, allow_nan=False, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if status >= 400:
            self.close_connection = True
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _authenticate(self) -> str | None:
        values = self.headers.get_all("Authorization") or []
        if len(values) != 1 or not values[0].startswith("Bearer "):
            return None
        supplied = values[0][7:]
        expected = self.server.peer_config.bearer_token
        if hmac.compare_digest(supplied.encode("latin1"), expected.encode("ascii")):
            return self.server.peer_config.principal
        return None

    def _validated_content_length(self) -> int:
        if self.headers.get_all("Transfer-Encoding"):
            raise _HTTPReject(400, "Transfer-Encoding is not supported; provide a single Content-Length")
        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) != 1:
            raise _HTTPReject(400, "Exactly one Content-Length header is required")
        try:
            length = int(lengths[0].strip())
        except ValueError as error:
            raise _HTTPReject(400, "Invalid Content-Length header") from error
        if length < 0:
            raise _HTTPReject(400, "Negative Content-Length header")
        if length > MAX_REQUEST_BYTES:
            raise _HTTPReject(413, "Request exceeds 64 KiB")
        return length

    def _read_rpc_body(self) -> dict[str, Any]:
        encodings = self.headers.get_all("Content-Encoding") or []
        if len(encodings) > 1 or (len(encodings) == 1 and encodings[0].strip().lower() != "identity"):
            raise _HTTPReject(415, "Compressed request bodies are not supported")
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type != "application/json":
            raise _HTTPReject(415, "application/json required")
        length = self._validated_content_length()
        raw_body = self.rfile.read(length)
        if len(raw_body) != length:
            raise _HTTPReject(400, "Incomplete request body")
        try:
            parsed = strict_json_loads(raw_body.decode("utf-8"))
        except (UnicodeError, ValueError, RecursionError) as error:
            raise _HTTPReject(400, "Malformed or ambiguous JSON") from error
        if not isinstance(parsed, dict):
            raise _HTTPReject(400, "JSON-RPC batches are not supported")
        return parsed

    def _check_a2a_version(self) -> bool:
        versions = self.headers.get_all("A2A-Version") or []
        return len(versions) == 1 and bool(_VERSION_RE.fullmatch(versions[0].strip()))

    def _dispatch_rpc(self, principal: str, method: str, params: Any) -> dict[str, Any]:
        runtime = self.server.runtime
        if method == "SendMessage":
            return runtime.send_message(principal, params)
        if method == "GetTask":
            return runtime.get_task(principal, params)
        if method == "ListTasks":
            return runtime.list_tasks(principal, params)
        if method == "CancelTask":
            return runtime.cancel_task(principal, params)
        raise _RPCMethodError(-32601, f"Unsupported A2A method: {method!r}")

    def do_GET(self) -> None:
        if self.path == "/.well-known/agent-card.json":
            card = build_agent_card(
                self.server.origin,
                sandbox=self.server.peer_config.sandbox,
                isolation_mode=self.server.peer_config.isolation_mode,
            )
            self._send_json(200, card)
            return
        if self._authenticate() is None:
            self._send_json(401, {"error": "Authentication required"})
            return
        self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        principal = self._authenticate()
        if principal is None:
            self._send_json(401, {"error": "Authentication required"})
            return
        if self.path != "/a2a":
            self._send_json(404, {"error": "Not found"})
            return
        try:
            payload = self._read_rpc_body()
        except _HTTPReject as reject:
            self._send_json(reject.status, {"error": reject.message})
            return
        req_id = payload.get("id")
        if type(req_id) not in (str, int, type(None)):
            req_id = None
        if not self._check_a2a_version():
            self._send_json(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32009,
                        "message": "A2A-Version: 1.0 is required; other wire versions are not supported",
                    },
                },
            )
            return
        if payload.get("jsonrpc") != "2.0" or not isinstance(payload.get("method"), str):
            self._send_json(
                200,
                {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32600, "message": "Invalid JSON-RPC 2.0 request"}},
            )
            return
        try:
            result = self._dispatch_rpc(principal, payload["method"], payload.get("params", {}))
            self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": result})
        except _RPCMethodError as error:
            self._send_json(
                200,
                {"jsonrpc": "2.0", "id": req_id, "error": {"code": error.code, "message": error.message}},
            )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run an independent local Codex A2A 1.0 loopback peer.")
    parser.add_argument("--host", default="127.0.0.1", help="Loopback host (127.0.0.1, localhost, or ::1).")
    parser.add_argument("--port", type=int, default=0, help="Port to bind (0 selects an ephemeral port).")
    parser.add_argument("--workspace", required=True, help="Workspace directory for Codex execution.")
    parser.add_argument("--token-env", default="ERGORA_A2A_PEER_TOKEN", help="Env var holding the bearer token.")
    parser.add_argument("--principal", default="ergora", help="Authenticated principal identity.")
    parser.add_argument("--sandbox", choices=sorted(_SANDBOX_MODES), default="read-only", help="Codex sandbox policy.")
    parser.add_argument("--isolation-mode", choices=landlock.ISOLATION_MODES, default="off", help="Landlock mode.")
    parser.add_argument("--allow-write", action="append", default=[], help="Extra Landlock writable path.")
    parser.add_argument("--allow-read", action="append", default=[], help="Extra Landlock read-only path.")
    parser.add_argument("--codex-executable", default="codex", help="Path or command name for codex.")
    parser.add_argument("--model", default=None, help="Optional Codex model override.")
    parser.add_argument("--inactivity-timeout", type=float, default=DEFAULT_INACTIVITY_TIMEOUT_SECONDS)
    parser.add_argument("--ready-file", default=None, help="Optional path to write bound server metadata JSON.")
    return parser


def _token_from_env(env_name: str) -> str:
    if not _ENV_NAME_RE.fullmatch(env_name):
        raise ValueError(f"Invalid bearer token environment variable name: {env_name!r}")
    token = os.environ.get(env_name, "")
    return validate_bearer_token(token)


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        _require_peer_platform()
    except ValueError as error:
        parser.error(str(error))
    bearer_token = _token_from_env(args.token_env)
    os.environ.pop(args.token_env, None)
    config = CodexPeerConfig(
        workspace=Path(args.workspace).expanduser().resolve(),
        bearer_token=bearer_token,
        host=args.host,
        port=args.port,
        principal=args.principal,
        token_env_name=args.token_env,
        sandbox=args.sandbox,
        isolation_mode=args.isolation_mode,
        extra_writable_paths=tuple(Path(p).expanduser().resolve() for p in args.allow_write),
        extra_readonly_paths=tuple(Path(p).expanduser().resolve() for p in args.allow_read),
        codex_executable=args.codex_executable,
        model=args.model,
        inactivity_timeout=args.inactivity_timeout,
    )
    server = CodexA2AServer(config)
    info = {
        "origin": server.origin,
        "agent_card_url": f"{server.origin}/.well-known/agent-card.json",
        "a2a_url": f"{server.origin}/a2a",
        "pid": os.getpid(),
        "host": config.host,
        "port": int(server.server_address[1]),
    }
    if args.ready_file:
        write_atomic_bytes(Path(args.ready_file), json.dumps(info, sort_keys=True).encode("utf-8"), mode=0o600)
    print(json.dumps(info, sort_keys=True), flush=True)

    def _handle_stop(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.runtime.shutdown_all()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
