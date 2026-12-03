"""Tests for the bundled self-hosted mock chat API."""

from __future__ import annotations

from collections import deque
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from mock_chat.app import create_app
from shop_scraper.clock import FixedClock

TEST_TOKEN = "demo-bot-token-001"


def test_send_message_happy_path_records_and_increments_id() -> None:
    clock = FixedClock(
        start=datetime(2026, 1, 2, 12, 0, 0, tzinfo=UTC),
        step=timedelta(seconds=5),
    )
    app = create_app(TEST_TOKEN, clock=clock)
    assert app.state.messages == []
    assert isinstance(app.state.fail_plan, deque)
    assert len(app.state.fail_plan) == 0
    assert isinstance(app.state.retry_after, int)

    client = TestClient(app)

    resp1 = client.post(
        f"/bot{TEST_TOKEN}/sendMessage",
        json={"chat_id": "alerts-room", "text": "Price drop on Trailhead Merino Beanie"},
    )
    assert resp1.status_code == 200
    body1 = resp1.json()
    assert body1 == {
        "ok": True,
        "result": {
            "message_id": 1,
            "chat": {"id": "alerts-room"},
            "text": "Price drop on Trailhead Merino Beanie",
            "date": int(datetime(2026, 1, 2, 12, 0, 0, tzinfo=UTC).timestamp()),
        },
    }

    resp2 = client.post(
        f"/bot{TEST_TOKEN}/sendMessage",
        json={"chat_id": -100123456, "text": "Back in stock: Alpine Wool Socks"},
    )
    assert resp2.status_code == 200
    body2 = resp2.json()
    assert body2 == {
        "ok": True,
        "result": {
            "message_id": 2,
            "chat": {"id": -100123456},
            "text": "Back in stock: Alpine Wool Socks",
            "date": int(datetime(2026, 1, 2, 12, 0, 5, tzinfo=UTC).timestamp()),
        },
    }

    assert app.state.messages == [body1["result"], body2["result"]]


def test_send_message_default_clock_sets_integer_unix_timestamp() -> None:
    app = create_app(TEST_TOKEN)
    client = TestClient(app)

    resp = client.post(
        f"/bot{TEST_TOKEN}/sendMessage",
        json={"chat_id": "room-1", "text": "hello"},
    )
    assert resp.status_code == 200
    result = resp.json()["result"]
    assert result["message_id"] == 1
    assert isinstance(result["date"], int)
    assert result["date"] > 0
