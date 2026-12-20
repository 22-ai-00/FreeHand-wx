"""Standard-library HTTP helpers that always bypass proxies for loopback URLs."""
from __future__ import annotations

import ipaddress
import urllib.parse
import urllib.request
from typing import Any

_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def is_loopback_url(url: str) -> bool:
    """Return True when *url* targets localhost or a loopback IP (127.0.0.0/8, ::1)."""
    raw = str(url or "").strip()
    if not raw:
        return False
    host = (urllib.parse.urlsplit(raw).hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def build_opener_for_url(url: str, *handlers: Any) -> urllib.request.OpenerDirector:
    """Build a urllib opener that bypasses proxies when *url* is loopback."""
    if is_loopback_url(url):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}), *handlers)
    return urllib.request.build_opener(*handlers)


def urlopen(req_or_url: urllib.request.Request | str, *, timeout: float | None = None) -> Any:
    """Open *req_or_url*, bypassing proxy env vars for loopback targets while preserving remote proxies."""
    url = req_or_url.full_url if isinstance(req_or_url, urllib.request.Request) else str(req_or_url)
    if is_loopback_url(url):
        if timeout is None:
            return _LOOPBACK_OPENER.open(req_or_url)
        return _LOOPBACK_OPENER.open(req_or_url, timeout=timeout)
    if timeout is None:
        return urllib.request.urlopen(req_or_url)
    return urllib.request.urlopen(req_or_url, timeout=timeout)


__all__ = ["build_opener_for_url", "is_loopback_url", "urlopen"]
