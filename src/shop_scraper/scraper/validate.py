"""Strict validation, same-origin URL resolution, and deduplication of parsed items."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Final

from pydantic import ValidationError

from shop_scraper.schemas import (
    MAX_URL_LENGTH,
    PRODUCT_ID_PATTERN,
    ProductRecord,
    RawItem,
    RejectReason,
    RejectRecord,
    StockState,
)
from shop_scraper.scraper._url import (
    extract_origin,
    safe_resolve_same_origin,
    sanitize_display_text,
    sanitize_error_message,
    sanitize_href_for_raw,
    sanitize_text_for_raw,
)
from shop_scraper.scraper.money import PriceError, parse_price

_PRODUCT_ID_RE: Final[re.Pattern[str]] = re.compile(PRODUCT_ID_PATTERN)
_LOW_STOCK_RE: Final[re.Pattern[str]] = re.compile(
    r"\Aonly\s+([0-9]{1,10})\s+left\Z", re.IGNORECASE
)
_MAX_TITLE_LEN: Final[int] = 200
_MAX_BRAND_LEN: Final[int] = 100
_MAX_RAW_ID_LEN: Final[int] = 64
_MAX_RAW_PRICE_LEN: Final[int] = 64
_MAX_RAW_STOCK_LEN: Final[int] = 64
_MAX_RAW_HREF_LEN: Final[int] = 256
_MAX_REJECT_DETAIL_LEN: Final[int] = 200
_MAX_REJECT_RAW_LEN: Final[int] = 1000


def _parse_stock(raw: str | None) -> StockState | None:
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 64:
        return None
    lower = cleaned.lower()
    if lower == "in stock":
        return StockState.IN_STOCK
    if lower == "out of stock":
        return StockState.OUT_OF_STOCK
    match = _LOW_STOCK_RE.match(cleaned)
    if match is not None:
        qty = int(match.group(1))
        if qty >= 1:
            return StockState.LOW_STOCK
    return None


def _make_reject(
    item: RawItem,
    *,
    product_id: str | None,
    reason: RejectReason,
    detail: str,
    redact_href: bool = False,
) -> RejectRecord:
    safe_href = (
        "[REDACTED_URL]"
        if redact_href
        else sanitize_href_for_raw(item.href, max_length=_MAX_RAW_HREF_LEN)
    )
    safe_item = RawItem(
        product_id=sanitize_text_for_raw(item.product_id, max_length=_MAX_RAW_ID_LEN),
        title=sanitize_text_for_raw(item.title, max_length=_MAX_TITLE_LEN),
        brand=sanitize_text_for_raw(item.brand, max_length=_MAX_BRAND_LEN),
        price_text=sanitize_text_for_raw(item.price_text, max_length=_MAX_RAW_PRICE_LEN),
        stock_text=sanitize_text_for_raw(item.stock_text, max_length=_MAX_RAW_STOCK_LEN),
        href=safe_href,
    )
    return RejectRecord(
        product_id=product_id,
        reason=reason,
        detail=sanitize_error_message(detail, max_length=_MAX_REJECT_DETAIL_LEN),
        raw=safe_item.to_compact_json(max_len=_MAX_REJECT_RAW_LEN),
    )


def validate_items(
    items: Sequence[RawItem],
    target_url: str,
) -> tuple[list[ProductRecord], list[RejectRecord]]:
    """Validate raw catalogue items into ProductRecords and structured RejectRecords."""
    extract_origin(target_url)

    records: list[ProductRecord] = []
    rejects: list[RejectRecord] = []
    seen_valid: dict[str, ProductRecord] = {}

    for item in items:
        raw_pid = item.product_id.strip() if item.product_id is not None else ""
        if not raw_pid or _PRODUCT_ID_RE.match(raw_pid) is None:
            rejects.append(
                _make_reject(
                    item,
                    product_id=None,
                    reason=RejectReason.MISSING_ID,
                    detail="missing or invalid product_id",
                )
            )
            continue

        raw_title = item.title.strip() if item.title is not None else ""
        if not raw_title or len(raw_title) > _MAX_TITLE_LEN:
            rejects.append(
                _make_reject(
                    item,
                    product_id=raw_pid,
                    reason=RejectReason.MISSING_TITLE,
                    detail="missing or oversized title",
                )
            )
            continue
        title = sanitize_display_text(raw_title)
        if not title or len(title) > _MAX_TITLE_LEN:
            rejects.append(
                _make_reject(
                    item,
                    product_id=raw_pid,
                    reason=RejectReason.MISSING_TITLE,
                    detail="missing or oversized title",
                )
            )
            continue

        raw_brand = item.brand.strip() if item.brand is not None else ""
        if not raw_brand or len(raw_brand) > _MAX_BRAND_LEN:
            rejects.append(
                _make_reject(
                    item,
                    product_id=raw_pid,
                    reason=RejectReason.MISSING_BRAND,
                    detail="missing or oversized brand",
                )
            )
            continue
        brand = sanitize_display_text(raw_brand)
        if not brand or len(brand) > _MAX_BRAND_LEN:
            rejects.append(
                _make_reject(
                    item,
                    product_id=raw_pid,
                    reason=RejectReason.MISSING_BRAND,
                    detail="missing or oversized brand",
                )
            )
            continue

        price_text = item.price_text.strip() if item.price_text is not None else ""
        if not price_text:
            rejects.append(
                _make_reject(
                    item,
                    product_id=raw_pid,
                    reason=RejectReason.MISSING_PRICE,
                    detail="missing price",
                )
            )
            continue

        try:
            price_minor, currency = parse_price(price_text)
        except PriceError:
            rejects.append(
                _make_reject(
                    item,
                    product_id=raw_pid,
                    reason=RejectReason.INVALID_PRICE,
                    detail="invalid price format or range",
                )
            )
            continue

        stock = _parse_stock(item.stock_text)
        if stock is None:
            rejects.append(
                _make_reject(
                    item,
                    product_id=raw_pid,
                    reason=RejectReason.UNKNOWN_STOCK,
                    detail="unrecognized stock text",
                )
            )
            continue

        if item.href is None or not item.href.strip():
            rejects.append(
                _make_reject(
                    item,
                    product_id=raw_pid,
                    reason=RejectReason.INVALID_URL,
                    detail="invalid product URL",
                    redact_href=True,
                )
            )
            continue

        try:
            resolved_url = safe_resolve_same_origin(
                target_url,
                item.href,
                max_length=MAX_URL_LENGTH,
            )
        except ValueError:
            rejects.append(
                _make_reject(
                    item,
                    product_id=raw_pid,
                    reason=RejectReason.INVALID_URL,
                    detail="invalid product URL",
                    redact_href=True,
                )
            )
            continue

        try:
            record = ProductRecord(
                product_id=raw_pid,
                title=title,
                brand=brand,
                price_minor=price_minor,
                currency=currency,
                stock=stock,
                url=resolved_url,
            )
        except ValidationError:
            rejects.append(
                _make_reject(
                    item,
                    product_id=raw_pid,
                    reason=RejectReason.INVALID_URL,
                    detail="product record validation failed",
                    redact_href=True,
                )
            )
            continue

        existing = seen_valid.get(record.product_id)
        if existing is not None:
            if existing == record:
                continue
            rejects.append(
                _make_reject(
                    item,
                    product_id=record.product_id,
                    reason=RejectReason.DUPLICATE_CONFLICT,
                    detail="conflicting duplicate product_id",
                )
            )
            continue

        seen_valid[record.product_id] = record
        records.append(record)

    return records, rejects
