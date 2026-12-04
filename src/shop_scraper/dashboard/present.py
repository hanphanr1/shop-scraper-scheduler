"""Formatting helpers for dashboard pages."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Final
from urllib.parse import urlencode

from shop_scraper.dashboard.params import ParsedQuery

STATUS_LABELS: Final[dict[str, str]] = {
    "running": "Running",
    "success": "Success",
    "partial": "Partial",
    "failed": "Failed",
}


def status_label(status: str) -> str:
    return STATUS_LABELS.get(status, status)


def format_minor(value: int | None) -> str:
    if value is None:
        return ""
    sign = "-" if value < 0 else ""
    amount = abs(value)
    return f"{sign}{amount // 100}.{amount % 100:02d}"


def format_bp(value: int | None) -> str:
    if value is None:
        return ""
    sign = "-" if value < 0 else ""
    amount = abs(value)
    return f"{sign}{amount // 100}.{amount % 100:02d}%"


def format_ts(value: datetime | None) -> str:
    if value is None:
        return ""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_day(value: date | None) -> str:
    if value is None:
        return ""
    return value.isoformat()


def page_href(path: str, parsed: ParsedQuery, *, page: int, fields: dict[str, str]) -> str:
    pairs = [(key, value) for key, value in fields.items() if value != ""]
    pairs.append(("per_page", str(parsed.per_page)))
    pairs.append(("page", str(page)))
    return f"{path}?{urlencode(pairs)}"
