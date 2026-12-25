"""Stdlib-only reproducible wheel build and verified local/SSH deployment helper.

Transport contract for ``--ssh``:
- Requires OpenSSH ``ssh`` and SFTP-mode ``scp`` (default in OpenSSH 9+).
- All remote shell commands use ``shlex.quote`` and pass multi-line scripts over ``stdin`` to ``bash -s``.
- Remote paths reject NUL bytes, newlines, and control characters; spaces are supported.
- Remote uploads stage into a unique private ``mktemp -d`` directory (mode 0700), verify the
  pre-upload SHA-256 against the exact staged file before installation, verify isolated
  site-packages origin and wheel RECORD integrity before installing presets, and clean up the
  staging directory on exit.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
_EXTRAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._,-]*$")
_SSH_TARGET_RE = re.compile(r"^[A-Za-z0-9._@:-]+$")

Runner = Callable[..., subprocess.CompletedProcess[str]]

_MULTI_NLINK_PROBE = (
    "import os, pathlib, sys, sysconfig\n"
    "roots = []\n"
    "for key in ('purelib', 'platlib'):\n"
    "    value = sysconfig.get_path(key)\n"
    "    if value:\n"
    "        resolved = pathlib.Path(value).resolve()\n"
    "        if resolved not in roots and resolved.is_dir():\n"
    "            roots.append(resolved)\n"
    "if not roots:\n"
    "    raise RuntimeError('No site-packages directories found for MULTI_NLINK check')\n"
    "def _on_error(err):\n"
    "    raise err\n"
    "multi = 0\n"
    "for base in roots:\n"
    "    for dirpath, _dirs, files in os.walk(base, onerror=_on_error):\n"
    "        for name in files:\n"
    "            path = os.path.join(dirpath, name)\n"
    "            if os.lstat(path).st_nlink > 1:\n"
    "                multi += 1\n"
    "print(f'MULTI_NLINK={multi}')\n"
    "raise SystemExit(0 if multi == 0 else 1)\n"
)

_ORIGIN_AND_RECORD_PROBE = (
    "import base64, csv, hashlib, json, pathlib, site, sys, sysconfig, zipfile\n"
    "from importlib.metadata import PackageNotFoundError, distribution\n"
    "from importlib.util import find_spec\n"
    "wheel = pathlib.Path(sys.argv[1]).resolve()\n"
    "expected_sha = sys.argv[2]\n"
    "with wheel.open('rb') as stream:\n"
    "    actual_sha = hashlib.file_digest(stream, 'sha256').hexdigest()\n"
    "if actual_sha != expected_sha:\n"
    "    raise SystemExit(f'Wheel SHA-256 mismatch: expected {expected_sha}, got {actual_sha}')\n"
    "try:\n"
    "    installed = distribution('ergora')\n"
    "except PackageNotFoundError:\n"
    "    raise SystemExit('Installed ergora distribution not found') from None\n"
    "directory = pathlib.Path(str(installed.locate_file(''))).resolve()\n"
    "origin = directory / 'ergora' / '__init__.py'\n"
    "spec = find_spec('ergora')\n"
    "sites = {pathlib.Path(p).resolve() for p in [*site.getsitepackages(), site.getusersitepackages()] if p}\n"
    "for k in ('purelib', 'platlib'):\n"
    "    v = sysconfig.get_path(k)\n"
    "    if v:\n"
    "        sites.add(pathlib.Path(v).resolve())\n"
    "direct_url = json.loads(installed.read_text('direct_url.json') or '{}')\n"
    "if (directory not in sites or direct_url.get('dir_info', {}).get('editable')\n"
    "        or spec is None or not spec.origin or pathlib.Path(spec.origin).resolve() != origin):\n"
    "    raise SystemExit('Candidate wheel requires a non-editable ergora installation in site-packages')\n"
    "with zipfile.ZipFile(wheel) as archive:\n"
    "    records = [name for name in archive.namelist() if name.endswith('.dist-info/RECORD')]\n"
    "    if len(records) != 1:\n"
    "        raise SystemExit('Candidate wheel missing unique RECORD file')\n"
    "    record_name = records[0]\n"
    "    rows = csv.reader(archive.read(record_name).decode('utf-8').splitlines())\n"
    "    expected = {name: digest for name, digest, _ in rows if name != record_name}\n"
    "installed_record = installed.read_text('RECORD') or ''\n"
    "installed_map = {name: digest for name, digest, _ in csv.reader(installed_record.splitlines())}\n"
    "extra = installed_map.keys() - expected.keys()\n"
    "if (not expected.items() <= installed_map.items()\n"
    "        or any(name.startswith('ergora/') and not name.endswith('.pyc') for name in extra)):\n"
    "    raise SystemExit('Installed ergora RECORD differs from the candidate wheel')\n"
    "for name, digest in expected.items():\n"
    "    with (directory / name).open('rb') as stream:\n"
    "        actual = base64.urlsafe_b64encode(hashlib.file_digest(stream, 'sha256').digest()).decode().rstrip('=')\n"
    "    if digest != f'sha256={actual}':\n"
    "        raise SystemExit(f'Installed file differs from the candidate wheel: {name}')\n"
    "print(f'VERIFIED_ORIGIN={origin}')\n"
)

_NO_DEPS_REQUIREMENTS_PROBE = (
    "import re, sys\n"
    "from importlib.metadata import PackageNotFoundError, distribution\n"
    "raw_extras = sys.argv[1] if len(sys.argv) > 1 else ''\n"
    "active_extras = {part.strip().lower() for part in raw_extras.split(',') if part.strip()}\n"
    "dist = distribution('ergora')\n"
    "reqs = list(dist.requires or ())\n"
    "missing = []\n"
    "try:\n"
    "    from packaging.requirements import Requirement\n"
    "except ImportError:\n"
    "    Requirement = None\n"
    "for raw in reqs:\n"
    "    if Requirement is not None:\n"
    "        req = Requirement(raw)\n"
    "        if req.marker is not None:\n"
    "            has_extra_marker = 'extra' in str(req.marker)\n"
    "            if has_extra_marker:\n"
    "                applies = any(req.marker.evaluate({'extra': ex}) for ex in active_extras)\n"
    "            else:\n"
    "                applies = req.marker.evaluate({'extra': ''})\n"
    "            if not applies:\n"
    "                continue\n"
    "        try:\n"
    "            dep = distribution(req.name)\n"
    "        except PackageNotFoundError:\n"
    "            missing.append(f'{req.name} (not installed)')\n"
    "            continue\n"
    "        if req.specifier and not req.specifier.contains(dep.version, prereleases=True):\n"
    "            missing.append(f'{req.name}=={dep.version} does not satisfy {req.specifier}')\n"
    "    else:\n"
    "        def _ver_tuple(v):\n"
    "            if not re.fullmatch(r'\\d+(?:\\.\\d+)*', v.strip()):\n"
    "                return None\n"
    "            return tuple(int(p) for p in v.strip().split('.'))\n"
    "        def _cmp_ver(a, b):\n"
    "            n = max(len(a), len(b))\n"
    "            aa, bb = a + (0,) * (n - len(a)), b + (0,) * (n - len(b))\n"
    "            return (aa > bb) - (aa < bb)\n"
    "        head, _, marker = raw.partition(';')\n"
    "        if marker.strip():\n"
    "            clauses = [c.strip() for c in re.split(r'\\band\\b', marker)]\n"
    "            skip = False\n"
    "            unsupported_marker = False\n"
    "            for clause in clauses:\n"
    "                m = re.fullmatch(r\"\\(?\\s*(extra|sys_platform)\\s*(==|!=)\\s*['\\\"]([^'\\\"]+)['\\\"]\\s*\\)?\", clause)\n"
    "                if not m:\n"
    "                    unsupported_marker = True\n"
    "                    break\n"
    "                lhs, op, rhs = m.group(1), m.group(2), m.group(3).strip()\n"
    "                if lhs == 'extra':\n"
    "                    matched = (rhs.lower() in active_extras) if op == '==' else (rhs.lower() not in active_extras)\n"
    "                else:\n"
    "                    matched = (sys.platform == rhs) if op == '==' else (sys.platform != rhs)\n"
    "                if not matched:\n"
    "                    skip = True\n"
    "                    break\n"
    "            if skip:\n"
    "                continue\n"
    "            if unsupported_marker:\n"
    "                missing.append(f'{raw} (cannot evaluate marker without packaging)')\n"
    "                continue\n"
    "        head_s = head.strip()\n"
    "        m_head = re.fullmatch(r'([A-Za-z0-9][A-Za-z0-9._-]*)(?:\\[[^\\]]*\\])?\\s*(.*)', head_s)\n"
    "        if not m_head:\n"
    "            missing.append(f'{raw} (cannot parse requirement without packaging)')\n"
    "            continue\n"
    "        dep_name, spec_raw = m_head.group(1), m_head.group(2).strip()\n"
    "        if spec_raw.startswith('(') and spec_raw.endswith(')'):\n"
    "            spec_raw = spec_raw[1:-1].strip()\n"
    "        try:\n"
    "            dep = distribution(dep_name)\n"
    "        except PackageNotFoundError:\n"
    "            missing.append(f'{dep_name} (not installed)')\n"
    "            continue\n"
    "        if spec_raw:\n"
    "            inst_t = _ver_tuple(dep.version)\n"
    "            if inst_t is None:\n"
    "                missing.append(f'{dep_name}=={dep.version} (requires packaging to verify {spec_raw})')\n"
    "                continue\n"
    "            for part in spec_raw.split(','):\n"
    "                pm = re.fullmatch(r'(==|!=|>=|<=|>|<)\\s*([0-9]+(?:\\.[0-9]+)*)', part.strip())\n"
    "                if not pm:\n"
    "                    missing.append(f'{dep_name} ({spec_raw}: requires packaging to verify)')\n"
    "                    break\n"
    "                op, target_s = pm.group(1), pm.group(2)\n"
    "                tgt_t = _ver_tuple(target_s)\n"
    "                c = _cmp_ver(inst_t, tgt_t)\n"
    "                ok = {'==': c == 0, '!=': c != 0, '>=': c >= 0, '<=': c <= 0, '>': c > 0, '<': c < 0}[op]\n"
    "                if not ok:\n"
    "                    missing.append(f'{dep_name}=={dep.version} does not satisfy {spec_raw}')\n"
    "                    break\n"
    "if missing:\n"
    "    raise SystemExit('Missing or incompatible dependencies for --remote-no-deps: ' + ', '.join(missing))\n"
    "print('VERIFIED_NO_DEPS=ok')\n"
)


def sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest of a regular file."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def anchor_executable(executable: str) -> str:
    """Anchor relative executable paths before cwd switches while preserving venv symlinks."""
    if os.sep in executable or (os.altsep and os.altsep in executable) or executable.startswith("."):
        return os.path.abspath(executable)
    return executable


def _isolated_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    if extra:
        env.update(extra)
    return env


def _validate_extras(extras: str) -> str:
    cleaned = extras.strip()
    if not cleaned:
        return ""
    if not _EXTRAS_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid extras specification: {extras!r}")
    return cleaned


def _validate_ssh_target(target: str) -> str:
    cleaned = target.strip()
    if not cleaned or cleaned.startswith("-") or not _SSH_TARGET_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid SSH target: {target!r}")
    return cleaned


def _validate_ssh_port(port: int | None) -> int | None:
    if port is None:
        return None
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError(f"SSH port must be between 1 and 65535, got {port!r}")
    return port


def _validate_remote_path(value: str, label: str = "remote directory") -> str:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"Invalid {label}: {value!r}")
    cleaned = value.strip()
    if not cleaned or cleaned.startswith("-"):
        raise ValueError(f"Invalid {label}: {value!r}")
    return cleaned


def _wheel_install_spec(wheel_path: str, extras: str) -> str:
    cleaned = _validate_extras(extras)
    return f"{wheel_path}[{cleaned}]" if cleaned else wheel_path


def parse_preset_ids(raw_json: str) -> list[str]:
    """Extract ordered unique bundled preset IDs from `ergora workflow presets` JSON output."""
    payload = json.loads(raw_json)
    items = payload.get("presets") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        raise ValueError("Expected JSON list of bundled presets from `ergora workflow presets`")
    ids: list[str] = []
    seen: set[str] = set()
    for entry in items:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry["id"].strip():
            preset_id = entry["id"].strip()
            if preset_id not in seen:
                seen.add(preset_id)
                ids.append(preset_id)
    if not ids:
        raise ValueError("No bundled presets discovered from `ergora workflow presets`")
    return ids


def _run_checked(
    argv: list[str],
    *,
    runner: Runner = subprocess.run,
    cwd: Path | str | None = None,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, Any] = {
        "cwd": str(cwd) if cwd is not None else None,
        "env": env,
        "text": True,
        "capture_output": True,
        "check": True,
    }
    if input_text is not None:
        kwargs["input"] = input_text
    return runner(argv, **kwargs)


def _publish_file_atomic(src: Path, dest: Path) -> None:
    """Copy a file into dest's directory via a unique temp file and atomically replace dest."""
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.tmp.", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        os.close(tmp_fd)
        shutil.copyfile(src, tmp_path)
        os.replace(tmp_path, dest)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def build_reproducible_wheel(
    outdir: Path,
    *,
    repo_root: Path = ROOT,
    ref: str = "HEAD",
    epoch: int | None = None,
    python_bin: str = sys.executable,
    stage_dir: Path | None = None,
    runner: Runner = subprocess.run,
) -> dict[str, Any]:
    """Create a detached git worktree, build in a private dir, publish atomically, and keep a staged copy."""
    anchored_python = anchor_executable(python_bin)
    outdir_resolved = outdir.resolve()
    outdir_resolved.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="ergora-release-wt-") as temp_root:
        wt_dir = Path(temp_root) / "worktree"
        private_out = Path(temp_root) / "built"
        private_out.mkdir(mode=0o700, parents=True, exist_ok=True)
        added = False
        primary_error: BaseException | None = None
        proc: subprocess.CompletedProcess[str] | None = None
        try:
            _run_checked(["git", "worktree", "add", "--detach", str(wt_dir), ref], cwd=repo_root, runner=runner)
            added = True
            build_script = wt_dir / "scripts" / "ci" / "build_wheel.py"
            cmd = [anchored_python, str(build_script), "--outdir", str(private_out), "--verify-reproducible"]
            if epoch is not None:
                cmd.extend(["--epoch", str(epoch)])
            proc = _run_checked(cmd, cwd=wt_dir, env=_isolated_env(), runner=runner)
        except BaseException as error:
            primary_error = error
            raise
        finally:
            if added:
                cleanup = runner(
                    ["git", "worktree", "remove", "--force", str(wt_dir)],
                    cwd=str(repo_root),
                    text=True,
                    capture_output=True,
                    check=False,
                )
                if cleanup.returncode != 0:
                    detail = (cleanup.stderr or cleanup.stdout or f"exit {cleanup.returncode}").strip()
                    if primary_error is None:
                        raise RuntimeError(f"Failed to remove detached build worktree {wt_dir}: {detail}")
                    print(f"WARNING: failed to remove detached worktree {wt_dir}: {detail}", file=sys.stderr)

        wheels = sorted(private_out.glob("*.whl"))
        if len(wheels) == 1:
            built_wheel = wheels[0]
        else:
            lines = [
                line.strip() for line in ((proc.stdout if proc is not None else "") or "").splitlines() if line.strip()
            ]
            candidate = Path(lines[-1]) if lines else None
            if candidate is None or not candidate.is_file():
                raise ValueError(f"Unable to locate built wheel in {private_out}")
            built_wheel = candidate

        wheel_sha256 = sha256_file(built_wheel)
        published_wheel = outdir_resolved / built_wheel.name
        _publish_file_atomic(built_wheel, published_wheel)

        staged_wheel_path: str | None = None
        if stage_dir is not None:
            stage_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            staged_copy = stage_dir / built_wheel.name
            shutil.copyfile(built_wheel, staged_copy)
            staged_wheel_path = str(staged_copy)

    result: dict[str, Any] = {
        "ref": ref,
        "wheel_path": str(published_wheel),
        "wheel_filename": published_wheel.name,
        "wheel_sha256": wheel_sha256,
    }
    if staged_wheel_path is not None:
        result["staged_wheel_path"] = staged_wheel_path
    return result


def install_local_wheel(
    wheel: Path,
    *,
    python_bin: str = sys.executable,
    uv_bin: str = "uv",
    extras: str = "task-mcp",
    home: Path | None = None,
    require_mcp: bool = True,
    expected_sha256: str | None = None,
    runner: Runner = subprocess.run,
) -> dict[str, Any]:
    """Install wheel locally with UV_LINK_MODE=copy, enforce exact digest and isolated origin/RECORD, then install presets."""
    anchored_python = anchor_executable(python_bin)
    anchored_uv = anchor_executable(uv_bin)
    wheel_resolved = wheel.resolve()
    if not wheel_resolved.is_file():
        raise ValueError(f"Wheel file not found: {wheel_resolved}")
    actual_sha256 = sha256_file(wheel_resolved)
    if expected_sha256 is not None and actual_sha256 != expected_sha256:
        raise RuntimeError(f"Local wheel SHA-256 mismatch: {actual_sha256} != {expected_sha256}")
    digest = expected_sha256 or actual_sha256

    spec = _wheel_install_spec(str(wheel_resolved), extras)
    safe_cwd = Path(tempfile.gettempdir())
    install_env = _isolated_env({"UV_LINK_MODE": "copy"})
    verify_env = _isolated_env()

    _run_checked(
        [anchored_uv, "pip", "install", "--python", anchored_python, "--reinstall-package", "ergora", spec],
        cwd=safe_cwd,
        env=install_env,
        runner=runner,
    )

    nlink_proc = _run_checked(
        [anchored_python, "-I", "-c", _MULTI_NLINK_PROBE],
        cwd=safe_cwd,
        env=verify_env,
        runner=runner,
    )
    if "MULTI_NLINK=0" not in (nlink_proc.stdout or ""):
        raise RuntimeError(f"Expected MULTI_NLINK=0 in site-packages, got: {(nlink_proc.stdout or '').strip()}")

    origin_proc = _run_checked(
        [anchored_python, "-I", "-c", _ORIGIN_AND_RECORD_PROBE, str(wheel_resolved), digest],
        cwd=safe_cwd,
        env=verify_env,
        runner=runner,
    )
    verified_origin = ""
    for line in (origin_proc.stdout or "").splitlines():
        if line.startswith("VERIFIED_ORIGIN="):
            verified_origin = line.partition("=")[2].strip()

    import_stmt = "import ergora, mcp" if require_mcp else "import ergora"
    _run_checked(
        [anchored_python, "-I", "-c", import_stmt],
        cwd=safe_cwd,
        env=verify_env,
        runner=runner,
    )

    ergora_prefix = [anchored_python, "-I", "-m", "ergora"]
    if home is not None:
        ergora_prefix.extend(["--home", str(home.resolve())])

    _run_checked([*ergora_prefix, "doctor", "--json"], cwd=safe_cwd, env=verify_env, runner=runner)
    # Catch shared/embedded bundled Skill collisions during install verification.
    _run_checked([*ergora_prefix, "workflow", "presets", "--skills"], cwd=safe_cwd, env=verify_env, runner=runner)

    presets_proc = _run_checked([*ergora_prefix, "workflow", "presets"], cwd=safe_cwd, env=verify_env, runner=runner)
    preset_ids = parse_preset_ids(presets_proc.stdout)
    for preset_id in preset_ids:
        _run_checked(
            [*ergora_prefix, "workflow", "install-preset", preset_id], cwd=safe_cwd, env=verify_env, runner=runner
        )

    return {
        "target": "local",
        "wheel_path": str(wheel_resolved),
        "wheel_sha256": digest,
        "verified_origin": verified_origin or None,
        "uv_link_mode": "copy",
        "multi_nlink": 0,
        "verified_imports": ["ergora", "mcp"] if require_mcp else ["ergora"],
        "installed_presets": preset_ids,
    }


def _ssh_base(target: str, port: int | None) -> list[str]:
    cmd = ["ssh"]
    if port is not None:
        cmd.extend(["-p", str(port)])
    cmd.append(target)
    return cmd


def build_remote_stage_command(*, target: str, remote_dir: str, port: int | None = None) -> list[str]:
    """Create a unique mode-0700 staging directory under an anchored absolute remote_dir."""
    safe_target = _validate_ssh_target(target)
    safe_port = _validate_ssh_port(port)
    safe_dir = _validate_remote_path(remote_dir, "remote directory")
    dir_q = shlex.quote(safe_dir)
    cmd = (
        f'umask 077 && mkdir -p -- {dir_q} && DIR=$(cd -- {dir_q} && pwd) && mktemp -d -p "$DIR" ergora-stage-XXXXXXXX'
    )
    return [*_ssh_base(safe_target, safe_port), cmd]


def build_remote_upload_commands(
    wheel: Path,
    *,
    target: str,
    stage_dir: str,
    port: int | None = None,
    pid: int | None = None,
) -> tuple[list[str], list[str], str]:
    """Construct atomic upload commands into a unique private staging directory (OpenSSH SFTP scp + ssh mv)."""
    safe_target = _validate_ssh_target(target)
    safe_port = _validate_ssh_port(port)
    safe_stage = _validate_remote_path(stage_dir, "remote staging directory")
    upload_pid = os.getpid() if pid is None else pid
    remote_final = posixpath.join(safe_stage, wheel.name)
    remote_tmp = f"{remote_final}.tmp.{upload_pid}"

    scp_cmd = ["scp"]
    if safe_port is not None:
        scp_cmd.extend(["-P", str(safe_port)])
    scp_cmd.extend(["--", str(wheel), f"{safe_target}:{remote_tmp}"])
    mv_cmd = [*_ssh_base(safe_target, safe_port), f"mv -f -- {shlex.quote(remote_tmp)} {shlex.quote(remote_final)}"]
    return scp_cmd, mv_cmd, remote_final


def build_remote_install_script(
    remote_wheel: str,
    *,
    stage_dir: str,
    expected_sha256: str,
    remote_python: str = "python3",
    remote_uv: str = "uv",
    extras: str = "task-mcp",
    remote_home: str | None = None,
    remote_offline: bool = False,
    remote_no_deps: bool = False,
    remote_uv_cache_dir: str | None = None,
    require_mcp: bool = True,
) -> str:
    """Build a fail-fast POSIX shell script passed over stdin to `bash -s` with digest & origin checks."""
    safe_wheel = _validate_remote_path(remote_wheel, "remote wheel path")
    safe_stage = _validate_remote_path(stage_dir, "remote staging directory")
    safe_py = _validate_remote_path(remote_python, "remote python")
    safe_uv = _validate_remote_path(remote_uv, "remote uv")
    safe_home = _validate_remote_path(remote_home, "remote home") if remote_home else None
    safe_uv_cache = (
        _validate_remote_path(remote_uv_cache_dir, "remote uv cache directory")
        if remote_uv_cache_dir is not None
        else None
    )
    clean_extras = extras.strip()
    if clean_extras and not _EXTRAS_RE.fullmatch(clean_extras):
        raise ValueError(f"Invalid extras specification: {extras!r}")

    py_q = shlex.quote(safe_py)
    uv_q = shlex.quote(safe_uv)
    wheel_q = shlex.quote(safe_wheel)
    stage_q = shlex.quote(safe_stage)
    sha_q = shlex.quote(expected_sha256)
    import_stmt = "import ergora, mcp" if require_mcp else "import ergora"
    digest_check = (
        "import hashlib, pathlib, sys; "
        "actual = hashlib.file_digest(pathlib.Path(sys.argv[1]).open('rb'), 'sha256').hexdigest(); "
        "sys.exit(0 if actual == sys.argv[2] else f'Remote wheel SHA-256 mismatch: {actual} != {sys.argv[2]}')"
    )
    preset_extract = (
        "import json, sys; "
        "data = json.load(sys.stdin); "
        "items = data.get('presets', []) if isinstance(data, dict) else data; "
        "ids = [str(item['id']).strip() for item in items if isinstance(item, dict) and str(item.get('id', '')).strip()]; "
        "sys.exit(1) if not ids else print('\\n'.join(dict.fromkeys(ids)))"
    )
    spec_expr = f'"$WHEEL_PATH[{clean_extras}]"' if clean_extras else '"$WHEEL_PATH"'
    lines = [
        "set -euo pipefail",
        "ORIG_PWD=$(pwd)",
        '_anchor() { case "$1" in /*) printf "%s\\n" "$1";; *) printf "%s/%s\\n" "$ORIG_PWD" "$1";; esac; }',
        '_anchor_cmd() { case "$1" in */*) _anchor "$1";; *) printf "%s\\n" "$1";; esac; }',
        f"STAGE_DIR=$(_anchor {stage_q})",
        'trap \'rm -rf -- "$STAGE_DIR"\' EXIT',
        f"WHEEL_PATH=$(_anchor {wheel_q})",
        f"REMOTE_PY=$(_anchor_cmd {py_q})",
        f"REMOTE_UV=$(_anchor_cmd {uv_q})",
        f"REMOTE_SPEC={spec_expr}",
    ]
    if safe_home:
        lines.extend(
            [
                f"REMOTE_HOME=$(_anchor {shlex.quote(safe_home)})",
                'HOME_ARGS=(--home "$REMOTE_HOME")',
            ]
        )
    else:
        lines.append("HOME_ARGS=()")
    uv_env_parts = ["UV_LINK_MODE=copy"]
    if remote_offline:
        uv_env_parts.append("UV_OFFLINE=1")
    if safe_uv_cache is not None:
        lines.append(f"REMOTE_UV_CACHE_DIR=$(_anchor {shlex.quote(safe_uv_cache)})")
        uv_env_parts.append('UV_CACHE_DIR="$REMOTE_UV_CACHE_DIR"')
    uv_install_args = ['--python "$REMOTE_PY"', "--reinstall-package ergora"]
    if remote_no_deps:
        uv_install_args.append("--no-deps")
    uv_install_args.append('"$REMOTE_SPEC"')
    uv_install_cmd = f'{" ".join(uv_env_parts)} "$REMOTE_UV" pip install {" ".join(uv_install_args)}'
    lines.extend(
        [
            "unset PYTHONPATH || true",
            "cd /tmp",
            f'"$REMOTE_PY" -I -c {shlex.quote(digest_check)} "$WHEEL_PATH" {sha_q}',
            uv_install_cmd,
            f'"$REMOTE_PY" -I -c {shlex.quote(_MULTI_NLINK_PROBE)}',
            f'"$REMOTE_PY" -I -c {shlex.quote(_ORIGIN_AND_RECORD_PROBE)} "$WHEEL_PATH" {sha_q}',
            *(
                [
                    'UV_OFFLINE=1 "$REMOTE_UV" pip check --python "$REMOTE_PY"',
                    f'"$REMOTE_PY" -I -c {shlex.quote(_NO_DEPS_REQUIREMENTS_PROBE)} {shlex.quote(clean_extras)}',
                ]
                if remote_no_deps
                else []
            ),
            f'"$REMOTE_PY" -I -c {shlex.quote(import_stmt)}',
            '"$REMOTE_PY" -I -m ergora "${HOME_ARGS[@]}" doctor --json >/dev/null',
            f'PRESETS=$("$REMOTE_PY" -I -m ergora "${{HOME_ARGS[@]}}" workflow presets | "$REMOTE_PY" -I -c {shlex.quote(preset_extract)})',
            "for preset in $PRESETS; do",
            '  "$REMOTE_PY" -I -m ergora "${HOME_ARGS[@]}" workflow install-preset "$preset" >/dev/null',
            "done",
            'printf "INSTALLED_PRESETS=%s\\n" "$(printf "%s" "$PRESETS" | tr "\\n" "," | sed "s/,$//")"',
        ]
    )
    return "\n".join(lines) + "\n"


def deploy_ssh_wheel(
    wheel: Path,
    *,
    target: str,
    remote_dir: str = "/tmp/ergora-release",
    port: int | None = None,
    remote_python: str = "python3",
    remote_uv: str = "uv",
    extras: str = "task-mcp",
    remote_home: str | None = None,
    remote_offline: bool = False,
    remote_no_deps: bool = False,
    remote_uv_cache_dir: str | None = None,
    require_mcp: bool = True,
    expected_sha256: str | None = None,
    runner: Runner = subprocess.run,
) -> dict[str, Any]:
    """Upload a built wheel into a unique private remote staging dir, verify digest/origin, and install."""
    wheel_resolved = wheel.resolve()
    if not wheel_resolved.is_file():
        raise ValueError(f"Wheel file not found: {wheel_resolved}")
    actual_sha256 = sha256_file(wheel_resolved)
    if expected_sha256 is not None and actual_sha256 != expected_sha256:
        raise RuntimeError(f"Wheel SHA-256 mismatch before upload: {actual_sha256} != {expected_sha256}")
    digest = expected_sha256 or actual_sha256

    safe_target = _validate_ssh_target(target)
    safe_port = _validate_ssh_port(port)
    safe_dir = _validate_remote_path(remote_dir, "remote directory")
    safe_py = _validate_remote_path(remote_python, "remote python")
    safe_uv = _validate_remote_path(remote_uv, "remote uv")
    safe_home = _validate_remote_path(remote_home, "remote home") if remote_home is not None else None
    safe_uv_cache = (
        _validate_remote_path(remote_uv_cache_dir, "remote uv cache directory")
        if remote_uv_cache_dir is not None
        else None
    )
    clean_extras = _validate_extras(extras)

    stage_cmd = build_remote_stage_command(target=safe_target, remote_dir=safe_dir, port=safe_port)
    stage_proc = _run_checked(stage_cmd, runner=runner)
    stage_dir = _validate_remote_path((stage_proc.stdout or "").strip(), "remote staging directory")

    install_started = False
    try:
        scp_cmd, mv_cmd, remote_final = build_remote_upload_commands(
            wheel_resolved,
            target=safe_target,
            stage_dir=stage_dir,
            port=safe_port,
        )
        _run_checked(scp_cmd, runner=runner)
        _run_checked(mv_cmd, runner=runner)

        script = build_remote_install_script(
            remote_final,
            stage_dir=stage_dir,
            expected_sha256=digest,
            remote_python=safe_py,
            remote_uv=safe_uv,
            extras=clean_extras,
            remote_home=safe_home,
            remote_offline=remote_offline,
            remote_no_deps=remote_no_deps,
            remote_uv_cache_dir=safe_uv_cache,
            require_mcp=require_mcp,
        )
        install_cmd = [*_ssh_base(safe_target, safe_port), "bash -s"]
        install_started = True
        proc = _run_checked(install_cmd, runner=runner, input_text=script)
    finally:
        if not install_started:
            runner(
                [*_ssh_base(safe_target, safe_port), f"rm -rf -- {shlex.quote(stage_dir)}"],
                text=True,
                capture_output=True,
                check=False,
            )

    installed_presets: list[str] = []
    verified_origin: str | None = None
    for line in (proc.stdout or "").splitlines():
        if line.startswith("INSTALLED_PRESETS="):
            installed_presets = [item for item in line.partition("=")[2].split(",") if item]
        elif line.startswith("VERIFIED_ORIGIN="):
            verified_origin = line.partition("=")[2].strip()
    summary: dict[str, Any] = {
        "target": safe_target,
        "stage_dir": stage_dir,
        "remote_wheel": remote_final,
        "wheel_sha256": digest,
        "verified_origin": verified_origin,
        "uv_link_mode": "copy",
        "remote_offline": bool(remote_offline),
        "remote_no_deps": bool(remote_no_deps),
        "multi_nlink": 0,
        "verified_imports": ["ergora", "mcp"] if require_mcp else ["ergora"],
        "installed_presets": installed_presets,
    }
    if safe_uv_cache is not None:
        summary["remote_uv_cache_dir"] = safe_uv_cache
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build reproducible Ergora wheels from a clean detached git worktree and deploy locally or via SSH.",
    )
    parser.add_argument(
        "--build", action="store_true", help="Build and reproducibility-verify a wheel in a clean detached worktree"
    )
    parser.add_argument(
        "--ref", default="HEAD", help="Git ref to check out in the detached build worktree (default: HEAD)"
    )
    parser.add_argument(
        "--outdir", type=Path, default=Path("dist/release"), help="Output directory for built wheel and provenance"
    )
    parser.add_argument("--epoch", type=int, help="Optional SOURCE_DATE_EPOCH override passed to build_wheel.py")
    parser.add_argument(
        "--wheel", type=Path, help="Existing wheel path when running --install-local or --ssh without --build"
    )
    parser.add_argument(
        "--install-local", action="store_true", help="Install wheel locally with UV_LINK_MODE=copy and verify"
    )
    parser.add_argument(
        "--python", dest="python_bin", default=sys.executable, help="Local Python interpreter for build/install"
    )
    parser.add_argument("--uv", dest="uv_bin", default="uv", help="Local uv executable (default: uv)")
    parser.add_argument(
        "--home", type=Path, help="Optional local writable --home for `ergora doctor` and preset installation"
    )
    parser.add_argument(
        "--extras", default="task-mcp", help="Wheel extras to install (default: task-mcp; empty string for base only)"
    )
    parser.add_argument(
        "--no-require-mcp", action="store_true", help="Skip `import mcp` check when installing without task-mcp"
    )
    parser.add_argument("--ssh", metavar="TARGET", help="Optional SSH destination (e.g. operator@example-host)")
    parser.add_argument("--ssh-port", type=int, help="Optional SSH/SCP port")
    parser.add_argument(
        "--remote-dir", default="/tmp/ergora-release", help="Remote parent directory for unique private staging"
    )
    parser.add_argument("--remote-python", default="python3", help="Remote Python interpreter (default: python3)")
    parser.add_argument("--remote-uv", default="uv", help="Remote uv executable (default: uv)")
    parser.add_argument(
        "--remote-home", help="Optional remote writable --home for `ergora doctor` and preset installation"
    )
    parser.add_argument(
        "--remote-offline",
        action="store_true",
        help="Pass UV_OFFLINE=1 to remote `uv pip install` for air-gapped or intranet hosts",
    )
    parser.add_argument(
        "--remote-no-deps",
        action="store_true",
        help="Pass --no-deps to remote `uv pip install` when dependencies are pre-installed on the target",
    )
    parser.add_argument(
        "--remote-uv-cache-dir",
        metavar="PATH",
        help="Optional remote UV_CACHE_DIR path for pre-populated offline wheel caches",
    )
    parser.add_argument("--json", action="store_true", help="Print structured JSON summary")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not (args.build or args.install_local or args.ssh):
        parser.error("Select at least one action: --build, --install-local, or --ssh TARGET")

    require_mcp = not args.no_require_mcp
    summary: dict[str, Any] = {}
    wheel_path: Path | None = args.wheel
    expected_sha256: str | None = None

    try:
        with tempfile.TemporaryDirectory(prefix="ergora-release-stage-") as deploy_stage:
            stage_root = Path(deploy_stage)
            if args.build:
                built = build_reproducible_wheel(
                    args.outdir,
                    ref=args.ref,
                    epoch=args.epoch,
                    python_bin=args.python_bin,
                    stage_dir=stage_root,
                )
                summary["build"] = {k: v for k, v in built.items() if k != "staged_wheel_path"}
                wheel_path = Path(built["staged_wheel_path"])
                expected_sha256 = str(built["wheel_sha256"])

            if (args.install_local or args.ssh) and wheel_path is None:
                raise ValueError("Provide --wheel PATH or combine with --build")

            if (args.install_local or args.ssh) and wheel_path is not None and expected_sha256 is None:
                src_wheel = wheel_path.resolve()
                if not src_wheel.is_file():
                    raise ValueError(f"Wheel file not found: {src_wheel}")
                staged_copy = stage_root / src_wheel.name
                shutil.copyfile(src_wheel, staged_copy)
                wheel_path = staged_copy
                expected_sha256 = sha256_file(staged_copy)

            if args.install_local and wheel_path is not None:
                summary["local"] = install_local_wheel(
                    wheel_path,
                    python_bin=args.python_bin,
                    uv_bin=args.uv_bin,
                    extras=args.extras,
                    home=args.home,
                    require_mcp=require_mcp,
                    expected_sha256=expected_sha256,
                )

            if args.ssh and wheel_path is not None:
                summary["ssh"] = deploy_ssh_wheel(
                    wheel_path,
                    target=args.ssh,
                    remote_dir=args.remote_dir,
                    port=args.ssh_port,
                    remote_python=args.remote_python,
                    remote_uv=args.remote_uv,
                    extras=args.extras,
                    remote_home=args.remote_home,
                    remote_offline=args.remote_offline,
                    remote_no_deps=args.remote_no_deps,
                    remote_uv_cache_dir=args.remote_uv_cache_dir,
                    require_mcp=require_mcp,
                    expected_sha256=expected_sha256,
                )
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        if isinstance(error, subprocess.CalledProcessError):
            detail = (error.stderr or error.stdout or str(error)).strip()
            print(f"ERROR: command failed ({error.returncode}): {detail}", file=sys.stderr)
        else:
            print(f"ERROR: {error}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        if "build" in summary:
            b = summary["build"]
            print(f"Built wheel: {b['wheel_path']}  SHA-256={b['wheel_sha256']}")
        if "local" in summary:
            loc = summary["local"]
            print(f"Installed locally: MULTI_NLINK={loc['multi_nlink']}  presets={len(loc['installed_presets'])}")
        if "ssh" in summary:
            rem = summary["ssh"]
            print(f"Deployed to {rem['target']}: {rem['remote_wheel']}  presets={len(rem['installed_presets'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
