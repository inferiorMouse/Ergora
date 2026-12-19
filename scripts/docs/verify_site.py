"""Verify the combined Pages artifact, optionally exercising it in Chromium."""

from __future__ import annotations

import argparse
import json
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from importlib.metadata import distribution
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

if __package__:
    from . import publication as pub
else:
    import publication as pub


class Document(HTMLParser):
    def __init__(self, html: str, url: str):
        super().__init__()
        self.url = url
        self.language = ""
        self.ids: set[str] = set()
        self.links: list[tuple[str, str]] = []
        self.menu: list[tuple[str, str]] = []
        self.canonical: list[str] = []
        self.scripts: list[str] = []
        self.nav: set[str] = set()
        self.diagrams = 0
        self.feed(html)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = {k: v or "" for k, v in attrs}
        classes = attr.get("class", "").split()
        if "id" in attr:
            self.ids.add(attr["id"])
        if tag == "html":
            self.language = attr["lang"]
        if tag == "pre" and "mermaid" in classes:
            self.diagrams += 1
        if tag == "link" and attr.get("rel") == "canonical":
            self.canonical.append(attr["href"])
            return
        if tag == "link" and "hreflang" in attr:
            raise ValueError(f"{self.url}: head alternate would trigger a nested sitemap request")
        if tag == "a" and "md-select__link" in classes:
            self.menu.append((attr["hreflang"], attr["href"]))
        if tag == "script" and "src" in attr:
            self.scripts.append(urljoin(self.url, attr["src"]))
        for key in ("src", "href", "poster"):
            if key not in attr:
                continue
            link = attr[key]
            pub.check_public_link(link)
            target = urlsplit(urljoin(self.url, link))
            if target.netloc or target.scheme:
                if key == "href" and tag == "a" and target.scheme in {"http", "https", "mailto", "tel"}:
                    continue
                if target.scheme == "data" and tag == "img":
                    continue
                raise ValueError(f"{self.url}: external resource {link}")
            dest = unquote(target.path)
            if tag == "a" and "md-nav__link" in classes and not target.fragment:
                self.nav.add(dest)
            self.links.append((dest, unquote(target.fragment)))


def check_inventory(site: Path, publication: pub.Publication) -> set[str]:
    """Require exact page and asset sets, including the installed UI's static files."""
    ui = Path(str(distribution("zensical-ui").locate_file("zensical_ui/templates")))
    assets = {
        path.relative_to(ui).as_posix(): path.read_bytes() for path in (ui / "assets").rglob("*") if path.is_file()
    }
    assets.update(publication.shared_assets())
    expected = {pub.PREFIX[p.locale] + p.route + "index.html" for p in publication.pages.values()}
    for prefix in pub.PREFIX.values():
        expected.update(prefix + name for name in (*assets, "search.json", "sitemap.xml", "404.html"))
    files = set()
    for path in site.rglob("*"):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError(f"Unexpected file type {path}")
        if path.is_file():
            files.add(path.relative_to(site).as_posix())
    if files != expected:
        raise ValueError(f"Unexpected or missing files: {sorted(files ^ expected)}")
    for prefix in pub.PREFIX.values():
        for name, data in assets.items():
            if (site / prefix / name).read_bytes() != data:
                raise ValueError(f"Changed asset {prefix}{name}")
    return {pub.MOUNT + name.removesuffix("index.html") for name in files}


def check_indexes(directory: Path, locale: str, pages: dict[str, pub.Page], documents: dict[str, Document]) -> int:
    prefix = pub.PREFIX[locale]
    routes = {page.route for page in pages.values() if page.locale == locale}
    search = json.loads((directory / "search.json").read_text(encoding="utf-8"))
    if search["config"]["lang"] != [pub.BASE["locales"][locale]["language"]]:
        raise ValueError(f"Wrong search language for {locale}")
    if {item["location"].partition("#")[0] for item in search["items"]} != routes:
        raise ValueError(f"Wrong search coverage for {locale}")
    for item in search["items"]:
        route, _, fragment = item["location"].partition("#")
        url = pub.MOUNT + prefix + route
        if tuple(item["path"]) != pages[url].navigation or (fragment and fragment not in documents[url].ids):
            raise ValueError(f"Wrong search navigation or fragment for {url}#{fragment}")
    sitemap = ET.parse(directory / "sitemap.xml").getroot()
    expected = {pub.SITE_URL + prefix + route for route in routes}
    for entry in sitemap:
        loc = entry.findtext("{http://www.sitemaps.org/schemas/sitemap/0.9}loc", "")
        if loc not in expected:
            raise ValueError(f"Unexpected sitemap location {loc}")
        expected.remove(loc)
        route = loc.removeprefix(pub.SITE_URL + prefix)
        links = entry.findall("{http://www.w3.org/1999/xhtml}link")
        if [link.attrib for link in links] != [
            dict(rel="alternate", hreflang=lang, href=pub.SITE_URL + folder + route)
            for lang, folder in pub.PREFIX.items()
        ]:
            raise ValueError(f"Wrong sitemap alternates for {loc}")
    if expected:
        raise ValueError(f"Missing sitemap locations {expected}")
    return len(search["items"])


def verify(site: Path, publication: pub.Publication) -> dict[str, int]:
    files = check_inventory(site, publication)
    routes = {page.route for page in publication.pages.values()}
    pages = {page.url: page for page in publication.pages.values()}
    documents = {}
    diagrams = {}
    for locale, prefix in pub.PREFIX.items():
        directory = site / prefix
        base = pub.MOUNT + prefix
        expected_nav = {base + route for route in routes}
        for route in [*sorted(routes), "404.html"]:
            url = base + route
            path = directory / (route + "index.html" if url in pages else route)
            html = path.read_text(encoding="utf-8")
            doc = documents[url] = Document(html, url)
            if doc.language != pub.BASE["locales"][locale]["language"]:
                raise ValueError(f"Wrong page language at {url}")
            if doc.nav != expected_nav:
                raise ValueError(f"Wrong navigation at {url}: {doc.nav ^ expected_nav}")
            menu = [(lang, pub.MOUNT + folder + (route if url in pages else "")) for lang, folder in pub.PREFIX.items()]
            if doc.menu != menu:
                raise ValueError(f"Wrong language switcher at {url}")
            if url in pages:
                if doc.canonical != [pub.SITE_URL + prefix + route]:
                    raise ValueError(f"Wrong canonical URL at {url}")
                lang, href = menu[1 if locale == "en" else 0]
                label = "English" if lang == "en" else "简体中文"
                if f'<a href="{href}">{label}</a>' not in html:
                    raise ValueError(f"Wrong Markdown language switcher at {url}")
                source = pub.read_input(publication.root / pages[url].source).decode()
                diagrams[url] = sum(info == "mermaid" for info, _ in pub.blocks(source, pages[url]))
            if doc.diagrams != diagrams.get(url, 0):
                raise ValueError(f"Wrong diagram count at {url}")
            if (
                not doc.scripts
                or not doc.scripts[-1].startswith(base + "assets/javascripts/bundle.")
                or doc.scripts[:-1] != ([base + pub.MERMAID] if doc.diagrams else [])
            ):
                raise ValueError(f"Wrong script order at {url}")
        count = check_indexes(directory, locale, pages, documents)
        print(f"{locale}: {len(routes)} routes, {count} search entries")

    links = fragments = 0
    for url, doc in documents.items():
        for dest, fragment in doc.links:
            links += 1
            if dest not in files:
                raise ValueError(f"{url}: broken link to {dest}")
            if fragment:
                fragments += 1
                if dest not in documents or fragment not in documents[dest].ids:
                    raise ValueError(f"{url}: missing fragment {dest}#{fragment}")
    print(
        f"Verified {len(pages)} pages, {sum(diagrams.values())} diagrams, {links} local links ({fragments} fragments)"
    )
    return diagrams


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", type=Path, default=Path("site"))
    parser.add_argument("--browser", action="store_true")
    args = parser.parse_args()
    inventory = verify(args.site, pub.Publication.load())
    if args.browser:
        if __package__:
            from .verify_browser import check_browser
        else:
            from verify_browser import check_browser

        check_browser(args.site, inventory)
