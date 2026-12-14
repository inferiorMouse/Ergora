"""Codex invocation and original native session evidence."""

import hashlib
import json
import os
import subprocess
import sys
import tomllib
import uuid
from copy import deepcopy
from pathlib import Path
from stat import S_ISREG
from typing import Any, NoReturn
from urllib.parse import unquote, urlsplit

from ergora.agents.backend_adapters.base import (
    AgentBackend,
    Invocation,
    ProviderMetrics,
    TokenUsage,
    complete_sum,
    fields,
    provider_events,
    restricted_policy,
    token,
    unique_model,
)
from ergora.agents.backend_adapters.headless import read_events
from ergora.agents.backend_adapters.quota import iter_json_lines, read_bounded_tail
from ergora.evidence import agent_sources
from ergora.evidence.mcp_cleanup import launch_tools
from ergora.runtime import processes

_CODEX_RESTRICTED_TOP_KEYS = (
    "model",
    "model_provider",
    "model_reasoning_effort",
    "model_context_window",
    "service_tier",
    "model_providers",
)
_CODEX_RESTRICTED_STRING_TOP_KEYS = ("model", "model_provider", "model_reasoning_effort", "service_tier")
_CODEX_RESTRICTED_PROVIDER_KEYS = (
    "name",
    "base_url",
    "env_key",
    "wire_api",
    "requires_openai_auth",
    "supports_websockets",
    "env_http_headers",
)
_CODEX_RESTRICTED_STRING_PROVIDER_KEYS = ("name", "base_url", "wire_api")
_CODEX_RESTRICTED_BOOL_PROVIDER_KEYS = ("requires_openai_auth", "supports_websockets")
_CODEX_BUILTIN_PROVIDERS = frozenset({"openai", "oss"})
_CODEX_RESTRICTED_DEFAULTS = {
    "features.goals": False,
    "features.hooks": False,
    "features.view_image": False,
    "features.multi_agent": False,
    "features.apps": False,
    "features.plugins": False,
    "features.memories": False,
    "features.skill_mcp_dependency_install": False,
    "skills.include_instructions": False,
    "skills.bundled.enabled": False,
    "web_search": "disabled",
    "project_doc_max_bytes": 0,
}
_AMBIENT_CODEX_CONFIG_MAX_BYTES = 1024 * 1024


def _non_empty_str(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _ambient_codex_config_path() -> Path | None:
    codex_home = os.environ.get("CODEX_HOME", "").strip()
    try:
        base = Path(codex_home).expanduser() if codex_home else Path.home() / ".codex"
    except (OSError, RuntimeError, ValueError):
        return None
    return base / "config.toml"


def _open_ambient_codex_config(path: Path) -> int | None:
    leaf_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    dir_flag = getattr(os, "O_DIRECTORY", 0)
    if dir_flag and getattr(os, "O_NOFOLLOW", 0) and os.open in os.supports_dir_fd:
        dir_flags = os.O_RDONLY | dir_flag | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
        parent_fd = os.open(path.parent, dir_flags)
        try:
            return os.open(path.name, leaf_flags, dir_fd=parent_fd)
        finally:
            os.close(parent_fd)
    if path.parent.is_symlink() or path.is_symlink():
        return None
    return os.open(path, leaf_flags)


def _read_ambient_codex_bytes(path: Path) -> bytes | None:
    try:
        fd = _open_ambient_codex_config(path)
    except OSError:
        return None
    if fd is None:
        return None
    try:
        details = os.fstat(fd)
        if not S_ISREG(details.st_mode) or details.st_size > _AMBIENT_CODEX_CONFIG_MAX_BYTES:
            return None
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(_AMBIENT_CODEX_CONFIG_MAX_BYTES + 1)
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    return raw if len(raw) <= _AMBIENT_CODEX_CONFIG_MAX_BYTES else None


def _peek_ambient_codex_provider() -> tuple[bool, str | None]:
    """Read-only preflight inspection of ambient user Codex config without loading it."""
    path = _ambient_codex_config_path()
    raw = _read_ambient_codex_bytes(path) if path is not None else None
    if raw is None:
        return False, None
    try:
        parsed = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return True, None
    return True, _non_empty_str(parsed.get("model_provider"))


def _sanitize_provider_url(raw: object) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parts = urlsplit(raw.strip())
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        return None
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    netloc = f"{host}:{port}" if port is not None else host
    clean_path = parts.path.split(";", 1)[0]
    return f"{scheme}://{netloc}{clean_path}"


def _ensure_json_compatible(name: str, value: object) -> None:
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise ValueError(f"Codex configuration field is not JSON-compatible: {name}") from error


def _validate_codex_string_field(name: str, value: object) -> str:
    if not isinstance(value, dict):
        _ensure_json_compatible(name, value)
    if not isinstance(value, str):
        raise ValueError(f"Codex configuration field must be a string: {name}")
    return value


def _validate_codex_bool_field(name: str, value: object) -> bool:
    if not isinstance(value, dict):
        _ensure_json_compatible(name, value)
    if not isinstance(value, bool):
        raise ValueError(f"Codex configuration field must be a boolean: {name}")
    return value


def _validate_codex_context_window(value: object) -> int:
    if not isinstance(value, dict):
        _ensure_json_compatible("model_context_window", value)
    if type(value) is not int or value <= 0:
        raise ValueError("Codex model_context_window must be a positive integer")
    return value


def _validate_codex_env_name(name: str, value: object) -> str:
    if not isinstance(value, dict):
        _ensure_json_compatible(name, value)
    if not isinstance(value, str) or not value.isidentifier():
        raise ValueError("Codex credentials require environment variable names")
    return value


def _validate_codex_env_headers(name: str, value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        _ensure_json_compatible(name, value)
        raise ValueError(f"Codex configuration field must be a table: {name}")
    validated: dict[str, str] = {}
    for header, env_name in value.items():
        if not isinstance(header, str) or not header.strip():
            raise ValueError(f"Codex configuration header name must be a non-empty string: {name}")
        validated[header] = _validate_codex_env_name(f"{name}.{header}", env_name)
    return validated


def _validate_codex_provider_table(provider_name: object, provider: object) -> dict:
    if not isinstance(provider_name, str) or not provider_name.strip() or not isinstance(provider, dict):
        raise ValueError("Codex inference providers must be TOML tables")
    prefix = f"model_providers.{provider_name}."
    filtered: dict[str, object] = {}
    for key, value in provider.items():
        if key not in _CODEX_RESTRICTED_PROVIDER_KEYS:
            continue
        if key in _CODEX_RESTRICTED_STRING_PROVIDER_KEYS:
            filtered[key] = _validate_codex_string_field(prefix + key, value)
        elif key in _CODEX_RESTRICTED_BOOL_PROVIDER_KEYS:
            filtered[key] = _validate_codex_bool_field(prefix + key, value)
        elif key == "env_key":
            filtered[key] = _validate_codex_env_name(prefix + key, value)
        elif key == "env_http_headers":
            filtered[key] = _validate_codex_env_headers(prefix + key, value)
    return filtered


def _filter_codex_restricted_config(raw: dict) -> dict:
    config: dict[str, object] = {}
    for key, value in raw.items():
        if key not in _CODEX_RESTRICTED_TOP_KEYS:
            continue
        if key in _CODEX_RESTRICTED_STRING_TOP_KEYS:
            config[key] = _validate_codex_string_field(key, value)
        elif key == "model_context_window":
            config[key] = _validate_codex_context_window(value)
        elif key == "model_providers":
            if not isinstance(value, dict):
                raise ValueError("Codex inference providers must be TOML tables")
            config[key] = {
                name: _validate_codex_provider_table(name, provider)
                for name, provider in value.items()
            }
    return config


def _append_codex_config_args(options: list[str], table: dict, prefix: str = "") -> None:
    for key, value in table.items():
        name = prefix + key
        if isinstance(value, dict):
            _append_codex_config_args(options, value, name + ".")
        elif name != "approval_policy" and not name.startswith("sandbox_"):
            try:
                encoded = json.dumps(value, allow_nan=False)
            except (TypeError, ValueError) as error:
                raise ValueError(f"Codex configuration field is not JSON-compatible: {name}") from error
            options.extend(["-c", name + "=" + encoded])


def _missing_codex_env_vars(
    env_key: str | None,
    env_key_configured: bool | None,
    env_headers_configured: dict[str, bool],
) -> list[str]:
    missing: list[str] = []
    if env_key and not env_key_configured:
        missing.append(env_key)
    for var, configured in env_headers_configured.items():
        if not configured and var not in missing:
            missing.append(var)
    return missing


def _codex_routing_guidance(
    *,
    explicit: bool,
    provider_name: str | None,
    provider_table_missing: bool,
    missing_env_vars: list[str],
    ambient_provider: str | None,
) -> tuple[str | None, str | None]:
    if not explicit and ambient_provider:
        return (
            (
                "Restricted Codex calls pass --ignore-user-config and ignore ambient "
                f"model_provider {ambient_provider!r} from user Codex config"
            ),
            "Pass --codex-config <path/to/config.toml> to supply explicit inference routing for restricted workflow calls",
        )
    if not explicit:
        return (
            "Restricted Codex calls pass --ignore-user-config; custom provider routing requires --codex-config",
            "Pass --codex-config <path/to/config.toml> if this environment uses a custom Codex model_provider",
        )
    if provider_table_missing and provider_name:
        return (
            f"Selected Codex model_provider {provider_name!r} has no [model_providers.{provider_name}] table in --codex-config",
            f"Add a [model_providers.{provider_name}] table to the explicit Codex configuration or select a built-in provider",
        )
    if len(missing_env_vars) == 1:
        var = missing_env_vars[0]
        return (
            f"Selected Codex model_provider {provider_name!r} requires environment variable {var!r}, which is currently unset",
            f"Export {var} in the execution environment before running restricted Codex calls",
        )
    if missing_env_vars:
        joined = ", ".join(missing_env_vars)
        return (
            f"Selected Codex model_provider {provider_name!r} requires unset environment variables: {joined}",
            f"Export {joined} in the execution environment before running restricted Codex calls",
        )
    return None, None


def _turn_metrics(raw: bytes) -> tuple[ProviderMetrics, dict]:
    models, primary = [], []
    terminal = []
    for event in provider_events(raw):
        kind = event.get("type")
        if kind in ("thread.started", "turn.started", "turn.completed"):
            models.extend((event.get("model"), event.get("model_id")))
            primary.append(event.get("model") or event.get("model_id"))
        if kind in ("turn.completed", "turn.failed", "error"):
            terminal.append(event)
    model = unique_model(models)
    if len(terminal) != 1 or terminal[0]["type"] not in ("turn.completed", "turn.failed"):
        return ProviderMetrics(model, primary_model_checked=True, primary_model_id=unique_model(primary)), {}
    usage = fields(terminal[0].get("usage"))
    counters = TokenUsage(token(usage.get("input_tokens")), token(usage.get("cached_input_tokens")),
                          token(usage.get("output_tokens")), True if usage else None)
    return ProviderMetrics(model, counters, complete_sum((counters.input_tokens, counters.output_tokens)),
                           reasoning_tokens=usage.get("reasoning_output_tokens"), failed_turn=terminal[0]["type"] == "turn.failed",
                           primary_model_checked=True, primary_model_id=unique_model(primary)), usage


def historical_usage(output: Path) -> tuple[dict | None, int | None]:
    """Project old Codex turns that predate a persisted telemetry envelope."""
    raw = agent_sources.artifact(output, "stdout.txt", 8_388_608)
    metrics, original = _turn_metrics(raw)
    if metrics.total_tokens is None:
        return None, None
    evidence = {"tokens": original, "source_sha256": hashlib.sha256(raw).hexdigest()}
    try:
        count = metrics.normalized_tokens()["normalized_total"]
    except ValueError as error:
        return {**evidence, "normalization_error": str(error)}, None
    return evidence, count


class CodexBackend(AgentBackend):
    invocation_modes = ("native", "text-only", "task-mcp", "workspace-task-mcp")
    guidance = ("Use codex login, then ergora tools check PROJECT --probe; stored credentials do not verify account access or quota.",)

    telemetry_artifact = "stdout.txt"
    progress_events = ("turn.started", "item.started", "item.updated", "item.completed", "turn.completed")

    @staticmethod
    def provider_metrics(raw: bytes) -> ProviderMetrics:
        return _turn_metrics(raw)[0]

    def executable(self) -> str:
        return self.options.get("executable") or "codex"

    def resolve_native_executable(self, configuration: dict) -> str:
        executable = configuration["executable"]
        if Path(executable).name == "codex.js":
            executable, = (file for file in configuration["executable_files"] if Path(file).name == "codex")
        return executable

    def verify_campaign_payload(self, inference: dict) -> dict:
        candidates = []
        for path, expected in inference["executable_files"].items():
            with open(path, "rb") as stream:
                if stream.read(4) == b"\x7fELF":
                    stream.seek(0)
                    details = os.fstat(stream.fileno())
                    if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                        raise ValueError("Selected native Codex executable changed while freezing Campaign authority")
                    candidates.append((path, expected, details))
        if len(candidates) != 1:
            raise ValueError("Campaign recipient requires one frozen installed Codex ELF and protected Linux descriptor exec")
        path, digest, details = candidates[0]
        return {"payload_executable": path, "payload_sha256": digest,
                "device": details.st_dev, "inode": details.st_ino, "size": details.st_size}

    def _config_path(self) -> Path | None:
        raw = self.options.get("config")
        if raw is None:
            return None
        try:
            return Path(raw).expanduser()
        except (OSError, RuntimeError, ValueError) as error:
            raise ValueError("Invalid Codex configuration path") from error

    def _parsed_config(self) -> dict:
        config_path = self._config_path()
        if config_path is None:
            return {}
        if "parsed_config" in self.options:
            return json.loads(json.dumps(self.options["parsed_config"]))
        try:
            return tomllib.loads(config_path.read_text(encoding="utf-8"))
        except OSError:
            raise ValueError("Cannot read Codex configuration file") from None
        except (UnicodeDecodeError, tomllib.TOMLDecodeError):
            raise ValueError("Invalid Codex configuration, expected UTF-8 TOML") from None

    def _inference_routing_summary(self, restricted_config: dict) -> dict:
        config_path = self._config_path()
        explicit = config_path is not None
        provider_name = _non_empty_str(restricted_config.get("model_provider"))
        providers = restricted_config.get("model_providers")
        provider_entry = providers.get(provider_name) if isinstance(providers, dict) and provider_name else None
        entry = provider_entry if isinstance(provider_entry, dict) else {}
        env_key = _non_empty_str(entry.get("env_key"))
        env_key_configured = bool(os.environ.get(env_key)) if env_key else None
        raw_headers = entry.get("env_http_headers")
        env_headers_configured = (
            {var: bool(os.environ.get(var)) for var in sorted(set(raw_headers.values()))}
            if isinstance(raw_headers, dict) and raw_headers
            else {}
        )
        provider_table_missing = bool(
            explicit and provider_name and provider_entry is None and provider_name not in _CODEX_BUILTIN_PROVIDERS
        )
        ambient_detected, ambient_provider = (False, None) if explicit else _peek_ambient_codex_provider()
        warning, remediation = _codex_routing_guidance(
            explicit=explicit,
            provider_name=provider_name,
            provider_table_missing=provider_table_missing,
            missing_env_vars=_missing_codex_env_vars(env_key, env_key_configured, env_headers_configured),
            ambient_provider=ambient_provider,
        )
        raw_ws = entry.get("supports_websockets")
        raw_ctx = restricted_config.get("model_context_window")
        return {
            "source": "explicit-codex-config" if explicit else "default-ignore-user-config",
            "user_config_ignored": True,
            "config_path": str(config_path) if config_path is not None else None,
            "effective_model": _non_empty_str(self.binding.get("model")) or _non_empty_str(restricted_config.get("model")),
            "effective_reasoning_effort": (
                _non_empty_str(self.binding.get("reasoning_effort"))
                or _non_empty_str(restricted_config.get("model_reasoning_effort"))
            ),
            "model_provider": provider_name,
            "provider_table_missing": provider_table_missing,
            "provider_base_url": _sanitize_provider_url(entry.get("base_url")),
            "wire_api": entry.get("wire_api") if isinstance(entry.get("wire_api"), str) else None,
            "supports_websockets": raw_ws if isinstance(raw_ws, bool) else None,
            "model_context_window": raw_ctx if type(raw_ctx) is int else None,
            "env_key": env_key,
            "env_key_configured": env_key_configured,
            "env_http_headers_configured": env_headers_configured,
            "ambient_user_config_detected": ambient_detected,
            "ambient_model_provider": ambient_provider,
            "ambient_custom_provider_ignored": (
                ambient_provider is not None and ambient_provider not in _CODEX_BUILTIN_PROVIDERS
            ),
            "warning": warning,
            "remediation": remediation,
        }

    def inference_routing(self, mode: str) -> dict | None:
        super().check_mode(mode)
        if mode == "native":
            return None
        _, restricted_config = self._build_options(mode, self._parsed_config())
        return self._inference_routing_summary(restricted_config)

    def composition_policy(self, mode: str) -> dict:
        self._options(mode)
        if mode == "workspace-task-mcp":
            if self.binding.get("sandbox") != "current-container" or sys.platform != "linux":
                raise ValueError("Workspace task MCP requires an explicit trusted Linux current-container binding (WSL2 uses Linux)")
            policy = restricted_policy("task-mcp", ["command_execution", "apply_patch", "request_user_input"],
                "Codex inference provider environment credentials; not checked",
                {"status": "advisory", "requested": "current-container", "effective": "current-container",
                 "scope": "Explicit trusted current-user execution; no inter-agent OS isolation"})
            policy.update(mode=mode, model_tools="explicit workspace shell/file tools and fixed task MCP list/read",
                resources="complete inherited material and fixed Skill resources; original approved workspace checkout")
            policy['capabilities'].update(
                workspace_read={"status": "advisory", "effective": "declared read ceilings; current user can access other files"},
                write={"status": "advisory", "effective": "unit paths; trusted executor gates final Git changes before/after checks"},
                shell={"status": "enforced", "effective": True},
                tool_network_origins={"status": "advisory", "effective": "no model network origins authorized; shell egress is not isolated"})
            return policy
        native = ["request_user_input"]
        if mode == "task-mcp":
            native += ["list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource"]
        return restricted_policy(mode, native,
            "Codex login or explicit inference provider environment credential references; not checked",
            {"status": "advisory", "requested": self.binding.get("sandbox"), "effective": "read-only",
             "scope": "Codex CLI request; does not establish host isolation"})

    def check_invocation(self) -> None:
        if sys.platform != "linux" and self.binding.get("sandbox") == "current-container":
            raise ValueError("current-container requires the trusted Linux container configuration; use the native Codex sandbox on Windows")
        self._options("native")

    def check_mode(self, mode: str) -> None:
        super().check_mode(mode)
        if mode != 'native':
            self._options(mode)

    def _build_options(self, mode: str, raw_config: dict, task_mcp: dict | None = None) -> tuple[list[str], dict]:
        """Build inference options and return the filtered config without re-reading disk."""
        options = list(self.options.get("arguments") or [])
        config = dict(raw_config)
        if self.options.get("config") is not None:
            options += ["--ignore-user-config", "--ignore-rules", "--disable", "plugins", "--disable", "apps"]
        if mode != "native":
            if self.options.get("arguments"):
                raise ValueError("Restricted composition calls do not accept additional native arguments")
            options = ["--ignore-user-config", "--ignore-rules", "--strict-config", "--skip-git-repo-check"]
            restricted = _filter_codex_restricted_config(config)
            config = {**restricted, **_CODEX_RESTRICTED_DEFAULTS, "features.shell_tool": mode == "workspace-task-mcp"}
            if task_mcp is not None:
                config["mcp_servers"] = {"ergora_task": {**task_mcp,
                    "enabled_tools": launch_tools(task_mcp), "required": True,
                    "startup_timeout_sec": 15, "tool_timeout_sec": 15}}
        else:
            restricted = config

        if "reasoning_effort" in self.binding:
            config["model_reasoning_effort"] = self.binding["reasoning_effort"]

        _append_codex_config_args(options, config)
        return options, restricted

    def _options(self, mode: str, task_mcp: dict | None = None) -> list[str]:
        """Parse the same inference options for model-free admission and command construction."""
        options, _ = self._build_options(mode, self._parsed_config(), task_mcp)
        return options

    @staticmethod
    def _output_schema(schema: dict) -> dict:
        """Conjoin the demonstrated array-ref bound without changing the canonical contract."""
        scope_keys = {'$id', '$anchor', '$dynamicAnchor', '$dynamicRef', '$schema', '$vocabulary'}

        def walk(node, pointer='', scoped=False):
            if not isinstance(node, dict):
                return
            scoped = scoped or bool(scope_keys & node.keys())
            yield node, pointer, scoped
            for key in ('$defs', 'properties', 'patternProperties', 'dependentSchemas'):
                if isinstance(node.get(key), dict):
                    for name, child in node[key].items():
                        escaped = name.replace('~', '~0').replace('/', '~1')
                        yield from walk(child, pointer + '/' + key + '/' + escaped, scoped)
            for key in ('allOf', 'anyOf', 'oneOf', 'prefixItems'):
                if isinstance(node.get(key), list):
                    for index, child in enumerate(node[key]):
                        yield from walk(child, pointer + '/' + key + '/' + str(index), scoped)
            for key in ('items', 'contains', 'additionalProperties', 'unevaluatedProperties',
                        'unevaluatedItems', 'propertyNames', 'not', 'if', 'then', 'else', 'contentSchema'):
                yield from walk(node.get(key), pointer + '/' + key, scoped)

        if not any('$ref' in node and 'minItems' in node for node, _, _ in walk(schema)):
            return schema
        converted = deepcopy(schema)
        definitions = schema.get('$defs', {})
        for node, pointer, scoped in list(walk(converted)):
            if '$ref' not in node or 'minItems' not in node:
                continue

            def unsupported(reason, *, current_pointer=pointer, current_node=node) -> NoReturn:
                raise ValueError(f"Codex schema conversion unsupported at {current_pointer or '/'}: "
                                 f"$ref={current_node['$ref']!r}, keywords={sorted(current_node)}; {reason}")

            def resolve(reference):
                if not isinstance(reference, str) or not reference.startswith('#'):
                    unsupported('only local root $defs references can be expanded')
                try:
                    parts = unquote(reference[1:], errors='strict').split('/')
                except UnicodeDecodeError:
                    unsupported('the local reference has invalid UTF-8 fragment encoding')
                if (len(parts) != 3 or parts[:2] != ['', '$defs']
                        or '~' in parts[2].replace('~0', '').replace('~1', '')):
                    unsupported('only local root $defs references can be expanded')
                name = parts[2].replace('~1', '/').replace('~0', '~')
                if not isinstance(definitions, dict) or not isinstance(definitions.get(name), dict):
                    unsupported('the referenced definition is missing or is not a concrete schema')
                return name, definitions[name]

            if scoped or set(node) != {'$ref', 'minItems'}:
                unsupported('conversion requires a scope-free reference with only a minItems sibling')
            name, target = resolve(node['$ref'])
            if target.get('type') != 'array' or '$ref' in target:
                unsupported('the referenced definition is not a concrete bounded array')
            if any(type(value) is not int or value < 0 for value in (
                    node['minItems'], target.get('minItems', 0), target.get('maxItems'))):
                unsupported('conversion requires nonnegative integer bounds and an explicit maxItems')

            # Copying a reference closure requires unchanged reference scope and
            # no recursive or nested expansion. Pure refs outside it stay native.
            pending, active, checked = [(name, False)], set(), set()
            while pending:
                current, finished = pending.pop()
                if finished:
                    active.remove(current)
                    checked.add(current)
                    continue
                if current in active:
                    unsupported('the replacement reference closure is recursive')
                if current in checked:
                    continue
                active.add(current)
                pending.append((current, True))
                for child, _, child_scoped in walk(definitions[current], scoped=bool(scope_keys & schema.keys())):
                    if child_scoped:
                        unsupported('the replacement reference closure changes schema scope or dialect')
                    if '$ref' in child:
                        if 'minItems' in child:
                            unsupported('the replacement closure itself requires array-reference conversion')
                        child_name, _ = resolve(child['$ref'])
                        pending.append((child_name, False))
            minimum = max(target.get('minItems', 0), node['minItems'])
            node.clear()
            node.update(deepcopy(target))
            node['minItems'] = minimum
        return converted

    def command(self, request: Invocation) -> tuple[list[str], str]:
        if request.mode == "workspace-task-mcp":
            self.composition_policy(request.mode)
        options = (list(request.session['configuration']['arguments']) if request.session is not None
                   else self._options(request.mode, request.task_mcp))
        sandbox = "read-only" if request.mode not in ("native", "workspace-task-mcp") else self.binding.get(
            "sandbox", "read-only" if request.role != "implementer" else "workspace-write")
        sandbox = "danger-full-access" if sandbox == "current-container" else sandbox
        executable = request.session['configuration']['executable'] if request.session is not None else self.executable()
        prefix = request.session['configuration']['prefix_arguments'] if request.session is not None else []
        argv = [executable, *prefix, "exec", *([] if request.session is not None else ["--ephemeral"]),
                "--sandbox", sandbox, "--json", *options]
        if "model" in self.binding:
            argv += ["--model", self.binding["model"]]
        if request.schema:
            schema_path = request.protocol / "schema.json"
            native_schema = self._output_schema(request.schema)
            if native_schema is not request.schema:
                schema_path = request.protocol / "codex-schema.json"
                schema_path.write_text(json.dumps(native_schema), encoding="utf-8", newline="\n")
            argv += ["--output-schema", str(schema_path),
                     "--output-last-message", str(request.protocol / "result.json")]
        elif request.session is not None:
            argv += ["--output-last-message", str(request.protocol / "result.txt")]
        if request.session is not None and request.session.get('native_id') is not None:
            argv += ['resume', request.session['native_id']]
        return [*argv, "-"], request.prompt

    def session_configuration(self, cwd: Path) -> dict:
        if sys.platform != 'linux':
            raise ValueError('Persistent native sessions require Linux/WSL2 process ownership')
        source = Path(self.options.get('config') or Path(os.environ.get('CODEX_HOME', str(Path.home() / '.codex'))) / 'config.toml')
        if not source.is_file():
            raise ValueError('Persistent Codex sessions require an explicit or existing trusted Codex configuration')
        raw = source.read_bytes()
        config = tomllib.loads(raw.decode('utf-8'))
        # The existing native option owner accepts inference settings. Persistent
        # sessions cannot retain literal credentials or ambient tool/profile state.
        allowed = {'model', 'model_provider', 'model_reasoning_effort', 'model_context_window',
                   'service_tier', 'model_providers', 'approval_policy', 'sandbox_mode', 'sandbox_workspace_write'}
        unsupported = set(config) - allowed
        if unsupported:
            raise ValueError('Persistent Codex configuration has unsupported settings: ' + ', '.join(sorted(unsupported)))
        for provider in config.get('model_providers', {}).values():
            if not isinstance(provider, dict) or set(provider) - {
                    'name', 'base_url', 'env_key', 'wire_api', 'requires_openai_auth',
                    'supports_websockets', 'env_http_headers'}:
                raise ValueError('Persistent Codex provider settings support credential environment references only')
            from urllib.parse import urlsplit
            url = urlsplit(provider.get('base_url', ''))
            if url.username or url.password or url.query or url.fragment:
                raise ValueError('Persistent Codex provider URL cannot contain credentials, query or fragment')
            for name in [provider.get('env_key'), *provider.get('env_http_headers', {}).values()]:
                if name is not None and (not isinstance(name, str) or not name.isidentifier()):
                    raise ValueError('Codex credentials require environment variable names')
        _filter_codex_restricted_config(config)
        effective = dict(self.binding)
        for key in ('model', 'model_reasoning_effort'):
            target = 'reasoning_effort' if key == 'model_reasoning_effort' else key
            if target not in effective and key in config:
                effective[target] = config[key]
        if not effective.get('model') or not effective.get('reasoning_effort'):
            raise ValueError('Persistent Codex sessions require an explicit model and reasoning effort')
        adapter = CodexBackend(effective, {**self.options, 'config': str(source), 'parsed_config': config})
        arguments = adapter._options('native')
        if source.read_bytes() != raw:
            raise ValueError('Codex configuration changed while freezing options')
        executable = str(Path(processes.resolve_program(self.executable(), cwd)).resolve())
        selected_files = [Path(executable)]
        if Path(executable).name == 'codex.js':
            import platform
            package = Path(executable).parent.parent
            target = {'x86_64': ('linux-x64', 'x86_64-unknown-linux-musl'),
                      'aarch64': ('linux-arm64', 'aarch64-unknown-linux-musl')}.get(platform.machine())
            if target is None:
                raise ValueError('Cannot establish native Codex binary for this architecture')
            candidates = [package / 'node_modules' / '@openai' / ('codex-' + target[0]) / 'vendor' / target[1] / 'bin' / 'codex',
                          package / 'vendor' / target[1] / 'bin' / 'codex']
            binary = next((candidate for candidate in candidates if candidate.is_file()), None)
            if binary is None:
                raise ValueError('Cannot establish the selected npm Codex native binary')
            selected_files += [package / 'package.json', binary]
        fingerprints = {}
        for path in selected_files:
            with path.open('rb') as stream:
                fingerprints[str(path.resolve())] = hashlib.file_digest(stream, 'sha256').hexdigest()
        version = subprocess.run([executable, '--version'], cwd=cwd, capture_output=True, text=True, timeout=5)
        if version.returncode or not version.stdout.startswith('codex-cli '):
            raise ValueError('Cannot establish selected Codex CLI version')
        return {'arguments': arguments, 'prefix_arguments': ['--no-daemon'],
                'binding': effective, 'executable': executable,
                'executable_files': fingerprints, 'version': version.stdout.strip(),
                'sandbox': effective.get('sandbox', 'workspace-write' if self.options.get('role') == 'implementer' else 'read-only'),
                'source_sha256': hashlib.sha256(raw).hexdigest()}

    def validate_session_configuration(self, configuration: dict, cwd: Path, *, verify_executable: bool = True) -> None:
        if self.binding != configuration['binding']:
            raise ValueError('Session binding differs from its frozen native configuration')
        if verify_executable:
            for filename, expected in configuration['executable_files'].items():
                with Path(filename).open('rb') as stream:
                    if hashlib.file_digest(stream, 'sha256').hexdigest() != expected:
                        raise ValueError('Selected native executable changed; start a new session')
        self.check_mode('native')

    def session_result(self, output: Path, request: Invocation, *, completed: bool = True) -> dict:
        thread, terminal = [], []
        session = request.session or {}
        for event in read_events(output):
            if event.get('type') == 'thread.started':
                thread.append(str(uuid.UUID(event['thread_id'])))
            if event.get('type') in ('turn.completed', 'turn.failed', 'error'):
                terminal.append(event)
        if not completed and not thread and session.get('native_id') is not None:
            return {'id': session['native_id'], 'completed': False, 'observed_in_turn': False}
        if len(thread) != 1 or (completed and (len(terminal) != 1 or terminal[0]['type'] != 'turn.completed')):
            raise ValueError('Native session lacks one matching thread and completed turn')
        if session.get('native_id') not in (None, thread[0]):
            raise ValueError('Native resume returned a different session UUID')
        return {'id': thread[0], 'completed': len(terminal) == 1 and terminal[0]['type'] == 'turn.completed',
                'observed_in_turn': True, 'usage': terminal[0].get('usage') if terminal else None}

    def read_result(self, output: Path, request: Invocation) -> dict:
        if request.mode in ("task-mcp", "workspace-task-mcp"):
            response_items = {"agent_message", "reasoning", "error", "request_user_input", "todo_list"}
            if request.mode == "workspace-task-mcp":
                response_items.update(("command_execution", "file_change"))
            for event in read_events(output):
                item = event.get("item", {})
                if event.get("type") not in ("item.started", "item.updated", "item.completed"):
                    continue
                kind = item.get("type")
                if kind == "mcp_tool_call":
                    if item.get("server") != "ergora_task" or item.get("tool") not in request.task_tools:
                        raise ValueError("Codex reported a tool outside the Task MCP grant")
                    if item.get("error") is not None:
                        raise ValueError("Required task MCP transport failed; see native stdout.txt")
                elif kind in ("list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource"):
                    if item.get("server", "ergora_task") != "ergora_task":
                        raise ValueError("Codex reported a server outside the Task MCP grant")
                elif kind not in response_items:
                    raise ValueError("Codex reported an item outside the Task MCP grant")
        return json.loads((request.protocol / "result.json").read_text(encoding="utf-8"))

    def probe_commands(self, cwd: Path) -> list[tuple[str, list[str]]]:
        program = processes.resolve_program(self.executable(), cwd)
        return [("version", [program, "--version"]), ("authentication", [program, "login", "status"])]

    def provider_terminal_error_records(self, output: Path, request: Invocation) -> list[dict[str, Any]]:
        del request
        raw = read_bounded_tail(output / "stdout.txt")
        if not raw:
            return []
        terminal: list[dict[str, Any]] = []
        for event in iter_json_lines(raw):
            if event.get("type") == "turn.failed":
                err = event.get("error")
                terminal.append(err if isinstance(err, dict) else event)
        return [terminal[-1]] if terminal else []

    def provider_error_records(self, output: Path, request: Invocation) -> list[dict[str, Any]]:
        del request
        raw = read_bounded_tail(output / "stdout.txt")
        if not raw:
            return []
        records: list[dict[str, Any]] = []
        for event in iter_json_lines(raw):
            kind = event.get("type")
            if kind == "error":
                records.append(event)
            elif kind in ("item.started", "item.updated", "item.completed"):
                item = event.get("item")
                if isinstance(item, dict) and item.get("type") == "error":
                    records.append(item)
        return records

    def provider_completed_turn(self, output: Path, request: Invocation) -> bool:
        del request
        raw = read_bounded_tail(output / "stdout.txt")
        if not raw:
            return False
        terminal = [
            event.get("type")
            for event in iter_json_lines(raw)
            if event.get("type") in ("turn.completed", "turn.failed")
        ]
        return bool(terminal) and terminal[-1] == "turn.completed"
