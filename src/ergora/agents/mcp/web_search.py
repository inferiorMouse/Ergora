"""Public snippet search. Only the host worker sees provider credentials."""

import json
import os
import re
import signal
import sys
from typing import Literal
from urllib.parse import urlencode
from urllib.request import Request
from xml.etree import ElementTree

from ergora.agents.mcp.paging import _serialized_response_bytes
from ergora.storage import urls

SETTINGS = ("SERPER_API_KEY", "GOOGLE_CSE_API_KEY", "GOOGLE_CSE_CX", "TAVILY_API_KEY", "SEARXNG_URL")
Source = Literal["github", "issues", "pypi", "arxiv", "wikipedia", "duckduckgo"]
_MAX_BODY = 512 * 1024
_MAX_OUTPUT = 12 * 1024


def _read(endpoint: str, params: dict, *, headers=None, post=False) -> bytes:
    addresses = urls.public_http_addresses(endpoint, label="search endpoint")
    request = Request(endpoint if post else endpoint + "?" + urlencode(params),
                      data=json.dumps(params).encode() if post else None,
                      headers={"User-Agent": "Ergora/1.0", **(headers or {})})
    if post:
        request.add_header("Content-Type", "application/json")
    with urls.pinned_opener(addresses).open(request, timeout=7) as response:
        data = response.read(_MAX_BODY + 1)
        if len(data) > _MAX_BODY:
            raise ValueError("Search response too large")
        return data


def _rows(query: str, source: Source, env: dict):
    if key := env.get("SERPER_API_KEY"):
        data = _read("https://google.serper.dev/search", {"q": query, "num": 5}, headers={"X-API-KEY": key}, post=True)
        return "serper", json.loads(data).get("organic", [])
    if env.get("GOOGLE_CSE_API_KEY") and env.get("GOOGLE_CSE_CX"):
        data = _read("https://customsearch.googleapis.com/customsearch/v1",
                     {"q": query, "num": 5, "key": env["GOOGLE_CSE_API_KEY"], "cx": env["GOOGLE_CSE_CX"]})
        return "google_cse", json.loads(data).get("items", [])
    if key := env.get("TAVILY_API_KEY"):
        data = _read("https://api.tavily.com/search", {"query": query, "max_results": 5},
                     headers={"Authorization": "Bearer " + key}, post=True)
        return "tavily", json.loads(data).get("results", [])
    if base := env.get("SEARXNG_URL"):
        endpoint = base.rstrip("/").removesuffix("/search") + "/search"
        return "searxng", json.loads(_read(endpoint, {"q": query, "format": "json"})).get("results", [])
    if source in ("github", "issues"):
        kind = "repositories" if source == "github" else "issues"
        data = _read("https://api.github.com/search/" + kind, {"q": query, "per_page": 5})
        return source, json.loads(data).get("items", [])
    if source == "pypi" and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", query):
        info = json.loads(_read(f"https://pypi.org/pypi/{query}/json", {}))["info"]
        return source, [{"title": info["name"], "url": info["package_url"], "snippet": info["summary"]}]
    if source == "wikipedia":
        data = _read("https://en.wikipedia.org/w/api.php", {"action": "opensearch", "search": query, "limit": 5})
        _, titles, snippets, links = json.loads(data)
        return source, [dict(title=t, snippet=s, url=u) for t, s, u in zip(titles, snippets, links, strict=True)]
    if source == "duckduckgo":
        data = json.loads(_read("https://api.duckduckgo.com/", {"q": query, "format": "json", "no_html": 1}))
        return source, [{"title": data.get("Heading", ""), "url": data.get("AbstractURL", ""),
                         "snippet": data.get("AbstractText", "")}]
    if source == "arxiv":
        data = _read("https://export.arxiv.org/api/query", {"search_query": "all:" + query, "max_results": 5})
        text = data.decode("utf-8")
        if "<!DOCTYPE" in text:
            raise ValueError("Unexpected document type")
        return source, [{"title": e.findtext("{*}title"), "url": e.findtext("{*}id"), "snippet": e.findtext("{*}summary")}
                        for e in ElementTree.fromstring(text).findall("{*}entry")]
    raise ValueError("Unknown source or invalid package name")


def search(query: str, source: Source, *, limit: int, env: dict) -> dict:
    if not query.strip() or len(query.encode()) > 512:
        raise ValueError("Expected a public query of 1–512 bytes")
    provider, rows = _rows(query.strip(), source, env)
    results = []
    response = {"provider": provider, "source_trust": "untrusted_external_evidence",
                "execution_authorized": False, "results": results}
    if not isinstance(rows, list):
        return response
    for row in rows[:5]:
        if not isinstance(row, dict):
            continue
        url = row.get("link") or row.get("html_url") or row.get("url")
        if not isinstance(url, str) or len(url) > 1024:
            continue
        try:
            target = urls.parse_http_url(url, allow_query=True)
            urls.require_public_host(target.hostname)
        except ValueError:
            continue
        title = row.get("title") or row.get("full_name") or ""
        snippet = row.get("snippet") or row.get("content") or row.get("description") or row.get("body") or ""
        if not isinstance(title, str) or not isinstance(snippet, str):
            continue
        if any(secret and secret in field for secret in env.values() for field in (url, title, snippet)):
            continue
        results.append({"title": title[:180], "url": url, "snippet": snippet[:600]})
        if _serialized_response_bytes(response) > min(limit, _MAX_OUTPUT):
            results.pop()
    return response


if __name__ == "__main__":
    from ergora.runtime.process.subreaper_child import set_parent_death_signal

    try:
        set_parent_death_signal(signal.SIGKILL)
        if os.getppid() != int(sys.argv[1]):
            raise SystemExit(1)
        settings = {key: os.environ[key] for key in SETTINGS if os.environ.get(key)}
        print(json.dumps(search(**json.load(sys.stdin), env=settings)))
    except Exception:
        # HTTP errors can include authenticated URLs or echoed request data.
        raise SystemExit(1) from None
