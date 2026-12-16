"""Deterministic outbound research policy. No resolution, model calls or transport here."""

import ipaddress
import re
import unicodedata
from collections import Counter
from math import log2
from urllib.parse import unquote, urlsplit

from ergora.identity import canonical_sha256
from ergora.storage import urls

_LIMITS = {"max_queries": 3, "max_query_chars": 160, "max_urls": 5, "max_bytes": 1_000_000, "timeout": 30}
_PATH = re.compile(r"/[a-z0-9_.-]+/[a-z0-9_.-]+|~/|[a-z]:\\|file://", re.I)
_SECRET = re.compile(
    r"\bbearer[\s+]|\beyJ[\w-]+\.[\w-]+\.[\w-]+|ssh-(?:rsa|ed25519|dss)|BEGIN [\w ]*PRIVATE KEY"
    r"|(?:AKIA|ASIA)[A-Z0-9]{16}|gh[pousr]_|github_pat_|glpat-|\bsk[-_]|AIza[\w-]+"
    r"|(?:api[ _-]?key|access[ _-]?token|password|secret|authorization)(?:\s*[:=]|\s+\S+)"
    r"|[\w.+-]+@[\w.-]+|[a-f0-9]{24,}", re.I,
)
_TOKEN = re.compile(r"[A-Za-z0-9+/_-]{24,}={0,2}")
_DUMP = re.compile(
    r"```|[{};]|traceback \(|\b(?:def|class|function)\s+\w+\s*[(.:]|^\s*(?:import |from \S+ import |return |\$ )"
    r"|\b(?:debug|info|warn(?:ing)?|error|fatal)\s*[:\]]|\b\d{4}-\d\d-\d\d[T ]\d\d:|\b(?:print|console\.log|printf|raise)\s*\(",
    re.I,
)
_HOST = re.compile(r"(?<![\w.-])(?:localhost|(?:[\w-]+\.)+(?:localhost|internal|local|lan|corp|home))\b", re.I)
_ADDRESS = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}\b|[a-f\d]*:[a-f\d.:]*:[a-f\d.:]*", re.I)
_INVALID = "Research request contains restricted or sensitive data"


def _limits(request, policy):
    result = {}
    for key, maximum in _LIMITS.items():
        cap = policy.get(key, maximum)
        value = request.get(key, cap)
        if type(cap) is not int or type(value) is not int or not 0 < value <= cap <= maximum:
            raise ValueError(f"Invalid research bound for {key}")
        result[key] = value
    return result


def _strings(request, key, count, length):
    values = request.get(key, [])
    if not isinstance(values, list) or len(values) > count:
        raise ValueError(f"Invalid research {key}")
    if any(not isinstance(value, str) or not value.strip() or len(value) > length for value in values):
        raise ValueError(f"Invalid research {key}")
    if len(set(values)) != len(values):
        raise ValueError(f"Duplicate research {key}")
    return list(values)


def _check_addresses(text):
    if _HOST.search(text):
        raise ValueError(_INVALID)
    for match in _ADDRESS.finditer(text):
        candidate = match.group().rstrip(".")
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if not urls.is_public_unicast_ip(address):
            raise ValueError(_INVALID)


def _token_entropy(token):
    probabilities = (count / len(token) for count in Counter(token).values())
    return -sum(p * log2(p) for p in probabilities)


def _check_text(text, terms, *, keywords=False):
    text = unicodedata.normalize("NFKC", text)
    if any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") for c in text):
        raise ValueError(_INVALID)
    folded = text.casefold()
    if any(term in folded for term in terms) or _SECRET.search(text) or _PATH.search(text):
        raise ValueError(_INVALID)
    if any(_token_entropy(m.group()) >= 3 for m in _TOKEN.finditer(text)):
        raise ValueError(_INVALID)
    if _DUMP.search(text) or (keywords and ("://" in text or re.search(r"\w+\s*=\s*[^=]", text))):
        raise ValueError("Research queries require compact technical keywords")
    _check_addresses(text)


def _decoded(text):
    # Inspect encoded inputs as well as literal spellings. Reject nested escaping.
    try:
        decoded = unquote(text, errors="strict")
    except UnicodeError:
        raise ValueError(_INVALID) from None
    if re.search(r"%[a-f0-9]{2}", decoded, re.I):
        raise ValueError(_INVALID)
    return decoded


def source_url(url, *, allow_private=False):
    """Validate the complete target lexically, including before proxy-side DNS."""
    if (not isinstance(url, str) or len(url) > 4096 or "#" in url or "\\" in url
            or re.search(r"[\s\x00-\x1f\x7f-\x9f]", url)):
        raise ValueError("Invalid HTTP(S) URL or control characters")
    parsed = urls.parse_http_url(url.partition("?")[0], allow_trailing_dot=True)
    if not allow_private:
        urls.require_public_host(parsed.hostname)
    return parsed


def validate_target(url, policy, *, endpoint=False):
    parsed = source_url(url, allow_private=policy.get("allow_private", False))
    denied = _denied(policy)
    if policy.get("allow_private"):
        if any(term in parsed.hostname for term in denied):
            raise ValueError(_INVALID)
    else:
        _check_text(parsed.hostname, denied)
    if not endpoint:
        _check_text(_decoded(parsed.path), denied)
    query = _decoded(urlsplit(url).query.replace("+", " "))
    _check_text(query, denied)
    for field in query.split("&"):
        _check_text(field.partition("=")[2], denied, keywords=True)


def validate_research_request(request, *, policy=None):
    """Return the exact accepted inputs and non-secret audit fields before any I/O."""
    if policy is None:
        policy = {}
    if not isinstance(request, dict) or not isinstance(policy, dict) or set(request) - {*_LIMITS, "queries", "urls"}:
        raise ValueError("Invalid research request")
    if type(policy.get("allow_private", False)) is not bool:
        raise ValueError("Expected a boolean allow_private policy")
    limits = _limits(request, policy)
    queries = _strings(request, "queries", limits["max_queries"], limits["max_query_chars"])
    targets = _strings(request, "urls", limits["max_urls"], 4096)
    if not queries and not targets:
        raise ValueError("Research requires queries or URLs")
    if policy.get("tool") == "search-endpoint" and targets:
        raise ValueError("Search endpoint accepts queries only")
    if policy.get("tool") == "urls" and queries:
        raise ValueError("Queries require a search-endpoint binding")
    denied = _denied(policy)
    for query in queries:
        _check_text(_decoded(query), denied, keywords=True)
    for url in targets:
        validate_target(url, policy)
    return {**limits, "queries": queries, "urls": targets, **policy_receipt(policy, limits)}


def _denied(policy):
    terms = policy.get("deny_terms", [])
    if not isinstance(terms, list) or any(not isinstance(t, str) or not t.strip() for t in terms):
        raise ValueError("Invalid research deny_terms")
    return sorted({unicodedata.normalize("NFKC", t).casefold() for t in terms})


def policy_receipt(policy, limits=None):
    denied = _denied(policy)
    proxy = urls.parse_proxy_policy(policy)
    digest = canonical_sha256({"limits": limits, "deny_terms": denied, "proxy_mode": proxy.proxy_mode,
                               "proxy": urls.redact_proxy_url(proxy.proxy_url) if proxy.proxy_url else None,
                               "allow_private": policy.get("allow_private", False),
                               "tool": policy.get("tool"), "endpoint": policy.get("endpoint")})
    return {"policy_digest": digest, "egress_via_proxy": proxy.via_proxy}
