"""Tests for robots.txt policy enforcement with injected httpx.Client (AC8)."""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest
from fastapi.testclient import TestClient

from demo_shop.app import create_app as create_shop_app
from shop_scraper.config import ShopConfig
from shop_scraper.scraper.robots import RobotsDecision, RobotsGate

USER_AGENT = "shop-scraper-scheduler/0.1 (+https://example.com/bot)"
TARGET_URL = "http://127.0.0.1:8611/"


def _client_with_handler(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_robots_gate_allows_demo_shop_and_reads_crawl_delay() -> None:
    app = create_shop_app(ShopConfig())
    with TestClient(app) as client:
        gate = RobotsGate(client, USER_AGENT, timeout=5.0)
        decision = gate.check(TARGET_URL)

    assert decision == RobotsDecision(allowed=True, crawl_delay=1.0, reason="allowed")


def test_robots_gate_sends_configured_user_agent_and_timeout() -> None:
    seen_ua: list[str] = []
    seen_url: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_ua.append(request.headers.get("user-agent", ""))
        seen_url.append(str(request.url))
        assert request.extensions.get("timeout", {}).get("read") == 3.5
        return httpx.Response(200, text="User-agent: *\nAllow: /\nCrawl-delay: 3\n")

    with _client_with_handler(handler) as client:
        gate = RobotsGate(client, USER_AGENT, timeout=3.5)
        decision = gate.check("http://127.0.0.1:8611/catalogue?page=1")

    assert decision == RobotsDecision(allowed=True, crawl_delay=3.0, reason="allowed")
    assert seen_ua == [USER_AGENT]
    assert seen_url == ["http://127.0.0.1:8611/robots.txt"]


def test_robots_gate_disallow_returns_robots_disallowed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        _ = request
        return httpx.Response(200, text="User-agent: *\nDisallow: /\n")

    with _client_with_handler(handler) as client:
        gate = RobotsGate(client, USER_AGENT, timeout=5.0)
        decision = gate.check(TARGET_URL)

    assert decision.allowed is False
    assert decision.reason == "robots_disallowed"


def test_robots_gate_404_is_allowed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        _ = request
        return httpx.Response(404, text="not found")

    with _client_with_handler(handler) as client:
        gate = RobotsGate(client, USER_AGENT, timeout=5.0)
        decision = gate.check(TARGET_URL)

    assert decision == RobotsDecision(allowed=True, crawl_delay=None, reason="allowed_no_robots")


@pytest.mark.parametrize("status_code", [500, 502, 503, 302, 403])
def test_robots_gate_error_statuses_are_unavailable(status_code: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        _ = request
        headers = {"Location": "http://other.test/robots.txt"} if status_code == 302 else {}
        return httpx.Response(status_code, text="error", headers=headers)

    with _client_with_handler(handler) as client:
        gate = RobotsGate(client, USER_AGENT, timeout=5.0)
        decision = gate.check(TARGET_URL)

    assert decision == RobotsDecision(allowed=False, crawl_delay=None, reason="robots_unavailable")


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda req: httpx.ReadTimeout("timed out", request=req),
        lambda req: httpx.ConnectError("refused", request=req),
    ],
)
def test_robots_gate_network_errors_are_unavailable(
    exc_factory: Callable[[httpx.Request], Exception],
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc_factory(request)

    with _client_with_handler(handler) as client:
        gate = RobotsGate(client, USER_AGENT, timeout=5.0)
        decision = gate.check(TARGET_URL)

    assert decision == RobotsDecision(allowed=False, crawl_delay=None, reason="robots_unavailable")


@pytest.mark.parametrize("raw_delay", ["-5", "abc", "9" * 400, "9" * 5000, "99999"])
def test_robots_gate_conservatively_denies_unsupported_crawl_delay(raw_delay: str) -> None:
    body = f"User-agent: *\nAllow: /\nCrawl-delay: {raw_delay}\n"

    def handler(request: httpx.Request) -> httpx.Response:
        _ = request
        return httpx.Response(200, text=body)

    with _client_with_handler(handler) as client:
        gate = RobotsGate(client, USER_AGENT, timeout=5.0)
        decision = gate.check(TARGET_URL)

    assert decision == RobotsDecision(allowed=False, crawl_delay=None, reason="robots_disallowed")


@pytest.mark.parametrize("digits", [400, 5000])
def test_robots_gate_oversized_crawl_delay_next_to_disallow_respects_disallow(digits: int) -> None:
    huge = "9" * digits
    body = f"User-agent: *\nCrawl-delay: {huge}\nDisallow: /\n"

    def handler(request: httpx.Request) -> httpx.Response:
        _ = request
        return httpx.Response(200, text=body)

    with _client_with_handler(handler) as client:
        gate = RobotsGate(client, USER_AGENT, timeout=5.0)
        decision = gate.check(TARGET_URL)

    assert decision == RobotsDecision(allowed=False, crawl_delay=None, reason="robots_disallowed")


def test_robots_gate_oversized_request_rate_next_to_disallow_does_not_raise() -> None:
    huge = "9" * 5000
    body = f"User-agent: *\nRequest-rate: {huge}/{huge}\nDisallow: /\n"

    def handler(request: httpx.Request) -> httpx.Response:
        _ = request
        return httpx.Response(200, text=body)

    with _client_with_handler(handler) as client:
        gate = RobotsGate(client, USER_AGENT, timeout=5.0)
        decision = gate.check(TARGET_URL)

    assert decision == RobotsDecision(allowed=False, crawl_delay=None, reason="robots_disallowed")


def test_robots_gate_oversized_body_is_unavailable() -> None:
    prefix = b"User-agent: *\nAllow: /\n"
    body = prefix + (b"x" * (512_000 - len(prefix) + 1)) + b"\nDisallow: /\n"
    assert len(body) > 512_000

    def handler(request: httpx.Request) -> httpx.Response:
        _ = request
        return httpx.Response(200, content=body)

    with _client_with_handler(handler) as client:
        gate = RobotsGate(client, USER_AGENT, timeout=5.0)
        decision = gate.check(TARGET_URL)

    assert decision == RobotsDecision(allowed=False, crawl_delay=None, reason="robots_unavailable")


def test_robots_gate_body_at_byte_cap_is_parsed() -> None:
    prefix = "User-agent: *\nAllow: /\nCrawl-delay: 2\n"
    filler = "#" + ("x" * (512_000 - len(prefix.encode()) - 1))
    body = prefix + filler
    assert len(body.encode()) == 512_000

    def handler(request: httpx.Request) -> httpx.Response:
        _ = request
        return httpx.Response(200, content=body.encode())

    with _client_with_handler(handler) as client:
        gate = RobotsGate(client, USER_AGENT, timeout=5.0)
        decision = gate.check(TARGET_URL)

    assert decision == RobotsDecision(allowed=True, crawl_delay=2.0, reason="allowed")


def test_robots_gate_ignores_oversized_crawl_delay_for_other_user_agent() -> None:
    huge = "9" * 5000
    body = (
        f"User-agent: OtherBot\nCrawl-delay: {huge}\nDisallow: /\n\n"
        "User-agent: *\nAllow: /\nCrawl-delay: 2\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        _ = request
        return httpx.Response(200, text=body)

    with _client_with_handler(handler) as client:
        gate = RobotsGate(client, USER_AGENT, timeout=5.0)
        decision = gate.check(TARGET_URL)

    assert decision == RobotsDecision(allowed=True, crawl_delay=2.0, reason="allowed")


def test_robots_gate_rejects_malformed_and_userinfo_urls() -> None:
    marker = "secret-robots-marker-334"

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"must not issue request: {request.url}")

    with _client_with_handler(handler) as client:
        gate = RobotsGate(client, USER_AGENT, timeout=5.0)
        malformed = "http://user:secret-robots-marker-334@127.0.0.1" + "\uff0f" + "path"
        with pytest.raises(ValueError, match="^invalid URL$") as exc_info:
            gate.check(malformed)
        assert marker not in str(exc_info.value)
        assert exc_info.value.__cause__ is None

        cred_url = "http://user:secret-robots-marker-334@127.0.0.1:8611/"
        with pytest.raises(ValueError, match="embedded credentials") as cred_exc:
            gate.check(cred_url)
        assert marker not in str(cred_exc.value)
