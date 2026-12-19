"""Deterministic first-party Obsidian Dark terminal SVG renderer for Ergora docs.

Renders sanitized ANSI/plain terminal transcripts into lightweight, XSS-safe,
zero-binary vector SVG snapshots suitable for Markdown and Zensical pages.
Uses Python standard library only; emits no scripts, foreignObject, or external URLs.
"""

from __future__ import annotations

import argparse
import os
import re
import stat
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape

# Matches 7-bit ANSI CSI SGR sequences and strips unsupported control sequences.
_CSI_RE = re.compile(r"\x1b\[([0-9;]*)([A-Za-z])")
_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_META_WS_RE = re.compile(r"[\r\n\t]+")
_MAX_INPUT_BYTES = 2 * 1024 * 1024
_MIN_COLS_FLOOR = 20

_PALETTE: dict[str, str] = {
    "bg": "#0D0F12",
    "surface": "#13161B",
    "border": "#232833",
    "fg": "#E6E9EF",
    "bright": "#F8FAFC",
    "muted": "#949BA8",
    "dim": "#636B78",
    "blue": "#5B9CF6",
    "green": "#3FB978",
    "amber": "#D99B38",
    "red": "#E05A5A",
    "purple": "#9E7BFF",
    "cyan": "#4FD1C5",
}

_ANSI_FG: dict[int, str] = {
    30: "#636B78",
    31: "#E05A5A",
    32: "#3FB978",
    33: "#D99B38",
    34: "#5B9CF6",
    35: "#9E7BFF",
    36: "#4FD1C5",
    37: "#E6E9EF",
    90: "#949BA8",
    91: "#F87171",
    92: "#4ADE80",
    93: "#FBBF24",
    94: "#7AB3FF",
    95: "#B794F4",
    96: "#67E8F9",
    97: "#F8FAFC",
}

_FORBIDDEN_OUTPUT_RE = re.compile(
    r"(?i)(?:sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|BEGIN\s+(?:RSA|OPENSSH|EC)\s+PRIVATE\s+KEY)"
)


@dataclass(frozen=True)
class StyledSpan:
    """One styled text run inside a terminal line."""

    text: str
    color: str
    bold: bool = False
    dim: bool = False


@dataclass(frozen=True)
class TerminalSvgSpec:
    """Layout and accessibility metadata for a rendered terminal SVG."""

    title: str
    description: str
    badge: str = ""
    min_cols: int = 84
    max_cols: int = 98


def visual_width(text: str) -> int:
    """Return monospace column width counting East-Asian wide glyphs as 2 columns."""
    width = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def _sanitize_metadata(raw: str, field_name: str) -> str:
    stripped = _OSC_RE.sub("", raw)
    stripped = _CSI_RE.sub("", stripped)
    stripped = _META_WS_RE.sub(" ", stripped)
    stripped = _CTRL_RE.sub("", stripped).strip()
    if _FORBIDDEN_OUTPUT_RE.search(stripped):
        raise ValueError(f"Refused to render {field_name} matching a secret or private-key pattern")
    return stripped


def _consume_extended_sgr(codes: list[int], idx: int, color: str) -> tuple[int, str] | None:
    if idx + 1 >= len(codes) or codes[idx] not in (38, 48):
        return None
    mode = codes[idx + 1]
    if mode == 2 and idx + 4 < len(codes):
        if codes[idx] == 38:
            r, g, b = (max(0, min(255, codes[idx + offset])) for offset in (2, 3, 4))
            color = f"#{r:02X}{g:02X}{b:02X}"
        return idx + 5, color
    if mode == 5 and idx + 2 < len(codes):
        return idx + 3, color
    return None


def _apply_sgr(params_raw: str, color: str, bold: bool, dim: bool) -> tuple[str, bool, bool]:
    codes = [int(p) for p in params_raw.split(";") if p.isdigit()] if params_raw else [0]
    idx = 0
    while idx < len(codes):
        ext = _consume_extended_sgr(codes, idx, color)
        if ext is not None:
            idx, color = ext
            continue
        code = codes[idx]
        if code == 0:
            color, bold, dim = _PALETTE["fg"], False, False
        elif code == 1:
            bold = True
        elif code == 2:
            dim = True
        elif code == 22:
            bold, dim = False, False
        elif code == 39:
            color = _PALETTE["fg"]
        elif code in _ANSI_FG:
            color = _ANSI_FG[code]
        idx += 1
    return color, bold, dim


def parse_ansi_lines(transcript: str) -> list[list[StyledSpan]]:
    """Parse an ANSI-colored or plain terminal transcript into safe styled lines."""
    if _FORBIDDEN_OUTPUT_RE.search(transcript):
        raise ValueError("Refused to render transcript matching a secret or private-key pattern")
    cleaned = _OSC_RE.sub("", transcript.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    "))
    parsed_lines: list[list[StyledSpan]] = []
    color, bold, dim = _PALETTE["fg"], False, False

    for raw_line in cleaned.split("\n"):
        spans: list[StyledSpan] = []
        cursor = 0
        for match in _CSI_RE.finditer(raw_line):
            if match.start() > cursor:
                chunk = _CTRL_RE.sub("", raw_line[cursor : match.start()])
                if chunk:
                    spans.append(StyledSpan(text=chunk, color=color, bold=bold, dim=dim))
            if match.group(2) == "m":
                color, bold, dim = _apply_sgr(match.group(1), color, bold, dim)
            cursor = match.end()
        if cursor < len(raw_line):
            tail = _CTRL_RE.sub("", raw_line[cursor:])
            if tail:
                spans.append(StyledSpan(text=tail, color=color, bold=bold, dim=dim))
        parsed_lines.append(spans)
    while parsed_lines and not parsed_lines[-1]:
        parsed_lines.pop()
    return parsed_lines


def _render_tspan(span: StyledSpan) -> str:
    attrs = [f'fill="{span.color}"']
    if span.bold:
        attrs.append('font-weight="600"')
    if span.dim:
        attrs.append('opacity="0.72"')
    return f"<tspan {' '.join(attrs)}>{escape(span.text)}</tspan>"


def _compact_cells(cells: list[tuple[str, str, bool, bool]]) -> list[StyledSpan]:
    spans: list[StyledSpan] = []
    for ch, color, bold, dim in cells:
        if spans and spans[-1].color == color and spans[-1].bold == bold and spans[-1].dim == dim:
            prev = spans[-1]
            spans[-1] = StyledSpan(prev.text + ch, color, bold, dim)
        else:
            spans.append(StyledSpan(ch, color, bold, dim))
    return spans


def _wrap_styled_line(line: list[StyledSpan], max_cols: int) -> list[list[StyledSpan]]:
    """Soft-wrap a styled line on word boundaries when possible."""
    if max_cols <= 0 or not line:
        return [line]
    if sum(visual_width(span.text) for span in line) <= max_cols:
        return [line]
    cells = [(ch, span.color, span.bold, span.dim) for span in line for ch in span.text]
    wrapped: list[list[StyledSpan]] = []
    start = 0
    while start < len(cells):
        indent = 2 if wrapped else 0
        limit = max(1, max_cols - indent)
        col = 0
        end = start
        last_space = -1
        while end < len(cells):
            ch_w = visual_width(cells[end][0])
            if col + ch_w > limit and end > start:
                break
            if cells[end][0] == " ":
                last_space = end
            col += ch_w
            end += 1
        if end < len(cells) and last_space > start:
            chunk = cells[start:last_space]
            start = last_space + 1
        else:
            chunk = cells[start:end]
            start = end
        prefix = [StyledSpan("  ", _PALETTE["dim"])] if wrapped else []
        wrapped.append(prefix + _compact_cells(chunk))
    return wrapped


def render_terminal_svg(transcript: str, spec: TerminalSvgSpec) -> str:
    """Render a sanitized terminal transcript as a self-contained Obsidian Dark SVG."""
    if spec.min_cols < _MIN_COLS_FLOOR:
        raise ValueError(f"min_cols must be at least {_MIN_COLS_FLOOR}")
    if spec.max_cols < spec.min_cols:
        raise ValueError("max_cols must be greater than or equal to min_cols")

    clean_title = _sanitize_metadata(spec.title, "title")
    clean_desc = _sanitize_metadata(spec.description, "description")
    clean_badge = _sanitize_metadata(spec.badge, "badge")

    raw_lines = parse_ansi_lines(transcript)
    lines: list[list[StyledSpan]] = []
    for raw_line in raw_lines:
        lines.extend(_wrap_styled_line(raw_line, spec.max_cols))
    max_cols = max([
        spec.min_cols,
        *(sum(visual_width(span.text) for span in line) for line in lines),
    ])
    font_size = 13
    char_px = 7.85
    line_height = 20
    pad_x = 18
    header_h = 38
    pad_top = 16
    pad_bottom = 18

    body_width = round(max_cols * char_px + pad_x * 2)
    title_px = visual_width(clean_title) * 7.45
    badge_w = max(72, round(visual_width(clean_badge) * 7.2 + 18)) if clean_badge else 0
    header_gap = 28 if clean_badge else 0
    header_min_width = round(68 + title_px + header_gap + badge_w + pad_x)
    width = max(body_width, header_min_width)
    height = header_h + pad_top + max(1, len(lines)) * line_height + pad_bottom

    title_esc = escape(clean_title)
    desc_esc = escape(clean_desc)
    badge_svg = ""
    if clean_badge:
        badge_x = width - pad_x - badge_w
        badge_svg = (
            f'  <rect x="{badge_x}" y="9" width="{badge_w}" height="20" rx="6" '
            f'fill="#1A1E25" stroke="{_PALETTE["border"]}" stroke-width="1"/>\n'
            f'  <text x="{badge_x + badge_w / 2:.1f}" y="22.5" text-anchor="middle" '
            f'font-family="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace" '
            f'font-size="11" fill="{_PALETTE["muted"]}">{escape(clean_badge)}</text>\n'
        )

    rows_svg: list[str] = []
    for idx, line in enumerate(lines):
        if not line:
            continue
        y = header_h + pad_top + (idx + 1) * line_height - 5
        content = "".join(_render_tspan(span) for span in line)
        rows_svg.append(f'    <text x="{pad_x}" y="{y}" xml:space="preserve">{content}</text>')

    body = "\n".join(rows_svg)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" role="img" aria-labelledby="term-title term-desc">\n'
        f'  <title id="term-title">{title_esc}</title>\n'
        f'  <desc id="term-desc">{desc_esc}</desc>\n'
        f'  <rect x="0.5" y="0.5" width="{width - 1}" height="{height - 1}" rx="10" '
        f'fill="{_PALETTE["bg"]}" stroke="{_PALETTE["border"]}" stroke-width="1"/>\n'
        f'  <path d="M1 10.5A9.5 9.5 0 0 1 10.5 1h{width - 21}A9.5 9.5 0 0 1 {width - 1} 10.5V{header_h}H1Z" '
        f'fill="{_PALETTE["surface"]}"/>\n'
        f'  <line x1="1" y1="{header_h}.5" x2="{width - 1}" y2="{header_h}.5" '
        f'stroke="{_PALETTE["border"]}" stroke-width="1"/>\n'
        f'  <circle cx="18" cy="19" r="5" fill="#E05A5A" opacity="0.82"/>\n'
        f'  <circle cx="34" cy="19" r="5" fill="#D99B38" opacity="0.82"/>\n'
        f'  <circle cx="50" cy="19" r="5" fill="#3FB978" opacity="0.82"/>\n'
        f'  <text x="68" y="23" font-family="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace" '
        f'font-size="12" font-weight="600" fill="{_PALETTE["muted"]}">{title_esc}</text>\n'
        f"{badge_svg}"
        f'  <g font-family="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace" '
        f'font-size="{font_size}" fill="{_PALETTE["fg"]}">\n'
        f"{body}\n"
        f"  </g>\n"
        f"</svg>\n"
    )


def _reject_traversal_and_symlinks(raw_path: Path, *, label: str) -> Path:
    if ".." in raw_path.parts:
        raise ValueError(f"{label} must not contain '..' path traversal segments")
    candidate = raw_path.expanduser().absolute()
    if ".." in candidate.parts:
        raise ValueError(f"{label} must not contain '..' path traversal segments")
    if candidate.is_symlink():
        raise ValueError(f"{label} must not be a symbolic link")
    for parent in candidate.parents:
        if parent.is_symlink():
            raise ValueError(f"{label} must not traverse a symlinked parent directory")
    return candidate


def _read_regular_text(raw_path: Path) -> str:
    candidate = _reject_traversal_and_symlinks(raw_path, label="--input")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(candidate, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("--input must be a regular file")
        if st.st_size > _MAX_INPUT_BYTES:
            raise ValueError(f"--input exceeds maximum size of {_MAX_INPUT_BYTES} bytes")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(_MAX_INPUT_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(data) > _MAX_INPUT_BYTES:
        raise ValueError(f"--input exceeds maximum size of {_MAX_INPUT_BYTES} bytes")
    return data.decode("utf-8")


def _write_svg_safely(raw_path: Path, content: str) -> None:
    candidate = _reject_traversal_and_symlinks(raw_path, label="--output")
    if candidate.suffix.lower() != ".svg":
        raise ValueError("--output must have a .svg file extension")
    candidate.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(candidate, flags, 0o644)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("--output must be a regular file")
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(content.encode("utf-8"))
    finally:
        if fd >= 0:
            os.close(fd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render a sanitized terminal transcript to Obsidian Dark SVG.")
    parser.add_argument("--input", type=Path, required=True, help="Input UTF-8 ANSI/plain transcript file.")
    parser.add_argument("--output", type=Path, required=True, help="Destination .svg path.")
    parser.add_argument("--title", required=True, help="Terminal window header title.")
    parser.add_argument("--description", required=True, help="Accessible SVG description.")
    parser.add_argument("--badge", default="", help="Optional right-aligned header pill label.")
    parser.add_argument("--min-cols", type=int, default=84, help="Minimum monospace columns (>= 20).")
    parser.add_argument("--max-cols", type=int, default=98, help="Soft-wrap column limit (>= min-cols).")
    args = parser.parse_args(argv)

    transcript = _read_regular_text(args.input)
    svg = render_terminal_svg(
        transcript,
        TerminalSvgSpec(
            title=args.title,
            description=args.description,
            badge=args.badge,
            min_cols=args.min_cols,
            max_cols=args.max_cols,
        ),
    )
    _write_svg_safely(args.output, svg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
