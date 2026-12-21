"""Stdlib-only reproducible wheel build and safe local/SSH deployment helper."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import re
import shlex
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
    "import os, pathlib, sysconfig\n"
    "roots = []\n"
    "for key in ('purelib', 'platlib'):\n"
    "    value = sysconfig.get_path(key)\n"
    "    if value:\n"
    "        resolved = pathlib.Path(value).resolve()\n"
    "        if resolved not in roots and resolved.is_dir():\n"
    "            roots.append(resolved)\n"
    "multi = 0\n"
    "for base in roots:\n"
    "    for dirpath, _dirs, files in os.walk(base):\n"
    "        for name in files:\n"
    "            path = os.path.join(dirpath, name)\n"
    "            try:\n"
    "                if os.lstat(path).st_nlink > 1:\n"
    "                    multi += 1\n"
    "            except OSError:\n"
    "                pass\n"
    "print(f'MULTI_NLINK={multi}')\n"
    "raise SystemExit(0 if multi == 0 else 1)\n"
)


def sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest of a regular file."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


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


def _validate_remote_dir(remote_dir: str) -> str:
    cleaned = remote_dir.strip()
    if not cleaned or "\x00" in cleaned or "\n" in cleaned or "\r" in cleaned:
        raise ValueError(f"Invalid remote directory: {remote_dir!r}")
    return cleaned


def _wheel_install_spec(wheel_path: str, extras: str) -> str:
    cleaned = _validate_extras(extras)
    return f"{wheel_path}[{cleaned}]" if cleaned else wheel_path


def parse_preset_ids(raw_json: str) -> list[str]:
    """Extract sorted unique bundled preset IDs from `ergora workflow presets` JSON output."""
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
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return runner(
        argv,
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )


def build_reproducible_wheel(
    outdir: Path,
    *,
    repo_root: Path = ROOT,
    ref: str = "HEAD",
    epoch: int | None = None,
    python_bin: str = sys.executable,
    runner: Runner = subprocess.run,
) -> dict[str, Any]:
    """Create a detached git worktree, run reproducible wheel build, and always clean up."""
    outdir_resolved = outdir.resolve()
    outdir_resolved.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="ergora-release-wt-") as temp_root:
        wt_dir = Path(temp_root) / "worktree"
        added = False
        try:
            _run_checked(["git", "worktree", "add", "--detach", str(wt_dir), ref], cwd=repo_root, runner=runner)
            added = True
            build_script = wt_dir / "scripts" / "ci" / "build_wheel.py"
            cmd = [python_bin, str(build_script), "--outdir", str(outdir_resolved), "--verify-reproducible"]
            if epoch is not None:
                cmd.extend(["--epoch", str(epoch)])
            proc = _run_checked(cmd, cwd=wt_dir, runner=runner)
        finally:
            if added:
                runner(
                    ["git", "worktree", "remove", "--force", str(wt_dir)],
                    cwd=str(repo_root),
                    text=True,
                    capture_output=True,
                    check=False,
                )
                runner(
                    ["git", "worktree", "prune"],
                    cwd=str(repo_root),
                    text=True,
                    capture_output=True,
                    check=False,
                )

    wheels = sorted(outdir_resolved.glob("*.whl"))
    if len(wheels) == 1:
        wheel = wheels[0]
    else:
        lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
        candidate = Path(lines[-1]) if lines else None
        if candidate is None or not candidate.is_file():
            raise ValueError(f"Unable to locate built wheel in {outdir_resolved}")
        wheel = candidate

    return {
        "ref": ref,
        "wheel_path": str(wheel),
        "wheel_filename": wheel.name,
        "wheel_sha256": sha256_file(wheel),
    }


def install_local_wheel(
    wheel: Path,
    *,
    python_bin: str = sys.executable,
    uv_bin: str = "uv",
    extras: str = "task-mcp",
    home: Path | None = None,
    require_mcp: bool = True,
    runner: Runner = subprocess.run,
) -> dict[str, Any]:
    """Install wheel locally with UV_LINK_MODE=copy, verify invariants, and install all presets."""
    wheel_resolved = wheel.resolve()
    if not wheel_resolved.is_file():
        raise ValueError(f"Wheel file not found: {wheel_resolved}")

    spec = _wheel_install_spec(str(wheel_resolved), extras)
    install_env = {**os.environ, "UV_LINK_MODE": "copy"}

    _run_checked(
        [uv_bin, "pip", "install", "--python", python_bin, "--reinstall-package", "ergora", spec],
        env=install_env,
        runner=runner,
    )

    nlink_proc = _run_checked([python_bin, "-c", _MULTI_NLINK_PROBE], runner=runner)
    if "MULTI_NLINK=0" not in (nlink_proc.stdout or ""):
        raise RuntimeError(f"Expected MULTI_NLINK=0 in site-packages, got: {(nlink_proc.stdout or '').strip()}")

    import_stmt = "import ergora, mcp" if require_mcp else "import ergora"
    _run_checked([python_bin, "-c", import_stmt], runner=runner)

    ergora_prefix = [python_bin, "-m", "ergora"]
    if home is not None:
        ergora_prefix.extend(["--home", str(home)])

    _run_checked([*ergora_prefix, "doctor", "--json"], runner=runner)

    presets_proc = _run_checked([*ergora_prefix, "workflow", "presets"], runner=runner)
    preset_ids = parse_preset_ids(presets_proc.stdout)
    for preset_id in preset_ids:
        _run_checked([*ergora_prefix, "workflow", "install-preset", preset_id], runner=runner)

    return {
        "target": "local",
        "wheel_path": str(wheel_resolved),
        "wheel_sha256": sha256_file(wheel_resolved),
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


def build_remote_upload_commands(
    wheel: Path,
    *,
    target: str,
    remote_dir: str,
    port: int | None = None,
    pid: int | None = None,
) -> tuple[list[str], list[str], list[str], str]:
    """Construct atomic remote upload commands (mkdir, scp to .tmp.<pid>, ssh mv -f)."""
    safe_target = _validate_ssh_target(target)
    safe_port = _validate_ssh_port(port)
    safe_dir = _validate_remote_dir(remote_dir)
    upload_pid = os.getpid() if pid is None else pid
    remote_final = posixpath.join(safe_dir, wheel.name)
    remote_tmp = f"{remote_final}.tmp.{upload_pid}"

    mkdir_cmd = [*_ssh_base(safe_target, safe_port), f"mkdir -p {shlex.quote(safe_dir)}"]
    scp_cmd = ["scp"]
    if safe_port is not None:
        scp_cmd.extend(["-P", str(safe_port)])
    scp_cmd.extend([str(wheel), f"{safe_target}:{remote_tmp}"])
    mv_cmd = [*_ssh_base(safe_target, safe_port), f"mv -f {shlex.quote(remote_tmp)} {shlex.quote(remote_final)}"]
    return mkdir_cmd, scp_cmd, mv_cmd, remote_final


def build_remote_install_script(
    remote_wheel: str,
    *,
    remote_python: str = "python3",
    remote_uv: str = "uv",
    extras: str = "task-mcp",
    remote_home: str | None = None,
    require_mcp: bool = True,
) -> str:
    """Build a fail-fast POSIX shell script for remote copy-mode install and dynamic preset setup."""
    spec = _wheel_install_spec(remote_wheel, extras)
    py_q = shlex.quote(remote_python)
    uv_q = shlex.quote(remote_uv)
    spec_q = shlex.quote(spec)
    home_flag = f" --home {shlex.quote(remote_home)}" if remote_home else ""
    import_stmt = "import ergora, mcp" if require_mcp else "import ergora"
    preset_extract = (
        "import json, sys; "
        "data = json.load(sys.stdin); "
        "items = data.get('presets', []) if isinstance(data, dict) else data; "
        "ids = [str(item['id']).strip() for item in items if isinstance(item, dict) and str(item.get('id', '')).strip()]; "
        "assert_empty = len(ids) == 0; "
        "sys.exit(1) if assert_empty else print('\\n'.join(dict.fromkeys(ids)))"
    )
    lines = [
        "set -euo pipefail",
        f"UV_LINK_MODE=copy {uv_q} pip install --python {py_q} --reinstall-package ergora {spec_q}",
        f"{py_q} -c {shlex.quote(_MULTI_NLINK_PROBE)}",
        f"{py_q} -c {shlex.quote(import_stmt)}",
        f"{py_q} -m ergora{home_flag} doctor --json >/dev/null",
        f"PRESETS=$({py_q} -m ergora{home_flag} workflow presets | {py_q} -c {shlex.quote(preset_extract)})",
        'for preset in $PRESETS; do',
        f'  {py_q} -m ergora{home_flag} workflow install-preset "$preset" >/dev/null',
        "done",
        'printf "INSTALLED_PRESETS=%s\\n" "$(printf "%s" "$PRESETS" | tr "\\n" "," | sed "s/,$//")"',
    ]
    return "\n".join(lines)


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
    require_mcp: bool = True,
    runner: Runner = subprocess.run,
) -> dict[str, Any]:
    """Atomically upload a built wheel over SSH and run verified remote installation."""
    wheel_resolved = wheel.resolve()
    if not wheel_resolved.is_file():
        raise ValueError(f"Wheel file not found: {wheel_resolved}")

    mkdir_cmd, scp_cmd, mv_cmd, remote_final = build_remote_upload_commands(
        wheel_resolved,
        target=target,
        remote_dir=remote_dir,
        port=port,
    )
    _run_checked(mkdir_cmd, runner=runner)
    _run_checked(scp_cmd, runner=runner)
    _run_checked(mv_cmd, runner=runner)

    script = build_remote_install_script(
        remote_final,
        remote_python=remote_python,
        remote_uv=remote_uv,
        extras=extras,
        remote_home=remote_home,
        require_mcp=require_mcp,
    )
    install_cmd = [
        *_ssh_base(_validate_ssh_target(target), _validate_ssh_port(port)),
        f"bash -s <<'__ERGORA_DEPLOY__'\n{script}\n__ERGORA_DEPLOY__",
    ]
    proc = _run_checked(install_cmd, runner=runner)

    installed_presets: list[str] = []
    for line in (proc.stdout or "").splitlines():
        if line.startswith("INSTALLED_PRESETS="):
            installed_presets = [item for item in line.partition("=")[2].split(",") if item]
    return {
        "target": target,
        "remote_wheel": remote_final,
        "wheel_sha256": sha256_file(wheel_resolved),
        "uv_link_mode": "copy",
        "multi_nlink": 0,
        "verified_imports": ["ergora", "mcp"] if require_mcp else ["ergora"],
        "installed_presets": installed_presets,
    }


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
    parser.add_argument("--home", type=Path, help="Optional local --home for `ergora doctor` and preset installation")
    parser.add_argument(
        "--extras", default="task-mcp", help="Wheel extras to install (default: task-mcp; empty string for base only)"
    )
    parser.add_argument(
        "--no-require-mcp", action="store_true", help="Skip `import mcp` check when installing without task-mcp"
    )
    parser.add_argument("--ssh", metavar="TARGET", help="Optional SSH destination (e.g. operator@example-host)")
    parser.add_argument("--ssh-port", type=int, help="Optional SSH/SCP port")
    parser.add_argument(
        "--remote-dir", default="/tmp/ergora-release", help="Remote staging directory for atomic wheel upload"
    )
    parser.add_argument("--remote-python", default="python3", help="Remote Python interpreter (default: python3)")
    parser.add_argument("--remote-uv", default="uv", help="Remote uv executable (default: uv)")
    parser.add_argument("--remote-home", help="Optional remote --home for `ergora doctor` and preset installation")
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

    try:
        if args.build:
            built = build_reproducible_wheel(
                args.outdir,
                ref=args.ref,
                epoch=args.epoch,
                python_bin=args.python_bin,
            )
            summary["build"] = built
            wheel_path = Path(built["wheel_path"])

        if (args.install_local or args.ssh) and wheel_path is None:
            raise ValueError("Provide --wheel PATH or combine with --build")

        if args.install_local and wheel_path is not None:
            summary["local"] = install_local_wheel(
                wheel_path,
                python_bin=args.python_bin,
                uv_bin=args.uv_bin,
                extras=args.extras,
                home=args.home,
                require_mcp=require_mcp,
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
                require_mcp=require_mcp,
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
