"""Ergora Obsidian Minimal brand palette and Convergent Prism icon metadata."""

from __future__ import annotations

from typing import Any

from ergora import __version__
from ergora._paths import DATA_ROOT

BRAND_CONCEPT = "convergent-prism"
BRAND_NAME = "Ergora"
BRAND_TAGLINE = "Contract-bound multi-agent orchestration"

OBSIDIAN_PALETTE: dict[str, str] = {
    "bg_canvas": "#0D0F12",
    "bg_surface": "#13161B",
    "bg_elevated": "#1A1E25",
    "bg_hover": "#222732",
    "border_subtle": "#232833",
    "border_focus": "#3B82F6",
    "text_primary": "#E6E9EF",
    "text_secondary": "#949BA8",
    "text_muted": "#636B78",
    "accent_primary": "#5B9CF6",
    "status_ok": "#3FB978",
    "status_warn": "#D99B38",
    "status_err": "#E05A5A",
    "status_goal": "#9E7BFF",
}

GLYPH_INLINE_UNICODE = "◈"
GLYPH_INLINE_ASCII = "<>"

GLYPH_COMPACT_UNICODE = (
    "───╮\n"
    "──◈\n"
    "───╯"
)

GLYPH_COMPACT_ASCII = (
    "---.\n"
    "--<>\n"
    "---'"
)

GLYPH_ANSI_COMPACT = (
    "\x1b[38;2;140;149;166m───╮\x1b[0m\n"
    "\x1b[38;2;213;220;230m──\x1b[38;2;248;250;252m◈\x1b[0m\n"
    "\x1b[38;2;140;149;166m───╯\x1b[0m"
)


def favicon_svg() -> str:
    """Return the static Convergent Prism SVG favicon markup."""
    return (DATA_ROOT / "console" / "favicon.svg").read_text(encoding="utf-8")


def animated_brand_svg() -> str:
    """Return the reduced-motion-safe animated Convergent Prism SVG markup."""
    return (DATA_ROOT / "console" / "brand-animated.svg").read_text(encoding="utf-8")


def brand_payload() -> dict[str, Any]:
    """Return structured brand metadata shared across CLI, TUI, and Web console."""
    return {
        "schema_version": 1,
        "name": BRAND_NAME,
        "version": __version__,
        "tagline": BRAND_TAGLINE,
        "concept": BRAND_CONCEPT,
        "default_theme": "obsidian",
        "palette": dict(OBSIDIAN_PALETTE),
        "assets": {
            "favicon_url": "/assets/favicon.svg",
            "animated_icon_url": "/assets/brand-animated.svg",
        },
        "glyphs": {
            "inline_unicode": GLYPH_INLINE_UNICODE,
            "inline_ascii": GLYPH_INLINE_ASCII,
            "compact_unicode": GLYPH_COMPACT_UNICODE,
            "compact_ascii": GLYPH_COMPACT_ASCII,
            "compact_ansi": GLYPH_ANSI_COMPACT,
        },
    }
