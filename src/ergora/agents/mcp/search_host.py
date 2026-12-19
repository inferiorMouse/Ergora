"""Keep search credentials out of Agent environments, MCP launchers, scopes and logs."""

import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager, suppress

from ergora.agents.mcp.web_search import SETTINGS, Source


def _address(digest: str) -> str:
    # Linux abstract sockets disappear on close. Never publish the scope digest as the address.
    return "\0ergora-search-" + hashlib.sha256(digest.encode()).hexdigest()


def request(digest: str, query: str, source: Source, limit: int) -> dict:
    if not query.strip() or len(query.encode()) > 512:
        raise ValueError("Expected a public query of 1–512 bytes")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
            client.settimeout(9)
            client.connect(_address(digest))
            client.sendall(digest.encode() + json.dumps(dict(query=query, source=source, limit=limit)).encode())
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
    child = {key: value for key, value in environment.items() if key not in SETTINGS} if settings else env
    if digest is None:
        yield child
        return
    stop = threading.Event()

    def serve():
        while not stop.is_set():
            with suppress(OSError), listener.accept()[0] as client:
                client.settimeout(1)
                data = client.recv(4096)
                if data[:64] == digest_bytes and not stop.is_set():
                    client.sendall(_worker(data[64:], settings, stop))

    digest_bytes = digest.encode()
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
        listener.bind(_address(digest))
        listener.listen()
        listener.settimeout(0.1)
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            yield child
        finally:
            stop.set()
            thread.join()
