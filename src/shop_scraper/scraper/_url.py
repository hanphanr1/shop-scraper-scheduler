"""Safe URL parsing, origin enforcement, and error-message sanitization helpers."""

from __future__ import annotations

import re
from typing import Final
from urllib.parse import SplitResult, urljoin, urlsplit

import httpx

from shop_scraper.logging_setup import redact
from shop_scraper.schemas import MAX_URL_LENGTH

Origin = tuple[str, str, int]

_URL_IN_TEXT_RE: Final[re.Pattern[str]] = re.compile(r"https?://\S+", re.IGNORECASE)
_USERINFO_IN_TEXT_RE: Final[re.Pattern[str]] = re.compile(
    r"""([a-zA-Z][a-zA-Z0-9+.-]*://)[^\s/@"'<>\\]+@"""
)
_WHITESPACE_RE: Final[re.Pattern[str]] = re.compile(r"\s+")


def _has_control_or_bad_encoding(value: str) -> bool:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def safe_urlsplit(url: str) -> SplitResult:
    """Split a URL without echoing raw URL or credential content on parse errors."""
    if not isinstance(url, str) or not url or _has_control_or_bad_encoding(url):
        raise ValueError("invalid URL")
    try:
        parsed = urlsplit(url)
        _ = parsed.hostname
        _ = parsed.username
        _ = parsed.password
        _ = parsed.port
    except ValueError:
        raise ValueError("invalid URL") from None
    return parsed


def validate_http_url(url: str) -> SplitResult:
    """Validate an absolute http(s) URL, rejecting embedded credentials and malformed hosts."""
    parsed = safe_urlsplit(url)
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("URL must not contain embedded credentials")
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("invalid URL")
    try:
        parsed_httpx = httpx.URL(url)
    except (httpx.InvalidURL, ValueError):
        raise ValueError("invalid URL") from None
    if parsed_httpx.userinfo:
        raise ValueError("URL must not contain embedded credentials")
    return parsed


def extract_origin(url: str) -> Origin:
    """Return canonical (scheme, lower_host, effective_port) for a validated http(s) URL."""
    parsed = validate_http_url(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    return (scheme, host, port)


def origin_base_url(url: str) -> str:
    """Return canonical '<scheme>://<host>[:<port>]' without path, query, fragment, or userinfo."""
    scheme, host, port = extract_origin(url)
    display_host = f"[{host}]" if ":" in host else host
    default_port = 443 if scheme == "https" else 80
    if port == default_port:
        return f"{scheme}://{display_host}"
    return f"{scheme}://{display_host}:{port}"


def safe_resolve_same_origin(
    base_url: str,
    href: str,
    *,
    max_length: int = MAX_URL_LENGTH,
) -> str:
    """Resolve href against base_url and require same-origin http(s) without userinfo."""
    base_origin = extract_origin(base_url)
    if not isinstance(href, str):
        raise ValueError("invalid URL")
    cleaned = href.strip()
    if not cleaned or len(cleaned) > max_length or _has_control_or_bad_encoding(cleaned):
        raise ValueError("invalid URL")
    try:
        resolved = urljoin(base_url, cleaned)
    except ValueError:
        raise ValueError("invalid URL") from None
    resolved_origin = extract_origin(resolved)
    if resolved_origin != base_origin:
        raise ValueError("URL origin mismatch")
    if len(resolved) > max_length:
        raise ValueError("URL exceeds maximum length")
    return resolved


def sanitize_error_message(message: str, *, max_length: int = 500) -> str:
    """Strip URLs, embedded credentials, tokens, and excessive whitespace from an error message."""
    cleaned = redact(message)
    cleaned = _USERINFO_IN_TEXT_RE.sub(r"\1[REDACTED]@", cleaned)
    cleaned = _URL_IN_TEXT_RE.sub("[URL]", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if len(cleaned) > max_length:
        return cleaned[:max_length]
    return cleaned


def redact_raw_json(raw_json: str) -> str:
    """Redact bot tokens and embedded URL userinfo from stored raw JSON text."""
    cleaned = redact(raw_json)
    return _USERINFO_IN_TEXT_RE.sub(r"\1[REDACTED]@", cleaned)
