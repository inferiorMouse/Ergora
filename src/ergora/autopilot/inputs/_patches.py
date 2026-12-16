"""Decode Git paths, index packet patches and enforce workspace exclusions."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from ergora.autopilot.inputs import _sources
from ergora.autopilot.state import _projections
from ergora.storage.assets import canonical_json_bytes

_GIT_ESCAPE_MAP: dict[str, int] = {
    "\\": ord("\\"),
    '"': ord('"'),
    "a": 0x07,
    "b": 0x08,
    "f": 0x0C,
    "n": 0x0A,
    "r": 0x0D,
    "t": 0x09,
    "v": 0x0B,
}


def _unquote_git_path(raw: str) -> str:
    """Decode Git C-style quoted pathnames (including UTF-8 octal byte escapes)."""
    text = raw.strip()
    if len(text) < 2 or text[0] != '"' or text[-1] != '"':
        return text
    inner = text[1:-1]
    out = bytearray()
    idx = 0
    while idx < len(inner):
        ch = inner[idx]
        if ch == "\\" and idx + 1 < len(inner):
            nxt = inner[idx + 1]
            if nxt in _GIT_ESCAPE_MAP:
                out.append(_GIT_ESCAPE_MAP[nxt])
                idx += 2
                continue
            if idx + 3 < len(inner) and all(c in "01234567" for c in inner[idx + 1 : idx + 4]):
                out.append(int(inner[idx + 1 : idx + 4], 8) & 0xFF)
                idx += 4
                continue
        out.extend(ch.encode("utf-8"))
        idx += 1
    return out.decode("utf-8", errors="surrogateescape")


def _split_git_arrow(text: str) -> list[str]:
    in_quote = False
    escaped = False
    for idx in range(len(text)):
        ch = text[idx]
        if escaped:
            escaped = False
        elif ch == "\\" and in_quote:
            escaped = True
        elif ch == '"':
            in_quote = not in_quote
        elif not in_quote and text.startswith(" -> ", idx):
            return [text[:idx], text[idx + 4 :]]
    return [text]


def _git_status_paths(lines: Any) -> list[str]:
    paths: list[str] = []
    for raw in lines or ():
        if isinstance(raw, str) and len(raw) >= 4:
            for part in _split_git_arrow(raw[3:].strip()):
                if cleaned := _unquote_git_path(part):
                    paths.append(cleaned)
    return paths


def _strip_git_ab_prefix(raw: str, prefix: str) -> str:
    cleaned = _unquote_git_path(raw)
    return cleaned[len(prefix) :] if cleaned.startswith(prefix) else cleaned


def _consume_git_diff_token(rest: str) -> tuple[str, str]:
    text = rest.lstrip()
    if not text:
        return "", ""
    if text[0] == '"':
        escaped = False
        for idx in range(1, len(text)):
            if escaped:
                escaped = False
            elif text[idx] == "\\":
                escaped = True
            elif text[idx] == '"':
                return text[: idx + 1], text[idx + 1 :].lstrip()
        return text, ""
    if (sep := text.find(' "b/')) != -1:
        return text[:sep], text[sep + 1 :]
    if (sep := text.find(" b/")) != -1:
        return text[:sep], text[sep + 1 :]
    parts = text.split(" ", 1)
    return (parts[0], parts[1].lstrip()) if len(parts) == 2 else (parts[0], "")


def _split_unquoted_diff_git_pair(text: str) -> tuple[str, str]:
    first, second = "", ""
    pos = text.find(" b/")
    while pos != -1:
        cand_a, cand_b = text[:pos], text[pos + 1 :]
        if _strip_git_ab_prefix(cand_a, "a/") == _strip_git_ab_prefix(cand_b, "b/"):
            return cand_a, cand_b
        if not first:
            first, second = cand_a, cand_b
        pos = text.find(" b/", pos + 1)
    if first:
        return first, second
    head, tail = _consume_git_diff_token(text)
    return head, tail.strip()


def _parse_diff_git_header(rest: str) -> list[str]:
    text = rest.strip()
    if not text:
        return []
    if text.startswith('"'):
        first, tail = _consume_git_diff_token(text)
        second = tail.strip()
    elif (sep := text.find(' "b/')) != -1:
        first, second = text[:sep], text[sep + 1 :].strip()
    else:
        first, second = _split_unquoted_diff_git_pair(text)
    paths: list[str] = []
    if first:
        paths.append(_strip_git_ab_prefix(first, "a/"))
    if second:
        paths.append(_strip_git_ab_prefix(second, "b/"))
    return paths


_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _extract_diff_line_paths(line: str) -> list[str]:
    if line.startswith("diff --git "):
        return _parse_diff_git_header(line[11:])
    for prefix in ("rename from ", "rename to ", "copy from ", "copy to "):
        if line.startswith(prefix):
            return [_unquote_git_path(line[len(prefix) :])]
    if line.startswith(("--- ", "+++ ")):
        raw_target = line[4:].strip()
        if raw_target == "/dev/null":
            return []
        if not raw_target.startswith('"') and "\t" in raw_target:
            raw_target = raw_target.split("\t", 1)[0]
        return [_strip_git_ab_prefix(raw_target, "a/" if line.startswith("--- ") else "b/")]
    if line.startswith("Binary files ") and line.endswith(" differ") and " and " in line:
        left, right = line[13:-7].split(" and ", 1)
        return [
            *([] if left.strip() == "/dev/null" else [_strip_git_ab_prefix(left, "a/")]),
            *([] if right.strip() == "/dev/null" else [_strip_git_ab_prefix(right, "b/")]),
        ]
    return []


def _advance_hunk_line(line: str, old_rem: int, new_rem: int) -> tuple[bool, int, int]:
    if line.startswith("-"):
        return True, max(0, old_rem - 1), new_rem
    if line.startswith("+"):
        return True, old_rem, max(0, new_rem - 1)
    if line.startswith(" ") or line == "":
        return True, max(0, old_rem - 1), max(0, new_rem - 1)
    if line.startswith("\\ "):
        return True, old_rem, new_rem
    return False, 0, 0


def _patch_lines(lines: Iterable[str]):
    old_rem = new_rem = 0
    for line in lines:
        if old_rem or new_rem:
            consumed, old_rem, new_rem = _advance_hunk_line(line, old_rem, new_rem)
            if consumed:
                yield "body", line
                continue
        if (match := _HUNK_HEADER_RE.match(line)) is not None:
            old_rem = 1 if match.group(2) is None else int(match.group(2))
            new_rem = 1 if match.group(4) is None else int(match.group(4))
            yield "hunk", line
        else:
            yield "header", line


def _extract_unified_diff_paths(lines: Iterable[str]) -> list[str]:
    return [path for kind, line in _patch_lines(lines) if kind == "header" for path in _extract_diff_line_paths(line)]


def _patch_sections(diff: str):
    section = None
    offset = 0
    for kind, line in _patch_lines(diff.split("\n")):
        if kind == "header" and line.startswith("diff --git "):
            if section:
                yield section, offset
            section = {"start": offset, "paths": _parse_diff_git_header(line[11:]), "hunks": 0,
                       "added": 0, "deleted": 0, "rename": []}
        elif kind == "header" and section and line.startswith(("rename from ", "rename to ")):
            section["rename"].extend(_extract_diff_line_paths(line))
        elif kind == "hunk" and section:
            section["hunks"] += 1
        elif section and kind == "body":
            section["added"] += int(line.startswith("+"))
            section["deleted"] += int(line.startswith("-"))
        offset += len(line.encode()) + 1
    if section:
        yield section, offset - 1


def diff_index(packet: dict) -> dict:
    """Map canonical paths to half-open byte ranges in the unchanged, rename-aware textual patch."""
    source = packet["source"]
    inventory = {item["path"]: item["status"] for item in packet["changes"]}
    rows = {}
    fallback = {"diff_sha256": source["diff_sha256"], "fallback": "ambiguous index: read complete patch", "files": []}
    for section, end in _patch_sections(source["diff"]):
        pair, rename = section["paths"], section["rename"]
        if len(pair) != 2 or (not rows and section["start"]):
            return fallback
        if pair[0] != pair[1]:
            if rename != pair or [inventory.get(p) for p in pair] != ["D", "A"]:
                return fallback
        elif rename:
            return fallback
        for path in dict.fromkeys(pair):
            if path not in inventory or path in rows:
                return fallback
            rows[path] = {"path": path, "status": inventory[path], "ranges": [[section["start"], end]],
                          **{k: section[k] for k in ("hunks", "added", "deleted")}}
    if rows.keys() != inventory.keys():
        return fallback
    return {"diff_sha256": source["diff_sha256"], "files": [rows[path] for path in sorted(rows)]}


def _index_pages(index: dict) -> list[str]:
    rows = index["files"]
    pages = ["diff_index (UTF-8 bytes, half-open, navigation only)"]
    for offset in range(0, max(1, len(rows)), 100):
        page = {**index, "files": rows[offset:offset + 100],
                "next_offset": offset + 100 if offset + 100 < len(rows) else None}
        pages.append(canonical_json_bytes(page).decode())
    return pages


def check_workspace_capture_exclusions_for_receipt(
    run: dict[str, Any],
    leaf: dict[str, Any],
    ws_receipt: dict[str, Any],
    projection: _projections.LeafProjection,
) -> None:
    if not _projections.has_attachment_exclusions(run, projection):
        return
    capture_paths = [
        *ws_receipt["diff_paths"], *ws_receipt["evidence_paths"],
        *_git_status_paths(ws_receipt["git_status_short"]),
    ]
    check_run = _sources._run_with_probed_ci_dirs(
        run,
        ((run.get("config") or {}).get("workspace_dir"), ws_receipt.get("workspace_dir")),
        capture_paths,
    )
    _projections.check_exposed_paths_for_leaf(
        check_run,
        leaf,
        capture_paths,
        projection=projection,
        label="Workspace capture",
    )
