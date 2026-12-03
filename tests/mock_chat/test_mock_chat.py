"""Tests for the bundled self-hosted mock chat API."""

from __future__ import annotations

import hmac
from collections import deque
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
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


@pytest.mark.parametrize("bad_token", ["", "   "])
def test_create_app_rejects_blank_token(bad_token: str) -> None:
    with pytest.raises(ValueError):
        create_app(bad_token)


@pytest.mark.parametrize(
    "wrong_token",
    [
        "wrong-token",
        f"{TEST_TOKEN}-extra",
        TEST_TOKEN[:-1],
        "non-ascii-tok-é",
    ],
)
def test_send_message_wrong_token_returns_401(wrong_token: str) -> None:
    app = create_app(TEST_TOKEN)
    client = TestClient(app)

    resp = client.post(
        f"/bot{wrong_token}/sendMessage",
        json={"chat_id": "room-1", "text": "hello"},
    )
    assert resp.status_code == 401
    assert resp.json() == {
        "ok": False,
        "error_code": 401,
        "description": "Unauthorized",
    }
    assert app.state.messages == []


def test_token_check_uses_constant_time_compare(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, Any]] = []
    real_compare = hmac.compare_digest

    def spy_compare(left: Any, right: Any) -> bool:
        calls.append((left, right))
        return real_compare(left, right)

    monkeypatch.setattr("mock_chat.app.hmac.compare_digest", spy_compare)

    app = create_app(TEST_TOKEN)
    client = TestClient(app)

    resp_bad = client.post(
        "/botbad-token/sendMessage",
        content=b"not-json",
        headers={"content-type": "text/plain"},
    )
    assert resp_bad.status_code == 401
    assert len(calls) == 1

    resp_ok = client.post(
        f"/bot{TEST_TOKEN}/sendMessage",
        json={"chat_id": "room-1", "text": "ok"},
    )
    assert resp_ok.status_code == 200
    assert len(calls) == 2


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"text": "missing chat id"},
        {"chat_id": None, "text": "null chat id"},
        {"chat_id": "", "text": "empty chat id"},
        {"chat_id": "   ", "text": "blank chat id"},
        {"chat_id": True, "text": "bool chat id"},
        {"chat_id": False, "text": "bool chat id"},
        {"chat_id": 12.5, "text": "float chat id"},
        {"chat_id": ["room"], "text": "list chat id"},
        {"chat_id": {"id": 1}, "text": "dict chat id"},
        {"chat_id": "room-1"},
        {"chat_id": "room-1", "text": None},
        {"chat_id": "room-1", "text": ""},
        {"chat_id": "room-1", "text": "   \t\n  "},
        {"chat_id": "room-1", "text": 12345},
        {"chat_id": "room-1", "text": ["hello"]},
        {"chat_id": "room-1", "text": "x" * 4097},
    ],
)
def test_send_message_invalid_payload_returns_400(payload: dict[str, Any]) -> None:
    app = create_app(TEST_TOKEN)
    client = TestClient(app)

    resp = client.post(f"/bot{TEST_TOKEN}/sendMessage", json=payload)
    assert resp.status_code == 400
    body = resp.json()
    assert body["ok"] is False
    assert body["error_code"] == 400
    assert isinstance(body["description"], str) and body["description"]
    assert app.state.messages == []


@pytest.mark.parametrize(
    "raw_body",
    [
        b"",
        b"not json at all",
        b"{bad json",
        b"\xff\xfe",
        b"[]",
        b'"just a string"',
        b"123",
        b"null",
        b"true",
    ],
)
def test_send_message_non_json_or_non_object_returns_400(raw_body: bytes) -> None:
    app = create_app(TEST_TOKEN)
    client = TestClient(app)

    resp = client.post(
        f"/bot{TEST_TOKEN}/sendMessage",
        content=raw_body,
        headers={"content-type": "application/json"},
    )
    assert resp.status_code == 400
    body = resp.json()
    assert body["ok"] is False
    assert body["error_code"] == 400
    assert app.state.messages == []


def test_send_message_accepts_max_length_4096_and_preserves_id_sequence() -> None:
    app = create_app(TEST_TOKEN)
    client = TestClient(app)

    # Invalid request first should not consume message_id 1.
    bad = client.post(f"/bot{TEST_TOKEN}/sendMessage", json={"chat_id": "room-1", "text": ""})
    assert bad.status_code == 400

    max_text = "a" * 4096
    ok = client.post(f"/bot{TEST_TOKEN}/sendMessage", json={"chat_id": "room-1", "text": max_text})
    assert ok.status_code == 200
    result = ok.json()["result"]
    assert result["message_id"] == 1
    assert result["text"] == max_text
    assert len(app.state.messages) == 1
