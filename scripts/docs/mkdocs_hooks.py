"""MkDocs hooks for Ergora's bilingual web documentation site.

Keeps source Markdown in ``docs/`` untouched for raw GitHub browsing and
``tests/test_repo_governance.py`` while enabling ``mkdocs build --strict``:
- Excludes ``README.zh-CN.md`` as a standalone EN page and reads it as the
  source of the ``zh-CN`` home page (``zh-CN/index.html``).
- Rewrites relative links escaping ``docs/`` (``src/``, ``examples/``,
  ``tests/``, ``scripts/``, root Markdown files) and directory links to
  GitHub blob/tree URLs pinned by ``ERGORA_DOCS_GIT_REF`` (default ``main``).
- Rewrites ``README.zh-CN.md`` and cross-locale switcher links to valid
  rendered site URLs without mutating source files.
- Preloads same-origin relative Mermaid JS on pages containing Mermaid
  diagrams so diagrams render offline without CDN requests (using either
  ``ERGORA_DOCS_MERMAID_JS`` or Material's built-in ``privacy`` bundle).
"""

from __future__ import annotations

import os
import posixpath
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mkdocs.plugins import event_priority  # pyright: ignore[reportMissingImports]

_DEFAULT_REPO_URL = "https://github.com/inferiorMouse/Ergora"
_SAFE_GIT_REF_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
_SAFE_HTTPS_URL_RE = re.compile(r"^https://[A-Za-z0-9._:/-]+$")
_FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_FENCE_CLOSE_RE = re.compile(r"^\s*(`{3,}|~{3,})\s*$")
# Match Markdown links (including labels containing inline code spans) BEFORE standalone code spans.
_LINK_OR_CODE_RE = re.compile(
    r"(?P<label>!?\[[^\]]*\])\((?P<target>[^()\s]+)(?:\s+(?P<title>\"[^\"]*\"|'[^']*'))?\)"
    r"|(?P<code>(?P<bt>`+)(?:(?!(?P=bt)).)+(?P=bt))"
)
_BUNDLE_SCRIPT_RE = re.compile(r"(<script\s+src=\"[^\"]*assets/javascripts/bundle\.[^\"]+\.js\"[^>]*></script>)")
_EXTERNAL_SCHEMES = ("http://", "https://", "mailto:", "data:", "tel:")
_MERMAID_PRIVACY_REL = "assets/external/unpkg.com/mermaid@11/dist/mermaid.min.js"
_MERMAID_LOCAL_REL = "assets/javascripts/mermaid.min.js"
_MAX_MERMAID_JS_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True)
class _LinkContext:
    source_docs_rel: str
    from_dest_uri: str
    locale: str
    is_zh_home: bool
    use_directory_urls: bool
    repo_root: Path


def _git_ref() -> str:
    raw = os.environ.get("ERGORA_DOCS_GIT_REF", "main").strip() or "main"
    if ".." in raw or "//" in raw or raw.startswith("/") or raw.endswith("/") or not _SAFE_GIT_REF_RE.fullmatch(raw):
        return "main"
    return raw


def _repo_base_url() -> str:
    raw = os.environ.get("ERGORA_DOCS_REPO_URL", _DEFAULT_REPO_URL).strip().rstrip("/")
    if not raw or not _SAFE_HTTPS_URL_RE.fullmatch(raw):
        return _DEFAULT_REPO_URL
    return raw


def _repo_url(kind: str, repo_rel: str, fragment: str) -> str:
    suffix = f"#{fragment}" if fragment else ""
    return f"{_repo_base_url()}/{kind}/{_git_ref()}/{repo_rel}{suffix}"


def _validate_mermaid_js_path(raw: str) -> Path:
    raw_path = Path(raw)
    if ".." in raw_path.parts:
        raise ValueError("ERGORA_DOCS_MERMAID_JS must not contain '..' path segments")
    candidate = raw_path.expanduser().absolute()
    if candidate.suffix.lower() != ".js":
        raise ValueError("ERGORA_DOCS_MERMAID_JS must point to a .js file")
    if candidate.is_symlink() or any(parent.is_symlink() for parent in candidate.parents):
        raise ValueError("ERGORA_DOCS_MERMAID_JS must not traverse or target a symbolic link")
    try:
        st = os.lstat(candidate)
    except OSError as exc:
        raise ValueError(f"ERGORA_DOCS_MERMAID_JS is not readable: {candidate}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("ERGORA_DOCS_MERMAID_JS must be a regular file")
    if st.st_size <= 0 or st.st_size > _MAX_MERMAID_JS_BYTES:
        raise ValueError(f"ERGORA_DOCS_MERMAID_JS size must be between 1 and {_MAX_MERMAID_JS_BYTES} bytes")
    return candidate


def _local_mermaid_source() -> Path | None:
    raw = os.environ.get("ERGORA_DOCS_MERMAID_JS", "").strip()
    if not raw:
        return None
    return _validate_mermaid_js_path(raw)


def _read_regular_js_bytes(path: Path) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("ERGORA_DOCS_MERMAID_JS must be a regular file")
        if st.st_size <= 0 or st.st_size > _MAX_MERMAID_JS_BYTES:
            raise ValueError(f"ERGORA_DOCS_MERMAID_JS size must be between 1 and {_MAX_MERMAID_JS_BYTES} bytes")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(_MAX_MERMAID_JS_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if not data or len(data) > _MAX_MERMAID_JS_BYTES:
        raise ValueError(f"ERGORA_DOCS_MERMAID_JS size must be between 1 and {_MAX_MERMAID_JS_BYTES} bytes")
    return data


def _rendered_page_rel_url(from_dest_uri: str, target_dest_uri: str, use_directory_urls: bool) -> str:
    """Compute a clean relative site URL between two rendered HTML pages."""
    from_dir = posixpath.dirname(from_dest_uri) or "."
    if use_directory_urls:
        if target_dest_uri == "index.html":
            target_path = "."
        elif target_dest_uri.endswith("/index.html"):
            target_path = target_dest_uri[: -len("index.html")]
        else:
            target_path = target_dest_uri
    else:
        target_path = target_dest_uri
    rel = posixpath.relpath(target_path, from_dir)
    if use_directory_urls and (target_path == "." or target_path.endswith("/")) and not rel.endswith("/"):
        rel = f"{rel}/"
    return "./" if rel in (".", "./") else rel


def _doc_src_to_dest_uri(doc_rel: str, locale: str, use_directory_urls: bool) -> str:
    """Map a docs-relative Markdown path to its rendered HTML destination URI."""
    norm = doc_rel.lstrip("/")
    if norm == "README.zh-CN.md":
        norm = "README.md"
        locale = "zh-CN"
    elif norm.startswith("zh-CN/"):
        norm = norm[len("zh-CN/") :]
        locale = "zh-CN"

    stem = norm[:-3] if norm.endswith(".md") else norm
    if stem == "README" or stem.endswith("/README"):
        html_path = "index.html" if stem == "README" else f"{stem[: -len('README')]}index.html"
    elif use_directory_urls:
        html_path = f"{stem}/index.html"
    else:
        html_path = f"{stem}.html"
    return f"{locale}/{html_path}" if locale != "en" else html_path


def _is_zh_home_page(page: Any) -> bool:
    dest_uri = str(getattr(page.file, "dest_uri", "") or getattr(page.file, "dest_path", "")).replace("\\", "/")
    norm_src = str(getattr(page.file, "norm_src_uri", "") or getattr(page.file, "src_uri", "")).replace("\\", "/")
    return dest_uri == "zh-CN/index.html" and norm_src == "README.md"


def _page_locale(page: Any) -> str:
    dest_uri = str(getattr(page.file, "dest_uri", "") or getattr(page.file, "dest_path", "")).replace("\\", "/")
    return "zh-CN" if dest_uri.startswith("zh-CN/") else "en"


def _source_docs_rel(page: Any) -> str:
    if _is_zh_home_page(page):
        return "README.zh-CN.md"
    return str(page.file.src_uri).replace("\\", "/")


def _rewrite_doc_link(doc_rel: str, sep: str, fragment: str, ctx: _LinkContext) -> str | None:
    if not doc_rel.endswith(".md"):
        return None
    if ctx.is_zh_home and doc_rel.startswith("zh-CN/"):
        return f"{doc_rel[len('zh-CN/') :]}{sep}{fragment}"
    if ctx.locale == "zh-CN" and doc_rel == "README.zh-CN.md":
        zh_local_dir = (
            posixpath.dirname(ctx.source_docs_rel[len("zh-CN/") :])
            if ctx.source_docs_rel.startswith("zh-CN/")
            else ""
        )
        home_rel = posixpath.relpath("README.md", zh_local_dir or ".")
        return f"{home_rel}{sep}{fragment}"

    target_locale = "zh-CN" if (doc_rel == "README.zh-CN.md" or doc_rel.startswith("zh-CN/")) else "en"
    if target_locale == ctx.locale:
        return None
    target_dest = _doc_src_to_dest_uri(doc_rel, target_locale, ctx.use_directory_urls)
    rel_url = _rendered_page_rel_url(ctx.from_dest_uri, target_dest, ctx.use_directory_urls)
    return f"{rel_url}{sep}{fragment}"


def _resolve_repo_contained(repo_root: Path, repo_rel: str) -> Path | None:
    if not repo_rel or repo_rel.startswith(("/", "..")):
        return None
    candidate = (repo_root / repo_rel).resolve()
    if not candidate.is_relative_to(repo_root) or not candidate.exists():
        return None
    return candidate


def _rewrite_link_target(target: str, ctx: _LinkContext) -> str:
    if not target or target.startswith(("#", "/")) or target.startswith(_EXTERNAL_SCHEMES):
        return target

    path_part, sep, fragment = target.partition("#")
    if not path_part or path_part.startswith("/"):
        return target

    source_dir_in_repo = posixpath.dirname(f"docs/{ctx.source_docs_rel}")
    resolved_in_repo = posixpath.normpath(posixpath.join(source_dir_in_repo, path_part))
    target_disk = _resolve_repo_contained(ctx.repo_root, resolved_in_repo)

    if resolved_in_repo != "docs" and not resolved_in_repo.startswith("docs/"):
        if target_disk is not None:
            kind = "tree" if target_disk.is_dir() else "blob"
            return _repo_url(kind, resolved_in_repo, fragment)
        return target

    if path_part.endswith("/") and target_disk is not None and target_disk.is_dir():
        return _repo_url("tree", resolved_in_repo, fragment)

    doc_rel = resolved_in_repo[len("docs/") :] if resolved_in_repo.startswith("docs/") else ""
    rewritten = _rewrite_doc_link(doc_rel, sep, fragment, ctx)
    return rewritten if rewritten is not None else target


def _replace_match(match: re.Match[str], ctx: _LinkContext) -> str:
    if match.group("code") is not None:
        return match.group("code")
    label = match.group("label")
    target = match.group("target")
    title = match.group("title")
    new_target = _rewrite_link_target(target, ctx)
    title_suffix = f" {title}" if title else ""
    return f"{label}({new_target}{title_suffix})"


def _rewrite_line_outside_code(line: str, ctx: _LinkContext) -> str:
    return _LINK_OR_CODE_RE.sub(lambda m: _replace_match(m, ctx), line)


def _update_fence_state(line: str, state: tuple[str, int] | None) -> tuple[bool, tuple[str, int] | None]:
    if state is None:
        open_match = _FENCE_OPEN_RE.match(line)
        if open_match:
            marker = open_match.group(1)
            return True, (marker[0], len(marker))
        return False, None

    close_match = _FENCE_CLOSE_RE.match(line)
    if close_match:
        marker = close_match.group(1)
        if marker[0] == state[0] and len(marker) >= state[1]:
            return True, None
    return True, state


def on_config(config: Any) -> Any:
    """Disable remote privacy plugin when a local air-gapped Mermaid bundle is provided."""
    if _local_mermaid_source() is not None:
        privacy = config.plugins.get("material/privacy") or config.plugins.get("privacy")
        if privacy is not None and hasattr(privacy, "config"):
            privacy.config.enabled = False
    return config


@event_priority(100)
def on_files(files: Any, config: Any) -> Any:
    """Exclude the duplicate home source and private coordination pages."""
    del config
    to_remove = [
        f
        for f in files
        if str(f.src_uri).replace("\\", "/") == "README.zh-CN.md"
        or str(f.src_uri).replace("\\", "/").startswith(("coordination/", "zh-CN/coordination/"))
    ]
    for item in to_remove:
        files.remove(item)
    return files


def on_page_read_source(page: Any, config: Any) -> str | None:
    """Serve docs/README.zh-CN.md as the source for the zh-CN home page."""
    if not _is_zh_home_page(page):
        return None
    zh_home = Path(config.docs_dir) / "README.zh-CN.md"
    if zh_home.is_file():
        return zh_home.read_text(encoding="utf-8")
    return None


def on_page_markdown(markdown: str, page: Any, config: Any, files: Any) -> str:
    """Rewrite repo-escaping and cross-locale links while keeping fenced code intact."""
    del files
    docs_dir = Path(config.docs_dir).resolve()
    ctx = _LinkContext(
        source_docs_rel=_source_docs_rel(page),
        from_dest_uri=str(getattr(page.file, "dest_uri", "") or page.file.dest_path).replace("\\", "/"),
        locale=_page_locale(page),
        is_zh_home=_is_zh_home_page(page),
        use_directory_urls=bool(config.use_directory_urls),
        repo_root=docs_dir.parent.resolve(),
    )

    output_lines: list[str] = []
    fence_state: tuple[str, int] | None = None
    for line in markdown.splitlines(keepends=True):
        in_fence, fence_state = _update_fence_state(line, fence_state)
        if in_fence:
            output_lines.append(line)
        else:
            output_lines.append(_rewrite_line_outside_code(line, ctx))
    return "".join(output_lines)


def on_post_page(output: str, page: Any, config: Any) -> str:
    """Preload same-origin Mermaid JS before Material's bundle on pages containing Mermaid blocks."""
    del config
    if '<pre class="mermaid">' not in output:
        return output
    mermaid_rel = _MERMAID_LOCAL_REL if _local_mermaid_source() is not None else _MERMAID_PRIVACY_REL
    dest_uri = str(getattr(page.file, "dest_uri", "") or page.file.dest_path).replace("\\", "/")
    rel_src = posixpath.relpath(mermaid_rel, posixpath.dirname(dest_uri) or ".")
    preload_tag = f'<script src="{rel_src}"></script>\n    '
    if f'src="{rel_src}"' in output:
        return output
    return _BUNDLE_SCRIPT_RE.sub(lambda m: f"{preload_tag}{m.group(1)}", output, count=1)


def on_post_build(config: Any) -> None:
    """Copy an explicitly supplied air-gapped Mermaid bundle into the built site."""
    local_mermaid = _local_mermaid_source()
    if local_mermaid is None:
        return
    data = _read_regular_js_bytes(local_mermaid)
    dest = Path(config.site_dir) / _MERMAID_LOCAL_REL
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
