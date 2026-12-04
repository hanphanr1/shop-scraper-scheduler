"""Chat API client that maps every outcome to a fixed, secret-free result.

The bot token travels only inside the request path. It is never logged, never part of
``repr()``, and never copied into ``SendResult.error``: transport exceptions (whose text
often contains the full request URL) are mapped to fixed codes and never stringified.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Final

import httpx
from pydantic import SecretStr

from shop_scraper.logging_setup import RedactingFilter
from shop_scraper.netguard import require_allowed_host, require_no_url_userinfo

_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"\A[A-Za-z0-9:_\-.~]{1,256}\Z")
_RETRY_AFTER_HEADER_RE: Final[re.Pattern[str]] = re.compile(r"\A[0-9]{1,6}\Z")
_MAX_RETRY_AFTER: Final[int] = 86_400
_HTTP_LOGGERS: Final[tuple[str, ...]] = ("httpx", "httpcore")


@dataclass(frozen=True, slots=True)
class SendResult:
    """Outcome of one ``sendMessage`` call. ``error`` is a short fixed code (e.g. ``http_503``)."""

    ok: bool
    retryable: bool
    message_id: str | None = None
    retry_after: int | None = None
    error: str | None = None


def _install_http_log_redaction() -> None:
    """Redact ``/bot<token>`` paths in records emitted by the HTTP client loggers.

    A logger-level filter runs before propagation, so every handler (including ones
    configured elsewhere or by test harnesses) only ever sees the redacted message.
    """
    for name in _HTTP_LOGGERS:
        logger = logging.getLogger(name)
        if not any(isinstance(f, RedactingFilter) for f in logger.filters):
            logger.addFilter(RedactingFilter())


def _validate_base_url(base_url: str) -> str:
    try:
        require_no_url_userinfo(base_url)
        parsed = httpx.URL(base_url)
    except Exception:
        raise ValueError("invalid chat base URL") from None
    if parsed.scheme not in {"http", "https"} or not parsed.host or parsed.query or parsed.fragment:
        raise ValueError("invalid chat base URL")
    return base_url.rstrip("/")


def _require_allowed_chat_host(base_url: str, allowed_hosts: Iterable[str]) -> None:
    try:
        require_allowed_host(base_url, [str(host) for host in allowed_hosts])
    except ValueError:
        raise ValueError("chat host is not allowed") from None


def _parse_retry_after(response: httpx.Response) -> int | None:
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        params = body.get("parameters")
        if isinstance(params, dict):
            value = params.get("retry_after")
            if isinstance(value, int) and not isinstance(value, bool):
                return value if 0 <= value <= _MAX_RETRY_AFTER else None
    header = response.headers.get("Retry-After", "")
    if _RETRY_AFTER_HEADER_RE.fullmatch(header):
        value = int(header)
        return value if value <= _MAX_RETRY_AFTER else None
    return None


def _parse_ok_response(response: httpx.Response) -> SendResult:
    try:
        body: Any = response.json()
    except ValueError:
        return SendResult(ok=False, retryable=False, error="invalid_response")
    if not isinstance(body, dict):
        return SendResult(ok=False, retryable=False, error="invalid_response")
    if body.get("ok") is not True:
        return SendResult(ok=False, retryable=False, error="not_ok")
    message_id: str | None = None
    result = body.get("result")
    if isinstance(result, dict):
        raw_id = result.get("message_id")
        if isinstance(raw_id, int) and not isinstance(raw_id, bool):
            message_id = str(raw_id)
    return SendResult(ok=True, retryable=False, message_id=message_id)


class ChatClient:
    """Sends plain-text messages to a Telegram-style ``sendMessage`` endpoint.

    ``allowed_hosts`` (normally ``Settings.allowed_chat_hosts``) is enforced at construction.
    """

    __slots__ = ("_base_url", "_chat_id", "_http", "_timeout", "_token")

    def __init__(
        self,
        http: httpx.Client,
        base_url: str,
        token: str | SecretStr,
        chat_id: str | int,
        timeout: float,
        *,
        allowed_hosts: Iterable[str],
    ) -> None:
        raw_token = token.get_secret_value() if isinstance(token, SecretStr) else token
        if not isinstance(raw_token, str) or not _TOKEN_RE.fullmatch(raw_token):
            raise ValueError("invalid bot token")
        if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be a positive finite number of seconds")
        self._http = http
        self._base_url = _validate_base_url(base_url)
        # Checked before any request can be made: a disallowed host never sees the token.
        _require_allowed_chat_host(self._base_url, allowed_hosts)
        self._token = SecretStr(raw_token)
        self._chat_id = chat_id
        self._timeout = httpx.Timeout(float(timeout))
        _install_http_log_redaction()

    def __repr__(self) -> str:
        return f"ChatClient(timeout={self._timeout.read})"

    __str__ = __repr__

    def __reduce__(self) -> Any:
        raise TypeError("ChatClient cannot be pickled")

    def send(self, text: str) -> SendResult:
        """Send ``text``; never raises for HTTP or transport failures."""
        url = f"{self._base_url}/bot{self._token.get_secret_value()}/sendMessage"
        try:
            response = self._http.post(
                url,
                json={"chat_id": self._chat_id, "text": text},
                timeout=self._timeout,
                follow_redirects=False,
            )
        except httpx.TimeoutException:
            return SendResult(ok=False, retryable=True, error="timeout")
        except httpx.TransportError:
            return SendResult(ok=False, retryable=True, error="connection_error")
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            return SendResult(ok=False, retryable=False, error="request_error")

        status = response.status_code
        if status == 200:
            return _parse_ok_response(response)
        if status == 429:
            return SendResult(
                ok=False,
                retryable=True,
                retry_after=_parse_retry_after(response),
                error="http_429",
            )
        retryable = 500 <= status <= 599
        return SendResult(ok=False, retryable=retryable, error=f"http_{status}")
