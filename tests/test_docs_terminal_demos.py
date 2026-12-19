from __future__ import annotations

import importlib.util
import os
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
RENDERER_PATH = REPO_ROOT / "scripts" / "docs" / "render_terminal_svg.py"
DEMOS_DIR = REPO_ROOT / "docs" / "assets" / "demos"

EXPECTED_DEMOS = (
    "quickstart-flow.svg",
    "tui-inline-session.svg",
    "gates-and-contracts.svg",
    "role-model-routing.svg",
)


def _load_renderer():
    spec = importlib.util.spec_from_file_location("render_terminal_svg", RENDERER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_terminal_svg_renderer_ansi_wrapping_escaping_and_guards():
    mod = _load_renderer()
    # Extended SGR 38;5;31 and 48;2;31;0;0 must be skipped without falsely turning text red (#E05A5A).
    transcript = (
        "\x1b[38;2;91;156;246m$\x1b[0m echo '<script>alert(1)</script>' & 中文宽度测试\n"
        "\x1b[38;5;31mindexed\x1b[48;2;31;0;0m bg-skipped\x1b[0m\n"
        "Scope: in-session TUI guard active for persistent backend enforcement checks\n"
    )
    svg = mod.render_terminal_svg(
        transcript,
        mod.TerminalSvgSpec(
            title="ergora <demo>\x00\nheader",
            description="Safe & escaped\x07 description",
            badge="demo\tbadge",
            min_cols=40,
            max_cols=46,
        ),
    )
    root = ET.fromstring(svg)
    assert root.tag.endswith("svg")
    assert "<script" not in svg.lower()
    assert "\x00" not in svg
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in svg
    assert 'fill="#5B9CF6"' in svg
    assert 'fill="#E05A5A">indexed' not in svg
    assert 'fill="#E05A5A"> bg-skipped' not in svg
    # Word-boundary wrapping keeps "persistent" intact instead of splitting mid-word.
    assert "persistent" in svg

    empty_svg = mod.render_terminal_svg("", mod.TerminalSvgSpec(title="empty", description="empty"))
    assert ET.fromstring(empty_svg).tag.endswith("svg")

    with pytest.raises(ValueError, match="secret"):
        mod.render_terminal_svg("token=sk-1234567890abcdefghij123456", mod.TerminalSvgSpec(title="ok", description="ok"))
    with pytest.raises(ValueError, match="title"):
        mod.render_terminal_svg("ok", mod.TerminalSvgSpec(title="sk-1234567890abcdefghij123456", description="ok"))
    with pytest.raises(ValueError, match="description"):
        mod.render_terminal_svg("ok", mod.TerminalSvgSpec(title="ok", description="ghp_1234567890abcdefghij123456"))
    with pytest.raises(ValueError, match="badge"):
        mod.render_terminal_svg("ok", mod.TerminalSvgSpec(title="ok", description="ok", badge="AKIA1234567890ABCDEF"))
    with pytest.raises(ValueError, match="min_cols"):
        mod.render_terminal_svg("ok", mod.TerminalSvgSpec(title="ok", description="ok", min_cols=10, max_cols=40))
    with pytest.raises(ValueError, match="max_cols"):
        mod.render_terminal_svg("ok", mod.TerminalSvgSpec(title="ok", description="ok", min_cols=50, max_cols=40))


def test_terminal_svg_cli_rejects_symlinks_traversal_and_non_svg(tmp_path):
    mod = _load_renderer()
    real_in = tmp_path / "in.txt"
    real_in.write_text("$ ergora --version\n0.1.0\n", encoding="utf-8")
    real_out = tmp_path / "out.svg"
    assert mod.main(["--input", str(real_in), "--output", str(real_out), "--title", "t", "--description", "d"]) == 0
    assert ET.fromstring(real_out.read_text(encoding="utf-8")).tag.endswith("svg")

    with pytest.raises(ValueError, match=r"\.svg"):
        mod.main(["--input", str(real_in), "--output", str(tmp_path / "out.txt"), "--title", "t", "--description", "d"])
    with pytest.raises(ValueError, match=r"\.\."):
        mod.main(["--input", str(real_in), "--output", str(tmp_path / "sub" / ".." / "out.svg"), "--title", "t", "--description", "d"])

    if os.name != "nt":
        victim = tmp_path / "victim.svg"
        victim.write_text("KEEP_ME", encoding="utf-8")
        out_link = tmp_path / "out-link.svg"
        out_link.symlink_to(victim)
        with pytest.raises(ValueError, match="symbolic link"):
            mod.main(["--input", str(real_in), "--output", str(out_link), "--title", "t", "--description", "d"])
        assert victim.read_text(encoding="utf-8") == "KEEP_ME"

        in_link = tmp_path / "in-link.txt"
        in_link.symlink_to(real_in)
        with pytest.raises(ValueError, match="symbolic link"):
            mod.main(["--input", str(in_link), "--output", str(tmp_path / "ok2.svg"), "--title", "t", "--description", "d"])


def test_committed_terminal_demo_svgs_are_safe_non_overlapping_and_accurate():
    mod = _load_renderer()
    ns = {"svg": "http://www.w3.org/2000/svg"}
    for name in EXPECTED_DEMOS:
        svg_path = DEMOS_DIR / name
        assert svg_path.is_file(), f"Missing demo SVG: {svg_path}"
        raw = svg_path.read_text(encoding="utf-8")
        root = ET.fromstring(raw)
        assert root.tag.endswith("svg")
        low = raw.lower()
        for forbidden in (
            "<script",
            "onload=",
            "onerror=",
            "<foreignobject",
            'href="http',
            'src="http',
            "url(http",
            "/home/",
            "/tmp/",
        ):
            assert forbidden not in low, f"Forbidden pattern {forbidden!r} in {name}"

        # Verify header title and right badge do not collide horizontally.
        title_el = root.find("svg:title", ns)
        assert title_el is not None and title_el.text
        rects = root.findall("svg:rect", ns)
        badge_rect = next((r for r in rects if r.attrib.get("y") == "9"), None)
        assert badge_rect is not None, f"Missing header badge rect in {name}"
        badge_x = float(badge_rect.attrib["x"])
        title_right = 68.0 + mod.visual_width(title_el.text) * 7.45
        assert badge_x - title_right >= 20.0, f"Header title/badge overlap in {name}: {title_right:.1f} vs {badge_x:.1f}"

    quickstart_svg = (DEMOS_DIR / "quickstart-flow.svg").read_text(encoding="utf-8")
    assert "workflow install-preset evidence-report" in quickstart_svg
    assert "workflow preview ergora-evidence-report" in quickstart_svg
    assert "workflow plumbing verify-manifest" in quickstart_svg

    gates_svg = (DEMOS_DIR / "gates-and-contracts.svg").read_text(encoding="utf-8")
    assert "ADMIT_CANDIDATE" not in gates_svg
    assert "--baseline" not in gates_svg
    assert "ergora workflow presets" in gates_svg and "ergora project show --effective" in gates_svg
    assert "workflow plumbing verify-manifest" in gates_svg and "execution_authorized: false" in gates_svg

    routing_svg = (DEMOS_DIR / "role-model-routing.svg").read_text(encoding="utf-8")
    assert "bind-roles" in routing_svg
    assert "preview_sha256" in routing_svg
    assert "antigravity-cli" in routing_svg
    assert "reasoning_effort=max" in routing_svg
    assert "effort=xhigh" in routing_svg
    assert f'fill="{mod._PALETTE["bg"]}"' in routing_svg
    assert re.search(r"(?<!_)effort=max", routing_svg) is None
    routing_root = ET.fromstring(routing_svg)
    vb_width = float(routing_root.attrib["viewBox"].split()[2])
    assert vb_width >= 760.0
    for text_el in routing_root.findall(".//svg:g/svg:text", ns):
        x_val = float(text_el.attrib.get("x", "0"))
        line_text = "".join(text_el.itertext())
        assert x_val + mod.visual_width(line_text) * 7.8 <= vb_width

    expected_refs = (
        ("docs/getting-started.md", "assets/demos/quickstart-flow.svg"),
        ("docs/zh-CN/getting-started.md", "../assets/demos/quickstart-flow.svg"),
        ("docs/operations/tui-and-themes.md", "../assets/demos/tui-inline-session.svg"),
        ("docs/zh-CN/operations/tui-and-themes.md", "../../assets/demos/tui-inline-session.svg"),
        ("docs/concepts/proposals-execution-and-gates.md", "../assets/demos/gates-and-contracts.svg"),
        ("docs/zh-CN/concepts/proposals-execution-and-gates.md", "../../assets/demos/gates-and-contracts.svg"),
        ("docs/agents/backends.md", "../assets/demos/role-model-routing.svg"),
        ("docs/zh-CN/agents/backends.md", "../../assets/demos/role-model-routing.svg"),
    )
    for rel_doc, expected_img in expected_refs:
        text = (REPO_ROOT / rel_doc).read_text(encoding="utf-8")
        assert expected_img in text, f"{rel_doc} must reference {expected_img}"
