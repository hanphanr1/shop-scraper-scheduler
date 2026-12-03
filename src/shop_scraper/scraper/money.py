"""Strict Decimal-only price parser for supported currency symbols and codes."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Final

from shop_scraper.schemas import ALLOWED_CURRENCIES, MAX_PRICE_MINOR

MAX_PRICE_TEXT_LENGTH: Final[int] = 64

_SYMBOL_TO_CURRENCY: Final[dict[str, str]] = {
    "€": "EUR",
    "$": "USD",
    "£": "GBP",
}

_AMOUNT_PATTERN: Final[str] = r"(?:0|[1-9][0-9]{0,2}(?:,[0-9]{3})+|[1-9][0-9]*)\.[0-9]{2}"

_PREFIX_PRICE_RE: Final[re.Pattern[str]] = re.compile(
    rf"\A(?P<cur>[€$£]|(?:[A-Za-z]{{3}}))[ ]?(?P<amt>{_AMOUNT_PATTERN})\Z"
)
_SUFFIX_PRICE_RE: Final[re.Pattern[str]] = re.compile(
    rf"\A(?P<amt>{_AMOUNT_PATTERN})[ ]?(?P<cur>[€$£]|(?:[A-Za-z]{{3}}))\Z"
)


class PriceError(ValueError):
    """Raised when a price string cannot be parsed or falls outside allowed bounds."""


def _resolve_currency(token: str) -> str:
    if token in _SYMBOL_TO_CURRENCY:
        return _SYMBOL_TO_CURRENCY[token]
    upper = token.upper()
    if upper in ALLOWED_CURRENCIES:
        return upper
    raise PriceError("unsupported currency")


def parse_price(text: str) -> tuple[int, str]:
    """Parse a formatted price string into (minor_units, ISO currency code) using Decimal."""
    if not isinstance(text, str):
        raise PriceError("price must be a string")

    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise PriceError("invalid price encoding") from None

    cleaned = text.strip()
    if not cleaned:
        raise PriceError("empty price")
    if len(cleaned) > MAX_PRICE_TEXT_LENGTH:
        raise PriceError("price exceeds maximum length")

    match = _PREFIX_PRICE_RE.match(cleaned)
    if match is None:
        match = _SUFFIX_PRICE_RE.match(cleaned)
    if match is None:
        raise PriceError("malformed price format")

    currency = _resolve_currency(match.group("cur"))
    normalized_amount = match.group("amt").replace(",", "")

    try:
        decimal_amount = Decimal(normalized_amount)
    except InvalidOperation:
        raise PriceError("invalid decimal price") from None

    if not decimal_amount.is_finite():
        raise PriceError("non-finite price")

    minor_decimal = decimal_amount * Decimal(100)
    minor_units = int(minor_decimal)
    if minor_decimal != Decimal(minor_units):
        raise PriceError("price must have exact minor units")

    if minor_units < 1 or minor_units > MAX_PRICE_MINOR:
        raise PriceError("price out of allowed range")

    return minor_units, currency
