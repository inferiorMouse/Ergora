"""Search selected repository resources under byte, cold-read and preview limits."""

import time
from collections.abc import Iterator
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any, TypedDict

import ergora.agents.mcp.paging as mcp_paging
import ergora.agents.mcp.resources as mcp_resources
import ergora.definitions.bundles as definition_bundles
from ergora.agents.repository import git_blobs

_GREP_PREVIEW_BYTES = 160
MAX_PATH_GLOB = 256
MAX_GREP_LITERALS = 8


class GrepOptions(TypedDict, total=False):
    path_glob: str | None
    ignore_case: bool
    cursor: int
    max_scan_bytes: int
    max_hits: int


@dataclass(frozen=True, slots=True)
class _GrepQuery:
    selected_uris: list[str]
    total_bytes: int
    needles: tuple[bytes, ...]
    ignore_case: bool
    cursor: int
    max_scan_bytes: int
    max_hits: int

    @property
    def max_needle_len(self) -> int:
        return max(len(needle) for needle in self.needles)

    @property
    def min_needle_len(self) -> int:
        return min(len(needle) for needle in self.needles)


_GIT_GREP_MAX_COLD_READS = 512
_GIT_GREP_PAGE_BUDGET_SECONDS = 5.0


@dataclass(slots=True)
class _ChunkContext:
    resource: mcp_resources._SnapshotResource | mcp_resources._GitBlobResource
    raw: bytes
    pos: int
    block_cache: dict[int, bytes]
    full_blob: bytes | None = None


def _prune_block_cache(cache: dict[int, bytes], pos: int) -> None:
    keep_from = max(0, pos - _GREP_PREVIEW_BYTES - 5) // git_blobs._PAGE_BYTES
    for idx in [key for key in cache if key < keep_from]:
        del cache[idx]


def _utf8_seq_len(lead: int) -> int:
    if 0xC2 <= lead <= 0xDF:
        return 2
    if 0xE0 <= lead <= 0xEF:
        return 3
    if 0xF0 <= lead <= 0xF4:
        return 4
    return 0


def _valid_utf8(data: bytes) -> bool:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _trim_left_utf8(window: bytes, win_start: int, win_end: int, anchor: int) -> int:
    for start in range(max(0, win_start - 3), win_start):
        seq_len = _utf8_seq_len(window[start])
        end = start + seq_len
        if seq_len and win_start < end <= min(win_end, anchor) and _valid_utf8(window[start:end]):
            return end
    return win_start


def _trim_right_utf8(window: bytes, win_start: int, win_end: int) -> int:
    for start in range(max(win_start, win_end - 3), win_end):
        seq_len = _utf8_seq_len(window[start])
        end = start + seq_len
        if seq_len and win_end < end <= len(window) and _valid_utf8(window[start:end]):
            return start
    return win_end


def _find_line_bounds(window: bytes, anchor: int, read_start: int, size: int) -> tuple[int, int, bool, bool]:
    left_nl = max(window.rfind(b"\n", 0, anchor), window.rfind(b"\r", 0, anchor))
    if left_nl >= 0:
        line_start, clipped_left = left_nl + 1, False
    else:
        line_start, clipped_left = 0, read_start > 0
    right_breaks = [idx for sep in (b"\n", b"\r") if (idx := window.find(sep, anchor)) >= 0]
    if right_breaks:
        line_end, clipped_right = min(right_breaks), False
    else:
        line_end, clipped_right = len(window), read_start + len(window) < size
    return line_start, line_end, clipped_left, clipped_right


@dataclass(slots=True)
class _PreviewParts:
    before: str
    match: str
    after: str
    left_clipped: bool
    right_clipped: bool

    def render(self) -> str:
        return (
            ("..." if self.left_clipped else "")
            + self.before + self.match + self.after
            + ("..." if self.right_clipped else "")
        )


def _grep_preview_parts(ctx: _ChunkContext, hit_offset: int, needle_len: int) -> _PreviewParts:
    read_start = max(0, hit_offset - _GREP_PREVIEW_BYTES - 5)
    read_end = min(ctx.resource.size, hit_offset + _GREP_PREVIEW_BYTES + 4)
    if ctx.full_blob is not None:
        window = ctx.full_blob[read_start:read_end]
    elif ctx.pos <= read_start and read_end <= ctx.pos + len(ctx.raw):
        window = ctx.raw[read_start - ctx.pos:read_end - ctx.pos]
    else:
        window = ctx.resource.read_cached(read_start, read_end, ctx.block_cache)
    anchor = hit_offset - read_start
    if anchor > 0 and window[anchor:anchor + 1] == b"\n" and window[anchor - 1:anchor] == b"\r":
        anchor -= 1
    line_start, line_end, clipped_left, clipped_right = _find_line_bounds(window, anchor, read_start, ctx.resource.size)
    match_visible = min(needle_len, line_end - anchor)
    left_budget = max(0, (_GREP_PREVIEW_BYTES - match_visible) // 2)
    win_start = max(line_start, anchor - left_budget)
    win_end = min(line_end, win_start + _GREP_PREVIEW_BYTES)
    win_start = max(line_start, win_end - _GREP_PREVIEW_BYTES)
    left_clipped = clipped_left or win_start > line_start
    right_clipped = clipped_right or win_end < line_end
    if left_clipped:
        win_start = _trim_left_utf8(window, win_start, win_end, anchor)
    if right_clipped:
        win_end = _trim_right_utf8(window, win_start, win_end)
    match_end = min(win_end, anchor + match_visible)
    return _PreviewParts(
        before=window[win_start:anchor].decode("utf-8", errors="replace"),
        match=window[anchor:match_end].decode("utf-8", errors="replace"),
        after=window[match_end:win_end].decode("utf-8", errors="replace"),
        left_clipped=left_clipped,
        right_clipped=right_clipped,
    )


def _next_line_number(ctx: _ChunkContext, index: int, prev: tuple[int, int] | None) -> int:
    next_byte = ctx.raw[index:index + 1]
    if prev is not None:
        prev_index, prev_line = prev
        return prev_line + git_blobs.line_break_count(ctx.raw[prev_index:index], next_byte)
    hit_offset = ctx.pos + index
    block = hit_offset // git_blobs._PAGE_BYTES
    block_start = block * git_blobs._PAGE_BYTES
    if ctx.full_blob is not None and isinstance(ctx.resource, mcp_resources._GitBlobResource):
        breaks = ctx.resource.store.line_index_from_bytes(ctx.resource.oid, ctx.full_blob).line_offsets[block]
    else:
        breaks = ctx.resource.line_offsets[block]
    if block_start < ctx.pos:
        prefix = (
            ctx.full_blob[block_start:ctx.pos]
            if ctx.full_blob is not None
            else ctx.resource.read_cached(block_start, ctx.pos, ctx.block_cache)
        )
        breaks += git_blobs.line_break_count(prefix, ctx.raw[:1]) + git_blobs.line_break_count(ctx.raw[:index], next_byte)
    else:
        breaks += git_blobs.line_break_count(ctx.raw[block_start - ctx.pos:index], next_byte)
    return 1 + breaks


def _render_context(parts: _PreviewParts, extra: int, left_ell: str, right_ell: str) -> str:
    take_before = min(len(parts.before), extra // 2)
    take_after = min(len(parts.after), extra - take_before)
    take_before = min(len(parts.before), extra - take_after)
    b_text = parts.before[len(parts.before) - take_before:] if take_before else ""
    return left_ell + b_text + parts.match + parts.after[:take_after] + right_ell


def _require_fitted_hit(hit: dict, parts: _PreviewParts, bounds: tuple[int, int, int]) -> dict:
    max_scan_bytes, cursor_bound, limit = bounds

    def fits(preview: str) -> bool:
        candidate = {"hits": [{**hit, "preview": preview}], "scanned_bytes": max_scan_bytes, "next_cursor": cursor_bound}
        return mcp_paging._serialized_response_bytes(candidate) <= limit

    if not fits(""):
        raise ValueError("Task search hit exceeds the grep page limit")
    left_ell = "..." if (parts.left_clipped or parts.before) else ""
    right_ell = "..." if (parts.right_clipped or parts.after) else ""
    if fits(left_ell + parts.match + right_ell):
        total = len(parts.before) + len(parts.after)
        best = mcp_paging._max_fitting(total, lambda extra: fits(_render_context(parts, extra, left_ell, right_ell)))
        take_before = min(len(parts.before), best // 2)
        take_after = min(len(parts.after), best - take_before)
        take_before = min(len(parts.before), best - take_after)
        final_left = "..." if (parts.left_clipped or take_before < len(parts.before)) else ""
        final_right = "..." if (parts.right_clipped or take_after < len(parts.after)) else ""
        return {**hit, "preview": _render_context(parts, best, final_left, final_right)}
    if parts.match and fits(left_ell + parts.match[:1] + "..."):
        best = mcp_paging._max_fitting(len(parts.match), lambda count: fits(left_ell + parts.match[:count] + "..."))
        return {**hit, "preview": left_ell + parts.match[:best] + "..."}
    return {**hit, "preview": "..." if fits("...") else ""}


def _select_grep_uris(repo_files: dict[str, dict], path: str) -> list[str]:
    if not isinstance(path, str) or len(path) > 1100:
        raise ValueError("Expected a valid repository path")
    if not path or path == "repo":
        return sorted(repo_files)
    definition_bundles.relative_path(path, "Task MCP")
    display = path[:256] + ("..." if len(path) > 256 else "")
    if path.startswith("repo/"):
        selected = [uri for uri in sorted(repo_files) if uri == path or uri.startswith(path + "/")]
        if not selected:
            raise ValueError(f"Unknown repository path: {display!r}. Call list(path='repo') to inspect valid repository URIs.")
        return selected
    prefixed = "repo/" + path
    if any(uri == prefixed or uri.startswith(prefixed + "/") for uri in repo_files):
        prefixed_display = prefixed[:256] + ("..." if len(prefixed) > 256 else "")
        raise ValueError(
            f"Unknown repository path: {display!r}. Repository paths start with 'repo/' (did you mean {prefixed_display!r}?)."
        )
    raise ValueError(
        f"Unknown repository path: {display!r}. Repository paths start with 'repo/'. "
        "Call list(path='repo') to inspect valid repository URIs."
    )


def _filter_grep_uris(uris: list[str], pattern: str) -> list[str]:
    """Match repository-relative names only. Wildcards can span slashes."""
    if (not isinstance(pattern, str) or not 1 <= len(pattern) <= MAX_PATH_GLOB
            or any(part in ("", ".", "..") for part in pattern.split("/"))
            or any(ord(char) < 32 or char in "\\:" for char in pattern)):
        raise ValueError(f"Expected a relative path_glob of 1-{MAX_PATH_GLOB} characters without traversal")
    pattern = pattern.removeprefix("repo/")
    return [uri for uri in uris if fnmatchcase(uri.removeprefix("repo/"), pattern)]


def _iter_chunk_matches(
    searchable: bytes,
    needles: tuple[bytes, ...],
    finalized_limit: int,
) -> Iterator[tuple[int, int]]:
    """Yield (chunk_index, match_len) strictly for finalized offsets < finalized_limit in ascending order."""
    if len(needles) == 1:
        needle = needles[0]
        nlen = len(needle)
        find_end = min(len(searchable), finalized_limit + nlen - 1)
        start = 0
        while (index := searchable.find(needle, start, find_end)) >= 0:
            yield index, nlen
            start = index + 1
        return
    find_ends = [min(len(searchable), finalized_limit + len(needle) - 1) for needle in needles]
    positions = [searchable.find(needle, 0, end) for needle, end in zip(needles, find_ends, strict=True)]
    while True:
        best_idx = -1
        best_len = 0
        for i, idx in enumerate(positions):
            if idx < 0:
                continue
            nlen = len(needles[i])
            if best_idx < 0 or idx < best_idx or (idx == best_idx and nlen > best_len):
                best_idx = idx
                best_len = nlen
        if best_idx < 0:
            return
        yield best_idx, best_len
        next_start = best_idx + 1
        for i, idx in enumerate(positions):
            if idx == best_idx:
                positions[i] = searchable.find(needles[i], next_start, find_ends[i])


@dataclass
class RepositorySearch:
    repo_files: dict[str, dict]
    contents: dict
    max_response_bytes: int

    def _record_skip(
        self,
        uri: str,
        reason: str,
        state: tuple[Any, Any, int],
        bounds: tuple[int, int],
    ) -> bool:
        hits, skipped_files, scanned = state
        max_scan_bytes, cursor_bound = bounds
        skip = {"uri": uri, "size": self.repo_files[uri]["size"], "reason": reason}
        candidate = {
            "hits": hits, "scanned_bytes": max_scan_bytes,
            "next_cursor": cursor_bound, "skipped_files": [*skipped_files, skip],
        }
        if mcp_paging._serialized_response_bytes(candidate) > self.max_response_bytes:
            if hits or skipped_files or scanned:
                return False
            raise ValueError("Skipped file metadata exceeds the grep page limit")
        skipped_files.append(skip)
        return True

    def _scan_chunk_hits(
        self,
        uri: str,
        ctx: _ChunkContext,
        query: _GrepQuery,
        state: tuple[Any, Any],
        cursor_bound: int,
        finalized_limit: int,
    ) -> int | None:
        hits, skipped_files = state
        searchable = ctx.raw.lower() if query.ignore_case else ctx.raw
        prev_line = None
        for index, match_len in _iter_chunk_matches(searchable, query.needles, finalized_limit):
            line_number = _next_line_number(ctx, index, prev_line)
            prev_line = (index, line_number)
            parts = _grep_preview_parts(ctx, ctx.pos + index, match_len)
            hit = {"uri": uri, "offset": ctx.pos + index, "line": line_number, "preview": parts.render()}
            candidate = {
                "hits": [*hits, hit], "scanned_bytes": query.max_scan_bytes, "next_cursor": cursor_bound,
                **({"skipped_files": skipped_files} if skipped_files else {}),
            }
            if mcp_paging._serialized_response_bytes(candidate) > self.max_response_bytes:
                if hits or skipped_files:
                    return ctx.pos + index
                hit = _require_fitted_hit(hit, parts, (query.max_scan_bytes, cursor_bound, self.max_response_bytes))
            hits.append(hit)
            if len(hits) == query.max_hits:
                return ctx.pos + index + 1
        return None

    def _load_git_search_blob(
        self,
        resource: mcp_resources._GitBlobResource,
        query: _GrepQuery,
        counters: list[Any],
        *,
        has_progress: bool,
    ) -> tuple[str, bytes | None]:
        budget = git_blobs._ColdBlobBudget(
            remaining_bytes=query.max_scan_bytes - counters[1],
            remaining_reads=_GIT_GREP_MAX_COLD_READS - counters[2],
            max_scan_bytes=query.max_scan_bytes,
            deadline=counters[3],
            allow_timeout_defer=has_progress,
        )
        status, fetched = resource.store.read_blob_with_budget(resource.oid, resource.size, budget)
        if status == "cold":
            counters[1] += resource.size
            counters[2] += 1
        return status, fetched

    def _search_file(
        self,
        uri: str,
        base: int,
        query: _GrepQuery,
        state: tuple[Any, Any, Any],
        cursor_bound: int,
    ) -> int | None:
        hits, skipped_files, counters = state
        size = self.repo_files[uri]["size"]
        pos = max(0, query.cursor - base)
        min_len = query.min_needle_len
        max_len = query.max_needle_len
        if pos >= size:
            return None
        if pos + min_len <= size and query.max_scan_bytes - counters[0] < min(max_len, size - pos):
            return base + pos
        resource = mcp_resources.repo_resource(self.contents, uri)
        full_blob = None
        block_cache: dict[int, bytes] = {}
        # Sniff the original first block even on resume. Keep Git cold reads separately metered.
        if isinstance(resource, mcp_resources._GitBlobResource):
            # Passing a short text file advances the cursor without scanning a match window.
            status, full_blob = self._load_git_search_blob(resource, query, counters, has_progress=base > query.cursor)
            if status == "defer":
                return base + pos
            prefix = full_blob[:git_blobs._PAGE_BYTES] if full_blob is not None else None
        else:
            prefix = resource.read_cached(0, min(size, git_blobs._PAGE_BYTES), block_cache)
        if prefix is None or b"\0" in prefix:
            reason = "exceeds_max_scan_bytes" if prefix is None else "binary"
            recorded = self._record_skip(uri, reason, (hits, skipped_files, counters[0]), (query.max_scan_bytes, cursor_bound))
            return None if recorded else base + pos
        while pos + min_len <= size:
            rem = query.max_scan_bytes - counters[0]
            if rem < min(max_len, size - pos):
                return base + pos
            width = min(git_blobs._PAGE_BYTES, size - pos, rem)
            if full_blob is not None:
                raw = full_blob[pos:pos + width]
            else:
                _prune_block_cache(block_cache, pos)
                raw = resource.read_cached(pos, pos + width, block_cache)
            counters[0] += width
            eof_chunk = pos + width >= size
            finalized_limit = width if eof_chunk else width - max_len + 1
            stop_at = self._scan_chunk_hits(
                uri, _ChunkContext(resource, raw, pos, block_cache, full_blob), query, (hits, skipped_files),
                cursor_bound, finalized_limit,
            )
            if stop_at is not None:
                return base + stop_at
            if eof_chunk:
                return None
            pos += finalized_limit
        return None

    def page(self, query: _GrepQuery):
        hits: list[dict] = []
        skipped_files: list[dict[str, Any]] = []
        page_deadline = time.monotonic() + _GIT_GREP_PAGE_BUDGET_SECONDS
        counters: list[Any] = [0, 0, 0, page_deadline]  # [scanned, cold_bytes_read, cold_reads, deadline]
        base = 0
        cursor_bound = max(query.total_bytes, 1000)

        def page(next_cursor):
            result: dict[str, Any] = {"hits": hits, "scanned_bytes": counters[0], "next_cursor": next_cursor}
            if skipped_files:
                result["skipped_files"] = skipped_files
            return result

        for uri in query.selected_uris:
            stop = self._search_file(uri, base, query, (hits, skipped_files, counters), cursor_bound)
            if stop is not None:
                return page(stop)
            base += self.repo_files[uri]["size"]
        return page(None)
