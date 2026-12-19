"""Public staging, failure isolation and the combined Pages artifact."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CANARY = b"SYNTHETIC-UNPUBLISHED-ATTACHMENT"


@pytest.fixture
def tools(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))
    from scripts.docs import stage_zensical

    monkeypatch.delenv("ERGORA_DOCS_MERMAID_JS", raising=False)
    return stage_zensical


@pytest.fixture
def source(tmp_path, tools):
    root = tmp_path / "repo"
    files = {
        "scripts/docs/navigation.toml": """
assets = ["assets/logo.svg", "assets/obsidian.css"]
navigation = [
  { en = "Overview", zh = "概览", path = "index.md" },
  { en = "Reference", zh = "参考", children = [
    { en = "CLI", zh = "命令", path = "reference/cli.md" },
  ] },
]
""",
        "docs/README.md": "# Home\n[简体中文](README.zh-CN.md) [CLI](reference/cli.md)",
        "docs/README.zh-CN.md": "# 主页\n[English](README.md) [命令](zh-CN/reference/cli.md)",
        "docs/reference/cli.md": "# CLI\n[简体中文](../zh-CN/reference/cli.md) [Home](../README.md)",
        "docs/zh-CN/reference/cli.md": "# 命令\n[English](../../reference/cli.md) [主页](../../README.zh-CN.md)",
        "tests/example.py": "pass",
    }
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n", encoding="utf-8")
    (root / "docs/assets").mkdir()
    for asset in ("logo.svg", "obsidian.css"):
        shutil.copyfile(ROOT / "docs/assets" / asset, root / "docs/assets" / asset)
    for folder in ("docs/coordination", "docs/zh-CN/coordination"):
        private = root / folder
        private.mkdir()
        for name in ("notes.md", "raw.json", ".hidden", "demo.svg", "index.html", "local.js"):
            (private / name).write_bytes(CANARY)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    (root / "docs/scratch.md").write_bytes(CANARY)
    return tools.pub.Publication.load(root)


def assert_private_absent(directory):
    for path in directory.rglob("*"):
        assert "coordination" not in path.parts
        if path.is_file():
            assert CANARY not in path.read_bytes(), path


def test_staging_uses_only_public_sources_and_locale_homes(tmp_path, source, tools):
    stage = tmp_path / "stage"
    tools.stage(source, stage)
    assert_private_absent(stage)
    for locale, home, other in (("en", "# Home", "zh-CN/"), ("zh-CN", "# 主页", "")):
        docs = stage / locale / "docs"
        assert {f.relative_to(docs).as_posix() for f in docs.rglob("*") if f.is_file()} == {
            "index.md",
            "reference/cli.md",
            "assets/logo.svg",
            "assets/obsidian.css",
            "assets/javascripts/mermaid.min.js",
            "assets/javascripts/mermaid.LICENSE",
        }
        index = (docs / "index.md").read_text(encoding="utf-8")
        assert index.startswith(home) and "](reference/cli.md)" in index and f"](/Ergora/{other})" in index
        nested = (docs / "reference/cli.md").read_text(encoding="utf-8")
        assert f"](/Ergora/{other}reference/cli/)" in nested and "](../index.md)" in nested


@pytest.mark.parametrize("name", ["docs/reference/cli.md", "docs/reference", "docs/assets/logo.svg", "docs/assets"])
def test_symlinked_public_input_or_parent_fails_closed(name, source, tools, tmp_path):
    path = source.root / name
    is_dir = path.is_dir()
    path.rename(path.with_suffix(".original"))
    private = source.root / "docs/coordination"
    path.symlink_to(private if is_dir else private / "notes.md", target_is_directory=is_dir)
    with pytest.raises(ValueError, match="symbolic link"):
        tools.stage(source, tmp_path / "stage")
    assert_private_absent(tmp_path / "stage")


@pytest.mark.parametrize(
    "substitute",
    [
        "../docs/README.md",
        "/secret.md",
        "coordination/notes.md",
        "zh-CN/coordination/notes.md",
        "index.md",
        "missing.md",
    ],
)
def test_manifest_rejects_escape_private_duplicate_or_missing(source, tools, substitute):
    path = source.root / "scripts/docs/navigation.toml"
    path.write_text(path.read_text(encoding="utf-8").replace("reference/cli.md", substitute), encoding="utf-8")
    with pytest.raises(ValueError, match="navigation|inventory"):
        tools.pub.Publication.load(source.root)


def test_code_safe_link_transformation(source, tools, monkeypatch):
    monkeypatch.setenv("ERGORA_DOCS_GIT_REF", "a" * 40)
    monkeypatch.setenv("ERGORA_DOCS_REPO_URL", "https://github.com/example/docs/")
    page = source.pages["docs/zh-CN/reference/cli.md"]
    untouched = """``[`x`](missing.md)`` and `[multi
line](secret.md)`
````markdown
```md
[hidden](missing.md)
```
[hidden](missing.md)
````
~~~txt
```
[hidden](missing.md)
~~~
> > ~~~markdown
> > [hidden](../../../tests/example.py)
> > ~~~
```[hidden](../../../tests/example.py)```
[external](https://example.org/test) [here](#local)
"""
    text = (
        untouched
        + """[`src`](../../../tests/example.py?q=1#L2 "source")
[folder](../../../tests) [English](../../README.md?lang=en#home)
![image](../../assets/logo.svg 'local') [主页](../../README.zh-CN.md#主页)"""
    )
    base = "https://github.com/example/docs"
    ref = "a" * 40
    assert (
        tools.pub.rewrite_markdown(text, page, source)
        == untouched
        + f"""[`src`]({base}/blob/{ref}/tests/example.py?q=1#L2 "source")
[folder]({base}/tree/{ref}/tests) [English](/Ergora/?lang=en#home)
![image](../assets/logo.svg 'local') [主页](../index.md#主页)"""
    )


@pytest.mark.parametrize(
    "target",
    [
        "missing.md",
        "scratch.md",
        "coordination/raw.json",
        "zh-CN/coordination",
        "%63oordination/notes.md",
        "../../out.md",
        "../%2e%2e/out.md",
        "//outside.invalid/",
        "/etc/file",
        "file:///etc/file",
        "javascript:alert",
        r"..\file",
        "https://github.com/example/docs/blob/main/docs/coordination/notes.md",
    ],
)
def test_invalid_link_targets_are_rejected(source, tools, target):
    with pytest.raises(ValueError, match="docs/README.md"):
        tools.pub.rewrite_markdown(f"[x]({target})", source.pages["docs/README.md"], source)


@pytest.mark.parametrize(
    ("key", "bad"),
    [
        ("GIT_REF", "../main"),
        ("GIT_REF", "one//two"),
        ("REPO_URL", "http://host/repo"),
        ("REPO_URL", "https://host/a/../b"),
    ],
)
def test_invalid_repository_configuration(monkeypatch, tools, key, bad):
    monkeypatch.setenv("ERGORA_DOCS_" + key, bad)
    with pytest.raises(ValueError, match=key):
        tools.pub.repository_url("blob", "file")


def test_mermaid_override_preserves_digest_size_and_path_checks(tmp_path, tools, monkeypatch):
    js = tmp_path / "asset.js"
    monkeypatch.setenv("ERGORA_DOCS_MERMAID_JS", str(js))
    js.write_bytes(b"unreviewed")
    with pytest.raises(ValueError, match="SHA-256"):
        tools.pub.mermaid_bytes()
    with js.open("wb") as handle:
        handle.truncate(16 * 1024 * 1024 + 1)
    with pytest.raises(ValueError, match="size"):
        tools.pub.mermaid_bytes()
    js.unlink()
    js.symlink_to(ROOT / "scripts/docs/vendor/mermaid.min.js")
    with pytest.raises(ValueError, match="symbolic link"):
        tools.pub.mermaid_bytes()
    monkeypatch.setenv("ERGORA_DOCS_MERMAID_JS", str(tmp_path / "nested/../asset.js"))
    with pytest.raises(ValueError, match="traversal"):
        tools.pub.mermaid_bytes()


def test_read_input_fallback_symlink_and_non_directory_output_fail_closed(tmp_path, tools, source, monkeypatch):
    import os

    target = tmp_path / "real.txt"
    target.write_bytes(b"ok")
    link = tmp_path / "link.txt"
    link.symlink_to(target)
    monkeypatch.setattr(os, "supports_dir_fd", set())
    with pytest.raises(ValueError, match="symbolic link"):
        tools.pub.read_input(link)
    assert tools.pub.read_input(target) == b"ok"

    file_output = tmp_path / "not-a-dir"
    file_output.write_text("occupied", encoding="utf-8")
    with pytest.raises(ValueError, match="empty directory or previous bilingual site"):
        tools.build(file_output, source)


def test_strict_build_and_combined_artifact(tmp_path, tools, source):
    # Lightweight wheel qualification excludes the docs extra. The docs workflow
    # also runs both strict builds and the browser unconditionally.
    pytest.importorskip("zensical")
    from scripts.docs.verify_site import verify

    output = tmp_path / "site"
    tools.build(output, source)
    assert_private_absent(output)
    for prefix, lang in (("", "en"), ("zh-CN/", "zh")):
        root = output / prefix
        assert json.loads((root / "search.json").read_bytes())["config"]["lang"] == [lang]
        page = root / "reference/cli/index.html"
        html = page.read_text(encoding="utf-8")
        assert '<link rel="alternate"' not in html
        assert '<a href="/Ergora/reference/cli/" hreflang="en"' in html
        assert '<a href="/Ergora/zh-CN/reference/cli/" hreflang="zh-CN"' in html
        sitemap = (root / "sitemap.xml").read_text(encoding="utf-8")
        assert sitemap.count('rel="alternate"') == 4
        assert '/Ergora/zh-CN/reference/cli/' in sitemap

    page = output / "reference/cli/index.html"
    original = page.read_text(encoding="utf-8")
    for old, new, reason in [
        ('/zh-CN/reference/cli/" hreflang', '/zh-CN/" hreflang', "language switcher"),
        ("</article>", '<a href="#absent">bad</a></article>', "missing fragment"),
        ("</article>", '<img src="https://external.invalid/logo"></article>', "external resource"),
        ("</article>", '<a href="https://example.org/docs/coordination/notes">bad</a></article>', "Private"),
    ]:
        page.write_text(original.replace(old, new), encoding="utf-8")
        with pytest.raises(ValueError, match=reason):
            verify(output, source)
    page.write_text(original, encoding="utf-8")

    stale = output / "old.html"
    stale.write_bytes(CANARY)
    with pytest.raises(ValueError, match="Unexpected or missing"):
        verify(output, source)
    tools.build(output, source)
    assert_private_absent(output)
    (source.root / "docs/README.md").write_text("[broken](missing.md)", encoding="utf-8")
    with pytest.raises(ValueError, match="missing.md"):
        tools.build(output, source)
    assert page.read_text(encoding="utf-8") == original
