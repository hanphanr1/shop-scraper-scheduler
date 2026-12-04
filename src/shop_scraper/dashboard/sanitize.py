"""Display redaction for dashboard text and URLs."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Final

from shop_scraper.logging_setup import redact
from shop_scraper.netguard import _safe_urlparse

_USERINFO_RE: Final[re.Pattern[str]] = re.compile(r"(?i)(https?://)[^\s/@]+:[^\s/@]+@")


def sanitize_text(value: str | None, extra_secrets: Iterable[str] = ()) -> str:
    """Remove bot tokens and URL userinfo from a display string."""
    if not value:
        return ""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return ""
    cleaned = redact(value, extra_secrets)
    return _USERINFO_RE.sub(r"\1", cleaned)


def sanitize_url(value: str | None, extra_secrets: Iterable[str] = ()) -> str:
    """Return a credential-free URL, or an empty string when it cannot be shown safely."""
    cleaned = sanitize_text(value, extra_secrets)
    if not cleaned:
        return ""
    try:
        parsed = _safe_urlparse(cleaned)
    except ValueError:
        return ""
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        host = parsed.hostname or ""
        if not host or parsed.scheme not in {"http", "https"}:
            return ""
        port = f":{parsed.port}" if parsed.port else ""
        query = f"?{parsed.query}" if parsed.query else ""
        return f"{parsed.scheme}://{host}{port}{parsed.path}{query}"
    return cleaned
