#!/usr/bin/env python3
"""Generate or check the bilingual AST-derived compact code map under docs/."""

from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = ROOT / "src" / "ergora"
EN_OUTPUT_PATH = ROOT / "docs" / "architecture" / "CODE_MAP.md"
ZH_OUTPUT_PATH = ROOT / "docs" / "zh-CN" / "architecture" / "CODE_MAP.md"


def _first_summary_line(doc: str | None) -> str:
    if not doc:
        return ""
    for line in doc.splitlines():
        cleaned = " ".join(line.strip().split())
        if cleaned:
            return cleaned[:120]
    return ""


def _public_symbols(tree: ast.Module) -> list[str]:
    symbols: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
            symbols.append(f"`class {node.name}` (L{node.lineno})")
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and not node.name.startswith("_"):
            symbols.append(f"`{node.name}()` (L{node.lineno})")
    return symbols


def _collect_packages() -> tuple[dict[str, list[tuple[str, int, str, list[str]]]], int, int]:
    by_pkg: dict[str, list[tuple[str, int, str, list[str]]]] = {}
    total_files = 0
    total_lines = 0
    for path in sorted(SRC_ROOT.rglob("*.py")):
        rel = path.relative_to(SRC_ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        loc = len(text.splitlines())
        if path.name == "__init__.py" and loc == 0:
            continue
        tree = ast.parse(text, filename=rel)
        summary = _first_summary_line(ast.get_docstring(tree))
        symbols = _public_symbols(tree)
        pkg = rel.rpartition("/")[0] if "/" in rel else "(root)"
        by_pkg.setdefault(pkg, []).append((rel, loc, summary, symbols))
        total_files += 1
        total_lines += loc
    return by_pkg, total_files, total_lines


def build_code_maps() -> tuple[str, str]:
    """Scan src/ergora/**/*.py via Python AST and render deterministic EN and zh-CN maps."""
    by_pkg, total_files, total_lines = _collect_packages()
    pkg_list = ", ".join(f"`{pkg}`" for pkg in sorted(by_pkg))

    en_lines = [
        "# Auto-generated code map",
        "",
        "English · [简体中文](../zh-CN/architecture/CODE_MAP.md) · [Module Map](module-map.md)",
        "",
        "> **Do not edit manually.** Generated deterministically from `src/ergora/**/*.py` by "
        "`scripts/dev/gen_code_map.py` and verified by `tests/test_repo_governance.py`.",
        "> Check this map before proposing new helpers, resolvers, CLI commands, or subsystems to avoid "
        "re-implementing existing capabilities.",
        "",
        f"- **Tracked Python modules**: `{total_files}` files (`{total_lines:,}` lines)",
        f"- **Packages**: {pkg_list}",
        "",
    ]

    zh_lines = [
        "# 自动生成代码地图",
        "",
        "[English](../../architecture/CODE_MAP.md) · 简体中文 · [模块地图](module-map.md)",
        "",
        "> **请勿手工编辑。** 本文件由 `scripts/dev/gen_code_map.py` 基于 `src/ergora/**/*.py` 的 Python AST "
        "确定性生成，并受 `tests/test_repo_governance.py` 门禁校验。",
        "> 新增辅助函数、解析器、CLI 子命令或子系统前，请先核对本图以确认是否已有现成实现。",
        "",
        f"- **追踪 Python 模块**：`{total_files}` 个文件（`{total_lines:,}` 行）",
        f"- **子包列表**：{pkg_list}",
        "",
    ]

    for pkg in sorted(by_pkg):
        entries = by_pkg[pkg]
        pkg_loc = sum(item[1] for item in entries)
        file_count = "1 file" if len(entries) == 1 else f"{len(entries)} files"
        en_lines.append(f"## `{pkg}` ({file_count}, {pkg_loc:,} lines)")
        en_lines.append("")
        zh_lines.append(f"## `{pkg}`（{len(entries)} 个文件，{pkg_loc:,} 行）")
        zh_lines.append("")
        for rel, loc, summary, symbols in entries:
            en_head = f"- **`src/ergora/{rel}`** ({loc} lines)"
            if summary:
                en_head += f" — {summary}"
            en_lines.append(en_head)
            zh_lines.append(f"- **`src/ergora/{rel}`**（{loc} 行）")
            if symbols:
                shown = symbols[:6]
                extra_en = f", ... (+{len(symbols) - 6} more)" if len(symbols) > 6 else ""
                extra_zh = f"，…（另 {len(symbols) - 6} 项）" if len(symbols) > 6 else ""
                en_lines.append(f"  - Public: {', '.join(shown)}{extra_en}")
                zh_lines.append(f"  - 公开符号：{', '.join(shown)}{extra_zh}")
        en_lines.append("")
        zh_lines.append("")

    return "\n".join(en_lines).rstrip() + "\n", "\n".join(zh_lines).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="Verify docs/architecture/CODE_MAP.md and its zh-CN mirror match src/ergora AST.",
    )
    mode.add_argument("--write", dest="check", action="store_false", help="Refresh both generated code maps (default).")
    args = parser.parse_args(argv)
    en_rendered, zh_rendered = build_code_maps()
    targets = ((EN_OUTPUT_PATH, en_rendered), (ZH_OUTPUT_PATH, zh_rendered))
    if args.check:
        stale: list[str] = []
        for path, expected in targets:
            if not path.is_file() or path.read_text(encoding="utf-8") != expected:
                stale.append(path.relative_to(ROOT).as_posix())
        if stale:
            print(
                f"Generated code map out of date: {', '.join(stale)}. "
                "Run `python3 scripts/dev/gen_code_map.py` to refresh.",
                file=sys.stderr,
            )
            return 1
        print("CODE_MAP.md (EN + zh-CN) is up to date.")
        return 0
    for path, expected in targets:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(expected, encoding="utf-8")
        print(f"Wrote {path.relative_to(ROOT).as_posix()} ({len(expected.encode('utf-8'))} bytes).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
