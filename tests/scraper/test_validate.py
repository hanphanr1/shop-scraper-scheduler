"""Tests for item validation, URL resolution, same-origin checks, and duplicates (AC7)."""

from __future__ import annotations

from pathlib import Path

import pytest

from shop_scraper.schemas import RawItem, RejectReason, StockState
from shop_scraper.scraper.parse import parse_catalogue
from shop_scraper.scraper.validate import validate_items

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "catalogue"
TARGET_URL = "http://127.0.0.1:8611/"


def _make_item(**overrides: str | None) -> RawItem:
    defaults: dict[str, str | None] = {
        "product_id": "P0001",
        "title": "Trailhead Merino Beanie",
        "brand": "Northwind Gear",
        "price_text": "€19.99",
        "stock_text": "In stock",
        "href": "/product/P0001",
    }
    defaults.update(overrides)
    return RawItem(**defaults)


def test_validate_day0_fixture_all_valid() -> None:
    html = (FIXTURES_DIR / "day0_full.html").read_text(encoding="utf-8")
    parsed = parse_catalogue(html, TARGET_URL)
    records, rejects = validate_items(parsed.items, TARGET_URL)
    assert len(records) == 52
    assert rejects == []
    assert records[0].product_id == "P0001"
    assert records[0].price_minor == 1895
    assert records[0].currency == "EUR"
    assert records[0].stock is StockState.IN_STOCK
    assert records[0].url == "http://127.0.0.1:8611/product/P0001"


def test_validate_missing_price_fixture() -> None:
    html = (FIXTURES_DIR / "missing_price.html").read_text(encoding="utf-8")
    parsed = parse_catalogue(html, TARGET_URL)
    records, rejects = validate_items(parsed.items, TARGET_URL)
    assert len(records) == 51
    assert len(rejects) == 1
    assert rejects[0].product_id == "P0029"
    assert rejects[0].reason is RejectReason.MISSING_PRICE


def test_validate_duplicates_fixture() -> None:
    html = (FIXTURES_DIR / "duplicates.html").read_text(encoding="utf-8")
    parsed = parse_catalogue(html, TARGET_URL)
    records, rejects = validate_items(parsed.items, TARGET_URL)
    assert len(records) == 5
    assert [rec.product_id for rec in records] == ["P0001", "P0002", "P0003", "P0004", "P0005"]
    by_id = {rec.product_id: rec for rec in records}
    assert by_id["P0002"].price_minor == 4799
    assert len(rejects) == 1
    assert rejects[0].product_id == "P0002"
    assert rejects[0].reason is RejectReason.DUPLICATE_CONFLICT


@pytest.mark.parametrize(
    ("stock_text", "expected"),
    [
        ("In stock", StockState.IN_STOCK),
        ("  in stock  ", StockState.IN_STOCK),
        ("Out of stock", StockState.OUT_OF_STOCK),
        ("Only 1 left", StockState.LOW_STOCK),
        ("Only 14 left", StockState.LOW_STOCK),
    ],
)
def test_validate_stock_variants(stock_text: str, expected: StockState) -> None:
    records, rejects = validate_items([_make_item(stock_text=stock_text)], TARGET_URL)
    assert rejects == []
    assert len(records) == 1
    assert records[0].stock is expected


@pytest.mark.parametrize(
    ("overrides", "expected_reason"),
    [
        ({"product_id": None}, RejectReason.MISSING_ID),
        ({"product_id": "   "}, RejectReason.MISSING_ID),
        ({"product_id": "bad id!"}, RejectReason.MISSING_ID),
        ({"product_id": "A" * 65}, RejectReason.MISSING_ID),
        ({"title": None}, RejectReason.MISSING_TITLE),
        ({"title": "   "}, RejectReason.MISSING_TITLE),
        ({"title": "T" * 201}, RejectReason.MISSING_TITLE),
        ({"brand": None}, RejectReason.MISSING_BRAND),
        ({"brand": "   "}, RejectReason.MISSING_BRAND),
        ({"brand": "B" * 101}, RejectReason.MISSING_BRAND),
        ({"price_text": None}, RejectReason.MISSING_PRICE),
        ({"price_text": "   "}, RejectReason.MISSING_PRICE),
        ({"price_text": "€0.00"}, RejectReason.INVALID_PRICE),
        ({"price_text": "-€12.00"}, RejectReason.INVALID_PRICE),
        ({"price_text": "free"}, RejectReason.INVALID_PRICE),
        ({"stock_text": None}, RejectReason.UNKNOWN_STOCK),
        ({"stock_text": "Available"}, RejectReason.UNKNOWN_STOCK),
        ({"stock_text": "Only 0 left"}, RejectReason.UNKNOWN_STOCK),
        ({"stock_text": "Only ٥ left"}, RejectReason.UNKNOWN_STOCK),
        ({"stock_text": "Only " + "9" * 20 + " left"}, RejectReason.UNKNOWN_STOCK),
        ({"href": None}, RejectReason.INVALID_URL),
        ({"href": "   "}, RejectReason.INVALID_URL),
        ({"href": "javascript:alert(1)"}, RejectReason.INVALID_URL),
        ({"href": "https://other.test/product/P0001"}, RejectReason.INVALID_URL),
        ({"href": "http://127.0.0.1:9999/product/P0001"}, RejectReason.INVALID_URL),
        ({"href": "//other.test/product/P0001"}, RejectReason.INVALID_URL),
        ({"href": "http://user:pass@127.0.0.1:8611/product/P0001"}, RejectReason.INVALID_URL),
        (
            {"href": "http://user:pass@127.0.0.1" + "\uff0f" + "product/P0001"},
            RejectReason.INVALID_URL,
        ),
        ({"href": "/product/" + "a" * 2000}, RejectReason.INVALID_URL),
    ],
)
def test_validate_reject_reasons(
    overrides: dict[str, str | None],
    expected_reason: RejectReason,
) -> None:
    records, rejects = validate_items([_make_item(**overrides)], TARGET_URL)
    assert records == []
    assert len(rejects) == 1
    assert rejects[0].reason is expected_reason


def test_validate_same_origin_default_port_normalization() -> None:
    item = _make_item(href="http://127.0.0.1:80/product/P0001")
    records, rejects = validate_items([item], "http://127.0.0.1/")
    assert rejects == []
    assert len(records) == 1
    assert records[0].url == "http://127.0.0.1:80/product/P0001"


def test_validate_rejects_bad_target_url_without_leaking_credentials() -> None:
    marker = "secret-validate-marker-882"
    malformed = "http://user:secret-validate-marker-882@127.0.0.1" + "\uff0f" + "path"
    with pytest.raises(ValueError, match="^invalid URL$") as exc_info:
        validate_items([], malformed)
    assert marker not in str(exc_info.value)
    assert exc_info.value.__cause__ is None

    cred_url = "http://user:secret-validate-marker-882@127.0.0.1:8611/"
    with pytest.raises(ValueError, match="embedded credentials") as cred_exc:
        validate_items([], cred_url)
    assert marker not in str(cred_exc.value)


def test_validate_sanitizes_secret_in_rejected_item_href() -> None:
    marker = "secret-item-marker-449"
    bad_href = (
        "http://user:secret-item-marker-449@127.0.0.1" + "\uff0f" + "botsecret-item-marker-449/item"
    )
    item = _make_item(href=bad_href)
    records, rejects = validate_items([item], TARGET_URL)
    assert records == []
    assert len(rejects) == 1
    assert rejects[0].reason is RejectReason.INVALID_URL
    assert marker not in rejects[0].detail
    assert marker not in rejects[0].raw


def test_validate_credential_marker_never_appears_in_product_or_reject_fields() -> None:
    marker = "synth-cred-marker-9988"
    cases = [
        _make_item(
            product_id="P0101",
            href="http://user:synth-cred-marker-9988@127.0.0.1:8611/product/P0101",
        ),
        _make_item(
            product_id="P0102",
            href="http://user:synth-cred-marker-9988@127.0.0.1" + "\uff0f" + "product/P0102",
        ),
        _make_item(
            product_id="P0103",
            price_text=None,
            href="http://user:synth-cred-marker-9988@127.0.0.1:8611/p?token=synth-cred-marker-9988",
        ),
        _make_item(
            product_id="P0104",
            price_text=None,
            href="/product/P0104?api_key=synth-cred-marker-9988#frag",
        ),
        _make_item(
            product_id="http://user:synth-cred-marker-9988@127.0.0.1:8611/?k=synth-cred-marker-9988",
        ),
        _make_item(
            product_id="P0105",
            href="/product/P0105?token=synth-cred-marker-9988",
        ),
        _make_item(
            product_id="P0106",
            href="/botsynth-cred-marker-9988/product/P0106",
        ),
    ]

    records, rejects = validate_items(cases, TARGET_URL)
    assert [rec.product_id for rec in records] == ["P0105"]
    assert records[0].url == "http://127.0.0.1:8611/product/P0105"
    assert len(rejects) == 6

    for rec in records:
        for field_val in rec.model_dump().values():
            assert marker not in str(field_val)
        assert marker not in repr(rec)

    for rej in rejects:
        assert marker not in (rej.product_id or "")
        assert marker not in rej.detail
        assert marker not in rej.raw
        assert marker not in repr(rej)

    missing_id_rejects = [r for r in rejects if r.reason is RejectReason.MISSING_ID]
    assert len(missing_id_rejects) == 1
    assert missing_id_rejects[0].product_id is None


def test_validate_reject_caps_unbounded_page_text_and_strips_whitespace() -> None:
    huge_blob = "   " + ("<html><body>unbounded page text</body></html>\n" * 400) + "   "
    item = _make_item(
        product_id="P0201",
        title=huge_blob,
        brand=huge_blob,
        price_text=huge_blob,
        stock_text=huge_blob,
        href="/product/P0201?" + ("q=" + "x" * 2000),
    )

    records, rejects = validate_items([item], TARGET_URL)
    assert records == []
    assert len(rejects) == 1
    rej = rejects[0]
    assert rej.reason is RejectReason.MISSING_TITLE
    assert len(rej.detail) <= 200
    assert len(rej.raw) <= 1000
    assert "\n" not in rej.detail
    assert "\n" not in rej.raw
    assert "?q=" not in rej.raw


def test_validate_redacts_credential_patterns_in_accepted_and_rejected_display_fields() -> None:
    marker = "synth-disp-marker-881"
    accepted_cases = [
        _make_item(
            product_id="P0301",
            title="Beanie http://user:synth-disp-marker-881@127.0.0.1:8611/x",
        ),
        _make_item(
            product_id="P0302",
            title="Beanie user:synth-disp-marker-881@127.0.0.1",
        ),
        _make_item(
            product_id="P0303",
            title="Beanie token=synth-disp-marker-881",
        ),
        _make_item(
            product_id="P0304",
            brand="Northwind api_key=synth-disp-marker-881",
        ),
        _make_item(
            product_id="P0305",
            brand="Northwind password=synth-disp-marker-881 secret=synth-disp-marker-881",
        ),
        _make_item(
            product_id="P0306",
            title="Beanie Bearer synth-disp-marker-881",
        ),
        _make_item(
            product_id="P0308",
            title="Beanie api_key: synth-disp-marker-881",
        ),
        _make_item(
            product_id="P0309",
            title="Note: trail ready",
        ),
    ]
    rejected_case = _make_item(
        product_id="P0307",
        price_text=None,
        title="Item api_key: synth-disp-marker-881",
        brand="Brand user:synth-disp-marker-881@127.0.0.1",
    )

    records, rejects = validate_items([*accepted_cases, rejected_case], TARGET_URL)
    assert len(records) == len(accepted_cases)
    assert len(rejects) == 1
    assert rejects[0].reason is RejectReason.MISSING_PRICE

    for rec in records:
        for field_val in rec.model_dump().values():
            assert marker not in str(field_val)
        assert marker not in repr(rec)
    by_id = {rec.product_id: rec for rec in records}
    assert "[REDACTED]" in by_id["P0308"].title
    assert by_id["P0309"].title == "Note: trail ready"

    assert marker not in (rejects[0].product_id or "")
    assert marker not in rejects[0].detail
    assert marker not in rejects[0].raw
    assert marker not in repr(rejects[0])
