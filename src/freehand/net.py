"""Standard-library HTTP helpers that bypass proxies for loopback URLs and CIDR NO_PROXY rules."""
from __future__ import annotations

import ipaddress
import urllib.parse
import urllib.request
from typing import Any

from freehand.runtime.auth import CIDRProxyHandler, proxy_bypass_cidr

_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def is_loopback_url(url: str) -> bool:
    """Return True when *url* targets localhost, *.localhost, or a loopback IP (127.0.0.0/8, ::1)."""
    raw = str(url or "").strip()
    if not raw:
        return False
    host = (urllib.parse.urlsplit(raw).hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def should_bypass_proxy(url: str) -> bool:
    """Return True when *url* should bypass proxies via loopback or CIDR-aware NO_PROXY."""
    raw = str(url or "").strip()
    if not raw:
        return False
    parsed = urllib.parse.urlsplit(raw)
    host = parsed.hostname or ""
    if not host:
        return False
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port is None:
        scheme = parsed.scheme.lower()
        port = 443 if scheme in ("https", "wss") else (80 if scheme in ("http", "ws") else None)
    return proxy_bypass_cidr(host, port)


def build_opener_for_url(url: str, *handlers: Any) -> urllib.request.OpenerDirector:
    """Build a urllib opener that bypasses proxies for loopback and CIDR NO_PROXY targets."""
    if should_bypass_proxy(url):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}), *handlers)
    has_proxy = any(
        isinstance(h, urllib.request.ProxyHandler)
        or (isinstance(h, type) and issubclass(h, urllib.request.ProxyHandler))
        for h in handlers
    )
    if has_proxy:
        return urllib.request.build_opener(*handlers)
    return urllib.request.build_opener(CIDRProxyHandler(), *handlers)


def urlopen(req_or_url: urllib.request.Request | str, *, timeout: float | None = None) -> Any:
    """Open *req_or_url*, bypassing proxies for loopback and CIDR NO_PROXY targets."""
    url = req_or_url.full_url if isinstance(req_or_url, urllib.request.Request) else str(req_or_url)
    opener = _LOOPBACK_OPENER if should_bypass_proxy(url) else urllib.request.build_opener(CIDRProxyHandler())
    if timeout is None:
        return opener.open(req_or_url)
    return opener.open(req_or_url, timeout=timeout)


__all__ = ["build_opener_for_url", "is_loopback_url", "should_bypass_proxy", "urlopen"]
