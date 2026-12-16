"""Authenticate bounded inventory and blob requests over the pinned local socket."""

import hashlib
import hmac
import json
import os
import secrets
import selectors
import socket
import stat
import struct
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

import ergora.definitions.bundles as definition_bundles
from ergora.agents.repository import git_blobs, git_object_store
from ergora.evidence.mcp_cleanup import resolve_git_physical_store_dirs, verify_git_repo_store_grant
from ergora.identity import canonical_json_bytes, canonical_sha256

GIT_STORE_SOCKET_ENV = "ERGORA_GIT_STORE_SOCKET"
GIT_STORE_AUTH_ENV = "ERGORA_GIT_STORE_AUTH"


_PROXY_MAX_HANDLERS = 16
_PROXY_INVENTORY_PAGE_ENTRIES = 2000
_PROXY_FRAME_LIMIT = 4 << 20


_PROXY_REQUEST_TIMEOUT = 15.0
_PROXY_CLOSE_TIMEOUT = 2.0


def _set_remaining_socket_timeout(sock: socket.socket, deadline: float | None) -> None:
    if deadline is None:
        return
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ValueError("Git object proxy request timed out")
    sock.settimeout(remaining)


def _sock_read_line(
    sock: socket.socket,
    buf: bytearray,
    max_bytes: int = 16_384,
    *,
    deadline: float | None = None,
) -> bytes:
    while True:
        idx = buf.find(b"\n")
        if idx >= 0:
            if idx + 1 > max_bytes:
                raise ValueError("Git object proxy frame exceeded limit")
            line = bytes(buf[:idx + 1])
            del buf[:idx + 1]
            return line
        if len(buf) >= max_bytes:
            raise ValueError("Git object proxy frame exceeded limit")
        _set_remaining_socket_timeout(sock, deadline)
        chunk = sock.recv(min(4096, max_bytes - len(buf) + 1))
        if not chunk:
            raise ValueError("Git object proxy connection closed")
        buf.extend(chunk)


def _sock_read_exact(
    sock: socket.socket,
    buf: bytearray,
    length: int,
    *,
    deadline: float | None = None,
) -> bytes:
    while len(buf) < length:
        _set_remaining_socket_timeout(sock, deadline)
        chunk = sock.recv(min(65_536, length - len(buf)))
        if not chunk:
            raise ValueError("Git object proxy truncated payload")
        buf.extend(chunk)
    data = bytes(buf[:length])
    del buf[:length]
    return data


def _proxy_hmac(key: bytes, domain: str, payload: dict[str, Any]) -> str:
    body = domain.encode("ascii") + b":" + canonical_json_bytes(payload)
    return hmac.new(key, body, hashlib.sha256).hexdigest()


def _verify_proxy_mac(key: bytes, domain: str, message: dict[str, Any]) -> bool:
    raw_mac = message.get("mac")
    if not isinstance(raw_mac, str) or len(raw_mac) != 64 or not raw_mac.isascii():
        return False
    unsigned = {k: v for k, v in message.items() if k != "mac"}
    expected = _proxy_hmac(key, domain, unsigned)
    return hmac.compare_digest(raw_mac.encode("ascii"), expected.encode("ascii"))


def _verify_peer_uid(conn: socket.socket) -> None:
    if sys.platform != "linux" or not hasattr(socket, "SO_PEERCRED"):
        return
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", creds)
    if uid != os.geteuid():
        raise ValueError("Git object proxy peer UID differs from current user")


def _open_pinned_socket_dir(parent: Path) -> int:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    dir_fd = os.open(parent, flags)
    try:
        info = os.fstat(dir_fd)
        if info.st_uid != os.geteuid() or (info.st_mode & 0o022):
            raise ValueError("Git object proxy directory must be private and owned by current user")
    except BaseException:
        os.close(dir_fd)
        raise
    return dir_fd


def _unix_socket_address(socket_path: Path, dir_fd: int | None = None) -> tuple[str, int | None]:
    if dir_fd is not None and sys.platform == "linux":
        return f"/proc/self/fd/{dir_fd}/{socket_path.name}", None
    raw = str(socket_path)
    if len(raw.encode("utf-8")) < 100 or sys.platform != "linux":
        return raw, None
    opened = os.open(socket_path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    return f"/proc/self/fd/{opened}/{socket_path.name}", opened


def _bind_unix_socket(sock: socket.socket, socket_path: Path, *, dir_fd: int | None = None) -> None:
    addr, temp_fd = _unix_socket_address(socket_path, dir_fd=dir_fd)
    try:
        sock.bind(addr)
    finally:
        if temp_fd is not None:
            os.close(temp_fd)


def _connect_unix_socket(sock: socket.socket, socket_path: Path) -> None:
    addr, temp_fd = _unix_socket_address(socket_path)
    try:
        sock.connect(addr)
    finally:
        if temp_fd is not None:
            os.close(temp_fd)


class GitObjectProxyServer:
    """Host-confined Unix socket proxy with mutual HMAC auth bound to one frozen repo descriptor."""

    def __init__(self, repo_view: dict, socket_path: Path):
        af_unix = getattr(socket, "AF_UNIX", None)
        if af_unix is None:
            raise ValueError("Host Git object proxy requires POSIX AF_UNIX sockets")
        git_dir, common_dir = verify_git_repo_store_grant(repo_view)
        self.socket_path = socket_path
        self._socket_name = socket_path.name
        self.token = secrets.token_hex(32)
        self._key = self.token.encode("ascii")
        self.store_dirs: tuple[Path, ...] = resolve_git_physical_store_dirs(git_dir, common_dir)
        self._materialization_sha256: str = repo_view["materialization_sha256"]
        self._commit: str = repo_view["commit"]
        self._tree_sha: str = repo_view["tree_sha"]
        self._paths: list[str] | None = repo_view["paths"]
        self._overlay_sha256: str | None = repo_view.get("overlay_sha256")
        self._dir_fd: int | None = None
        self._bound_stat: os.stat_result | None = None
        self._sock: socket.socket | None = None
        self._store = git_object_store._GitObjectStore(Path(repo_view["git_dir"]))
        try:
            self._objects = self._store.index_objects(
                self._commit, self._paths, repo_view.get("overlay", {}), self._tree_sha,
            )
            if git_blobs._git_inventory_sha256(self._objects) != repo_view["inventory_sha256"]:
                raise ValueError("Repository inventory differs from its sealed descriptor")
            self._sorted_items = [(rel, oid, size) for rel, (oid, size) in sorted(self._objects.items())]
            self._allowed: frozenset[tuple[str, int]] = frozenset(self._objects.values())
            self._dir_fd = _open_pinned_socket_dir(socket_path.parent)
            self._sock = self._bind_pinned_socket(af_unix, socket_path)
            self._stop = threading.Event()
            self._handler_sem = threading.BoundedSemaphore(_PROXY_MAX_HANDLERS)
            self._clients_lock = threading.Lock()
            self._active_conns: set[socket.socket] = set()
            self._active_threads: set[threading.Thread] = set()
            self._thread = threading.Thread(target=self._serve_loop, daemon=True)
            self._thread.start()
        except BaseException:
            if self._sock is not None:
                with suppress(OSError):
                    self._sock.close()
                self._sock = None
            self._cleanup_pinned_socket()
            self._store.close()
            raise

    def _bind_pinned_socket(self, af_unix: int, socket_path: Path) -> socket.socket:
        assert_fd = self._dir_fd
        try:
            os.lstat(self._socket_name, dir_fd=assert_fd)
        except FileNotFoundError:
            pass
        else:
            raise ValueError("Git object proxy socket path already exists")
        sock = socket.socket(af_unix, socket.SOCK_STREAM)
        try:
            _bind_unix_socket(sock, socket_path, dir_fd=assert_fd)
            bound_stat = os.lstat(self._socket_name, dir_fd=assert_fd)
            if not stat.S_ISSOCK(bound_stat.st_mode) or bound_stat.st_uid != os.geteuid():
                raise ValueError("Git object proxy socket identity mismatch")
            self._bound_stat = bound_stat
            chmod_target = f"/proc/self/fd/{assert_fd}/{self._socket_name}" if assert_fd is not None and sys.platform == "linux" else socket_path
            os.chmod(chmod_target, 0o600)
            sock.listen(_PROXY_MAX_HANDLERS)
            sock.setblocking(False)
            return sock
        except BaseException:
            sock.close()
            raise

    def _cleanup_pinned_socket(self) -> None:
        dir_fd = self._dir_fd
        self._dir_fd = None
        bound = self._bound_stat
        self._bound_stat = None
        if dir_fd is None:
            return
        try:
            if bound is not None:
                with suppress(OSError):
                    if os.path.samestat(os.lstat(self._socket_name, dir_fd=dir_fd), bound):
                        os.unlink(self._socket_name, dir_fd=dir_fd)
        finally:
            with suppress(OSError):
                os.close(dir_fd)

    def _serve_loop(self) -> None:
        sock = self._sock
        if sock is None:
            return
        with selectors.DefaultSelector() as selector:
            selector.register(sock, selectors.EVENT_READ)
            while not self._stop.is_set():
                try:
                    events = selector.select(timeout=0.05)
                except (OSError, ValueError):
                    break
                if not events:
                    continue
                try:
                    conn, _ = sock.accept()
                except OSError:
                    if self._stop.is_set():
                        break
                    continue
                if self._stop.is_set() or not self._handler_sem.acquire(blocking=False):
                    with suppress(OSError):
                        conn.close()
                    continue
                thread = threading.Thread(target=self._handle_client, args=(conn,), daemon=True)
                with self._clients_lock:
                    if self._stop.is_set():
                        self._handler_sem.release()
                        with suppress(OSError):
                            conn.close()
                        break
                    self._active_conns.add(conn)
                    self._active_threads.add(thread)
                try:
                    thread.start()
                except BaseException:
                    with self._clients_lock:
                        self._active_conns.discard(conn)
                        self._active_threads.discard(thread)
                    with suppress(OSError):
                        conn.close()
                    self._handler_sem.release()
                    continue

    def _sign_reply(self, nonce: str, payload: dict[str, Any]) -> bytes:
        signed = {**payload, "nonce": nonce}
        signed["mac"] = _proxy_hmac(self._key, "resp", signed)
        return (json.dumps(signed, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")

    def _inventory_page(self, req: dict[str, Any]) -> dict[str, Any]:
        if (
            req.get("commit") != self._commit
            or req.get("tree_sha") != self._tree_sha
            or req.get("overlay_sha256") != self._overlay_sha256
        ):
            return {"ok": False, "error": "descriptor mismatch"}
        offset = req.get("offset", 0)
        if type(offset) is not int or not 0 <= offset <= len(self._sorted_items):
            return {"ok": False, "error": "invalid offset"}
        page: list[list[Any]] = []
        wire_budget = _PROXY_FRAME_LIMIT - 2048
        used_bytes = 512
        idx = offset
        while idx < len(self._sorted_items) and len(page) < _PROXY_INVENTORY_PAGE_ENTRIES:
            rel, oid, size = self._sorted_items[idx]
            row = [rel, oid, size]
            row_bytes = len(json.dumps(row, separators=(",", ":"), ensure_ascii=True).encode("ascii")) + 1
            if page and used_bytes + row_bytes > wire_budget:
                break
            page.append(row)
            used_bytes += row_bytes
            idx += 1
        return {
            "ok": True,
            "materialization_sha256": self._materialization_sha256,
            "commit": self._commit,
            "tree_sha": self._tree_sha,
            "offset": offset,
            "objects": page,
            "next_offset": idx if idx < len(self._sorted_items) else None,
        }

    def _send_signed_timeout_reply(self, conn: socket.socket, nonce: str, reply_state: dict[str, bool]) -> None:
        # Reserve a short bounded send timeout even after request deadline expiry so the client
        # receives a mutually authenticated timeout reply rather than an unsigned proxy error.
        conn.settimeout(0.5)
        reply_state["sent"] = True
        conn.sendall(
            self._sign_reply(nonce, {"ok": False, "error": "Git object proxy timed out", "timed_out": True}),
        )

    def _handle_read_blob_request(
        self, conn: socket.socket, req: dict[str, Any], deadline: float, reply_state: dict[str, bool],
    ) -> None:
        nonce = str(req["nonce"])
        oid, size = req.get("oid"), req.get("size")
        if self._stop.is_set() or not isinstance(oid, str) or type(size) is not int or (oid, size) not in self._allowed:
            _set_remaining_socket_timeout(conn, deadline)
            reply_state["sent"] = True
            conn.sendall(self._sign_reply(nonce, {"ok": False, "error": "ungranted blob"}))
            return
        read_deadline = deadline
        req_timeout = req.get("timeout_s")
        if isinstance(req_timeout, int | float) and not isinstance(req_timeout, bool) and req_timeout > 0:
            read_deadline = min(deadline, time.monotonic() + min(float(req_timeout), _PROXY_REQUEST_TIMEOUT))
        try:
            data = self._store.read_blob_bytes(oid, size, deadline=read_deadline)
        except (TimeoutError, ValueError) as error:
            if isinstance(error, TimeoutError) or "timed out" in str(error).lower():
                self._send_signed_timeout_reply(conn, nonce, reply_state)
                return
            raise
        if read_deadline <= time.monotonic():
            self._send_signed_timeout_reply(conn, nonce, reply_state)
            return
        header = self._sign_reply(nonce, {"ok": True, "oid": oid, "size": len(data)})
        _set_remaining_socket_timeout(conn, read_deadline)
        reply_state["sent"] = True
        conn.sendall(header)
        _set_remaining_socket_timeout(conn, read_deadline)
        conn.sendall(data)

    def _dispatch_request(
        self, conn: socket.socket, req: Any, deadline: float, reply_state: dict[str, bool],
    ) -> None:
        nonce = req.get("nonce") if isinstance(req, dict) else None
        if (
            not isinstance(req, dict)
            or not isinstance(nonce, str)
            or len(nonce) != 32
            or not nonce.isascii()
            or req.get("materialization_sha256") != self._materialization_sha256
            or not _verify_proxy_mac(self._key, "req", req)
        ):
            _set_remaining_socket_timeout(conn, deadline)
            reply_state["sent"] = True
            conn.sendall(b'{"ok":false,"error":"unauthorized"}\n')
            return
        op = req.get("op")
        if op == "inventory":
            reply = self._inventory_page(req)
            _set_remaining_socket_timeout(conn, deadline)
            reply_state["sent"] = True
            conn.sendall(self._sign_reply(nonce, reply))
        elif op == "read_blob":
            self._handle_read_blob_request(conn, req, deadline, reply_state)
        else:
            _set_remaining_socket_timeout(conn, deadline)
            reply_state["sent"] = True
            conn.sendall(self._sign_reply(nonce, {"ok": False, "error": "unsupported op"}))

    def _handle_client(self, conn: socket.socket) -> None:
        buf = bytearray()
        deadline = time.monotonic() + _PROXY_REQUEST_TIMEOUT
        reply_state = {"sent": False}
        try:
            _verify_peer_uid(conn)
            raw_line = _sock_read_line(conn, buf, deadline=deadline)
            req = json.loads(raw_line.decode("utf-8"))
            self._dispatch_request(conn, req, deadline, reply_state)
        except (OSError, ValueError, json.JSONDecodeError, RecursionError):
            if not reply_state["sent"]:
                with suppress(OSError):
                    conn.settimeout(0.5)
                    conn.sendall(b'{"ok":false,"error":"proxy error"}\n')
        finally:
            with self._clients_lock:
                self._active_conns.discard(conn)
                self._active_threads.discard(threading.current_thread())
            with suppress(OSError):
                conn.close()
            self._handler_sem.release()

    def close(self) -> None:
        close_deadline = time.monotonic() + _PROXY_CLOSE_TIMEOUT
        self._stop.set()
        sock = self._sock
        self._sock = None
        self._store.abort()
        with self._clients_lock:
            conns = list(self._active_conns)
            threads = list(self._active_threads)
        for conn in conns:
            with suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)
        if self._thread.is_alive():
            self._thread.join(timeout=max(0.0, close_deadline - time.monotonic()))
        if sock is not None and not self._thread.is_alive():
            with suppress(OSError):
                sock.close()
        with self._clients_lock:
            threads = list(dict.fromkeys([*threads, *self._active_threads]))
            extra_conns = [c for c in self._active_conns if c not in conns]
        for conn in extra_conns:
            with suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)
        for thread in threads:
            if thread.is_alive():
                thread.join(timeout=max(0.0, close_deadline - time.monotonic()))
        try:
            self._store.close(timeout=max(0.0, close_deadline - time.monotonic()))
        finally:
            self._cleanup_pinned_socket()


class _RemoteGitObjectStore(git_blobs._BlobLRUMixin):
    """Confined Landlock client using mutual HMAC auth bound to one frozen repo descriptor."""

    def __init__(self, socket_path: Path, *, token: str, materialization_sha256: str):
        if not hasattr(socket, "AF_UNIX"):
            raise ValueError("Remote Git object store requires POSIX AF_UNIX sockets")
        if not token or not token.isascii():
            raise ValueError("Remote Git object store requires an ASCII attempt authorization token")
        self._init_cache()
        self.socket_path = socket_path
        self._key = token.encode("ascii")
        self._materialization_sha256 = materialization_sha256
        self._closed = False

    def _rpc(
        self,
        request: dict[str, Any],
        *,
        expect_payload: bool = False,
        deadline: float | None = None,
    ) -> tuple[dict[str, Any], bytes]:
        if self._closed:
            raise ValueError("Git object store is closed")
        af_unix = getattr(socket, "AF_UNIX", None)
        if af_unix is None:
            raise ValueError("Remote Git object store requires POSIX AF_UNIX sockets")
        nonce = secrets.token_hex(16)
        unsigned = {**request, "materialization_sha256": self._materialization_sha256, "nonce": nonce}
        signed = {**unsigned, "mac": _proxy_hmac(self._key, "req", unsigned)}
        op_deadline = time.monotonic() + git_blobs._GIT_BLOB_READ_TIMEOUT
        effective_deadline = op_deadline if deadline is None else min(op_deadline, deadline)
        with socket.socket(af_unix, socket.SOCK_STREAM) as conn:
            _set_remaining_socket_timeout(conn, effective_deadline)
            _connect_unix_socket(conn, self.socket_path)
            _verify_peer_uid(conn)
            conn.sendall((json.dumps(signed, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii"))
            buf = bytearray()
            reply = json.loads(
                _sock_read_line(conn, buf, max_bytes=_PROXY_FRAME_LIMIT, deadline=effective_deadline).decode("utf-8")
            )
            if (
                not isinstance(reply, dict)
                or reply.get("nonce") != nonce
                or not _verify_proxy_mac(self._key, "resp", reply)
            ):
                raise ValueError("Git object proxy response failed mutual authentication")
            if reply.get("ok") is not True:
                raise ValueError(f"Git object proxy rejected request: {reply.get('error')}")
            if not expect_payload:
                return reply, b""
            size = reply.get("size")
            if type(size) is not int or not 0 <= size <= git_blobs._GIT_LRU_SINGLE_MAX:
                raise ValueError("Git object proxy returned invalid payload size")
            return reply, _sock_read_exact(conn, buf, size, deadline=effective_deadline)

    def _validate_inventory_row(
        self,
        row: Any,
        selector_index: git_object_store._SelectorIndex | None,
        overlay: dict[str, str],
    ) -> tuple[str, str, int]:
        if not isinstance(row, list) or len(row) != 3:
            raise ValueError("Git object proxy returned malformed inventory entry")
        rel, oid, size = row
        if (
            not isinstance(rel, str)
            or not isinstance(oid, str)
            or not git_blobs._GIT_OID_RE.fullmatch(oid)
            or type(size) is not int
            or not 0 <= size <= git_blobs._GIT_LRU_SINGLE_MAX
        ):
            raise ValueError("Git object proxy returned invalid inventory entry")
        definition_bundles.relative_path(rel, "Repository view")
        if ".git" in rel.lower().split("/") or (selector_index is not None and not selector_index.matches_file(rel)):
            raise ValueError("Git object proxy returned unselected or forbidden repository path")
        if rel in overlay and overlay[rel] != oid:
            raise ValueError("Git object proxy inventory differs from frozen overlay")
        return rel, oid, size

    def index_objects(
        self,
        commit: str,
        paths: list[str] | None,
        overlay: dict[str, str],
        expected_tree: str,
    ) -> dict[str, tuple[str, int]]:
        selector_index = git_object_store._SelectorIndex.build(paths)
        overlay_sha256 = canonical_sha256(overlay) if overlay else None
        objects: dict[str, tuple[str, int]] = {}
        total_path_bytes = 0
        offset: int | None = 0
        while offset is not None:
            reply, _ = self._rpc({
                "op": "inventory",
                "commit": commit,
                "tree_sha": expected_tree,
                "overlay_sha256": overlay_sha256,
                "offset": offset,
            })
            if (
                reply.get("materialization_sha256") != self._materialization_sha256
                or reply.get("commit") != commit
                or reply.get("tree_sha") != expected_tree
                or reply.get("offset") != offset
            ):
                raise ValueError("Git object proxy inventory differs from pinned repository view")
            rows = reply.get("objects")
            if not isinstance(rows, list):
                raise ValueError("Git object proxy returned malformed inventory page")
            for row in rows:
                rel, oid, size = self._validate_inventory_row(row, selector_index, overlay)
                total_path_bytes += len(rel.encode("utf-8"))
                if rel in objects or len(objects) >= git_object_store._GIT_MAX_FILES or total_path_bytes > git_object_store._GIT_MAX_PATH_BYTES:
                    raise ValueError("Repository view exceeds its bounded inventory")
                objects[rel] = (oid, size)
            next_offset = reply.get("next_offset")
            if next_offset is not None and (
                type(next_offset) is not int or not rows or next_offset != offset + len(rows)
            ):
                raise ValueError("Git object proxy returned invalid inventory cursor")
            offset = next_offset
        if not set(overlay).issubset(objects):
            raise ValueError("Git object proxy inventory is missing frozen overlay entries")
        git_blobs._reject_path_collisions(objects)
        return objects

    def _fetch_verified_blob(self, oid: str, expected_size: int, *, deadline: float | None = None) -> bytes:
        req: dict[str, Any] = {"op": "read_blob", "oid": oid, "size": expected_size}
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("Git object proxy request timed out")
            req["timeout_s"] = max(0.001, round(min(remaining, _PROXY_REQUEST_TIMEOUT), 3))
        reply, data = self._rpc(req, expect_payload=True, deadline=deadline)
        if reply.get("oid") != oid or len(data) != expected_size:
            raise ValueError("Git blob differs from its pinned inventory")
        git_object_store._verify_git_object_oid("blob", oid, data)
        return data

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._cache.clear()
            self._cache_bytes = 0
