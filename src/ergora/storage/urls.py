"""Lexical validation of absolute HTTP(S) URLs."""

import ipaddress
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import SplitResult, urlsplit
from urllib.request import ProxyHandler

_CONTROL_OR_SPACE = re.compile(r"[\s\x00-\x1f\x7f-\x9f]")
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


@dataclass(frozen=True)
class ParsedHttpUrl:
    scheme: str
    hostname: str
    port: int | None
    path: str

    @property
    def is_loopback(self) -> bool:
        return self.hostname in _LOOPBACK_HOSTS


def _valid_dns_or_ipv4(hostname: str, *, allow_trailing_dot: bool) -> bool:
    try:
        ipaddress.IPv4Address(hostname)
    except ValueError:
        name = hostname.removesuffix(".") if allow_trailing_dot else hostname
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


def parse_http_url(url: str, *, allow_trailing_dot: bool = False) -> ParsedHttpUrl:
    """Validate URL syntax without rewriting its spelling or applying caller transport policy."""
    if not isinstance(url, str) or not url:
        raise ValueError("Expected a non-empty URL string without whitespace or control characters")
    if _CONTROL_OR_SPACE.search(url):
        raise ValueError("HTTP(S) URL contains forbidden whitespace or control characters")
    if "?" in url or "#" in url:
        raise ValueError("HTTP(S) URL must be without a query or fragment")
    try:
        parts = urlsplit(url)
    except ValueError:
        raise ValueError("HTTP(S) URL has an invalid authority") from None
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
    return ParsedHttpUrl(parts.scheme, hostname, _parse_port(parts), parts.path)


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
        public = ("." in name and not name.endswith((".localhost", ".local", ".internal", ".lan", ".home", ".corp"))
                  and not re.fullmatch(r"(?:0x[\da-f]+|\d+)(?:\.(?:0x[\da-f]+|\d+))*", name))
    else:
        public = is_public_unicast_ip(address)
    if not public:
        raise ValueError("Private source addresses require explicit allow_private")


def redact_proxy_url(url: str) -> str:
    """Return only a validated origin. Never echo malformed operator input."""
    try:
        if not isinstance(url, str) or _CONTROL_OR_SPACE.search(url) or any(ch in url for ch in "#?\\"):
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

    def __post_init__(self):
        if self.proxy_mode not in ("direct", "env", "explicit"):
            raise ValueError("Invalid proxy_mode")
        if self.proxy_mode == "explicit":
            if not self.proxy_url:
                raise ValueError("Explicit mode requires proxy_url")
            redact_proxy_url(self.proxy_url)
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
    return ProxyPolicy(binding_or_raw.get("proxy_mode", "direct"), binding_or_raw.get("proxy_url"))


def build_proxy_handler(policy: ProxyPolicy) -> ProxyHandler:
    if policy.proxy_mode == "env":
        return ProxyHandler()
    if policy.proxy_mode == "explicit" and policy.proxy_url:
        return ProxyHandler({"http": policy.proxy_url, "https": policy.proxy_url})
    return ProxyHandler({})
