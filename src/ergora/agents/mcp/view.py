"""Mount a verified resource view and resolve scoped tool requests."""

import codecs
import os
import time
from collections.abc import Callable, Sequence
from difflib import get_close_matches
from itertools import count
from pathlib import Path
from typing import Any, Unpack, cast

import ergora.agents.mcp.paging as mcp_paging
import ergora.agents.mcp.resources as mcp_resources
import ergora.agents.mcp.search as mcp_search
import ergora.definitions.bundles as definition_bundles
from ergora.agents.mcp import search_host, web_search
from ergora.agents.mcp.artifact_query import QUERY_TIMEOUT, QueryOptions, query_artifact
from ergora.agents.repository import git_blobs, git_object_store, git_proxy, repo_views
from ergora.configuration import validation as contracts
from ergora.evidence import mcp_cleanup
from ergora.storage.artifact_query import MAX_SECONDS, QUERY_ADAPTERS, bounded_integer
from ergora.storage.assets import fixed_directory, fsync_directory

_MAX_EXTERNAL_LINE_INDEX_BYTES = 10 << 20


_MAX_QUERIES = 256
QUERY_GUIDE = (
    "Use list() to find an exact external_artifact file URI outside experiments/. "
    "Use structured_filter for UTF-8 lines or sqlite_ro for SQLite. "
    "For ordinary files and line ranges use read(path=...). "
    "When available, use grep for repo/ literals and outline for code declarations."
)


class ResourceView:
    """A bounded, verified URI table. Tool arguments never address host files."""

    def __init__(self, document: dict, *, scope: Path | None = None):
        self._required_uris = mcp_resources.validate_scope(document)
        self.document = document
        self._enforce_response_limit: bool = "max_response_bytes" in document
        self.max_response_bytes: int = document.get("max_response_bytes", git_blobs._PAGE_BYTES)
        self.experiments = mcp_resources.ExperimentResources(document)
        # Only the host inventory advertises submissions. Keep exact-ID reads and
        # integrity checks on the full grant, outside generic discovery and hints.
        self._external_grants = mcp_resources._external_resources(document)
        self.external = {uri: resource for uri, resource in self._external_grants.items() if not resource._opaque}
        self.repo_files: dict[str, dict] = {}
        self._repo_text_lines: dict[str, int] = {}
        self._git_store: git_object_store._GitObjectStore | git_proxy._RemoteGitObjectStore | None = None
        self._scope = scope
        self._scope_digest: str | None = None
        self._query_slots = count()
        self.contents: dict[str, bytes | mcp_resources._SnapshotResource | mcp_resources._GitBlobResource] = {}
        self._read_spans: dict[str, list[tuple[int, int]]] = {}
        self._symbol_indexes: dict[tuple[str, str, str], tuple[str, list[dict]]] = {}
        self._line_indexes: dict[str, git_blobs._LineIndex] = {}
        try:
            if "repo_view" in document:
                self._mount_repo(document["repo_view"])
            mcp_resources.verify_files(document, scope, self.contents)
            if self.experiments.descriptor is not None:
                self.experiments.resolve("experiments")
            self.packet_files = mcp_resources.packet_files(document)
            self._evidence_selectors = mcp_resources.evidence_selectors(document)
            self._uri_to_selector = {uri: key for key, uri in self._evidence_selectors.items()}
            self._validate_list_entry_limits()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self._git_store is not None:
            self._git_store.close()

    def __enter__(self) -> "ResourceView":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _content(self, path: str):
        if path.startswith("experiments/"):
            return mcp_resources._ExternalArtifact(self.experiments.file(path))
        if path in self._external_grants:
            return self._external_grants[path]
        if path not in self.contents and (entry := self.packet_files.get(path)):
            self.contents[path] = mcp_resources.packet_resource(entry)
        return self.contents[path]

    def has_repo_line(self, path: str, line: int) -> bool:
        uri = f"repo/{path}"
        if uri not in self.repo_files or line <= 0:
            return False
        if uri not in self._repo_text_lines:
            resource = mcp_resources.repo_resource(self.contents, uri)
            step = git_blobs._PAGE_BYTES
            blocks = (resource.read(i, min(i + step, resource.size)) for i in range(0, resource.size, step))
            try:
                text = all("\0" not in chunk for chunk in codecs.iterdecode(blocks, "utf-8"))
            except UnicodeDecodeError:
                text = False
            self._repo_text_lines[uri] = resource.line_index.total_lines if text else 0
        return line <= self._repo_text_lines[uri]

    def _min_read_envelope_bytes(self, name: str, entry: dict) -> int:
        size = entry["size"]
        content_obj = self.contents.get(name)
        total_lines = content_obj.line_index.total_lines if isinstance(content_obj, mcp_resources._SnapshotResource) else size
        probe = {
            "uri": name,
            "sha256": entry.get("sha256", "0" * 64),
            "size": size,
            **({k: entry[k] for k in ("commit", "packet_sha256") if k in entry}
               if entry.get("kind") == "packet_file" else {}),
            "offset": max(0, size - 1),
            "encoding": "utf-8",
            "content": "X" if size else "",
            "next_offset": max(size, 1000) if size > 1 else None,
            "start_line": total_lines if size else None,
            "end_line": total_lines if size else None,
            "total_lines": total_lines if size else 0,
            "next_line": max(total_lines, 1000) if size > 1 else None,
            "eof": size <= 1,
            **({"unread_ranges": [[1, max(1, total_lines)]] if size > 1 else []} if name in self._required_uris else {}),
        }
        return mcp_paging._serialized_response_bytes(probe)

    def _validate_list_entry_limits(self) -> None:
        all_names = self.contents.keys() | self._external_grants.keys() | self.packet_files.keys()
        worst_next = max(len(all_names), 1000)
        for name in all_names:
            entry = self._list_entry(name)
            if mcp_paging._serialized_response_bytes({"files": [entry], "next_offset": worst_next}) > self.max_response_bytes:
                raise ValueError("Task resource metadata exceeds the list page limit")
            if (self._enforce_response_limit and entry.get("kind") != "directory"
                    and self._min_read_envelope_bytes(name, entry) > self.max_response_bytes):
                raise ValueError("Task MCP read response metadata exceeds response byte limit")

    def _mount_repo(self, repo: dict) -> None:
        socket_env = os.environ.get(git_proxy.GIT_STORE_SOCKET_ENV, "").strip()
        use_proxy = repo.get("mode") == "git-objects" and bool(socket_env)
        mcp_resources.verify_repo(self.document, self.contents, use_proxy=use_proxy)
        if repo.get("mode") == "git-objects":
            self._mount_git_repo(repo, proxy_socket=Path(socket_env) if use_proxy else None)
        else:
            self.repo_files = {"repo/" + name: item for name, item in repo["files"].items()}

    def _mount_git_repo(self, repo: dict, *, proxy_socket: Path | None = None) -> None:
        if proxy_socket is not None:
            token = os.environ.get(git_proxy.GIT_STORE_AUTH_ENV, "").strip()
            store: git_object_store._GitObjectStore | git_proxy._RemoteGitObjectStore = git_proxy._RemoteGitObjectStore(
                proxy_socket,
                token=token,
                materialization_sha256=repo["materialization_sha256"],
            )
        else:
            store = git_object_store._GitObjectStore(Path(repo["git_dir"]))
        self._git_store = store
        if isinstance(store, git_object_store._GitObjectStore):
            objects = repo_views.verified_git_index(repo, store)
        else:
            objects = store.index_objects(repo["commit"], repo["paths"], repo.get("overlay", {}), repo["tree_sha"])
            if git_blobs._git_inventory_sha256(objects) != repo["inventory_sha256"]:
                raise ValueError("Repository inventory differs from its sealed descriptor")
        for name, (oid, size) in objects.items():
            relative = definition_bundles.relative_path(name, "Repository view")
            uri = "repo/" + name
            if ".git" in (part.lower() for part in relative.parts):
                raise ValueError("Forbidden repository control path")
            self.contents[uri] = mcp_resources._GitBlobResource(store, oid, size)
            self.repo_files[uri] = {"size": size, "git_object": oid}

    @classmethod
    def load(cls, path: Path, expected: str):
        view = cls(mcp_cleanup.read_scope(path, expected), scope=path)
        view._scope_digest = expected
        return view

    def web_search(self, query: str, source: web_search.Source = "github") -> dict:
        if self._scope_digest is None or self.document.get("network") != ["web_search"]:
            raise ValueError(
                "Public search requires an authenticated web_search grant. "
                "Do not retry; request host authorization or proceed with local workspace evidence."
            )
        return search_host.request(self._scope_digest, query, source, self.max_response_bytes)

    def _list_entry(self, name: str) -> dict:
        if name == "experiments":
            return {"uri": name, "kind": "directory"}
        if name.startswith("experiments/"):
            member = self.experiments.file(name)
            return {**{k: v for k, v in member.items() if k not in ("handle", "grant_root", "block_table_dir")},
                    "kind": "external_artifact", "size": member["size_bytes"]}
        if entry := self.packet_files.get(name):
            return {"uri": name, "kind": "packet_file", "inlined_in_prompt": False,
                    **{k: v for k, v in entry.items() if k != "root"}}
        if name in self.repo_files:
            return {"uri": name, **self.repo_files[name], "kind": "repo_file", "inlined_in_prompt": False,
                    **{k: v for k, v in self.document["repo_view"].items() if k in ("commit", "overlay_sha256")}}
        contract = {"exhaustive_ingestion": True} if name in self._required_uris else {}
        if name in self._external_grants:
            return {"uri": name, **self._external_grants[name].metadata(), **contract}
        raw = self.document["files"][name]
        details = {key: raw[key] for key in ("sha256", "size", "sources")}
        entry = {"uri": name, **details, **contract, "inlined_in_prompt": mcp_resources.is_inlined_in_prompt(name, raw)}
        if mcp_resources.is_optional_reference(name, raw):
            entry["optional_reference"] = True
        if selector := self._uri_to_selector.get(name):
            entry["selector"] = selector
        return entry

    def _symbols(self, path: str, *, for_read: bool = False) -> tuple[str, list[dict]]:
        if not isinstance(path, str):
            raise ValueError("Expected a resource URI")
        if path in self.packet_files:
            entry = self.packet_files[path]
            if entry["size"] > mcp_resources._MAX_OUTLINE_BYTES:
                raise ValueError("Packet file exceeds outline limit. Use line ranges.")
            return self._cached_declarations(self._content(path), entry["size"], entry["sha256"], path)
        if path in self.external and path.startswith("context/"):
            resource = self.external[path]
            source = resource.handle["provenance"].get("source")
            size = resource.handle["size_bytes"]
            python = isinstance(source, str) and source.endswith((".py", ".pyi"))
            if for_read and not python:
                raise ValueError("Context symbol reads require a sealed Python file")
            if size > mcp_resources.MAX_CONTEXT_ARTIFACT_BYTES:
                raise ValueError("Context file exceeds outline limit. Use line ranges.")
            return self._cached_declarations(resource, size, resource.handle["sha256"], source if isinstance(source, str) else "")
        if path not in self.repo_files:
            raise ValueError("Structural navigation requires an authorized frozen repo/ file, packet/ file or context/ file")
        resource = mcp_resources.repo_resource(self.contents, path)
        if resource.size > mcp_resources._MAX_OUTLINE_BYTES:
            raise ValueError("File exceeds outline limit. Use grep and line ranges.")
        identity = self.repo_files[path]
        return self._cached_declarations(resource, resource.size, identity.get("git_object") or identity["sha256"], path)

    def _cached_declarations(self, resource, size: int, digest: str, source: str) -> tuple[str, list[dict]]:
        language, parser = mcp_resources._outline_parser(source, size)
        key = (digest, language, parser)
        if key not in self._symbol_indexes:
            index = mcp_resources._declarations(resource.read(0, size), language, parser)
            if len(self._symbol_indexes) >= 32:
                del self._symbol_indexes[next(iter(self._symbol_indexes))]
            self._symbol_indexes[key] = index
        return self._symbol_indexes[key]

    def outline(self, path: str, offset: int = 0) -> dict:
        """Page qualified declarations without delivering any source bytes."""
        parser, rows = self._symbols(path)
        contracts.validate(offset, {"type": "integer", "minimum": 0, "maximum": len(rows)}, "Outline offset")

        def page(count: int) -> dict:
            end = offset + count
            return {"uri": path, "parser": parser, "symbols": [row.copy() for row in rows[offset:end]],
                    "next_offset": end if end < len(rows) else None}

        count = mcp_paging._max_fitting(len(rows) - offset, lambda n: mcp_paging._serialized_response_bytes(page(n)) <= self.max_response_bytes)
        result = page(count)
        if (not count and offset < len(rows)) or mcp_paging._serialized_response_bytes(result) > self.max_response_bytes:
            raise ValueError("Outline metadata exceeds response limit")
        return result

    def _symbol_range(self, path: str, symbol: str) -> tuple[int, int]:
        if not isinstance(symbol, str) or not 0 < len(symbol) <= mcp_resources._MAX_SYMBOL_LENGTH:
            raise ValueError("Expected a qualified symbol name")
        parser, rows = self._symbols(path, for_read=True)
        simple = all(part.isidentifier() for part in symbol.split("."))
        if not simple and parser != "ast-grep":
            raise ValueError("Expected a qualified symbol name")
        matches = [row for row in rows if row["name"] == symbol or (simple and row["name"].rsplit(".", 1)[-1] == symbol)]
        if not matches:
            raise ValueError("Unknown symbol. Call outline(path) to inspect declarations.")
        if len(matches) != 1:
            raise ValueError("Ambiguous symbol. Use a unique qualified name or explicit line range.")
        return matches[0]["start_line"], matches[0]["end_line"]

    def _list_experiments(self, path: str, offset: int, max_entries: int) -> dict:
        directory = self.experiments.directory(path)
        entries = directory["entries"]
        inventory = directory.get("opaque_inventory", [])
        total = len(entries) + len(inventory)
        if offset > total:
            raise ValueError("List offset exceeds the selected directory")

        def page(count: int) -> dict:
            end = offset + count
            result = {"files": entries[offset:end], "next_offset": end if end < total else None}
            if "note" in directory:
                result["note"] = directory["note"]
            if inventory:
                result["opaque_inventory"] = [
                    {k: item[k] for k in ("opaque_id", "detected_format", "size_bytes")}
                    for item in inventory[max(0, offset - len(entries)):max(0, end - len(entries))]
                ]
            return result

        count = mcp_paging._max_fitting(min(max_entries, total - offset),
                                        lambda n: mcp_paging._serialized_response_bytes(page(n)) <= self.max_response_bytes)
        if not count and offset < total:
            raise ValueError("Experiment resource metadata exceeds the list page limit")
        return page(count)

    def list(self, path: str = "", offset: int = 0, max_entries: int = 100, compact: bool = True) -> dict:
        path = mcp_resources._directory_path(path)
        if path:
            definition_bundles.relative_path(path, "Task MCP")
        contracts.validate(offset, {"type": "integer", "minimum": 0}, "List offset")
        contracts.validate(max_entries, {"type": "integer", "minimum": 1, "maximum": 100}, "List page size")
        if path == "experiments" or path.startswith("experiments/"):
            return self._list_experiments(path, offset, max_entries)
        names = [name for name in sorted(self.contents.keys() | self.external.keys() | self.packet_files.keys())
                 if not path or name.startswith(path + "/")]
        if path and not names and not (path == "repo" and "repo_view" in self.document):
            if path in self.contents or path in self.external or path in self.packet_files:
                raise ValueError(f"File supplied to list. Call read(path={path!r}) instead.")
            raise ValueError(
                "Unknown task resource directory. Call list() to inspect available root directories."
            )
        if offset > len(names):
            raise ValueError("List offset exceeds the selected directory")
        def page(entries: list[dict], next_offset: int | None) -> dict:
            if compact and len(entries) > 1 and all(row["uri"] in self.repo_files for row in entries):
                rows = [{k: v for k, v in row.items() if k not in ("kind", "commit")} for row in entries]
                return {"files": rows, "next_offset": next_offset, "kind": "repo_file", "commit": entries[0]["commit"]}
            return {"files": entries, "next_offset": next_offset}

        selected: list[dict] = []
        for name in names[offset:offset + max_entries]:
            entry = self._list_entry(name)
            candidate_next = offset + len(selected) + 1 if offset + len(selected) + 1 < len(names) else None
            if mcp_paging._serialized_response_bytes(page([*selected, entry], candidate_next)) > self.max_response_bytes:
                if not selected:
                    raise ValueError("Task resource metadata exceeds the list page limit")
                break
            selected.append(entry)
        return page(selected, offset + len(selected) if offset + len(selected) < len(names) else None)

    def _block_reader(
        self,
        content: bytes | mcp_resources._SnapshotResource | mcp_resources._GitBlobResource | mcp_resources._ExternalArtifact,
        size: int,
        cache: dict[int, bytes],
    ) -> Callable[[int, int], bytes]:
        if isinstance(content, bytes):
            return lambda start, end: content[start:end]
        if isinstance(content, mcp_resources._SnapshotResource | mcp_resources._GitBlobResource):
            return lambda start, end: content.read_cached(start, end, cache)

        def read_external(start: int, end: int) -> bytes:
            if start == end:
                return b""
            idx = start // git_blobs._PAGE_BYTES
            block_start = idx * git_blobs._PAGE_BYTES
            block_end = min(block_start + git_blobs._PAGE_BYTES, size)
            if idx == (end - 1) // git_blobs._PAGE_BYTES:
                if idx in cache:
                    return cache[idx][start - block_start:end - block_start]
                if start == block_start and end == block_end:
                    block = content.read(block_start, block_end)
                    cache[idx] = block
                    return block
            return content.read(start, end)

        return read_external

    def _line_index_for(
        self,
        uri: str,
        content: bytes | mcp_resources._SnapshotResource | mcp_resources._GitBlobResource | mcp_resources._ExternalArtifact,
        size: int,
        read_block: Callable[[int, int], bytes],
        *,
        allow_external_scan: bool,
    ) -> git_blobs._LineIndex | None:
        if isinstance(content, mcp_resources._SnapshotResource | mcp_resources._GitBlobResource):
            return content.line_index
        if uri in self._line_indexes:
            return self._line_indexes[uri]
        if isinstance(content, bytes):
            index = git_blobs._build_line_index(size, read_block)
            self._line_indexes[uri] = index
            return index
        if not allow_external_scan or size > _MAX_EXTERNAL_LINE_INDEX_BYTES:
            return None
        block_bytes = content.handle["block_bytes"]
        read_step = block_bytes * max(1, git_blobs._PAGE_BYTES // block_bytes)
        index = git_blobs._build_line_index(size, content.read, read_step=read_step)
        self._line_indexes[uri] = index
        return index

    def _resolve_read_uri(self, path: str) -> str:
        if path == "experiments" or path.startswith("experiments/"):
            self.experiments.file(path)
            return path
        canonical = self._evidence_selectors.get(path, path)
        if canonical not in self.contents and canonical not in self._external_grants and canonical not in self.packet_files:
            hint = ""
            if len(path) <= 512:
                definition_bundles.relative_path(path, "Task MCP")
                candidates = sorted(self.contents.keys() | self.external.keys() | self.packet_files.keys() | self._evidence_selectors.keys())
                matches = get_close_matches(path, candidates, n=1)
                if matches:
                    matched = self._evidence_selectors.get(matches[0], matches[0])
                    selector = self._uri_to_selector.get(matched)
                    hint = f" Closest available URI: {matched}" + (f" (selector: {selector})" if selector else "")
            display = path[:256] + ("..." if len(path) > 256 else "")
            raise ValueError(f"Unknown task resource: {display!r}. Call list() to inspect valid URIs.{hint}")
        definition_bundles.relative_path(canonical, "Task MCP")
        return canonical

    def _global_required_hint(
        self, current_uri: str, candidate_spans: "list[tuple[int, int]]",
    ) -> tuple[int, dict[str, Any] | None]:
        missing: list[tuple[str, int]] = []
        for uri in sorted(self._required_uris):
            spans = candidate_spans if uri == current_uri else self._read_spans.get(uri, [])
            req_size = int(self._list_entry(uri)["size"])
            first_gap = mcp_paging._first_unread_offset(req_size, spans)
            if first_gap is not None:
                missing.append((uri, first_gap))
        if not missing:
            return 0, None
        next_uri, next_off = missing[0]
        return len(missing), {
            "selector": self._uri_to_selector.get(next_uri, next_uri),
            "offset": next_off,
        }

    def read(self, path: str, offset: int | None = None, max_bytes: int | None = None, **options: Unpack[mcp_paging.ReadOptions]) -> dict:
        if unknown := options.keys() - mcp_paging.ReadOptions.__annotations__.keys():
            raise TypeError(f"Unknown read options: {sorted(unknown)}")
        start_line, end_line = options.get("start_line"), options.get("end_line")
        if offset is not None and (start_line is not None or end_line is not None):
            raise ValueError("Cannot combine start_line/end_line with offset")
        mcp_paging._validate_line_bounds(start_line, end_line)
        if (symbol := options.get("symbol")) is not None:
            first, last = self._symbol_range(path, symbol)
            if any(line is not None and not first <= line <= last for line in (start_line, end_line)):
                raise ValueError(f"Read lines outside symbol range [{first}, {last}]")
            start_line, end_line = start_line or first, end_line or last
        return self._read_range(path, offset, max_bytes, (start_line, end_line))

    def _read_range(self, path: str, offset: int | None, max_bytes: int | None,
                    lines: tuple[int | None, int | None]) -> dict:
        canonical = self._resolve_read_uri(path)
        start_line, end_line = lines
        line_mode = start_line is not None or end_line is not None
        if max_bytes is not None:
            contracts.validate(max_bytes, {"type": "integer", "minimum": 1, "maximum": git_blobs._PAGE_BYTES}, "Read page size")
        effective_max_bytes = git_blobs._PAGE_BYTES if max_bytes is None else max_bytes
        content = self._content(canonical)
        details = self._list_entry(canonical)
        if isinstance(content, mcp_resources._GitBlobResource):
            details = {**details, "sha256": content.sha256}
        size = details["size"]
        if offset is not None:
            contracts.validate(offset, {"type": "integer", "minimum": 0, "maximum": size}, "Read offset")

        block_cache: dict[int, bytes] = {}
        read_block = self._block_reader(content, size, block_cache)
        line_index = self._line_index_for(
            canonical, content, size, read_block,
            allow_external_scan=line_mode or (offset is None and max_bytes is None and not canonical.startswith("experiments/")),
        )
        if line_mode:
            byte_start, requested_end, start_line_at_offset = mcp_paging._resolve_line_range(line_index, start_line, end_line, read_block)
            if offset is not None:
                if not byte_start <= offset <= requested_end:
                    raise ValueError(f"Read offset outside symbol byte range [{byte_start}, {requested_end}]")
                byte_start = offset
                start_line_at_offset = mcp_paging._start_line_for_byte_offset(offset, size, line_index, read_block)
            snap_lines = True
        else:
            byte_start = 0 if offset is None else offset
            requested_end = size
            snap_lines = max_bytes is None
            start_line_at_offset = mcp_paging._start_line_for_byte_offset(byte_start, size, line_index, read_block)

        window_end = min(requested_end, byte_start + effective_max_bytes)
        if byte_start == window_end and not isinstance(content, bytes):
            window = content.read(byte_start, window_end)
        else:
            window = read_block(byte_start, window_end)
        peek_byte = read_block(window_end, window_end + 1) if (window.endswith(b"\r") and window_end < size) else b""
        window_truncated = window_end < requested_end
        if line_mode and window and window_truncated and (
            (window == b"\r" and peek_byte == b"\n")
            or mcp_paging._is_incomplete_utf8_start(window, read_block(window_end, min(window_end + 3, size)))
        ):
            raise ValueError("Read max_bytes is too small to fit a complete UTF-8 character or CRLF sequence in line mode")

        prior_spans = self._read_spans.get(canonical, []) if canonical in self._required_uris else None
        global_hint = (
            (lambda cand_spans: self._global_required_hint(canonical, cand_spans))
            if prior_spans is not None
            else None
        )
        ctx = mcp_paging._ReadContext(
            uri=canonical,
            details=details,
            offset=byte_start,
            size=size,
            window=window,
            window_truncated=window_truncated,
            range_end=requested_end if end_line is not None else None,
            peek_byte=peek_byte,
            limit=self.max_response_bytes,
            enforce_limit=self._enforce_response_limit,
            snap_lines=snap_lines,
            line_index=line_index,
            start_line_at_offset=start_line_at_offset,
            prior_spans=prior_spans,
            read_block=read_block,
            global_required_hint=global_hint,
        )
        fitted = mcp_paging._fit_read_payload(ctx)
        actual_end = fitted["next_offset"] if fitted["next_offset"] is not None else size
        self._read_spans[canonical] = mcp_paging.merge_byte_spans([*self._read_spans.get(canonical, []), (byte_start, actual_end)])
        return fitted

    def grep(
        self,
        literal: str | None = None,
        path: str = "",
        *,
        literals: Sequence[str] | None = None,
        **options: Unpack[mcp_search.GrepOptions],
    ) -> dict:
        """Search one or more UTF-8 literals (1–8), optionally folding ASCII case and restricting to a repo path prefix.

        Cursor counts bytes across the selected sorted repository files. Each hit includes ``uri``,
        byte ``offset``, 1-based ``line``, and a bounded single-line ``preview``.
        """
        if unknown := options.keys() - mcp_search.GrepOptions.__annotations__.keys():
            raise TypeError(f"Unknown grep options: {sorted(unknown)}")
        if "repo_view" not in self.document:
            raise ValueError("Repository search requires a frozen repository view")
        if literal is not None and literals is not None:
            raise ValueError("Cannot combine literal and literals")
        if literal is None and literals is None:
            raise ValueError("Expected a literal of 1–1024 bytes or literals (1–8 items)")
        ignore_case = options.get("ignore_case", False)
        cursor = options.get("cursor", 0)
        max_scan_bytes = options.get("max_scan_bytes", git_blobs._SCAN_BYTES)
        max_hits = options.get("max_hits", 100)
        if type(ignore_case) is not bool:
            raise ValueError("Expected a literal of 1–1024 bytes and a boolean case option")
        if literal is not None:
            if not isinstance(literal, str) or len(literal) > 1024:
                raise ValueError("Expected a literal of 1–1024 bytes")
            raw_literals = [literal]
        else:
            if (not isinstance(literals, list) or not 1 <= len(literals) <= mcp_search.MAX_GREP_LITERALS
                    or not all(isinstance(item, str) and len(item) <= 1024 for item in literals)):
                raise ValueError(f"Expected 1–{mcp_search.MAX_GREP_LITERALS} non-empty literals of 1–1024 bytes")
            raw_literals = literals
        encoded = [item.encode("utf-8") for item in raw_literals]
        if any(not 1 <= len(raw) <= 1024 for raw in encoded):
            raise ValueError("Expected a literal of 1–1024 bytes and a boolean case option")
        needles = tuple(dict.fromkeys(raw.lower() if ignore_case else raw for raw in encoded))
        selected_uris = mcp_search._select_grep_uris(self.repo_files, mcp_resources._directory_path(path))
        if (pattern := options.get("path_glob")) is not None:
            selected_uris = mcp_search._filter_grep_uris(selected_uris, pattern)
        max_needle_len = max(len(needle) for needle in needles)
        contracts.validate(max_scan_bytes, {"type": "integer", "minimum": max_needle_len, "maximum": git_blobs._SCAN_BYTES}, "Scan bytes")
        contracts.validate(max_hits, {"type": "integer", "minimum": 1, "maximum": 100}, "Hit count")
        total = sum(self.repo_files[uri]["size"] for uri in selected_uris)
        contracts.validate(cursor, {"type": "integer", "minimum": 0, "maximum": total}, "Search cursor")
        query = mcp_search._GrepQuery(
            selected_uris=selected_uris,
            total_bytes=total,
            needles=needles,
            ignore_case=ignore_case,
            cursor=cursor,
            max_scan_bytes=max_scan_bytes,
            max_hits=max_hits,
        )
        return mcp_search.RepositorySearch(self.repo_files, self.contents, self.max_response_bytes).page(query)


    def verify_external_contents(self) -> None:
        for resource in self._external_grants.values():
            resource.store.verify(resource.handle, grant_root=resource.root, block_table_dir=resource.tables,
                                  verify_all_blocks=True)

    def _claim_query(self) -> None:
        # Frozen scopes consume slots before execution, including across concurrent servers and restarts.
        for slot in self._query_slots:
            if slot >= _MAX_QUERIES:
                fallback = "read/grep" if "repo_view" in self.document else "read"
                raise ValueError(
                    f"Task MCP query count limit reached. Switch to {fallback} or summarize collected evidence."
                )
            if self._scope is None:
                return
            budget = self._scope.with_name(self.document["run_id"] + ".queries")
            name = str(slot)
            with fixed_directory(budget, "Task MCP query budget") as parent:
                path = budget / name if parent is None else name
                try:
                    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=parent)
                except FileExistsError:
                    continue
                os.close(fd)
                fsync_directory(budget, nofollow_ancestors=True)
                return

    def query(self, uri: str, adapter: str, query: str | dict, **options: Unpack[QueryOptions]) -> dict:
        if uri == "experiments" or uri not in self._external_grants:
            raise ValueError(f"Unknown external artifact. {QUERY_GUIDE}")
        if adapter not in QUERY_ADAPTERS:
            raise ValueError(f"Unsupported artifact adapter. {QUERY_GUIDE}")
        requested_output = bounded_integer(options.get("max_output_bytes", git_blobs._PAGE_BYTES), "max_output_bytes", 1, git_blobs._PAGE_BYTES)
        timeout = options.get("timeout_seconds", 10)
        if type(timeout) not in (float, int) or not 0 < timeout <= MAX_SECONDS:
            raise ValueError("timeout_seconds must be positive and at most 30")
        self._claim_query()
        resource = self._external_grants[uri]
        labels = mcp_paging.evidence_labels(resource.metadata())
        if not self._enforce_response_limit:
            response = query_artifact(resource.handle, grant_root=resource.root, block_table_dir=resource.tables,
                                      adapter=adapter, query=query, **options)
            response.update(labels)
            response["receipt"]["uri"] = uri
            return response
        start = time.monotonic()
        deadline = start + timeout
        budget = min(requested_output, max(512, self.max_response_bytes - 1536))
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise ValueError(QUERY_TIMEOUT)
            bounded_options = cast(QueryOptions, {**options, "max_output_bytes": budget, "timeout_seconds": left})
            response = query_artifact(resource.handle, grant_root=resource.root, block_table_dir=resource.tables,
                                      adapter=adapter, query=query, **bounded_options)
            elapsed = time.monotonic() - start
            if elapsed > timeout:
                raise ValueError(QUERY_TIMEOUT)
            response.update(labels)
            response["receipt"]["uri"] = uri
            response["receipt"]["wall_ms"] = int(elapsed * 1000)
            if mcp_paging._serialized_response_bytes(response) <= self.max_response_bytes:
                return response
            if budget <= 256:
                raise ValueError(
                    "External artifact query response exceeds response byte limit. "
                    "Project fewer fields, narrow pattern, or reduce max_rows."
                )
            budget = max(256, budget // 2)
