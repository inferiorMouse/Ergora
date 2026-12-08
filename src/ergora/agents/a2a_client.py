"""Pure-stdlib A2A 1.0 JSON-RPC outbound client for Ergora peer delegation.

Enforces the A2A 1.0 transport security invariants:
- HTTPS origins or loopback HTTP only (no credentials, path, query, or fragment).
- Same-origin Agent Card endpoint verification (`/a2a`, JSONRPC, 1.0.x).
- Strict JSON decoding (rejects duplicate keys and non-finite numbers).
- Disables HTTP redirects and ambient HTTP proxy environment variables.
- Supports 300-second inactivity/liveness polling that never interrupts active progress.
"""

from __future__ import annotations

import json
import math
import re
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any

from ergora.storage.assets import parse_json as _parse_json
from ergora.storage.urls import parse_http_url

A2A_PROTOCOL_VERSION = "1.0"
MAX_RESPONSE_BYTES = 262_144
DEFAULT_INACTIVITY_TIMEOUT_SECONDS = 300.0
TERMINAL_TASK_STATES: frozenset[str] = frozenset(
    {
        "TASK_STATE_COMPLETED",
        "TASK_STATE_CANCELED",
        "TASK_STATE_FAILED",
        "TASK_STATE_REJECTED",
    }
)

_VERSION_RE = re.compile(r"1\.0(?:\.\d+)?")
_TOKEN_MIN_LEN = 32
_TOKEN_MAX_LEN = 1024


class A2AError(RuntimeError):
    """Base error for outbound A2A 1.0 operations."""


class A2ATransportError(A2AError):
    """Transport, framing, redirect, origin, or response parsing error."""


class A2ARPCError(A2AError):
    """JSON-RPC 2.0 error returned by an A2A 1.0 peer."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"A2A JSON-RPC error {code}: {message}")
        self.code = code
        self.message = message
        self.data = data


class A2ATimeoutError(A2AError):
    """Raised when an A2A task exceeds the configured inactivity window without progress."""


def require_positive_finite(value: Any, *, name: str) -> float:
    """Validate that a timeout/duration parameter is a finite positive number (never bool/NaN/inf)."""
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a positive finite number")
    return float(value)


def check_origin_url(url: str) -> str:
    """Validate and normalize an A2A peer origin URL."""
    try:
        parts = parse_http_url(url)
    except ValueError as error:
        raise ValueError(f"Invalid A2A peer URL: {error}") from None
    if parts.path not in {"", "/"}:
        raise ValueError("A2A peer URL must be an origin without path, query, or fragment")
    if parts.scheme == "http" and not parts.is_loopback:
        raise ValueError("HTTP A2A peers are allowed only on loopback; use HTTPS otherwise")
    return url.rstrip("/")


def validate_bearer_token(token: str) -> str:
    """Validate an A2A bearer secret (32..1024 printable ASCII non-whitespace characters)."""
    if (
        not isinstance(token, str)
        or not (_TOKEN_MIN_LEN <= len(token) <= _TOKEN_MAX_LEN)
        or any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in token)
    ):
        raise ValueError("A2A bearer token must be 32..1024 printable ASCII non-whitespace characters")
    return token


def strict_json_loads(text: str) -> Any:
    """Parse bounded JSON while rejecting duplicate keys, non-finite numbers, and lone UTF-16 surrogates."""
    if not isinstance(text, str):
        raise ValueError("JSON payload must be text")
    try:
        parsed = _parse_json(text, "A2A JSON payload", finite=True, bounded=True)
    except RecursionError as error:
        raise ValueError("A2A JSON payload exceeds maximum nesting depth") from error
    try:
        json.dumps(parsed, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except UnicodeEncodeError as error:
        raise ValueError("Lone UTF-16 surrogates are not allowed in JSON") from error
    return parsed


def _check_interface_origin(raw_url: Any, expected_origin: str) -> str:
    if not isinstance(raw_url, str) or not raw_url:
        raise A2ATransportError("Agent Card interface is missing a URL")
    if raw_url != f"{expected_origin}/a2a":
        raise A2ATransportError("Agent Card redirects credentials to an unexpected endpoint")
    return raw_url


def validate_agent_card(card: Any, expected_origin: str) -> str:
    """Verify A2A 1.0 Agent Card interfaces are same-origin and support JSON-RPC 1.0."""
    if not isinstance(card, dict):
        raise A2ATransportError("Agent Card must be a JSON object")
    interfaces = card.get("supportedInterfaces")
    if not isinstance(interfaces, list) or not interfaces:
        raise A2ATransportError("Agent Card has no supportedInterfaces")
    jsonrpc_endpoint: str | None = None
    for item in interfaces:
        if not isinstance(item, dict):
            raise A2ATransportError("Agent Card interface entry must be an object")
        endpoint_url = _check_interface_origin(item.get("url"), expected_origin)
        binding = item.get("protocolBinding")
        version = item.get("protocolVersion")
        if binding == "JSONRPC" and isinstance(version, str) and _VERSION_RE.fullmatch(version):
            jsonrpc_endpoint = endpoint_url
    if jsonrpc_endpoint is None:
        raise A2ATransportError("Agent Card does not advertise an A2A 1.0 JSONRPC interface")
    return jsonrpc_endpoint


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> Any:
        code = args[2] if len(args) >= 3 else kwargs.get("code", "3xx")
        raise A2ATransportError(f"HTTP redirects are forbidden for A2A requests (status {code})")


@dataclass(frozen=True)
class AgentCardSummary:
    name: str
    version: str
    description: str
    endpoint_url: str
    capabilities: dict[str, Any]
    skills: tuple[dict[str, Any], ...]
    raw: dict[str, Any]


@dataclass(frozen=True)
class A2ATask:
    id: str
    context_id: str
    state: str
    timestamp: str
    message: str
    artifacts: tuple[dict[str, Any], ...]
    metadata: dict[str, Any]
    raw: dict[str, Any]

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_TASK_STATES

    @property
    def merge_authorized(self) -> bool:
        return self.metadata.get("merge_authorized") is True

    def progress_signature(self) -> tuple[str, str, int, str]:
        return (self.state, self.timestamp, len(self.artifacts), self.message)


def _extract_status_message(status: dict[str, Any]) -> str:
    msg = status.get("message")
    if not isinstance(msg, dict):
        return ""
    parts = msg.get("parts")
    if not isinstance(parts, list):
        return ""
    texts = [part["text"] for part in parts if isinstance(part, dict) and isinstance(part.get("text"), str)]
    return "\n".join(texts)


def parse_a2a_task(payload: Any) -> A2ATask:
    """Parse and validate a wire A2A 1.0 Task object."""
    if not isinstance(payload, dict):
        raise A2ATransportError("A2A Task response must be a JSON object")
    task_id = payload.get("id")
    context_id = payload.get("contextId", "")
    status = payload.get("status")
    if not isinstance(task_id, str) or not task_id:
        raise A2ATransportError("A2A Task is missing a valid id")
    if not isinstance(context_id, str):
        raise A2ATransportError("A2A Task contextId must be a string")
    if not isinstance(status, dict) or not isinstance(status.get("state"), str):
        raise A2ATransportError("A2A Task is missing status.state")
    artifacts_raw = payload.get("artifacts", [])
    if not isinstance(artifacts_raw, list) or any(not isinstance(a, dict) for a in artifacts_raw):
        raise A2ATransportError("A2A Task artifacts must be a list of objects")
    metadata_raw = payload.get("metadata", {})
    if not isinstance(metadata_raw, dict):
        raise A2ATransportError("A2A Task metadata must be a JSON object")
    timestamp = status.get("timestamp", "")
    return A2ATask(
        id=task_id,
        context_id=context_id,
        state=status["state"],
        timestamp=timestamp if isinstance(timestamp, str) else "",
        message=_extract_status_message(status),
        artifacts=tuple(artifacts_raw),
        metadata=dict(metadata_raw),
        raw=dict(payload),
    )


def _read_bounded_json(stream: Any) -> Any:
    raw = stream.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise A2ATransportError(f"A2A response exceeded {MAX_RESPONSE_BYTES} bytes")
    try:
        return strict_json_loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError) as error:
        raise A2ATransportError(f"Invalid A2A JSON response: {error}") from error


class A2AClient:
    """Outbound A2A 1.0 JSON-RPC client with strict origin, auth, and liveness checks."""

    def __init__(self, base_url: str, bearer_token: str, *, timeout: float = 30.0) -> None:
        self.timeout = require_positive_finite(timeout, name="HTTP request timeout")
        self.base_url = check_origin_url(base_url)
        self._bearer_token = validate_bearer_token(bearer_token)
        self._endpoint_url: str | None = None
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirectHandler(),
        )

    def _http_json(self, method: str, url: str, *, headers: dict[str, str], body: bytes | None = None) -> Any:
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                return _read_bounded_json(response)
        except A2ATransportError:
            raise
        except urllib.error.HTTPError as error:
            detail = ""
            try:
                detail = error.read(512).decode("utf-8", errors="replace")
            except OSError:
                detail = ""
            finally:
                error.close()
            raise A2ATransportError(f"A2A HTTP {error.code} from {url}: {detail}") from error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise A2ATransportError(f"A2A transport error talking to {url}: {error}") from error

    def discover_agent_card(self) -> AgentCardSummary:
        """Fetch and validate /.well-known/agent-card.json without transmitting credentials."""
        url = f"{self.base_url}/.well-known/agent-card.json"
        card = self._http_json("GET", url, headers={"Accept": "application/json"})
        endpoint_url = validate_agent_card(card, self.base_url)
        self._endpoint_url = endpoint_url
        skills = card.get("skills", [])
        capabilities = card.get("capabilities", {})
        return AgentCardSummary(
            name=str(card.get("name", "")),
            version=str(card.get("version", "")),
            description=str(card.get("description", "")),
            endpoint_url=endpoint_url,
            capabilities=capabilities if isinstance(capabilities, dict) else {},
            skills=tuple(s for s in skills if isinstance(s, dict)) if isinstance(skills, list) else (),
            raw=dict(card),
        )

    def _ensure_endpoint(self) -> str:
        if self._endpoint_url is None:
            self.discover_agent_card()
        if self._endpoint_url is None:
            raise RuntimeError("A2A endpoint URL unavailable after agent card discovery")
        return self._endpoint_url

    def _rpc(self, method: str, params: dict[str, Any]) -> Any:
        endpoint_url = self._ensure_endpoint()
        request_id = f"rpc-{uuid.uuid4().hex[:12]}"
        payload = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params,
        }
        body = json.dumps(payload, allow_nan=False, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self._bearer_token}",
            "A2A-Version": A2A_PROTOCOL_VERSION,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        response = self._http_json("POST", endpoint_url, headers=headers, body=body)
        if not isinstance(response, dict) or response.get("jsonrpc") != "2.0":
            raise A2ATransportError("Peer did not return a JSON-RPC 2.0 object")
        if "error" in response and response["error"] is not None:
            err = response["error"]
            if not isinstance(err, dict) or type(err.get("code")) is not int:
                raise A2ATransportError("Malformed JSON-RPC error object from A2A peer")
            raise A2ARPCError(err["code"], str(err.get("message", "Unknown error")), err.get("data"))
        if response.get("id") != request_id:
            raise A2ATransportError("JSON-RPC response id mismatch")
        if "result" not in response:
            raise A2ATransportError("JSON-RPC response missing result field")
        return response["result"]

    def send_message(
        self,
        data: dict[str, Any],
        *,
        message_id: str | None = None,
        context_id: str | None = None,
        task_id: str | None = None,
        return_immediately: bool = True,
    ) -> A2ATask:
        """Submit an A2A 1.0 SendMessage JSON-RPC request with a JSON data part."""
        if not isinstance(data, dict):
            raise ValueError("SendMessage data payload must be a JSON object")
        message: dict[str, Any] = {
            "messageId": message_id or str(uuid.uuid4()),
            "role": "ROLE_USER",
            "parts": [{"mediaType": "application/json", "data": data}],
        }
        if context_id is not None:
            message["contextId"] = context_id
        if task_id is not None:
            message["taskId"] = task_id
        params = {
            "message": message,
            "configuration": {
                "returnImmediately": bool(return_immediately),
                "acceptedOutputModes": ["application/json"],
            },
        }
        result = self._rpc("SendMessage", params)
        task_obj = result.get("task") if isinstance(result, dict) and "task" in result else result
        return parse_a2a_task(task_obj)

    def get_task(self, task_id: str) -> A2ATask:
        """Query the latest state and artifacts for an A2A task."""
        if not isinstance(task_id, str) or not task_id:
            raise ValueError("task_id must be a non-empty string")
        return parse_a2a_task(self._rpc("GetTask", {"id": task_id}))

    def list_tasks(
        self,
        *,
        page_size: int = 50,
        page_token: str = "",
        include_artifacts: bool = True,
    ) -> dict[str, Any]:
        """List tasks owned by the authenticated principal."""
        if type(page_size) is not int or not (1 <= page_size <= 100):
            raise ValueError("page_size must be an integer between 1 and 100")
        params: dict[str, Any] = {
            "pageSize": page_size,
            "includeArtifacts": bool(include_artifacts),
        }
        if page_token:
            params["pageToken"] = page_token
        result = self._rpc("ListTasks", params)
        if not isinstance(result, dict) or not isinstance(result.get("tasks"), list):
            raise A2ATransportError("ListTasks returned malformed payload")
        wire_page_size = result.get("pageSize", page_size)
        wire_total_size = result.get("totalSize", len(result["tasks"]))
        next_token = result.get("nextPageToken", "")
        if type(wire_page_size) is not int or type(wire_total_size) is not int or not isinstance(next_token, str):
            raise A2ATransportError("ListTasks returned invalid pagination metadata")
        return {
            "tasks": [parse_a2a_task(item) for item in result["tasks"]],
            "next_page_token": next_token,
            "page_size": wire_page_size,
            "total_size": wire_total_size,
        }

    def cancel_task(self, task_id: str) -> A2ATask:
        """Request STOP/cancellation of an active A2A task."""
        if not isinstance(task_id, str) or not task_id:
            raise ValueError("task_id must be a non-empty string")
        return parse_a2a_task(self._rpc("CancelTask", {"id": task_id}))

    def poll_until_terminal(
        self,
        task_id: str,
        *,
        inactivity_timeout: float = DEFAULT_INACTIVITY_TIMEOUT_SECONDS,
        poll_interval: float = 0.25,
    ) -> A2ATask:
        """Poll GetTask until terminal; only times out after sustained inactivity."""
        inactivity_timeout = require_positive_finite(inactivity_timeout, name="inactivity_timeout")
        poll_interval = require_positive_finite(poll_interval, name="poll_interval")
        task = self.get_task(task_id)
        last_sig = task.progress_signature()
        last_progress_at = time.monotonic()
        while not task.is_terminal:
            if time.monotonic() - last_progress_at >= inactivity_timeout:
                raise A2ATimeoutError(
                    f"A2A task {task_id} had no progress for {inactivity_timeout:.1f}s (last state {task.state})"
                )
            time.sleep(poll_interval)
            task = self.get_task(task_id)
            sig = task.progress_signature()
            if sig != last_sig:
                last_sig = sig
                last_progress_at = time.monotonic()
        return task
