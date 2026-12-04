"""Tests for alert selection rules, enqueueing, and message formatting (SPEC 10.2, AC18)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from tests.alerts.conftest import CHAT_TOKEN, make_alert_settings
from tests.storage.builders import make_record, seed_day

from shop_scraper.alerts.rules import (
    MAX_MESSAGE_LENGTH,
    enqueue_alerts,
    format_message,
    select_alertable,
)
from shop_scraper.clock import FixedClock
from shop_scraper.config import ConfigError, Settings, load_settings
from shop_scraper.db.models import Alert, Change, Product
from shop_scraper.schemas import AlertStatus, ChangeKind, StockState

TARGET_URL = "http://127.0.0.1:8611/"


def _change(kind: ChangeKind, pct_bp: int | None = None, change_id: int = 1) -> Change:
    return Change(id=change_id, product_id="P0001", kind=kind.value, pct_change_bp=pct_bp)


@pytest.mark.parametrize(
    ("drop_pct", "pct_bp", "expected"),
    [
        (10.0, -999, False),
        (10.0, -1000, True),
        (10.0, -1001, True),
        (10.0, -5000, True),
        (12.5, -1249, False),
        (12.5, -1250, True),
        (0.1, -10, True),
        (0.1, -9, False),
        (None, -9000, False),
    ],
)
def test_price_drop_threshold_boundaries(
    tmp_path: Path, drop_pct: float | None, pct_bp: int, expected: bool
) -> None:
    settings = make_alert_settings(tmp_path, alert_price_drop_pct=drop_pct)
    change = _change(ChangeKind.PRICE_DOWN, pct_bp)
    assert (select_alertable([change], settings) == [change]) is expected


@pytest.mark.parametrize(
    ("rise_pct", "pct_bp", "expected"),
    [
        (None, 9000, False),
        (5.0, 499, False),
        (5.0, 500, True),
        (5.0, 501, True),
    ],
)
def test_price_rise_threshold_boundaries(
    tmp_path: Path, rise_pct: float | None, pct_bp: int, expected: bool
) -> None:
    settings = make_alert_settings(tmp_path, alert_price_rise_pct=rise_pct)
    change = _change(ChangeKind.PRICE_UP, pct_bp)
    assert (select_alertable([change], settings) == [change]) is expected


def test_price_change_without_pct_is_never_selected(tmp_path: Path) -> None:
    settings = make_alert_settings(tmp_path, alert_price_rise_pct=1.0)
    changes = [_change(ChangeKind.PRICE_DOWN, None), _change(ChangeKind.PRICE_UP, None, 2)]
    assert select_alertable(changes, settings) == []


def test_default_kinds_select_back_in_stock_only(alert_settings: Settings) -> None:
    changes = [
        _change(ChangeKind.NEW_PRODUCT, change_id=1),
        _change(ChangeKind.OUT_OF_STOCK, change_id=2),
        _change(ChangeKind.BACK_IN_STOCK, change_id=3),
        _change(ChangeKind.REMOVED_PRODUCT, change_id=4),
        _change(ChangeKind.PRICE_UP, 2000, change_id=5),
    ]
    assert [c.id for c in select_alertable(changes, alert_settings)] == [3]


def test_configured_kinds_list_and_order_preserved(tmp_path: Path) -> None:
    settings = make_alert_settings(tmp_path, alert_kinds="removed_product,new_product,out_of_stock")
    changes = [
        _change(ChangeKind.REMOVED_PRODUCT, change_id=9),
        _change(ChangeKind.BACK_IN_STOCK, change_id=2),
        _change(ChangeKind.NEW_PRODUCT, change_id=4),
        _change(ChangeKind.PRICE_DOWN, -1500, change_id=3),
        _change(ChangeKind.OUT_OF_STOCK, change_id=7),
    ]
    assert [c.id for c in select_alertable(changes, settings)] == [9, 4, 3, 7]


def test_disabled_configuration_selects_and_enqueues_nothing(
    settings: Settings, session: Session
) -> None:
    assert settings.alerts_enabled is False
    clock = FixedClock(start=datetime(2026, 1, 1, tzinfo=UTC), step=timedelta(seconds=1))
    seed_day(session, date(2026, 1, 1), [make_record("P0001", stock=StockState.OUT_OF_STOCK)])
    _, _, changes = seed_day(
        session,
        date(2026, 1, 2),
        [make_record("P0001", price_minor=100, stock=StockState.IN_STOCK)],
    )
    assert {c.kind for c in changes} == {"price_down", "back_in_stock"}
    assert select_alertable(changes, settings) == []
    assert enqueue_alerts(session, changes, settings, clock) == 0
    assert session.scalars(select(Alert)).all() == []


@pytest.mark.parametrize("missing", ["chat_base_url", "chat_bot_token", "chat_id"])
def test_any_missing_chat_setting_disables_alerts(tmp_path: Path, missing: str) -> None:
    settings = make_alert_settings(tmp_path, **{missing: None})
    assert select_alertable([_change(ChangeKind.BACK_IN_STOCK)], settings) == []


def test_chat_host_outside_allowlist_is_configuration_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCRAPER_CHAT_BASE_URL", "http://chat.example.com:8612")
    monkeypatch.setenv("SCRAPER_CHAT_BOT_TOKEN", CHAT_TOKEN)
    monkeypatch.setenv("SCRAPER_CHAT_ID", "1")
    with pytest.raises(ConfigError) as exc_info:
        load_settings()
    assert "allowed_chat_hosts" in str(exc_info.value)
    assert CHAT_TOKEN not in str(exc_info.value)


def test_enqueue_inserts_pending_alerts_once_per_change(
    alert_settings: Settings, session: Session
) -> None:
    clock = FixedClock(start=datetime(2026, 1, 2, 6, 0, tzinfo=UTC), step=timedelta(seconds=1))
    seed_day(
        session,
        date(2026, 1, 1),
        [
            make_record("P0001", price_minor=2000, stock=StockState.OUT_OF_STOCK),
            make_record("P0002", price_minor=1000),
        ],
    )
    _, _, changes = seed_day(
        session,
        date(2026, 1, 2),
        [
            make_record("P0001", price_minor=1700, stock=StockState.IN_STOCK),
            make_record("P0002", price_minor=950),
        ],
    )
    # P0001: price_down -15% and back_in_stock; P0002: price_down -5% (below threshold).
    assert enqueue_alerts(session, changes, alert_settings, clock) == 2
    alerts = session.scalars(select(Alert).order_by(Alert.id)).all()
    assert len(alerts) == 2
    alerted_kinds = sorted(a.change.kind for a in alerts)
    assert alerted_kinds == ["back_in_stock", "price_down"]
    for alert in alerts:
        assert alert.status == AlertStatus.PENDING.value
        assert alert.attempts == 0
        assert alert.next_attempt_at <= clock.now()
        assert alert.last_error is None
        assert alert.message_id is None

    # Re-enqueueing the same changes never creates a second alert.
    assert enqueue_alerts(session, changes, alert_settings, clock) == 0
    assert len(session.scalars(select(Alert)).all()) == 2


def _product(**overrides: object) -> Product:
    values: dict[str, object] = {
        "product_id": "P0001",
        "title": "Trailhead Merino Beanie",
        "brand": "Northwind Gear",
        "url": "http://127.0.0.1:8611/product/P0001",
        "currency": "EUR",
        "first_seen_day": date(2026, 1, 1),
        "last_seen_day": date(2026, 1, 2),
        "active": True,
        "latest_price_minor": 1699,
        "latest_stock": "in_stock",
    }
    values.update(overrides)
    return Product(**values)


def test_format_price_drop_matches_spec_example() -> None:
    change = Change(
        product_id="P0001",
        kind="price_down",
        old_price_minor=1999,
        new_price_minor=1699,
        pct_change_bp=-1501,
    )
    assert format_message(change, _product(), TARGET_URL) == (
        "Price drop: Trailhead Merino Beanie (Northwind Gear) 19.99 → 16.99 EUR (-15.0%) "
        "http://127.0.0.1:8611/product/P0001"
    )


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (
            Change(kind="price_up", old_price_minor=1000, new_price_minor=1125, pct_change_bp=1250),
            "Price rise: Trailhead Merino Beanie (Northwind Gear) 10.00 → 11.25 EUR (+12.5%) ",
        ),
        (
            Change(kind="back_in_stock", old_stock="out_of_stock", new_stock="low_stock"),
            "Back in stock: Trailhead Merino Beanie (Northwind Gear) 16.99 EUR ",
        ),
        (
            Change(kind="out_of_stock", old_stock="in_stock", new_stock="out_of_stock"),
            "Out of stock: Trailhead Merino Beanie (Northwind Gear) ",
        ),
        (
            Change(kind="new_product", new_price_minor=2500, new_stock="in_stock"),
            "New product: Trailhead Merino Beanie (Northwind Gear) 25.00 EUR ",
        ),
        (
            Change(kind="removed_product"),
            "Removed: Trailhead Merino Beanie (Northwind Gear) ",
        ),
    ],
)
def test_format_message_per_kind(change: Change, expected: str) -> None:
    change.product_id = "P0001"
    assert format_message(change, _product(), TARGET_URL) == (
        expected + "http://127.0.0.1:8611/product/P0001"
    )


def test_format_message_resolves_relative_product_url_against_target() -> None:
    change = Change(product_id="P0001", kind="removed_product")
    message = format_message(change, _product(url="/product/P0001"), TARGET_URL)
    assert message.endswith(" http://127.0.0.1:8611/product/P0001")


def test_format_message_collapses_whitespace_in_text_fields() -> None:
    change = Change(product_id="P0001", kind="removed_product")
    product = _product(title="Trailhead\nMerino\t\tBeanie", brand="  Northwind   Gear ")
    assert format_message(change, product, TARGET_URL).startswith(
        "Removed: Trailhead Merino Beanie (Northwind Gear) http"
    )


def test_format_message_truncates_to_chat_limit() -> None:
    change = Change(product_id="P0001", kind="removed_product")
    message = format_message(change, _product(title="Beanie " * 1000), TARGET_URL)
    assert len(message) == MAX_MESSAGE_LENGTH == 4096
    assert message.startswith("Removed: Beanie Beanie")
    assert message.endswith("… http://127.0.0.1:8611/product/P0001")


def test_format_message_hard_cuts_when_url_alone_is_too_long() -> None:
    change = Change(product_id="P0001", kind="removed_product")
    long_url = "http://127.0.0.1:8611/product/P0001?" + "q" * 5000
    message = format_message(change, _product(url=long_url), TARGET_URL)
    assert len(message) == MAX_MESSAGE_LENGTH
    assert message.endswith("…")
