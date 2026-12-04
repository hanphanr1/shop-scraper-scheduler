"""Safe URL parsing, origin enforcement, and error/raw-field sanitization helpers."""

from __future__ import annotations

import re
from typing import Final
from urllib.parse import SplitResult, urljoin, urlsplit, urlunsplit

import httpx

from shop_scraper.logging_setup import redact
from shop_scraper.schemas import MAX_URL_LENGTH

Origin = tuple[str, str, int]

_URL_IN_TEXT_RE: Final[re.Pattern[str]] = re.compile(r"https?://\S+", re.IGNORECASE)
_USERINFO_IN_TEXT_RE: Final[re.Pattern[str]] = re.compile(
    r"""((?:[a-zA-Z][a-zA-Z0-9+.-]*:)?//)[^\s/@"'<>\\]+@"""
)
_BARE_USERINFO_RE: Final[re.Pattern[str]] = re.compile(
    r"""(?<![A-Za-z0-9_/@])[^\s/@"'<>\\:]+:[^\s/@"'<>\\]+@(?=[A-Za-z0-9_.\[\]-])"""
)
_CREDENTIAL_KV_RE: Final[re.Pattern[str]] = re.compile(
    r"""(\b(?:token|api[_-]?key|secret|password|passwd|pwd|auth(?:orization)?|"""
    r"""access[_-]?token|refresh[_-]?token|session(?:[_-]?id)?|credential|"""
    r"""client[_-]?secret|private[_-]?key)\s*[:=]\s*)[^\s&;,"'<>#]+""",
    re.IGNORECASE,
)
_BEARER_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"""(\bbearer\s+)[A-Za-z0-9._~+/=-]{4,}""",
    re.IGNORECASE,
)
_QUERY_IN_TEXT_RE: Final[re.Pattern[str]] = re.compile(r"""\?[^\s"'<>\\#]+""")
_WHITESPACE_RE: Final[re.Pattern[str]] = re.compile(r"\s+")


def _has_control_or_bad_encoding(value: str) -> bool:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _strip_control_chars(value: str) -> str:
    return "".join(" " if ord(ch) < 0x20 or ord(ch) == 0x7F else ch for ch in value)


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
    """Resolve href against base_url, enforce same-origin without userinfo, and strip query."""
    base_parsed = validate_http_url(base_url)
    base_origin = extract_origin(base_url)
    clean_base = urlunsplit((base_parsed.scheme, base_parsed.netloc, base_parsed.path, "", ""))

    if not isinstance(href, str):
        raise ValueError("invalid URL")
    cleaned = href.strip()
    if not cleaned or len(cleaned) > max_length or _has_control_or_bad_encoding(cleaned):
        raise ValueError("invalid URL")
    if redact(cleaned) != cleaned:
        raise ValueError("invalid URL")

    try:
        resolved = urljoin(clean_base, cleaned)
    except ValueError:
        raise ValueError("invalid URL") from None

    resolved_parsed = validate_http_url(resolved)
    resolved_origin = extract_origin(resolved)
    if resolved_origin != base_origin:
        raise ValueError("URL origin mismatch")
    if redact(resolved_parsed.path) != resolved_parsed.path:
        raise ValueError("invalid URL")

    canonical = urlunsplit(
        (resolved_parsed.scheme, resolved_parsed.netloc, resolved_parsed.path, "", "")
    )
    if len(canonical) > max_length:
        raise ValueError("URL exceeds maximum length")
    return canonical


def _redact_credentials_in_text(text: str) -> str:
    cleaned = redact(text)
    cleaned = _USERINFO_IN_TEXT_RE.sub(r"\1[REDACTED]@", cleaned)
    cleaned = _BARE_USERINFO_RE.sub("[REDACTED]@", cleaned)
    cleaned = _BEARER_TOKEN_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _CREDENTIAL_KV_RE.sub(r"\1[REDACTED]", cleaned)
    return cleaned


def sanitize_display_text(value: str) -> str:
    """Redact URL userinfo, bot tokens, query strings, and credential key=value tokens."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        value = value.encode("utf-8", errors="ignore").decode("utf-8")
    cleaned = _strip_control_chars(value)
    cleaned = _redact_credentials_in_text(cleaned)
    cleaned = _QUERY_IN_TEXT_RE.sub("", cleaned)
    return cleaned.strip()


def sanitize_error_message(message: str, *, max_length: int = 500) -> str:
    """Strip URLs, embedded credentials, query strings, tokens, and excess whitespace."""
    try:
        message.encode("utf-8")
    except UnicodeEncodeError:
        message = message.encode("utf-8", errors="ignore").decode("utf-8")
    cleaned = _strip_control_chars(message)
    cleaned = _redact_credentials_in_text(cleaned)
    cleaned = _URL_IN_TEXT_RE.sub("[URL]", cleaned)
    cleaned = _QUERY_IN_TEXT_RE.sub("", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if len(cleaned) > max_length:
        return cleaned[:max_length]
    return cleaned


def sanitize_href_for_raw(href: str | None, *, max_length: int = 256) -> str | None:
    """Sanitize a raw href for RejectRecord storage: strip query/fragment, redact credentials."""
    if href is None:
        return None
    cleaned = href.strip()
    if not cleaned:
        return None
    if _has_control_or_bad_encoding(cleaned):
        return "[REDACTED_URL]"
    try:
        parsed = safe_urlsplit(cleaned)
    except ValueError:
        return "[REDACTED_URL]"
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return "[REDACTED_URL]"
    if redact(cleaned) != cleaned:
        return "[REDACTED_URL]"
    stripped = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    if not stripped:
        return "[REDACTED_URL]"
    return stripped[:max_length]


def sanitize_text_for_raw(value: str | None, *, max_length: int) -> str | None:
    """Strip, sanitize, and bound a raw text field before storing it in RejectRecord.raw."""
    if value is None:
        return None
    cleaned = sanitize_error_message(value, max_length=max_length)
    return cleaned if cleaned else None


def redact_raw_json(raw_json: str) -> str:
    """Redact bot tokens and embedded URL userinfo from stored raw JSON text."""
    cleaned = redact(raw_json)
    return _USERINFO_IN_TEXT_RE.sub(r"\1[REDACTED]@", cleaned)
