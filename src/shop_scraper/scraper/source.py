"""PageSource protocol, rendered page payload, and sanitized fetch error."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from shop_scraper.scraper._url import sanitize_error_message


@dataclass(frozen=True, slots=True)
class RenderedPage:
    """Rendered DOM snapshot returned by a PageSource."""

    html: str = field(repr=False)
    final_url: str = field(repr=False)
    in_page_retries: int = 0


class PageFetchError(RuntimeError):
    """Raised when a PageSource cannot load the target page."""

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        raw = code if message is None or not message.strip() else message
        self.sanitized_message = sanitize_error_message(raw)
        super().__init__(self.sanitized_message)


class PageSource(Protocol):
    """Protocol implemented by PlaywrightSource and deterministic test stubs."""

    def fetch(self, url: str) -> RenderedPage:
        """Render and return the DOM snapshot for url, or raise PageFetchError."""
        ...
