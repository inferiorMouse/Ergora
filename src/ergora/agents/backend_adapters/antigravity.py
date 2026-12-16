"""Antigravity CLI and restricted invocation policy."""

import json
import os
import re
import shlex
import shutil
import stat
import sys
import tempfile
import threading
from collections.abc import Iterator
from contextlib import ExitStack, suppress
from pathlib import Path, PurePosixPath
from typing import Any, cast

from ergora.agents.backend_adapters import headless
from ergora.agents.backend_adapters.base import (
    Invocation,
    ProviderMetrics,
    TokenUsage,
    fields,
    provider_events,
    restricted_policy,
    token,
    unique_model,
)
from ergora.agents.backend_adapters.quota import has_diagnostic_payload, iter_json_lines, read_bounded_tail
from ergora.agents.repository.git_proxy import GIT_STORE_AUTH_ENV, GIT_STORE_SOCKET_ENV, GitObjectProxyServer
from ergora.configuration import catalog as components
from ergora.evidence.mcp_cleanup import (
    launch_scope,
    read_scope,
    repo_manifest_path,
    resolve_repo_isolation_dirs,
    shared_scope_root,
    verify_git_repo_store_grant,
)
from ergora.identity import canonical_sha256
from ergora.runtime import landlock
from ergora.storage.assets import check_input_path, is_link, parse_json, read_regular_bytes, relative_input_path

_AGY_TEXT_ONLY_EVENTS = frozenset({"init", "result", "step_update"})
_AGY_TEXT_ONLY_STEP_TYPES = frozenset({"user_input", "agent_response", "finish", "thinking", "reasoning"})
_AGY_TEXT_ONLY_NOTICE = (
    "Ergora text-only mode. No external tools are callable in this run. Do not attempt to call tools "
    "or delegate work. Respond directly using only the task and materials below."
)
# agy 1.5.22 truncated restricted prompts at 192,000 wrapped user-text bytes
# in loopback probes. Reserve room for the mode notice and agy's own framing.
_AGY_MAX_RESTRICTED_PROMPT_BYTES = 190_000
# agy CLI truncates MCP tool outputs above 10,240 bytes into a scratch file that
# isolated task-mcp leaves cannot read. Keep serialized responses safely below 10 KiB.
_AGY_MAX_TASK_MCP_RESPONSE_BYTES = 9_216
_AGY_MAX_TRANSCRIPT_BYTES = 64_000_000
_AGY_TASK_MCP_STEP_TYPES = _AGY_TEXT_ONLY_STEP_TYPES | frozenset({"tool", "checkpoint", "error_message"})
_AGY_HOOK_DENY_REASON = "Tool is outside the Ergora {mode} allowlist"
_AGY_MAX_PENDING_DENIALS = 1024


def _allowed_tools(mode: str, task_tools: tuple[str, ...] | list[str]) -> frozenset[str]:
    if mode != "task-mcp":
        raise ValueError(f"Unsupported isolated tool mode: {mode!r}")
    return frozenset(["finish", *("mcp_ergora_task_" + name for name in task_tools)])


def _task_notice(tools: list[str]) -> str:
    names = ", ".join(sorted(_allowed_tools("task-mcp", tools) - {"finish"}))
    navigation = "Use outline then read(symbol=...) for repo/ declarations. " if "outline" in tools else ""
    return (f"Ergora task-mcp mode. Use only {names} for scoped read-only resources. {navigation}"
            "Never call the built-in list_resources or read_resource. "
            "Responses are bounded to fit CLI output limits; paginate with start_line=next_line "
            "(or next_offset / next_cursor), "
            "and use short selectors like operator-evidence/0001 when reading operator evidence. "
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
    "home, tmp, _mode = sys.argv[1:4]\n"
    "network = {k: v for k, v in os.environ.items() if k in ('HTTPS_PROXY', 'HTTP_PROXY', 'ALL_PROXY', 'NO_PROXY', "
    "'https_proxy', 'http_proxy', 'all_proxy', 'no_proxy', 'SSL_CERT_FILE', 'REQUESTS_CA_BUNDLE')}\n"
    "os.environ.clear()\n"
    "os.environ.update(network, PATH=os.defpath, LANG='C.UTF-8', SHELL='/bin/sh', XDG_RUNTIME_DIR=tmp)\n"
    "os.environ['HOME'] = home\n"
    "os.environ['TMPDIR'] = os.environ['TMP'] = os.environ['TEMP'] = tmp\n"
    "os.environ['XDG_CONFIG_HOME'] = os.path.join(home, '.config')\n"
    "os.environ['XDG_CACHE_HOME'] = os.path.join(home, '.cache')\n"
    "os.environ['XDG_DATA_HOME'] = os.path.join(home, '.local', 'share')\n"
    "os.environ['XDG_STATE_HOME'] = os.path.join(home, '.local', 'state')\n"
    "try:\n"
    "    try:\n"
    "        from importlib.util import find_spec\n"
    "        available = find_spec('ergora.agents.mcp.server') is not None\n"
    "    except (ImportError, OSError):\n"
    "        available = False\n"
    "    if not available:\n"
    "        sys.exit('Antigravity task-mcp cannot load the stdio server inside Landlock. "
    "Install ergora[task-mcp] in the interpreter environment with a non-editable installation.')\n"
    "    raise SystemExit(subprocess.run(sys.argv[4:]).returncode)\n"
    "finally:\n"
    "    for target in (home, tmp):\n"
    "        try:\n"
    "            shutil.rmtree(target, ignore_errors=True)\n"
    "        except Exception:\n"
    "            pass\n"
)
def _workspace_task_notice(tools: list[str]) -> str:
    names = ", ".join(sorted("mcp_ergora_task_" + name for name in tools))
    return (
        f"Ergora workspace-task-mcp mode. You may inspect/edit files and run local shell, test, "
        f"and benchmark commands in the granted workspace directory, and use {names} for scoped "
        "read-only skills, instructions, and operator evidence (paginate bounded responses; never "
        "call built-in list_resources or read_resource). Remote git push and PR/MR merge commands are blocked."
    )


_AGY_WORKSPACE_EXEC_CODE = (
    "import os, shutil, subprocess, sys\n"
    "home, tmp = sys.argv[1:3]\n"
    "orig_home = os.environ.get('HOME')\n"
    "if orig_home and 'GIT_CONFIG_GLOBAL' not in os.environ:\n"
    "    gitconfig = os.path.join(orig_home, '.gitconfig')\n"
    "    if os.path.isfile(gitconfig):\n"
    "        os.environ['GIT_CONFIG_GLOBAL'] = gitconfig\n"
    "os.environ['HOME'] = home\n"
    "os.environ['XDG_CONFIG_HOME'] = os.path.join(home, '.config')\n"
    "os.environ['XDG_DATA_HOME'] = os.path.join(home, '.local', 'share')\n"
    "os.environ['XDG_STATE_HOME'] = os.path.join(home, '.local', 'state')\n"
    "try:\n"
    "    raise SystemExit(subprocess.run(sys.argv[3:], close_fds=False).returncode)\n"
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
_AGY_WORKSPACE_SCRATCH_PREFIX = "ergora-agy-ws-"


def _agy_session_settings(mode: str, task_tools: tuple[str, ...] | list[str] = ()) -> str:
    deny = ["command(*)", "write_file(*)", "write_file(/)", "read_url(*)", "download_url(*)", "execute_url(*)",
            "unsandboxed(*)", "read_file(*)", "read_file(/)"]
    permissions: dict = {"deny": deny}
    settings: dict = {"permissions": permissions}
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


def _agy_workspace_guard_hook_script(blocked_roots: tuple[Path, ...]) -> str:
    roots = [str(path.resolve()) for path in blocked_roots]
    return (
        "import json, os, re, sys\n"
        f"BLOCKED_ROOTS = {roots!r}\n"
        "WRITE_TOOLS = {'write_file', 'edit_file', 'write_to_file', 'replace_file_content', 'multi_replace_file_content'}\n"
        "PUSH_RE = re.compile(r'\\bgit\\b[^\\n;&|]*\\bpush\\b|\\b(?:gh|glab)\\b[^\\n;&|]*\\bmerge\\b')\n"
        "def _deny(reason):\n"
        "    print(json.dumps({'decision': 'deny', 'reason': reason}))\n"
        "    raise SystemExit(0)\n"
        "try:\n"
        "    payload = json.load(sys.stdin)\n"
        "except Exception:\n"
        "    payload = None\n"
        "tc = payload.get('toolCall') if isinstance(payload, dict) else None\n"
        "name = tc.get('name') if isinstance(tc, dict) else None\n"
        "args = (tc.get('args') or tc.get('parameters') or tc.get('input') or {}) if isinstance(tc, dict) else {}\n"
        "if not isinstance(args, dict):\n"
        "    args = {}\n"
        "if name == 'run_command':\n"
        "    cmd = str(args.get('CommandLine') or args.get('command') or '')\n"
        "    if PUSH_RE.search(cmd):\n"
        "        _deny('Irreversible remote git push or PR/MR merge is blocked by Ergora workspace guard')\n"
        "elif name in WRITE_TOOLS:\n"
        "    raw_path = args.get('Path') or args.get('TargetFile') or args.get('path')\n"
        "    if isinstance(raw_path, str) and raw_path.strip():\n"
        "        resolved = os.path.realpath(raw_path)\n"
        "        for root in BLOCKED_ROOTS:\n"
        "            if resolved == root or resolved.startswith(root + os.sep):\n"
        "                _deny('Direct writes to Ergora protocol or isolated auth directory are blocked')\n"
        "print(json.dumps({'decision': 'allow'}))\n"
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
    command = f"{shlex.quote(sys.executable)} -I -B {shlex.quote(str(hook_script))}"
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


def _stage_auth_file(host_cli_fd: int, source: Path, dest_dir: Path) -> None:
    filename = source.name
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_NOATIME", 0)
    try:
        src_fd = os.open(filename, flags, dir_fd=host_cli_fd)
    except FileNotFoundError:
        return
    except OSError as error:
        raise ValueError(f"Antigravity refuses non-regular auth entry: {filename}") from error
    try:
        st = os.fstat(src_fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _AGY_AUTH_MAX_BYTES:
            raise ValueError(f"Antigravity refuses invalid auth file: {filename}")
        with os.fdopen(src_fd, "rb", closefd=False) as stream:
            data = stream.read(_AGY_AUTH_MAX_BYTES + 1)
        if not data or st.st_nlink != 1 or len(data) != st.st_size:
            raise ValueError(f"Antigravity refuses invalid auth file: {filename}")
        fd = os.open(dest_dir / filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
        with os.fdopen(fd, "wb") as dest:
            dest.write(data)
    finally:
        os.close(src_fd)


def _stage_isolated_auth(iso_cli: Path) -> None:
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    host_gemini = Path.home() / ".gemini"
    try:
        host_gemini_fd = os.open(host_gemini, dir_flags)
    except OSError:
        return
    try:
        try:
            host_cli_fd = os.open("antigravity-cli", dir_flags, dir_fd=host_gemini_fd)
        except OSError:
            return
        try:
            host_cli = (host_gemini / "antigravity-cli").resolve()
            for filename in _AGY_AUTH_FILENAMES:
                _stage_auth_file(host_cli_fd, host_cli / filename, iso_cli)
        finally:
            os.close(host_cli_fd)
    finally:
        os.close(host_gemini_fd)


def _stage_isolated_agy_home(iso_home: Path, task_tools: list[str]) -> None:
    gemini = iso_home / ".gemini"
    cli = gemini / "antigravity-cli"
    config = gemini / "config"
    for directory in (iso_home, gemini, cli, config):
        directory.mkdir(mode=0o700)
    settings = {"enableTerminalSandbox": False, "toolPermission": "request-review"}
    _write_exclusive_text(cli / "settings.json", json.dumps(settings) + "\n")
    name = "ergora-task-mcp"
    hook = config / f"{name}-hook.py"
    reason = _AGY_HOOK_DENY_REASON.format(mode="task-mcp")
    _write_exclusive_text(hook, _agy_pre_tool_hook_script(_allowed_tools("task-mcp", task_tools), reason))
    _write_exclusive_text(config / "hooks.json", _agy_hook_config_json(f"{name}-allowlist", hook))


def _stage_workspace_agy_home(iso_home: Path, blocked_roots: tuple[Path, ...]) -> None:
    gemini = iso_home / ".gemini"
    cli = gemini / "antigravity-cli"
    config = gemini / "config"
    for directory in (iso_home, gemini, cli, config):
        directory.mkdir(mode=0o700)
    _write_exclusive_text(cli / "settings.json", json.dumps({"enableTerminalSandbox": False}) + "\n")
    hook = config / "ergora-workspace-guard-hook.py"
    _write_exclusive_text(hook, _agy_workspace_guard_hook_script((*blocked_roots, iso_home)))
    _write_exclusive_text(config / "hooks.json", _agy_hook_config_json("ergora-workspace-guard", hook))


def _workspace_scratch_prefix(protocol_root: Path) -> str:
    owner = protocol_root.stat()
    return f"{_AGY_WORKSPACE_SCRATCH_PREFIX}{owner.st_dev:x}-{owner.st_ino:x}-"


def _evidence_scratch_prefix(protocol_root: Path) -> str:
    # Bind the recoverable scratch name to the original invocation directory.
    owner = protocol_root.stat()
    return f"{_AGY_EVIDENCE_SCRATCH_PREFIX}{owner.st_dev:x}-{owner.st_ino:x}-"


def _resolve_isolated_executable(executable: str, ws_root: Path, protocol_root: Path) -> Path:
    is_bare = os.sep not in executable and not executable.startswith("~")
    if is_bare:
        located = shutil.which(executable)
        if not located:
            raise ValueError(f"Antigravity task-mcp executable could not be resolved: {executable!r}")
        resolved = Path(located).expanduser().resolve()
    else:
        try:
            expanded = Path(executable).expanduser()
        except (OSError, RuntimeError, ValueError) as error:
            raise ValueError(f"Antigravity task-mcp executable path is invalid: {executable!r}") from error
        resolved = (expanded if expanded.is_absolute() else ws_root / expanded).resolve()
    if not resolved.exists() or not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise ValueError(f"Antigravity task-mcp executable is not an existing executable file: {executable!r}")
    if resolved == protocol_root or resolved.is_relative_to(protocol_root):
        raise ValueError("Antigravity task-mcp executable must not reside inside the protocol directory")
    if is_bare and (resolved == ws_root or resolved.is_relative_to(ws_root)):
        raise ValueError("Antigravity task-mcp refuses bare executable resolved inside the working directory")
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
    if not scratch.is_absolute() or not scratch.name.startswith((_AGY_SCRATCH_PREFIX, _AGY_WORKSPACE_SCRATCH_PREFIX)):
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


def _recover_task_scratch(workspace: Path, protocol_root: Path) -> Path | None:
    scratch = workspace.parent
    if workspace.name == "runtime" and scratch.name.startswith(_evidence_scratch_prefix(protocol_root)):
        return scratch
    return None


_ACTIVE_GIT_PROXIES: dict[Path, GitObjectProxyServer] = {}
_ACTIVE_GIT_PROXIES_LOCK = threading.Lock()


def _register_git_proxy(protocol_root: Path, proxy: GitObjectProxyServer) -> None:
    with _ACTIVE_GIT_PROXIES_LOCK:
        previous = _ACTIVE_GIT_PROXIES.pop(protocol_root, None)
        _ACTIVE_GIT_PROXIES[protocol_root] = proxy
    if previous is not None:
        previous.close()


def _close_git_proxy(protocol_root: Path) -> None:
    with _ACTIVE_GIT_PROXIES_LOCK:
        proxy = _ACTIVE_GIT_PROXIES.pop(protocol_root, None)
    if proxy is not None:
        proxy.close()


def _remove_persisted_readonly_scratch(protocol_root: Path, cwd: Path) -> None:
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
            scratch = _recover_task_scratch(Path(workspace), protocol_root)
            if scratch is not None:
                _remove_readonly_scratch_dir(scratch, protocol_root, cwd, require_tempdir_parent=True)


def _cleanup_readonly_scratch(request: Invocation) -> None:
    protocol_root = request.protocol.resolve()
    try:
        _close_git_proxy(protocol_root)
    finally:
        _remove_persisted_readonly_scratch(protocol_root, request.cwd)


def _check_isolated_path_boundaries(ws_root: Path, protocol_root: Path, writable_paths: tuple[Path, ...]) -> None:
    if ws_root == protocol_root or ws_root.is_relative_to(protocol_root) or protocol_root.is_relative_to(ws_root):
        raise ValueError("Antigravity task-mcp working directory must not overlap with the protocol directory")
    home_root = Path.home().resolve()
    if ws_root == home_root or home_root.is_relative_to(ws_root):
        raise ValueError("Antigravity task-mcp working directory must not be or contain the user home directory")
    for writable in writable_paths:
        if ws_root == writable or ws_root.is_relative_to(writable) or writable.is_relative_to(ws_root):
            raise ValueError("Antigravity task-mcp working directory must not overlap with a writable runtime directory")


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
    repo_view = document.get("repo_view")
    if repo_view is not None:
        files.append(repo_manifest_path(repo_view))
        if repo_view.get("mode") == "git-objects":
            # Authenticate descriptor and verify zero worktree overlap; raw Git store dirs are
            # never added to Landlock readonly_paths (reads go through the host-confined proxy).
            verify_git_repo_store_grant(repo_view)
        else:
            root = Path(repo_view["root"])
            files.extend(check_input_path(root / relative_input_path(name), root) for name in repo_view.get("files", {}))
    for entry in document.get("packet_files", {}).values():
        root = Path(entry["root"])
        files.append(check_input_path(root / entry["git_object"], root))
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


def _read_workspace_scratch_path(protocol_root: Path, marker: Path) -> Path | None:
    if is_link(marker):
        return None
    try:
        raw = read_regular_bytes(marker, max_bytes=4096, reject_symlink_ancestors=True)
        saved = parse_json(raw.decode("utf-8"), "Antigravity workspace scratch", finite=True, bounded=True)
    except (OSError, ValueError, RecursionError):
        return None
    scratch_raw = saved.get("scratch") if isinstance(saved, dict) else None
    if not isinstance(scratch_raw, str):
        return None
    scratch = Path(scratch_raw)
    if not scratch.is_absolute() or not scratch.name.startswith(_workspace_scratch_prefix(protocol_root)):
        return None
    return scratch


def cleanup_workspace_scratch_dir(protocol: Path, cwd: Path | None = None) -> bool:
    """Remove an Antigravity workspace scratch HOME referenced by ``workspace-scratch.json`` and confirm removal."""
    if not protocol.exists() and not protocol.is_symlink():
        return True
    if is_link(protocol) or not protocol.is_dir():
        return False
    protocol_root = protocol.resolve()
    marker = protocol_root / "workspace-scratch.json"
    if not marker.exists() and not marker.is_symlink():
        return True
    scratch = _read_workspace_scratch_path(protocol_root, marker)
    if scratch is None:
        return False
    _remove_readonly_scratch_dir(scratch, protocol_root, cwd, require_tempdir_parent=True)
    if scratch.exists() or scratch.is_symlink():
        return False
    with suppress(OSError):
        marker.unlink(missing_ok=True)
    return not marker.exists() and not marker.is_symlink()


def _cleanup_workspace_scratch(request: Invocation) -> None:
    cleanup_workspace_scratch_dir(request.protocol, request.cwd)


def _start_git_object_proxy(
    document: dict,
    proxy_dir: Path | None,
    env: dict[str, str],
) -> tuple[GitObjectProxyServer | None, tuple[Path, ...]]:
    repo_view = document.get("repo_view")
    if proxy_dir is None or not isinstance(repo_view, dict):
        return None, ()
    protected_repo_dirs = resolve_repo_isolation_dirs(repo_view)
    if repo_view.get("mode") != "git-objects":
        return None, protected_repo_dirs
    proxy_sock_dir = proxy_dir / "git-proxy"
    proxy_sock_dir.mkdir(mode=0o700, exist_ok=False)
    proxy = GitObjectProxyServer(repo_view, proxy_sock_dir / "git-repo.sock")
    env[GIT_STORE_SOCKET_ENV] = str(proxy.socket_path)
    env[GIT_STORE_AUTH_ENV] = proxy.token
    return proxy, protected_repo_dirs


def _register_task_mcp(
    home: Path,
    server: dict | None,
    temporary: Path,
    *,
    register_readonly_agent: bool = True,
    proxy_dir: Path | None = None,
) -> tuple[list[Path], Path, list[Path], GitObjectProxyServer | None, tuple[Path, ...]]:
    scope, digest, audit = launch_scope(server)
    document = read_scope(scope, digest)
    limit = document.get("max_response_bytes")
    if limit is None or limit > _AGY_MAX_TASK_MCP_RESPONSE_BYTES:
        raise ValueError("Antigravity task-mcp requires max_response_bytes within CLI truncation ceiling")
    task_tools = document["tools"]
    files = _task_scope_files(scope, document)
    budgets = [scope.with_name(document["run_id"] + ".queries")] if document.get("external_artifacts") else []
    for budget in budgets:
        _require_real_directory(check_input_path(budget, scope.parent), "query budget")
    config = home / ".gemini/config"
    if server is None:
        raise RuntimeError("Task MCP server configuration is required")
    registration = {**server, "enabledTools": task_tools,
                    "tools": {tool: {"eager": True} for tool in task_tools}, "timeoutSeconds": 10}
    env: dict[str, str] = {}
    if budgets:
        # Stdio clients sanitize inherited environment. SQLite staging needs this private writable directory.
        env["TMPDIR"] = str(temporary)
    proxy, protected_repo_dirs = _start_git_object_proxy(document, proxy_dir, env)
    if env:
        registration["env"] = env
    try:
        _write_exclusive_text(config / "mcp_config.json", json.dumps({"mcpServers": {"ergora_task": registration}}) + "\n")
        if register_readonly_agent:
            # agy discovers global agents in its config directory.
            agents = config / "agents"
            agents.mkdir(mode=0o700)
            _write_exclusive_text(agents / f"{_AGY_TASK_AGENT}.md", _AGY_TASK_AGENT_DEFINITION.format(notice=_task_notice(task_tools)))
            (config.parent / "agents").symlink_to("config/agents", target_is_directory=True)
    except BaseException:
        if proxy is not None:
            proxy.close()
        raise
    return files, audit, budgets, proxy, protected_repo_dirs


_MOUNTINFO_OCTAL_BYTES_RE = re.compile(rb"\\([0-7]{3})")


def _unescape_mountinfo_bytes(raw: bytes) -> str:
    unescaped = _MOUNTINFO_OCTAL_BYTES_RE.sub(lambda match: bytes([int(match.group(1), 8)]), raw)
    return os.fsdecode(unescaped)


def _parse_mountinfo_entries(raw: str | bytes) -> list[tuple[tuple[int, int], PurePosixPath, PurePosixPath]]:
    raw_bytes = os.fsencode(raw) if isinstance(raw, str) else raw
    entries: list[tuple[tuple[int, int], PurePosixPath, PurePosixPath]] = []
    for line in raw_bytes.split(b"\n"):
        left, sep, _right = line.partition(b" - ")
        if not sep:
            continue
        fields = left.split(b" ")
        if len(fields) < 5 or b":" not in fields[2]:
            continue
        maj_s, min_s = fields[2].split(b":", 1)
        try:
            dev = (int(maj_s), int(min_s))
        except ValueError:
            continue
        sb_root = PurePosixPath(_unescape_mountinfo_bytes(fields[3]))
        mount_point = PurePosixPath(_unescape_mountinfo_bytes(fields[4]))
        entries.append((dev, sb_root, mount_point))
    return entries


def _read_mountinfo() -> list[tuple[tuple[int, int], PurePosixPath, PurePosixPath]]:
    if sys.platform != "linux":
        return []
    try:
        raw = Path("/proc/self/mountinfo").read_bytes()
    except OSError as error:
        raise ValueError("Unable to verify mount namespace isolation for Landlock grants") from error
    return _parse_mountinfo_entries(raw)


def _superblock_location(
    resolved: Path,
    mounts: list[tuple[tuple[int, int], PurePosixPath, PurePosixPath]],
) -> tuple[tuple[int, int], PurePosixPath] | None:
    target = PurePosixPath(resolved.as_posix())
    best: tuple[int, tuple[int, int], PurePosixPath, PurePosixPath] | None = None
    for dev, sb_root, mount_point in mounts:
        if target == mount_point or target.is_relative_to(mount_point):
            depth = len(mount_point.parts)
            if best is None or depth >= best[0]:
                best = (depth, dev, sb_root, mount_point)
    if best is None:
        return None
    _, dev, sb_root, mount_point = best
    rel = target.relative_to(mount_point)
    return dev, (sb_root if rel == PurePosixPath(".") else sb_root / rel)


def _sb_paths_overlap(
    grant_dev: tuple[int, int],
    grant_sb: PurePosixPath,
    store_sbs: list[tuple[tuple[int, int], PurePosixPath]],
    *,
    is_dir: bool,
) -> bool:
    for store_dev, store_sb in store_sbs:
        if grant_dev != store_dev:
            continue
        if grant_sb == store_sb or grant_sb.is_relative_to(store_sb) or (is_dir and store_sb.is_relative_to(grant_sb)):
            return True
    return False


def _check_mountinfo_overlap(
    resolved: Path,
    *,
    is_dir: bool,
    mounts: list[tuple[tuple[int, int], PurePosixPath, PurePosixPath]],
    store_sbs: list[tuple[tuple[int, int], PurePosixPath]],
) -> None:
    if not mounts or not store_sbs:
        return
    if (grant_loc := _superblock_location(resolved, mounts)) is not None and _sb_paths_overlap(
        grant_loc[0], grant_loc[1], store_sbs, is_dir=is_dir,
    ):
        raise ValueError("Landlock grant overlaps raw Git metadata or source repository directory")
    if is_dir:
        grant_posix = PurePosixPath(resolved.as_posix())
        for m_dev, m_root, m_point in mounts:
            if m_point.is_relative_to(grant_posix) and _sb_paths_overlap(m_dev, m_root, store_sbs, is_dir=True):
                raise ValueError("Landlock grant overlaps raw Git metadata or source repository directory")


def _collect_store_isolation_sets(
    store_dirs: tuple[Path, ...],
    mounts: list[tuple[tuple[int, int], PurePosixPath, PurePosixPath]],
) -> tuple[list[tuple[tuple[int, int], PurePosixPath]], set[tuple[int, int]], set[tuple[int, int]], set[int]]:
    store_sbs: list[tuple[tuple[int, int], PurePosixPath]] = []
    store_inodes: set[tuple[int, int]] = set()
    store_ancestor_inodes: set[tuple[int, int]] = set()
    store_devs: set[int] = set()
    for store in store_dirs:
        if (loc := _superblock_location(store, mounts)) is not None:
            store_sbs.append(loc)
        store_posix = PurePosixPath(store.as_posix())
        for m_dev, m_root, m_point in mounts:
            if m_point != store_posix and m_point.is_relative_to(store_posix):
                store_sbs.append((m_dev, m_root))
                with suppress(OSError):
                    mst = Path(m_point.as_posix()).stat()
                    store_inodes.add((mst.st_dev, mst.st_ino))
                    store_devs.add(mst.st_dev)
        with suppress(OSError):
            st = store.stat()
            store_inodes.add((st.st_dev, st.st_ino))
            store_devs.add(st.st_dev)
            for anc in (store, *store.parents):
                with suppress(OSError):
                    ast = anc.stat()
                    store_ancestor_inodes.add((ast.st_dev, ast.st_ino))
    return store_sbs, store_inodes, store_ancestor_inodes, store_devs


def _scan_hardlink_entry(
    entry: os.DirEntry[str],
    sets: tuple[set[int], set[tuple[int, int]] | None, set[tuple[int, int]] | None],
    walk: tuple[set[tuple[int, int]], list[Path], set[tuple[int, int]]],
) -> None:
    target_devs, match_inodes, store_dir_inodes = sets
    visited, stack, found = walk
    try:
        st = entry.stat(follow_symlinks=False)
    except FileNotFoundError:
        return
    except OSError as error:
        raise ValueError("Unable to verify hard-link isolation for Landlock grants") from error
    key = (st.st_dev, st.st_ino)
    if stat.S_ISDIR(st.st_mode):
        if store_dir_inodes is not None and key in store_dir_inodes:
            raise ValueError("Landlock grant overlaps raw Git metadata or source repository directory")
        if key not in visited:
            visited.add(key)
            stack.append(Path(entry.path))
        return
    if stat.S_ISREG(st.st_mode) and st.st_nlink > 1 and st.st_dev in target_devs:
        if match_inodes is not None and key in match_inodes:
            raise ValueError(
                "Landlock grant exposes a hard link to raw Git metadata or source repository directory"
            )
        found.add(key)


def _walk_hardlink_inodes(
    root: Path,
    *,
    target_devs: set[int],
    match_inodes: set[tuple[int, int]] | None = None,
    store_dir_inodes: set[tuple[int, int]] | None = None,
    visited: set[tuple[int, int]] | None = None,
) -> set[tuple[int, int]]:
    found: set[tuple[int, int]] = set()
    try:
        root_st = root.lstat()
    except OSError:
        return found
    if not stat.S_ISDIR(root_st.st_mode):
        if stat.S_ISREG(root_st.st_mode) and root_st.st_nlink > 1 and root_st.st_dev in target_devs:
            key = (root_st.st_dev, root_st.st_ino)
            if match_inodes is not None and key in match_inodes:
                raise ValueError("Landlock grant exposes a hard link to raw Git metadata or source repository directory")
            found.add(key)
        return found
    root_key = (root_st.st_dev, root_st.st_ino)
    seen = visited if visited is not None else set()
    if root_key in seen:
        return found
    seen.add(root_key)
    stack: list[Path] = [root]
    sets = (target_devs, match_inodes, store_dir_inodes)
    walk = (seen, stack, found)
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                entries = list(it)
        except FileNotFoundError:
            continue
        except OSError as error:
            raise ValueError("Unable to verify hard-link isolation for Landlock grants") from error
        for entry in entries:
            _scan_hardlink_entry(entry, sets, walk)
    return found


def _minimal_non_overlapping_roots(dirs: tuple[Path, ...]) -> list[Path]:
    ordered = sorted(dict.fromkeys(dirs), key=lambda item: (len(item.parts), str(item)))
    minimal: list[Path] = []
    for candidate in ordered:
        if any(candidate == parent or candidate.is_relative_to(parent) for parent in minimal):
            continue
        minimal.append(candidate)
    return minimal


def _check_hardlink_overlap(
    store_dirs: tuple[Path, ...],
    resolved_grants: list[tuple[Path, bool]],
    *,
    store_devs: set[int],
    store_inodes: set[tuple[int, int]],
    skip_hardlink_walk: frozenset[Path],
) -> None:
    if not store_devs:
        return
    grant_hardlinks: set[tuple[int, int]] = set()
    grant_visited: set[tuple[int, int]] = set()
    for resolved, is_dir in resolved_grants:
        if is_dir and resolved in skip_hardlink_walk:
            continue
        grant_hardlinks.update(
            _walk_hardlink_inodes(
                resolved, target_devs=store_devs, store_dir_inodes=store_inodes, visited=grant_visited,
            ),
        )
    if not grant_hardlinks:
        return
    store_visited: set[tuple[int, int]] = set()
    for store in _minimal_non_overlapping_roots(store_dirs):
        _walk_hardlink_inodes(
            store, target_devs=store_devs, match_inodes=grant_hardlinks, visited=store_visited,
        )


def _check_grant_inode_overlap(
    resolved: Path,
    *,
    is_dir: bool,
    store_inodes: set[tuple[int, int]],
    store_ancestor_inodes: set[tuple[int, int]],
) -> None:
    with suppress(OSError):
        gst = resolved.stat()
        if is_dir and (gst.st_dev, gst.st_ino) in store_ancestor_inodes:
            raise ValueError("Landlock grant overlaps raw Git metadata or source repository directory")
    for anc in (resolved, *resolved.parents):
        with suppress(OSError):
            ast = anc.stat()
            if (ast.st_dev, ast.st_ino) in store_inodes:
                raise ValueError("Landlock grant overlaps raw Git metadata or source repository directory")


def _check_landlock_excludes_git_store(
    store_dirs: tuple[Path, ...],
    grants: list[Path | str],
    *,
    skip_hardlink_walk: frozenset[Path] = frozenset(),
) -> None:
    mounts = _read_mountinfo()
    store_sbs, store_inodes, store_ancestor_inodes, store_devs = _collect_store_isolation_sets(store_dirs, mounts)
    resolved_grants: list[tuple[Path, bool]] = []
    for raw_grant in grants:
        grant = Path(raw_grant)
        if not grant.exists():
            continue
        resolved = grant.resolve()
        is_dir = resolved.is_dir()
        if any(
            resolved == store or resolved.is_relative_to(store) or (is_dir and store.is_relative_to(resolved))
            for store in store_dirs
        ):
            raise ValueError("Landlock grant overlaps raw Git metadata or source repository directory")
        _check_mountinfo_overlap(resolved, is_dir=is_dir, mounts=mounts, store_sbs=store_sbs)
        _check_grant_inode_overlap(
            resolved, is_dir=is_dir, store_inodes=store_inodes, store_ancestor_inodes=store_ancestor_inodes,
        )
        resolved_grants.append((resolved, is_dir))
    _check_hardlink_overlap(
        store_dirs,
        resolved_grants,
        store_devs=store_devs,
        store_inodes=store_inodes,
        skip_hardlink_walk=skip_hardlink_walk,
    )


_IMMUTABLE_OS_ROOTS = ("/usr", "/bin", "/lib", "/lib64", "/etc", "/proc", "/dev")


def _root_owned_os_roots() -> frozenset[Path]:
    roots: set[Path] = set()
    for raw in _IMMUTABLE_OS_ROOTS:
        path = Path(raw)
        with suppress(OSError):
            resolved = path.resolve(strict=True)
            st = resolved.stat()
            if st.st_uid == 0 and (st.st_mode & 0o022) == 0:
                roots.add(resolved)
    return frozenset(roots)


def _task_mcp_landlock(
    request: Invocation, runtime: Path, home: Path, readonly: list[Path], rollback: ExitStack,
) -> tuple[landlock.LandlockPolicy, GitObjectProxyServer | None]:
    files, audit, budgets, proxy, protected_repo_dirs = _register_task_mcp(
        home, request.task_mcp, runtime / "tmp", proxy_dir=runtime,
    )
    if proxy is not None:
        rollback.callback(proxy.close)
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
    readonly_grants: list[Path] = [*readonly, home, *files, *(Path(path) for path in system if Path(path).exists())]
    writable_grants: list[Path | str] = [*mutable, *budgets, audit, "/dev/null"]
    policy = landlock.build_policy(
        "landlock-workspace", workspace=runtime, include_system_defaults=False,
        extra_readonly_paths=readonly_grants,
        extra_writable_paths=writable_grants,
    )
    if protected_repo_dirs:
        effective_grants: list[Path | str] = [
            *([policy.workspace] if policy.workspace is not None else ()),
            *policy.readonly_paths,
            *policy.writable_paths,
        ]
        # Never exempt user-owned environments (such as sys.prefix virtualenvs) from hard-link walks.
        _check_landlock_excludes_git_store(
            protected_repo_dirs, effective_grants, skip_hardlink_walk=_root_owned_os_roots(),
        )
    return policy, proxy


def _check_scratch_location(scratch: Path, protocol: Path, *, cwd: Path | None = None) -> None:
    same_storage = protocol.parent != Path("/tmp").resolve() and scratch.parent == protocol.parent
    if scratch.is_relative_to(protocol) or protocol.is_relative_to(scratch) or same_storage:
        raise ValueError("Antigravity scratch directory must not overlap with the protocol directory")
    if cwd is not None and (scratch == cwd or scratch.is_relative_to(cwd) or cwd.is_relative_to(scratch)):
        raise ValueError("Antigravity scratch directory must not overlap with the workspace directory")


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


class AntigravityBackend(headless.HeadlessCliBackend):
    default_executable = "agy"
    invocation_modes = ("native", "text-only", "task-mcp", "workspace-task-mcp")
    guidance = ("Sign in interactively with agy before a headless call.",
                "The native sandbox is requested and requires host namespace support. Check actual edits and test results.")

    telemetry_artifact = "stdout.txt"
    telemetry_byte_limit = _AGY_MAX_TRANSCRIPT_BYTES
    progress_event_key = "event"
    progress_events = ("init", "step_update", "result")

    @staticmethod
    def provider_metrics(raw: bytes) -> ProviderMetrics:
        events = [e for e in provider_events(raw) if e.get("event") in ("init", "result")]
        if not any(event.get("event") == "result" for event in events):
            if len(events) > 1:
                raise ValueError("Antigravity telemetry has multiple init events")
            if events and not events[0].get("conversation_id"):
                raise ValueError("Antigravity telemetry init lacks conversation_id")
            model = unique_model((fields(events[0].get("init")).get("model"),)) if events else None
            return ProviderMetrics(model)
        opening, terminal = headless.headless_turn(events, "event", "init", "result")
        result = fields(terminal.get("result"))
        if not opening.get("conversation_id") or result.get("conversation_id") != opening["conversation_id"]:
            raise ValueError("Antigravity telemetry belongs to an unknown conversation")
        model = unique_model((fields(opening.get("init")).get("model"), result.get("model")))
        usage = fields(result.get("usage"))
        return ProviderMetrics(model, TokenUsage(token(usage.get("input_tokens")), token(usage.get("cache_read_tokens")),
            token(usage.get("output_tokens")), False if usage else None), token(usage.get("total_tokens")),
            cache_write_tokens=usage.get("cache_write_tokens"), total_excludes_cache=True)

    def __init__(self, binding: dict, options: dict | None = None) -> None:
        super().__init__(binding, options or {})
        self._readonly_scratches: dict[Path, Path] = {}

    def check_invocation(self) -> None:
        super().check_invocation()
        self._model_and_effort()

    def check_mode(self, mode: str) -> None:
        super().check_mode(mode)
        if mode == "task-mcp":
            if sys.platform != "linux":
                raise ValueError("Antigravity CLI task-mcp mode requires Linux or WSL2")
            probe = landlock.probe_landlock()
            if not probe.supported:
                raise ValueError(f"Antigravity CLI task-mcp mode requires Linux Landlock LSM: {probe.reason}")
        elif mode == "workspace-task-mcp" and sys.platform != "linux":
            raise ValueError("Antigravity CLI workspace-task-mcp mode requires Linux or WSL2")

    def max_prompt_bytes(self, mode: str) -> int | None:
        if mode in ("text-only", "task-mcp", "workspace-task-mcp"):
            return _AGY_MAX_RESTRICTED_PROMPT_BYTES
        return None

    def max_task_mcp_response_bytes(self) -> int | None:
        return _AGY_MAX_TASK_MCP_RESPONSE_BYTES

    @staticmethod
    def _intact_read_output_digest(event: dict) -> str | None:
        if event.get("event") != "step_update":
            return None
        step = event.get("step_update")
        if (not isinstance(step, dict) or step.get("step_type") != "tool"
                or step.get("state") != "DONE" or step.get("tool_name") != "mcp_ergora_task_read"):
            return None
        tool_info = step.get("tool_info")
        payload_text = (tool_info.get("output")
                        if isinstance(tool_info, dict) and tool_info.get("error") is None
                        and tool_info.get("name") in (None, "mcp_ergora_task_read")
                        else None)
        if not isinstance(payload_text, str):
            return None
        try:
            parsed = parse_json(payload_text, "Antigravity tool output", finite=True, bounded=True)
        except (ValueError, RecursionError):
            return None
        return canonical_sha256(parsed) if isinstance(parsed, dict) else None

    @staticmethod
    def _check_event_conversation(event: dict, identity: str) -> None:
        if (top_cid := event.get("conversation_id")) is not None and top_cid != identity:
            raise ValueError("Antigravity event belongs to an unknown conversation")
        if event.get("event") == "step_update":
            step = event.get("step_update")
            step_cid = step.get("conversation_id") if isinstance(step, dict) else None
            if step_cid is not None and step_cid != identity:
                raise ValueError("Antigravity step_update belongs to an unknown conversation")

    @classmethod
    def native_read_output_digests(cls, output: Path, *, interrupted: bool = False,
                                   expected_sha256: str | None = None) -> frozenset[str]:
        """Collect canonical digests of intact DONE mcp_ergora_task_read outputs from stdout.txt."""
        try:
            events = headless.transcript_events(output, _AGY_MAX_TRANSCRIPT_BYTES, interrupted=interrupted, expected_sha256=expected_sha256)
        except (OSError, ValueError, RecursionError) as error:
            raise ValueError("Antigravity native read transcript is missing or invalid") from error
        if interrupted and not any(e.get("event") in ("init", "result") for e in events):
            return frozenset()
        opening, terminal = headless.headless_turn(events, "event", "init", "result", interrupted=interrupted)
        identity = opening.get("conversation_id")
        result = terminal.get("result")
        if (not isinstance(identity, str) or not identity
                or (terminal and (not isinstance(result, dict) or result.get("conversation_id") != identity))
                or (not interrupted and (not isinstance(result, dict) or result.get("status") != "SUCCESS"))):
            raise ValueError("Antigravity transcript lacks a valid completed conversation")
        for event in events:
            cls._check_event_conversation(event, identity)
        turn = events[events.index(opening) + 1:events.index(terminal) if terminal else None]
        return frozenset(digest for event in turn if (digest := cls._intact_read_output_digest(event)))

    def delivered_task_mcp_read_digests(self, output: Path, scope: dict, *, interrupted: bool = False,
                                        expected_sha256: str | None = None) -> frozenset[str] | None:
        if "max_response_bytes" not in scope:
            return None
        return self.native_read_output_digests(output, interrupted=interrupted, expected_sha256=expected_sha256)

    def task_prompt_framing_bytes(self, mode: str, tools: list[str]) -> int:
        notice = _workspace_task_notice if mode == "workspace-task-mcp" else _task_notice
        return len(notice(tools).encode()) + 2

    def check_prompt_size(self, mode: str, prompt_bytes: int) -> None:
        limit = self.max_prompt_bytes(mode)
        if limit is not None and prompt_bytes > limit:
            raise ValueError(
                f"Antigravity {mode} compiled prompt is {prompt_bytes:,} UTF-8 bytes, exceeding its "
                f"{limit:,}-byte limit. The agy 1.5.22 CLI truncates user text "
                "at 192,000 bytes after adding native framing. Reduce optional context and reprepare the input "
                "or explicitly select an authorized backend that can carry the complete input."
            )

    def composition_policy(self, mode: str) -> dict:
        if mode == "task-mcp":
            return self._task_mcp_policy()
        if mode == "workspace-task-mcp":
            return self._workspace_task_mcp_policy()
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
    def _workspace_task_mcp_policy() -> dict:
        if sys.platform != "linux":
            raise ValueError("Antigravity CLI workspace-task-mcp mode requires Linux or WSL2")
        policy = restricted_policy(
            "task-mcp",
            ["read_file", "edit_file", "write_file", "run_command", "finish"],
            "Native Antigravity CLI authentication staged into isolated per-call HOME; not checked",
            {
                "status": "advisory",
                "requested": "trusted-workspace",
                "effective": "trusted-workspace",
                "scope": (
                    "Explicit trusted current-user workspace execution; no inter-agent OS filesystem or egress isolation. "
                    "Advisory PreToolUse guard denies obvious remote git push/merge and protocol/auth writes."
                ),
            },
        )
        policy.update(
            mode="workspace-task-mcp",
            ambient_configuration=(
                "An isolated per-call HOME contains read-only auth copies, one eager ergora_task stdio server, "
                "enableTerminalSandbox=false, and an advisory PreToolUse guard. Slash commands are disabled."
            ),
            model_tools="native workspace file/shell tools alongside scoped ergora_task MCP tools and advisory PreToolUse guard",
            resources="complete inherited material and fixed Skill/evidence resources via ergora_task plus granted workspace directory",
            native_errors="A non-SUCCESS status or invalid stream transcript rejects this call without an implicit retry.",
        )
        policy["capabilities"].update(
            workspace_read={"status": "advisory", "effective": "granted workspace directory; current user can access local paths"},
            write={"status": "advisory", "effective": "granted workspace directory; host captures verified post-run git diff and receipts"},
            shell={"status": "enforced", "effective": True},
            tool_network_origins={
                "status": "advisory",
                "effective": "no model network origins authorized; shell egress is not isolated (PreToolUse guard is advisory only)",
            },
        )
        return policy

    @staticmethod
    def _task_mcp_policy() -> dict:
        probe = landlock.probe_landlock()
        sandbox_status = "enforced" if probe.supported else "unsupported"
        sandbox_scope = ("Linux Landlock grants read access to system and runtime files, the isolated HOME, "
                         "empty cwd and frozen resources. Writes are limited to private runtime state, "
                         "the native receipt and /dev/null. Inference networking remains available.")
        ambient = ('An isolated HOME contains read-only auth copies, one eager ergora_task stdio server '
                   'and a custom primary agent with tools: ["finish"]. Slash commands are disabled. '
                   'Session-only --settings grants only the frozen MCP operations '
                   'and denies host commands, file access, URL tools and unsandboxed execution.')
        model_tools = ("Only scoped ergora_task tools and native finish pass the exact-name PreToolUse allowlist. "
                       "agy also declares manage_task, list_resources and read_resource. The native "
                       "MCP audit records server discovery, resource reads and process closure. "
                       "The hook denies disallowed tools before execution. The stream audit rejects any "
                       "disallowed tool step lacking a matching PreToolUse hook denial.")
        policy = restricted_policy(
            "task-mcp", ["finish"],
            "Native Antigravity CLI authentication staged into isolated per-call HOME; not checked",
            {"status": sandbox_status, "requested": "landlock-task-mcp",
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
        if not probe.supported:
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

    def _prepare_task_mcp(self, request: Invocation, argv: list[str]) -> list[str]:
        self.check_mode(request.mode)
        cwd = _require_real_directory(request.cwd, "task-mcp working directory")
        protocol = _require_real_directory(request.protocol, "task-mcp protocol directory")
        _check_isolated_path_boundaries(cwd, protocol, ())
        if any(cwd.iterdir()):
            raise ValueError("Antigravity task-mcp requires an empty isolated working directory")
        executable = _resolve_isolated_executable(self.executable(), cwd, protocol)
        if landlock.__file__ is None:
            raise ValueError("Antigravity task-mcp requires a file-backed Landlock launcher module")
        policy_file = protocol / "landlock-readonly.json"
        prefix = _evidence_scratch_prefix(protocol)
        with ExitStack() as rollback:
            scratch = Path(tempfile.mkdtemp(prefix=prefix)).resolve()
            rollback.callback(_rmtree_readonly_scratch, scratch)
            _check_scratch_location(scratch, protocol, cwd=cwd)
            runtime = scratch / "runtime"
            runtime.mkdir(mode=0o700, exist_ok=True)
            home = scratch / "home"
            tmp = runtime / "tmp"
            tmp.mkdir(mode=0o700)
            _stage_isolated_agy_home(home, request.task_tools)
            readonly = [cwd, executable]
            cli = home / ".gemini/antigravity-cli"
            policy, proxy = _task_mcp_landlock(request, runtime, home, readonly, rollback)
            argv.extend(("--log-file", str(tmp / "cli.log")))
            _check_isolated_path_boundaries(cwd, protocol, policy.writable_paths)
            policy_text = json.dumps(policy.to_dict(), indent=2, sort_keys=True) + "\n"
            if len(policy_text.encode()) > _AGY_MAX_LANDLOCK_POLICY_BYTES:
                raise ValueError("Antigravity filesystem grants exceed the recovery policy limit")
            _write_exclusive_text(policy_file, policy_text)
            rollback.callback(policy_file.unlink, missing_ok=True)
            # Publish the original cleanup locator before copying credentials.
            _stage_isolated_auth(cli)
            self._readonly_scratches[protocol] = scratch
            if proxy is not None:
                _register_git_proxy(protocol, proxy)
            rollback.pop_all()
        return [
            sys.executable, "-I", "-B", str(Path(landlock.__file__).resolve()), "--policy-json", str(policy_file), "--",
            sys.executable, "-I", "-B", "-c", _AGY_ISOLATED_EXEC_CODE, str(home), str(tmp), request.mode, str(executable),
            *argv[1:],
        ]

    def _prepare_workspace_task_mcp(self, request: Invocation, argv: list[str]) -> list[str]:
        self.check_mode(request.mode)
        cwd = _require_real_directory(request.cwd, "workspace-task-mcp working directory")
        protocol = _require_real_directory(request.protocol, "workspace-task-mcp protocol directory")
        _check_isolated_path_boundaries(cwd, protocol, ())
        executable = _resolve_isolated_executable(self.executable(), cwd, protocol)
        marker = protocol / "workspace-scratch.json"
        prefix = _workspace_scratch_prefix(protocol)
        with ExitStack() as rollback:
            scratch = Path(tempfile.mkdtemp(prefix=prefix)).resolve()
            rollback.callback(_rmtree_readonly_scratch, scratch)
            _check_scratch_location(scratch, protocol, cwd=cwd)
            runtime = scratch / "runtime"
            runtime.mkdir(mode=0o700, exist_ok=True)
            tmp = runtime / "tmp"
            tmp.mkdir(mode=0o700)
            home = scratch / "home"
            _stage_workspace_agy_home(home, (protocol, protocol.parent))
            _register_task_mcp(home, request.task_mcp, tmp, register_readonly_agent=False)
            _write_exclusive_text(marker, json.dumps({"scratch": str(scratch)}) + "\n")
            rollback.callback(marker.unlink, missing_ok=True)
            _stage_isolated_auth(home / ".gemini/antigravity-cli")
            self._readonly_scratches[protocol] = scratch
            rollback.pop_all()
        argv.extend(("--log-file", str(tmp / "cli.log")))
        return [
            sys.executable, "-I", "-B", "-c", _AGY_WORKSPACE_EXEC_CODE, str(home), str(tmp),
            str(executable), *argv[1:],
        ]

    def _mode_argv_and_prompt(self, request: Invocation, argv: list[str]) -> tuple[list[str], str]:
        prompt = request.prompt
        if request.mode == "text-only":
            self._install_text_only_hook(request)
            notice = _AGY_TEXT_ONLY_NOTICE
            if request.schema is not None:
                notice += " Return the final response as JSON matching the supplied schema."
            return argv, f"{notice}\n\n{prompt}"
        if request.mode == "task-mcp":
            return self._prepare_task_mcp(request, argv), f"{_task_notice(request.task_tools)}\n\n{prompt}"
        if request.mode == "workspace-task-mcp":
            return self._prepare_workspace_task_mcp(request, argv), f"{_workspace_task_notice(request.task_tools)}\n\n{prompt}"
        return argv, prompt

    def command(self, request: Invocation) -> tuple[list[str], str]:
        model, effort = self._model_and_effort()
        self.check_prompt_size(request.mode, len(request.prompt.encode("utf-8")))
        argv = [self.executable(), "--input-format", "stream-json", "--output-format", "stream-json"]
        if request.mode not in ("task-mcp", "workspace-task-mcp"):
            argv.append("--sandbox")
        if request.mode == "workspace-task-mcp":
            argv.extend(("--dangerously-skip-permissions", "--disable-slash-commands"))
        elif request.mode != "native":
            argv.extend(("--disable-slash-commands", "--settings", _agy_session_settings(request.mode, request.task_tools)))
        if request.mode == "task-mcp":
            argv.extend(("--agent", _AGY_TASK_AGENT))
        if model is not None:
            argv.append(f"--model={model}")
        if effort is not None and (model is None or components.antigravity_model_effort_info(model) is None):
            argv.extend(("--effort", effort))
        if request.schema is not None:
            argv.extend(("--json-schema", json.dumps(request.schema)))
        argv, prompt = self._mode_argv_and_prompt(request, argv)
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
        restricted = request.mode in ("text-only", "task-mcp")
        if restricted and step_type not in allowed_steps:
            raise ValueError(f"Antigravity {request.mode} call executed disallowed step: {step_type}")
        if tool_audit is not None:
            tool_audit.observe(step)
        if restricted and step_type != "tool" and (step.get("tool_name") is not None or step.get("tool_info") is not None):
            raise ValueError(f"Antigravity {request.mode} non-tool step carried unexpected tool metadata")
        return step_type

    @classmethod
    def _audit_steps(cls, events: list[dict], identity: str, request: Invocation) -> list[str]:
        restricted = request.mode in ("text-only", "task-mcp")
        tool_audit = ReadonlyToolAudit(request.mode, request.task_tools) if request.mode == "task-mcp" else None
        allowed_steps = _AGY_TASK_MCP_STEP_TYPES if request.mode == "task-mcp" else _AGY_TEXT_ONLY_STEP_TYPES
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
        if request.mode not in ("task-mcp", "workspace-task-mcp"):
            return
        protocol_root = request.protocol.resolve()
        try:
            _close_git_proxy(protocol_root)
        finally:
            tracked = self._readonly_scratches.pop(protocol_root, None)
            if tracked is not None:
                _remove_readonly_scratch_dir(tracked, protocol_root, request.cwd)
            if request.mode == "task-mcp":
                _cleanup_readonly_scratch(request)
            else:
                _cleanup_workspace_scratch(request)

    @classmethod
    def _terminal(cls, output: Path, request: Invocation) -> dict:
        if request.mode == "task-mcp":
            _cleanup_readonly_scratch(request)
        elif request.mode == "workspace-task-mcp" and not cleanup_workspace_scratch_dir(request.protocol, request.cwd):
            raise ValueError("Antigravity workspace scratch HOME cleanup is unconfirmed")
        events = list(headless.read_events(output))
        opening, terminal = headless.headless_turn(events, "event", "init", "result")
        init = opening.get("init")
        if not isinstance(init, dict):
            raise ValueError("Antigravity did not report invocation settings")
        headless.check_headless_cwd(init.get("cwd"), request.cwd)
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

    @staticmethod
    def _non_terminal_error_record(event: dict[str, Any]) -> dict[str, Any] | None:
        kind = event.get("event")
        if kind == "error":
            return event
        if kind == "step_update":
            step = event.get("step_update")
            if isinstance(step, dict) and step.get("step_type") == "error_message":
                return step
        return None

    def provider_terminal_error_records(self, output: Path, request: Invocation) -> list[dict[str, Any]]:
        del request
        raw = read_bounded_tail(output / "stdout.txt")
        if not raw:
            return []
        errors = [
            event["result"]
            for event in iter_json_lines(raw)
            if event.get("event") == "result"
            and isinstance(event.get("result"), dict)
            and event["result"].get("status") != "SUCCESS"
        ]
        return [errors[-1]] if errors and has_diagnostic_payload(errors[-1]) else []

    def provider_error_records(self, output: Path, request: Invocation) -> list[dict[str, Any]]:
        del request
        raw = read_bounded_tail(output / "stdout.txt")
        if not raw:
            return []
        records: list[dict[str, Any]] = []
        for event in iter_json_lines(raw):
            record = self._non_terminal_error_record(event)
            if record is not None:
                records.append(record)
        return records

    def provider_completed_turn(self, output: Path, request: Invocation) -> bool:
        del request
        raw = read_bounded_tail(output / "stdout.txt")
        if not raw:
            return False
        results = [
            event["result"]
            for event in iter_json_lines(raw)
            if event.get("event") == "result" and isinstance(event.get("result"), dict)
        ]
        return bool(results) and results[-1].get("status") == "SUCCESS"
