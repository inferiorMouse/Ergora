"""Stage only public inputs, build two isolated sites, and publish a verified tree."""

from __future__ import annotations

import argparse
import copy
import re
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path

if __package__:
    from . import publication as pub
else:
    import publication as pub


def stage(publication: pub.Publication, work: Path) -> None:
    assets = publication.shared_assets()
    for locale in pub.PREFIX:
        docs = work / locale / "docs"
        docs.mkdir(parents=True)
        for name, data in assets.items():
            dest = docs / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
    for name, page in publication.pages.items():
        text = pub.read_input(publication.root / name).decode()
        dest = work / page.locale / "docs" / page.path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(pub.rewrite_markdown(text, page, publication), encoding="utf-8", newline="")


def build_locale(publication: pub.Publication, locale: str, directory: Path) -> None:
    import tomli_w

    project = copy.deepcopy(pub.BASE["project"])
    local = pub.BASE["locales"][locale]
    project.update(
        site_name=local["site_name"],
        site_description=local["site_description"],
        site_url=pub.SITE_URL + pub.PREFIX[locale],
        nav=publication.nav[locale],
        docs_dir="docs",
        site_dir="site",
    )
    theme = project["theme"]
    theme["language"] = local["language"]
    if "toggles" in local:
        for palette, label in zip(theme["palette"], local["toggles"], strict=True):
            palette["toggle"]["name"] = label
    config = f"zensical.{locale}.toml"
    (directory / config).write_text(tomli_w.dumps({"project": project}), encoding="utf-8")
    print(f"Building {locale}", flush=True)
    subprocess.run(
        [sys.executable, "-m", "zensical", "build", "--clean", "--strict", "-f", config], cwd=directory, check=True
    )


def finalize_html(path: Path, route: str) -> None:
    """Adapt the pinned classic theme without reserializing article markup."""
    html = path.read_text(encoding="utf-8")
    for locale, prefix in pub.PREFIX.items():
        root = pub.MOUNT + prefix
        # Head alternates cause the UI to fetch sitemap.xml under each page.
        head = f'<link rel="alternate" href="{root}" hreflang="{locale}">'
        menu = f'<a href="{root}" hreflang="{locale}" class="md-select__link">'
        if html.count(head) != 1 or html.count(menu) != 1:
            raise ValueError(f"Unexpected language controls in {path}")
        html = html.replace(head, "").replace(menu, menu.replace(root, root + route))

    scripts = re.findall(r'<script src="[^"]+"></script>', html)
    if (
        len(scripts) != 2
        or not re.search(r'/assets/javascripts/bundle\.[\w.]+\.js"', scripts[0])
        or not scripts[1].endswith(f'/{pub.MERMAID}"></script>')
    ):
        raise ValueError(f"Unexpected theme scripts in {path}")
    bundle, mermaid = scripts
    html = html.replace(mermaid, "")
    if '<pre class="mermaid">' in html:
        html = html.replace(bundle, mermaid + "\n      " + bundle)
    path.write_text(html, encoding="utf-8")


def finalize_sitemap(path: Path, locale: str) -> None:
    """Publish reciprocal language discovery independently of theme JavaScript."""
    namespace = "http://www.sitemaps.org/schemas/sitemap/0.9"
    xhtml = "http://www.w3.org/1999/xhtml"
    ET.register_namespace("", namespace)
    ET.register_namespace("xhtml", xhtml)
    tree = ET.parse(path)
    for entry in tree.getroot():
        route = entry.findtext(f"{{{namespace}}}loc", "").removeprefix(pub.SITE_URL + pub.PREFIX[locale])
        for lang, prefix in pub.PREFIX.items():
            ET.SubElement(entry, f"{{{xhtml}}}link", rel="alternate", hreflang=lang, href=pub.SITE_URL + prefix + route)
    tree.write(path, encoding="utf-8", xml_declaration=True)


def build(output: Path, publication: pub.Publication) -> None:
    if __package__:
        from .verify_site import verify
    else:
        from verify_site import verify

    # Never merge into an old tree, or remove an unrelated directory.
    if any(pub.is_link(p) for p in (output, *output.absolute().parents)):
        raise ValueError(f"Unexpected symbolic link in output path {output}")
    if output.exists() and (
        not output.is_dir()
        or (
            any(output.iterdir())
            and not all(
                (output / prefix / file).is_file()
                for prefix in pub.PREFIX.values()
                for file in ("index.html", "search.json", "sitemap.xml")
            )
        )
    ):
        raise ValueError(f"Expected an empty directory or previous bilingual site at {output}")
    output.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".zensical-") as tmp:
        work = Path(tmp)
        stage(publication, work)
        for locale in pub.PREFIX:
            build_locale(publication, locale, work / locale)
        site = work / "en/site"
        (work / "zh-CN/site").rename(site / "zh-CN")
        for page in publication.pages.values():
            finalize_html(site / pub.PREFIX[page.locale] / page.route / "index.html", page.route)
        for locale, prefix in pub.PREFIX.items():
            finalize_html(site / prefix / "404.html", "")
            finalize_sitemap(site / prefix / "sitemap.xml", locale)
        verify(site, publication)
        old = work / "previous"
        if output.exists():
            output.rename(old)
        try:
            site.rename(output)
        except OSError:
            if old.exists():
                old.rename(output)
            raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("site"))
    args = parser.parse_args()
    started = time.monotonic()
    build(args.output, pub.Publication.load())
    print(f"Published {args.output} in {time.monotonic() - started:.2f}s")
