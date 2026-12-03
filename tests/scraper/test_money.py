"""Table-driven tests for strict Decimal price parsing (AC6)."""

from __future__ import annotations

import pytest

from shop_scraper.scraper.money import PriceError, parse_price


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("€18.95", (1895, "EUR")),
        ("€1,299.00", (129900, "EUR")),
        ("€ 0.01", (1, "EUR")),
        ("€10,000,000.00", (1_000_000_000, "EUR")),
        ("$49.99", (4999, "USD")),
        ("$ 1,000.50", (100050, "USD")),
        ("£9.00", (900, "GBP")),
        ("£2,345,678.90", (234567890, "GBP")),
        ("EUR 19.99", (1999, "EUR")),
        ("EUR19.99", (1999, "EUR")),
        ("USD 1,299.00", (129900, "USD")),
        ("GBP 0.50", (50, "GBP")),
        ("19.99 EUR", (1999, "EUR")),
        ("1,299.00 USD", (129900, "USD")),
        ("25.00 GBP", (2500, "GBP")),
        ("19.99€", (1999, "EUR")),
        ("  €42.10  ", (4210, "EUR")),
        ("€1000.00", (100000, "EUR")),
        ("eur 12.34", (1234, "EUR")),
    ],
)
def test_parse_price_valid(raw: str, expected: tuple[int, str]) -> None:
    assert parse_price(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "€0.00",
        "$0.00",
        "EUR 0.00",
        "-€10.00",
        "€-10.00",
        "+€10.00",
        "€+10.00",
        "€10,000,000.01",
        "€99,999,999.99",
        "€10",
        "€10.5",
        "€10.500",
        "€10,50",
        "€1,23.00",
        "€,100.00",
        "€1,,000.00",
        "€00.50",
        "€01.50",
        "19.99",
        "JPY 100.00",
        "¥100.00",
        "CHF 10.00",
        "€10.00 EUR",
        "EUR €10.00",
        "€NaN",
        "€Infinity",
        "€1e2",
        "€١٢.٣٤",
        "€１２.３４",
        "€" + ("9" * 100) + ".00",
        "free",
        "N/A",
    ],
)
def test_parse_price_rejects_invalid(raw: str) -> None:
    with pytest.raises(PriceError):
        parse_price(raw)


def test_parse_price_error_never_echoes_raw_secret() -> None:
    marker = "SENSITIVE_PRICE_MARKER_9911"
    with pytest.raises(PriceError) as exc_info:
        parse_price(f"€{marker}")
    assert marker not in str(exc_info.value)
    assert marker not in repr(exc_info.value)


def test_parse_price_rejects_non_string_and_lone_surrogate() -> None:
    with pytest.raises(PriceError):
        parse_price(1234)  # type: ignore[arg-type]
    with pytest.raises(PriceError):
        parse_price("€12.34\ud800")
