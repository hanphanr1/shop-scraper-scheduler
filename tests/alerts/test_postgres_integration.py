"""PostgreSQL integration: alert enqueue, dispatch, requeue, and CSV export on a real server.

Skipped unless TEST_POSTGRES_URL is set. Each test runs in its own throwaway schema
(fixture reused read-only from the storage slice); nothing else in the database is touched.
"""

from __future__ import annotations

import random
from datetime import UTC, date, datetime
from pathlib import Path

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
from shop_scraper.alerts.client import ChatClient
from shop_scraper.alerts.dispatch import dispatch_due, requeue_dead
from shop_scraper.alerts.rules import enqueue_alerts
from shop_scraper.clock import FixedClock
from shop_scraper.db.models import Alert
from shop_scraper.export.csv_export import ExportStats, export_all
from shop_scraper.schemas import AlertStatus, StockState

pytestmark = pytest.mark.integration

T0 = datetime(2026, 1, 2, 6, 0, 0, tzinfo=UTC)


def _seed(session: Session) -> list[object]:
    seed_day(
        session,
        date(2026, 1, 1),
        [make_record("P0001", stock=StockState.OUT_OF_STOCK), make_record("P0002")],
    )
    _, _, changes = seed_day(
        session,
        date(2026, 1, 2),
        [make_record("P0001"), make_record("P0002", price_minor=1500)],
    )
    return list(changes)


def test_postgres_enqueue_dispatch_requeue_cycle(pg_session: Session, tmp_path: Path) -> None:
    settings = make_alert_settings(tmp_path)
    clock = FixedClock(start=T0)
    changes = _seed(pg_session)
    assert enqueue_alerts(pg_session, changes, settings, clock) == 2  # type: ignore[arg-type]
    assert enqueue_alerts(pg_session, changes, settings, clock) == 0  # type: ignore[arg-type]
    pg_session.commit()

    chat_app = create_app(CHAT_TOKEN)
    with TestClient(chat_app, base_url=CHAT_BASE_URL) as http:
        wrong = ChatClient(
            http, CHAT_BASE_URL, "999:wrong-token", CHAT_ID, 5.0, allowed_hosts=ALLOWED_HOSTS
        )
        assert dispatch_due(pg_session, wrong, settings, clock, random.Random(1)).dead == 2
        pg_session.commit()
        assert requeue_dead(pg_session, clock) == 2
        pg_session.commit()

        chat = ChatClient(
            http, CHAT_BASE_URL, CHAT_TOKEN, CHAT_ID, 5.0, allowed_hosts=ALLOWED_HOSTS
        )
        assert dispatch_due(pg_session, chat, settings, clock, random.Random(1)).sent == 2
        pg_session.commit()

    statuses = pg_session.scalars(select(Alert.status).order_by(Alert.id)).all()
    assert statuses == [AlertStatus.SENT.value, AlertStatus.SENT.value]
    assert len(chat_app.state.messages) == 2


def test_postgres_export_all_is_idempotent(pg_session: Session, tmp_path: Path) -> None:
    _seed(pg_session)
    pg_session.commit()
    out_dir = tmp_path / "exports"
    first = export_all(pg_session, out_dir)
    assert first == ExportStats(observations_appended=4, changes_appended=4, latest_rows=2)
    snapshot = {p.name: p.read_bytes() for p in out_dir.glob("*.csv")}
    assert export_all(pg_session, out_dir).observations_appended == 0
    assert {p.name: p.read_bytes() for p in out_dir.glob("*.csv")} == snapshot
