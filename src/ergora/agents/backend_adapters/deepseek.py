"""DeepSeek Harness and headless CLI commands and results."""

import hashlib
import json
import os
import stat
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from ergora._paths import DATA_ROOT
from ergora.agents.backend_adapters.base import (
    AgentBackend,
    Invocation,
    ProgressKind,
    ProviderMetrics,
    TokenUsage,
    complete_sum,
    fields,
    parse_result_json,
    provider_events,
    restricted_policy,
    token,
    unique_model,
)
from ergora.agents.backend_adapters.headless import HeadlessCliBackend, check_headless_cwd, headless_turn, read_events
from ergora.agents.backend_adapters.quota import (
    has_diagnostic_payload,
    iter_json_lines,
    read_bounded_file,
    read_bounded_tail,
)
from ergora.data.drivers.deepseek import native_history_page
from ergora.definitions.bundles import parse_json
from ergora.evidence import agent_sources
from ergora.runtime.process import processes
from ergora.storage.urls import parse_http_url


class _NotificationReader:
    """Sample complete new SDK notifications once, without draining stale backlog on later polls."""

    def __init__(self, protocol: Path):
        self.path = protocol / "native-events.jsonl"
        self.identity: tuple[int, int] | None = None
        self.size = 0
        self.consumed = 0
        self.session_id: str | None = None
        self.disabled = False

    def _new_lines(self) -> list[bytes]:
        with os.fdopen(os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            st = os.fstat(stream.fileno())
            identity = (st.st_dev, st.st_ino)
            if not stat.S_ISREG(st.st_mode) or self.identity not in (None, identity) or st.st_size < self.size:
                raise ValueError("SDK notification stream changed identity or shrank")
            self.identity = identity
            if self.size == st.st_size:
                return []
            self.size = st.st_size
            start = max(self.consumed, self.size - 65_536)
            stream.seek(start)
            raw = stream.read(self.size - start)
            complete = raw.rfind(b"\n") + 1
            lines = raw[:complete].split(b"\n")[:-1]
            if start != self.consumed:
                lines = lines[1:]  # The bounded tail may start midway through a record.
            self.consumed = start + complete if complete else self.consumed
            # Coalesce a burst in this poll, without replaying old activity on later polls.
            return lines[-16:]

    def _kind(self, line: bytes) -> ProgressKind | None:
        event = fields(parse_json(line.decode(), "SDK notification", bounded=True, finite=True))
        payload = fields(event.get("payload", event.get("params")))
        session = payload.get("sessionId")
        if session is not None:
            if self.session_id is None:
                raw = agent_sources.artifact(self.path.parent, "native-identity.json", 16_384)
                self.session_id = fields(parse_json(raw.decode(), "SDK identity")).get("session_id")
            if session != self.session_id:
                return None
        method = event.get("method")
        if method == "session.heartbeat":
            return "provider_heartbeat"
        return "provider_progress" if method in ("session.status", "session.event", "session.update") else None

    def __call__(self) -> ProgressKind | None:
        if self.disabled:
            return None
        try:
            lines = self._new_lines()
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            self.disabled = True
            return None
        for line in reversed(lines):
            try:
                kind = self._kind(line)
            except (OSError, ValueError, RecursionError):
                continue
            if kind is not None:
                return kind
        return None


def _sdk_metrics(usages: list[dict], model: str | None = None) -> ProviderMetrics:
    # The SDK fills absent provider usage with zeros. A missing attempt makes the total unknown.
    keys = ("inputTokens", "cacheReadTokens", "cacheWriteTokens", "outputTokens", "totalTokens")
    if not usages or any(not any(token(usage.get(key)) for key in keys) for usage in usages):
        return ProviderMetrics(model)

    def summed(key: str) -> int | None:
        return complete_sum(token(usage.get(key)) for usage in usages)

    return ProviderMetrics(model, TokenUsage(summed("inputTokens"), summed("cacheReadTokens"),
                                             summed("outputTokens"), False), summed("totalTokens"),
                           cache_write_tokens=summed("cacheWriteTokens"))


def _attempt_usage(data: dict) -> dict:
    if data.get("usage") is not None:
        return fields(data["usage"])
    for record in reversed(data.get("stream") or []):
        if fields(record).get("type") == "chunk":
            chunk = fields(record.get("chunk"))
            if chunk.get("type") == "usage":
                return fields(chunk.get("usage"))
    return {}


def _turn_status(event: dict, active: int | None, seen: set[int], last_reason: object) -> tuple[int | None, object]:
    phase, turn = event.get("phase"), event.get("turn")
    if phase == "turn_start":
        if active is not None or type(turn) is not int or turn in seen:
            raise ValueError("DeepSeek CLI reported an unexpected turn start")
        seen.add(turn)
        return turn, last_reason
    if phase == "turn_end":
        if active is None or type(turn) is not int or turn != active:
            raise ValueError("DeepSeek CLI reported an unexpected turn end")
        return None, event.get("reason")
    if phase in ("step_start", "step_end") and (type(turn) is not int or turn != active):
        raise ValueError("DeepSeek CLI step belongs to an unknown turn")
    return active, last_reason


def _step_samples(events: Iterator[dict], samples: list[dict]) -> Iterator[dict]:
    active, ended = set(), set()
    for event in events:
        if event.get("type") == "status" and event.get("phase") in ("step_start", "step_end"):
            key = (event.get("turn"), event.get("step"))
            if not all(type(value) is int for value in key) or key in ended:
                raise ValueError("Invalid DeepSeek CLI step identity")
            if event["phase"] == "step_start" and key not in active:
                active.add(key)
            elif event["phase"] == "step_end" and key in active:
                samples.append(fields(event.get("usage")))
                active.remove(key)
                ended.add(key)
            else:
                raise ValueError("Unmatched DeepSeek CLI step")
        yield event
    if active:
        raise ValueError("Incomplete DeepSeek CLI step")


def _assistant_usage(events: list, digest: str) -> dict:
    assistant_events = [(index, event) for index, event in enumerate(events)
                        if isinstance(event, dict) and event.get("type") == "assistant/message"]
    if len(assistant_events) != 1 or not isinstance(assistant_events[0][1].get("data"), dict):
        raise ValueError("DeepSeek Harness usage requires one completed native assistant message")
    index, event = assistant_events[0]
    source = {"source_sha256": digest, "event_index": index}
    usage = event["data"].get("usage")
    if usage is None:
        return {"available": False, "state": "unreported", **source}
    required = ("inputTokens", "outputTokens", "totalTokens")
    optional = ("cacheReadTokens", "cacheWriteTokens")
    if not isinstance(usage, dict) or not set(required) <= usage.keys():
        raise ValueError("DeepSeek Harness native usage lacks required token counters")
    tokens = {field: usage[field] for field in (*required, *optional) if field in usage}
    if any(type(value) is not int or value < 0 for value in tokens.values()):
        raise ValueError("DeepSeek Harness native usage has invalid token counters")
    if not any(tokens.values()):
        # This SDK emits the same all-zero counters when the provider omitted usage.
        return {"available": False, "state": "zero_or_unreported", **source}
    return {"available": True, "state": "observed", **source, "sdk_tokens": tokens}


class DeepSeekHarnessBackend(AgentBackend):
    """Optional SDK environment, admitted only for fixed-resource read-only calls."""

    invocation_modes = ("text-only", "task-mcp")
    guidance = ("Install the pinned DeepSeek SDK/runtime in a separate Python environment and select its interpreter.",
                "Configure the OpenAI-compatible base_url, model and api_key_env; native/workspace calls are unsupported.")

    telemetry_artifact = "native-result.json"
    telemetry_in_protocol = True

    @staticmethod
    def provider_metrics(raw: bytes) -> ProviderMetrics:
        native = fields(parse_json(raw.decode(), "DeepSeek Harness native result", bounded=True, finite=True))
        if native.get("finish_reason") != "completed":
            return ProviderMetrics()
        if not isinstance(native.get("events"), list):
            raise ValueError("DeepSeek Harness native result requires an event list")
        usages, models = [], []
        for event in native["events"]:
            if fields(event).get("type") in ("assistant/message", "assistant/attempt"):
                data = fields(event.get("data"))
                usages.append(_attempt_usage(data))
                source = fields(fields(data.get("message")).get("source"))
                if source.get("kind") == "model":
                    models.append(source.get("model"))
        return _sdk_metrics(usages, unique_model(models))

    def progress_reader(self, protocol: Path) -> Callable[[], ProgressKind | None]:
        return _NotificationReader(protocol)

    def executable(self) -> str:
        return self.binding["python"]

    def validate_binding(self, role: str, *, formal: bool = False) -> None:
        # Schema errors may quote the rejected value.
        if "base_url" in self.binding:
            try:
                parse_http_url(self.binding["base_url"])
            except ValueError as error:
                raise ValueError(f"{role} binding at /base_url: {error}") from None
        super().validate_binding(role, formal=formal)

    def check_invocation(self) -> None:
        if sys.platform != "linux":
            raise ValueError("This DeepSeek Harness adapter currently requires Linux; use WSL2")

    def probe_commands(self, cwd: Path) -> list[tuple[str, list[str]]]:
        return [("version", [processes.resolve_program(self.executable(), cwd), "-I", "-B",
                             str(DATA_ROOT / "drivers/deepseek.py"), "--check"])]

    def available(self, cwd: Path) -> bool:
        if sys.platform != "linux":
            return False
        try:
            result = subprocess.run(self.probe_commands(cwd)[0][1], cwd=cwd, capture_output=True, timeout=5)
        except (OSError, ValueError, subprocess.SubprocessError):
            return False
        return result.returncode == 0

    def composition_policy(self, mode: str) -> dict:
        policy = restricted_policy(mode, [], "Only the named API environment credential; not checked",
            {"status": "unsupported", "requested": None, "effective": None,
             "scope": "Fixed model tools; no OS sandbox is requested"})
        policy.update(ambient_configuration="fresh explicit SDK home and fixed sdk-minimal invocation patch",
            model_tools="only the frozen task MCP tools" if mode == "task-mcp" else "no model tools",
            native_errors="Any native tool error rejects this call; no implicit retry or session resume")
        return policy

    def command(self, request: Invocation) -> tuple[list[str], str]:
        document = {"binding": self.binding, "prompt": request.user_message, "cwd": str(request.cwd),
                    "schema": request.schema, "mode": request.mode, "task_mcp": request.task_mcp}
        if request.task_mcp is not None:
            document["task_tools"] = request.task_tools
        path = request.protocol / "request.json"
        path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8", newline="\n")
        return [self.executable(), "-I", "-B", str(DATA_ROOT / "drivers/deepseek.py"), str(path)], ""

    def read_result(self, output: Path, request: Invocation) -> dict:
        native = json.loads((request.protocol / "native-result.json").read_text(encoding="utf-8"))
        if native["finish_reason"] != "completed":
            raise ValueError("DeepSeek Harness input did not complete")
        if any(event.get("type") == "tool/result" and event["data"]["message"].get("isError")
               for event in native["events"]):
            raise ValueError("DeepSeek Harness reported a tool error; see native-events.jsonl")
        return parse_result_json(native["final_response"])

    def native_usage(self, protocol: Path, mode: str, *, expected_sha256: str | None = None) -> dict | None:
        if mode != "text-only" or self.binding.get("api", "openai-completions") != "openai-completions":
            return None
        raw = agent_sources.artifact(protocol, "native-result.json", 8_388_608)
        digest = hashlib.sha256(raw).hexdigest()
        if expected_sha256 is not None and digest != expected_sha256:
            raise agent_sources.ArtifactIdentityError("DeepSeek Harness native result differs from its recorded SHA256")
        try:
            native = parse_json(raw.decode("utf-8"), "DeepSeek Harness native result", finite=True, bounded=True)
        except (ValueError, RecursionError):
            return {"available": False, "state": "invalid", "source_sha256": digest,
                    "error": "Malformed DeepSeek Harness native result JSON"}
        if (not isinstance(native, dict) or not isinstance(native.get("finish_reason"), str)
                or not isinstance(native.get("events"), list)):
            raise ValueError("Invalid DeepSeek Harness native result for usage observation")
        if native["finish_reason"] != "completed":
            return {"available": False, "state": "incomplete", "source_sha256": digest}
        return _assistant_usage(native["events"], digest)

    def archived_history(self, protocol: Path, *, cwd: Path, offset: int,
                         limit: int, revision: str | None) -> dict:
        return native_history_page(protocol, cwd=cwd, offset=offset, limit=limit, revision=revision)

    def _bounded_native_result(self, protocol: Path) -> dict[str, Any] | None:
        raw = read_bounded_file(protocol / "native-result.json")
        if not raw:
            return None
        try:
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
        except (ValueError, RecursionError):
            return None
        return parsed if isinstance(parsed, dict) else None

    _ERROR_EVENT_TYPES = frozenset({
        "api/error",
        "error",
        "llm/error",
        "model/error",
        "provider/error",
        "run/error",
        "session/error",
        "turn/error",
    })

    _TOP_LEVEL_RESULT_KEYS = (
        "finish_reason",
        "error",
        "reason",
        "message",
        "detail",
        "details",
        "errors",
        "cause",
        "description",
        "type",
        "status",
        "status_code",
        "http_status",
        "statusCode",
        "code",
        "error_code",
        "grpc_status",
        "errorType",
        "subtype",
    )

    def provider_terminal_error_records(self, output: Path, request: Invocation) -> list[dict[str, Any]]:
        del output
        native = self._bounded_native_result(request.protocol)
        if native is None or native.get("finish_reason") == "completed":
            return []
        records: list[dict[str, Any]] = []
        top_level = {key: native[key] for key in self._TOP_LEVEL_RESULT_KEYS if key in native}
        if has_diagnostic_payload(top_level):
            records.append(top_level)
        events = native.get("events")
        if isinstance(events, list):
            error_events = [
                event
                for event in events
                if isinstance(event, dict) and event.get("type") in self._ERROR_EVENT_TYPES
            ]
            if error_events:
                records.append(error_events[-1])
        return records

    def provider_completed_turn(self, output: Path, request: Invocation) -> bool:
        del output
        native = self._bounded_native_result(request.protocol)
        return native is not None and native.get("finish_reason") == "completed"


class DeepSeekCliBackend(HeadlessCliBackend):
    default_executable = "dsh"
    guidance = ("Configure the default model and headless credentials in DeepSeek Harness.",
                "The headless profile runs with workspace-write and uses the native approval policy.")

    telemetry_artifact = "stdout.txt"
    progress_events = ("session", "status", "text", "thinking", "tool_call", "tool_result", "final")

    @staticmethod
    def provider_metrics(raw: bytes) -> ProviderMetrics:
        samples: list[dict] = []
        opening, terminal = headless_turn(DeepSeekCliBackend._stream(_step_samples(provider_events(raw), samples)),
                                          "type", "session", "final")
        if not opening.get("sessionId") or terminal.get("sessionId") != opening["sessionId"]:
            raise ValueError("DeepSeek CLI telemetry belongs to an unknown session")
        return _sdk_metrics(samples)

    def command(self, request: Invocation) -> tuple[list[str], str]:
        prompt = request.user_message
        if request.schema is not None:
            prompt += ("\n\nReturn only the final JSON object, without Markdown, matching this JSON Schema:\n"
                       + json.dumps(request.schema, ensure_ascii=False))
        # User profile layers can replace the runner's entire config row. Restore the original
        # startup links in the final CLI overlay, keeping the other deployment rows selected.
        overlay = request.protocol.resolve() / "dsh-headless.patch.yml"
        overlay.write_text(
            "- id: headless-runner\n"
            "  inject: [headlessStartup]\n"
            "  config:\n"
            "    task: !!js ctx.headlessStartup.task\n"
            "    sessionId: !!js ctx.headlessStartup.sessionId\n"
            "    json: !!js ctx.headlessStartup.json\n",
            encoding="utf-8", newline="\n",
        )
        return [self.executable(), "--profile", "headless", "--patch", str(overlay),
                "--permission-mode", "workspace-write", "--json", "-"], prompt

    @staticmethod
    def _stream(events: Iterator[object]) -> Iterator[dict]:
        session_opened = False
        observed_turns: set[int] = set()
        active_turn = None
        last_reason = None
        finished = False
        for event in events:
            if not isinstance(event, dict):
                raise ValueError("Headless output contains an invalid event")
            kind = event.get("type")
            if kind == "error":
                raise ValueError("DeepSeek CLI reported a fatal error; see native stdout and stderr")
            if finished:
                raise ValueError("DeepSeek CLI reported data after the final event")
            if kind == "session":
                session_opened = True
            elif kind == "status":
                if not session_opened:
                    raise ValueError("DeepSeek CLI reported status before opening the native session")
                active_turn, last_reason = _turn_status(event, active_turn, observed_turns, last_reason)
            elif kind == "final":
                if active_turn is not None or not isinstance(last_reason, dict) or event.get("reason") != last_reason:
                    raise ValueError("DeepSeek CLI final reason disagrees with the last completed native turn")
                finished = True
            yield event

    @staticmethod
    def _answer(output: Path, request: Invocation) -> str:
        opening, terminal = headless_turn(DeepSeekCliBackend._stream(read_events(output)), "type", "session", "final")
        check_headless_cwd(opening.get("cwd"), request.cwd)
        identity = opening.get("sessionId")
        if not isinstance(identity, str) or not identity or terminal.get("sessionId") != identity:
            raise ValueError("DeepSeek CLI result belongs to an unknown session")
        reason = terminal.get("reason")
        if not isinstance(reason, dict) or reason.get("kind") != "completed":
            raise ValueError("DeepSeek CLI did not report a completed turn; see native stdout and stderr")
        answer = terminal.get("text")
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError("DeepSeek CLI final response is empty")
        return answer

    def read_result(self, output: Path, request: Invocation) -> dict:
        return parse_result_json(self._answer(output, request), "DeepSeek CLI final response")

    def validate_native_completion(self, output: Path, request: Invocation) -> None:
        self._answer(output, request)

    def provider_terminal_error_records(self, output: Path, request: Invocation) -> list[dict[str, Any]]:
        del request
        raw = read_bounded_tail(output / "stdout.txt")
        if not raw:
            return []
        errors = [
            event["reason"]
            for event in iter_json_lines(raw)
            if event.get("type") == "final"
            and isinstance(event.get("reason"), dict)
            and event["reason"].get("kind") != "completed"
        ]
        return [errors[-1]] if errors and has_diagnostic_payload(errors[-1]) else []

    def provider_error_records(self, output: Path, request: Invocation) -> list[dict[str, Any]]:
        del request
        raw = read_bounded_tail(output / "stdout.txt")
        if not raw:
            return []
        return [event for event in iter_json_lines(raw) if event.get("type") == "error"]

    def provider_completed_turn(self, output: Path, request: Invocation) -> bool:
        del request
        raw = read_bounded_tail(output / "stdout.txt")
        if not raw:
            return False
        finals = [event for event in iter_json_lines(raw) if event.get("type") == "final"]
        if not finals:
            return False
        reason = finals[-1].get("reason")
        return isinstance(reason, dict) and reason.get("kind") == "completed"
