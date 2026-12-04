"""Changes feed and alerts page (AC25)."""

from __future__ import annotations

from datetime import date

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.orm import Session, sessionmaker
from tests.storage.builders import make_alert, make_record, seed_day

from shop_scraper.config import Settings
from shop_scraper.dashboard.app import create_app
from shop_scraper.schemas import AlertStatus, TriggerOutcome


def _tbody(html: str) -> str:
    start = html.find("<tbody>")
    end = html.find("</tbody>")
    assert start != -1 and end != -1
    return html[start:end]


def test_changes_feed_filters_kind_product_and_text(session: Session, client: TestClient) -> None:
    seed_day(session, date(2026, 1, 1), [make_record("P0001", price_minor=2000)])
    seed_day(
        session,
        date(2026, 1, 2),
        [
            make_record("P0001", price_minor=1500),
            make_record("P0002", title="Cedar Canvas Tent", price_minor=4500),
        ],
    )
    session.commit()

    page = client.get("/changes")
    assert page.status_code == 200
    assert "price_down" in page.text
    assert "new_product" in page.text
    assert "P0001" in page.text
    assert "Cedar Canvas Tent" in page.text

    drops = _tbody(client.get("/changes", params={"kind": "price_down"}).text)
    assert "price_down" in drops
    assert "new_product" not in drops

    tent = _tbody(client.get("/changes", params={"product_id": "P0002"}).text)
    assert "P0002" in tent
    assert "price_down" not in tent

    named = _tbody(client.get("/changes", params={"q": "Cedar"}).text)
    assert "Cedar Canvas Tent" in named
    assert "price_down" not in named

    day = _tbody(client.get("/changes", params={"from": "2026-01-01", "to": "2026-01-01"}).text)
    assert "new_product" in day
    assert "price_down" not in day

    fragment = client.get("/changes", headers={"HX-Request": "true"})
    assert "<!doctype html>" not in fragment.text.lower()
    assert "price_down" in fragment.text


def test_alerts_show_attempts_and_hide_secrets(
    session: Session,
    settings: Settings,
    session_factory: sessionmaker[Session],
) -> None:
    token = "synth-alert-token-abc123"
    _, _, first_changes = seed_day(
        session,
        date(2026, 1, 1),
        [make_record("P0001", price_minor=2000)],
    )
    _, _, second_changes = seed_day(
        session,
        date(2026, 1, 2),
        [make_record("P0001", price_minor=1500)],
    )
    new_change = next(item for item in first_changes if item.kind == "new_product")
    drop = next(item for item in second_changes if item.kind == "price_down")
    make_alert(
        session,
        new_change,
        status=AlertStatus.PENDING,
        attempts=1,
        last_error="queued-for-delivery",
    )
    make_alert(
        session,
        drop,
        status=AlertStatus.DEAD,
        attempts=7,
        last_error=f"chat_status_401 http://user:marker@127.0.0.1/bot{token}/sendMessage",
    )
    session.commit()

    configured = Settings(
        database_url=settings.database_url,
        data_dir=settings.data_dir,
        export_dir=settings.export_dir,
        chat_base_url="http://127.0.0.1:8612",
        chat_bot_token=SecretStr(token),
        chat_id="42",
    )
    app = create_app(configured, session_factory, lambda: TriggerOutcome.STARTED)
    client = TestClient(app, base_url="http://127.0.0.1")

    page = client.get("/alerts")
    assert page.status_code == 200
    assert "pending" in page.text
    assert "dead" in page.text
    assert "queued-for-delivery" in page.text
    assert "chat_status_401" in page.text
    assert ">7<" in page.text
    assert "bot[REDACTED]" in page.text
    assert token not in page.text
    assert "marker" not in page.text
    for value in page.headers.values():
        assert token not in value
        assert "marker" not in value

    dead_only = client.get("/alerts", params={"status": "dead"})
    assert "chat_status_401" in dead_only.text
    assert "queued-for-delivery" not in dead_only.text
    assert ">7<" in dead_only.text
