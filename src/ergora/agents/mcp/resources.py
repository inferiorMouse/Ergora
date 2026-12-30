"""Resolve snapshot and artifact grants and index bounded source declarations."""

import ast
import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import warnings
from array import array
from bisect import bisect_right
from contextlib import closing, contextmanager, suppress
from pathlib import Path

import ergora.definitions.bundles as definition_bundles
from ergora.agents.repository import git_blobs, git_object_store, git_proxy, repo_views
from ergora.configuration import validation as contracts
from ergora.definitions.workflows import operator_evidence_uri
from ergora.evidence import experiments, git_commands, mcp_cleanup
from ergora.identity import canonical_sha256
from ergora.storage import verification_cache
from ergora.storage.artifacts import LocalReadOnlyArtifactStore, VerifiedBlockFile
from ergora.storage.git import GitLimits

_MAX_RESOURCE_BYTES = 10_000_000


def is_inlined_in_prompt(uri: str, details: dict) -> bool:
    """Return True when a scope URI is already delivered verbatim in the sealed prompt."""
    return any("definition" in source and source.get("indexed_skill") is not True and uri in (source["uri"], source["uri"] + "/SKILL.md")
               for source in details["sources"])


def is_optional_reference(uri: str, details: dict) -> bool:
    """Require every source to declare an optional reference or belong to an indexed Skill."""
    sources = details.get("sources") or ()
    if not sources or is_inlined_in_prompt(uri, details):
        return False
    for source in sources:
        base = source.get("uri") if "definition" in source and source.get("optional_reference") is True else None
        if not isinstance(base, str) or not base.startswith("definitions/"):
            return False
        if source.get("indexed_skill") is True:
            if not (base.startswith("definitions/shared-skills/") and uri.startswith(base + "/") and uri[len(base) + 1:]):
                return False
            continue
        prefix = base + "/references/"
        if not uri.startswith(prefix) or not uri[len(prefix):]:
            return False
    return True


def is_required_attachment(uri: str, details: dict) -> bool:
    """Whether this attachment needs an accessible channel outside the inline prompt."""
    return not is_inlined_in_prompt(uri, details) and not is_optional_reference(uri, details)


def exhaustive_uris(scope: dict) -> frozenset[str]:
    """Only the host may opt specific fixed files into exhaustive delivery."""
    selected = frozenset(scope.get("exhaustive_ingestion", ()))
    if selected - scope.get("files", {}).keys() - (scope.get("external_artifacts", {}).keys() - {"experiments"}):
        raise ValueError("Exhaustive ingestion requires exact scoped files")
    return selected


def _check_resource_sources(uri: str, details: dict) -> None:
    sources = details["sources"]
    evidence = [source for source in sources if source.get("kind") == "operator_evidence"]
    if not evidence and not uri.startswith("operator-evidence/"):
        return
    if len(evidence) != 1 or len(sources) != 1:
        raise ValueError("Task MCP operator evidence requires its own read-only source")
    source = evidence[0]
    if (uri != operator_evidence_uri(source["ordinal"], source["sha256"])
            or source["sha256"] != details["sha256"] or source["size"] != details["size"]
            or details.get("asset_path", uri) != uri):
        raise ValueError("Task MCP operator evidence differs from its sealed source")


class _SnapshotResource:
    """Keep the verified hash table of a bounded task snapshot in memory."""

    def __init__(self, root: Path, name: str, size: int, expected: str, *, sealed: bool = False):
        self.file = VerifiedBlockFile(root, name, git_blobs._PAGE_BYTES, sealed, "Task MCP")
        self.size = size
        self.blocks: list[bytes] = []
        builder = git_blobs._LineIndexBuilder()
        with self.file.open(size) as source:
            if source.scan(self.blocks.append, on_block=builder.feed) != expected:
                raise ValueError("Task MCP snapshot resource differs from its scope identity")
        self.line_index = builder.finish(size)
        self.line_offsets = self.line_index.line_offsets

    def read(self, start: int, end: int) -> bytes:
        with self.file.open(self.size) as source:
            return source.read(start, end, self.blocks.__getitem__)

    def read_cached(self, start: int, end: int, cache: dict[int, bytes]) -> bytes:
        if start == end:
            return b""
        first, last = start // git_blobs._PAGE_BYTES, (end - 1) // git_blobs._PAGE_BYTES
        chunks: list[bytes] = []
        for idx in range(first, last + 1):
            block = cache.get(idx)
            if block is None:
                offset = idx * git_blobs._PAGE_BYTES
                block = self.read(offset, min(offset + git_blobs._PAGE_BYTES, self.size))
                cache[idx] = block
            offset = idx * git_blobs._PAGE_BYTES
            chunks.append(block[max(0, start - offset):end - offset])
        return chunks[0] if len(chunks) == 1 else b"".join(chunks)


def packet_resource(entry: dict) -> _SnapshotResource:
    return _SnapshotResource(Path(entry["root"]), entry["git_object"], entry["size"], entry["sha256"], sealed=True)


class _GitBlobResource:
    """Lazy zero-copy repository file backed by a pinned Git blob OID."""

    def __init__(self, store: git_object_store._GitObjectStore | git_proxy._RemoteGitObjectStore, oid: str, size: int):
        self.store = store
        self.oid = oid
        self.size = size
        self._sha256: str | None = None

    @property
    def sha256(self) -> str:
        if self._sha256 is None:
            _, digest = self.store.read_blob_digest(self.oid, self.size)
            self._sha256 = digest
        return self._sha256

    @property
    def line_index(self) -> git_blobs._LineIndex:
        return self.store.read_blob_line_index(self.oid, self.size)

    @property
    def line_offsets(self) -> array:
        return self.line_index.line_offsets

    def read(self, start: int, end: int) -> bytes:
        data = self.store.read_blob_bytes(self.oid, self.size)
        return data[start:end]

    def read_cached(self, start: int, end: int, cache: dict[int, bytes]) -> bytes:
        del cache
        return self.read(start, end)


def repo_resource(contents: dict, uri: str) -> _SnapshotResource | _GitBlobResource:
    resource = contents[uri]
    if not isinstance(resource, _SnapshotResource | _GitBlobResource):
        raise TypeError(f"Expected repository resource for {uri!r}")
    return resource


class _ExternalArtifact:
    def __init__(self, descriptor: dict, *, verify_all_blocks: bool = False):
        self.handle = descriptor["handle"]
        self.root = Path(descriptor["grant_root"])
        self.tables = Path(descriptor["block_table_dir"])
        if not self.root.is_absolute() or not self.tables.is_absolute():
            raise ValueError("External artifacts require absolute grant and block table directories")
        self.store = LocalReadOnlyArtifactStore()
        source = self.handle.get("provenance")
        self._opaque = (descriptor.get("untrusted_writer_submission") is True
                        or (isinstance(source, dict) and source.get("untrusted_writer_submission") is True))
        with self._access():
            self.store.verify(self.handle, grant_root=self.root, block_table_dir=self.tables, verify_all_blocks=verify_all_blocks)

    @contextmanager
    def _access(self):
        # Filesystem failures can include the private locator, even before the first read.
        try:
            yield
        except (OSError, ValueError) as error:
            if self._opaque:
                raise ValueError("Requested submission is unavailable or differs from its sealed grant") from None
            if isinstance(error, OSError):
                raise ValueError("External artifact is unavailable under its grant") from None
            raise

    def metadata(self) -> dict:
        entry = {"kind": "external_artifact", "size": self.handle["size_bytes"], "sha256": self.handle["sha256"],
                 "media_type": self.handle["media_type"], "format_hint": self.handle["format_hint"],
                 "has_derived_index": bool(self.handle.get("derived_index")), "inlined_in_prompt": False}
        source = self.handle["provenance"]
        if source.get("provenance") in (experiments.PROVENANCE_HOST_OBSERVATION, experiments.PROVENANCE_WRITER_SUBMISSION,
                                         experiments.PROVENANCE_WRITER_COMMENTARY):
            entry.update(provenance=source["provenance"], clipped=source.get("clipped") is True)
            if source.get("untrusted_writer_submission") is True:
                entry["untrusted_writer_submission"] = True
        return entry

    def read(self, start: int, end: int) -> bytes:
        with self._access():
            return self.store.read_slice(self.handle, grant_root=self.root, block_table_dir=self.tables,
                                         offset=start, max_bytes=end - start)


MAX_EXTERNAL_ARTIFACTS = 32


def remaining_external_slots(grants: dict) -> int:
    """Count sealed workspace members separately from ordinary artifact grants."""
    grants = {uri: entry for uri, entry in grants.items() if not uri.startswith("packet/")}
    ordinary = 0
    for uri, descriptor in grants.items():
        match = re.fullmatch(r"workspace/evidence-([A-Za-z0-9_-]{1,64})/.+", uri)
        if match is None:
            ordinary += 1
            continue
        handle = descriptor["handle"]
        owner = grants.get(f"workspace/ws-{match[1]}.md")
        provenance = handle.get("provenance")
        if (not owner or owner["grant_root"] != descriptor["grant_root"]
                or handle.get("locator") != uri.removeprefix("workspace/")
                or handle.get("sealed_readonly") is not True
                or not isinstance(provenance, dict) or provenance.get("run_id") != match[1]
                or provenance.keys() - {"run_id", "provenance", "clipped", "untrusted_writer_submission"}):
            raise ValueError("Evidence directory member lacks its sealed workspace grant")
    limit = mcp_cleanup.SCOPE_SCHEMA["properties"]["external_artifacts"]["maxProperties"]
    return min(MAX_EXTERNAL_ARTIFACTS - ordinary, limit - len(grants))


class ExperimentResources:
    """Resolve only the reserved virtual namespace. Its raw descriptor contains private host paths."""

    def __init__(self, scope: dict):
        grants = scope.get("external_artifacts", {})
        self.descriptor = grants.get("experiments")
        self._catalog: experiments.Catalog | None = None
        if (any(name.startswith("experiments/") for name in grants)
                or any(name == "experiments" or name.startswith("experiments/") for name in scope.get("files", {}))):
            raise ValueError("Experiment namespace overlaps another grant")

    def directory(self, uri: str) -> dict:
        if self.descriptor is None:
            return {"kind": "directory", "entries": [], "note": "No experiment catalog attached to this run"}
        directory = self.resolve(uri)
        if directory["kind"] != "directory":
            raise ValueError("File supplied to list. Call read instead.")
        return directory

    def resolve(self, uri: str) -> dict:
        if self.descriptor is None:
            raise ValueError("Unknown experiment catalog")
        if self._catalog is None:
            self._catalog = experiments.load_catalog(self.descriptor)
        return experiments.resolve_catalog_uri(self._catalog, uri)

    def file(self, uri: str) -> dict:
        resource = self.resolve(uri)
        if resource["kind"] != "file":
            raise ValueError("Use list to navigate experiment directories")
        return resource


def _external_resources(document: dict, *, verify_all_blocks: bool = False) -> dict[str, _ExternalArtifact]:
    resources = {}
    grants = document.get("external_artifacts", {})
    if remaining_external_slots(grants) < 0:
        raise ValueError("Combined external artifacts exceed handle limit")
    for uri, descriptor in grants.items():
        definition_bundles.relative_path(uri, "External artifact")
        if uri in document["files"]:
            raise ValueError("External artifact URI already exists in the task scope")
        resources[uri] = _ExternalArtifact(descriptor, verify_all_blocks=verify_all_blocks)
    return resources


def validate_scope(document: dict) -> frozenset[str]:
    cache = verification_cache.current()
    if cache is not None:
        vkey = (mcp_cleanup.read_scope, "validated_doc", canonical_sha256(document))
        if vkey in cache:
            return exhaustive_uris(document)
        contracts.validate(document, mcp_cleanup.SCOPE_SCHEMA, "Task MCP scope")
        mcp_cleanup.check_scope_capacity(document)
        cache[vkey] = True
        if "repo_view" in document:
            cache[(mcp_cleanup.read_scope, "validated_repo_view", canonical_sha256(document["repo_view"]))] = True
        return exhaustive_uris(document)
    contracts.validate(document, mcp_cleanup.SCOPE_SCHEMA, "Task MCP scope")
    mcp_cleanup.check_scope_capacity(document)
    return exhaustive_uris(document)


def packet_files(document: dict) -> dict:
    files = document.get("packet_files", {})
    identities, commits = {}, {}
    paths, origins = set(), set()
    for uri, entry in files.items():
        definition_bundles.relative_path(uri, "Packet source")
        _, side, path = uri.split("/", 2)
        paths.add(path)
        origins.add((entry["root"], entry["packet_sha256"]))
        if uri in document["files"] or uri in document.get("external_artifacts", {}) or not Path(entry["root"]).is_absolute():
            raise ValueError("Invalid or overlapping packet source grant")
        identity = entry["sha256"], entry["size"]
        if (identities.setdefault(entry["git_object"], identity) != identity
                or commits.setdefault(side, entry["commit"]) != entry["commit"] or len(origins) > 1):
            raise ValueError("Inconsistent packet source identity")
    if len(paths) > 500 or sum(size for _, size in identities.values()) > _MAX_RESOURCE_BYTES:
        raise ValueError("Oversized review packet grant")
    return files


def evidence_selectors(document: dict) -> dict[str, str]:
    selectors: dict[str, str] = {}
    for uri, details in document["files"].items():
        sources = details["sources"]
        if len(sources) == 1 and sources[0].get("kind") == "operator_evidence":
            selector = f"operator-evidence/{sources[0]['ordinal']:04d}"
            if selector in selectors or selector in document["files"] or selector in document.get("external_artifacts", {}):
                raise ValueError("Duplicate operator evidence selector in Task MCP scope")
            selectors[selector] = uri
    return selectors


def _snapshot(contents: dict | None, uri: str, root: Path, name: str, details: dict, *, sealed: bool) -> None:
    size, expected = details["size"], details["sha256"]
    if contents is not None:
        contents[uri] = _SnapshotResource(root, name, size, expected, sealed=sealed)
        return
    # Readback needs a streaming identity check, without block tables or line indexes.
    with VerifiedBlockFile(root, name, git_blobs._PAGE_BYTES, sealed, "Task MCP").open(size) as source:
        if source.scan(lambda _: None) != expected:
            raise ValueError("Task MCP snapshot resource differs from its scope identity")


def verify_files(document: dict, scope: Path | None, contents: dict | None = None) -> None:
    shared = mcp_cleanup.shared_scope_root(document, scope) if document["schema_version"] == 2 else None
    total = 0
    for uri, details in document["files"].items():
        definition_bundles.relative_path(uri, "Task MCP")
        _check_resource_sources(uri, details)
        if shared is not None:
            _snapshot(contents, uri, shared, details["relative_path"], details, sealed=True)
            continue
        size = details["size"]
        total += size
        if total > _MAX_RESOURCE_BYTES:
            raise ValueError("Task MCP scope content is oversized or differs from its identity")
        if "asset_path" in details:
            if scope is None:
                raise ValueError("Task MCP file-backed scope requires its original run path")
            relative = definition_bundles.relative_path(details["asset_path"], "Task MCP asset")
            assets = mcp_cleanup.snapshot_assets(scope, document["run_id"])
            name = (assets / relative).relative_to(scope.parent).as_posix()
            _snapshot(contents, uri, scope.parent, name, details, sealed=False)
            continue
        content = base64.b64decode(details["content_base64"], validate=True)
        if len(content) != size or hashlib.sha256(content).hexdigest() != details["sha256"]:
            raise ValueError("Task MCP scope content is oversized or differs from its identity")
        if contents is not None:
            contents[uri] = content


def verify_repo(document: dict, contents: dict | None = None, *, use_proxy: bool = False) -> None:
    repo = document["repo_view"]
    root = Path(repo["root"])
    if not root.is_absolute() or not Path(repo["repository"]).is_absolute() or ".git" in (part.lower() for part in root.parts):
        raise ValueError("Invalid repository root or inventory size")
    repo_views.verify_repo_materialization(repo, check_store_isolation=not use_proxy)
    if any(uri == "repo" or uri.startswith("repo/") for uri in document.get("external_artifacts", {}).keys() | document["files"].keys()):
        raise ValueError("Repository resource namespace overlaps another grant")
    if repo.get("mode") == "git-objects":
        if contents is None:
            with closing(git_object_store._GitObjectStore(Path(repo["git_dir"]))) as store:
                repo_views.verified_git_index(repo, store)
        return
    if sum(item["size"] for item in repo["files"].values()) > repo_views.MAX_REPO_BYTES:
        raise ValueError("Invalid repository root or inventory size")
    for name, item in repo["files"].items():
        relative = definition_bundles.relative_path(name, "Repository view")
        if ".git" in (part.lower() for part in relative.parts):
            raise ValueError("Forbidden repository control path")
        _snapshot(contents, "repo/" + name, root, name, item, sealed=True)


def verify_scope_readback(scope: dict, *, scope_path: Path) -> None:
    """Reopen an authenticated scope without constructing a serving URI table."""
    validate_scope(scope)
    experiments = ExperimentResources(scope)
    _external_resources(scope, verify_all_blocks=True)
    if "repo_view" in scope:
        verify_repo(scope)
    verify_files(scope, scope_path)
    if experiments.descriptor is not None:
        experiments.resolve("experiments")
    packet_files(scope)
    evidence_selectors(scope)


MAX_CONTEXT_ARTIFACT_BYTES = 8 * 1024 * 1024
_MAX_OUTLINE_BYTES = 256 * 1024
_MAX_SYMBOLS = 512
_MAX_SYMBOL_LENGTH = 256
_OUTLINE_LANGUAGES = {
    ".py": "python", ".pyi": "python", ".rs": "rust", ".go": "go",
    **dict.fromkeys((".cpp", ".cxx", ".cc", ".hpp", ".hxx", ".hh", ".h", ".C"), "cpp"),
    ".cu": "cuda", ".cuh": "cuda",
    **dict.fromkeys((".ts", ".mts", ".cts"), "typescript"), ".tsx": "tsx",
    **dict.fromkeys((".js", ".jsx", ".cjs", ".mjs"), "javascript"),
}
_OUTLINE_LIMITS = GitLimits(stdout=512 * 1024, timeout=2, stderr=0)
_LEXICAL_DECLARATION = re.compile(
    r"^[ \t]*(?:export[ \t]+)?(?:async[ \t]+)?(def|class|function|fn|struct|interface|func)[ \t]+([^\W\d]\w*)"
)


def _directory_path(path: str) -> str:
    if isinstance(path, str) and path.endswith("/") and path != "/" and not path.endswith("//"):
        return path[:-1]
    return path


def _python_declarations(tree: ast.Module):
    pending: list[tuple[ast.AST, str]] = [(tree, "")]
    while pending:
        node, prefix = pending.pop()
        if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            name = prefix + node.name
            if len(name) > _MAX_SYMBOL_LENGTH:
                raise ValueError("Qualified symbol name exceeds outline limit")
            start = min((item.lineno for item in node.decorator_list), default=node.lineno)
            yield {"name": name, "kind": "class" if isinstance(node, ast.ClassDef) else "function",
                   "start_line": start, "end_line": node.end_lineno}
            prefix = name + "."
        pending.extend((child, prefix) for child in ast.iter_child_nodes(node))


def _lexical_declarations(text: str):
    # Match the source reader's CR/LF semantics. A lexical match proves only one line.
    for number, line in enumerate(io.StringIO(text, newline=None), 1):
        if match := _LEXICAL_DECLARATION.match(line):
            if len(match[2]) > _MAX_SYMBOL_LENGTH:
                raise ValueError("Symbol name exceeds outline limit")
            yield {"name": match[2], "kind": match[1], "start_line": number, "end_line": number}


def _outline_parser(source: str, size: int) -> tuple[str, str]:
    language = _OUTLINE_LANGUAGES.get(Path(source).suffix, "text")
    if size > _MAX_OUTLINE_BYTES or language == "text":
        return language, "lexical"
    if language == "python":
        return language, "python"
    # Never let a relative PATH entry select a program in the task working directory.
    search = os.pathsep.join(p for p in os.get_exec_path() if os.path.isabs(p))
    executable = shutil.which("ast-grep", path=search)
    return language, executable if executable and os.path.isabs(executable) else "lexical"


def _ast_grep_declarations(raw: bytes, language: str, executable: str) -> list[dict]:
    # ast-grep 0.51 uses the C++ grammar for kernel declarations. Ignore project configuration.
    grammar = "cpp" if language == "cuda" else language
    command = [executable, "outline", "--json=stream", "--stdin", "--lang", grammar, "--config", os.devnull]
    code, output, _ = git_commands.run(command, {}, _OUTLINE_LIMITS, input_data=raw, cwd=Path(os.sep))
    if code:
        raise ValueError("Outline unavailable")
    document = json.loads(output)
    if document["path"] != "STDIN" or document["language"].lower() != grammar or not isinstance(document["items"], list):
        raise ValueError("Unexpected outline response")
    # Use the same CR, LF and CRLF boundaries as read(). Never project a file path or signature.
    breaks = array("I", (match.end() for match in git_blobs._LINE_BREAK_RE.finditer(raw)))
    rows = []

    def append(item: dict, prefix: str = "") -> None:
        span = item["range"]["byteOffset"]
        start, end = span["start"], span["end"]
        name, kind = item["name"], item["symbolType"]
        if (type(start) is not int or type(end) is not int or not 0 <= start < end <= len(raw)
                or not isinstance(name, str) or not name or len(prefix + name) > _MAX_SYMBOL_LENGTH
                or raw.find(name.encode(), start, end) < 0 or not re.fullmatch("[a-z_]{1,32}", kind)):
            raise ValueError("Invalid outline declaration")
        rows.append({"name": prefix + name, "kind": kind, "start_line": 1 + bisect_right(breaks, start),
                     "end_line": 1 + bisect_right(breaks, end - 1)})

    pending: list[tuple[object, str]] = [(item, "") for item in reversed(document["items"])]
    while pending:
        item, prefix = pending.pop()
        if not isinstance(item, dict):
            raise ValueError("Invalid outline declaration")
        append(item, prefix)
        if len(rows) > _MAX_SYMBOLS:
            return rows
        members = item.get("members")
        if members is not None:
            if not isinstance(members, list):
                raise ValueError("Invalid outline members")
            child_prefix = f"{prefix}{item['name']}."
            pending.extend((member, child_prefix) for member in reversed(members))
    return rows


def _declarations(raw: bytes, language: str, parser: str) -> tuple[str, list[dict]]:
    if b"\0" in raw:
        raise ValueError("Outline requires a text file")
    text = raw.decode("utf-8-sig")
    nodes = _lexical_declarations(text)
    used = "lexical"
    if parser == "python":
        with suppress(SyntaxError, ValueError, RecursionError), warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            warnings.simplefilter("ignore", DeprecationWarning)
            tree = ast.parse(text, filename="<task-mcp>")
            nodes = _python_declarations(tree)
            used = "python"
    elif parser != "lexical":
        with suppress(OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            nodes = _ast_grep_declarations(raw, language, parser)
            used = "ast-grep"
    symbols = []
    for row in nodes:
        if len(symbols) >= _MAX_SYMBOLS:
            raise ValueError("Symbol count exceeds outline limit. Use grep and line ranges.")
        symbols.append(row)
    symbols.sort(key=lambda row: row["start_line"])
    return used, symbols


def context_preview(source: str, raw: bytes) -> str:
    """Bound navigation hints independently of the sealed UTF-8 source."""
    if b"\0" in raw:
        raise ValueError(f"Context file must be UTF-8 without NUL bytes: {source}")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ValueError(f"Context file must be UTF-8: {source}") from error
    if source.endswith((".py", ".pyi")):
        try:
            parser, rows = _declarations(raw, *_outline_parser(source, len(raw)))
        except ValueError:
            return "Too many declarations for a symbol index."
        note = " (declaration lines only)" if parser == "lexical" else ""
        entries = [f"L{row['start_line']} {row['name']}" for row in rows[:16]]
        return f"read(symbol=...){note} " + " · ".join(entries)[:768]
    headings = []
    for number, line in enumerate(io.StringIO(text, newline=None), 1):
        if re.match(r"^#{1,6}\s+", line):
            headings.append(f"L{number} {line.strip()[:96]}")
            if len(headings) == 12:
                break
    return " · ".join(headings)[:768]
