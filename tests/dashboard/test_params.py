"""Hostile query and path parameters are rejected without echoing input (AC26)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from starlette.types import Message, Receive, Scope, Send

from shop_scraper.config import Settings
from shop_scraper.dashboard.app import create_app
from shop_scraper.dashboard.params import RUNS_QUERY, InvalidQuery, escape_like, parse_request
from shop_scraper.db.engine import make_session_factory
from shop_scraper.schemas import TriggerOutcome

SECRET = "synth-query-secret-554433"
LIST_PATHS = ("/runs", "/products", "/changes", "/alerts")

HOSTILE_QUERIES = (
    "page=0",
    "page=100001",
    "page=0000001",
    "page=999999999999999999999999",
    "page=-1",
    "page=1.5",
    "page=1e2",
    "page=+1",
    "page= 1",
    "page=١",
    "page=\uff11",
    "page=1&page=2",
    "page=1&page=1",
    "per_page=0",
    "per_page=101",
    "per_page=0001",
    "per_page=1&per_page=2",
    "status=nope",
    "status=PARTIAL",
    "status=partial&status=failed",
    "kind=nope",
    "from=2026-13-01",
    "from=2026-1-01",
    "from=2026-02-31",
    "to=01-02-2026",
    "product_id=bad id",
    "active=maybe",
    "q=" + ("a" * 101),
    "unknown=1",
    f"page={SECRET}",
)


def _client(settings: Settings, engine: Engine) -> TestClient:
    app = create_app(settings, make_session_factory(engine), lambda: TriggerOutcome.STARTED)
    return TestClient(app, base_url="http://127.0.0.1")


@pytest.mark.parametrize("path", LIST_PATHS)
@pytest.mark.parametrize("query", HOSTILE_QUERIES)
def test_hostile_list_queries_are_422_and_do_not_echo_input(
    settings: Settings,
    engine: Engine,
    path: str,
    query: str,
) -> None:
    client = _client(settings, engine)
    response = client.get(f"{path}?{query}", headers={"X-Token": SECRET})
    assert response.status_code == 422
    assert response.json() == {"error": "invalid_query"}
    assert SECRET not in response.text
    for value in response.headers.values():
        assert SECRET not in value


@pytest.mark.parametrize(
    ("path", "query"),
    [
        (
            "/runs",
            "page=2&per_page=10&status=partial&trigger=cli&from=2026-01-01&to=2026-01-31&q=wool",
        ),
        ("/products", "q=wool&active=true&page=1&per_page=25"),
        ("/changes", "kind=price_down&product_id=P0001&from=2026-01-01&q=beanie"),
        ("/alerts", "status=dead&page=1"),
        ("/runs", "status=&q="),
    ],
)
def test_accepted_list_queries_return_200(
    settings: Settings, engine: Engine, path: str, query: str
) -> None:
    client = _client(settings, engine)
    response = client.get(f"{path}?{query}")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]


@pytest.mark.parametrize(
    "path",
    [
        "/runs/0",
        "/runs/01",
        "/runs/-1",
        "/runs/1.2",
        "/runs/9223372036854775808",
        "/runs/" + ("1" * 20),
        "/runs/1",
        "/products/P0001",
        "/products/" + ("A" * 65),
        "/products/bad id",
        f"/runs/{SECRET}",
        f"/products/{SECRET}",
    ],
)
def test_bad_or_missing_ids_are_404_and_do_not_echo_input(
    settings: Settings,
    engine: Engine,
    path: str,
) -> None:
    client = _client(settings, engine)
    response = client.get(path, headers={"Authorization": f"Bearer {SECRET}"})
    assert response.status_code == 404
    assert SECRET not in response.text
    assert "Not found" in response.text
    for value in response.headers.values():
        assert SECRET not in value


def test_invalid_query_exception_hides_input() -> None:
    secret = "synth-param-secret-918273"

    class _FakeRequest:
        scope = {"query_string": f"page={secret}".encode()}

    with pytest.raises(InvalidQuery) as caught:
        parse_request(_FakeRequest(), RUNS_QUERY)  # type: ignore[arg-type]

    err = caught.value
    assert err.__cause__ is None
    for rendered in (str(err), repr(err), repr(err.errors()), err.json()):
        assert secret not in rendered
    assert err.errors() == [{"loc": "query", "type": "invalid_query", "msg": "invalid_query"}]


def test_non_utf8_query_is_400_and_does_not_echo_bytes(settings: Settings, engine: Engine) -> None:
    app = create_app(settings, make_session_factory(engine), lambda: TriggerOutcome.STARTED)
    secret = "synth-encoding-secret-42"
    status, headers, body = asyncio.run(
        _asgi_get(app, b"page=%80", [(b"x-token", secret.encode())])
    )
    assert status == 400
    assert b'"error":"bad_request"' in body or b"bad_request" in body
    assert secret.encode() not in body
    assert b"%80" not in body
    for _key, value in headers:
        assert secret.encode() not in value

    surrogate = "\ud800".encode("utf-8", "surrogatepass")
    status2, _headers2, body2 = asyncio.run(_asgi_get(app, b"q=" + surrogate, []))
    assert status2 == 400
    assert surrogate not in body2


def test_like_wildcards_are_escaped() -> None:
    assert escape_like(r"100%_wool\hat") == r"100\%\_wool\\hat"


async def _asgi_get(
    app: Callable[[Scope, Receive, Send], Awaitable[None]],
    query: bytes,
    extra_headers: list[tuple[bytes, bytes]],
) -> tuple[int, list[tuple[bytes, bytes]], bytes]:
    messages: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        messages.append(message)

    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/runs",
        "raw_path": b"/runs",
        "query_string": query,
        "headers": [(b"host", b"127.0.0.1"), *extra_headers],
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 80),
    }
    await app(scope, receive, send)
    start = next(message for message in messages if message["type"] == "http.response.start")
    body = b"".join(
        message.get("body", b"") for message in messages if message["type"] == "http.response.body"
    )
    return int(start["status"]), list(start.get("headers", [])), body
