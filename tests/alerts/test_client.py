"""ChatClient tests against the in-process mock chat API (SPEC 10.3, AC19, AC30)."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from tests.alerts.conftest import ALLOWED_HOSTS, CHAT_BASE_URL, CHAT_ID, CHAT_TOKEN

from mock_chat.app import create_app
from shop_scraper.alerts.client import ChatClient, SendResult


@pytest.fixture
def chat_app() -> FastAPI:
    return create_app(CHAT_TOKEN)


@pytest.fixture
def chat_http(chat_app: FastAPI) -> Iterator[TestClient]:
    with TestClient(chat_app, base_url=CHAT_BASE_URL) as client:
        yield client


def _client(http: httpx.Client, token: str = CHAT_TOKEN, timeout: float = 5.0) -> ChatClient:
    return ChatClient(http, CHAT_BASE_URL, token, CHAT_ID, timeout, allowed_hosts=ALLOWED_HOSTS)


def _assert_clean(result: SendResult) -> None:
    for text in (repr(result), str(result), result.error or ""):
        assert CHAT_TOKEN not in text
        assert "/bot" not in text


def test_send_ok_records_message_and_returns_message_id(
    chat_app: FastAPI, chat_http: TestClient
) -> None:
    client = _client(chat_http)
    first = client.send("Back in stock: Trailhead Merino Beanie (Northwind Gear)")
    second = client.send("second message")
    assert first == SendResult(
        ok=True, retryable=False, message_id="1", retry_after=None, error=None
    )
    assert second.message_id == "2"
    assert [m["text"] for m in chat_app.state.messages] == [
        "Back in stock: Trailhead Merino Beanie (Northwind Gear)",
        "second message",
    ]
    assert chat_app.state.messages[0]["chat"]["id"] == CHAT_ID


def test_secretstr_token_is_accepted(chat_http: TestClient) -> None:
    client = ChatClient(
        chat_http,
        CHAT_BASE_URL + "/",
        SecretStr(CHAT_TOKEN),
        CHAT_ID,
        5.0,
        allowed_hosts=ALLOWED_HOSTS,
    )
    assert client.send("hello").ok is True


def test_wrong_token_is_permanent_401(chat_http: TestClient) -> None:
    result = _client(chat_http, token="999:wrong-token").send("hello")
    assert result == SendResult(
        ok=False, retryable=False, message_id=None, retry_after=None, error="http_401"
    )


@pytest.mark.parametrize("text", ["", "x" * 4097])
def test_bad_payload_is_permanent_400(chat_http: TestClient, text: str) -> None:
    result = _client(chat_http).send(text)
    assert (result.ok, result.retryable, result.error) == (False, False, "http_400")


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_server_errors_are_retryable(chat_app: FastAPI, chat_http: TestClient, status: int) -> None:
    chat_app.state.fail_plan.append(status)
    result = _client(chat_http).send("hello")
    assert (result.ok, result.retryable, result.error) == (False, True, f"http_{status}")
    assert chat_app.state.messages == []


def test_429_is_retryable_with_retry_after(chat_app: FastAPI, chat_http: TestClient) -> None:
    chat_app.state.retry_after = 7
    chat_app.state.fail_plan.append(429)
    result = _client(chat_http).send("hello")
    assert result == SendResult(
        ok=False, retryable=True, message_id=None, retry_after=7, error="http_429"
    )


@pytest.mark.parametrize("status", [403, 404, 409])
def test_other_4xx_are_permanent(chat_app: FastAPI, chat_http: TestClient, status: int) -> None:
    chat_app.state.fail_plan.append(status)
    result = _client(chat_http).send("hello")
    assert (result.ok, result.retryable, result.error) == (False, False, f"http_{status}")


def _mock_http(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.mark.parametrize(
    ("response", "error", "retryable", "retry_after"),
    [
        (httpx.Response(200, json={"ok": False, "description": "nope"}), "not_ok", False, None),
        (httpx.Response(200, content=b"not json"), "invalid_response", False, None),
        (httpx.Response(200, json=["ok"]), "invalid_response", False, None),
        (
            httpx.Response(302, headers={"Location": "http://127.0.0.1:9/x"}),
            "http_302",
            False,
            None,
        ),
        (httpx.Response(429, headers={"Retry-After": "12"}), "http_429", True, 12),
        (httpx.Response(429, json={"parameters": {"retry_after": True}}), "http_429", True, None),
        (httpx.Response(429, json={"parameters": {"retry_after": -3}}), "http_429", True, None),
        (httpx.Response(429, headers={"Retry-After": "1" * 50}), "http_429", True, None),
        (httpx.Response(429, headers=[(b"Retry-After", "١٢".encode())]), "http_429", True, None),
    ],
)
def test_unusual_responses_map_to_fixed_codes(
    response: httpx.Response, error: str, retryable: bool, retry_after: int | None
) -> None:
    result = _client(_mock_http(lambda _request: response)).send("hello")
    assert (result.ok, result.error, result.retryable, result.retry_after) == (
        False,
        error,
        retryable,
        retry_after,
    )


def test_ok_without_message_id_counts_as_sent() -> None:
    http = _mock_http(lambda _r: httpx.Response(200, json={"ok": True, "result": {}}))
    assert _client(http).send("hello") == SendResult(
        ok=True, retryable=False, message_id=None, retry_after=None, error=None
    )


@pytest.mark.parametrize(
    ("exc_type", "error"),
    [
        (httpx.ReadTimeout, "timeout"),
        (httpx.ConnectTimeout, "timeout"),
        (httpx.PoolTimeout, "timeout"),
        (httpx.ConnectError, "connection_error"),
        (httpx.RemoteProtocolError, "connection_error"),
        (httpx.ReadError, "connection_error"),
    ],
)
def test_transport_errors_map_to_retryable_codes_without_url(
    exc_type: type[httpx.TransportError], error: str, caplog: pytest.LogCaptureFixture
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc_type(f"failed talking to {request.url}", request=request)

    caplog.set_level(logging.DEBUG)
    result = _client(_mock_http(handler)).send("hello")
    assert result == SendResult(
        ok=False, retryable=True, message_id=None, retry_after=None, error=error
    )
    _assert_clean(result)
    assert CHAT_TOKEN not in caplog.text


def test_timeout_is_always_passed_to_every_request() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.extensions["timeout"]))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 5}})

    # The underlying client has no timeout at all; the chat client must still bound the call.
    http = httpx.Client(transport=httpx.MockTransport(handler), timeout=None)
    client = _client(http, timeout=2.5)
    assert client.send("a").message_id == "5"
    assert client.send("b").ok
    assert seen == [{"connect": 2.5, "read": 2.5, "write": 2.5, "pool": 2.5}] * 2


def test_redirects_are_never_followed() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(307, headers={"Location": "http://127.0.0.1:9/elsewhere"})

    http = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    result = _client(http).send("hello")
    assert result.error == "http_307"
    assert len(calls) == 1


@pytest.mark.parametrize("timeout", [0.0, -1.0, float("nan"), float("inf")])
def test_invalid_timeout_is_rejected(chat_http: TestClient, timeout: float) -> None:
    with pytest.raises(ValueError, match="timeout"):
        _client(chat_http, timeout=timeout)


@pytest.mark.parametrize(
    "base_url",
    [
        "ftp://127.0.0.1:8612",
        "http://user:marker@127.0.0.1:8612",
        "http://user:marker@127.0.0.1" + "\uff0f" + "path",
        "http://127.0.0.1:8612?x=1",
        "http://" + "[::1",
        "",
    ],
)
def test_invalid_base_url_is_rejected_without_echo(chat_http: TestClient, base_url: str) -> None:
    with pytest.raises(ValueError) as exc_info:
        ChatClient(chat_http, base_url, CHAT_TOKEN, CHAT_ID, 5.0, allowed_hosts=ALLOWED_HOSTS)
    assert str(exc_info.value) == "invalid chat base URL"
    assert exc_info.value.__cause__ is None
    assert "marker" not in repr(exc_info.value)


@pytest.mark.parametrize("token", ["", "a/b", "a b", "tok?x", "tok#x", "x" * 300, "tök"])
def test_invalid_token_is_rejected_without_echo(chat_http: TestClient, token: str) -> None:
    with pytest.raises(ValueError) as exc_info:
        _client(chat_http, token=token)
    assert str(exc_info.value) == "invalid bot token"
    if token:
        assert token not in str(exc_info.value)


def test_repr_and_attributes_never_expose_token(chat_http: TestClient) -> None:
    client = _client(chat_http)
    for text in (repr(client), str(client)):
        assert CHAT_TOKEN not in text
        assert "/bot" not in text
        assert CHAT_ID not in text
    for value in vars(client).values() if hasattr(client, "__dict__") else ():
        assert CHAT_TOKEN not in str(value)


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def test_send_never_logs_token_even_at_debug(
    chat_app: FastAPI,
    chat_http: TestClient,
    caplog: pytest.LogCaptureFixture,
    request: pytest.FixtureRequest,
) -> None:
    # Pin the HTTP client loggers: configure_logging() elsewhere in the worker sets them to WARNING.
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="httpx")
    caplog.set_level(logging.DEBUG, logger="httpcore")
    # Records reaching a handler on the httpx logger itself have not passed any root handler
    # yet, so only the client's logger-level redaction can have cleaned them.
    direct = _ListHandler()
    httpx_logger = logging.getLogger("httpx")
    httpx_logger.addHandler(direct)
    request.addfinalizer(lambda: httpx_logger.removeHandler(direct))
    client = _client(chat_http)
    client.send("hello")
    chat_app.state.fail_plan.extend([503, 429])
    client.send("hello")
    client.send("hello")
    _client(chat_http, token="999:wrong-token").send("hello")
    httpx_lines = [r.getMessage() for r in caplog.records if r.name == "httpx"]
    assert len(httpx_lines) == 4, "every request must be logged (redacted) by httpx"
    assert all("/bot[REDACTED]/sendMessage" in line for line in httpx_lines)
    assert CHAT_TOKEN not in caplog.text
    assert "999:wrong-token" not in caplog.text
    assert len(direct.messages) == 4
    assert all("/bot[REDACTED]/sendMessage" in line for line in direct.messages)
    assert not [m for m in direct.messages if CHAT_TOKEN in m or "999:wrong-token" in m]


@pytest.mark.parametrize(
    "base_url",
    ["http://chat.example.com:8612", "http://chat.invalid:8612", "http://LOCALHOST.example.test"],
)
def test_host_outside_allowlist_is_rejected_and_nothing_is_sent(base_url: str) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(ValueError) as exc_info:
        ChatClient(http, base_url, CHAT_TOKEN, CHAT_ID, 5.0, allowed_hosts=ALLOWED_HOSTS)
    assert str(exc_info.value) == "chat host is not allowed"
    assert exc_info.value.__cause__ is None
    assert CHAT_TOKEN not in repr(exc_info.value)
    assert calls == []


@pytest.mark.parametrize("allowed", [(), ("",), ("chat.example.com",)])
def test_empty_or_other_allowlist_rejects_loopback(allowed: tuple[str, ...]) -> None:
    http = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200)))
    with pytest.raises(ValueError, match="^chat host is not allowed$"):
        ChatClient(http, CHAT_BASE_URL, CHAT_TOKEN, CHAT_ID, 5.0, allowed_hosts=allowed)


def test_allowlist_match_is_case_insensitive(chat_http: TestClient) -> None:
    client = ChatClient(
        chat_http, "http://LocalHost:8612", CHAT_TOKEN, CHAT_ID, 5.0, allowed_hosts=["LOCALHOST"]
    )
    assert client.send("hello").ok is True
