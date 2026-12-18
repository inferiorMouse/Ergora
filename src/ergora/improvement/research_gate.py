"""Outbound research policy and local project identifiers. No DNS or network I/O."""

import ipaddress
import os
import re
import subprocess
import unicodedata
from collections import Counter
from math import log2
from pathlib import Path
from urllib.parse import unquote, urlencode, urlsplit

from ergora.identity import canonical_sha256
from ergora.storage import urls
from ergora.storage.git import offline_git_command

_LIMITS = {"max_queries": 3, "max_query_chars": 160, "max_urls": 5, "max_bytes": 1_000_000, "timeout": 30}
_PATH = re.compile(r"/(?:home|Users|mnt|opt|srv|var|etc|tmp|root)/|~/|[a-z]:\\|file://", re.I)
_SECRET = re.compile(
    r"\bbearer[\s+]|\beyJ[\w-]+\.|ssh-(?:rsa|ed25519|dss)|-----BEGIN [\w ]+-----|BEGIN [\w ]*PRIVATE KEY"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]+|gh[pousr]_|github_pat_|glpat-|\bsk[-_]|AIza[\w-]+"
    r"|(?:api[ _-]?key|access[ _-]?token|password|secret|authorization)(?:\s*[:=]|\s+\S+)"
    r"|[\w.+-]+@[\w.-]+", re.I,
)
_TOKEN = re.compile(r"[A-Za-z0-9+/_-]{24,}={0,2}")
_COMMIT_PATH = re.compile(r"/(?:commits?|git/trees|contents|raw|blob|tree|revisions?)/[0-9a-f]{40}(?:[0-9a-f]{24})?(?=/|$)", re.I)
_DUMP = re.compile(
    r"```|[{};]|traceback \(|\b(?:def|class|function)\s+\w+\s*[(.:]|^\s*(?:import |from \S+ import |return |\$ )"
    r"|\b(?:debug|info|warn(?:ing)?|error|fatal)\s*[:\]]|\b\d{4}-\d\d-\d\d[T ]\d\d:|\b(?:print|console\.log|printf|raise)\s*\(",
    re.I,
)
_LOCAL_NAMES = "|".join(suffix.removeprefix(".") for suffix in urls.LOCAL_HOST_SUFFIXES)
_HOST = re.compile(rf"(?<![\w.-])(?:localhost|(?:[\w-]+\.)+(?:{_LOCAL_NAMES}))\b", re.I)
_ADDRESS = re.compile(
    r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}\b|(?<!\w)(?:[a-f\d]{1,4}:[a-f\d.:]*:[a-f\d.:]*|::[a-f\d.:]*)(?!\w)", re.I,
)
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


def _opaque_token(value):
    # A slash-delimited technical path is not one high-entropy credential.
    if "/" in value and "+" not in value:
        return any(_opaque_token(part) for part in value.split("/") if len(part) >= 24)
    return bool(re.search(r"[0-9+]", value)) and _token_entropy(value) >= 3


def _check_text(text, terms, *, keywords=False, curated=False):
    text = unicodedata.normalize("NFKC", text)
    if any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") for c in text):
        raise ValueError(_INVALID)
    if _denied_text(text, terms) or _SECRET.search(text) or _PATH.search(text):
        raise ValueError(_INVALID)
    token_text = _COMMIT_PATH.sub("/", text) if curated else text
    if any(_opaque_token(m.group()) for m in _TOKEN.finditer(token_text)):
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
    if not isinstance(url, str) or len(url) > 4096:
        raise ValueError("Invalid HTTP(S) URL or control characters")
    parsed = urls.parse_http_url(url, allow_trailing_dot=True, allow_query=True)
    if not allow_private:
        urls.require_public_host(parsed.hostname)
    return parsed


def validate_route(parsed, policy):
    host = parsed.hostname.rstrip(".")
    allowed = {name.rstrip(".").lower() for name in policy.get("allowed_hosts", [])}
    if allowed and host not in allowed:
        raise ValueError("Source host outside allowed_hosts")
    transport = urls.parse_proxy_policy(policy)
    route = urls.HttpRoute(parsed, transport)
    if route.proxy and policy.get("public_only"):
        raise ValueError("Public-only research requires direct DNS-pinned targets")
    if route.proxy and not allowed and policy.get("trust_proxy_egress") is not True:
        raise ValueError("Proxy DNS requires allowed_hosts or trust_proxy_egress")
    return route


def validate_observation(url, policy):
    """Keep rejected inputs out of the manual observation ledger, even before DNS admission."""
    if not isinstance(url, str) or not url.lower().startswith(("http://", "https://")):
        raise ValueError("Expected an HTTP(S) observation")
    return validate_target(url, {**policy, "allow_private": True})


def check_observation_host(parsed, policy):
    """Manual observations defer public host checks until the run is recorded."""
    if not policy.get("allow_private"):
        urls.require_public_host(parsed.hostname)
        _check_text(parsed.hostname, _denied(policy))


def validate_target(url, policy, *, endpoint=False):
    if policy.get("public_only") and policy.get("allow_private"):
        raise ValueError("Public-only research cannot admit private addresses")
    parsed = source_url(url, allow_private=policy.get("allow_private", False))
    route = validate_route(parsed, policy)
    denied = _denied(policy)
    host_terms = _denied({**policy, "project_terms": []}) if endpoint or parsed.is_loopback else denied
    if policy.get("allow_private"):
        if _SECRET.search(parsed.hostname) or _denied_text(parsed.hostname, host_terms):
            raise ValueError(_INVALID)
    else:
        _check_text(parsed.hostname, host_terms)
    path = _decoded(parsed.path)
    curated = parsed.hostname in {"github.com", "api.github.com", "gitlab.com"} or parsed.hostname in policy.get("allowed_hosts", [])
    _check_text(path, denied, curated=curated)
    query = _decoded(parsed.query.replace("+", " "))
    _check_text(query, denied)
    for field in query.split("&"):
        _check_text(field.partition("=")[2], denied, keywords=True)
    return route


def admit_research_request(request, *, policy=None, wall_seconds=None):
    """Admit every first hop together, keeping transport details outside the ledger."""
    policy = {} if policy is None else policy
    if not isinstance(request, dict) or not isinstance(policy, dict) or set(request) - {*_LIMITS, "queries", "urls"}:
        raise ValueError("Invalid research request")
    if type(policy.get("allow_private", False)) is not bool:
        raise ValueError("Expected a boolean allow_private policy")
    limits = _limits(request, policy)
    if wall_seconds is not None:
        if type(wall_seconds) is not int or wall_seconds <= 0:
            raise ValueError("Research needs remaining wall time")
        limits["timeout"] = min(limits["timeout"], wall_seconds)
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
    search = policy.get("tool") == "search-endpoint"
    urls_to_fetch = [policy["endpoint"] + "?" + urlencode({"q": query}) for query in queries] if search else targets
    routes = {url: validate_target(url, policy, endpoint=search) for url in urls_to_fetch}
    receipt = policy_receipt(policy, egress_via_proxy=any(r.proxy for r in routes.values()), limits=limits)
    return {**limits, "queries": queries, "urls": targets, **receipt}, routes


def _fold(text):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text).casefold())


def _repo_terms(repo):
    yield repo.name
    for directory in (repo, repo / "src"):
        if directory.is_dir() and not directory.is_symlink():
            for entry in directory.iterdir():
                if not entry.name.startswith(".") and (entry.is_dir() or entry.suffix == ".py"):
                    yield entry.name if entry.is_dir() else entry.stem
    command, env = offline_git_command(repo, "config", "--local", "--get-regexp", r"^remote\..*\.url$")
    result = subprocess.run(command, env=env, capture_output=True, timeout=5, check=False)
    if result.returncode not in (0, 1):
        raise ValueError("Cannot inspect research repository identifiers")
    for line in result.stdout.decode(errors="replace").splitlines():
        remote = line.partition(" ")[2].rstrip("/").removesuffix(".git")
        yield remote.rsplit("/", 1)[-1].rsplit(":", 1)[-1]



def project_terms(project):
    terms = {project["id"]}
    if project.get("repo"):
        terms.update(_repo_terms(Path(project["repo"])))
    for binding in project.get("bindings", {}).values():
        terms.update(binding.get("no_proxy", []))
        for key in ("endpoint", "api_url", "base_url"):
            if binding.get(key):
                terms.add(urlsplit(binding[key]).hostname or "")
    for key in ("no_proxy", "NO_PROXY"):
        terms.update(host.strip().split(":")[0] for host in os.getenv(key, "").split(","))
    return [term for term in terms if _fold(term)]


def _denied(policy):
    terms = policy.get("deny_terms", [])
    if not isinstance(terms, list) or any(not isinstance(t, str) or not t.strip() for t in terms):
        raise ValueError("Invalid research deny_terms")
    explicit = sorted({_fold(t) for t in terms})
    if "" in explicit:
        raise ValueError("Invalid research deny_terms")
    terms = list(policy.get("project_terms", []))
    terms.extend(policy[k] for k in ("project_id", "repo_name") if policy.get(k))
    if policy.get("repo"):
        terms.append(Path(policy["repo"]).name)
    return explicit, sorted({_fold(t) for t in terms if _fold(t)})


def _denied_text(text, terms):
    explicit, identifiers = terms
    folded = _fold(text)
    if any(term in folded for term in explicit):
        return True
    # Match whole local identifiers across punctuation. A checkout named "repo"
    # must not block the public API segment "repos".
    words = re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold())
    offsets = {0}
    position = 0
    for word in words:
        position += len(word)
        offsets.add(position)
    return any(term in folded and any(start + len(term) in offsets and folded.startswith(term, start)
                                      for start in offsets) for term in identifiers)


def policy_receipt(binding, *, egress_via_proxy: bool, limits: dict | None = None):
    """Hash effective defaults without publishing transport or local identifiers."""
    explicit, identifiers = _denied(binding)
    normalized = {
        "tool": binding.get("tool"), "endpoint": binding.get("endpoint"), "limits": limits,
        "proxy_mode": str(binding.get("proxy_mode") or "direct"),
        "proxy_url": binding.get("proxy_url"),
        "no_proxy": list(binding.get("no_proxy") or []),
        "allowed_hosts": list(binding.get("allowed_hosts") or []),
        "trust_proxy_egress": bool(binding.get("trust_proxy_egress", False)),
        "allow_private": bool(binding.get("allow_private", False)),
        "public_only": bool(binding.get("public_only", False)),
        "deny_terms": explicit,
        "project_terms": identifiers,
        "egress_via_proxy": bool(egress_via_proxy),
    }
    return {"policy_digest": canonical_sha256(normalized), "egress_via_proxy": normalized["egress_via_proxy"]}
