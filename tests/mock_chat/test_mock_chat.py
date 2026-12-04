"""Tests for the bundled self-hosted mock chat API."""

from __future__ import annotations

import hmac
import io
import logging
from collections import deque
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient

from mock_chat.app import create_app, run_server
from shop_scraper.clock import FixedClock
from shop_scraper.localserver import serve_in_thread
from shop_scraper.logging_setup import configure_logging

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

    assert client.get(f"/bot{TEST_TOKEN}/getMe").status_code == 200
    assert len(calls) == 3

    assert client.get(f"/bot{TEST_TOKEN}/messages").status_code == 200
    assert len(calls) == 4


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


def test_fail_plan_consumes_codes_in_order_and_returns_retry_after_on_429() -> None:
    app = create_app(TEST_TOKEN)
    app.state.retry_after = 7
    app.state.fail_plan.extend([503, 500, 429])
    client = TestClient(app)

    # Wrong token must not consume fail_plan.
    unauth = client.post(
        "/botwrong/sendMessage",
        json={"chat_id": "room-1", "text": "hello"},
    )
    assert unauth.status_code == 401
    assert list(app.state.fail_plan) == [503, 500, 429]

    r1 = client.post(
        f"/bot{TEST_TOKEN}/sendMessage",
        json={"chat_id": "room-1", "text": "attempt 1"},
    )
    assert r1.status_code == 503
    assert r1.json() == {
        "ok": False,
        "error_code": 503,
        "description": "Service Unavailable",
    }

    r2 = client.post(
        f"/bot{TEST_TOKEN}/sendMessage",
        json={"chat_id": "room-1", "text": "attempt 2"},
    )
    assert r2.status_code == 500
    assert r2.json() == {
        "ok": False,
        "error_code": 500,
        "description": "Internal Server Error",
    }

    r3 = client.post(
        f"/bot{TEST_TOKEN}/sendMessage",
        json={"chat_id": "room-1", "text": "attempt 3"},
    )
    assert r3.status_code == 429
    assert r3.headers["retry-after"] == "7"
    assert r3.json() == {
        "ok": False,
        "error_code": 429,
        "description": "Too Many Requests",
        "parameters": {"retry_after": 7},
    }

    assert app.state.messages == []
    assert len(app.state.fail_plan) == 0

    r4 = client.post(
        f"/bot{TEST_TOKEN}/sendMessage",
        json={"chat_id": "room-1", "text": "attempt 4"},
    )
    assert r4.status_code == 200
    assert r4.json()["result"]["message_id"] == 1
    assert len(app.state.messages) == 1


def test_fail_plan_works_when_reassigned_as_new_deque() -> None:
    app = create_app(TEST_TOKEN)
    app.state.fail_plan = deque([429])
    app.state.retry_after = 3
    client = TestClient(app)

    resp = client.post(
        f"/bot{TEST_TOKEN}/sendMessage",
        json={"chat_id": "room-1", "text": "hello"},
    )
    assert resp.status_code == 429
    assert resp.json()["parameters"] == {"retry_after": 3}


def test_get_me_returns_fictional_identity_and_enforces_token() -> None:
    app = create_app(TEST_TOKEN)
    app.state.fail_plan.append(503)
    client = TestClient(app)

    bad = client.get("/botwrong-token/getMe")
    assert bad.status_code == 401
    assert bad.json() == {
        "ok": False,
        "error_code": 401,
        "description": "Unauthorized",
    }

    ok = client.get(f"/bot{TEST_TOKEN}/getMe")
    assert ok.status_code == 200
    body = ok.json()
    assert body["ok"] is True
    result = body["result"]
    assert isinstance(result["id"], int)
    assert result["is_bot"] is True
    assert isinstance(result["first_name"], str) and result["first_name"]
    assert isinstance(result["username"], str) and result["username"]
    # getMe must not consume fail_plan.
    assert list(app.state.fail_plan) == [503]


def test_messages_endpoint_lists_recorded_messages_and_enforces_token() -> None:
    app = create_app(TEST_TOKEN)
    client = TestClient(app)

    bad = client.get("/botwrong-token/messages")
    assert bad.status_code == 401
    assert bad.json() == {
        "ok": False,
        "error_code": 401,
        "description": "Unauthorized",
    }

    empty = client.get(f"/bot{TEST_TOKEN}/messages")
    assert empty.status_code == 200
    assert empty.json() == {"ok": True, "result": []}

    sent1 = client.post(
        f"/bot{TEST_TOKEN}/sendMessage",
        json={"chat_id": "room-1", "text": "first"},
    ).json()["result"]
    sent2 = client.post(
        f"/bot{TEST_TOKEN}/sendMessage",
        json={"chat_id": "room-2", "text": "second"},
    ).json()["result"]

    listed1 = client.get(f"/bot{TEST_TOKEN}/messages")
    listed2 = client.get(f"/bot{TEST_TOKEN}/messages")
    assert listed1.status_code == 200
    assert listed1.json() == {"ok": True, "result": [sent1, sent2]}
    assert listed2.json() == listed1.json()


def test_healthz_returns_ok_without_token() -> None:
    app = create_app(TEST_TOKEN)
    client = TestClient(app)

    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_app_emits_no_path_or_token_logs_across_all_routes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_token = "synth-chat-secret-998877"
    wrong_token = "synth-wrong-secret-112233"
    app = create_app(secret_token)
    app.state.fail_plan.extend([503, 429])
    client = TestClient(app)

    with caplog.at_level(logging.DEBUG):
        assert client.get("/healthz").status_code == 200
        assert client.get(f"/bot{secret_token}/getMe").status_code == 200
        assert client.get(f"/bot{wrong_token}/getMe").status_code == 401
        assert client.get(f"/bot{secret_token}/messages").status_code == 200
        assert client.get(f"/bot{wrong_token}/messages").status_code == 401
        assert (
            client.post(
                f"/bot{secret_token}/sendMessage",
                json={"chat_id": "room-1", "text": "fault 503"},
            ).status_code
            == 503
        )
        assert (
            client.post(
                f"/bot{secret_token}/sendMessage",
                json={"chat_id": "room-1", "text": "fault 429"},
            ).status_code
            == 429
        )
        assert (
            client.post(
                f"/bot{secret_token}/sendMessage",
                json={"chat_id": "room-1", "text": "ok message"},
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/bot{secret_token}/sendMessage",
                content=b"{bad",
                headers={"content-type": "application/json"},
            ).status_code
            == 400
        )
        assert (
            client.post(
                f"/bot{wrong_token}/sendMessage",
                json={"chat_id": "room-1", "text": "unauth"},
            ).status_code
            == 401
        )
        assert client.get(f"/bot{secret_token}/unknown").status_code == 404

    app_records = [
        record for record in caplog.records if not record.name.startswith(("httpx", "httpcore"))
    ]
    for record in app_records:
        msg = record.getMessage()
        assert secret_token not in msg
        assert wrong_token not in msg
        assert "/bot" not in msg


def test_configured_logging_hides_token_over_loopback_server(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_token = "123456:ABC-DEF_loopback-445566"
    wrong_token = "654321:XYZ-wrong-778899"
    configure_logging("INFO")

    app = create_app(secret_token)
    with (
        caplog.at_level(logging.INFO),
        serve_in_thread(app, host="127.0.0.1", port=0) as base_url,
        httpx.Client(base_url=base_url, timeout=5.0) as client,
    ):
        assert client.get("/healthz").status_code == 200
        assert client.get(f"/bot{secret_token}/getMe").status_code == 200
        assert client.get(f"/bot{wrong_token}/getMe").status_code == 401
        sent = client.post(
            f"/bot{secret_token}/sendMessage",
            json={"chat_id": "ops", "text": "loopback alert"},
        )
        assert sent.status_code == 200
        listed = client.get(f"/bot{secret_token}/messages")
        assert listed.status_code == 200
        assert len(listed.json()["result"]) == 1

    assert secret_token not in caplog.text
    assert wrong_token not in caplog.text


def test_run_server_enforces_loopback_bind_and_disables_access_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_uvicorn_run(app: Any, **kwargs: Any) -> None:
        captured["app"] = app
        captured["kwargs"] = kwargs

    monkeypatch.setattr("mock_chat.app.uvicorn.run", fake_uvicorn_run)

    with pytest.raises(ValueError, match="non-loopback"):
        run_server(TEST_TOKEN, host="0.0.0.0", port=18612, allow_container=False)
    assert captured == {}

    run_server(TEST_TOKEN, host="127.0.0.1", port=18612)
    assert captured["kwargs"]["host"] == "127.0.0.1"
    assert captured["kwargs"]["port"] == 18612
    assert captured["kwargs"]["access_log"] is False

    captured.clear()
    run_server(TEST_TOKEN, host="0.0.0.0", port=18612, allow_container=True)
    assert captured["kwargs"]["host"] == "0.0.0.0"
    assert captured["kwargs"]["access_log"] is False


def test_responses_and_app_repr_never_leak_tokens_or_request_secrets() -> None:
    valid_token = "123456:synth-valid-token-9911"
    wrong_token = "654321:synth-wrong-token-2288"
    header_secret = "synth-header-secret-7733"
    body_secret = "synth-body-secret-4466"
    all_secrets = (valid_token, wrong_token, header_secret, body_secret)

    app = create_app(valid_token)
    assert valid_token not in repr(app)
    assert valid_token not in str(app)
    assert valid_token not in repr(app.state._state)

    client = TestClient(app)
    secret_headers = {
        "Authorization": f"Bearer {header_secret}",
        "X-Request-Secret": header_secret,
        "Content-Type": f"application/json; marker={header_secret}",
    }

    error_responses = [
        client.post(
            f"/bot{valid_token}/sendMessage",
            content=f"{{invalid {body_secret}".encode(),
            headers=secret_headers,
        ),
        client.post(
            f"/bot{valid_token}/sendMessage",
            json={"chat_id": [body_secret], "text": "hello"},
            headers=secret_headers,
        ),
        client.post(
            f"/bot{valid_token}/sendMessage",
            json={"chat_id": "room-1", "text": body_secret + ("x" * 4097)},
            headers=secret_headers,
        ),
        client.post(
            f"/bot{wrong_token}/sendMessage",
            json={"chat_id": "room-1", "text": body_secret},
            headers=secret_headers,
        ),
        client.get(f"/bot{wrong_token}/getMe", headers=secret_headers),
        client.get(f"/bot{wrong_token}/messages", headers=secret_headers),
        client.get(f"/bot{valid_token}/sendMessage", headers=secret_headers),
        client.get(f"/bot{valid_token}/unknown-route", headers=secret_headers),
    ]

    app.state.fail_plan.extend([503, 500, 429])
    for _ in range(3):
        error_responses.append(
            client.post(
                f"/bot{valid_token}/sendMessage",
                json={"chat_id": "room-1", "text": body_secret},
                headers=secret_headers,
            )
        )

    for resp in error_responses:
        body = resp.json()
        assert body["ok"] is False
        assert body["error_code"] == resp.status_code
        raw_headers = repr(dict(resp.headers))
        for secret in all_secrets:
            assert secret not in resp.text
            assert secret not in raw_headers

    ok_responses = [
        client.post(
            f"/bot{valid_token}/sendMessage",
            json={"chat_id": "room-1", "text": "clean alert"},
            headers=secret_headers,
        ),
        client.get(f"/bot{valid_token}/getMe", headers=secret_headers),
        client.get(f"/bot{valid_token}/messages", headers=secret_headers),
        client.get("/healthz", headers=secret_headers),
    ]
    for resp in ok_responses:
        assert resp.status_code == 200
        raw_headers = repr(dict(resp.headers))
        for secret in (valid_token, wrong_token, header_secret):
            assert secret not in resp.text
            assert secret not in raw_headers
    assert valid_token not in repr(app.state.messages)


def test_validation_exception_handler_strips_raw_input_secrets() -> None:
    app = create_app(TEST_TOKEN)
    assert RequestValidationError in app.exception_handlers

    raw_secret = "synth-validation-input-secret-5544"
    exc = RequestValidationError(
        errors=[
            {
                "loc": ("header", "x-token"),
                "msg": f"bad value {raw_secret}",
                "type": "value_error",
                "input": raw_secret,
            }
        ]
    )
    handler = app.exception_handlers[RequestValidationError]
    response = handler(None, exc)  # type: ignore[arg-type]
    assert response.status_code == 400
    assert raw_secret not in response.body.decode("utf-8")
    assert response.body == b'{"ok":false,"error_code":400,"description":"Bad Request"}'

    unexpected_handler = app.exception_handlers[Exception]
    err_response = unexpected_handler(None, RuntimeError(f"boom {raw_secret}"))  # type: ignore[arg-type]
    assert err_response.status_code == 500
    assert raw_secret not in err_response.body.decode("utf-8")
    assert (
        err_response.body == b'{"ok":false,"error_code":500,"description":"Internal Server Error"}'
    )


def test_configured_logging_redacts_exception_traceback_with_bot_token(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_token = "123456:synth-exc-token-332211"
    configure_logging("INFO")
    logger = logging.getLogger("mock_chat.test_exc")

    with caplog.at_level(logging.ERROR):
        try:
            raise RuntimeError(
                f"failure calling http://127.0.0.1:8612/bot{secret_token}/sendMessage"
            )
        except RuntimeError:
            logger.exception("mock chat client error")

    assert secret_token not in caplog.text
    assert "/bot[REDACTED]/sendMessage" in caplog.text


@pytest.mark.parametrize(
    ("method", "suffix", "json_body"),
    [
        ("POST", "/sendMessage/", {"chat_id": "room-1", "text": "hello"}),
        ("GET", "/getMe/", None),
        ("GET", "/messages/", None),
    ],
)
@pytest.mark.parametrize("use_valid_token", [True, False])
def test_trailing_slash_routes_do_not_redirect_or_leak_token(
    method: str,
    suffix: str,
    json_body: dict[str, Any] | None,
    use_valid_token: bool,
) -> None:
    valid_token = "123456:synth-slash-valid-8811"
    wrong_token = "654321:synth-slash-wrong-2299"
    sent_token = valid_token if use_valid_token else wrong_token

    app = create_app(valid_token)
    client = TestClient(app)
    resp = client.request(
        method,
        f"/bot{sent_token}{suffix}",
        json=json_body,
        follow_redirects=False,
    )

    assert resp.status_code == 404
    assert "location" not in {k.lower() for k in resp.headers}
    raw_headers = repr(dict(resp.headers))
    for secret in (valid_token, wrong_token):
        assert secret not in resp.text
        assert secret not in raw_headers


@pytest.mark.parametrize(
    "raw_body",
    [
        b'{"chat_id": "room-1", "text": "bad \\ud800 surrogate"}',
        b'{"chat_id": "room-1", "text": "\\udfff"}',
        b'{"chat_id": "room-\\ud800", "text": "hello"}',
        b'{"chat_id": "\\udc00", "text": "hello"}',
    ],
)
def test_send_message_rejects_lone_surrogates_without_corrupting_history_or_id(
    raw_body: bytes,
) -> None:
    app = create_app(TEST_TOKEN)
    client = TestClient(app, raise_server_exceptions=False)

    bad = client.post(
        f"/bot{TEST_TOKEN}/sendMessage",
        content=raw_body,
        headers={"content-type": "application/json"},
    )
    assert bad.status_code == 400
    body = bad.json()
    assert body["ok"] is False
    assert body["error_code"] == 400
    assert app.state.messages == []

    listed = client.get(f"/bot{TEST_TOKEN}/messages")
    assert listed.status_code == 200
    assert listed.json() == {"ok": True, "result": []}

    ok = client.post(
        f"/bot{TEST_TOKEN}/sendMessage",
        json={"chat_id": "room-1", "text": "valid after surrogate"},
    )
    assert ok.status_code == 200
    assert ok.json()["result"]["message_id"] == 1
    assert len(app.state.messages) == 1


def test_send_message_rejects_oversized_json_integer_chat_id_without_consuming_id() -> None:
    app = create_app(TEST_TOKEN)
    client = TestClient(app, raise_server_exceptions=False)
    digits = "9" * 5000
    raw = ('{"chat_id": ' + digits + ', "text": "hello"}').encode()

    bad = client.post(
        f"/bot{TEST_TOKEN}/sendMessage",
        content=raw,
        headers={"content-type": "application/json"},
    )
    assert bad.status_code == 400
    body = bad.json()
    assert body["ok"] is False
    assert body["error_code"] == 400
    assert body["description"] == "Bad Request: invalid JSON payload"
    assert digits not in bad.text
    assert app.state.messages == []

    listed = client.get(f"/bot{TEST_TOKEN}/messages")
    assert listed.status_code == 200
    assert listed.json() == {"ok": True, "result": []}

    ok = client.post(
        f"/bot{TEST_TOKEN}/sendMessage",
        json={"chat_id": "room-1", "text": "valid after oversized chat id"},
    )
    assert ok.status_code == 200
    assert ok.json()["result"]["message_id"] == 1
    assert len(app.state.messages) == 1


@pytest.mark.parametrize(
    "make_payload",
    [
        lambda tok: {"chat_id": "room-1", "text": tok},
        lambda tok: {"chat_id": "room-1", "text": f"alert details: {tok}"},
        lambda tok: {"chat_id": tok, "text": "hello"},
        lambda tok: {"chat_id": f"room-{tok}", "text": "hello"},
    ],
)
def test_send_message_rejects_configured_token_in_text_or_chat_id(
    make_payload: Any,
) -> None:
    secret_token = "123456:synth-echo-guard-7766"
    app = create_app(secret_token)
    client = TestClient(app)

    bad = client.post(
        f"/bot{secret_token}/sendMessage",
        json=make_payload(secret_token),
    )
    assert bad.status_code == 400
    body = bad.json()
    assert body["ok"] is False
    assert body["error_code"] == 400
    assert secret_token not in bad.text
    assert secret_token not in repr(dict(bad.headers))
    assert app.state.messages == []

    history = client.get(f"/bot{secret_token}/messages")
    assert history.status_code == 200
    assert history.json() == {"ok": True, "result": []}
    assert secret_token not in history.text

    ok = client.post(
        f"/bot{secret_token}/sendMessage",
        json={"chat_id": "room-1", "text": "clean message"},
    )
    assert ok.status_code == 200
    assert ok.json()["result"]["message_id"] == 1
    assert secret_token not in ok.text
    assert secret_token not in repr(app.state.messages)


@pytest.mark.parametrize("bad_chat_id", [987654321, -987654321, 109876543210])
def test_send_message_rejects_configured_numeric_token_in_int_chat_id(
    bad_chat_id: int,
) -> None:
    numeric_token = "987654321"
    app = create_app(numeric_token)
    client = TestClient(app)

    bad = client.post(
        f"/bot{numeric_token}/sendMessage",
        json={"chat_id": bad_chat_id, "text": "hello"},
    )
    assert bad.status_code == 400
    body = bad.json()
    assert body == {
        "ok": False,
        "error_code": 400,
        "description": "Bad Request: chat_id must not contain bot token",
    }
    assert numeric_token not in bad.text
    assert numeric_token not in repr(dict(bad.headers))
    assert app.state.messages == []

    history = client.get(f"/bot{numeric_token}/messages")
    assert history.status_code == 200
    assert history.json() == {"ok": True, "result": []}
    assert numeric_token not in history.text

    ok = client.post(
        f"/bot{numeric_token}/sendMessage",
        json={"chat_id": -100111222, "text": "clean message"},
    )
    assert ok.status_code == 200
    assert ok.json()["result"]["message_id"] == 1
    assert numeric_token not in ok.text
    assert numeric_token not in repr(app.state.messages)


def test_run_server_uvicorn_log_config_redacts_exception_tracebacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_token = "123456:synth-uvicorn-secret-9080"
    other_token = "654321:synth-other-bot-4050"
    captured: dict[str, Any] = {}

    def fake_uvicorn_run(app: Any, **kwargs: Any) -> None:
        captured["app"] = app
        captured["kwargs"] = kwargs

    monkeypatch.setattr("mock_chat.app.uvicorn.run", fake_uvicorn_run)
    run_server(secret_token, host="127.0.0.1", port=18612)

    log_config = captured["kwargs"].get("log_config")
    assert isinstance(log_config, dict)
    assert secret_token not in repr(log_config)

    logger_names = ("uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi")
    saved_state: dict[str, tuple[list[logging.Handler], int, bool]] = {}
    for name in logger_names:
        lg = logging.getLogger(name)
        saved_state[name] = (list(lg.handlers), lg.level, lg.propagate)

    try:
        config = uvicorn.Config(app=captured["app"], **captured["kwargs"])
        config.configure_logging()

        for target_name in ("uvicorn.error", "uvicorn"):
            lg = logging.getLogger(target_name)
            buf = io.StringIO()
            stream_handlers = [h for h in lg.handlers if isinstance(h, logging.StreamHandler)]
            assert stream_handlers, f"expected configured StreamHandler on {target_name}"
            for handler in stream_handlers:
                handler.setStream(buf)

            try:
                raise RuntimeError(
                    f"dispatch failed for http://127.0.0.1:8612/bot{secret_token}/sendMessage "
                    f"(token={secret_token}, other=/bot{other_token}/getMe)"
                )
            except RuntimeError:
                lg.exception(
                    "unhandled error on /bot%s/sendMessage with %s",
                    secret_token,
                    secret_token,
                )

            output = buf.getvalue()
            assert "Traceback" in output
            assert "RuntimeError" in output
            assert secret_token not in output
            assert other_token not in output
            assert "/bot[REDACTED]/sendMessage" in output
            assert "/bot[REDACTED]/getMe" in output
            assert "token=[REDACTED]" in output
    finally:
        for name, (handlers, level, propagate) in saved_state.items():
            lg = logging.getLogger(name)
            lg.handlers[:] = handlers
            lg.setLevel(level)
            lg.propagate = propagate
