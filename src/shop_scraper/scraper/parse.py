"""Browser-free DOM snapshot parser using selectolax."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Final

from selectolax.parser import HTMLParser, Node

from shop_scraper.schemas import RawItem
from shop_scraper.scraper._url import validate_http_url

_ISO_DATE_RE: Final[re.Pattern[str]] = re.compile(r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_ASCII_UINT_RE: Final[re.Pattern[str]] = re.compile(r"\A[0-9]{1,10}\Z")
_MAX_DECLARED_TOTAL: Final[int] = 10_000_000


@dataclass(frozen=True, slots=True)
class ParsedPage:
    """Structured raw extraction from a rendered catalogue DOM snapshot."""

    market_date: date | None
    items: list[RawItem] = field(repr=False)
    end_of_list: bool
    declared_total: int | None


def _clean_text(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _parse_market_date(raw: str | None) -> date | None:
    cleaned = _clean_text(raw)
    if cleaned is None or _ISO_DATE_RE.match(cleaned) is None:
        return None
    try:
        return date.fromisoformat(cleaned)
    except ValueError:
        return None


def _parse_declared_total(raw: str | None) -> int | None:
    cleaned = _clean_text(raw)
    if cleaned is None or _ASCII_UINT_RE.match(cleaned) is None:
        return None
    parsed = int(cleaned)
    if parsed < 0 or parsed > _MAX_DECLARED_TOTAL:
        return None
    return parsed


def _parse_card(card: Node) -> RawItem:
    product_id = _clean_text(card.attributes.get("data-product-id"))

    link = card.css_first(".product-title a")
    if link is not None:
        title = _clean_text(link.text(deep=True))
        href = _clean_text(link.attributes.get("href"))
    else:
        title_node = card.css_first(".product-title")
        title = _clean_text(title_node.text(deep=True)) if title_node is not None else None
        href = None

    brand_node = card.css_first(".product-brand")
    brand = _clean_text(brand_node.text(deep=True)) if brand_node is not None else None

    price_node = card.css_first(".product-price")
    price_text = _clean_text(price_node.text(deep=True)) if price_node is not None else None

    stock_node = card.css_first(".product-stock")
    stock_text = _clean_text(stock_node.text(deep=True)) if stock_node is not None else None

    return RawItem(
        product_id=product_id,
        title=title,
        brand=brand,
        price_text=price_text,
        stock_text=stock_text,
        href=href,
    )


def parse_catalogue(html: str, base_url: str) -> ParsedPage:
    """Parse a demo-shop DOM snapshot into raw product items and catalogue metadata."""
    validate_http_url(base_url)

    tree = HTMLParser(html)

    main_node = tree.css_first("main#catalogue")
    market_date = (
        _parse_market_date(main_node.attributes.get("data-market-date"))
        if main_node is not None
        else None
    )

    items = [_parse_card(card) for card in tree.css("article.product-card")]

    end_node = tree.css_first("#end-of-list")
    end_of_list = end_node is not None
    declared_total = (
        _parse_declared_total(end_node.attributes.get("data-total"))
        if end_node is not None
        else None
    )

    return ParsedPage(
        market_date=market_date,
        items=items,
        end_of_list=end_of_list,
        declared_total=declared_total,
    )
