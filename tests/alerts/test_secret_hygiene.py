"""AC30: the chat token never reaches logs, stored rows, exception text, results, or CSVs."""

from __future__ import annotations

import logging
import pickle
import random
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session
from tests.alerts.conftest import (
    ALLOWED_HOSTS,
    CHAT_BASE_URL,
    CHAT_ID,
    CHAT_TOKEN,
    make_alert_settings,
)
from tests.storage.builders import make_record, seed_day

from mock_chat.app import create_app
from shop_scraper.alerts.client import ChatClient, SendResult
from shop_scraper.alerts.dispatch import dispatch_due, requeue_dead
from shop_scraper.alerts.rules import enqueue_alerts
from shop_scraper.clock import FixedClock
from shop_scraper.db.models import Base
from shop_scraper.export.csv_export import export_all
from shop_scraper.schemas import StockState

T0 = datetime(2026, 1, 2, 6, 0, 0, tzinfo=UTC)


def _leaky_transport(exc_type: type[httpx.TransportError]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc_type(f"request to {request.url} failed ({CHAT_TOKEN})", request=request)

    return httpx.Client(transport=httpx.MockTransport(handler))


class _RaisingSender:
    def send(self, text: str) -> SendResult:
        raise RuntimeError(f"unexpected failure for /bot{CHAT_TOKEN}/sendMessage")


def _all_stored_values(session: Session) -> list[str]:
    values: list[str] = []
    for table in Base.metadata.sorted_tables:
        for row in session.execute(select(table)).all():
            values.extend(str(v) for v in row)
    return values


def test_token_never_leaks_across_alert_pipeline(
    tmp_path: Path, session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="httpx")
    caplog.set_level(logging.DEBUG, logger="httpcore")
    settings = make_alert_settings(tmp_path, alert_max_attempts=2)
    clock = FixedClock(start=T0)
    rng = random.Random(3)

    products = [f"P{n:04d}" for n in range(1, 7)]
    seed_day(
        session,
        date(2026, 1, 1),
        [make_record(pid, stock=StockState.OUT_OF_STOCK) for pid in products],
    )
    _, _, changes = seed_day(
        session,
        date(2026, 1, 2),
        [make_record(pid, stock=StockState.IN_STOCK) for pid in products],
    )
    assert enqueue_alerts(session, changes, settings, clock) == len(products)

    chat_app = create_app(CHAT_TOKEN)
    with TestClient(chat_app, base_url=CHAT_BASE_URL) as chat_http:
        senders: list[object] = [
            ChatClient(
                _leaky_transport(httpx.ConnectError),
                CHAT_BASE_URL,
                CHAT_TOKEN,
                CHAT_ID,
                1,
                allowed_hosts=ALLOWED_HOSTS,
            ),
            ChatClient(
                _leaky_transport(httpx.ReadTimeout),
                CHAT_BASE_URL,
                CHAT_TOKEN,
                CHAT_ID,
                1,
                allowed_hosts=ALLOWED_HOSTS,
            ),
            _RaisingSender(),
            ChatClient(
                chat_http, CHAT_BASE_URL, "999:wrong-token", CHAT_ID, 1, allowed_hosts=ALLOWED_HOSTS
            ),
        ]
        chat_app.state.fail_plan.extend([503, 429, 500])
        senders.append(
            ChatClient(
                chat_http, CHAT_BASE_URL, CHAT_TOKEN, CHAT_ID, 1, allowed_hosts=ALLOWED_HOSTS
            )
        )

        for sender in senders:
            for _ in range(3):
                dispatch_due(session, sender, settings, clock, rng)  # type: ignore[arg-type]
                clock.advance(120)
            requeue_dead(session, clock)
        dispatch_due(session, senders[-1], settings, clock, rng)  # type: ignore[arg-type]
        session.commit()

        for sender in senders:
            assert CHAT_TOKEN not in repr(sender)
            assert CHAT_TOKEN not in str(sender)
        with pytest.raises(TypeError) as pickle_exc:
            pickle.dumps(senders[-1])
        assert CHAT_TOKEN not in str(pickle_exc.value)

    assert len(chat_app.state.messages) == len(products)
    stored = _all_stored_values(session)
    assert stored
    assert not [value for value in stored if CHAT_TOKEN in value or "/bot" in value]

    export_dir = tmp_path / "exports"
    export_all(session, export_dir)
    for csv_path in sorted(export_dir.glob("*.csv")):
        assert CHAT_TOKEN.encode() not in csv_path.read_bytes()

    assert "/bot[REDACTED]/sendMessage" in caplog.text
    assert CHAT_TOKEN not in caplog.text
    for record in caplog.records:
        assert CHAT_TOKEN not in record.getMessage()

    assert CHAT_TOKEN not in repr(settings)
    assert CHAT_TOKEN not in str(settings)
    assert CHAT_TOKEN not in settings.model_dump_json()


def test_constructor_and_send_errors_never_contain_token() -> None:
    http = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200)))
    for bad_url in (f"http://{CHAT_TOKEN}@127.0.0.1:8612", f"http://127.0.0.1:8612?t={CHAT_TOKEN}"):
        with pytest.raises(ValueError) as url_exc:
            ChatClient(http, bad_url, CHAT_TOKEN, CHAT_ID, 1, allowed_hosts=ALLOWED_HOSTS)
        assert CHAT_TOKEN not in str(url_exc.value)
        assert url_exc.value.__cause__ is None
        assert url_exc.value.__context__ is None or CHAT_TOKEN not in str(url_exc.value.__context__)

    with pytest.raises(ValueError) as token_exc:
        ChatClient(http, CHAT_BASE_URL, CHAT_TOKEN + "/x", CHAT_ID, 1, allowed_hosts=ALLOWED_HOSTS)
    assert CHAT_TOKEN not in str(token_exc.value)


def test_dispatch_logs_are_redacted_through_configured_handlers(
    tmp_path: Path, session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    settings = make_alert_settings(tmp_path, alert_max_attempts=1)
    clock = FixedClock(start=T0 - timedelta(days=1))
    seed_day(session, date(2026, 1, 1), [make_record("P0001", stock=StockState.OUT_OF_STOCK)])
    _, _, changes = seed_day(session, date(2026, 1, 2), [make_record("P0001")])
    enqueue_alerts(session, changes, settings, clock)

    sender = ChatClient(
        _leaky_transport(httpx.ConnectError),
        CHAT_BASE_URL,
        CHAT_TOKEN,
        CHAT_ID,
        1,
        allowed_hosts=ALLOWED_HOSTS,
    )
    stats = dispatch_due(session, sender, settings, clock, random.Random(1))
    assert stats.dead == 1
    assert "connection_error" in caplog.text
    assert CHAT_TOKEN not in caplog.text
