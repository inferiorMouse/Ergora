"""Keep provider credentials on the host and authenticate each leaf with a fresh token."""

import hashlib
import hmac
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, contextmanager, suppress

from ergora.agents.mcp.web_search import SETTINGS, Source
from ergora.evidence.mcp_cleanup import SEARCH_AUTH_ENV
from ergora.runtime.process.process_identity import verify_peer_uid

_MAX_WORKERS = 4
_TOKEN_BYTES = 32


def _address(digest: str) -> str:
    # The abstract socket name is public. The scope digest only locates the host.
    return "\0ergora-search-" + hashlib.sha256(digest.encode()).hexdigest()


def request(digest: str, query: str, source: Source, limit: int) -> dict:
    if not query.strip() or len(query.encode()) > 512:
        raise ValueError("Expected a public query of 1–512 bytes")
    try:
        token = os.environ.get(SEARCH_AUTH_ENV, "").encode("ascii")
        if len(token) != 2 * _TOKEN_BYTES:
            raise ValueError
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
            client.settimeout(9)
            client.connect(_address(digest))
            verify_peer_uid(client)
            client.sendall(token + json.dumps(dict(query=query, source=source, limit=limit)).encode())
            return json.loads(client.recv(16384))
    except (OSError, ValueError):
        raise ValueError("Public search unavailable. Check the host provider or query.") from None


def _worker(data: bytes, settings: dict, stop: threading.Event) -> bytes:
    # Bound the complete request including DNS and slow reads, and reap it on leaf exit.
    deadline = time.monotonic() + 8
    command = [sys.executable, "-I", "-B", "-m", "ergora.agents.mcp.web_search", str(os.getpid())]
    with subprocess.Popen(command, env=settings, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as worker:
        payload: bytes | None = data
        while not stop.is_set() and time.monotonic() < deadline:
            try:
                output, _ = worker.communicate(payload, timeout=0.1)
                return output if worker.returncode == 0 else b""
            except subprocess.TimeoutExpired:
                payload = None
        worker.kill()
        return b""


@contextmanager
def host(digest: str | None, env: dict | None):
    environment = os.environ if env is None else env
    settings = {key: environment[key] for key in SETTINGS if key in environment}
    if digest is None and not settings and SEARCH_AUTH_ENV not in environment:
        yield env
        return
    child = {key: value for key, value in environment.items() if key not in SETTINGS and key != SEARCH_AUTH_ENV}
    if digest is None:
        yield child
        return
    child[SEARCH_AUTH_ENV] = secrets.token_hex(_TOKEN_BYTES)
    token = child[SEARCH_AUTH_ENV].encode("ascii")
    stop = threading.Event()

    def serve():
        while not stop.is_set():
            with suppress(OSError, ValueError), listener.accept()[0] as client:
                verify_peer_uid(client)
                client.settimeout(1)
                data = client.recv(4097)
                if not len(token) < len(data) <= 4096 or not hmac.compare_digest(data[:len(token)], token):
                    continue
                if not stop.is_set():
                    client.sendall(_worker(data[len(token):], settings, stop))

    # Each thread owns at most one connection, including the wait for its single packet.
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener, ExitStack() as threads:
        listener.bind(_address(digest))
        listener.listen(_MAX_WORKERS)
        listener.settimeout(0.1)
        try:
            for _ in range(_MAX_WORKERS):
                thread = threading.Thread(target=serve, daemon=True)
                thread.start()
                threads.callback(thread.join)
            yield child
        finally:
            stop.set()
