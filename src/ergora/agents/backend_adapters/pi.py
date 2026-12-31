"""Native pi JSONL invocations with scoped, direct Task MCP tools."""

import json
import os
import re
import stat
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import suppress
from pathlib import Path

from ergora.agents.backend_adapters import headless
from ergora.agents.backend_adapters.base import (
    AgentBackend,
    Invocation,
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
from ergora.agents.backend_adapters.quota import iter_json_lines, read_bounded_file, read_bounded_tail
from ergora.evidence.mcp_cleanup import SEARCH_AUTH_ENV
from ergora.identity import canonical_sha256
from ergora.runtime.process import processes
from ergora.storage.assets import parse_json, read_regular_bytes, write_atomic_bytes

TASK_PREFIX = "mcp__ergora_task__"
_READ_ONLY = ("read", "grep", "find", "ls")
_JSON_STRING = r'"(?:\\.|[^"\\])*"'


def _allowed_tools(request: Invocation) -> tuple[str, ...] | None:
    if request.mode == "task-mcp":
        return tuple(TASK_PREFIX + name for name in request.task_tools)
    if request.mode == "text-only":
        return ()
    return None if request.role == "implementer" else _READ_ONLY


def _copy_profile(directory: Path, env: dict | None) -> None:
    # An explicit child environment must not silently inherit the launcher's login.
    environment = os.environ if env is None else env
    source = Path(environment.get("PI_CODING_AGENT_DIR") or "~/.pi/agent")
    if source.parts[:1] == ("~",):
        home = environment.get("USERPROFILE" if os.name == "nt" else "HOME")
        if not home and env is not None:
            return
        source = Path(home or Path.home()).joinpath(*source.parts[1:])
    for name in ("auth.json", "models.json"):
        try:
            data = read_regular_bytes(source / name, max_bytes=1_048_576)
            # V8's parse errors can quote credential bytes on stderr. Match pi's models.json
            # syntax (line comments and trailing commas), preserving the original staged bytes.
            text = data.decode("utf-8-sig")
            if name == "models.json":
                text = re.sub(_JSON_STRING + r"|//[^\n]*", lambda m: m[0] if m[0].startswith('"') else "", text)
                text = re.sub(_JSON_STRING + r"|,(?=\s*[\]}])", lambda m: m[0] if m[0] != "," else "", text)
            if not isinstance(parse_json(text, name, finite=True), dict):
                raise ValueError
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError):
            raise ValueError(f"Cannot stage pi {name} from a valid configuration file") from None
        write_atomic_bytes(directory / name, data, mode=0o600, exclusive=True)


def _write_mcp_config(directory: Path, request: Invocation) -> None:
    if not request.task_mcp or not request.task_tools:
        raise ValueError("pi requires a frozen Task MCP server and tool grant")
    server = {**request.task_mcp, "exposure": "hidden", "toolExposure": dict.fromkeys(request.task_tools, "direct")}
    if "web_search" in request.task_tools:
        server["env"] = {SEARCH_AUTH_ENV: "${" + SEARCH_AUTH_ENV + "}"}
    config = {"mcpServers": {"ergora_task": server}}
    write_atomic_bytes(directory / "mcp.json", json.dumps(config).encode(), exclusive=True)


def _assistant(event: dict) -> dict | None:
    # Only message_end is authoritative. turn_end and agent_end repeat the same usage and content.
    message = event.get("message")
    if event.get("type") == "message_end" and isinstance(message, dict) and message.get("role") == "assistant":
        return message
    return None


def _objects(items: object) -> Iterator[dict]:
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ValueError("Invalid pi message or content array")
    yield from items


def _messages(event: dict, update: dict) -> Iterator[dict]:
    for key in ("messages", "toolResults"):
        yield from _objects(event.get(key, []))
    if isinstance(event.get("message"), dict):
        yield event["message"]
    if update.get("type") in ("done", "error"):
        yield fields(update.get("message") or update.get("error"))


def _check_mcp_result(name: str, result: dict, failed: object) -> None:
    details = fields(result.get("details"))
    # pi preserves server and tool on a recoverable MCP CallToolResult. A transport failure
    # has no server response, even when the model goes on to produce a plausible answer.
    if (type(failed) is not bool or details.get("server") != "ergora_task"
            or details.get("tool") != name.removeprefix(TASK_PREFIX) or "fullOutputPath" in details):
        raise ValueError("pi Task MCP transport failed or truncated a result")


def _audit_tools(events: Iterable[dict], allowed: tuple[str, ...]) -> None:
    required = {name for name in allowed if name.startswith(TASK_PREFIX)}
    active: set[str] = set()
    declared: dict[str, str] = {}
    running: dict[str, str] = {}
    finished: dict[str, tuple[str, bool]] = {}

    def check(name: object) -> str:
        if not isinstance(name, str) or name not in allowed:
            raise ValueError("pi reported a tool outside the invocation grant")
        return name

    def identifier(value: object) -> str:
        if not isinstance(value, str) or not value:
            raise ValueError("Invalid pi tool execution identity")
        return value

    for event in events:
        kind = event.get("type")
        if kind in ("tool_execution_start", "tool_execution_update", "tool_execution_end"):
            name = check(event.get("toolName"))
            call = identifier(event.get("toolCallId"))
            if event.get("parentToolCallId") is not None:
                raise ValueError("Unexpected nested pi tool execution")
            if kind == "tool_execution_start":
                if declared.pop(call, None) != name:
                    raise ValueError("Undeclared pi tool execution")
                running[call] = name
            elif running.get(call) != name:
                raise ValueError("Unmatched pi tool execution")
            if kind == "tool_execution_end":
                del running[call]
                if type(event.get("isError")) is not bool:
                    raise ValueError("Invalid pi tool execution status")
                finished[call] = (name, event["isError"])
                if name.startswith(TASK_PREFIX):
                    _check_mcp_result(name, fields(event.get("result")), event.get("isError"))
        update = fields(event.get("assistantMessageEvent"))
        if update.get("type") == "toolcall_start" and (not allowed or update.get("toolName")):
            # Some providers send the name after starting an empty tool-call block.
            check(update.get("toolName"))
        elif update.get("type") == "toolcall_end":
            check(fields(update.get("toolCall")).get("name"))
        elif update.get("type") == "toolcall_delta" and not allowed:
            raise ValueError("pi reported a tool outside the invocation grant")
        for message in _messages(event, update):
            role = message.get("role")
            if role == "assistant":
                calls = [b for b in _objects(message.get("content")) if b.get("type") == "toolCall"]
                if message.get("stopReason") == "toolUse" and not calls:
                    raise ValueError("Missing pi tool call in assistant response")
                for block in calls:
                    name = check(block.get("name"))
                    if kind == "message_end":
                        call = identifier(block.get("id"))
                        if call in declared or call in running or call in finished:
                            raise ValueError("Duplicate pi tool execution")
                        declared[call] = name
                # A failed stdio connection can leave pi running with no tools, no
                # diagnostic and exit code zero. Require the grant on every model turn.
                if kind == "message_end" and not required.issubset(active):
                    raise ValueError("pi Task MCP transport did not expose the complete tool grant")
            elif role == "toolResult":
                name = check(message.get("toolName"))
                if message.get("nestedCalls"):
                    raise ValueError("Unexpected nested pi tool execution")
                if kind == "message_end" and finished.pop(identifier(message.get("toolCallId")), None) != (
                        name, message.get("isError")):
                    raise ValueError("Unmatched pi tool execution result")
                if name.startswith(TASK_PREFIX):
                    _check_mcp_result(name, message, message.get("isError"))
            elif role == "system":
                added = {check(t.get("name")) for t in _objects(message.get("toolsAdded", []))}
                if kind == "message_end":
                    active.difference_update(check(t.get("name")) for t in _objects(message.get("toolsRemoved", [])))
                    active.update(added)
            elif role == "bashExecution":
                raise ValueError("pi reported a command outside the invocation grant")
    if declared or running or finished:
        raise ValueError("Incomplete pi tool execution")


def outcome(events: Iterable[tuple[int, dict]]) -> tuple[dict | None, tuple[int, dict] | None, list[dict]]:
    """Keep the source position of the terminal failure, excluding recovered retries."""
    final = None
    failure = None
    truncated = False
    terminal = None
    warnings = []
    settled = False
    for position, event in events:
        kind = event.get("type")
        if kind in ("agent_start", "turn_start"):
            final = None
        elif message := _assistant(event):
            reason = message.get("stopReason")
            final = message if reason == "stop" else None
            if reason in ("error", "length"):
                failure = position, {"message": message.get("errorMessage") or reason}
                truncated = reason == "length"
            elif reason in ("stop", "toolUse"):
                truncated = False
            else:
                terminal = position, {"message": reason or "unknown stop reason"}
        elif kind == "auto_retry_start":
            final = None
            truncated = False
            warnings.append({"message": event.get("errorMessage")})
        elif kind == "auto_retry_end":
            if event.get("success") is True:
                if not truncated:
                    failure = None
            else:
                failure = position, {"message": event.get("finalError")}
        elif kind == "compaction_end" and event.get("willRetry") is True:
            # An overflow retry does not emit auto_retry_end. Require a fresh stop.
            final = None
            if (event.get("reason") == "overflow" and event.get("aborted") is False
                    and isinstance(event.get("result"), dict) and not event.get("errorMessage")):
                failure = None
                truncated = False
            else:
                terminal = position, {"message": "compaction failed"}
        elif kind in ("error", "extension_error"):
            terminal = position, {"error": event.get("error") or event.get("message")}
        elif kind == "agent_end" and event.get("willRetry"):
            final = None
        elif kind == "agent_settled":
            settled = event.get("aborted") is False
            if not settled and not failure:
                failure = position, {"message": "aborted"}
    error = terminal or failure
    return final if settled and not error else None, error, warnings


def _ensure_pi_readonly_cwd(fallback_root: Path) -> Path:
    base = Path(tempfile.gettempdir()).resolve()
    uid = os.getuid() if hasattr(os, "getuid") else 0
    ro_cwd = base / f"ergora-pi-ro-cwd-{uid}"
    try:
        created = False
        try:
            os.mkdir(ro_cwd, 0o500)
            created = True
        except FileExistsError:
            pass
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(ro_cwd, flags)
        try:
            st = os.fstat(fd)
            if stat.S_ISDIR(st.st_mode) and (not hasattr(os, "getuid") or st.st_uid == uid):
                if created and os.name == "posix" and stat.S_IMODE(st.st_mode) != 0o500:
                    os.fchmod(fd, 0o500)
                    st = os.fstat(fd)
                if (os.name != "posix" or stat.S_IMODE(st.st_mode) == 0o500) and not os.listdir(fd):
                    return ro_cwd
        finally:
            os.close(fd)
    except OSError:
        pass
    private_cwd = fallback_root / "cwd"
    private_cwd.mkdir(mode=0o500)
    return private_cwd


class PiBackend(AgentBackend):
    invocation_modes = ("native", "text-only", "task-mcp")
    guidance = ("Use /login in pi or configure the selected provider's environment credentials.",)
    telemetry_artifact = "stdout.txt"
    telemetry_byte_limit = 64_000_000
    progress_events = ("agent_start", "turn_start", "message_start", "message_update", "message_end",
                       "tool_execution_start", "tool_execution_update", "tool_execution_end",
                       "auto_retry_start", "auto_retry_end", "compaction_start", "compaction_end",
                       "turn_end", "agent_end", "agent_settled")

    def __init__(self, binding: dict, options: dict):
        super().__init__(binding, options)
        self._directories: dict[Path, tempfile.TemporaryDirectory[str]] = {}
        self._ro_cwds: dict[Path, Path] = {}

    def executable(self) -> str:
        return "pi"

    def probe_commands(self, cwd: Path) -> list[tuple[str, list[str]]]:
        return [("version", [processes.resolve_program(self.executable(), cwd), "--version"])]

    def composition_policy(self, mode: str) -> dict:
        if mode not in ("text-only", "task-mcp"):
            return super().composition_policy(mode)
        policy = restricted_policy(mode, [], "Private per-call pi authentication and model configuration, or provider environment",
            {"status": "unsupported", "requested": None, "effective": None,
             "scope": "Native tools disabled by pi. No OS sandbox requested."})
        policy.update(model_tools="only the frozen Task MCP tools" if mode == "task-mcp" else "no model tools",
                      ambient_configuration="Private agent directory. Project context, skills, templates and user extensions disabled.")
        return policy

    def max_task_mcp_response_bytes(self) -> int:
        # pi-mcp cuts the middle out of direct tool results above this UTF-8 limit.
        return 20 * 1024

    def invocation_cwd(self, request: Invocation) -> Path:
        if request.mode != "native" and (ro_cwd := self._ro_cwds.get(request.protocol)):
            return ro_cwd
        return request.cwd

    def _prepare(self, request: Invocation) -> list[str]:
        system = "Follow the instructions and resource limits in the supplied task."
        if request.schema is not None:
            system += ("\nReturn only one JSON object matching this JSON Schema, without Markdown or code fences.\n"
                       + json.dumps(request.schema, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        # pi includes its cwd and, by default, its installation path in the model prompt
        # and JSONL. Keep the restricted cwd, profile and system prompt outside run storage.
        directory = tempfile.TemporaryDirectory(prefix="ergora-pi-")
        self._directories[request.protocol] = directory
        root = Path(directory.name)
        profile = root / "agent"
        try:
            scratch = root.resolve()
            if scratch.is_relative_to(request.protocol.parent.resolve()) or scratch.is_relative_to(request.cwd.resolve()):
                raise ValueError("pi scratch directory must be outside run storage and the workspace")
            write_atomic_bytes(root / "system.txt", system.encode(), exclusive=True)
            profile.mkdir(mode=0o700)
            _copy_profile(profile, self.options.get("env"))
            if request.mode != "native":
                self._ro_cwds[request.protocol] = _ensure_pi_readonly_cwd(root)
            if request.mode == "task-mcp":
                _write_mcp_config(profile, request)
        except BaseException as error:
            try:
                self.cleanup_invocation(request)
            except OSError:
                error.add_note("pi scratch cleanup is unconfirmed")
            raise
        return ["--system-prompt", str(root / "system.txt"), "--agent-dir", str(profile)]

    def command(self, request: Invocation) -> tuple[list[str], str]:
        self.check_mode(request.mode)
        provider, model = self.binding["model"].split("/", 1)
        # Even in a workspace, auto-discovered context and skills expose absolute
        # profile paths in pi's system message. Native tools still use the real cwd.
        argv = [self.executable(), "--print", "--mode", "json", "--no-session", "--no-extensions",
                "--no-approve", "--no-context-files", "--no-skills", "--no-prompt-templates", "--no-themes", "--offline"]
        tools = _allowed_tools(request)
        if tools is not None:
            if request.mode == "task-mcp":
                # --no-extensions disables built-ins too. Load just the stdio client.
                argv += ["-e", "builtin:mcp", "--no-builtin-tools"]
            elif request.mode == "native":
                argv += ["--no-mcp"]
            argv += ["--tools", ",".join(tools)] if tools else ["--no-tools"]
        argv += self._prepare(request)
        argv += ["--provider", provider, "--model", model]
        if "effort" in self.binding:
            argv += ["--thinking", self.binding["effort"]]
        return argv, request.user_message

    def cleanup_invocation(self, request: Invocation) -> None:
        self._ro_cwds.pop(request.protocol, None)
        if directory := self._directories.get(request.protocol):
            try:
                directory.cleanup()
            except OSError:
                # Minimize credential lifetime even if a different scratch file is held open.
                for name in ("auth.json", "models.json"):
                    with suppress(OSError):
                        (Path(directory.name) / "agent" / name).unlink(missing_ok=True)
                directory.cleanup()
            del self._directories[request.protocol]

    @staticmethod
    def provider_metrics(raw: bytes) -> ProviderMetrics:
        models, samples = [], []
        for event in provider_events(raw):
            if message := _assistant(event):
                models.append(message.get("responseModel") or message.get("model"))
                samples.append(fields(message.get("usage")))
            elif event.get("type") == "message_end":
                message = fields(event.get("message"))
                if message.get("role") == "toolResult" and "usage" in message:
                    samples.append(fields(message["usage"]))
            elif event.get("type") == "compaction_end" and isinstance(event.get("result"), dict):
                # Summarization is a separate model call. tokensBefore is a context estimate.
                samples.append(fields(event["result"].get("usage")))
        model = unique_model(models)
        # pi also emits all-zero usage when the provider didn't report any.
        counters = ("input", "cacheRead", "cacheWrite", "output", "totalTokens")
        if not samples or any(not any(token(sample.get(k)) for k in counters) for sample in samples):
            return ProviderMetrics(model)

        def summed(key: str) -> int | None:
            return complete_sum(token(sample.get(key)) for sample in samples)

        cache_read = summed("cacheRead")
        cache_write = summed("cacheWrite")
        cache_incomplete = (
            (cache_read is None and any(sample.get("cacheRead") is not None for sample in samples))
            or (cache_write is None and any(sample.get("cacheWrite") is not None for sample in samples))
        )
        usage = TokenUsage(summed("input"), cache_read, summed("output"), False)
        return ProviderMetrics(model, usage, summed("totalTokens"), cache_write_tokens=cache_write,
                               reasoning_tokens=summed("reasoning"), cache_tokens_incomplete=cache_incomplete)

    @classmethod
    def _transcript(cls, output: Path, *, interrupted: bool = False, expected_sha256: str | None = None) -> list[dict]:
        events = headless.transcript_events(output, cls.telemetry_byte_limit, interrupted=interrupted,
                                           expected_sha256=expected_sha256)
        if not events and interrupted:
            return []
        opening, terminal = headless.headless_turn(events, "type", "session", "agent_settled", interrupted=interrupted)
        if opening is not events[0] or not opening.get("id") or (terminal and terminal is not events[-1]):
            raise ValueError("Invalid pi session boundaries")
        return events

    def _answer(self, output: Path, request: Invocation) -> str:
        events = self._transcript(output)
        headless.check_headless_cwd(events[0].get("cwd"), self.invocation_cwd(request))
        allowed = _allowed_tools(request)
        if allowed is not None:
            _audit_tools(events, allowed)
        final, _, _ = outcome(enumerate(events))
        if not final:
            raise ValueError("pi did not complete a terminal assistant response")
        # pi can silently clamp an unsupported --thinking level. Verify every model turn.
        provider, model = self.binding["model"].split("/", 1)
        for event in events:
            if (message := _assistant(event)) and message.get("stopReason") in ("stop", "toolUse"):
                if (message.get("provider"), message.get("model")) != (provider, model):
                    raise ValueError("pi selected a different provider or model")
                if "effort" in self.binding and message.get("thinkingLevel") != self.binding["effort"]:
                    raise ValueError("pi did not confirm the requested thinking level")
        parts = []
        for block in _objects(final.get("content")):
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif block.get("type") != "thinking":
                raise ValueError("Invalid pi final response block")
        text = "".join(parts)
        if not text.strip():
            raise ValueError("pi final response is empty")
        return text

    def read_result(self, output: Path, request: Invocation) -> dict:
        result = parse_result_json(self._answer(output, request), "pi final response")
        if not isinstance(result, dict):
            raise ValueError("Expected a JSON object in the pi final response")
        return result

    def validate_native_completion(self, output: Path, request: Invocation) -> None:
        self._answer(output, request)

    def delivered_task_mcp_read_digests(self, output: Path, scope: dict, *, interrupted: bool = False,
                                        expected_sha256: str | None = None) -> frozenset[str]:
        events = self._transcript(output, interrupted=interrupted, expected_sha256=expected_sha256)
        digests = set()
        for event in events:
            message = event.get("message")
            if (event.get("type") == "message_end" and isinstance(message, dict)
                    and message.get("role") == "toolResult" and message.get("toolName") == TASK_PREFIX + "read"
                    and message.get("isError") is False):
                _check_mcp_result(message["toolName"], message, False)
                # Hash the model-facing text, never the unabridged structuredContent kept for codemode.
                for block in _objects(message.get("content")):
                    if block.get("type") != "text" or not isinstance(block.get("text"), str):
                        raise ValueError("Invalid pi read result")
                    digests.add(canonical_sha256(parse_json(block["text"], "pi read result", finite=True, bounded=True)))
        return frozenset(digests)

    @classmethod
    def _diagnostics(cls, output: Path) -> tuple[dict | None, list[dict], list[dict]]:
        path = output / "stdout.txt"
        raw = read_bounded_file(path, cls.telemetry_byte_limit) or read_bounded_tail(path)
        final, error, warnings = outcome(enumerate(iter_json_lines(raw or b"")))
        return final, [error[1]] if error else [], warnings

    def provider_completed_turn(self, output: Path, request: Invocation) -> bool:
        return self._diagnostics(output)[0] is not None

    def provider_terminal_error_records(self, output: Path, request: Invocation) -> list[dict]:
        return self._diagnostics(output)[1]

    def provider_error_records(self, output: Path, request: Invocation) -> list[dict]:
        return self._diagnostics(output)[2]
