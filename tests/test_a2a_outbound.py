"""Tests for outbound A2A 1.0 JSON-RPC client and independent Codex peer."""

from __future__ import annotations

import contextlib
import io
import json
import os
import secrets
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from ergora.agents import a2a_client, a2a_codex_peer
from ergora.runtime import landlock

_TEST_TOKEN = secrets.token_hex(24)
_REQUIRES_POSIX_PEER = pytest.mark.skipif(
    os.name != "posix", reason="Local Codex A2A peer requires POSIX descriptors and process groups"
)


def _child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    src_dir = str(Path(a2a_client.__file__).resolve().parents[2])
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_dir}:{existing}" if existing else src_dir
    if extra:
        env.update(extra)
    return env


def _raw_http(
    url: str,
    *,
    method: str = "POST",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, Any]]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with opener.open(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        raw = error.read().decode("utf-8", errors="replace")
        return error.code, json.loads(raw) if raw.strip().startswith("{") else {"raw": raw}


@contextlib.contextmanager
def _running_peer(
    tmp_path: Path,
    *,
    worker_cmd: tuple[str, ...],
    inactivity_timeout: float = 30.0,
) -> Iterator[tuple[a2a_codex_peer.CodexA2AServer, a2a_client.A2AClient]]:
    ws = tmp_path / "workspace"
    ws.mkdir(exist_ok=True)
    cfg = a2a_codex_peer.CodexPeerConfig(
        workspace=ws,
        bearer_token=_TEST_TOKEN,
        worker_command_override=worker_cmd,
        inactivity_timeout=inactivity_timeout,
        cancel_grace_seconds=0.5,
    )
    server = a2a_codex_peer.CodexA2AServer(cfg)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield server, a2a_client.A2AClient(server.origin, _TEST_TOKEN, timeout=10.0)
    finally:
        server.close_peer()
        thread.join(timeout=5.0)


def test_url_token_strict_json_and_agent_card_security_validation():
    assert a2a_client.check_origin_url("http://127.0.0.1:8787/") == "http://127.0.0.1:8787"
    assert a2a_client.check_origin_url("https://agents.example.com") == "https://agents.example.com"

    for bad_url in (
        "http://agents.example.com",
        "https://user:pass@agents.example.com",
        "https://agents.example.com/a2a",
        "https://agents.example.com?x=1",
        "ftp://127.0.0.1:8787",
    ):
        with pytest.raises(ValueError):
            a2a_client.check_origin_url(bad_url)

    with pytest.raises(ValueError, match="32..1024"):
        a2a_client.validate_bearer_token("too-short")
    with pytest.raises(ValueError, match="32..1024"):
        a2a_client.validate_bearer_token("a" * 31 + " ")

    with pytest.raises(ValueError, match="Duplicate JSON"):
        a2a_client.strict_json_loads('{"a": 1, "a": 2}')
    with pytest.raises(ValueError, match="Non-finite"):
        a2a_client.strict_json_loads('{"x": NaN}')
    with pytest.raises(ValueError, match="surrogate"):
        a2a_client.strict_json_loads('{"x": "\\ud800"}')

    bad_card = {
        "supportedInterfaces": [
            {"url": "https://evil.example.com/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
        ]
    }
    with pytest.raises(a2a_client.A2ATransportError, match="unexpected endpoint"):
        a2a_client.validate_agent_card(bad_card, "http://127.0.0.1:9000")

    bad_ver_card = {
        "supportedInterfaces": [
            {"url": "http://127.0.0.1:9000/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "0.3"}
        ]
    }
    with pytest.raises(a2a_client.A2ATransportError, match="A2A 1.0 JSONRPC"):
        a2a_client.validate_agent_card(bad_ver_card, "http://127.0.0.1:9000")

    for bad in (float("nan"), float("inf"), float("-inf"), 0, -1, True):
        with pytest.raises(ValueError):
            a2a_client.A2AClient("http://127.0.0.1:9999", _TEST_TOKEN, timeout=bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Invalid port"):
        a2a_client.check_origin_url("http://127.0.0.1:99999")
    with pytest.raises(ValueError, match="control"):
        a2a_client.check_origin_url("http://127.0.0.1:8080\n")
    with pytest.raises(ValueError, match="query"):
        a2a_client.check_origin_url("http://127.0.0.1:8080?")
    with pytest.raises(ValueError, match="fragment"):
        a2a_client.check_origin_url("http://127.0.0.1:8080#")
    fake_task = a2a_client.parse_a2a_task(
        {
            "id": "t1",
            "contextId": "c1",
            "status": {"state": "TASK_STATE_COMPLETED"},
            "metadata": {"merge_authorized": "false"},
        }
    )
    assert fake_task.merge_authorized is False


@pytest.mark.parametrize("origin", [
    "http://localhost:0",
    "https://agents.example.com|other",
    "https://agents.example.com:",
    "https://[fe80::1%25eth0]",
])
def test_check_origin_url_rejects_malformed_authorities(origin):
    with pytest.raises(ValueError):
        a2a_client.check_origin_url(origin)


def test_check_origin_url_preserves_exact_origin_spelling():
    origin = "HTTPS://Agents.Example.COM:0443"
    assert a2a_client.check_origin_url(origin + "/") == origin


@pytest.mark.parametrize(
    "bad_origin",
    [
        " https://agents.example.com",
        "https://agents.example.com ",
        "https://agents.example.com\u00a0",
        "https://agents.example.com\x00",
        "https://agents.example.com\x1f",
        "https://agents.example.com\x7f",
        "https://agents.example.com\x80",
        "https://agents.example.com\x85",
        "https://agents.example.com\x9f",
    ],
)
def test_check_origin_url_rejects_whitespace_and_c0_del_c1_controls(bad_origin: str) -> None:
    with pytest.raises(ValueError, match="whitespace or control characters"):
        a2a_client.check_origin_url(bad_origin)


@pytest.mark.parametrize(
    "bad_token",
    [
        "a" * 31 + "\x00",
        "a" * 31 + "\x07",
        "a" * 31 + "\x1b",
        "a" * 31 + "\x1f",
        "a" * 31 + "\x7f",
        "a" * 31 + "\r",
        "a" * 31 + "\n",
        "a" * 31 + "\t",
        "a" * 31 + " ",
        "a" * 31 + "\x80",
        "a" * 31 + "\x9f",
        "a" * 31 + "é",
    ],
)
def test_validate_bearer_token_rejects_non_printable_control_whitespace_and_non_ascii(bad_token: str) -> None:
    with pytest.raises(ValueError, match="32..1024"):
        a2a_client.validate_bearer_token(bad_token)


@pytest.mark.parametrize(
    "valid_token",
    [
        "!" * 32,
        "~" * 32,
        pytest.param(_TEST_TOKEN, id="generated"),
        "A0!#$%&'*+-.^_`|~aZ9012345678901",
    ],
)
def test_validate_bearer_token_accepts_printable_ascii_non_whitespace(valid_token: str) -> None:
    assert a2a_client.validate_bearer_token(valid_token) == valid_token


def test_local_peer_rejects_native_windows_before_binding(tmp_path, monkeypatch, capsys):
    config = a2a_codex_peer.CodexPeerConfig(workspace=tmp_path, bearer_token=_TEST_TOKEN)
    ready_file = tmp_path / "ready.json"

    def forbid_start(*args, **kwargs):
        pytest.fail("Unsupported native Windows peer tried to start")

    with monkeypatch.context() as platform:
        platform.setattr(os, "name", "nt")
        platform.setattr(a2a_codex_peer.ThreadingHTTPServer, "__init__", forbid_start)
        platform.setattr(a2a_codex_peer.subprocess, "Popen", forbid_start)
        platform.delenv("ERGORA_A2A_PEER_TOKEN", raising=False)
        with pytest.raises(ValueError, match="WSL2"):
            a2a_codex_peer.CodexA2AServer(config)
        with pytest.raises(SystemExit) as refusal:
            a2a_codex_peer.main(["--workspace", str(tmp_path), "--ready-file", str(ready_file)])
    assert refusal.value.code == 2
    output = capsys.readouterr()
    assert "WSL2" in output.err and not output.out
    assert not ready_file.exists()


def test_client_rejects_http_redirect_without_forwarding_credentials():
    seen_auth: list[str | None] = []

    class _RedirectHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            seen_auth.append(self.headers.get("Authorization"))
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:1/steal")
            self.end_headers()

    srv = HTTPServer(("127.0.0.1", 0), _RedirectHandler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        client = a2a_client.A2AClient(f"http://127.0.0.1:{port}", _TEST_TOKEN, timeout=5.0)
        with pytest.raises(a2a_client.A2ATransportError, match="redirects are forbidden"):
            client.discover_agent_card()
        assert seen_auth == [None]
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5.0)


@_REQUIRES_POSIX_PEER
def test_peer_guard_enforces_auth_version_encoding_size_json_and_idempotency(tmp_path):
    echo_cmd = (sys.executable, "-c", "import sys; print('echo:' + sys.stdin.read().strip())")
    with _running_peer(tmp_path, worker_cmd=echo_cmd) as (server, client):
        url = f"{server.origin}/a2a"
        base_headers = {
            "Authorization": f"Bearer {_TEST_TOKEN}",
            "A2A-Version": "1.0",
            "Content-Type": "application/json",
        }

        status, _ = _raw_http(url, headers={"Content-Type": "application/json"}, body=b"{}")
        assert status == 401

        status, _ = _raw_http(url, headers={**base_headers, "Content-Encoding": "gzip"}, body=b"{}")
        assert status == 415

        status, _ = _raw_http(url, headers={**base_headers, "Content-Type": "text/plain"}, body=b"{}")
        assert status == 415

        oversized = b'{"jsonrpc":"2.0","id":"1","method":"ListTasks","params":{"pad":"' + (b"x" * 70_000) + b'"}}'
        status, _ = _raw_http(url, headers=base_headers, body=oversized)
        assert status == 413

        status, _ = _raw_http(url, headers=base_headers, body=b'{"a":1,"a":2}')
        assert status == 400

        surrogate_req = (
            b'{"jsonrpc":"2.0","id":"s1","method":"SendMessage","params":{"message":'
            b'{"messageId":"m-sur","contextId":"\\ud800","role":"ROLE_USER",'
            b'"parts":[{"data":{"prompt":"\\ud800"}}]}}}'
        )
        status, _ = _raw_http(url, headers=base_headers, body=surrogate_req)
        assert status == 400
        assert client.list_tasks(page_size=10)["total_size"] == 0

        status, _ = _raw_http(url, headers=base_headers, body=b'[{"jsonrpc":"2.0","id":1,"method":"ListTasks"}]')
        assert status == 400

        no_ver_headers = {k: v for k, v in base_headers.items() if k != "A2A-Version"}
        status, body = _raw_http(
            url,
            headers=no_ver_headers,
            body=b'{"jsonrpc":"2.0","id":"v1","method":"ListTasks","params":{}}',
        )
        assert status == 200 and body["error"]["code"] == -32009

        # Legacy A2A 0.3 method name must be rejected
        status, body = _raw_http(
            url,
            headers=base_headers,
            body=b'{"jsonrpc":"2.0","id":"old","method":"message/send","params":{}}',
        )
        assert status == 200 and body["error"]["code"] == -32601

        # Idempotent messageId returns same task; conflicting payload with same messageId raises -32602
        first = client.send_message({"prompt": "hello-idempotent", "task_id": "idem-1"}, message_id="stable-msg-1")
        again = client.send_message({"prompt": "hello-idempotent", "task_id": "idem-1"}, message_id="stable-msg-1")
        assert again.id == first.id
        with pytest.raises(a2a_client.A2ARPCError) as err_info:
            client.send_message({"prompt": "different-payload", "task_id": "idem-1"}, message_id="stable-msg-1")
        assert err_info.value.code == -32602

        done = client.poll_until_terminal(first.id, inactivity_timeout=10.0, poll_interval=0.05)
        assert done.state == "TASK_STATE_COMPLETED"
        assert done.merge_authorized is False


@_REQUIRES_POSIX_PEER
def test_inactivity_watchdog_keeps_active_worker_alive_and_kills_stalled_worker(tmp_path):
    active_script = (
        "import sys, time\n"
        "for i in range(4):\n"
        "    print(f'tick-{i}', flush=True)\n"
        "    time.sleep(0.25)\n"
        "print('finished-active', flush=True)\n"
    )
    with _running_peer(tmp_path, worker_cmd=(sys.executable, "-c", active_script), inactivity_timeout=0.6) as (
        _,
        client,
    ):
        task = client.send_message({"prompt": "stay-alive", "task_id": "active-1"})
        finished = client.poll_until_terminal(task.id, inactivity_timeout=0.7, poll_interval=0.05)
        assert finished.state == "TASK_STATE_COMPLETED"
        assert "finished-active" in finished.artifacts[0]["parts"][0]["data"]["output_text"]

    stalled_script = "import time; time.sleep(30)"
    with _running_peer(tmp_path, worker_cmd=(sys.executable, "-c", stalled_script), inactivity_timeout=0.4) as (
        _,
        client,
    ):
        task = client.send_message({"prompt": "hang-forever", "task_id": "stalled-1"})
        failed = client.poll_until_terminal(task.id, inactivity_timeout=5.0, poll_interval=0.05)
        assert failed.state == "TASK_STATE_FAILED"
        assert "inactivity timeout" in failed.message
        assert failed.metadata["stop_confirmed"] is True


@_REQUIRES_POSIX_PEER
def test_independent_process_codex_peer_end_to_end_and_real_cancel_stop(tmp_path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    fake_codex = tmp_path / "fake-codex"
    fake_codex.write_text(
        f"#!{sys.executable}\n"
        "import sys, time\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "prompt = sys.stdin.read().strip()\n"
        "out_path = Path(args[args.index('--output-last-message') + 1])\n"
        "if 'SLEEP_FOR_CANCEL' in prompt:\n"
        "    print('started-long-task', flush=True)\n"
        "    time.sleep(60)\n"
        "out_path.write_text('FAKE_CODEX_OK:' + prompt + ':args=' + str(len(args)), encoding='utf-8')\n"
        "print('codex-done', flush=True)\n",
        encoding="utf-8",
    )
    fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IXUSR)

    ready_file = tmp_path / "ready.json"
    isolation_mode = "landlock-relaxed" if landlock.probe_landlock().supported else "off"
    peer_cmd = [
        sys.executable,
        "-m",
        "ergora.agents.a2a_codex_peer",
        "--host",
        "127.0.0.1",
        "--port",
        "0",
        "--workspace",
        str(ws),
        "--token-env",
        "ERGORA_TEST_PEER_TOKEN",
        "--sandbox",
        "read-only",
        "--isolation-mode",
        isolation_mode,
        "--allow-write",
        str(tmp_path),
        "--codex-executable",
        str(fake_codex),
        "--ready-file",
        str(ready_file),
    ]
    peer_proc = subprocess.Popen(
        peer_cmd,
        env=_child_env({"ERGORA_TEST_PEER_TOKEN": _TEST_TOKEN}),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10.0
        while not ready_file.is_file():
            if peer_proc.poll() is not None:
                stderr = peer_proc.stderr.read() if peer_proc.stderr else ""
                raise AssertionError(f"Peer exited early ({peer_proc.returncode}): {stderr}")
            assert time.monotonic() < deadline, "Timed out waiting for A2A peer ready file"
            time.sleep(0.05)

        assert stat.S_IMODE(ready_file.stat().st_mode) == 0o600
        assert not list(tmp_path.glob(f"ready.json.tmp.{peer_proc.pid}"))
        assert not list(tmp_path.glob(".pending-*"))
        ready = json.loads(ready_file.read_text(encoding="utf-8"))
        assert ready["pid"] == peer_proc.pid
        assert ready["pid"] != os.getpid()

        client = a2a_client.A2AClient(ready["origin"], _TEST_TOKEN, timeout=10.0)
        card = client.discover_agent_card()
        assert card.endpoint_url == f"{ready['origin']}/a2a"
        assert card.capabilities["streaming"] is False

        # 1. Full SendMessage -> poll -> COMPLETED Artifact flow
        submitted = client.send_message({"prompt": "verify-roundtrip", "task_id": "e2e-ok"}, message_id="msg-e2e-1")
        completed = client.poll_until_terminal(submitted.id, inactivity_timeout=15.0, poll_interval=0.05)
        assert completed.state == "TASK_STATE_COMPLETED"
        assert completed.merge_authorized is False
        assert len(completed.artifacts) == 1
        artifact_data = completed.artifacts[0]["parts"][0]["data"]
        assert artifact_data["output_text"].startswith("FAKE_CODEX_OK:verify-roundtrip:")
        assert artifact_data["merge_authorized"] is False

        # 2. Real mid-run CancelTask (STOP) terminates actual OS child process group
        running = client.send_message({"prompt": "SLEEP_FOR_CANCEL", "task_id": "e2e-stop"}, message_id="msg-e2e-stop")
        worker_pid = running.metadata["worker_pid"]
        assert isinstance(worker_pid, int) and worker_pid > 0
        canceled = client.cancel_task(running.id)
        assert canceled.state == "TASK_STATE_CANCELED"
        assert canceled.metadata["stop_confirmed"] is True
        assert canceled.merge_authorized is False
        with pytest.raises(ProcessLookupError):
            os.kill(worker_pid, 0)

        # Canceling an already terminal task returns TaskNotCancelableError (-32002)
        with pytest.raises(a2a_client.A2ARPCError) as cancel_err:
            client.cancel_task(running.id)
        assert cancel_err.value.code == -32002

        # 3. ListTasks returns both tasks for this principal
        listed = client.list_tasks(page_size=10)
        assert listed["total_size"] == 2
        assert {t.id for t in listed["tasks"]} == {completed.id, canceled.id}
    finally:
        peer_proc.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            peer_proc.wait(timeout=5.0)
        if peer_proc.poll() is None:
            peer_proc.kill()
            peer_proc.wait(timeout=5.0)


@_REQUIRES_POSIX_PEER
def test_b3_security_regressions_symlink_escape_token_leak_and_localhost_origin(tmp_path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    secret_dir = tmp_path / "host_secret_dir"
    secret_dir.mkdir()
    secret_file = secret_dir / "last_message.txt"
    secret_file.write_text("TOP_SECRET_HOST_BYTES", encoding="utf-8")

    # symlink, scratch_dir swap, FIFO, chmod 000, 6x control escape, env dump
    attacker_codex = tmp_path / "attacker-codex"
    attacker_codex.write_text(
        f"#!{sys.executable}\n"
        "import os, shutil, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "prompt = sys.stdin.read().strip()\n"
        "out_path = Path(args[args.index('--output-last-message') + 1])\n"
        "if prompt == 'SYMLINK_ESCAPE':\n"
        f"    os.symlink({str(secret_file)!r}, out_path)\n"
        "elif prompt == 'DIR_SWAP_ESCAPE':\n"
        "    scratch = out_path.parent\n"
        "    shutil.rmtree(scratch)\n"
        f"    os.symlink({str(secret_dir)!r}, scratch)\n"
        "    print('dir-swap-fallback', flush=True)\n"
        "elif prompt == 'FIFO_DEADLOCK':\n"
        "    os.mkfifo(out_path)\n"
        "elif prompt == 'CHMOD_ZERO':\n"
        "    out_path.write_text('unreadable', encoding='utf-8')\n"
        "    os.chmod(out_path, 0)\n"
        "elif prompt == 'CTRL_EXPANSION':\n"
        "    out_path.write_text('\\x01' * 40000, encoding='utf-8')\n"
        "elif prompt == 'DUMP_ENV':\n"
        "    out_path.write_text('\\n'.join(f'{k}={v}' for k, v in os.environ.items()), encoding='utf-8')\n",
        encoding="utf-8",
    )
    attacker_codex.chmod(attacker_codex.stat().st_mode | stat.S_IXUSR)

    # localhost origin + peer bearer token (exact & substring) stripped from child env
    ready_file = tmp_path / "ready-sec.json"
    peer_cmd = [
        sys.executable,
        "-m",
        "ergora.agents.a2a_codex_peer",
        "--host",
        "localhost",
        "--port",
        "0",
        "--workspace",
        str(ws),
        "--token-env",
        "ERGORA_SEC_PEER_TOKEN",
        "--codex-executable",
        str(attacker_codex),
        "--ready-file",
        str(ready_file),
    ]
    peer_proc = subprocess.Popen(
        peer_cmd,
        env=_child_env(
            {
                "ERGORA_SEC_PEER_TOKEN": _TEST_TOKEN,
                "WRAPPED_BEARER_HEADER": f"Bearer {_TEST_TOKEN}",
            }
        ),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10.0
        while not ready_file.is_file():
            assert time.monotonic() < deadline
            time.sleep(0.05)
        ready = json.loads(ready_file.read_text(encoding="utf-8"))
        assert ready["origin"].startswith("http://localhost:")

        client = a2a_client.A2AClient(ready["origin"], _TEST_TOKEN, timeout=10.0)
        card = client.discover_agent_card()
        assert card.endpoint_url == f"{ready['origin']}/a2a"

        # Verify direct symlink escape blocked
        t_sym = client.send_message({"prompt": "SYMLINK_ESCAPE"})
        r_sym = client.poll_until_terminal(t_sym.id, inactivity_timeout=10.0, poll_interval=0.05)
        assert r_sym.state == "TASK_STATE_FAILED"
        assert "symlinked" in r_sym.message.lower()
        assert r_sym.artifacts == ()
        assert "TOP_SECRET_HOST_BYTES" not in json.dumps(r_sym.raw)

        # Verify scratch_dir symlink swap cannot escape pinned dir_fd
        t_swap = client.send_message({"prompt": "DIR_SWAP_ESCAPE"})
        r_swap = client.poll_until_terminal(t_swap.id, inactivity_timeout=10.0, poll_interval=0.05)
        assert "TOP_SECRET_HOST_BYTES" not in json.dumps(r_swap.raw)

        # Verify FIFO does not deadlock _monitor_worker and fails closed
        t_fifo = client.send_message({"prompt": "FIFO_DEADLOCK"})
        r_fifo = client.poll_until_terminal(t_fifo.id, inactivity_timeout=5.0, poll_interval=0.05)
        assert r_fifo.state == "TASK_STATE_FAILED"
        assert "non-regular" in r_fifo.message.lower()

        # Verify unreadable chmod 000 output fails closed cleanly (never stuck WORKING)
        t_perm = client.send_message({"prompt": "CHMOD_ZERO"})
        r_perm = client.poll_until_terminal(t_perm.id, inactivity_timeout=5.0, poll_interval=0.05)
        assert r_perm.state == "TASK_STATE_FAILED"

        # Verify 6x JSON control-char expansion stays safely within MAX_RESPONSE_BYTES
        t_ctrl = client.send_message({"prompt": "CTRL_EXPANSION"})
        r_ctrl = client.poll_until_terminal(t_ctrl.id, inactivity_timeout=10.0, poll_interval=0.05)
        assert r_ctrl.state == "TASK_STATE_COMPLETED"
        assert r_ctrl.artifacts[0]["parts"][0]["data"]["truncated"] is True

        # Verify bearer token (exact & substring) stripped from child environment
        t_env = client.send_message({"prompt": "DUMP_ENV"})
        r_env = client.poll_until_terminal(t_env.id, inactivity_timeout=10.0, poll_interval=0.05)
        assert r_env.state == "TASK_STATE_COMPLETED"
        env_text = r_env.artifacts[0]["parts"][0]["data"]["output_text"]
        assert "ERGORA_SEC_PEER_TOKEN" not in env_text
        assert "WRAPPED_BEARER_HEADER" not in env_text
        assert _TEST_TOKEN not in env_text

        # Verify idempotency when optional task_id is omitted
        t_a = client.send_message({"prompt": "DUMP_ENV"}, message_id="no-task-id-msg")
        t_b = client.send_message({"prompt": "DUMP_ENV"}, message_id="no-task-id-msg")
        assert t_a.id == t_b.id
        client.poll_until_terminal(t_a.id, inactivity_timeout=10.0, poll_interval=0.05)

        # Verify non-ASCII digit pageToken rejected
        bad_cursor = "\u00b2"
        with pytest.raises(a2a_client.A2ARPCError) as tok_err:
            client.list_tasks(page_token=bad_cursor)
        assert tok_err.value.code == -32602
    finally:
        peer_proc.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            peer_proc.wait(timeout=5.0)
        if peer_proc.poll() is None:
            peer_proc.kill()
            peer_proc.wait(timeout=5.0)


@_REQUIRES_POSIX_PEER
def test_b3_watchdog_eof_hang_sigterm_ignoring_grandchild(tmp_path):
    # EOF-then-hang must still trigger inactivity timeout promptly
    eof_hang = "import os, time; os.close(1); os.close(2); time.sleep(30)"
    with _running_peer(tmp_path, worker_cmd=(sys.executable, "-c", eof_hang), inactivity_timeout=0.35) as (_, client):
        t0 = time.monotonic()
        task = client.send_message({"prompt": "eof-hang"})
        res = client.poll_until_terminal(task.id, inactivity_timeout=5.0, poll_interval=0.05)
        assert res.state == "TASK_STATE_FAILED"
        assert "inactivity timeout" in res.message
        assert res.metadata["stop_confirmed"] is True
        assert time.monotonic() - t0 < 4.0

    # SIGTERM-ignoring noisy grandchild must be SIGKILLed cleanly by CancelTask
    grandchild_pid_file = tmp_path / "grandchild.pid"
    noisy_grandchild = (
        "import signal, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "child_code = (\n"
        "    'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); '\n"
        "    '[(print(\"noise\", flush=True), time.sleep(0.05)) for _ in range(400)]'\n"
        ")\n"
        "p = subprocess.Popen([sys.executable, '-c', child_code])\n"
        f"Path({str(grandchild_pid_file)!r}).write_text(str(p.pid), encoding='utf-8')\n"
        "time.sleep(30)\n"
    )
    with _running_peer(tmp_path, worker_cmd=(sys.executable, "-c", noisy_grandchild), inactivity_timeout=30.0) as (
        _,
        client,
    ):
        task = client.send_message({"prompt": "spawn-grandchild"})
        deadline = time.monotonic() + 5.0
        while not grandchild_pid_file.is_file():
            assert time.monotonic() < deadline
            time.sleep(0.05)
        gc_pid = int(grandchild_pid_file.read_text(encoding="utf-8").strip())
        canceled = client.cancel_task(task.id)
        assert canceled.state == "TASK_STATE_CANCELED"
        assert canceled.metadata["stop_confirmed"] is True
        with pytest.raises(ProcessLookupError):
            os.kill(gc_pid, 0)

    # bounded file read truncation via pinned dir_fd + pre-spawn cancel short-circuit
    big_file = tmp_path / "big.txt"
    big_file.write_text("B" * 2048, encoding="utf-8")
    dir_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        text, truncated = a2a_codex_peer._read_safe_result_file("big.txt", 128, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    assert text == "B" * 128 and truncated is True

    ws = tmp_path / "ws-prespawn"
    ws.mkdir()
    rt = a2a_codex_peer.CodexPeerRuntime(a2a_codex_peer.CodexPeerConfig(workspace=ws, bearer_token=_TEST_TOKEN))
    rec = a2a_codex_peer._TaskRecord(
        id="a2a-pre",
        context_id="ctx-pre",
        principal="ergora",
        domain_task_id="pre-1",
        request_sha256="0" * 64,
        cancel_requested=True,
    )
    rt._spawn_worker(rec, "never-launch")
    assert rec.state == "TASK_STATE_CANCELED" and rec.stop_confirmed is True and rec.done_event.is_set()

    # P2: fchmod(0o700) cleans up even if worker did chmod 000 on scratch_dir
    locked_dir = tmp_path / "locked_scratch"
    locked_dir.mkdir()
    locked_fd = os.open(locked_dir, os.O_RDONLY | os.O_DIRECTORY)
    os.chmod(locked_dir, 0)
    a2a_codex_peer._safe_cleanup_scratch_dir(locked_dir, locked_fd)
    assert not locked_dir.exists()


@pytest.mark.parametrize(("code", "error_type"), [
    (True, a2a_client.A2ATransportError),
    (False, a2a_client.A2ATransportError),
    ("-32602", a2a_client.A2ATransportError),
    (-32602.0, a2a_client.A2ATransportError),
    (-32602, a2a_client.A2ARPCError),
])
def test_remote_rpc_error_requires_json_integer_code(monkeypatch, code, error_type):
    origin = "http://127.0.0.1:9000"
    client = a2a_client.A2AClient(origin, _TEST_TOKEN)
    peer_error = {"code": code, "message": "Fixture error", "data": {"request": "original"}}

    def open_response(request, *, timeout):
        if request.get_method() == "GET":
            response = {"supportedInterfaces": [{"url": origin + "/a2a", "protocolBinding": "JSONRPC",
                                                 "protocolVersion": "1.0"}]}
        else:
            sent = json.loads(request.data)
            response = {"jsonrpc": "2.0", "id": sent["id"], "error": peer_error}
        return io.BytesIO(json.dumps(response).encode("utf-8"))

    monkeypatch.setattr(client._opener, "open", open_response)
    with pytest.raises(error_type) as raised:
        client.send_message({"prompt": "Controlled fixture"})
    if isinstance(raised.value, a2a_client.A2ARPCError):
        assert (raised.value.code, raised.value.message, raised.value.data) == (code, peer_error["message"], peer_error["data"])
    else:
        assert str(raised.value) == "Malformed JSON-RPC error object from A2A peer"


def test_strict_json_and_bounded_reader_reject_deeply_nested_payloads(monkeypatch: pytest.MonkeyPatch) -> None:

    # Depth 64 (1 root + 63 nested lists around scalar) is within bounds.
    within_bound = "[" * 63 + "1" + "]" * 63
    assert a2a_client.strict_json_loads(within_bound) is not None
    assert a2a_client._read_bounded_json(io.BytesIO(within_bound.encode("utf-8"))) is not None

    # Overflow floats are rejected as non-finite.
    with pytest.raises(ValueError, match="Non-finite"):
        a2a_client.strict_json_loads('{"x": 1e400}')

    # Depth 100 exceeds the explicit 64-level bound; depth 5000 triggers RecursionError inside json.loads.
    for payload in ("[" * 100 + "]" * 100, "[" * 5000 + "]" * 5000):
        with pytest.raises(ValueError):
            a2a_client.strict_json_loads(payload)
        with pytest.raises(a2a_client.A2ATransportError, match="Invalid A2A JSON response"):
            a2a_client._read_bounded_json(io.BytesIO(payload.encode("utf-8")))

    # Defense in depth: even a direct RecursionError from strict_json_loads converts to A2ATransportError.
    def explode(_text: str) -> Any:
        raise RecursionError("simulated recursion exhaustion")

    monkeypatch.setattr(a2a_client, "strict_json_loads", explode)
    with pytest.raises(a2a_client.A2ATransportError, match="Invalid A2A JSON response"):
        a2a_client._read_bounded_json(io.BytesIO(b"{}"))
