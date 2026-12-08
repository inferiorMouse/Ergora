"""Offline, bounded Git objects shared by formal and advisory source readers."""

import hashlib
import os
import re
import subprocess
import tempfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

_SANITIZED_GIT_ENV_KEYS = (
    "PATH", "LANG", "LC_ALL", "TZ", "TMPDIR", "TEMP", "TMP",
    "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT",
)
_MAX_LOCAL_CONFIG_BYTES = 256 * 1024
_HELPER_FALSE_KEYS = frozenset({
    "core.fsmonitor",
    "core.untrackedcache",
    "diff.cachetextconv",
    "status.submodulesummary",
    "submodule.recurse",
})
_HELPER_CORE_OVERRIDES: dict[str, str] = {
    "hookspath": os.devnull,
    "attributesfile": os.devnull,
    "excludesfile": os.devnull,
    "pager": "cat",
    "editor": "false",
    "sshcommand": "false",
    "askpass": "false",
    "gitproxy": "",
    "alternaterefscommand": "",
}


def _sanitize_path_var(raw_path: str) -> str:
    """Drop empty or relative PATH entries so cwd binaries cannot shadow host tools."""
    parts = [entry for entry in raw_path.split(os.pathsep) if entry and os.path.isabs(entry)]
    return os.pathsep.join(parts)


def _sanitized_git_env(*, sanitized_env: bool) -> dict[str, str]:
    if sanitized_env:
        env = {key: value for key in _SANITIZED_GIT_ENV_KEYS if (value := os.environ.get(key))}
        if "PATH" in env:
            env["PATH"] = _sanitize_path_var(env["PATH"])
        env["HOME"] = os.devnull
        return env
    return {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}


def _neutralize_value_for_key(key: str) -> str | None:
    dot1 = key.find(".")
    if dot1 <= 0:
        return None
    dot_last = key.rfind(".")
    section = key[:dot1].lower()
    variable = key[dot_last + 1 :].lower()
    full_lower = key.lower()
    if full_lower in _HELPER_FALSE_KEYS or (section == "diff" and variable == "cachetextconv"):
        return "false"
    if section == "core" and variable in _HELPER_CORE_OVERRIDES:
        return _HELPER_CORE_OVERRIDES[variable]
    if (
        (section == "filter" and variable in ("clean", "smudge", "process"))
        or (section == "diff" and variable in ("external", "command", "textconv"))
        or (section == "merge" and variable == "driver")
        or (section == "credential" and variable in ("helper", "askpass"))
        or (section == "uploadpack" and variable == "packobjectshook")
        or (section == "gpg" and variable == "program")
        or (section == "sequence" and variable == "editor")
        or (section in ("difftool", "mergetool", "browser") and variable == "cmd")
        or section in ("alias", "sendemail")
    ):
        return ""
    return None


def _local_helper_overrides(repository: Path | str, *, git: str, env: dict[str, str]) -> list[str]:
    """Read repo-local/worktree Git config (pure read) and neutralize every external helper key."""
    repo_path = Path(repository)
    if not repo_path.exists():
        return []
    probe_cmd = [
        git, "--no-pager", "--no-replace-objects",
        "-C", str(repo_path),
        "config", "--includes", "--list", "--null",
    ]
    try:
        proc = subprocess.Popen(
            probe_cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError:
        return []
    try:
        out, err = proc.communicate(timeout=5.0)
    except subprocess.TimeoutExpired as exc:
        proc.kill()
        proc.communicate()
        raise ValueError("Timed out inspecting local git configuration safely") from exc
    if len(out) > _MAX_LOCAL_CONFIG_BYTES:
        raise ValueError("Local git configuration exceeds safe inspection limit")
    if proc.returncode != 0:
        err_text = err.decode("utf-8", errors="replace").lower()
        if proc.returncode == 128 and "not a git repository" in err_text and not os.path.lexists(repo_path / ".git"):
            return []
        raise ValueError(f"Failed to inspect local git configuration safely: {err_text.strip()[:160]}")
    overrides: list[str] = []
    seen: set[str] = set()
    for entry in out.split(b"\0"):
        if not entry:
            continue
        key = entry.split(b"\n", 1)[0].decode("utf-8", errors="surrogateescape")
        if key in seen:
            continue
        replacement = _neutralize_value_for_key(key)
        if replacement is not None:
            seen.add(key)
            overrides.extend(("-c", f"{key}={replacement}"))
    return overrides


def offline_git_command(
    repository: Path | str,
    *arguments: str,
    git: str = "git",
    allow_file_transport: bool = False,
    sanitized_env: bool = True,
) -> tuple[list[str], dict[str, str]]:
    """Prepare a hardened local Git command with credential stripping and local helper neutralization."""
    env = _sanitized_git_env(sanitized_env=sanitized_env)
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
               GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0", GIT_ALLOW_PROTOCOL="file" if allow_file_transport else "")
    command = [
        git, "--no-pager", "--no-replace-objects", "--literal-pathspecs",
        "-c", "core.fsmonitor=false",
        "-c", f"core.hooksPath={os.devnull}",
        "-c", "core.pager=cat",
        "-c", "core.editor=false",
        "-c", "core.sshCommand=false",
        "-c", "core.askPass=false",
        "-c", "core.gitProxy=",
        "-c", "core.alternateRefsCommand=",
        "-c", f"core.attributesFile={os.devnull}",
        "-c", f"core.excludesFile={os.devnull}",
        "-c", "protocol.allow=never",
        "-c", "core.autocrlf=false",
        "-c", "diff.external=",
        "-c", "diff.cachetextconv=false",
        "-c", "credential.helper=",
        "-c", "filter.lfs.clean=",
        "-c", "filter.lfs.smudge=",
        "-c", "filter.lfs.process=",
        "-c", "status.submoduleSummary=false",
        "-c", "submodule.recurse=false",
    ]
    if arguments[:1] != ("--version",):
        command.extend(_local_helper_overrides(repository, git=git, env=env))
    if allow_file_transport:
        command.extend(("-c", "protocol.file.allow=always"))
    command.extend(("-C", str(repository), *arguments))
    return command, env


def text_blob(content: bytes) -> dict:
    if b"\0" in content:
        raise ValueError("Complete review source contains binary content")
    if content.startswith((b"version https://git-lfs.github.com/spec/v1\n",
                           b"version https://git-lfs.github.com/spec/v1\r\n")):
        raise ValueError("Complete review source requires LFS content, not a pointer")
    return {"sha256": hashlib.sha256(content).hexdigest(), "text": content.decode("utf-8")}


class GitMaterialSizeError(ValueError):
    """The complete Git material exceeds its caller's byte limit."""


class GitMaterials:
    """Read exact objects, never the worktree, filters or an implicit fetch."""

    def __init__(self, repository: Path, *, git: str = "git", scratch: Path | None = None,
                 max_bytes: int = 1_000_000):
        self.repository = repository
        self.git = git
        self.scratch = scratch
        self.max_bytes = max_bytes
        self._checked = False

    def _run(self, arguments: tuple[str, ...], limit: int, input_data: bytes | None,
             *, reject_stderr: bool = False) -> bytes:
        command, env = offline_git_command(self.repository, *arguments, git=self.git)
        # File stdin avoids a batch read/write pipe deadlock. Two drainers work
        # on Windows pipes too; neither output nor diagnostic capture is unbounded.
        with tempfile.TemporaryFile(dir=self.scratch) as source:
            source.write(input_data or b"")
            source.seek(0)
            with subprocess.Popen(command, env=env, stdin=source, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
                def drain(stream, budget, *, complete):
                    content = bytearray()
                    while chunk := stream.read(65536):
                        if complete and len(content) + len(chunk) > budget:
                            process.kill()
                            raise GitMaterialSizeError("Complete candidate material exceeds the input byte limit")
                        content.extend(chunk[:max(0, budget - len(content))])
                    return bytes(content)

                with ThreadPoolExecutor(max_workers=2) as readers:
                    output = readers.submit(drain, process.stdout, limit, complete=True)
                    errors = readers.submit(drain, process.stderr, 1500, complete=False)
                    try:
                        process.wait(timeout=60)
                        raw, detail = output.result(), errors.result()
                        if process.returncode or (reject_stderr and detail):
                            raise ValueError("Git material read failed: " + detail.decode("utf-8", errors="replace"))
                        return raw
                    finally:
                        if process.poll() is None:
                            process.kill()
                        process.wait()

    def read(self, *arguments: str, limit: int | None = None, input_data: bytes | None = None,
             reject_stderr: bool = False) -> bytes:
        if not self._checked:
            version = self._run(("--version",), 1500, None).decode("ascii").strip()
            match = re.fullmatch(r"git version (\d+)\.(\d+)[^\n]*", version)
            if match is None or tuple(map(int, match.groups())) < (2, 43):
                raise ValueError("Offline material reading requires Git 2.43 or later with GIT_NO_LAZY_FETCH support")
            self._checked = True
        return self._run(arguments, self.max_bytes if limit is None else limit, input_data,
                         reject_stderr=reject_stderr)

    def repository_sources(self, commits: dict[str, str], paths: list[str], *,
                           authorize: Callable[[str], bool] | None = None,
                           skip_symlink_paths: set[str] | frozenset[str] | None = None) -> dict:
        """Read each full blob once after a batched size check; preserve CRLF."""
        repository, objects = {}, set()
        skipped_symlinks: set[str] = set()
        ordinary_files: set[str] = set()
        for label, commit in commits.items():
            files = {}
            tree = self.read("ls-tree", "-r", "-z", commit, "--", *paths)
            for entry in tree.split(b"\0"):
                if not entry:
                    continue
                metadata, name = entry.split(b"\t", 1)
                mode, kind, oid = metadata.decode("ascii").split()
                path = name.decode("utf-8")
                if mode == "120000" and kind == "blob" and skip_symlink_paths and path in skip_symlink_paths:
                    skipped_symlinks.add(path)
                    continue
                if kind != "blob" or mode not in ("100644", "100755"):
                    raise ValueError("Review source must be an ordinary Git file: " + path)
                if authorize is not None and not authorize(path):
                    raise ValueError("Review source exceeds the leaf read scope: " + path)
                files[path] = {"git_object": oid, "mode": mode}
                ordinary_files.add(path)
                objects.add(oid)
            repository[label] = {"commit": commit, "files": files}
        mixed = skipped_symlinks & ordinary_files
        if mixed:
            raise ValueError("Review source must be an ordinary Git file: " + sorted(mixed)[0])
        ordered = sorted(objects)
        requests = "".join(oid + "\n" for oid in ordered).encode("ascii")
        sizes = self.read("cat-file", "--batch-check", input_data=requests).splitlines()
        if len(sizes) != len(ordered):
            raise ValueError("Incomplete Git object size response")
        expected, total = {}, 0
        for oid, header in zip(ordered, sizes, strict=True):
            fields = header.decode("ascii").split()
            if len(fields) != 3 or fields[:2] != [oid, "blob"]:
                raise ValueError("Review object is not the requested local Git blob: " + oid)
            expected[oid] = int(fields[2])
            total += int(fields[2]) + len(header) + 2
        if total > self.max_bytes:
            raise GitMaterialSizeError("Complete candidate material exceeds the input byte limit")
        raw = self.read("cat-file", "--batch", input_data=requests)
        offset, blobs = 0, {}
        for oid in ordered:
            end = raw.index(b"\n", offset)
            if raw[offset:end] != f"{oid} blob {expected[oid]}".encode("ascii"):
                raise ValueError("Git blob header changed")
            start, finish = end + 1, end + 1 + expected[oid]
            content = raw[start:finish]
            if len(content) != expected[oid] or raw[finish:finish + 1] != b"\n":
                raise ValueError("Incomplete Git blob response")
            blobs[oid] = text_blob(content)
            offset = finish + 1
        if offset != len(raw):
            raise ValueError("Unexpected trailing Git blob response")
        repository["blobs"] = blobs
        repository["scope"] = paths
        return repository
