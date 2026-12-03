"""Structured key=value logging setup with bot-token redaction."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Iterable
from typing import Any, Final

_BOT_PATH_RE: Final[re.Pattern[str]] = re.compile(
    r"/bot[^/\s\"'<>?]+(?=/|\s|$|[\"'<>?])",
    re.IGNORECASE,
)


def redact(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Redact Telegram-style /bot<token>/ paths and any explicit secret values."""
    redacted = _BOT_PATH_RE.sub("/bot[REDACTED]", text)
    for secret in extra_secrets:
        if secret:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


def _format_kv_value(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    if not escaped or any(ch.isspace() or ch in '="' for ch in escaped):
        return f'"{escaped}"'
    return escaped


class RedactingFilter(logging.Filter):
    """Logging filter that strips bot tokens from messages before handlers emit them."""

    def __init__(self, extra_secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._extra_secrets: tuple[str, ...] = tuple(s for s in extra_secrets if s)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        record.msg = redact(rendered, self._extra_secrets)
        record.args = None
        if record.exc_text:
            record.exc_text = redact(record.exc_text, self._extra_secrets)
        return True


class KeyValueFormatter(logging.Formatter):
    """UTC key=value log formatter with final redaction pass."""

    converter = staticmethod(time.gmtime)

    def __init__(self, extra_secrets: Iterable[str] = ()) -> None:
        super().__init__(datefmt="%Y-%m-%dT%H:%M:%SZ")
        self._extra_secrets: tuple[str, ...] = tuple(s for s in extra_secrets if s)

    def format(self, record: logging.LogRecord) -> str:
        ts = self.formatTime(record, self.datefmt)
        message = redact(record.getMessage(), self._extra_secrets)
        parts = [
            f"ts={ts}",
            f"level={record.levelname}",
            f"logger={record.name}",
            f"msg={_format_kv_value(message)}",
        ]
        line = " ".join(parts)
        if record.exc_info:
            exc_text = self.formatException(record.exc_info)
            line = f"{line}\n{redact(exc_text, self._extra_secrets)}"
        elif record.exc_text:
            line = f"{line}\n{redact(record.exc_text, self._extra_secrets)}"
        return line


class RedactingFormatterWrapper(logging.Formatter):
    """Wrap any logging.Formatter so its final formatted output is always redacted."""

    def __init__(
        self,
        inner: logging.Formatter,
        extra_secrets: Iterable[str] = (),
    ) -> None:
        super().__init__()
        self.inner = inner
        self._extra_secrets: tuple[str, ...] = tuple(s for s in extra_secrets if s)

    def format(self, record: logging.LogRecord) -> str:
        formatted = self.inner.format(record)
        if record.exc_text:
            record.exc_text = redact(record.exc_text, self._extra_secrets)
        return redact(formatted, self._extra_secrets)


def _ensure_filter(handler: logging.Handler, redactor: RedactingFilter) -> None:
    handler.filters = [f for f in handler.filters if not isinstance(f, RedactingFilter)]
    handler.addFilter(redactor)


def _ensure_redacting_formatter(
    handler: logging.Handler,
    extra_secrets: tuple[str, ...],
) -> None:
    current = handler.formatter
    if isinstance(current, KeyValueFormatter):
        handler.setFormatter(KeyValueFormatter(extra_secrets))
        return
    if isinstance(current, RedactingFormatterWrapper):
        inner = current.inner
    elif current is not None:
        inner = current
    else:
        inner = logging.Formatter()
    handler.setFormatter(RedactingFormatterWrapper(inner, extra_secrets))


def configure_logging(
    level: str = "INFO",
    *,
    extra_secrets: Iterable[str] = (),
) -> None:
    """Configure root logging with key=value output, redaction, and quiet httpx logs."""
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    secrets = tuple(s for s in extra_secrets if s)
    redactor = RedactingFilter(secrets)

    root = logging.getLogger()
    root.setLevel(numeric_level)

    managed_handler: logging.StreamHandler[Any] | None = None
    for handler in root.handlers:
        if getattr(handler, "_shop_scraper_managed", False) and isinstance(
            handler, logging.StreamHandler
        ):
            managed_handler = handler
            break

    if managed_handler is None:
        managed_handler = logging.StreamHandler()
        managed_handler._shop_scraper_managed = True  # type: ignore[attr-defined]
        root.addHandler(managed_handler)

    managed_handler.setLevel(numeric_level)
    managed_handler.setFormatter(KeyValueFormatter(secrets))

    # Attach redaction filter and wrap formatter on every root handler (including pre-existing).
    for handler in root.handlers:
        _ensure_filter(handler, redactor)
        _ensure_redacting_formatter(handler, secrets)

    # Keep HTTP client request logs quiet so bot URLs are never logged at INFO.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
