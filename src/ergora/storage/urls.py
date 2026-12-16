"""Shared HTTP(S) URL validation, proxy selection and one-hop transport."""

import http.client
import ipaddress
import re
import socket
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.error import HTTPError
from urllib.parse import SplitResult, urlsplit
from urllib.request import (
    HTTPHandler,
    HTTPRedirectHandler,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
    getproxies_environment,
)

CONTROL_OR_SPACE_RE = re.compile(r"[\s\x00-\x1f\x7f-\x9f]")
LOCAL_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home", ".corp")
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def is_loopback(host: str) -> bool:
    name = host.rstrip(".").lower()
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        return name == "localhost"
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address.is_loopback


@dataclass(frozen=True)
class ParsedHttpUrl:
    scheme: str
    hostname: str
    port: int | None
    path: str
    query: str = ""

    @property
    def is_loopback(self) -> bool:
        return is_loopback(self.hostname)


def _valid_dns_or_ipv4(hostname: str, *, allow_trailing_dot: bool) -> bool:
    try:
        ipaddress.IPv4Address(hostname)
    except ValueError:
        name = hostname.removesuffix(".") if allow_trailing_dot or hostname == "localhost." else hostname
        labels = name.split(".")
        return len(name) <= 253 and not labels[-1].isdigit() and all(_DNS_LABEL.fullmatch(label) for label in labels)
    return True


def _validate_ipv6(hostname: str, authority: str) -> None:
    tail = authority.partition("]")[2]
    if "%" in hostname or (tail and not tail.startswith(":")):
        raise ValueError("HTTP(S) URL has an invalid hostname")
    try:
        ipaddress.IPv6Address(hostname)
    except ValueError:
        raise ValueError("HTTP(S) URL has an invalid hostname") from None


def _parse_port(parts: SplitResult) -> int | None:
    try:
        port = parts.port
    except ValueError:
        raise ValueError("Invalid port in HTTP(S) URL") from None
    if port == 0 or parts.netloc.endswith(":"):
        raise ValueError("Invalid port in HTTP(S) URL")
    return port


def _split_http_url(url: str, allow_query: bool) -> SplitResult:
    if not isinstance(url, str) or not url:
        raise ValueError("Expected a non-empty URL string without whitespace or control characters")
    if CONTROL_OR_SPACE_RE.search(url):
        raise ValueError("HTTP(S) URL contains forbidden whitespace or control characters")
    if "\\" in url:
        raise ValueError("HTTP(S) URL contains a backslash")
    if ("?" in url and not allow_query) or "#" in url:
        raise ValueError("HTTP(S) URL must be without a query or fragment")
    try:
        return urlsplit(url)
    except ValueError:
        raise ValueError("HTTP(S) URL has an invalid authority") from None


def parse_http_url(url: str, *, allow_trailing_dot: bool = False, allow_query: bool = False) -> ParsedHttpUrl:
    """Validate URL syntax without rewriting its spelling or applying caller transport policy."""
    parts = _split_http_url(url, allow_query)
    if parts.scheme not in ("http", "https"):
        raise ValueError("Expected an absolute HTTP(S) URL")
    if parts.username is not None or parts.password is not None:
        raise ValueError("HTTP(S) URL must be without embedded credentials")
    hostname = parts.hostname
    if not hostname or not parts.netloc.isascii():
        raise ValueError("HTTP(S) URL has an invalid hostname")
    if parts.netloc.startswith("["):
        _validate_ipv6(hostname, parts.netloc)
    elif not _valid_dns_or_ipv4(hostname, allow_trailing_dot=allow_trailing_dot):
        raise ValueError("HTTP(S) URL has an invalid hostname")
    return ParsedHttpUrl(parts.scheme, hostname, _parse_port(parts), parts.path, parts.query)


_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL_USE = ipaddress.IPv6Network("64:ff9b:1::/48")


def _is_public_unicast_base(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return ip.is_global and not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _is_public_unicast_ipv6(ip: ipaddress.IPv6Address) -> bool:
    if ip.scope_id is not None or ip.is_site_local or ip in _NAT64_LOCAL_USE:
        return False
    if ip.ipv4_mapped is not None:
        return is_public_unicast_ip(ip.ipv4_mapped)
    if ip in _NAT64_WELL_KNOWN:
        return is_public_unicast_ip(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    if (ip.sixtofour is not None and not is_public_unicast_ip(ip.sixtofour)) or (
        ip.teredo is not None and not all(is_public_unicast_ip(addr) for addr in ip.teredo)
    ):
        return False
    return _is_public_unicast_base(ip)


def is_public_unicast_ip(address: str | ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True only when *address* is a globally routable public unicast IP."""
    if isinstance(address, str):
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
    elif isinstance(address, ipaddress.IPv4Address | ipaddress.IPv6Address):
        ip = address
    else:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        return _is_public_unicast_ipv6(ip)
    return _is_public_unicast_base(ip)


def require_public_host(host: str) -> None:
    """Reject non-public literals and local names even when DNS belongs to a proxy."""
    name = host.removesuffix(".").lower()
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        public = ("." in name and not name.endswith(LOCAL_HOST_SUFFIXES)
                  and not re.fullmatch(r"(?:0x[\da-f]+|\d+)(?:\.(?:0x[\da-f]+|\d+))*", name))
    else:
        public = is_public_unicast_ip(address)
    if not public:
        raise ValueError("Private source addresses require explicit allow_private")


def redact_proxy_url(url: str) -> str:
    """Return only a validated origin. Never echo malformed operator input."""
    try:
        if not isinstance(url, str) or CONTROL_OR_SPACE_RE.search(url) or any(ch in url for ch in "#?\\"):
            raise ValueError
        if any(unicodedata.category(ch) in ("Cf", "Cs") for ch in url):
            raise ValueError
        parts = urlsplit(url)
        if parts.path not in ("", "/") or parts.netloc.count("@") > 1:
            raise ValueError
        origin = f"{parts.scheme}://{parts.netloc.rsplit('@', 1)[-1]}"
        parse_http_url(origin)
    except ValueError:
        raise ValueError("Invalid HTTP(S) proxy_url") from None
    return origin


@dataclass(frozen=True)
class ProxyPolicy:
    proxy_mode: str = "direct"
    proxy_url: str | None = field(default=None, repr=False)
    no_proxy: tuple[str, ...] = ()

    def __post_init__(self):
        if self.proxy_mode not in ("direct", "env", "explicit"):
            raise ValueError("Invalid proxy_mode")
        if self.proxy_mode == "explicit":
            if not self.proxy_url:
                raise ValueError("Explicit mode requires proxy_url")
            _proxy_origin(self.proxy_url)
        elif self.proxy_url is not None:
            raise ValueError("proxy_url requires explicit mode")

    @property
    def via_proxy(self) -> bool:
        return self.proxy_mode != "direct"


def parse_proxy_policy(binding_or_raw: Mapping | ProxyPolicy | None = None) -> ProxyPolicy:
    if isinstance(binding_or_raw, ProxyPolicy):
        return binding_or_raw
    if binding_or_raw is None:
        return ProxyPolicy()
    if not isinstance(binding_or_raw, Mapping):
        raise ValueError("Expected proxy policy object")
    bypass = binding_or_raw.get("no_proxy", [])
    if not isinstance(bypass, list) or any(not isinstance(v, str) or not v.strip() or "," in v for v in bypass):
        raise ValueError("Invalid no_proxy list")
    return ProxyPolicy(binding_or_raw.get("proxy_mode", "direct"), binding_or_raw.get("proxy_url"), tuple(bypass))


def _proxy_origin(value: str) -> str:
    origin = redact_proxy_url(value)
    if "@" in value or not origin.startswith("http://"):
        raise ValueError("Expected an HTTP proxy_url without embedded credentials")
    return origin


def proxy_for(target: ParsedHttpUrl, policy: ProxyPolicy) -> str | None:
    """Resolve the route once. Only a declared bypass may override proxy mode."""
    if not policy.via_proxy or target.is_loopback:
        return None
    env = getproxies_environment() if policy.proxy_mode == "env" else {}
    host = target.hostname.rstrip(".")
    exclusions = ",".join((*policy.no_proxy, env.get("no", "")))
    for raw in exclusions.split(","):
        suffix = raw.strip().lower().strip(".")
        if suffix and (suffix in {"*", host, f"{host}:{target.port}"} or host.endswith("." + suffix)):
            return None
    value = policy.proxy_url or env.get(target.scheme) or env.get("all")
    if not value:
        raise ValueError("No proxy configured for requested protocol")
    return _proxy_origin(value)


class _NoRedirect(HTTPRedirectHandler):
    def http_error_302(self, req, fp, code, msg, headers):
        # Leave Location unparsed and the response body unread for the caller.
        raise HTTPError(req.full_url, code, msg, headers, fp)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _connect_pinned(addresses: list[tuple], timeout, source_address=None) -> socket.socket:
    last_error = None
    for family, socktype, proto, _, sockaddr in addresses:
        sock = None
        try:
            sock = socket.socket(family, socktype, proto)
            if timeout is not getattr(socket, "_GLOBAL_DEFAULT_TIMEOUT", None):
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            return sock
        except OSError as error:
            last_error = error
            if sock is not None:
                sock.close()
    if last_error is not None:
        raise last_error
    raise OSError("No validated address available for source connection")


def pinned_opener(addresses: list[tuple]):
    """Override only the TCP dial. Retain stdlib TLS verification and target SNI."""
    def pinned(connection_type):
        def create(host, **options):
            connection = connection_type(host, **options)
            connection._create_connection = lambda _, timeout, source: _connect_pinned(addresses, timeout, source)
            return connection
        return create

    class PinnedHTTPHandler(HTTPHandler):
        def http_open(self, req):
            return self.do_open(pinned(http.client.HTTPConnection), req)

    class PinnedHTTPSHandler(HTTPSHandler):
        def https_open(self, req):
            return self.do_open(pinned(http.client.HTTPSConnection), req, context=getattr(self, "_context", None))

    return build_opener(ProxyHandler({}), _NoRedirect(), PinnedHTTPHandler(), PinnedHTTPSHandler())


def public_http_addresses(url: str, *, label: str) -> list[tuple]:
    """Resolve the entire next-hop address set once, rejecting mixed DNS answers."""
    target = parse_http_url(url)
    require_public_host(target.hostname)
    port = target.port or (443 if target.scheme == "https" else 80)
    try:
        addresses = socket.getaddrinfo(target.hostname, port, type=socket.SOCK_STREAM)
    except OSError:
        raise ValueError(f"Cannot resolve public {label}") from None
    if not addresses or not all(isinstance(row[4][0], str) and is_public_unicast_ip(row[4][0]) for row in addresses):
        raise ValueError(f"Expected a public {label}")
    return addresses


@dataclass(frozen=True)
class HttpRoute:
    target: ParsedHttpUrl
    policy: ProxyPolicy
    proxy: str | None = field(init=False, repr=False)

    def __post_init__(self):
        object.__setattr__(self, "proxy", proxy_for(self.target, self.policy))


def open_http(request: Request, *, timeout: float, policy: ProxyPolicy | HttpRoute, resolve=None, public_proxy=False):
    """Make one request without ambient proxy discovery or automatic redirects."""
    target = parse_http_url(request.full_url, allow_trailing_dot=True, allow_query=True)
    if isinstance(policy, HttpRoute):
        if policy.target != target:
            raise ValueError("HTTP route does not match request target")
        proxy = policy.proxy
    else:
        proxy = proxy_for(target, policy)
    if proxy:
        if target.scheme == "http" and any(request.has_header(k) for k in ("Authorization", "Private-token")):
            raise ValueError("Cannot proxy authenticated plaintext HTTP")
        # For HTTPS, set_proxy sets the tunnel target. HTTPSConnection.connect
        # dials the proxy, runs CONNECT via _tunnel(), then verifies target TLS.
        request.add_unredirected_header("Host", request.host)
        parts = urlsplit(proxy)
        request.set_proxy(parts.netloc + ("" if parts.port else ":80"), "http")
        if public_proxy:
            return pinned_opener(public_http_addresses(proxy, label="research proxy")).open(request, timeout=timeout)
    elif resolve:
        return pinned_opener(resolve()).open(request, timeout=timeout)
    return build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=timeout)


def direct_https(target: ParsedHttpUrl, timeout: float) -> http.client.HTTPSConnection:
    if target.scheme != "https":
        raise ValueError("Expected HTTPS")
    return http.client.HTTPSConnection(target.hostname, target.port, timeout=timeout)
