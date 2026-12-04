"""Table-driven tests for core enums and Pydantic schemas."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from pydantic import ValidationError

from shop_scraper.schemas import (
    MAX_PRICE_MINOR,
    PRODUCT_ID_PATTERN,
    AlertStatus,
    ChangeKind,
    ProductRecord,
    RawItem,
    RejectReason,
    RejectRecord,
    RunStatus,
    RunTrigger,
    StockState,
    TriggerOutcome,
)


def _valid_product_kwargs(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "product_id": "P0001",
        "title": "Trailhead Merino Beanie",
        "brand": "Northwind Gear",
        "price_minor": 1999,
        "currency": "EUR",
        "stock": StockState.IN_STOCK,
        "url": "http://127.0.0.1:8611/product/P0001",
    }
    base.update(overrides)
    return base


def test_enum_values_match_spec() -> None:
    assert {e.value for e in StockState} == {"in_stock", "low_stock", "out_of_stock"}
    assert {e.value for e in ChangeKind} == {
        "new_product",
        "price_up",
        "price_down",
        "out_of_stock",
        "back_in_stock",
        "removed_product",
    }
    assert {e.value for e in RunStatus} == {"running", "success", "partial", "failed"}
    assert {e.value for e in RunTrigger} == {"cli", "scheduler", "dashboard", "demo", "ci"}
    assert {e.value for e in AlertStatus} == {"pending", "sent", "dead"}
    assert {e.value for e in RejectReason} == {
        "missing_id",
        "missing_title",
        "missing_brand",
        "missing_price",
        "invalid_price",
        "unknown_stock",
        "invalid_url",
        "duplicate_conflict",
    }
    assert {e.value for e in TriggerOutcome} == {"started", "busy"}


@pytest.mark.parametrize(
    "product_id",
    [
        "A",
        "P0001",
        "sku_123-ABC",
        "a" * 64,
    ],
)
def test_product_record_valid_ids(product_id: str) -> None:
    assert re.fullmatch(PRODUCT_ID_PATTERN, product_id) is not None
    rec = ProductRecord(**_valid_product_kwargs(product_id=product_id))
    assert rec.product_id == product_id


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        "a" * 65,
        "P0001\n",
        "bad id",
        "P/001",
        "P0001!",
        "P\u00e9001",
    ],
)
def test_product_record_rejects_invalid_ids(bad_id: str) -> None:
    with pytest.raises(ValidationError):
        ProductRecord(**_valid_product_kwargs(product_id=bad_id))


@pytest.mark.parametrize(
    "overrides",
    [
        {"title": "X"},
        {"title": "T" * 200},
        {"brand": "B"},
        {"brand": "B" * 100},
        {"price_minor": 1},
        {"price_minor": MAX_PRICE_MINOR},
        {"currency": "EUR"},
        {"currency": "USD"},
        {"currency": "GBP"},
        {"stock": StockState.LOW_STOCK},
        {"stock": StockState.OUT_OF_STOCK},
        {"url": "https://example.com/" + "a" * (2000 - len("https://example.com/"))},
    ],
)
def test_product_record_valid_boundaries(overrides: dict[str, Any]) -> None:
    rec = ProductRecord(**_valid_product_kwargs(**overrides))
    for key, value in overrides.items():
        assert getattr(rec, key) == value


@pytest.mark.parametrize(
    "overrides",
    [
        {"title": ""},
        {"title": "   "},
        {"title": "T" * 201},
        {"brand": ""},
        {"brand": "   "},
        {"brand": "B" * 101},
        {"price_minor": 0},
        {"price_minor": -100},
        {"price_minor": MAX_PRICE_MINOR + 1},
        {"price_minor": "1999"},  # strict: no str->int coercion
        {"price_minor": 19.99},  # strict: no float->int coercion
        {"price_minor": True},  # strict: no bool->int coercion
        {"currency": "eur"},
        {"currency": "XYZ"},
        {"currency": ""},
        {"stock": "in_stock"},  # strict: must be StockState
        {"url": ""},
        {"url": "/product/P0001"},  # relative URL must be resolved before ProductRecord
        {"url": "ftp://example.com/product/P0001"},
        {"url": "javascript:alert(1)"},
        {"url": "https://example.com/" + "a" * 2000},  # > 2000 chars
        {"extra_field": "nope"},  # extra forbidden
    ],
)
def test_product_record_rejects_invalid_values(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ProductRecord(**_valid_product_kwargs(**overrides))


def test_raw_item_defaults_and_compact_json() -> None:
    empty = RawItem()
    assert empty.product_id is None
    assert empty.price_text is None

    item = RawItem(
        product_id="P0001",
        title="Trailhead Merino Beanie",
        brand="Northwind Gear",
        price_text="€19.99",
        stock_text="In stock",
        href="/product/P0001",
    )
    encoded = item.to_compact_json()
    assert len(encoded) <= 2000
    assert json.loads(encoded)["product_id"] == "P0001"

    huge = RawItem(title="A" * 5000)
    truncated = huge.to_compact_json(max_len=2000)
    assert len(truncated) <= 2000


def test_raw_item_strictness() -> None:
    with pytest.raises(ValidationError):
        RawItem(product_id=123)  # type: ignore[arg-type]


def test_reject_record_validation() -> None:
    rec = RejectRecord(
        product_id="P0001",
        reason=RejectReason.MISSING_PRICE,
        detail="price element absent",
        raw='{"product_id":"P0001"}',
    )
    assert rec.reason is RejectReason.MISSING_PRICE

    no_id = RejectRecord(reason=RejectReason.MISSING_ID, detail="no id")
    assert no_id.product_id is None

    with pytest.raises(ValidationError):
        RejectRecord(reason=RejectReason.INVALID_PRICE, raw="x" * 2001)

    with pytest.raises(ValidationError):
        RejectRecord(reason="missing_price")  # type: ignore[arg-type]


def test_reject_record_hides_oversized_raw_marker_from_error_views() -> None:
    marker = "TAILMARKER"
    raw = marker + ("x" * 2000) + marker
    assert len(raw) > 2000
    with pytest.raises(ValidationError) as exc_info:
        RejectRecord(reason=RejectReason.MISSING_PRICE, raw=raw)
    err = exc_info.value
    for rendered in (str(err), repr(err), str(err.errors()), err.json()):
        assert marker not in rendered


def test_product_record_repr_omits_url() -> None:
    url = "http://127.0.0.1:8611/product/P0001"
    rec = ProductRecord(**_valid_product_kwargs(url=url))
    assert rec.url == url
    assert url not in repr(rec)
