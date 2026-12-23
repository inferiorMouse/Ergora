"""Deterministic, zero-script, strict-CSP offline HTML and SVG renderer for evidence reports."""

from __future__ import annotations

import base64
import hashlib
import math
import re
from collections.abc import Mapping, Sequence
from html import escape, unescape
from typing import Any

REPORT_CSS = """*,*::before,*::after{box-sizing:border-box}
html{background:#ffffff;color:#1f2328;-webkit-text-size-adjust:100%}
body{margin:0;background:#ffffff;color:#1f2328;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Inter","Noto Sans",Helvetica,Arial,sans-serif;font-size:16px;line-height:1.75;-webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility}
main{max-width:940px;margin:0 auto;padding:56px 36px 96px;overflow-wrap:break-word}
h1{font-size:2.1rem;line-height:1.22;letter-spacing:-0.025em;font-weight:700;margin:0 0 20px;color:#111827}
h2{font-size:1.45rem;line-height:1.3;letter-spacing:-0.015em;font-weight:650;margin:60px 0 18px;padding-bottom:10px;border-bottom:1px solid #e5e7eb;color:#111827}
h3{font-size:1.125rem;line-height:1.4;font-weight:600;margin:34px 0 12px;color:#1f2328}
h4,h5,h6{font-size:0.975rem;line-height:1.45;font-weight:600;margin:24px 0 8px;color:#374151}
p{margin:0 0 18px;color:#1f2328}
ul,ol{margin:0 0 20px;padding-left:1.5rem}
li{margin:6px 0}
li>p{margin:0 0 8px}
li>ul,li>ol{margin:6px 0 6px}
strong{font-weight:600;color:#111827}
em{font-style:italic}
del{color:#57606a}
hr{border:0;border-top:1px solid #e5e7eb;margin:44px 0}
code,kbd,samp,pre{font-family:ui-monospace,SFMono-Regular,"SF Mono",Menlo,Consolas,"Liberation Mono",monospace;font-variant-numeric:tabular-nums}
:not(pre)>code{font-size:0.875em;background:#f3f4f6;color:#1f2328;padding:2px 6px;border-radius:5px;border:1px solid #e5e7eb}
pre{margin:22px 0;padding:18px 20px;background:#f8f9fb;border:1px solid #e5e7eb;border-radius:8px;overflow-x:auto;font-size:0.875rem;line-height:1.6}
pre code{background:none;border:0;padding:0;font-size:inherit;white-space:pre}
blockquote{margin:24px 0;padding:14px 20px;background:#f8f9fb;border-left:3px solid #2563eb;border-radius:0 8px 8px 0;color:#374151}
blockquote>:first-child{margin-top:0}
blockquote>:last-child{margin-bottom:0}
.table-wrap{margin:24px 0;overflow-x:auto;border:1px solid #e5e7eb;border-radius:8px;background:#ffffff}
table{width:100%;border-collapse:collapse;font-size:0.925rem;line-height:1.55;font-variant-numeric:tabular-nums}
main>table{margin:24px 0;display:block;overflow-x:auto}
thead th{background:#f8f9fb;color:#57606a;font-weight:600;font-size:0.8rem;text-transform:uppercase;letter-spacing:0.03em;border-bottom:1px solid #e5e7eb}
th,td{padding:12px 16px;border-bottom:1px solid #eef0f3;text-align:left;vertical-align:top;overflow-wrap:normal;word-break:normal}
tbody tr:last-child td{border-bottom:0}
tbody tr:hover{background:#fafbfc}
.align-left{text-align:left}
.align-center{text-align:center}
.align-right{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
.source-ref{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:0.83rem;word-break:break-word}
nav.toc{margin:28px 0 40px;padding:18px 22px;background:#f8f9fb;border:1px solid #e5e7eb;border-radius:10px}
nav.toc .toc-title{font-size:0.75rem;font-weight:650;text-transform:uppercase;letter-spacing:0.06em;color:#57606a;margin:0 0 10px}
nav.toc ol{list-style:none;margin:0;padding:0;display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:6px 24px}
nav.toc li{margin:0;font-size:0.92rem;line-height:1.5}
nav.toc a{color:#1f2328;text-decoration:none;display:inline-flex;gap:8px;align-items:baseline}
nav.toc a:hover{color:#2563eb;text-decoration:underline}
nav.toc .toc-num{color:#8c959f;font-variant-numeric:tabular-nums;font-size:0.82rem;min-width:1.4em}
.kpi-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:16px;margin:28px 0 36px}
.kpi-card{background:#f8f9fb;border:1px solid #e5e7eb;border-radius:10px;padding:18px 20px;display:flex;flex-direction:column;gap:6px}
.kpi-label{font-size:0.78rem;font-weight:600;text-transform:uppercase;letter-spacing:0.04em;color:#57606a}
.kpi-value{font-size:1.65rem;font-weight:700;line-height:1.15;letter-spacing:-0.02em;color:#111827;font-variant-numeric:tabular-nums}
.kpi-delta{display:inline-block;align-self:flex-start;margin-top:2px;padding:2px 9px;border-radius:999px;font-size:0.78rem;font-weight:600;font-variant-numeric:tabular-nums}
.tone-neutral{background:#eef0f3;color:#4b5563}
.tone-positive{background:#ecfdf3;color:#15803d}
.tone-warning{background:#fffbeb;color:#b45309}
.tone-negative{background:#fef2f2;color:#b91c1c}
.charts-section{margin:36px 0 44px;display:flex;flex-direction:column;gap:24px}
.chart-card{margin:0;padding:22px 24px;background:#ffffff;border:1px solid #e5e7eb;border-radius:10px}
.chart-title{font-size:1rem;font-weight:650;color:#111827;margin:0 0 4px}
.chart-subtitle{font-size:0.875rem;color:#57606a;margin:0 0 16px}
.chart-svg{display:block;width:100%;height:auto;overflow:visible}
.chart-legend{display:flex;flex-wrap:wrap;gap:10px 20px;margin-top:14px;font-size:0.84rem;color:#374151;font-variant-numeric:tabular-nums}
.chart-legend-item{display:inline-flex;align-items:center;gap:7px}
.chart-swatch{display:inline-block;width:10px;height:10px;border-radius:3px;flex-shrink:0}
.swatch-0{background:#2563eb}.swatch-1{background:#0ea5e9}.swatch-2{background:#f59e0b}.swatch-3{background:#ef4444}
.swatch-4{background:#10b981}.swatch-5{background:#8b5cf6}.swatch-6{background:#64748b}.swatch-7{background:#ec4899}
.swatch-neutral{background:#3b82f6}.swatch-positive{background:#16a34a}.swatch-warning{background:#d97706}.swatch-negative{background:#dc2626}
.swatch-baseline{background:#94a3b8}
.chart-notes{margin:12px 0 0;padding:10px 0 0;border-top:1px solid #f1f3f5;list-style:none;font-size:0.82rem;color:#57606a}
.chart-notes li{margin:3px 0}
details{margin:18px 0;padding:14px 18px;background:#f8f9fb;border:1px solid #e5e7eb;border-radius:8px}
summary{cursor:pointer;font-weight:600;color:#1f2328}
.appendix-section{margin-top:56px}
.limitations-list{background:#fffbeb;border:1px solid #fde68a;border-radius:8px;padding:16px 20px 16px 36px;margin:16px 0}
.limitations-list li{margin:6px 0;color:#78350f}
@media (max-width:640px){main{padding:32px 18px 64px}h1{font-size:1.7rem}h2{margin-top:44px}.chart-card{padding:16px}}
@media print{body{font-size:11pt;line-height:1.55;color:#000000;background:#ffffff}main{max-width:none;padding:0}nav.toc,h1,h2,h3{break-after:avoid;page-break-after:avoid}.table-wrap{overflow:visible;border:0}table,main>table{display:table;overflow:visible}tr,pre,blockquote,.kpi-card,.chart-card{break-inside:avoid;page-break-inside:avoid}}"""

REPORT_STYLE_CSP = (
    "default-src 'none'; base-uri 'none'; form-action 'none'; style-src 'sha256-"
    + base64.b64encode(hashlib.sha256(REPORT_CSS.encode("utf-8")).digest()).decode("ascii")
    + "'"
)

_SANS_FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif"
_MONO_FONT = "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"

_TONE_HEX = {
    "neutral": "#3b82f6",
    "positive": "#16a34a",
    "warning": "#d97706",
    "negative": "#dc2626",
}
_STACKED_PALETTE = (
    "#2563eb",
    "#0ea5e9",
    "#f59e0b",
    "#ef4444",
    "#10b981",
    "#8b5cf6",
    "#64748b",
    "#ec4899",
)
_BASELINE_HEX = "#94a3b8"

_ATX_HEADING_RE = re.compile(r"^[ ]{0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t]*#*[ \t]*$")
_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_HR_RE = re.compile(r"^[ ]{0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$")
_BLOCKQUOTE_RE = re.compile(r"^[ ]{0,3}>[ ]?(.*)$")
_UL_RE = re.compile(r"^([ ]*)([-*+])[ \t]+(.*)$")
_OL_RE = re.compile(r"^([ ]*)(\d+)[.)][ \t]+(.*)$")
_TABLE_SEP_RE = re.compile(r"^[ ]{0,3}\|?[ \t]*:?-{3,}:?[ \t]*(?:\|[ \t]*:?-{3,}:?[ \t]*)*\|?[ \t]*$")
_HTML_H1_RE = re.compile(r"<h1\b[^>]*>(.*?)</h1>", re.I | re.S)
_HTML_TAG_RE = re.compile(r"<[^>]+>")

_SOURCES_HEADING_RE = re.compile(r"\b(?:sources?|evidence\s+ledger|source\s+ledger|source\s+inventory)\b", re.I)
_LIMITATIONS_HEADING_RE = re.compile(r"\b(?:limitations?|limits|scope\s+(?:&|and)\s+limits?)\b", re.I)


def extract_title_from_html(fragment: str) -> str:
    """Extract plain text of the first <h1> in a sanitized HTML fragment, or default."""
    match = _HTML_H1_RE.search(fragment)
    if not match:
        return "Evidence report"
    plain = " ".join(unescape(_HTML_TAG_RE.sub("", match.group(1))).split())
    return plain or "Evidence report"


def _strip_inline_markdown(text: str) -> str:
    """Return readable plain text for titles, TOC entries, and headings."""
    out = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", text)
    out = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", out)
    out = re.sub(r"`+([^`]+)`+", r"\1", out)
    out = re.sub(r"\*\*\*([^*]+)\*\*\*", r"\1", out)
    out = re.sub(r"\*\*([^*]+)\*\*", r"\1", out)
    out = re.sub(r"(?<!\w)__([^_]+)__(?!\w)", r"\1", out)
    out = re.sub(r"\*([^*]+)\*", r"\1", out)
    out = re.sub(r"(?<!\w)_([^_]+)_(?!\w)", r"\1", out)
    out = re.sub(r"~~([^~]+)~~", r"\1", out)
    return " ".join(out.split())


def _split_code_spans(text: str) -> list[tuple[bool, str]]:
    """Split text into alternating (is_code, segment) chunks without sentinel characters."""
    segments: list[tuple[bool, str]] = []
    n = len(text)
    pos = 0
    plain_start = 0
    while pos < n:
        if text[pos] != "`":
            pos += 1
            continue
        tick_end = pos
        while tick_end < n and text[tick_end] == "`":
            tick_end += 1
        delim = text[pos:tick_end]
        close = text.find(delim, tick_end)
        while close != -1:
            before_ok = close == tick_end or text[close - 1] != "`"
            after_idx = close + len(delim)
            after_ok = after_idx == n or text[after_idx] != "`"
            if before_ok and after_ok:
                break
            close = text.find(delim, close + 1)
        if close == -1:
            pos = tick_end
            continue
        if pos > plain_start:
            segments.append((False, text[plain_start:pos]))
        code = text[tick_end:close]
        if len(code) >= 2 and code.startswith(" ") and code.endswith(" ") and code.strip():
            code = code[1:-1]
        segments.append((True, code))
        pos = close + len(delim)
        plain_start = pos
    if plain_start < n:
        segments.append((False, text[plain_start:]))
    return segments


_IMG_RE = re.compile(r"!\[([^\]]*)\]\([^)\n]*\)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)\n]*\)")
_BOLD_ITALIC_RE = re.compile(r"\*\*\*([^\*\s](?:[^\*]*?[^\*\s])?)\*\*\*")
_BOLD_STAR_RE = re.compile(r"\*\*([^\*\s](?:[^\*]*?[^\*\s])?)\*\*")
_BOLD_UNDER_RE = re.compile(r"(?<!\w)__([^_\s](?:.*?[^_\s])?)__(?!\w)")
_ITALIC_STAR_RE = re.compile(r"(?<!\*)\*([^\*\s](?:[^\*]*?[^\*\s])?)\*(?!\*)")
_ITALIC_UNDER_RE = re.compile(r"(?<!\w)_([^_\s](?:[^_]*?[^_\s])?)_(?!\w)")
_STRIKE_RE = re.compile(r"~~([^~\s](?:[^~]*?[^~\s])?)~~")


def _format_plain_inline(text: str) -> str:
    """Format non-code inline Markdown after escaping all raw HTML to prevent XSS."""
    # Strip markdown images and links to plain text (no <a> or <img> emitted in offline reports).
    cleaned = _IMG_RE.sub(lambda m: m.group(1), text)
    cleaned = _LINK_RE.sub(lambda m: m.group(1), cleaned)
    escaped = escape(cleaned, quote=True)
    escaped = _BOLD_ITALIC_RE.sub(r"<strong><em>\1</em></strong>", escaped)
    escaped = _BOLD_STAR_RE.sub(r"<strong>\1</strong>", escaped)
    escaped = _BOLD_UNDER_RE.sub(r"<strong>\1</strong>", escaped)
    escaped = _ITALIC_STAR_RE.sub(r"<em>\1</em>", escaped)
    escaped = _ITALIC_UNDER_RE.sub(r"<em>\1</em>", escaped)
    escaped = _STRIKE_RE.sub(r"<del>\1</del>", escaped)
    return escaped


def _render_inline(text: str) -> str:
    segments = _split_code_spans(text)
    if not any(is_code for is_code, _ in segments):
        return _format_plain_inline(text)
    marker = "\ue000"
    while marker in text:
        marker += "\ue000"
    code_htmls: list[str] = []
    combined: list[str] = []
    for is_code, seg in segments:
        if is_code:
            placeholder = f"{marker}C{len(code_htmls)}C{marker}"
            code_htmls.append(f"<code>{escape(seg, quote=True)}</code>")
            combined.append(placeholder)
        else:
            combined.append(seg)
    rendered = _format_plain_inline("".join(combined))
    for idx, code_html in enumerate(code_htmls):
        rendered = rendered.replace(f"{marker}C{idx}C{marker}", code_html)
    return rendered


def _split_table_cells(line: str) -> list[str]:
    """Split a GFM table row respecting escaped pipes and backtick code spans."""
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|") and not stripped.endswith(r"\|"):
        stripped = stripped[:-1]
    cells: list[str] = []
    buf: list[str] = []
    in_code = False
    i = 0
    n = len(stripped)
    while i < n:
        ch = stripped[i]
        if ch == "\\" and not in_code and i + 1 < n and stripped[i + 1] == "|":
            buf.append("|")
            i += 2
            continue
        if ch == "`":
            in_code = not in_code
            buf.append(ch)
            i += 1
            continue
        if ch == "|" and not in_code:
            cells.append("".join(buf).strip())
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    cells.append("".join(buf).strip())
    return cells


def _parse_table_alignments(sep_line: str) -> list[str] | None:
    if not _TABLE_SEP_RE.match(sep_line):
        return None
    cells = _split_table_cells(sep_line)
    if not cells:
        return None
    alignments: list[str] = []
    for cell in cells:
        token = cell.strip()
        if not re.fullmatch(r":?-{3,}:?", token):
            return None
        left = token.startswith(":")
        right = token.endswith(":")
        if left and right:
            alignments.append("center")
        elif right:
            alignments.append("right")
        else:
            alignments.append("left")
    return alignments


def _is_table_start(lines: list[str], index: int) -> bool:
    if index + 1 >= len(lines) or "|" not in lines[index]:
        return False
    alignments = _parse_table_alignments(lines[index + 1])
    if alignments is None:
        return False
    header_cells = _split_table_cells(lines[index])
    return len(header_cells) == len(alignments)


def _render_table(lines: list[str], index: int) -> tuple[str, int]:
    headers = _split_table_cells(lines[index])
    alignments = _parse_table_alignments(lines[index + 1]) or ["left"] * len(headers)
    ncols = len(headers)
    idx = index + 2
    rows: list[list[str]] = []
    while idx < len(lines):
        line = lines[idx]
        if not line.strip() or "|" not in line:
            break
        if _ATX_HEADING_RE.match(line) or _FENCE_OPEN_RE.match(line) or _BLOCKQUOTE_RE.match(line):
            break
        cells = _split_table_cells(line)
        if len(cells) < ncols:
            cells.extend([""] * (ncols - len(cells)))
        rows.append(cells[:ncols])
        idx += 1

    def _cell_class(col: int) -> str:
        align = alignments[col] if col < len(alignments) else "left"
        return f' class="align-{align}"' if align != "left" else ""

    thead = "".join(
        f"<th{_cell_class(col)}>{_render_inline(cell)}</th>" for col, cell in enumerate(headers)
    )
    tbody_rows = [
        "<tr>" + "".join(f"<td{_cell_class(col)}>{_render_inline(cell)}</td>" for col, cell in enumerate(row)) + "</tr>"
        for row in rows
    ]
    tbody = f"<tbody>{''.join(tbody_rows)}</tbody>" if tbody_rows else ""
    html = f'<div class="table-wrap"><table><thead><tr>{thead}</tr></thead>{tbody}</table></div>'
    return html, idx


def _list_marker(line: str) -> tuple[int, str, str, int | None] | None:
    if m := _UL_RE.match(line):
        return len(m.group(1)), "ul", m.group(3), None
    if m := _OL_RE.match(line):
        return len(m.group(1)), "ol", m.group(3), int(m.group(2))
    return None


def _render_list(lines: list[str], index: int, base_indent: int, kind: str) -> tuple[str, int]:
    items: list[str] = []
    start_num: int | None = None
    idx = index
    while idx < len(lines):
        marker = _list_marker(lines[idx])
        if marker is None:
            break
        indent, item_kind, first_text, ordinal = marker
        if indent < base_indent or (indent == base_indent and item_kind != kind):
            break
        if indent > base_indent:
            # Handled as nested list of the preceding item.
            break
        if start_num is None and kind == "ol":
            start_num = ordinal
        text_parts = [first_text.strip()]
        nested_parts: list[str] = []
        idx += 1
        while idx < len(lines):
            nxt = lines[idx]
            if not nxt.strip():
                # Blank line ends the list unless followed by a nested item or another sibling item.
                look = idx + 1
                while look < len(lines) and not lines[look].strip():
                    look += 1
                if look < len(lines):
                    nxt_marker = _list_marker(lines[look])
                    if nxt_marker is not None and nxt_marker[0] == base_indent and nxt_marker[1] == kind:
                        idx = look
                        break
                    if nxt_marker is not None and nxt_marker[0] > base_indent:
                        idx = look
                        continue
                idx += 1
                break
            nxt_marker = _list_marker(nxt)
            if nxt_marker is not None:
                if nxt_marker[0] > base_indent:
                    nested_html, idx = _render_list(lines, idx, nxt_marker[0], nxt_marker[1])
                    nested_parts.append(nested_html)
                    continue
                break
            if (
                _ATX_HEADING_RE.match(nxt)
                or _FENCE_OPEN_RE.match(nxt)
                or _HR_RE.match(nxt)
                or _BLOCKQUOTE_RE.match(nxt)
                or _is_table_start(lines, idx)
            ):
                break
            # Continuation line indented beyond marker or wrapped paragraph line.
            if nxt.startswith(" " * (base_indent + 2)) or nxt.startswith("\t"):
                text_parts.append(nxt.strip())
                idx += 1
                continue
            break
        item_html = _render_inline(" ".join(p for p in text_parts if p)) + "".join(nested_parts)
        items.append(f"<li>{item_html}</li>")
    start_attr = f' start="{start_num}"' if kind == "ol" and start_num is not None and start_num != 1 else ""
    return f"<{kind}{start_attr}>{''.join(items)}</{kind}>", idx


class _MarkdownResult:
    __slots__ = ("blocks", "h2_anchors", "headings", "title")

    def __init__(self) -> None:
        self.title: str | None = None
        self.h2_anchors: list[tuple[str, str]] = []
        self.headings: list[str] = []
        self.blocks: list[tuple[str, str]] = []  # (kind, html)


def _parse_markdown_blocks(markdown: str, *, anchor_state: list[int] | None = None) -> _MarkdownResult:
    """Parse Markdown into structured HTML blocks using pure stdlib Python."""
    result = _MarkdownResult()
    counter = anchor_state if anchor_state is not None else [0]
    lines = markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    idx = 0
    n = len(lines)
    while idx < n:
        line = lines[idx]
        if not line.strip():
            idx += 1
            continue
        # Fenced code block
        if m := _FENCE_OPEN_RE.match(line):
            fence = m.group(1)
            fence_char, fence_len = fence[0], len(fence)
            close_re = re.compile(rf"^[ ]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$")
            idx += 1
            code_lines: list[str] = []
            while idx < n and not close_re.match(lines[idx]):
                code_lines.append(lines[idx])
                idx += 1
            if idx < n:
                idx += 1
            code_html = f"<pre><code>{escape(chr(10).join(code_lines), quote=False)}</code></pre>"
            result.blocks.append(("code", code_html))
            continue
        # ATX heading
        if m := _ATX_HEADING_RE.match(line):
            level = len(m.group(1))
            raw_title = (m.group(2) or "").strip()
            plain = _strip_inline_markdown(raw_title)
            result.headings.append(plain)
            if level == 1 and result.title is None and plain:
                result.title = plain
            if level == 2:
                counter[0] += 1
                sec_id = f"sec-{counter[0]}"
                result.h2_anchors.append((sec_id, plain or f"Section {counter[0]}"))
                result.blocks.append(("h2", f'<h2 id="{sec_id}">{_render_inline(raw_title)}</h2>'))
            else:
                result.blocks.append((f"h{level}", f"<h{level}>{_render_inline(raw_title)}</h{level}>"))
            idx += 1
            continue
        # GFM table (check before HR so pipe-free separators aren't confused)
        if _is_table_start(lines, idx):
            table_html, idx = _render_table(lines, idx)
            result.blocks.append(("table", table_html))
            continue
        # Horizontal rule
        if _HR_RE.match(line):
            result.blocks.append(("hr", "<hr>"))
            idx += 1
            continue
        # Blockquote
        if _BLOCKQUOTE_RE.match(line):
            quote_lines: list[str] = []
            while idx < n:
                if qm := _BLOCKQUOTE_RE.match(lines[idx]):
                    quote_lines.append(qm.group(1))
                    idx += 1
                else:
                    break
            inner = _parse_markdown_blocks("\n".join(quote_lines), anchor_state=counter)
            inner_html = "".join(html for _, html in inner.blocks)
            result.blocks.append(("blockquote", f"<blockquote>{inner_html}</blockquote>"))
            continue
        # Unordered / ordered list
        if marker := _list_marker(line):
            list_html, idx = _render_list(lines, idx, marker[0], marker[1])
            result.blocks.append(("list", list_html))
            continue
        # Paragraph
        para_lines: list[str] = []
        while idx < n:
            cur = lines[idx]
            if not cur.strip():
                break
            if para_lines and (
                _ATX_HEADING_RE.match(cur)
                or _FENCE_OPEN_RE.match(cur)
                or _HR_RE.match(cur)
                or _BLOCKQUOTE_RE.match(cur)
                or _list_marker(cur) is not None
                or _is_table_start(lines, idx)
            ):
                break
            para_lines.append(cur)
            idx += 1
        rendered_lines: list[str] = []
        for i_line, pline in enumerate(para_lines):
            hard_break = i_line < len(para_lines) - 1 and pline.endswith("  ")
            rendered_lines.append(_render_inline(pline.strip()) + ("<br>" if hard_break else " "))
        para_html = "".join(rendered_lines).rstrip()
        result.blocks.append(("p", f"<p>{para_html}</p>"))
    return result


def render_markdown_html(markdown: str) -> str:
    """Convert Markdown text to safe escaped HTML fragments."""
    parsed = _parse_markdown_blocks(markdown)
    return "".join(html for _, html in parsed.blocks)


def render_kpis(kpis: Sequence[Mapping[str, Any]]) -> str:
    """Render validated KPI cards as a responsive 1-to-4 column banner grid."""
    if not kpis:
        return ""
    cards: list[str] = []
    for kpi in kpis:
        label = escape(str(kpi["label"]), quote=True)
        value = escape(str(kpi["value"]), quote=True)
        tone = str(kpi.get("tone") or "neutral")
        if tone not in _TONE_HEX:
            tone = "neutral"
        delta_text = str(kpi.get("delta") or "").strip()
        delta_html = (
            f'<span class="kpi-delta tone-{tone}">{escape(delta_text, quote=True)}</span>'
            if delta_text
            else ""
        )
        cards.append(
            '<div class="kpi-card">'
            f'<div class="kpi-label">{label}</div>'
            f'<div class="kpi-value">{value}</div>'
            f"{delta_html}"
            "</div>"
        )
    return f'<section class="kpi-grid" aria-label="Key metrics">{"".join(cards)}</section>'


def _fmt_num(value: float, unit: str = "") -> str:
    if value == 0:
        num = "0"
    elif abs(value) >= 1000 and value == int(value):
        num = f"{int(value):,}"
    elif abs(value) >= 1000:
        num = f"{value:,.2f}".rstrip("0").rstrip(".")
    elif value == int(value):
        num = f"{int(value)}"
    elif abs(value) >= 1:
        num = f"{value:.2f}".rstrip("0").rstrip(".")
    elif abs(value) >= 0.01:
        num = f"{value:.3f}".rstrip("0").rstrip(".")
    else:
        num = f"{value:.4g}"
    if not unit:
        return num
    if unit == "%":
        return f"{num}%"
    return f"{num} {unit}"


def _truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max(1, max_chars - 1)].rstrip() + "…"


def _nice_ticks(lo: float, hi: float, count: int = 4) -> list[float]:
    if not (math.isfinite(lo) and math.isfinite(hi)):
        return [0.0, 1.0]
    if hi <= lo:
        if lo == 0:
            return [0.0, 0.5, 1.0]
        pad = abs(lo) * 0.2 or 1.0
        lo, hi = lo - pad, hi + pad
    raw_step = (hi - lo) / max(1, count)
    exponent = math.floor(math.log10(raw_step))
    magnitude = 10.0**exponent
    norm = raw_step / magnitude
    if norm <= 1.0:
        step = 1.0 * magnitude
    elif norm <= 2.0:
        step = 2.0 * magnitude
    elif norm <= 2.5:
        step = 2.5 * magnitude
    elif norm <= 5.0:
        step = 5.0 * magnitude
    else:
        step = 10.0 * magnitude
    start = math.floor(lo / step) * step
    end = math.ceil(hi / step) * step
    ticks: list[float] = []
    val = start
    guard = 0
    while val <= end + step * 1e-6 and guard < 20:
        ticks.append(0.0 if abs(val) < step * 1e-9 else val)
        val += step
        guard += 1
    return ticks if len(ticks) >= 2 else [lo, hi]


def _rounded_rect_path(x: float, y: float, w: float, h: float, r_tl: float, r_tr: float, r_br: float, r_bl: float) -> str:
    max_r = min(w / 2.0, h / 2.0)
    rtl, rtr, rbr, rbl = (min(r, max_r) for r in (r_tl, r_tr, r_br, r_bl))
    return (
        f"M{x + rtl:.2f},{y:.2f} "
        f"H{x + w - rtr:.2f} "
        f"A{rtr:.2f},{rtr:.2f} 0 0 1 {x + w:.2f},{y + rtr:.2f} "
        f"V{y + h - rbr:.2f} "
        f"A{rbr:.2f},{rbr:.2f} 0 0 1 {x + w - rbr:.2f},{y + h:.2f} "
        f"H{x + rbl:.2f} "
        f"A{rbl:.2f},{rbl:.2f} 0 0 1 {x:.2f},{y + h - rbl:.2f} "
        f"V{y + rtl:.2f} "
        f"A{rtl:.2f},{rtl:.2f} 0 0 1 {x + rtl:.2f},{y:.2f} Z"
    )


def _tone_color(tone: Any, default: str = "#2563eb") -> str:
    if isinstance(tone, str) and tone in _TONE_HEX:
        return _TONE_HEX[tone]
    return default


def _render_bar_svg(chart: Mapping[str, Any], *, is_comparison: bool) -> tuple[str, str]:
    items = chart["items"]
    unit = str(chart.get("unit") or "")
    has_paired = is_comparison and any("secondary_value" in item for item in items)
    width = 820
    label_w = 210
    plot_left = float(label_w)
    plot_right = 682.0
    plot_w = plot_right - plot_left
    top_pad = 12.0
    bottom_pad = 30.0
    row_h = 54.0 if has_paired else 38.0
    height = int(top_pad + len(items) * row_h + bottom_pad)

    values: list[float] = []
    for item in items:
        values.append(float(item["value"]))
        if "secondary_value" in item:
            values.append(float(item["secondary_value"]))
    lo = min(0.0, min(values))
    hi = max(0.0, max(values))
    ticks = _nice_ticks(lo, hi, count=4)
    axis_min, axis_max = ticks[0], ticks[-1]
    span = axis_max - axis_min or 1.0

    def x_pos(val: float) -> float:
        return plot_left + ((val - axis_min) / span) * plot_w

    zero_x = x_pos(0.0)
    parts: list[str] = [
        f'<svg class="chart-svg" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" role="img" aria-label="{escape(str(chart["title"]), quote=True)}">',
    ]
    # Gridlines and bottom tick labels
    y_bottom = top_pad + len(items) * row_h
    for tick in ticks:
        tx = x_pos(tick)
        is_zero = abs(tick) < 1e-12
        stroke = "#cbd5e1" if is_zero else "#eef0f3"
        dash = "" if is_zero else ' stroke-dasharray="3,3"'
        parts.append(
            f'<line x1="{tx:.2f}" y1="{top_pad:.2f}" x2="{tx:.2f}" y2="{y_bottom:.2f}" '
            f'stroke="{stroke}" stroke-width="1"{dash}/>'
        )
        parts.append(
            f'<text x="{tx:.2f}" y="{y_bottom + 18:.2f}" text-anchor="middle" fill="#6b7280" '
            f'font-size="11" font-family="{_MONO_FONT}">{escape(_fmt_num(tick, unit), quote=True)}</text>'
        )

    for idx, item in enumerate(items):
        raw_label = str(item["label"])
        short_label = _truncate(raw_label, 26)
        row_y = top_pad + idx * row_h
        val = float(item["value"])
        note = str(item.get("note") or "")

        if has_paired:
            sec_val = float(item["secondary_value"]) if "secondary_value" in item else None
            mid_y = row_y + row_h / 2.0
            tip = f"{raw_label}: {_fmt_num(val, unit)}"
            if sec_val is not None:
                tip += f" -> {_fmt_num(sec_val, unit)}"
            if note:
                tip += f" ({note})"
            parts.append(f"<g><title>{escape(tip, quote=True)}</title>")
            parts.append(
                f'<text x="{plot_left - 14:.2f}" y="{mid_y:.2f}" text-anchor="end" dominant-baseline="central" '
                f'fill="#1f2328" font-size="13" font-family="{_SANS_FONT}">{escape(short_label, quote=True)}</text>'
            )
            bar_h = 15.0
            y1 = row_y + 9.0
            bx1 = min(zero_x, x_pos(val))
            bw1 = max(2.0 if val != 0 else 0.0, abs(x_pos(val) - zero_x))
            parts.append(
                f'<rect x="{bx1:.2f}" y="{y1:.2f}" width="{bw1:.2f}" height="{bar_h:.2f}" rx="3.5" fill="{_BASELINE_HEX}"/>'
            )
            parts.append(
                f'<text x="{plot_right + 12:.2f}" y="{y1 + bar_h / 2.0:.2f}" dominant-baseline="central" '
                f'fill="#57606a" font-size="12" font-family="{_MONO_FONT}">{escape(_fmt_num(val, unit), quote=True)}</text>'
            )
            if sec_val is not None:
                y2 = y1 + bar_h + 5.0
                bx2 = min(zero_x, x_pos(sec_val))
                bw2 = max(2.0 if sec_val != 0 else 0.0, abs(x_pos(sec_val) - zero_x))
                sec_color = _tone_color(item.get("tone"), "#2563eb")
                parts.append(
                    f'<rect x="{bx2:.2f}" y="{y2:.2f}" width="{bw2:.2f}" height="{bar_h:.2f}" rx="3.5" fill="{sec_color}"/>'
                )
                parts.append(
                    f'<text x="{plot_right + 12:.2f}" y="{y2 + bar_h / 2.0:.2f}" dominant-baseline="central" '
                    f'fill="#111827" font-size="12" font-weight="600" font-family="{_MONO_FONT}">'
                    f"{escape(_fmt_num(sec_val, unit), quote=True)}</text>"
                )
            parts.append("</g>")
        else:
            bar_h = 22.0
            by = row_y + (row_h - bar_h) / 2.0
            mid_y = row_y + row_h / 2.0
            bx = min(zero_x, x_pos(val))
            bw = max(2.0 if val != 0 else 0.0, abs(x_pos(val) - zero_x))
            default_col = _BASELINE_HEX if (is_comparison and idx == 0 and not item.get("tone")) else "#2563eb"
            fill = _tone_color(item.get("tone"), default_col)
            tip = f"{raw_label}: {_fmt_num(val, unit)}" + (f" ({note})" if note else "")
            parts.append(f"<g><title>{escape(tip, quote=True)}</title>")
            parts.append(
                f'<text x="{plot_left - 14:.2f}" y="{mid_y:.2f}" text-anchor="end" dominant-baseline="central" '
                f'fill="#1f2328" font-size="13" font-family="{_SANS_FONT}">{escape(short_label, quote=True)}</text>'
            )
            parts.append(
                f'<rect x="{bx:.2f}" y="{by:.2f}" width="{bw:.2f}" height="{bar_h:.2f}" rx="4" fill="{fill}"/>'
            )
            parts.append(
                f'<text x="{plot_right + 12:.2f}" y="{mid_y:.2f}" dominant-baseline="central" '
                f'fill="#111827" font-size="12.5" font-weight="600" font-family="{_MONO_FONT}">'
                f"{escape(_fmt_num(val, unit), quote=True)}</text>"
            )
            parts.append("</g>")

    parts.append("</svg>")
    legend_html = ""
    if has_paired:
        primary_label = escape(str(chart.get("primary_label") or "Baseline"), quote=True)
        secondary_label = escape(str(chart.get("secondary_label") or "Candidate"), quote=True)
        legend_html = (
            '<div class="chart-legend">'
            f'<span class="chart-legend-item"><span class="chart-swatch swatch-baseline"></span>{primary_label}</span>'
            f'<span class="chart-legend-item"><span class="chart-swatch swatch-0"></span>{secondary_label}</span>'
            "</div>"
        )
    return "".join(parts), legend_html


def _render_stacked_bar_svg(chart: Mapping[str, Any]) -> tuple[str, str]:
    items = chart["items"]
    unit = str(chart.get("unit") or "")
    total = sum(float(item["value"]) for item in items)
    width = 820
    pad_x = 8.0
    bar_w = width - 2 * pad_x
    bar_y = 14.0
    bar_h = 42.0
    height = 84

    nonzero = [
        (idx, item, float(item["value"]))
        for idx, item in enumerate(items)
        if float(item["value"]) > 0
    ]

    def seg_color_and_class(idx: int, item: Mapping[str, Any]) -> tuple[str, str]:
        tone = item.get("tone")
        if isinstance(tone, str) and tone in _TONE_HEX:
            return _TONE_HEX[tone], f"swatch-{tone}"
        return _STACKED_PALETTE[idx % len(_STACKED_PALETTE)], f"swatch-{idx % len(_STACKED_PALETTE)}"

    parts: list[str] = [
        f'<svg class="chart-svg" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" role="img" aria-label="{escape(str(chart["title"]), quote=True)}">',
    ]
    cursor = pad_x
    for pos, (idx, item, val) in enumerate(nonzero):
        share = val / total if total > 0 else 0.0
        seg_w = bar_w * share
        # Prevent tiny float drift on last segment
        if pos == len(nonzero) - 1:
            seg_w = max(0.0, pad_x + bar_w - cursor)
        color, _ = seg_color_and_class(idx, item)
        pct = share * 100.0
        tip = f"{item['label']}: {_fmt_num(val, unit)} ({pct:.1f}%)"
        if note := str(item.get("note") or ""):
            tip += f" — {note}"
        is_first = pos == 0
        is_last = pos == len(nonzero) - 1
        r_left = 8.0 if is_first else 0.0
        r_right = 8.0 if is_last else 0.0
        parts.append(f"<g><title>{escape(tip, quote=True)}</title>")
        if r_left > 0 or r_right > 0:
            d = _rounded_rect_path(cursor, bar_y, seg_w, bar_h, r_left, r_right, r_right, r_left)
            parts.append(f'<path d="{d}" fill="{color}"/>')
        else:
            parts.append(f'<rect x="{cursor:.2f}" y="{bar_y:.2f}" width="{seg_w:.2f}" height="{bar_h:.2f}" fill="{color}"/>')
        if not is_first:
            parts.append(
                f'<line x1="{cursor:.2f}" y1="{bar_y:.2f}" x2="{cursor:.2f}" y2="{bar_y + bar_h:.2f}" '
                f'stroke="#ffffff" stroke-width="1.5"/>'
            )
        if seg_w >= 54.0:
            parts.append(
                f'<text x="{cursor + seg_w / 2.0:.2f}" y="{bar_y + bar_h / 2.0:.2f}" text-anchor="middle" '
                f'dominant-baseline="central" fill="#ffffff" font-size="12" font-weight="600" '
                f'font-family="{_MONO_FONT}">{pct:.1f}%</text>'
            )
        parts.append("</g>")
        cursor += seg_w

    # Bottom 0% .. 100% scale ticks
    for pct_tick in (0, 25, 50, 75, 100):
        tx = pad_x + (pct_tick / 100.0) * bar_w
        anchor = "start" if pct_tick == 0 else "end" if pct_tick == 100 else "middle"
        parts.append(
            f'<text x="{tx:.2f}" y="{bar_y + bar_h + 18:.2f}" text-anchor="{anchor}" fill="#6b7280" '
            f'font-size="11" font-family="{_MONO_FONT}">{pct_tick}%</text>'
        )
    parts.append("</svg>")

    legend_items: list[str] = []
    for idx, item in enumerate(items):
        val = float(item["value"])
        pct = (val / total * 100.0) if total > 0 else 0.0
        _, swatch_cls = seg_color_and_class(idx, item)
        label = escape(str(item["label"]), quote=True)
        val_txt = escape(_fmt_num(val, unit), quote=True)
        legend_items.append(
            '<span class="chart-legend-item">'
            f'<span class="chart-swatch {swatch_cls}"></span>'
            f"<span><strong>{label}</strong> — {val_txt} ({pct:.1f}%)</span>"
            "</span>"
        )
    return "".join(parts), f'<div class="chart-legend">{"".join(legend_items)}</div>'


def _render_line_svg(chart: Mapping[str, Any]) -> tuple[str, str]:
    items = chart["items"]
    unit = str(chart.get("unit") or "")
    has_secondary = any("secondary_value" in item for item in items)
    width = 820
    height = 290
    pad_left = 76.0
    pad_right = 34.0
    pad_top = 28.0
    pad_bottom = 52.0
    plot_w = width - pad_left - pad_right
    plot_h = height - pad_top - pad_bottom

    all_vals = [float(item["value"]) for item in items]
    if has_secondary:
        all_vals.extend(float(item["secondary_value"]) for item in items if "secondary_value" in item)
    raw_lo, raw_hi = min(all_vals), max(all_vals)
    if raw_lo >= 0 and raw_hi > 0 and raw_lo <= 0.4 * raw_hi:
        lo_bound = 0.0
        hi_bound = raw_hi * 1.08
    elif raw_lo == raw_hi:
        delta = abs(raw_lo) * 0.15 or 1.0
        lo_bound = raw_lo - delta
        hi_bound = raw_hi + delta
    else:
        pad = (raw_hi - raw_lo) * 0.12
        lo_bound = raw_lo - pad
        hi_bound = raw_hi + pad
    ticks = _nice_ticks(lo_bound, hi_bound, count=4)
    y_min, y_max = ticks[0], ticks[-1]
    y_span = y_max - y_min or 1.0

    def x_at(index: int) -> float:
        if len(items) == 1:
            return pad_left + plot_w / 2.0
        return pad_left + (index / (len(items) - 1)) * plot_w

    def y_at(val: float) -> float:
        return pad_top + (1.0 - (val - y_min) / y_span) * plot_h

    parts: list[str] = [
        f'<svg class="chart-svg" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" role="img" aria-label="{escape(str(chart["title"]), quote=True)}">',
    ]
    # Horizontal gridlines and y-axis ticks
    for tick in ticks:
        ty = y_at(tick)
        parts.append(
            f'<line x1="{pad_left:.2f}" y1="{ty:.2f}" x2="{width - pad_right:.2f}" y2="{ty:.2f}" '
            f'stroke="#eef0f3" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{pad_left - 10:.2f}" y="{ty:.2f}" text-anchor="end" dominant-baseline="central" '
            f'fill="#6b7280" font-size="11" font-family="{_MONO_FONT}">{escape(_fmt_num(tick, unit), quote=True)}</text>'
        )
    # Bottom axis line
    axis_y = pad_top + plot_h
    parts.append(
        f'<line x1="{pad_left:.2f}" y1="{axis_y:.2f}" x2="{width - pad_right:.2f}" y2="{axis_y:.2f}" '
        f'stroke="#d1d5db" stroke-width="1"/>'
    )

    # Secondary series (optional dashed reference line)
    if has_secondary:
        sec_pts = [
            (x_at(i), y_at(float(item["secondary_value"])))
            for i, item in enumerate(items)
            if "secondary_value" in item
        ]
        if len(sec_pts) >= 2:
            pts_str = " ".join(f"{px:.2f},{py:.2f}" for px, py in sec_pts)
            parts.append(
                f'<polyline points="{pts_str}" fill="none" stroke="{_BASELINE_HEX}" '
                f'stroke-width="2" stroke-dasharray="5,4" stroke-linejoin="round"/>'
            )
        for px, py in sec_pts:
            parts.append(f'<circle cx="{px:.2f}" cy="{py:.2f}" r="3.5" fill="{_BASELINE_HEX}"/>')

    # Primary series line
    prim_pts = [(x_at(i), y_at(float(item["value"]))) for i, item in enumerate(items)]
    if len(prim_pts) >= 2:
        pts_str = " ".join(f"{px:.2f},{py:.2f}" for px, py in prim_pts)
        parts.append(
            f'<polyline points="{pts_str}" fill="none" stroke="#2563eb" '
            f'stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round"/>'
        )

    step_stride = max(1, math.ceil(len(items) / 8))
    label_stride = max(1, math.ceil(len(items) / 10))
    for i, (item, (px, py)) in enumerate(zip(items, prim_pts, strict=True)):
        val = float(item["value"])
        raw_label = str(item["label"])
        dot_color = _tone_color(item.get("tone"), "#2563eb")
        tip = f"{raw_label}: {_fmt_num(val, unit)}"
        if "secondary_value" in item:
            tip += f" (ref: {_fmt_num(float(item['secondary_value']), unit)})"
        if note := str(item.get("note") or ""):
            tip += f" — {note}"
        parts.append(f"<g><title>{escape(tip, quote=True)}</title>")
        parts.append(
            f'<circle cx="{px:.2f}" cy="{py:.2f}" r="4.5" fill="#ffffff" stroke="{dot_color}" stroke-width="2.5"/>'
        )
        show_val = (i % label_stride == 0) or i == len(items) - 1
        if show_val:
            val_y = max(14.0, py - 12.0)
            parts.append(
                f'<text x="{px:.2f}" y="{val_y:.2f}" text-anchor="middle" fill="#111827" '
                f'font-size="11.5" font-weight="600" font-family="{_MONO_FONT}">'
                f"{escape(_fmt_num(val, unit), quote=True)}</text>"
            )
        show_x = (i % step_stride == 0) or i == len(items) - 1
        if show_x:
            short_x = _truncate(raw_label, 14)
            parts.append(
                f'<text x="{px:.2f}" y="{axis_y + 22:.2f}" text-anchor="middle" fill="#57606a" '
                f'font-size="11.5" font-family="{_SANS_FONT}">{escape(short_x, quote=True)}</text>'
            )
        parts.append("</g>")

    parts.append("</svg>")
    legend_html = ""
    if has_secondary:
        primary_label = escape(str(chart.get("primary_label") or "Series"), quote=True)
        secondary_label = escape(str(chart.get("secondary_label") or "Reference"), quote=True)
        legend_html = (
            '<div class="chart-legend">'
            f'<span class="chart-legend-item"><span class="chart-swatch swatch-0"></span>{primary_label}</span>'
            f'<span class="chart-legend-item"><span class="chart-swatch swatch-baseline"></span>{secondary_label}</span>'
            "</div>"
        )
    return "".join(parts), legend_html


def render_charts(charts: Sequence[Mapping[str, Any]]) -> str:
    """Render validated chart specs as passive zero-script inline SVG figures."""
    if not charts:
        return ""
    figures: list[str] = []
    for chart in charts:
        kind = str(chart["kind"])
        title = escape(str(chart["title"]), quote=True)
        subtitle = str(chart.get("subtitle") or "").strip()
        sub_html = f'<div class="chart-subtitle">{escape(subtitle, quote=True)}</div>' if subtitle else ""
        if kind == "stacked_bar":
            svg_html, legend_html = _render_stacked_bar_svg(chart)
        elif kind == "line":
            svg_html, legend_html = _render_line_svg(chart)
        else:
            svg_html, legend_html = _render_bar_svg(chart, is_comparison=(kind == "comparison"))
        notes = [
            f"<li><strong>{escape(str(item['label']), quote=True)}:</strong> {escape(str(item['note']), quote=True)}</li>"
            for item in chart["items"]
            if str(item.get("note") or "").strip()
        ]
        notes_html = f'<ul class="chart-notes">{"".join(notes)}</ul>' if notes else ""
        figures.append(
            '<figure class="chart-card">'
            f'<figcaption><div class="chart-title">{title}</div>{sub_html}</figcaption>'
            f"{svg_html}{legend_html}{notes_html}"
            "</figure>"
        )
    return f'<section class="charts-section" aria-label="Charts">{"".join(figures)}</section>'


def _render_toc(anchors: Sequence[tuple[str, str]]) -> str:
    if not anchors:
        return ""
    items = [
        f'<li><a href="#{sec_id}"><span class="toc-num">{idx:02d}</span><span>{escape(label, quote=True)}</span></a></li>'
        for idx, (sec_id, label) in enumerate(anchors, start=1)
    ]
    return (
        '<nav class="toc" aria-label="Table of contents">'
        '<div class="toc-title">Contents</div>'
        f"<ol>{''.join(items)}</ol>"
        "</nav>"
    )


def _sources_already_in_markdown(markdown: str, headings: Sequence[str], sources: Sequence[Mapping[str, Any]]) -> bool:
    if not any(_SOURCES_HEADING_RE.search(h) for h in headings):
        return False
    return any(str(src["id"]) in markdown or str(src["reference"]) in markdown for src in sources)


def _limitations_already_in_markdown(markdown: str, headings: Sequence[str], limitations: Sequence[str]) -> bool:
    if not any(_LIMITATIONS_HEADING_RE.search(h) for h in headings):
        return False
    low_md = markdown.lower()
    return all(item.strip().lower() in low_md for item in limitations)


def _render_sources_appendix(sources: Sequence[Mapping[str, Any]], sec_id: str) -> str:
    rows = [
        "<tr>"
        f"<td><strong>{escape(str(src['id']), quote=True)}</strong></td>"
        f'<td class="source-ref">{escape(str(src["reference"]), quote=True)}</td>'
        f'<td class="source-ref">{escape(str(src["identity"]), quote=True)}</td>'
        f"<td>{escape(str(src['coverage']), quote=True)}</td>"
        "</tr>"
        for src in sources
    ]
    return (
        '<section class="appendix-section">'
        f'<h2 id="{sec_id}">Sources</h2>'
        '<div class="table-wrap"><table>'
        "<thead><tr><th>ID</th><th>Reference</th><th>Identity</th><th>Coverage</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody>"
        "</table></div>"
        "</section>"
    )


def _render_limitations_appendix(limitations: Sequence[str], sec_id: str) -> str:
    items = [f"<li>{escape(text, quote=True)}</li>" for text in limitations]
    return (
        '<section class="appendix-section">'
        f'<h2 id="{sec_id}">Limitations</h2>'
        f'<ul class="limitations-list">{"".join(items)}</ul>'
        "</section>"
    )


def render_markdown_report_body(
    markdown: str,
    *,
    sources: Sequence[Mapping[str, Any]] = (),
    limitations: Sequence[str] = (),
    kpis: Sequence[Mapping[str, Any]] = (),
    charts: Sequence[Mapping[str, Any]] = (),
) -> tuple[str, str]:
    """Render Markdown + KPIs + SVG charts + optional appendices; return (title, body_html)."""
    anchor_counter = [0]
    parsed = _parse_markdown_blocks(markdown, anchor_state=anchor_counter)
    title = parsed.title or "Evidence report"
    anchors = list(parsed.h2_anchors)
    has_markdown_h2 = bool(parsed.h2_anchors)

    appendix_parts: list[str] = []
    if sources and not _sources_already_in_markdown(markdown, parsed.headings, sources):
        anchor_counter[0] += 1
        sec_id = f"sec-{anchor_counter[0]}"
        anchors.append((sec_id, "Sources"))
        appendix_parts.append(_render_sources_appendix(sources, sec_id))
    if limitations and not _limitations_already_in_markdown(markdown, parsed.headings, limitations):
        anchor_counter[0] += 1
        sec_id = f"sec-{anchor_counter[0]}"
        anchors.append((sec_id, "Limitations"))
        appendix_parts.append(_render_limitations_appendix(limitations, sec_id))

    # Split opening H1 (and brief intro before the first H2) so KPIs/TOC/Charts sit at the top.
    first_h2_idx = next((i for i, (kind, _) in enumerate(parsed.blocks) if kind == "h2"), None)
    if first_h2_idx is not None:
        lead_html = "".join(html for _, html in parsed.blocks[:first_h2_idx])
        body_html = "".join(html for _, html in parsed.blocks[first_h2_idx:])
    elif parsed.blocks and parsed.blocks[0][0] == "h1":
        lead_html = parsed.blocks[0][1]
        body_html = "".join(html for _, html in parsed.blocks[1:])
    else:
        lead_html = ""
        body_html = "".join(html for _, html in parsed.blocks)

    toc_html = _render_toc(anchors) if (has_markdown_h2 or len(anchors) >= 2) else ""
    kpi_html = render_kpis(kpis)
    chart_html = render_charts(charts)

    combined = "".join(part for part in (lead_html, kpi_html, toc_html, chart_html, body_html, *appendix_parts) if part)
    return title, combined
