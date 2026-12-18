"""Offline, bounded Git objects shared by formal and advisory source readers."""

import hashlib
import os
import re
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from functools import cache, cached_property
from pathlib import Path
from typing import IO, NamedTuple

from ergora.storage.git_repository import (
    _detect_sha256_object_format,
    _locate_git_dirs_pure_python,
    _resolve_git_executable,
    _resolve_head_pure_python,
    _sanitized_git_env,
)

_MAX_LOCAL_CONFIG_BYTES = 256 * 1024
_MAX_LOCAL_CONFIG_STDERR_BYTES = 16 * 1024
_HELPER_FALSE_KEYS = frozenset({
    "core.fsmonitor", "core.untrackedcache", "diff.cachetextconv", "status.submodulesummary", "submodule.recurse",
})
_HELPER_CORE_OVERRIDES = {
    "hookspath": os.devnull, "attributesfile": os.devnull, "excludesfile": os.devnull, "pager": "cat",
    "editor": "false", "sshcommand": "false", "askpass": "false", "gitproxy": "", "alternaterefscommand": "",
    "protectntfs": "true", "protecthfs": "true",
}


@dataclass(frozen=True)
class GitLimits:
    stdout: int
    timeout: float = 15.0
    stderr: int = 2048
    strict_stderr: bool = False
    check: Callable[[], object] | None = None


class GitOutput(NamedTuple):
    code: int
    stdout: bytes
    stderr: bytes
    overflow: bool

    def text(self, *, lossless: bool) -> tuple[bool, str, bool, str]:
        if self.code and not self.overflow:
            error = self.stderr.decode(errors="replace").strip()
            return False, "", False, error or f"git exited with code {self.code}"
        return True, self.stdout.decode(errors="surrogateescape" if lossless else "replace"), self.overflow, ""


def kill_session(process: subprocess.Popen[bytes]) -> None:
    if os.name == "posix":
        with suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)
    with suppress(OSError):
        process.kill()


def drain_bounded(stream: IO[bytes], limit: int, process: subprocess.Popen[bytes], *, kill_on_limit: bool) -> tuple[bytes, bool]:
    buf = bytearray()
    overflow = False
    while chunk := stream.read(65536):
        remaining = limit - len(buf)
        buf.extend(chunk[:remaining])
        if len(chunk) > remaining:
            overflow = True
            if kill_on_limit:
                kill_session(process)
                break
    return bytes(buf), overflow


def _collect(process: subprocess.Popen[bytes], limits: GitLimits) -> GitOutput:
    if process.stdout is None or process.stderr is None:
        raise RuntimeError("Subprocess pipes unavailable for git command")
    deadline = time.monotonic() + limits.timeout
    readers = ThreadPoolExecutor(max_workers=2)
    futures = []
    try:
        output = readers.submit(drain_bounded, process.stdout, limits.stdout, process, kill_on_limit=True)
        futures.append(output)
        errors = readers.submit(drain_bounded, process.stderr, limits.stderr, process, kill_on_limit=limits.strict_stderr)
        futures.append(errors)
        while process.poll() is None:
            if limits.check:
                limits.check()
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(process.args, limits.timeout)
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=0.05)
        try:
            raw, overflow = output.result(timeout=2)
            detail, clipped = errors.result(timeout=2)
        except TimeoutError as error:
            raise ValueError("Git pipe readers timed out") from error
        return GitOutput(process.returncode, raw, detail, overflow or (limits.strict_stderr and clipped))
    except BaseException:
        kill_session(process)
        with suppress(OSError, subprocess.TimeoutExpired):
            process.wait(timeout=2)
        raise
    finally:
        readers.shutdown(wait=all(f.done() for f in futures), cancel_futures=True)
        for future, pipe in zip(futures, (process.stdout, process.stderr), strict=False):
            if future.done():
                with suppress(OSError):
                    pipe.close()


def run_bounded(command: list[str], env: dict[str, str], limits: GitLimits, *,
                input_data: bytes | None = None, scratch: Path | None = None) -> GitOutput:
    """Run a prepared Git command with bounded pipes and an optional batch input file."""
    with ExitStack() as stack:
        source = None
        if input_data is not None:
            source = stack.enter_context(tempfile.TemporaryFile(dir=scratch))
            source.write(input_data)
            source.seek(0)
        process = subprocess.Popen(
            command, env=env, stdin=source if source is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=os.name == "posix",
        )
        return _collect(process, limits)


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


def _apply_git_config_env(env: dict[str, str], entries: Sequence[tuple[str, str]]) -> None:
    if not entries:
        return
    raw_count = env.get("GIT_CONFIG_COUNT")
    idx = int(raw_count) if raw_count is not None and raw_count.isdigit() else 0
    for key, value in entries:
        env[f"GIT_CONFIG_KEY_{idx}"] = key
        env[f"GIT_CONFIG_VALUE_{idx}"] = value
        idx += 1
    env["GIT_CONFIG_COUNT"] = str(idx)


def _local_helper_overrides(
    repository: Path | str, *, git: str, env: dict[str, str],
) -> list[tuple[str, str]]:
    """Read repo-local/worktree Git config with bounded streaming and neutralize every external helper key."""
    repo_path = Path(repository)
    if not repo_path.exists():
        return []
    probe_cmd = [git, "--no-pager", "--no-replace-objects", "-C", str(repo_path), "config", "--includes", "--list", "--null"]
    limits = GitLimits(_MAX_LOCAL_CONFIG_BYTES, 5, _MAX_LOCAL_CONFIG_STDERR_BYTES, strict_stderr=True)
    try:
        result = run_bounded(probe_cmd, env, limits)
    except OSError as exc:
        raise ValueError(f"Failed to start safe git configuration probe: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Timed out inspecting local git configuration safely") from exc
    if result.overflow:
        raise ValueError("Local git configuration exceeds safe inspection limit")
    out, err = result.stdout, result.stderr
    if result.code != 0:
        err_text = err.decode("utf-8", errors="replace").lower()
        if result.code == 128 and "not a git repository" in err_text and not os.path.lexists(repo_path / ".git"):
            return []
        raise ValueError(f"Failed to inspect local git configuration safely: {err_text.strip()[:160]}")
    return _helper_overrides(out)


def _helper_overrides(out: bytes) -> list[tuple[str, str]]:
    overrides: list[tuple[str, str]] = []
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
            overrides.append((key, replacement))
    return overrides


@contextmanager
def isolated_git_context(
    repository: Path,
    *,
    git: str = "git",
    sanitized_env: bool = True,
    scratch_root: Path | None = None,
) -> Iterator[tuple[str, dict[str, str], list[str], Path]]:
    """Provide a host-owned synthetic GIT_DIR so candidate git commands never read repo-local config."""
    located = _locate_git_dirs_pure_python(repository)
    if located is None:
        raise ValueError(f"Not a git repository: {repository}")
    worktree_root, real_git_dir, common_git_dir = located
    sha256_fmt = _detect_sha256_object_format(common_git_dir)
    head_content = _resolve_head_pure_python(real_git_dir, common_git_dir)
    excluded = (repository.resolve(), worktree_root, real_git_dir, common_git_dir)
    env = _sanitized_git_env(sanitized_env=sanitized_env, excluded_roots=excluded)
    resolved_git = _resolve_git_executable(git, env, excluded_roots=excluded)
    with tempfile.TemporaryDirectory(prefix="ergora-hgit-", dir=str(scratch_root) if scratch_root else None) as tmp:
        hgit = Path(tmp)
        (hgit / "refs").mkdir(mode=0o700)
        (hgit / "objects").mkdir(mode=0o700)
        if sha256_fmt:
            cfg_text = (
                "[core]\n\trepositoryformatversion = 1\n\tfilemode = true\n\tbare = false\n"
                "[extensions]\n\tobjectformat = sha256\n"
            )
        else:
            cfg_text = "[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n\tbare = false\n"
        (hgit / "config").write_text(cfg_text, encoding="utf-8")
        (hgit / "HEAD").write_text(head_content + "\n", encoding="utf-8")
        env.update(GIT_DIR=str(hgit), GIT_OBJECT_DIRECTORY=str(common_git_dir / "objects"),
                   GIT_INDEX_FILE=str(real_git_dir / "index"), GIT_WORK_TREE=str(worktree_root))
        yield resolved_git, env, _git_command(resolved_git, env), worktree_root


def _git_command(git: str, env: dict[str, str]) -> list[str]:
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
               GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0", LC_ALL="C",
               GIT_ALLOW_PROTOCOL="")
    settings = (
        "core.fsmonitor=false", f"core.hooksPath={os.devnull}", "core.pager=cat", "core.editor=false",
        "core.sshCommand=false", "core.askPass=false", "core.gitProxy=", "core.alternateRefsCommand=",
        f"core.attributesFile={os.devnull}", f"core.excludesFile={os.devnull}", "protocol.allow=never",
        "core.autocrlf=false", "core.protectNTFS=true", "core.protectHFS=true",
        "diff.cachetextconv=false", "credential.helper=", "filter.lfs.clean=", "filter.lfs.smudge=",
        "filter.lfs.process=", "status.submoduleSummary=false", "submodule.recurse=false",
    )
    return [git, "--no-pager", "--no-replace-objects", "--literal-pathspecs",
            *(arg for setting in settings for arg in ("-c", setting))]


def offline_git_command(
    repository: Path | str,
    *arguments: str,
    git: str = "git",
    sanitized_env: bool = True,
) -> tuple[list[str], dict[str, str]]:
    """Prepare a hardened local Git command with credential stripping and local helper neutralization."""
    repo_path = Path(repository)
    excluded_list: list[Path] = [repo_path]
    with suppress(OSError, ValueError):
        located = _locate_git_dirs_pure_python(repo_path)
        if located is not None:
            excluded_list.extend(located)
    excluded = tuple(excluded_list)
    env = _sanitized_git_env(sanitized_env=sanitized_env, excluded_roots=excluded)
    resolved_git = _resolve_git_executable(git, env, excluded_roots=excluded)
    command = _git_command(resolved_git, env)
    # Only commands reading repository config need to override a local external diff.
    command.extend(("-c", "diff.external="))
    if arguments[:1] != ("--version",):
        _apply_git_config_env(env, _local_helper_overrides(repository, git=resolved_git, env=env))
    command.extend(("-C", str(repository), *arguments))
    return command, env


_CODE_SUFFIXES = (
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go", ".rs", ".java", ".kt", ".kts",
    ".scala", ".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".cs", ".rb", ".php", ".swift", ".sh", ".cu", ".cuh",
)


def classify_change_path(path: str) -> str:
    parts = path.lower().split("/")
    name = parts[-1]
    if ("generated" in parts or ".generated." in name or name.endswith((".lock", ".min.js", ".min.css", "_pb2.py"))
            or name in {"package-lock.json", "pnpm-lock.yaml", "go.sum", "npm-shrinkwrap.json", "code_map.md"}):
        return "generated_or_lock"
    if ({"tests", "test", "__tests__"}.intersection(parts) or name == "conftest.py" or name.startswith("test_")
            or name == "tests.rs" or name.endswith("_tests.rs")
            or name.rsplit(".", 1)[0].endswith("_test") or ".test." in name or ".spec." in name):
        return "test"
    if name.endswith(_CODE_SUFFIXES):
        return "prod_code"
    if ({"docs", ".github"}.intersection(parts)
            or name in {"readme", "license", "copying", "dockerfile", "makefile", ".gitignore", ".gitattributes", "go.mod"}
            or name.startswith(("readme.", "readme-", "license.", "license-", "dockerfile.", "dockerfile-"))
            or name.endswith((".md", ".rst", ".txt", ".json", ".yaml", ".yml", ".ini", ".toml", ".cfg", ".xml"))):
        return "docs_config"
    return "prod_code"


def is_non_python_test(path: str) -> bool:
    name = path.lower().rsplit("/", 1)[-1]
    if path.endswith(".py") or not name.endswith(_CODE_SUFFIXES):
        return False
    stem = name.rsplit(".", 1)[0]
    category = classify_change_path(path)
    return category == "test" or (category == "prod_code" and (stem == "tests" or stem.endswith("_tests")))


class GitChange(NamedTuple):
    before: str
    after: str
    old: str
    new: str
    status: str
    first: bytes
    last: bytes
    added: int | None
    deleted: int | None

    @property
    def category(self) -> str:
        if self.status == "R" and self.old == self.new and self.before == self.after and self.added == self.deleted == 0:
            return "rename_only"
        if self.added is None:
            return "binary"
        if "120000" in (self.before, self.after) and not {self.before, self.after} & {"100644", "100755"}:
            return "docs_config"
        return classify_change_path(self.last.decode(errors="surrogateescape"))


def _hunk_counts(patch: bytes) -> tuple[int, int] | None:
    """Exclude file headers and leave distinct blobs without text hunks uncounted."""
    start = patch.find(b"\n@@ ")
    if start < 0:
        return None
    return patch.count(b"\n+", start), patch.count(b"\n-", start)


def resolve_numstat(changes: list[GitChange], read: Callable[..., bytes]) -> list[GitChange]:
    """Recover line counts suppressed by -diff without rewriting the original patch."""

    @cache
    def text_lines(oid: str) -> int | None:
        with suppress(GitMaterialSizeError, UnicodeDecodeError):
            raw = read("cat-file", "blob", oid)
            if b"\0" not in raw:
                raw.decode("utf-8")
                return raw.count(b"\n") + int(bool(raw) and not raw.endswith(b"\n"))
        return None

    @cache
    def text_diff(old: str, new: str) -> tuple[int, int] | None:
        # A wildcard -diff can suppress even blob-to-blob --numstat with --text.
        with suppress(GitMaterialSizeError):
            patch = read("diff", "--no-ext-diff", "--no-textconv", "--text", "--no-color", "--no-relative",
                         "--diff-algorithm=myers", "--unified=0", old, new, "--")
            return _hunk_counts(patch)
        return None

    def resolve(change: GitChange) -> GitChange:
        if change.added is not None or "160000" in (change.before, change.after):
            return change
        if change.old == change.new and change.status != "T":
            return change._replace(added=0, deleted=0)
        before = 0 if change.status == "A" else text_lines(change.old)
        if before is None:
            return change
        after = 0 if change.status == "D" else text_lines(change.new)
        if after is None:
            return change
        if not before or not after or change.status == "T":
            return change._replace(added=after, deleted=before)
        counts = text_diff(change.old, change.new)
        return change if counts is None else change._replace(added=counts[0], deleted=counts[1])

    return [resolve(change) for change in changes]


def parse_diff(raw: bytes) -> tuple[list[GitChange], bytes, bytes]:
    """Split a single --raw --numstat -z --patch queue, checking both names for every rename."""
    if not raw:
        return [], b"", b""
    records, separator, patch = raw.partition(b"\0\0")
    fields = iter(records.split(b"\0"))
    metadata, changes = [], []
    try:
        field = next(fields)
        while field.startswith(b":"):
            before, after, old, new, status = field[1:].decode("ascii").split()
            first = next(fields)
            last = next(fields) if status.startswith("R") else first
            metadata.append((before, after, old, new, status[0], first, last))
            field = next(fields)
        for i, (before, after, old, new, status, first, last) in enumerate(metadata):
            added, deleted, name = (next(fields) if i else field).split(b"\t", 2)
            paths = (name, name) if name else (next(fields), next(fields))
            if paths != (first, last) or not all(paths):
                raise ValueError("Git raw and numstat paths disagree")
            a, d = (None, None) if added == deleted == b"-" else (int(added), int(deleted))
            changes.append(GitChange(before, after, old, new, status, first, last, a, d))
    except StopIteration as error:
        raise ValueError("Incomplete Git diff inventory") from error
    if not separator or not changes or not patch or next(fields, None) is not None:
        raise ValueError("Invalid Git diff framing")
    return changes, records, patch


def check_diff_stderr(detail: str, limitations: list[str]) -> None:
    if detail and not re.fullmatch(
        r"warning: (?:exhaustive |inexact )?rename detection was skipped due to too many files\.\n"
        r"warning: you may want to set your diff\.renameLimit variable to at least [0-9]+ and retry the command\.\n?", detail,
    ):
        raise ValueError("Git material read failed: " + detail)
    if detail:
        limitations.append("rename_detection_truncated")


def text_blob(content: bytes) -> dict:
    if b"\0" in content:
        raise ValueError("Complete review source contains binary content")
    if content.startswith((b"version https://git-lfs.github.com/spec/v1\n",
                           b"version https://git-lfs.github.com/spec/v1\r\n")):
        raise ValueError("Complete review source requires LFS content, not a pointer")
    return {"sha256": hashlib.sha256(content).hexdigest(), "text": content.decode("utf-8")}


class GitMaterialSizeError(ValueError):
    """The complete Git material exceeds its caller's byte limit."""

    def __init__(
        self,
        message: str,
        *,
        measured_bytes: int | None = None,
        limit_bytes: int | None = None,
        is_lower_bound: bool = False,
    ) -> None:
        super().__init__(message)
        self.measured_bytes = measured_bytes
        self.limit_bytes = limit_bytes
        self.is_lower_bound = is_lower_bound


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
             *, reject_stderr: bool = False, diff_limitations: list[str] | None = None) -> bytes:
        command, env = offline_git_command(self.repository, *arguments, git=self.git)
        result = run_bounded(command, env, GitLimits(limit, 60, 1500), input_data=input_data, scratch=self.scratch)
        if result.overflow:
            raise GitMaterialSizeError(
                f"Complete Git material exceeds the configured input byte limit of "
                f"{limit:,} bytes (at least {limit + 1:,} bytes read before stopping).",
                measured_bytes=limit + 1, limit_bytes=limit, is_lower_bound=True,
            )
        detail = result.stderr.decode("utf-8", errors="replace")
        if result.code or (reject_stderr and detail):
            raise ValueError("Git material read failed: " + detail)
        if diff_limitations is not None:
            check_diff_stderr(detail, diff_limitations)
        return result.stdout

    def read(self, *arguments: str, limit: int | None = None, input_data: bytes | None = None,
             reject_stderr: bool = False, diff_limitations: list[str] | None = None) -> bytes:
        if not self._checked:
            version = self._run(("--version",), 1500, None).decode("ascii").strip()
            match = re.fullmatch(r"git version (\d+)\.(\d+)[^\n]*", version)
            if match is None or tuple(map(int, match.groups())) < (2, 43):
                raise ValueError("Offline material reading requires Git 2.43 or later with GIT_NO_LAZY_FETCH support")
            self._checked = True
        return self._run(arguments, self.max_bytes if limit is None else limit, input_data,
                         reject_stderr=reject_stderr, diff_limitations=diff_limitations)

    @cached_property
    def _object_format(self) -> str:
        return self.read("rev-parse", "--show-object-format").decode("ascii").strip()

    def verify_commit(self, commit: str) -> None:
        length = {"sha1": 40, "sha256": 64}.get(self._object_format)
        if not isinstance(commit, str) or len(commit) != length or not re.fullmatch(r"[0-9a-f]+", commit):
            raise ValueError("Expected a full Git commit ID in lowercase hexadecimal")
        if self.read("cat-file", "-t", commit).strip() != b"commit":
            raise ValueError("Expected a local Git commit object")

    def resolve_commit_range(self, base: str, head: str, comparison: str) -> tuple[str, str]:
        self.verify_commit(base)
        self.verify_commit(head)
        if comparison == "merge-base":
            bases = self.read("merge-base", "--all", base, head).decode("ascii").splitlines()
            if len(bases) != 1:
                raise ValueError("Review requires one unique merge-base; select explicit base comparison if appropriate")
            diff_base = bases[0]
        elif comparison == "base":
            diff_base = base
        else:
            raise ValueError("Review comparison must be merge-base or base")
        return self._object_format, diff_base

    def repository_sources(self, commits: dict[str, str], paths: list[str], *,
                           authorize: Callable[[str], bool] | None = None, exact_files: bool = False) -> dict:
        """Read each full blob once after a batched size check; preserve CRLF."""
        repository = {}
        objects: dict[str, str] = {}
        selected = {path.encode() for path in paths} if exact_files else None
        for label, commit in commits.items():
            files = {}
            flags = ("-z",) if exact_files else ("-r", "-z")
            tree = self.read("ls-tree", *flags, commit, "--", *paths)
            for entry in tree.split(b"\0"):
                if not entry:
                    continue
                metadata, name = entry.split(b"\t", 1)
                mode, kind, oid = metadata.decode("ascii").split()
                if selected is not None and (kind == "tree" or name not in selected):
                    continue
                path = name.decode("utf-8")
                if kind != "blob" or mode not in ("100644", "100755"):
                    raise ValueError("Review source must be an ordinary Git file: " + path)
                if authorize is not None and not authorize(path):
                    raise ValueError("Review source exceeds the leaf read scope: " + path)
                files[path] = {"git_object": oid, "mode": mode}
                objects.setdefault(oid, path)
            repository[label] = {"commit": commit, "files": files}
        expected = self._checked_blob_sizes(set(objects))
        blobs = {}
        for oid, content in self.read_blobs(expected).items():
            try:
                blobs[oid] = text_blob(content)
            except ValueError as error:
                raise ValueError(f"{error}: {objects[oid]}") from error
        repository["blobs"] = blobs
        repository["scope"] = paths
        return repository

    def _checked_blob_sizes(self, objects: set[str]) -> dict[str, int]:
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
            raise GitMaterialSizeError(
                f"Complete Git material requires {total:,} bytes, exceeding the configured input byte limit "
                f"of {self.max_bytes:,} bytes.",
                measured_bytes=total,
                limit_bytes=self.max_bytes,
                is_lower_bound=False,
            )
        return expected

    def read_blobs(self, expected: dict[str, int]) -> dict[str, bytes]:
        if not expected:
            return {}
        requests = "".join(oid + "\n" for oid in expected).encode("ascii")
        raw = self.read("cat-file", "--batch", input_data=requests)
        offset, blobs = 0, {}
        for oid in expected:
            end = raw.index(b"\n", offset)
            if raw[offset:end] != f"{oid} blob {expected[oid]}".encode("ascii"):
                raise ValueError("Git blob header changed")
            start, finish = end + 1, end + 1 + expected[oid]
            content = raw[start:finish]
            if len(content) != expected[oid] or raw[finish:finish + 1] != b"\n":
                raise ValueError("Incomplete Git blob response")
            blobs[oid] = content
            offset = finish + 1
        if offset != len(raw):
            raise ValueError("Unexpected trailing Git blob response")
        return blobs
