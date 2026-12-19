"""The tracked, public inputs and route map shared by staging and verification."""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import stat
import subprocess
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PREFIX = {"en": "", "zh-CN": "zh-CN/"}
MERMAID = "assets/javascripts/mermaid.min.js"
MAX_JS = 16 * 1024 * 1024
PRIVATE = ("docs/coordination", "docs/zh-CN/coordination")


def private(path: str) -> bool:
    return any(path == root or path.startswith(root + "/") for root in PRIVATE)


def check_public_link(link: str) -> None:
    path = unquote(urlsplit(link).path).replace("\\", "/")
    normalized = "/" + posixpath.normpath(path).strip("/") + "/"
    if any(f"/{root}/" in normalized for root in PRIVATE):
        raise ValueError(f"Private documentation target {link}")


def is_link(path: Path) -> bool:
    is_junction = getattr(path, "is_junction", None)
    return path.is_symlink() or (callable(is_junction) and bool(is_junction()))


def read_input(path: Path, limit: int | None = None) -> bytes:
    """Open only regular files, without following directory or leaf symlinks."""
    if ".." in path.parts:
        raise ValueError(f"Path traversal in {path}")
    path = path.absolute()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    parent = fd = None
    try:
        if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW"):
            for part in path.parts[:-1]:
                child = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent)
                if parent is not None:
                    os.close(parent)
                parent = child
        elif any(is_link(p) for p in (path, *path.parents)):
            raise ValueError(f"Unexpected symbolic link in {path}")
        fd = os.open(path.name if parent is not None else path, flags | getattr(os, "O_NONBLOCK", 0), dir_fd=parent)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (limit and not 0 < info.st_size <= limit):
            raise ValueError(f"Expected regular file of valid size at {path}")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(limit + 1 if limit else -1)
            if limit and not 0 < len(data) <= limit:
                raise ValueError(f"Invalid size at {path}")
            return data
    except OSError as exc:
        raise ValueError(f"Missing, unreadable or symbolic link input {path}") from exc
    finally:
        if fd is not None:
            os.close(fd)
        if parent is not None:
            os.close(parent)


BASE = tomllib.loads(read_input(HERE / "zensical-base.toml").decode())
SITE_URL = BASE["project"]["site_url"]
MOUNT = urlsplit(SITE_URL).path


def mermaid_bytes() -> bytes:
    # An offline override must be the same reviewed distribution.
    manifest = json.loads(read_input(HERE / "vendor/manifest.json"))
    path = Path(os.getenv("ERGORA_DOCS_MERMAID_JS") or HERE / "vendor/mermaid.min.js").expanduser()
    path = path.absolute()
    if path.suffix.lower() != ".js" or (path.is_relative_to(ROOT) and private(path.relative_to(ROOT).as_posix())):
        raise ValueError("Expected a public Mermaid .js file")
    data = read_input(path, MAX_JS)
    if hashlib.sha256(data).hexdigest() != manifest["sha256"]:
        raise ValueError("Mermaid SHA-256 mismatch")
    return data


@dataclass(frozen=True)
class Page:
    locale: str
    path: str
    navigation: tuple[str, ...]

    @property
    def source(self) -> str:
        if self.path == "index.md":
            return "docs/README.md" if self.locale == "en" else "docs/README.zh-CN.md"
        return f"docs/{PREFIX[self.locale]}{self.path}"

    @property
    def route(self) -> str:
        return "" if self.path == "index.md" else self.path.removesuffix(".md") + "/"

    @property
    def url(self) -> str:
        return MOUNT + PREFIX[self.locale] + self.route


@dataclass
class Publication:
    root: Path
    assets: list[str]
    nav: dict[str, list[dict[str, Any]]]
    pages: dict[str, Page]
    tracked: set[str]

    def shared_assets(self) -> dict[str, bytes]:
        assets = {path: read_input(self.root / "docs" / path) for path in self.assets}
        assets[MERMAID] = mermaid_bytes()
        assets["assets/javascripts/mermaid.LICENSE"] = read_input(HERE / "vendor/LICENSE")
        return assets

    @classmethod
    def load(cls, root: Path = ROOT) -> Publication:
        manifest = tomllib.loads(read_input(root / "scripts/docs/navigation.toml").decode())
        pages: dict[str, Page] = {}

        def navigation(
            entries: list[dict[str, Any]], locale: str, parents: tuple[str, ...] = ()
        ) -> list[dict[str, Any]]:
            result = []
            for entry in entries:
                if not entry["en"].strip() or not entry["zh"].strip():
                    raise ValueError(f"Missing navigation translation in {entry}")
                title = entry[BASE["locales"][locale]["language"]]
                labels = (*parents, title)
                if "children" in entry:
                    result.append({title: navigation(entry["children"], locale, labels)})
                    continue
                page = Page(locale, entry["path"], labels)
                if (
                    not re.fullmatch(r"(?:[\w-]+/)*[\w-]+\.md", page.path)
                    or page.path.startswith(("zh-CN/", "coordination/"))
                    or page.path.endswith("/index.md")
                    or page.source in pages
                ):
                    raise ValueError(f"Invalid or duplicate navigation path {page.path}")
                pages[page.source] = page
                result.append({title: page.path})
            return result

        nav = {locale: navigation(manifest["navigation"], locale) for locale in PREFIX}
        assets = manifest["assets"]
        if len(set(assets)) != len(assets) or not all(
            re.fullmatch(r"assets/(?:demos/)?[\w-]+\.(?:svg|css)", path) for path in assets
        ):
            raise ValueError("Invalid public asset inventory")
        tracked = set(subprocess.check_output(["git", "ls-files", "-z"], cwd=root).decode().split("\0")) - {""}
        expected = set(pages) | {f"docs/{name}" for name in assets}
        public = {
            name
            for name in tracked
            if name.startswith("docs/")
            and not private(name)
            and (name.endswith(".md") or name.startswith("docs/assets/"))
        }
        if public != expected or "docs/README.md" not in pages:
            raise ValueError(f"Manifest differs from tracked public inventory: {sorted(public ^ expected)}")
        return cls(root, assets, nav, pages, tracked)


def repository_url(kind: str, path: str) -> str:
    ref = os.getenv("ERGORA_DOCS_GIT_REF") or "main"
    base = (os.getenv("ERGORA_DOCS_REPO_URL") or "https://github.com/inferiorMouse/Ergora").rstrip("/")
    if not re.fullmatch(r"https://[\w.-]+(?::\d+)?(?:/[\w.-]+)+", base) or ".." in base.split("/"):
        raise ValueError("Invalid ERGORA_DOCS_REPO_URL")
    if not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)*", ref) or ".." in ref or "." in ref.split("/"):
        raise ValueError("Invalid ERGORA_DOCS_GIT_REF")
    return f"{base}/{kind}/{ref}/{quote(path)}"


def rewrite_target(target: str, page: Page, publication: Publication) -> str:
    url = urlsplit(target)
    decoded = unquote(url.path, errors="strict")
    check_public_link(target)
    if url.scheme in {"https", "http", "mailto", "tel", "data"} or target.startswith(("#", "?")):
        return target
    if (
        not decoded
        or url.scheme
        or url.netloc
        or decoded.startswith("/")
        or "\\" in decoded
        or "%" in decoded
        or any(ord(c) < 32 for c in target)
    ):
        raise ValueError(f"Ambiguous or unsupported target {target}")
    path = posixpath.normpath(posixpath.join(posixpath.dirname(page.source), decoded))
    if path == ".." or path.startswith("../") or private(path):
        raise ValueError(f"Escaped or private target {target}")
    if decoded.endswith("/") and path in publication.tracked:
        raise ValueError(f"File used as a directory {target}")
    suffix = target[len(url.path) :]
    if path in publication.pages:
        dest = publication.pages[path]
        if dest.locale != page.locale:
            return dest.url + suffix
        staged = dest.path
    elif path.startswith("docs/") and path[5:] in publication.assets:
        staged = path[5:]
    else:
        disk = publication.root / path
        if any(p.is_symlink() for p in (disk, *disk.parents)):
            raise ValueError(f"Symbolic link target {target}")
        if path in publication.tracked and disk.is_file() and not path.startswith("docs/"):
            return repository_url("blob", path) + suffix
        if disk.is_dir() and any(name.startswith(path + "/") for name in publication.tracked):
            return repository_url("tree", path) + suffix
        raise ValueError(f"Missing or unpublished target {target}")
    return posixpath.relpath(staged, posixpath.dirname(page.path) or ".") + suffix


# Match code spans before searching inside them. Only replace the destination,
# preserving image/inline-code labels, titles, whitespace and fenced examples.
_INLINE = re.compile(
    r"(?P<ticks>(?<!`)`+)(?!`).*?(?<!`)(?P=ticks)(?!`)"
    r"|\]\(\s*(?P<target>[^()\s<>]+)(?:\s+(?:\"[^\"]*\"|'[^']*'))?\s*\)"
    r"|(?P<unsupported>\]\(|^ {0,3}\[[^\]\n]+\]:\s)",
    re.DOTALL | re.MULTILINE,
)
_FENCE = re.compile(r"^(?P<prefix>[> \t]*)(?P<marker>`{3,}|~{3,})(?P<info>.*)$")


def blocks(text: str, page: Page) -> Iterator[tuple[str | None, str]]:
    """Yield fence info and verbatim content. None denotes ordinary Markdown."""
    fence = ""
    quote_depth = 0
    info = None
    pending: list[str] = []
    for line in text.splitlines(keepends=True):
        marker = _FENCE.match(line)
        if fence:
            pending.append(line)
            if (
                marker
                and marker["prefix"].count(">") == quote_depth
                and marker["marker"].startswith(fence)
                and not marker["info"].strip()
            ):
                yield info, "".join(pending)
                pending.clear()
                fence = ""
        elif marker and not (marker["marker"].startswith("`") and "`" in marker["info"]):
            yield None, "".join(pending)
            pending = [line]
            quote_depth = marker["prefix"].count(">")
            fence, info = marker["marker"], marker["info"].strip()
        else:
            pending.append(line)
    if fence:
        raise ValueError(f"{page.source}: unclosed code fence")
    yield None, "".join(pending)


def rewrite_markdown(text: str, page: Page, publication: Publication) -> str:
    def replace(match: re.Match[str]) -> str:
        if match["ticks"]:
            return match[0]
        if match["unsupported"]:
            raise ValueError(f"{page.source}: unsupported Markdown link near {match.string[match.start() :][:70]}")
        try:
            new = rewrite_target(match["target"], page, publication)
        except ValueError as exc:
            raise ValueError(f"{page.source}: {exc}") from exc
        start, end = match.span("target")
        return match.string[match.start() : start] + new + match.string[end : match.end()]

    return "".join(body if info is not None else _INLINE.sub(replace, body) for info, body in blocks(text, page))
