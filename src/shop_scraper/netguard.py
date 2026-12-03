"""Network bind and outbound host allowlist guards."""

from __future__ import annotations

import ipaddress
from collections.abc import Iterable
from urllib.parse import ParseResult, urlparse


def _is_loopback_host(host: str) -> bool:
    normalized = host.strip().lower()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def require_loopback_bind(host: str, allow_container: bool = False) -> str:
    """Ensure a server binds only to loopback unless container binding is explicitly allowed."""
    cleaned = host.strip()
    if not cleaned:
        raise ValueError("bind host must not be empty")
    if _is_loopback_host(cleaned):
        return cleaned
    if allow_container:
        return cleaned
    raise ValueError(
        f"Refusing non-loopback bind host {host!r} without SCRAPER_ALLOW_CONTAINER_BIND=1"
    )


def _safe_urlparse(url: str) -> ParseResult:
    """Parse a URL without leaking raw authority/credentials if urllib raises ValueError."""
    try:
        parsed = urlparse(url)
        _ = parsed.hostname
        _ = parsed.username
        _ = parsed.password
        _ = parsed.port
    except ValueError:
        raise ValueError("invalid URL") from None
    return parsed


def require_no_url_userinfo(url: str) -> str:
    """Reject URLs containing embedded userinfo credentials without echoing the URL."""
    parsed = _safe_urlparse(url)
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("URL must not contain embedded credentials")
    return url


def require_allowed_host(url: str, allowed: Iterable[str]) -> str:
    """Ensure url is an http(s) URL without userinfo whose host is in allowed."""
    parsed = _safe_urlparse(url)
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("URL must not contain embedded credentials")
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or not host:
        raise ValueError("URL must be an http(s) URL with a valid host")
    allowed_set = {item.strip().lower() for item in allowed if item.strip()}
    if host not in allowed_set:
        allowed_display = ", ".join(sorted(allowed_set)) or "empty"
        raise ValueError(f"host {host!r} is not in allowed hosts ({allowed_display})")
    return url
