"""Python renderer matching the demo shop's client-side DOM contract for browser-free tests."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from html import escape
from typing import Any, Final

from demo_shop.market import ShopProduct
from shop_scraper.schemas import StockState

_CURRENCY_SYMBOLS: Final[dict[str, str]] = {
    "EUR": "€",
    "USD": "$",
    "GBP": "£",
}


def format_price(price_minor: int, currency: str) -> str:
    """Format integer minor units identically to src/demo_shop/static/app.js."""
    symbol = _CURRENCY_SYMBOLS.get(currency, f"{currency} ")
    whole, frac = divmod(price_minor, 100)
    return f"{symbol}{whole:,}.{frac:02d}"


def format_stock(stock: StockState | str, stock_qty: int) -> str:
    """Format stock status text identically to src/demo_shop/static/app.js."""
    state = stock.value if isinstance(stock, StockState) else str(stock)
    if state == StockState.OUT_OF_STOCK.value:
        return "Out of stock"
    if state == StockState.LOW_STOCK.value:
        return f"Only {stock_qty} left"
    return "In stock"


def _normalize_source(
    source: Sequence[Mapping[str, Any]] | Sequence[ShopProduct],
) -> tuple[list[dict[str, Any]], int | None, str | None]:
    if not source:
        return [], 0, None

    first = source[0]
    if isinstance(first, Mapping) and "items" in first:
        items: list[dict[str, Any]] = []
        inferred_total: int | None = None
        inferred_date: str | None = None
        for page in source:
            assert isinstance(page, Mapping)
            raw_items = page.get("items", ())
            for entry in raw_items:
                if isinstance(entry, ShopProduct):
                    items.append(entry.to_api_dict())
                else:
                    items.append(dict(entry))
            if inferred_total is None and isinstance(page.get("total"), int):
                inferred_total = int(page["total"])
            if inferred_date is None and isinstance(page.get("market_date"), str):
                inferred_date = str(page["market_date"])
        return items, inferred_total, inferred_date

    normalized: list[dict[str, Any]] = []
    for entry in source:
        if isinstance(entry, ShopProduct):
            normalized.append(entry.to_api_dict())
        else:
            normalized.append(dict(entry))
    return normalized, len(normalized), None


def _render_card(item: Mapping[str, Any]) -> str:
    product_id = escape(str(item["id"]), quote=True)
    title = escape(str(item["title"]), quote=False)
    brand = escape(str(item["brand"]), quote=False)
    url = escape(str(item["url"]), quote=True)
    stock_raw = str(item["stock"])
    stock_cls = escape(stock_raw, quote=True)
    stock_text = escape(format_stock(stock_raw, int(item.get("stock_qty", 0))), quote=False)

    lines = [
        f'      <article class="product-card" data-product-id="{product_id}">',
        f'        <h2 class="product-title"><a href="{url}">{title}</a></h2>',
        f'        <p class="product-brand">{brand}</p>',
    ]
    price_minor = item.get("price_minor")
    if isinstance(price_minor, int) and not isinstance(price_minor, bool):
        currency = str(item.get("currency", "EUR"))
        price_text = escape(format_price(price_minor, currency), quote=False)
        lines.append(f'        <p class="product-price">{price_text}</p>')
    lines.append(f'        <p class="product-stock stock-{stock_cls}">{stock_text}</p>')
    lines.append("      </article>")
    return "\n".join(lines)


def render_catalogue(
    source: Sequence[Mapping[str, Any]] | Sequence[ShopProduct],
    market_date: date | str | None = None,
    *,
    complete: bool = True,
    declared_total: int | None = None,
) -> str:
    """Render demo-shop API pages or ShopProduct items into the exact SPEC §5.3 DOM contract."""
    items, inferred_total, inferred_date = _normalize_source(source)

    date_attr_value: str | None
    if isinstance(market_date, date):
        date_attr_value = market_date.isoformat()
    elif isinstance(market_date, str):
        date_attr_value = market_date
    else:
        date_attr_value = inferred_date

    date_attr = (
        f' data-market-date="{escape(date_attr_value, quote=True)}"'
        if date_attr_value is not None
        else ""
    )

    total = (
        declared_total
        if declared_total is not None
        else (inferred_total if inferred_total is not None else len(items))
    )

    cards_html = "\n".join(_render_card(item) for item in items)
    load_more_attr = " hidden" if complete else ""
    end_marker_line = (
        f'\n        <p id="end-of-list" class="end-of-list" data-total="{total}">'
        f"Showing all {total} products</p>"
        if complete
        else ""
    )

    return (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        "  <title>Demo Shop Catalogue</title>\n"
        '  <link rel="stylesheet" href="/static/styles.css">\n'
        '  <script src="/static/app.js" defer></script>\n'
        "</head>\n"
        "<body>\n"
        '  <header class="site-header">\n'
        '    <div class="site-header-inner">\n'
        '      <a class="site-brand" href="/" id="home-link">Demo Shop</a>\n'
        '      <p class="site-subtitle">Self-hosted dynamic catalogue</p>\n'
        "    </div>\n"
        "  </header>\n"
        f'  <main id="catalogue" class="catalogue-shell"{date_attr} aria-live="polite">\n'
        '    <section id="catalogue-view" class="catalogue-view">\n'
        '      <div id="product-grid" class="product-grid">\n'
        f"{cards_html}\n"
        "      </div>\n"
        '      <div id="list-status" class="list-status">\n'
        '        <div id="list-error" class="list-error" hidden>\n'
        '          <p class="list-error-text">Unable to load catalogue items.</p>\n'
        '          <button type="button" id="list-retry" class="btn">Retry</button>\n'
        "        </div>\n"
        f'        <button type="button" id="load-more" class="btn"{load_more_attr}>'
        "Load more</button>\n"
        '        <div id="scroll-sentinel" class="scroll-sentinel" aria-hidden="true"></div>'
        f"{end_marker_line}\n"
        "      </div>\n"
        "    </section>\n"
        '    <section id="detail-view" class="detail-view" hidden></section>\n'
        "  </main>\n"
        "</body>\n"
        "</html>\n"
    )
