"""Antigravity CLI and restricted invocation policy."""

import json
import os
import re
import shlex
import shutil
import stat
import sys
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, suppress
from pathlib import Path
from typing import cast

from ergora.agents.backend_adapters.base import (
    Invocation,
    ProviderMetrics,
    ReadonlyEvidenceFiles,
    TokenUsage,
    fields,
    provider_events,
    restricted_policy,
    token,
    unique_model,
)
from ergora.agents.backend_adapters.headless import HeadlessCliBackend, check_headless_cwd, headless_turn, read_events
from ergora.configuration import catalog as components
from ergora.evidence.mcp_cleanup import launch_scope, read_scope, repo_manifest_path, shared_scope_root
from ergora.runtime import landlock
from ergora.storage.assets import check_input_path, relative_input_path

_AGY_TEXT_ONLY_EVENTS = frozenset({"init", "result", "step_update"})
_AGY_TEXT_ONLY_STEP_TYPES = frozenset({"user_input", "agent_response", "finish", "thinking", "reasoning"})
_AGY_TEXT_ONLY_NOTICE = (
    "Ergora text-only mode. No external tools are callable in this run. Do not attempt to call tools "
    "or delegate work. Respond directly using only the task and materials below."
)
_AGY_READONLY_TOOLS_NOTICE = (
    "Ergora readonly-tools mode. Use only approved read-only file inspection tools. Do not invoke "
    "subagents, workflows, scheduling, shell commands, writes, or network tools."
)
# agy 1.5.22 truncated restricted prompts at 192,000 wrapped user-text bytes
# in loopback probes. Reserve room for the mode notice and agy's own framing.
_AGY_MAX_RESTRICTED_PROMPT_BYTES = 190_000
# Keep the manifest pointer within the framing headroom already reserved above.
_AGY_MAX_EVIDENCE_NOTICE_BYTES = 512
_AGY_READONLY_TOOLS_STEP_TYPES = _AGY_TEXT_ONLY_STEP_TYPES | frozenset({"tool"})
_AGY_READONLY_ALLOWED_TOOLS = frozenset(
    {
        "read_file",
        "list_dir",
        "find_by_name",
        "grep_search",
        "view_file",
        "view_file_outline",
        "view_code_item",
        "glob",
        "grep",
        "ls",
        "finish",
    }
)
_AGY_ISOLATED_TOOLS = ("readonly-tools", "task-mcp")
_AGY_HOOK_DENY_REASON = "Tool is outside the Ergora {mode} allowlist"
_AGY_MAX_PENDING_DENIALS = 1024


def _allowed_tools(mode: str, task_tools: tuple[str, ...] | list[str]) -> frozenset[str]:
    if mode == "task-mcp":
        return frozenset(["finish", *("mcp_ergora_task_" + name for name in task_tools)])
    return _AGY_READONLY_ALLOWED_TOOLS

def _task_notice(tools: list[str]) -> str:
    names = ", ".join(sorted(_allowed_tools("task-mcp", tools) - {"finish"}))
    return (f"Ergora task-mcp mode. Use only {names} for scoped read-only resources. "
            "Never call the built-in list_resources or read_resource. "
            "For large files, pass max_bytes=65536 (the default) to minimize sequential round-trips. "
            "Do not attempt host, shell, filesystem, network, or subagent tools.")


_AGY_TASK_AGENT = "ergora-task-mcp"
_AGY_TASK_AGENT_DEFINITION = f"""---
name: {_AGY_TASK_AGENT}
description: Read the fixed resources for this task.
mainAgent: true
subagent: false
commandExecutionPolicy: "off"
tools: ["finish"]
---
{{notice}}
"""
_AGY_ISOLATED_EXEC_CODE = (
    "import os, shutil, subprocess, sys\n"
    "home, tmp, mode = sys.argv[1:4]\n"
    "if mode == 'task-mcp':\n"
    "    network = {k: v for k, v in os.environ.items() if k.upper() in "
    "('HTTPS_PROXY', 'HTTP_PROXY', 'ALL_PROXY', 'NO_PROXY', 'SSL_CERT_FILE', 'REQUESTS_CA_BUNDLE')}\n"
    "    os.environ.clear()\n"
    "    os.environ.update(network, PATH=os.defpath, LANG='C.UTF-8', SHELL='/bin/sh', XDG_RUNTIME_DIR=tmp)\n"
    "for key in list(os.environ):\n"
    "    if key.startswith('ANTIGRAVITY_') or key == 'ERGORA_A2A_PEER_TOKEN':\n"
    "        os.environ.pop(key, None)\n"
    "os.environ['HOME'] = home\n"
    "os.environ['TMPDIR'] = os.environ['TMP'] = os.environ['TEMP'] = tmp\n"
    "os.environ['XDG_CONFIG_HOME'] = os.path.join(home, '.config')\n"
    "os.environ['XDG_CACHE_HOME'] = os.path.join(home, '.cache')\n"
    "os.environ['XDG_DATA_HOME'] = os.path.join(home, '.local', 'share')\n"
    "os.environ['XDG_STATE_HOME'] = os.path.join(home, '.local', 'state')\n"
    "try:\n"
    "    if mode == 'task-mcp':\n"
    "        try:\n"
    "            from importlib.util import find_spec\n"
    "            available = find_spec('ergora.agents.mcp') is not None\n"
    "        except (ImportError, OSError):\n"
    "            available = False\n"
    "        if not available:\n"
    "            sys.exit('Antigravity task-mcp cannot load the stdio server inside Landlock. "
    "Install ergora[task-mcp] in the interpreter environment with a non-editable installation.')\n"
    "    raise SystemExit(subprocess.run(sys.argv[4:]).returncode)\n"
    "finally:\n"
    "    for target in (home, tmp):\n"
    "        try:\n"
    "            shutil.rmtree(target, ignore_errors=True)\n"
    "        except Exception:\n"
    "            pass\n"
)
_AGY_AUTH_FILENAMES = ("antigravity-oauth-token", "installation_id")
_AGY_AUTH_MAX_BYTES = 1024 * 1024
# A policy lists up to 500 file-backed scope paths in both its read and required grants.
_AGY_MAX_LANDLOCK_POLICY_BYTES = 16_000_000
_AGY_SCRATCH_PREFIX = "ergora-agy-ro-"
_AGY_EVIDENCE_SCRATCH_PREFIX = _AGY_SCRATCH_PREFIX + "evidence-"
_AGY_EVIDENCE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}")
_AGY_EVIDENCE_MANIFEST = "manifest.json"
_AGY_WORKSPACE_CUSTOMIZATION_DIRS = (".agents", ".agent", "_agents", "_agent")
_AGY_WORKSPACE_FORBIDDEN_CUSTOMIZATION_ENTRIES = (
    "config.json",
    "hooks.json",
    "plugins",
    "plugins.json",
    "plugins.txt",
    "agents",
    "agents.json",
    "agents.txt",
    "skills.json",
    "skills.txt",
    "rules.json",
    "workflows.json",
    "mcp_config.json",
    "sidecars",
    "sidecars.json",
)
_AGY_WORKSPACE_FORBIDDEN_GEMINI_ENTRIES = (
    "config.json",
    "settings.json",
    "config",
    "antigravity-cli",
    "hooks.json",
    "mcp_config.json",
    "plugins",
    "plugins.json",
    "plugins.txt",
    "agents",
    "agents.json",
    "agents.txt",
    "skills.json",
    "skills.txt",
    "rules.json",
    "workflows.json",
    "sidecars",
    "sidecars.json",
)


def _agy_session_settings(mode: str, task_tools: tuple[str, ...] | list[str] = ()) -> str:
    deny = ["command(*)", "write_file(*)", "write_file(/)", "read_url(*)", "download_url(*)", "execute_url(*)",
            "unsandboxed(*)"]
    permissions = {"deny": deny}
    settings: dict = {"permissions": permissions}
    if mode != "readonly-tools":
        deny.extend(("read_file(*)", "read_file(/)"))
    if mode == "task-mcp":
        permissions["allow"] = [f"mcp(ergora_task/{tool})" for tool in task_tools]
        settings.update(toolPermission="request-review", enableTerminalSandbox=False)
    else:
        deny.append("mcp(*)")
    return json.dumps(settings, separators=(",", ":"))


def _agy_pre_tool_hook_script(allowed_tools: frozenset[str], deny_reason: str) -> str:
    return (
        "import json, sys\n"
        "try:\n"
        "    payload = json.load(sys.stdin)\n"
        "except Exception:\n"
        "    payload = None\n"
        "tool_call = payload.get('toolCall') if isinstance(payload, dict) else None\n"
        "name = tool_call.get('name') if isinstance(tool_call, dict) else None\n"
        f"if isinstance(name, str) and name in {sorted(allowed_tools)!r}:\n"
        "    print(json.dumps({'decision': 'allow'}))\n"
        "else:\n"
        f"    print(json.dumps({{'decision': 'deny', 'reason': {deny_reason!r}}}))\n"
    )


def _write_exclusive_text(path_or_name: Path | str, content: str, *, dir_fd: int | None = None) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(path_or_name, flags, 0o600, dir_fd=dir_fd)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
    except OSError:
        with suppress(OSError):
            os.unlink(path_or_name, dir_fd=dir_fd)
        raise


def _agy_hook_config_json(name: str, hook_script: Path) -> str:
    command = f"{shlex.quote(sys.executable)} -I {shlex.quote(str(hook_script))}"
    config = {
        name: {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [{"type": "command", "command": command, "timeout": 5}],
                }
            ]
        }
    }
    return json.dumps(config, indent=2) + "\n"


def _require_real_directory(path: Path, label: str) -> Path:
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(path, dir_flags)
    except OSError as error:
        raise ValueError(f"Antigravity {label} requires an existing non-symlink directory") from error
    os.close(fd)
    return path.resolve()


def _reject_workspace_entries(parent_fd: int, dirname: str, forbidden: tuple[str, ...]) -> None:
    try:
        entry_stat = os.lstat(dirname, dir_fd=parent_fd)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(entry_stat.st_mode):
        raise ValueError(f"Antigravity readonly-tools refuses symlink workspace customization path: {dirname}")
    if not stat.S_ISDIR(entry_stat.st_mode):
        return
    sub_fd = os.open(dirname, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    try:
        for name in forbidden:
            try:
                os.lstat(name, dir_fd=sub_fd)
            except FileNotFoundError:
                continue
            raise ValueError(
                f"Antigravity readonly-tools refuses active workspace customization entry: {dirname}/{name}"
            )
    finally:
        os.close(sub_fd)


def _reject_workspace_active_customizations(ws_root: Path) -> None:
    ws_fd = os.open(ws_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for dirname in _AGY_WORKSPACE_CUSTOMIZATION_DIRS:
            _reject_workspace_entries(ws_fd, dirname, _AGY_WORKSPACE_FORBIDDEN_CUSTOMIZATION_ENTRIES)
        _reject_workspace_entries(ws_fd, ".gemini", _AGY_WORKSPACE_FORBIDDEN_GEMINI_ENTRIES)
    finally:
        os.close(ws_fd)


def _stage_auth_file(host_cli_fd: int, source: Path, dest_dir: Path, *, copy_auth: bool) -> Path | None:
    filename = source.name
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    if copy_auth:
        flags |= getattr(os, "O_NOATIME", 0)
    try:
        src_fd = os.open(filename, flags, dir_fd=host_cli_fd)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise ValueError(f"Antigravity refuses non-regular auth entry: {filename}") from error
    try:
        st = os.fstat(src_fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _AGY_AUTH_MAX_BYTES:
            raise ValueError(f"Antigravity refuses invalid auth file: {filename}")
        if copy_auth:
            with os.fdopen(src_fd, "rb", closefd=False) as stream:
                data = stream.read(_AGY_AUTH_MAX_BYTES + 1)
            if not data or st.st_nlink != 1 or len(data) != st.st_size:
                raise ValueError(f"Antigravity refuses invalid auth file: {filename}")
            fd = os.open(dest_dir / filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
            with os.fdopen(fd, "wb") as dest:
                dest.write(data)
            return None
    finally:
        os.close(src_fd)
    os.symlink(source, dest_dir / filename)
    return source


def _stage_isolated_auth(iso_cli: Path, *, copy_auth: bool) -> list[Path]:
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    host_gemini = Path.home() / ".gemini"
    try:
        host_gemini_fd = os.open(host_gemini, dir_flags)
    except OSError:
        return []
    try:
        try:
            host_cli_fd = os.open("antigravity-cli", dir_flags, dir_fd=host_gemini_fd)
        except OSError:
            return []
        try:
            host_cli = (host_gemini / "antigravity-cli").resolve()
            readonly_auth: list[Path] = []
            for filename in _AGY_AUTH_FILENAMES:
                linked = _stage_auth_file(host_cli_fd, host_cli / filename, iso_cli, copy_auth=copy_auth)
                if linked is not None:
                    readonly_auth.append(linked)
            return readonly_auth
        finally:
            os.close(host_cli_fd)
    finally:
        os.close(host_gemini_fd)


def _stage_isolated_agy_home(iso_home: Path, mode: str, task_tools: list[str]) -> None:
    gemini = iso_home / ".gemini"
    cli = gemini / "antigravity-cli"
    config = gemini / "config"
    for directory in (iso_home, gemini, cli, config):
        directory.mkdir(mode=0o700)
    task = mode == "task-mcp"
    settings = {"enableTerminalSandbox": False, "toolPermission": "request-review" if task else "always-proceed"}
    _write_exclusive_text(cli / "settings.json", json.dumps(settings) + "\n")
    name = f"ergora-{mode}"
    hook = config / f"{name}-hook.py"
    reason = _AGY_HOOK_DENY_REASON.format(mode=mode)
    _write_exclusive_text(hook, _agy_pre_tool_hook_script(_allowed_tools(mode, task_tools), reason))
    _write_exclusive_text(config / "hooks.json", _agy_hook_config_json(f"{name}-allowlist", hook))


def _evidence_scratch_prefix(protocol_root: Path) -> str:
    # Bind the recoverable scratch name to the original invocation directory.
    owner = protocol_root.stat()
    return f"{_AGY_EVIDENCE_SCRATCH_PREFIX}{owner.st_dev:x}-{owner.st_ino:x}-"


def _stage_readonly_evidence(evidence: Path, files: ReadonlyEvidenceFiles) -> None:
    os.mkdir(evidence, 0o700)
    directory = os.open(evidence, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for name, content in files:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400, dir_fd=directory)
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
                os.fchmod(stream.fileno(), 0o444)
        os.fchmod(directory, 0o500)
    finally:
        os.close(directory)


def _readonly_evidence_notice(evidence: Path) -> str:
    manifest = json.dumps(str(evidence / _AGY_EVIDENCE_MANIFEST), ensure_ascii=False)
    notice = f" Read the frozen evidence manifest with read_file at {manifest}. Use it to locate the evidence files."
    if len(notice.encode("utf-8")) > _AGY_MAX_EVIDENCE_NOTICE_BYTES:
        raise ValueError("Antigravity readonly-tools evidence path is too long. Use a shorter TMPDIR.")
    return notice


def _resolve_readonly_executable(executable: str, ws_root: Path, protocol_root: Path) -> Path:
    is_bare = os.sep not in executable and not executable.startswith("~")
    if is_bare:
        located = shutil.which(executable)
        if not located:
            raise ValueError(f"Antigravity readonly-tools executable could not be resolved: {executable!r}")
        resolved = Path(located).expanduser().resolve()
    else:
        try:
            expanded = Path(executable).expanduser()
        except (OSError, RuntimeError, ValueError) as error:
            raise ValueError(f"Antigravity readonly-tools executable path is invalid: {executable!r}") from error
        resolved = (expanded if expanded.is_absolute() else ws_root / expanded).resolve()
    if not resolved.exists() or not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise ValueError(f"Antigravity readonly-tools executable is not an existing executable file: {executable!r}")
    if resolved == protocol_root or resolved.is_relative_to(protocol_root):
        raise ValueError("Antigravity readonly-tools executable must not reside inside the protocol directory")
    if is_bare and (resolved == ws_root or resolved.is_relative_to(ws_root)):
        raise ValueError("Antigravity readonly-tools refuses bare executable resolved inside the workspace")
    return resolved


def _open_scratch_dir_fd(name: str | Path, *, dir_fd: int | None = None) -> int | None:
    o_cloexec = getattr(os, "O_CLOEXEC", 0)
    o_nonblock = getattr(os, "O_NONBLOCK", 0)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | o_nonblock | o_cloexec
    try:
        fd = os.open(name, dir_flags) if dir_fd is None else os.open(name, dir_flags, dir_fd=dir_fd)
    except PermissionError:
        o_path = getattr(os, "O_PATH", 0)
        if not o_path:
            return None
        path_flags = o_path | os.O_DIRECTORY | os.O_NOFOLLOW | o_cloexec
        try:
            pfd = os.open(name, path_flags) if dir_fd is None else os.open(name, path_flags, dir_fd=dir_fd)
        except OSError:
            return None
        try:
            proc_fd = f"/proc/self/fd/{pfd}"
            os.chmod(proc_fd, 0o700)
            fd = os.open(proc_fd, os.O_RDONLY | os.O_DIRECTORY | o_nonblock | o_cloexec)
        except OSError:
            return None
        finally:
            os.close(pfd)
    except OSError:
        return None
    try:
        with suppress(OSError):
            os.fchmod(fd, 0o700)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _ascend_scratch_dir(cur_fd: int, parent_st: os.stat_result, child_name: str, up_flags: int) -> int | None:
    try:
        up_fd = os.open("..", up_flags, dir_fd=cur_fd)
    except OSError:
        return None
    finally:
        os.close(cur_fd)
    try:
        if not os.path.samestat(parent_st, os.fstat(up_fd)):
            os.close(up_fd)
            return None
        with suppress(OSError):
            os.rmdir(child_name, dir_fd=up_fd)
    except OSError:
        os.close(up_fd)
        return None
    except BaseException:
        os.close(up_fd)
        raise
    return up_fd


def _descend_scratch_dir(cur_fd: int, name: str) -> tuple[int, os.stat_result, list[str]] | None:
    child_fd = _open_scratch_dir_fd(name, dir_fd=cur_fd)
    if child_fd is None:
        with suppress(OSError):
            os.rmdir(name, dir_fd=cur_fd)
        return None
    try:
        cur_st = os.fstat(cur_fd)
        child_names = os.listdir(child_fd)
    except OSError:
        os.close(child_fd)
        return None
    except BaseException:
        os.close(child_fd)
        raise
    return child_fd, cur_st, child_names


def _clear_scratch_dir_fd(root_fd: int) -> None:
    """Iteratively clear a scratch directory tree using O(1) open file descriptors."""
    up_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    cur_fd: int | None = root_fd
    try:
        stack: list[tuple[os.stat_result, Iterator[str], str]] = []
        pending: Iterator[str] = iter(os.listdir(cur_fd))
        while cur_fd is not None:
            name = next(pending, None)
            if name is None:
                if not stack:
                    return
                parent_st, parent_pending, child_name = stack.pop()
                old_fd, cur_fd = cur_fd, None
                cur_fd = _ascend_scratch_dir(old_fd, parent_st, child_name, up_flags)
                pending = parent_pending
                continue
            try:
                entry_st = os.lstat(name, dir_fd=cur_fd)
            except OSError:
                continue
            if not stat.S_ISDIR(entry_st.st_mode):
                with suppress(OSError):
                    os.unlink(name, dir_fd=cur_fd)
                continue
            descended = _descend_scratch_dir(cur_fd, name)
            if descended is None:
                continue
            child_fd, cur_st, child_names = descended
            old_fd, cur_fd = cur_fd, child_fd
            os.close(old_fd)
            stack.append((cur_st, pending, name))
            pending = iter(child_names)
    except OSError:
        return
    finally:
        if cur_fd is not None:
            os.close(cur_fd)


def _rmtree_readonly_scratch(scratch: Path) -> None:
    root_fd = _open_scratch_dir_fd(scratch)
    if root_fd is not None:
        _clear_scratch_dir_fd(root_fd)
    with suppress(OSError):
        os.rmdir(scratch)


def _remove_readonly_scratch_dir(
    scratch: Path,
    protocol_root: Path,
    cwd: Path | None = None,
    *,
    require_tempdir_parent: bool = False,
) -> None:
    if not scratch.is_absolute() or not scratch.name.startswith(_AGY_SCRATCH_PREFIX):
        return
    with suppress(OSError):
        if scratch.is_symlink() or not scratch.is_dir():
            return
        resolved_scratch = scratch.resolve()
        if resolved_scratch != scratch:
            return
        if require_tempdir_parent and resolved_scratch.parent != Path(tempfile.gettempdir()).resolve():
            return
        resolved_protocol = protocol_root.resolve()
        if resolved_scratch == resolved_protocol or resolved_scratch.is_relative_to(resolved_protocol) or resolved_protocol.is_relative_to(resolved_scratch):
            return
        if cwd is not None:
            resolved_cwd = cwd.resolve()
            if resolved_scratch == resolved_cwd or resolved_scratch.is_relative_to(resolved_cwd) or resolved_cwd.is_relative_to(resolved_scratch):
                return
        _rmtree_readonly_scratch(resolved_scratch)


def _uses_bound_scratch(request: Invocation) -> bool:
    return request.mode == "task-mcp" or bool(request.readonly_evidence_files)


def _recover_readonly_scratch(workspace: Path, protocol_root: Path, *, bound: bool) -> Path | None:
    if bound:
        scratch = workspace.parent
        if workspace.name == "runtime" and scratch.name.startswith(_evidence_scratch_prefix(protocol_root)):
            return scratch
        return None
    if workspace.name.startswith(_AGY_EVIDENCE_SCRATCH_PREFIX):
        return None
    return workspace


def _cleanup_readonly_scratch(request: Invocation) -> None:
    protocol_root = request.protocol.resolve()
    policy_file = protocol_root / "landlock-readonly.json"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with suppress(OSError, ValueError, RecursionError):
        fd = os.open(policy_file, flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > _AGY_MAX_LANDLOCK_POLICY_BYTES:
                return
            with os.fdopen(fd, "rb") as stream:
                fd = -1
                raw = stream.read(_AGY_MAX_LANDLOCK_POLICY_BYTES + 1)
        finally:
            if fd >= 0:
                os.close(fd)
        if len(raw) > _AGY_MAX_LANDLOCK_POLICY_BYTES:
            return
        saved = json.loads(raw.decode("utf-8"))
        workspace = saved.get("workspace") if isinstance(saved, dict) else None
        if isinstance(workspace, str):
            scratch = _recover_readonly_scratch(
                Path(workspace), protocol_root, bound=_uses_bound_scratch(request),
            )
            if scratch is not None:
                _remove_readonly_scratch_dir(scratch, protocol_root, request.cwd, require_tempdir_parent=True)


def _check_readonly_path_boundaries(ws_root: Path, protocol_root: Path, writable_paths: tuple[Path, ...]) -> None:
    if ws_root == protocol_root or ws_root.is_relative_to(protocol_root) or protocol_root.is_relative_to(ws_root):
        raise ValueError("Antigravity readonly-tools workspace must not overlap with the protocol directory")
    home_root = Path.home().resolve()
    if ws_root == home_root or home_root.is_relative_to(ws_root):
        raise ValueError("Antigravity readonly-tools workspace must not be or contain the user home directory")
    for writable in writable_paths:
        if ws_root == writable or ws_root.is_relative_to(writable) or writable.is_relative_to(ws_root):
            raise ValueError("Antigravity readonly-tools workspace must not overlap with a writable runtime directory")


def _task_input_files(scope: Path, document: dict) -> list[Path]:
    run_id = document["run_id"]
    if document["schema_version"] == 2:
        root = shared_scope_root(document, scope)
        binding = scope.with_name(f"{run_id}.inventory.json")
        return [binding, root / ".attachment-manifest",
                *(check_input_path(root / relative_input_path(entry["relative_path"]), root)
                  for entry in document["files"].values())]
    assets = scope.with_name(f"{run_id}.input") / "assets"
    files = []
    for entry in document["files"].values():
        if "asset_path" in entry:
            if scope.name != f"{run_id}.scope.json":
                raise ValueError("Antigravity task-mcp file-backed scope differs from its original run")
            files.append(check_input_path(assets / relative_input_path(entry["asset_path"]), assets))
    return files


def _task_scope_files(scope: Path, document: dict) -> list[Path]:
    """Project file grants from the same sealed manifest the stdio server will verify."""
    files = [scope, *_task_input_files(scope, document)]
    if "repo_view" in document:
        files.append(repo_manifest_path(document["repo_view"]))
    for name in document.get("repo_view", {}).get("files", {}):
        root = Path(document["repo_view"]["root"])
        files.append(check_input_path(root / relative_input_path(name), root))
    for resource in document.get("external_artifacts", {}).values():
        handle = resource["handle"]
        root, tables = Path(resource["grant_root"]), Path(resource["block_table_dir"])
        while handle is not None:
            files.extend((check_input_path(root / relative_input_path(handle["locator"]), root),
                          check_input_path(tables / relative_input_path(handle["sha256"] + ".blocks"), tables)))
            handle = (handle.get("derived_index") or {}).get("index_handle")
    for path in files:
        st = path.lstat()
        if not path.is_absolute() or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ValueError("Antigravity task-mcp requires ordinary snapshot asset files")
    if document["schema_version"] == 2:
        # Only this leaf's compact input directory is enumerated for its tree digest.
        files.append(scope.with_name(document["run_id"] + ".input"))
    return files


def _register_task_mcp(home: Path, server: dict | None, temporary: Path) -> tuple[list[Path], Path, list[Path]]:
    scope, digest, audit = launch_scope(server)
    document = read_scope(scope, digest)
    task_tools = document["tools"]
    files = _task_scope_files(scope, document)
    budgets = [scope.with_name(document["run_id"] + ".queries")] if document.get("external_artifacts") else []
    for budget in budgets:
        _require_real_directory(check_input_path(budget, scope.parent), "query budget")
    config = home / ".gemini/config"
    assert server is not None
    registration = {**server, "enabledTools": task_tools,
                    "tools": {tool: {"eager": True} for tool in task_tools}, "timeoutSeconds": 10}
    if budgets:
        # Stdio clients sanitize inherited environment. SQLite staging needs this private writable directory.
        registration["env"] = {"TMPDIR": str(temporary)}
    _write_exclusive_text(config / "mcp_config.json", json.dumps({"mcpServers": {"ergora_task": registration}}) + "\n")
    # agy discovers global agents in its config directory.
    agents = config / "agents"
    agents.mkdir(mode=0o700)
    _write_exclusive_text(agents / f"{_AGY_TASK_AGENT}.md", _AGY_TASK_AGENT_DEFINITION.format(notice=_task_notice(task_tools)))
    (config.parent / "agents").symlink_to("config/agents", target_is_directory=True)
    return files, audit, budgets


def _task_mcp_landlock(request: Invocation, runtime: Path, home: Path, readonly: list[Path],
                       rollback: ExitStack) -> landlock.LandlockPolicy:
    files, audit, budgets = _register_task_mcp(home, request.task_mcp, runtime / "tmp")
    # The runs directory also holds other invocations. Grant only the new receipt inode.
    _write_exclusive_text(audit, "")
    rollback.callback(audit.unlink, missing_ok=True)
    # Keep hooks, settings, credentials, and the registry read-only. agy stores
    # conversation state and eager tool schemas separately from these inputs.
    cli = home / ".gemini" / "antigravity-cli"
    mutable = [home / ".gemini/config/projects", *(cli / name for name in ("brain", "cache", "conversations", "mcp"))]
    for directory in mutable:
        directory.mkdir(mode=0o700)
    system = ("/usr", "/bin", "/lib", "/lib64", "/etc", "/proc", "/dev/random", "/dev/urandom",
              "/dev/tty", "/dev/zero", "/dev/full", sys.prefix, sys.base_prefix)
    return landlock.build_policy(
        "landlock-workspace", workspace=runtime, include_system_defaults=False,
        extra_readonly_paths=[*readonly, home, *files, *(Path(path) for path in system if Path(path).exists())],
        extra_writable_paths=[*mutable, *budgets, audit, "/dev/null"],
    )


def _check_scratch_location(scratch: Path, protocol: Path) -> None:
    same_storage = protocol.parent != Path("/tmp").resolve() and scratch.parent == protocol.parent
    if scratch.is_relative_to(protocol) or protocol.is_relative_to(scratch) or same_storage:
        raise ValueError("Antigravity scratch directory must not overlap with the protocol directory")


class ReadonlyToolAudit:
    """Correlate disallowed tool attempts with the isolated mode's pre-tool hook denials."""

    def __init__(self, mode: str, task_tools: tuple[str, ...] | list[str]):
        self.mode = mode
        self.allowed = _allowed_tools(mode, task_tools)
        self.denial = "tool call denied by pre-tool hook: " + _AGY_HOOK_DENY_REASON.format(mode=mode)
        self.pending: dict[int, str] = {}

    def observe(self, step: dict) -> None:
        raw_index = step.get("step_index")
        index = raw_index if type(raw_index) is int and raw_index >= 0 else None
        previous = self.pending.get(index) if index is not None else None
        tool_name = step.get("tool_name")
        if previous is not None and (step.get("step_type") != "tool" or previous != tool_name):
            raise ValueError(f"Antigravity {self.mode} disallowed tool changed at step {index}: {previous!r}")
        if step.get("step_type") != "tool":
            return
        if not isinstance(tool_name, str) or not tool_name.strip():
            raise ValueError(f"Antigravity {self.mode} tool step is missing a valid tool_name")
        tool_info = step.get("tool_info")
        if tool_info is not None and not isinstance(tool_info, dict):
            raise ValueError(f"Antigravity {self.mode} tool step has malformed tool_info")
        if isinstance(tool_info, dict) and "name" in tool_info and tool_info["name"] != tool_name:
            raise ValueError(f"Antigravity {self.mode} tool step has conflicting tool_name and tool_info.name")
        if tool_name in self.allowed:
            return
        state = step.get("state")
        error = tool_info.get("error") if tool_info else None
        if (
            state == "ERROR"
            and index is not None
            and isinstance(tool_info, dict)
            and set(tool_info) <= {"name", "parameters", "error"}
            and isinstance(error, dict)
            and error.get("type") == "TOOL_ERROR"
            and error.get("message") == self.denial
        ):
            self.pending.pop(index, None)
            return
        # Keep the streaming observer bounded; never drop an unresolved attempt.
        if (
            state == "ACTIVE"
            and index is not None
            and previous is None
            and (tool_info is None or set(tool_info) <= {"name", "parameters"})
            and len(self.pending) < _AGY_MAX_PENDING_DENIALS
        ):
            self.pending[index] = tool_name
            return
        raise ValueError(f"Antigravity {self.mode} call invoked disallowed tool: {tool_name!r}")

    def unresolved_error(self) -> str | None:
        if self.pending:
            index, name = next(iter(self.pending.items()))
            return f"Antigravity {self.mode} disallowed tool {name!r} at step {index} lacks a hook denial"
        return None


class AntigravityBackend(HeadlessCliBackend):
    default_executable = "agy"
    invocation_modes = ("native", "text-only", "readonly-tools", "task-mcp")
    guidance = ("Sign in interactively with agy before a headless call.",
                "The native sandbox is requested and requires host namespace support. Check actual edits and test results.")

    telemetry_artifact = "stdout.txt"
    progress_event_key = "event"
    progress_events = ("init", "step_update", "result")

    @staticmethod
    def provider_metrics(raw: bytes) -> ProviderMetrics:
        events = list(provider_events(raw))
        if not any(event.get("event") == "result" for event in events):
            inits = [event for event in events if event.get("event") == "init"]
            if len(inits) > 1:
                raise ValueError("Antigravity telemetry has multiple init events")
            if inits and not inits[0].get("conversation_id"):
                raise ValueError("Antigravity telemetry init lacks conversation_id")
            model = unique_model((fields(inits[0].get("init")).get("model"),)) if inits else None
            return ProviderMetrics(model)
        opening, terminal = headless_turn(events, "event", "init", "result")
        result = fields(terminal.get("result"))
        if not opening.get("conversation_id") or result.get("conversation_id") != opening["conversation_id"]:
            raise ValueError("Antigravity telemetry belongs to an unknown conversation")
        model = unique_model((fields(opening.get("init")).get("model"), result.get("model")))
        usage = fields(result.get("usage"))
        return ProviderMetrics(model, TokenUsage(token(usage.get("input_tokens")), token(usage.get("cache_read_tokens")),
            token(usage.get("output_tokens")), False if usage else None), token(usage.get("total_tokens")))

    def __init__(self, binding: dict, options: dict | None = None) -> None:
        super().__init__(binding, options or {})
        self._readonly_scratches: dict[Path, Path] = {}

    def check_invocation(self) -> None:
        super().check_invocation()
        self._model_and_effort()

    def check_mode(self, mode: str) -> None:
        super().check_mode(mode)
        if mode in _AGY_ISOLATED_TOOLS:
            if sys.platform != "linux":
                raise ValueError(f"Antigravity CLI {mode} mode requires Linux or WSL2")
            probe = landlock.probe_landlock()
            if not probe.supported:
                raise ValueError(f"Antigravity CLI {mode} mode requires Linux Landlock LSM: {probe.reason}")

    def max_prompt_bytes(self, mode: str) -> int | None:
        if mode == "text-only" or mode in _AGY_ISOLATED_TOOLS:
            return _AGY_MAX_RESTRICTED_PROMPT_BYTES
        return None

    def check_prompt_size(self, mode: str, prompt_bytes: int) -> None:
        limit = self.max_prompt_bytes(mode)
        if limit is not None and prompt_bytes > limit:
            raise ValueError(
                f"Antigravity {mode} compiled prompt is {prompt_bytes:,} UTF-8 bytes, exceeding its "
                f"{limit:,}-byte limit. The agy 1.5.22 CLI truncates user text "
                "at 192,000 bytes after adding native framing. Reduce optional context and reprepare the input "
                "or explicitly select an authorized backend that can carry the complete input."
            )

    def check_readonly_evidence_files(self, mode: str, files: ReadonlyEvidenceFiles) -> None:
        if mode != "readonly-tools" or not files or type(files) is not tuple:
            super().check_readonly_evidence_files(mode, files)
            return
        names: set[str] = set()
        for entry in files:
            if not isinstance(entry, tuple) or len(entry) != 2:
                raise ValueError("Read-only evidence entries require a filename and immutable bytes")
            name, content = entry
            if not isinstance(name, str) or not _AGY_EVIDENCE_NAME.fullmatch(name) or not isinstance(content, bytes):
                raise ValueError("Read-only evidence entries require an ordinary filename and immutable bytes")
            if name in names:
                raise ValueError("Read-only evidence filenames must be unique")
            names.add(name)
        if _AGY_EVIDENCE_MANIFEST not in names:
            raise ValueError("Read-only evidence files require manifest.json")

    def composition_policy(self, mode: str) -> dict:
        if mode in _AGY_ISOLATED_TOOLS:
            return self._isolated_tools_policy(mode)
        if mode != "text-only":
            raise ValueError(f"{self.binding['tool']} has no composition capability contract for {mode}")
        policy = restricted_policy(
            mode,
            [],
            "Native Antigravity CLI authentication; not checked",
            {
                "status": "advisory",
                "requested": "native-sandbox",
                "effective": None,
                "scope": "Native --sandbox requested; host namespace support required",
            },
        )
        policy.update(
            ambient_configuration=(
                "slash commands disabled via --disable-slash-commands; pre-tool deny hook installed in "
                "isolated cwd and permissions denied via session-only --settings; native account session remains active"
            ),
            model_tools=(
                "agy CLI has no pre-execution tool-disable flag; enforces pre-execution .agents/hooks.json "
                "PreToolUse deny hook (allowing only finish) and session-only --settings permissions.deny rules "
                "alongside --sandbox, --disable-slash-commands, isolated working directory, and fail-closed "
                "post-run stream audit; instructions in the native request tell the model to answer without tools"
            ),
            native_errors="Any non-SUCCESS status or disallowed/malformed stream event rejects this call; no implicit retry",
        )
        return policy

    @staticmethod
    def _isolated_tools_policy(mode: str) -> dict:
        probe = landlock.probe_landlock()
        sandbox_status = "enforced" if probe.supported else "unsupported"
        task = mode == "task-mcp"
        if task:
            sandbox_scope = ("Linux Landlock grants read access to system and runtime files, the isolated HOME, "
                             "empty cwd and frozen resources. Writes are limited to private runtime state, "
                             "the native receipt and /dev/null. Inference networking remains available.")
            ambient = ('An isolated HOME contains read-only auth copies, one eager ergora_task stdio server '
                       'and a custom primary agent with tools: ["finish"]. Slash commands are disabled. '
                       'Session-only --settings grants only the frozen MCP operations '
                       'and denies host commands, file access, URL tools and unsandboxed execution.')
            model_tools = ("Only scoped ergora_task tools and native finish pass the exact-name PreToolUse allowlist. "
                           "agy also declares manage_task, list_resources and read_resource. The native "
                           "MCP audit records server discovery, resource reads and process closure.")
        else:
            sandbox_scope = ("Linux Landlock LSM enforces read-only workspace access without isolating networking; "
                             "the model can write neither the workspace nor host ~/.gemini; "
                             "the CLI uses disposable per-call scratch space")
            ambient = ("slash commands disabled via --disable-slash-commands; inherited ANTIGRAVITY_* env vars stripped; "
                       "per-call temporary HOME outside protocol/state stages read-only auth links without host ~/.gemini "
                       "write access and installs an isolated global PreToolUse allowlist; "
                       "active workspace config.json/hooks/plugins/MCP/sidecars/settings entries are rejected "
                       "fail-closed; session-only --settings denies command, write_file, mcp, read_url, "
                       "download_url, execute_url, and unsandboxed rules")
            model_tools = ("The PreToolUse allowlist permits file inspection tools and native finish in a "
                           "Linux Landlock LSM read-only workspace.")
        model_tools += (" The hook denies disallowed tools before execution. The stream audit rejects any "
                        "disallowed tool step lacking a matching PreToolUse hook denial.")
        policy = restricted_policy(
            mode, ["finish"] if task else sorted(_AGY_READONLY_ALLOWED_TOOLS),
            "Native Antigravity CLI authentication staged into isolated per-call HOME; not checked",
            {"status": sandbox_status, "requested": "landlock-task-mcp" if task else "landlock-workspace-readonly",
             "effective": f"landlock-abi-v{probe.abi_version}" if probe.supported else None, "scope": sandbox_scope},
        )
        policy.update(
            ambient_configuration=ambient, model_tools=model_tools,
            host_isolation=(f"Linux Landlock LSM filesystem restriction (ABI v{probe.abi_version}); network unrestricted"
                            if probe.supported else "unsupported (Linux Landlock LSM required)"),
            native_errors="A non-SUCCESS status or a failed stream audit rejects this call without an implicit retry.",
        )
        policy["capabilities"].update(
            tool_network_origins={
                "status": "advisory",
                "effective": "PreToolUse allowlist and native settings restrict model tools; host network unrestricted",
            },
            host_isolation={
                "status": sandbox_status,
                "effective": (
                    f"Linux Landlock LSM ABI v{probe.abi_version} filesystem restriction; network unrestricted"
                    if probe.supported
                    else "Linux Landlock LSM unsupported on this host"
                ),
            },
        )
        if not task:
            policy["capabilities"]["workspace_read"] = {
                "status": sandbox_status,
                "effective": "read-only workspace enforced by Linux Landlock LSM" if probe.supported else [],
            }
            policy["capabilities"]["write"]["scope"] = (
                "workspace writes denied by Linux Landlock LSM and session --settings write_file deny rules"
                if probe.supported else "Linux Landlock LSM unsupported on this host"
            )
        elif not probe.supported:
            policy["capabilities"]["task_mcp"].update(status="unsupported", tools=[])
            policy["capabilities"]["fixed_resource_read"].update(status="unsupported", effective=[])
        return policy

    @staticmethod
    def _validate_model_value(model: object) -> str:
        if not isinstance(model, str) or not model.strip():
            raise ValueError("Antigravity model ID must be a non-empty string")
        if model != model.strip() or model.startswith("-") or any(ch in model for ch in ("\r", "\n", "\0")):
            raise ValueError("Antigravity model ID must not start with '-' or contain leading/trailing whitespace or newlines")
        return model

    @staticmethod
    def _validate_effort_value(effort: object) -> str:
        spec = components.tool_effort_spec("antigravity-cli")
        if spec is None:
            raise ValueError("Antigravity CLI effort configuration is unavailable")
        _, supported = spec
        if not isinstance(effort, str) or effort not in supported:
            raise ValueError(
                f"Antigravity CLI effort {effort!r} is not supported; choose one of {', '.join(supported)}"
            )
        return effort

    def _model_and_effort(self) -> tuple[str | None, str | None]:
        model = self._validate_model_value(self.binding["model"]) if "model" in self.binding else None
        effort = self._validate_effort_value(self.binding["effort"]) if "effort" in self.binding else None
        components.validate_antigravity_model_effort(model, effort)
        return model, effort

    @staticmethod
    def _install_text_only_hook(request: Invocation) -> None:
        if sys.platform != "linux":
            raise ValueError("Antigravity CLI text-only hooks require Linux or WSL2")
        hook_script = request.protocol.resolve() / "agy-text-only-hook.py"
        config_json = _agy_hook_config_json("ergora-text-only-deny", hook_script)
        dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            cwd_fd = os.open(request.cwd, dir_flags)
        except OSError as error:
            raise ValueError(
                "Antigravity text-only mode requires an existing non-symlink working directory"
            ) from error
        try:
            if os.listdir(cwd_fd):
                raise ValueError("Antigravity text-only mode requires an empty isolated working directory")
            os.mkdir(".agents", 0o700, dir_fd=cwd_fd)
            script_created = False
            try:
                agents_fd = os.open(".agents", dir_flags, dir_fd=cwd_fd)
                try:
                    _write_exclusive_text(
                        hook_script,
                        _agy_pre_tool_hook_script(
                            frozenset({"finish"}), "Ergora text-only mode forbids all external tools",
                        ),
                    )
                    script_created = True
                    _write_exclusive_text("hooks.json", config_json, dir_fd=agents_fd)
                finally:
                    os.close(agents_fd)
            except OSError as error:
                if script_created:
                    with suppress(OSError):
                        hook_script.unlink()
                with suppress(OSError):
                    os.rmdir(".agents", dir_fd=cwd_fd)
                raise ValueError("Failed to install Antigravity text-only hooks safely") from error
        finally:
            os.close(cwd_fd)

    def _prepare_isolated_tools(self, request: Invocation, argv: list[str]) -> tuple[list[str], str]:
        self.check_mode(request.mode)
        cwd = _require_real_directory(request.cwd, f"{request.mode} working directory")
        protocol = _require_real_directory(request.protocol, f"{request.mode} protocol directory")
        _check_readonly_path_boundaries(cwd, protocol, ())
        task = request.mode == "task-mcp"
        if task:
            if any(cwd.iterdir()):
                raise ValueError("Antigravity task-mcp requires an empty isolated working directory")
        else:
            _reject_workspace_active_customizations(cwd)
        executable = _resolve_readonly_executable(self.executable(), cwd, protocol)
        if landlock.__file__ is None:
            raise ValueError(f"Antigravity {request.mode} requires a file-backed Landlock launcher module")
        policy_file = protocol / "landlock-readonly.json"
        bound = _uses_bound_scratch(request)
        prefix = _evidence_scratch_prefix(protocol) if bound else _AGY_SCRATCH_PREFIX
        with ExitStack() as rollback:
            scratch = Path(tempfile.mkdtemp(prefix=prefix)).resolve()
            rollback.callback(_rmtree_readonly_scratch, scratch)
            _check_scratch_location(scratch, protocol)
            runtime = scratch / "runtime" if bound else scratch
            runtime.mkdir(mode=0o700, exist_ok=True)
            home = (scratch if task else runtime) / "home"
            tmp = runtime / "tmp"
            tmp.mkdir(mode=0o700)
            _stage_isolated_agy_home(home, request.mode, request.task_tools)
            readonly = [cwd, executable]
            cli = home / ".gemini/antigravity-cli"
            evidence = scratch / "evidence"
            notice = ""
            if task:
                policy = _task_mcp_landlock(request, runtime, home, readonly, rollback)
                argv.extend(("--log-file", str(tmp / "cli.log")))
            else:
                readonly.extend(_stage_isolated_auth(cli, copy_auth=False))
                if request.readonly_evidence_files:
                    readonly.append(evidence)
                    notice = _readonly_evidence_notice(evidence)
                policy = landlock.build_policy("landlock-workspace", workspace=runtime, extra_readonly_paths=readonly)
            _check_readonly_path_boundaries(cwd, protocol, policy.writable_paths)
            policy_text = json.dumps(policy.to_dict(), indent=2, sort_keys=True) + "\n"
            if len(policy_text.encode()) > _AGY_MAX_LANDLOCK_POLICY_BYTES:
                raise ValueError("Antigravity filesystem grants exceed the recovery policy limit")
            _write_exclusive_text(policy_file, policy_text)
            rollback.callback(policy_file.unlink, missing_ok=True)
            # Publish the original cleanup locator before copying credentials or evidence.
            if task:
                _stage_isolated_auth(cli, copy_auth=True)
            if request.readonly_evidence_files:
                if any(evidence.is_relative_to(path) for path in policy.writable_paths):
                    raise ValueError("Antigravity readonly-tools evidence cannot be in a writable Landlock directory")
                _stage_readonly_evidence(evidence, request.readonly_evidence_files)
            self._readonly_scratches[protocol] = scratch
            rollback.pop_all()
        return [
            sys.executable, "-I", str(Path(landlock.__file__).resolve()), "--policy-json", str(policy_file), "--",
            sys.executable, "-I", "-c", _AGY_ISOLATED_EXEC_CODE, str(home), str(tmp), request.mode, str(executable),
            *argv[1:],
        ], notice

    def command(self, request: Invocation) -> tuple[list[str], str]:
        model, effort = self._model_and_effort()
        self.check_prompt_size(request.mode, len(request.prompt.encode("utf-8")))
        self.check_readonly_evidence_files(request.mode, request.readonly_evidence_files)
        argv = [self.executable(), "--input-format", "stream-json", "--output-format", "stream-json"]
        prompt = request.prompt
        if request.mode not in _AGY_ISOLATED_TOOLS:
            argv.append("--sandbox")
        if request.mode != "native":
            argv.extend(("--disable-slash-commands", "--settings", _agy_session_settings(request.mode, request.task_tools)))
        if request.mode == "text-only":
            self._install_text_only_hook(request)
            notice = _AGY_TEXT_ONLY_NOTICE
            if request.schema is not None:
                notice += " Return the final response as JSON matching the supplied schema."
            prompt = f"{notice}\n\n{prompt}"
        elif request.mode == "task-mcp":
            argv.extend(("--agent", _AGY_TASK_AGENT))
        if model is not None:
            argv.append(f"--model={model}")
        if effort is not None:
            argv.extend(("--effort", effort))
        if request.schema is not None:
            argv.extend(("--json-schema", json.dumps(request.schema)))
        if request.mode in _AGY_ISOLATED_TOOLS:
            argv, evidence_notice = self._prepare_isolated_tools(request, argv)
            notice = _task_notice(request.task_tools) if request.mode == "task-mcp" else _AGY_READONLY_TOOLS_NOTICE
            prompt = f"{notice}{evidence_notice}\n\n{prompt}"
        message = {"event": "user", "message": {"content": prompt}}
        return argv, json.dumps(message, ensure_ascii=False) + "\n"

    @staticmethod
    def _audit_step_entry(step: object, identity: str, request: Invocation, allowed_steps: frozenset[str],
                          tool_audit: ReadonlyToolAudit | None) -> str:
        if not isinstance(step, dict):
            raise ValueError("Antigravity emitted a malformed step_update event")
        step_cid = step.get("conversation_id")
        if step_cid is not None and step_cid != identity:
            raise ValueError("Antigravity step_update belongs to an unknown conversation")
        step_type = step.get("step_type")
        if not isinstance(step_type, str) or not step_type.strip():
            raise ValueError("Antigravity step_update is missing a valid step_type")
        restricted = request.mode != "native"
        if restricted and step_type not in allowed_steps:
            raise ValueError(f"Antigravity {request.mode} call executed disallowed step: {step_type}")
        if tool_audit is not None:
            tool_audit.observe(step)
        if restricted and step_type != "tool" and (step.get("tool_name") is not None or step.get("tool_info") is not None):
            raise ValueError(f"Antigravity {request.mode} non-tool step carried unexpected tool metadata")
        return step_type

    @classmethod
    def _audit_steps(cls, events: list[dict], identity: str, request: Invocation) -> list[str]:
        restricted = request.mode != "native"
        tool_audit = ReadonlyToolAudit(request.mode, request.task_tools) if request.mode in _AGY_ISOLATED_TOOLS else None
        allowed_steps = _AGY_READONLY_TOOLS_STEP_TYPES if request.mode in _AGY_ISOLATED_TOOLS else _AGY_TEXT_ONLY_STEP_TYPES
        step_types: list[str] = []
        for event in events:
            top_cid = event.get("conversation_id")
            if top_cid is not None and top_cid != identity:
                raise ValueError("Antigravity event belongs to an unknown conversation")
            kind = event.get("event")
            if restricted and kind not in _AGY_TEXT_ONLY_EVENTS:
                raise ValueError(f"Antigravity {request.mode} call emitted disallowed event: {kind!r}")
            if kind == "step_update":
                step_types.append(cls._audit_step_entry(event.get("step_update"), identity, request, allowed_steps, tool_audit))
            elif kind == "result" and tool_audit and (error := tool_audit.unresolved_error()):
                raise ValueError(error)
        if tool_audit and (error := tool_audit.unresolved_error()):
            raise ValueError(error)
        return step_types

    def cleanup_invocation(self, request: Invocation) -> None:
        if request.mode not in _AGY_ISOLATED_TOOLS:
            return
        protocol_root = request.protocol.resolve()
        tracked = self._readonly_scratches.pop(protocol_root, None)
        if tracked is not None:
            _remove_readonly_scratch_dir(tracked, protocol_root, request.cwd)
        _cleanup_readonly_scratch(request)

    @classmethod
    def _terminal(cls, output: Path, request: Invocation) -> dict:
        if request.mode in _AGY_ISOLATED_TOOLS:
            _cleanup_readonly_scratch(request)
        events = list(read_events(output))
        opening, terminal = headless_turn(events, "event", "init", "result")
        init = opening.get("init")
        if not isinstance(init, dict):
            raise ValueError("Antigravity did not report invocation settings")
        check_headless_cwd(init.get("cwd"), request.cwd)
        if request.mode == "task-mcp" and init.get("agent") != _AGY_TASK_AGENT:
            raise ValueError("Antigravity task-mcp did not report the isolated primary agent")
        result = terminal.get("result")
        identity = opening.get("conversation_id")
        if not isinstance(identity, str) or not identity or not isinstance(result, dict) or result.get("conversation_id") != identity:
            raise ValueError("Antigravity result belongs to an unknown conversation")
        if result.get("status") != "SUCCESS":
            raise ValueError("Antigravity did not report a successful turn; see native stdout and stderr")
        step_types = cls._audit_steps(events, identity, request)
        if request.mode != "native" and not step_types:
            raise ValueError(f"Antigravity {request.mode} call emitted no auditable step_update events")
        turns = result.get("num_turns")
        internal_schema_turn = (
            turns == 2
            and request.schema is not None
            and isinstance(result.get("structured_output"), dict)
            and "finish" in step_types
            and step_types.count("user_input") <= 2
        )
        if type(turns) is not int or (turns != 1 and not internal_schema_turn):
            raise ValueError("Antigravity did not report exactly one user turn")
        return result

    def read_result(self, output: Path, request: Invocation) -> dict:
        return cast(dict, self._terminal(output, request).get("structured_output"))

    def validate_native_completion(self, output: Path, request: Invocation) -> None:
        response = self._terminal(output, request).get("response")
        if not isinstance(response, str) or not response.strip():
            raise ValueError("Antigravity final response is empty")
