"""Tests for PlaywrightSource loop decisions, same-origin routes, and WebSockets."""

from __future__ import annotations

import random
import socket
import threading
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse

from shop_scraper.config import Settings
from shop_scraper.localserver import serve_in_thread
from shop_scraper.scraper import playwright_source as pw_mod
from shop_scraper.scraper._url import extract_origin
from shop_scraper.scraper.playwright_source import (
    PlaywrightSource,
    drive_catalogue_pass,
    is_same_origin_request,
    resolve_redirect_hop,
)
from shop_scraper.scraper.robots import RobotsGate
from shop_scraper.scraper.scrape import scrape_catalogue
from shop_scraper.scraper.source import PageFetchError

TARGET_URL = "http://127.0.0.1:8611/"


class FakeClock:
    """Manual monotonic clock advanced by fake sleep calls."""

    def __init__(self, start: float = 0.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += max(0.0, seconds)


@dataclass
class FakePage:
    """Deterministic fake CataloguePage for testing scroll, load-more, retry, and stall rules."""

    cards: int = 0
    end_marker: bool = False
    error_visible: bool = False
    load_more_visible: bool = False
    http_status: int | None = 200
    html: str = "<html></html>"
    url: str = TARGET_URL
    on_scroll_pages: list[tuple[int, bool, bool, bool]] = field(default_factory=list)
    on_load_more_pages: list[tuple[int, bool, bool, bool]] = field(default_factory=list)
    on_retry_pages: list[tuple[int, bool, bool, bool]] = field(default_factory=list)
    goto_error: Exception | None = None

    scroll_calls: int = 0
    load_more_calls: int = 0
    retry_calls: int = 0

    def goto(self, url: str, timeout_ms: int) -> int | None:
        _ = timeout_ms
        if self.goto_error is not None:
            raise self.goto_error
        self.url = url
        return self.http_status

    def has_end_marker(self) -> bool:
        return self.end_marker

    def card_count(self) -> int:
        return self.cards

    def is_error_visible(self) -> bool:
        return self.error_visible

    def is_load_more_visible(self) -> bool:
        return self.load_more_visible

    def _apply(self, state: tuple[int, bool, bool, bool]) -> None:
        self.cards, self.end_marker, self.error_visible, self.load_more_visible = state

    def scroll_last_card_into_view(self, timeout_ms: int) -> None:
        _ = timeout_ms
        self.scroll_calls += 1
        if self.on_scroll_pages:
            self._apply(self.on_scroll_pages.pop(0))

    def click_load_more(self, timeout_ms: int) -> None:
        _ = timeout_ms
        self.load_more_calls += 1
        if self.on_load_more_pages:
            self._apply(self.on_load_more_pages.pop(0))

    def click_retry(self, timeout_ms: int) -> None:
        _ = timeout_ms
        self.retry_calls += 1
        if self.on_retry_pages:
            self._apply(self.on_retry_pages.pop(0))

    def content(self) -> str:
        return self.html

    def current_url(self) -> str:
        return self.url


def _settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "target_url": TARGET_URL,
        "scroll_pause_ms": 100,
        "element_timeout_seconds": 1.0,
        "nav_timeout_seconds": 5.0,
        "pass_timeout_seconds": 10.0,
        "inpage_retries": 3,
        "backoff_base_seconds": 0.1,
        "backoff_cap_seconds": 1.0,
    }
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


def test_drive_pass_scroll_to_end_marker() -> None:
    clock = FakeClock()
    page = FakePage(
        cards=12,
        load_more_visible=True,
        on_scroll_pages=[
            (24, False, False, True),
            (36, True, False, False),
        ],
        html="<main id='catalogue'>ok</main>",
    )

    rendered = drive_catalogue_pass(
        page,
        TARGET_URL,
        _settings(),
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        rng=random.Random(1),
    )

    assert rendered.html == "<main id='catalogue'>ok</main>"
    assert rendered.in_page_retries == 0
    assert page.scroll_calls == 2
    assert page.load_more_calls == 0
    assert page.retry_calls == 0


def test_drive_pass_falls_back_to_load_more_when_scroll_does_not_grow() -> None:
    clock = FakeClock()
    page = FakePage(
        cards=12,
        load_more_visible=True,
        on_load_more_pages=[
            (24, False, False, True),
            (36, True, False, False),
        ],
    )

    rendered = drive_catalogue_pass(
        page,
        TARGET_URL,
        _settings(),
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        rng=random.Random(2),
    )

    assert rendered.in_page_retries == 0
    assert page.load_more_calls == 2
    assert page.cards == 36
    assert page.end_marker is True


def test_drive_pass_retries_in_page_errors_up_to_limit() -> None:
    clock = FakeClock()
    page = FakePage(
        cards=0,
        error_visible=True,
        on_retry_pages=[
            (0, False, True, False),
            (12, False, False, True),
        ],
        on_scroll_pages=[
            (24, True, False, False),
        ],
    )

    rendered = drive_catalogue_pass(
        page,
        TARGET_URL,
        _settings(inpage_retries=3),
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        rng=random.Random(3),
    )

    assert rendered.in_page_retries == 2
    assert page.retry_calls == 2
    assert page.end_marker is True


def test_drive_pass_raises_when_errors_exhaust_before_any_card() -> None:
    clock = FakeClock()
    page = FakePage(
        cards=0,
        error_visible=True,
        on_retry_pages=[
            (0, False, True, False),
            (0, False, True, False),
        ],
    )

    with pytest.raises(PageFetchError) as exc_info:
        drive_catalogue_pass(
            page,
            TARGET_URL,
            _settings(inpage_retries=2),
            sleep=clock.sleep,
            monotonic=clock.monotonic,
            rng=random.Random(4),
        )

    assert exc_info.value.code == "inpage_retries_exhausted"
    assert page.retry_calls == 2


def test_drive_pass_stops_on_stall_and_returns_partial_html_when_cards_exist() -> None:
    clock = FakeClock()
    page = FakePage(cards=12, load_more_visible=False, html="<partial/>")

    rendered = drive_catalogue_pass(
        page,
        TARGET_URL,
        _settings(element_timeout_seconds=0.5, scroll_pause_ms=100),
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        rng=random.Random(5),
    )

    assert rendered.html == "<partial/>"
    assert clock.now >= 0.5
    assert clock.now < 2.0


def test_drive_pass_stops_when_pass_budget_is_spent() -> None:
    clock = FakeClock()
    page = FakePage(cards=12, load_more_visible=False, html="<budget/>")

    rendered = drive_catalogue_pass(
        page,
        TARGET_URL,
        _settings(element_timeout_seconds=10.0, pass_timeout_seconds=0.35, scroll_pause_ms=100),
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        rng=random.Random(6),
    )

    assert rendered.html == "<budget/>"
    assert clock.now >= 0.35
    assert clock.now <= 0.5


def test_drive_pass_raises_on_http_error_and_initial_timeout() -> None:
    clock = FakeClock()
    http_err_page = FakePage(http_status=503)
    with pytest.raises(PageFetchError) as http_exc:
        drive_catalogue_pass(
            http_err_page,
            TARGET_URL,
            _settings(),
            sleep=clock.sleep,
            monotonic=clock.monotonic,
            rng=random.Random(7),
        )
    assert http_exc.value.code == "http_503"

    empty_page = FakePage(cards=0, error_visible=False, end_marker=False)
    with pytest.raises(PageFetchError) as timeout_exc:
        drive_catalogue_pass(
            empty_page,
            TARGET_URL,
            _settings(element_timeout_seconds=0.2, scroll_pause_ms=50),
            sleep=clock.sleep,
            monotonic=clock.monotonic,
            rng=random.Random(8),
        )
    assert timeout_exc.value.code == "initial_timeout"


@pytest.mark.parametrize(
    ("request_url", "expected"),
    [
        ("http://127.0.0.1:8611/", True),
        ("http://127.0.0.1:8611/api/products?cursor=abc", True),
        ("http://127.0.0.1:8611/static/app.js", True),
        ("http://127.0.0.1:8612/api/products", False),
        ("https://127.0.0.1:8611/", False),
        ("http://localhost:8611/", False),
        ("https://other.test/script.js", False),
        ("http://user:marker@127.0.0.1:8611/", False),
        ("http://user:marker@127.0.0.1" + "\uff0f" + "path", False),
        ("data:text/plain,hello", False),
    ],
)
def test_same_origin_request_guard(request_url: str, expected: bool) -> None:
    allowed_origin = extract_origin(TARGET_URL)
    assert is_same_origin_request(request_url, allowed_origin) is expected


def test_playwright_source_requires_context_and_redacts_repr() -> None:
    source = PlaywrightSource(_settings(), sleep=lambda _s: None)
    assert "PlaywrightSource(" in repr(source)
    with pytest.raises(RuntimeError, match="context manager"):
        source.fetch(TARGET_URL)


def test_drive_pass_rejects_malformed_and_userinfo_url_before_goto() -> None:
    marker = "secret-pw-marker-731"
    clock = FakeClock()
    page = FakePage()

    malformed = "http://user:secret-pw-marker-731@127.0.0.1" + "\uff0f" + "path"
    with pytest.raises(ValueError, match="^invalid URL$") as exc_info:
        drive_catalogue_pass(
            page,
            malformed,
            _settings(),
            sleep=clock.sleep,
            monotonic=clock.monotonic,
            rng=random.Random(10),
        )
    assert marker not in str(exc_info.value)
    assert exc_info.value.__cause__ is None

    cred_url = "http://user:secret-pw-marker-731@127.0.0.1:8611/"
    with pytest.raises(ValueError, match="embedded credentials") as cred_exc:
        drive_catalogue_pass(
            page,
            cred_url,
            _settings(),
            sleep=clock.sleep,
            monotonic=clock.monotonic,
            rng=random.Random(10),
        )
    assert marker not in str(cred_exc.value)


@pytest.mark.parametrize(
    ("mode", "expected_code"),
    [
        ("disallow", "robots_disallowed"),
        ("5xx", "robots_unavailable"),
        ("timeout", "robots_unavailable"),
    ],
)
def test_playwright_source_defers_launch_when_robots_denies(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    expected_code: str,
) -> None:
    launch_calls = 0

    def spy_sync_playwright() -> object:
        nonlocal launch_calls
        launch_calls += 1
        raise AssertionError("sync_playwright must not be started when robots denies")

    monkeypatch.setattr(pw_mod, "sync_playwright", spy_sync_playwright)

    def handler(request: httpx.Request) -> httpx.Response:
        if mode == "disallow":
            return httpx.Response(200, text="User-agent: *\nDisallow: /\n")
        if mode == "5xx":
            return httpx.Response(503, text="service unavailable")
        raise httpx.ReadTimeout("timed out", request=request)

    settings = _settings()
    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        PlaywrightSource(settings, sleep=lambda _s: None) as source,
    ):
        gate = RobotsGate(client, settings.user_agent, timeout=5.0)
        result = scrape_catalogue(
            source,
            settings,
            robots=gate,
            sleep=lambda _s: None,
            rng=random.Random(42),
        )

    assert launch_calls == 0
    assert result.attempts == 0
    assert result.error_code == expected_code


@pytest.mark.parametrize(
    "mismatched_url",
    [
        "http://127.0.0.1:9999/",
        "https://127.0.0.1:8611/",
        "http://localhost:8611/",
    ],
)
def test_playwright_source_keeps_configured_origin_fixed_on_fetch(
    monkeypatch: pytest.MonkeyPatch,
    mismatched_url: str,
) -> None:
    launch_calls = 0

    def spy_sync_playwright() -> object:
        nonlocal launch_calls
        launch_calls += 1
        raise AssertionError("browser must not launch for mismatched target origin")

    monkeypatch.setattr(pw_mod, "sync_playwright", spy_sync_playwright)

    settings = _settings(target_url="http://127.0.0.1:8611/")
    with PlaywrightSource(settings, sleep=lambda _s: None) as source:
        with pytest.raises(ValueError, match="origin"):
            source.fetch(mismatched_url)
        assert source._allowed_origin == ("http", "127.0.0.1", 8611)

    assert launch_calls == 0


@pytest.mark.parametrize(
    ("location", "expected_next", "expected_blocked"),
    [
        ("/next?cursor=abc", "http://127.0.0.1:8611/next?cursor=abc", None),
        ("http://127.0.0.1:8611/other", "http://127.0.0.1:8611/other", None),
        ("http://127.0.0.1:9999/stolen", None, "http://127.0.0.1:9999"),
        ("https://127.0.0.1:8611/tls", None, "https://127.0.0.1:8611"),
        ("https://blocked.invalid/out", None, "https://blocked.invalid"),
        ("http://user:pass@127.0.0.1:8611/p", None, "invalid-origin"),
        ("http://user:pass@127.0.0.1" + "\uff0f" + "p", None, "invalid-origin"),
        ("javascript:alert(1)", None, "invalid-origin"),
        (None, None, "invalid-origin"),
        ("   ", None, "invalid-origin"),
    ],
)
def test_resolve_redirect_hop_enforces_same_origin(
    location: str | None,
    expected_next: str | None,
    expected_blocked: str | None,
) -> None:
    allowed_origin = extract_origin(TARGET_URL)
    next_url, blocked = resolve_redirect_hop(TARGET_URL, location, allowed_origin)
    assert next_url == expected_next
    assert blocked == expected_blocked


def test_playwright_source_blocks_service_workers_on_context_creation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_context_kwargs: dict[str, object] = {}

    class _DummyPage:
        def set_default_timeout(self, timeout_ms: int) -> None:
            _ = timeout_ms

        def set_default_navigation_timeout(self, timeout_ms: int) -> None:
            _ = timeout_ms

        def close(self) -> None:
            return

    class _DummyContext:
        def route(self, pattern: str, handler: object) -> None:
            _ = (pattern, handler)

        def route_web_socket(self, url: object, handler: object) -> None:
            _ = (url, handler)

        def add_init_script(self, script: str) -> None:
            _ = script

        def new_page(self) -> _DummyPage:
            return _DummyPage()

        def close(self) -> None:
            return

    class _DummyBrowser:
        def new_context(self, **kwargs: object) -> _DummyContext:
            captured_context_kwargs.update(kwargs)
            return _DummyContext()

        def close(self) -> None:
            return

    class _DummyChromium:
        def launch(self, *, headless: bool) -> _DummyBrowser:
            assert headless is True
            return _DummyBrowser()

    class _DummyPlaywright:
        chromium = _DummyChromium()

        def stop(self) -> None:
            return

    class _DummyManager:
        def start(self) -> _DummyPlaywright:
            return _DummyPlaywright()

    monkeypatch.setattr(pw_mod, "sync_playwright", _DummyManager)

    settings = _settings()
    with PlaywrightSource(settings, sleep=lambda _s: None) as source:
        source._ensure_browser()

    assert captured_context_kwargs == {
        "user_agent": settings.user_agent,
        "service_workers": "block",
    }


@pytest.mark.browser
def test_playwright_source_foreign_websocket_receives_no_connections(tmp_path: Path) -> None:
    accepted: list[object] = []
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    listener.settimeout(0.05)
    foreign_port = int(listener.getsockname()[1])
    stop = threading.Event()

    def _accept_loop() -> None:
        while not stop.is_set():
            try:
                conn, addr = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            accepted.append(addr)
            conn.close()

    thread = threading.Thread(target=_accept_loop, name="foreign-ws-listener", daemon=True)
    thread.start()
    page_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @page_app.get("/")
    def index() -> HTMLResponse:
        return HTMLResponse("<!doctype html><html><body><p>catalogue</p></body></html>")

    try:
        with serve_in_thread(page_app) as base:
            shop_settings = Settings(
                database_url=f"sqlite:///{tmp_path / 'ws.db'}",
                data_dir=tmp_path / "data",
                export_dir=tmp_path / "exports",
                target_url=f"{base}/",
                min_interval_seconds=0.0,
                nav_timeout_seconds=5.0,
                element_timeout_seconds=2.0,
                pass_timeout_seconds=5.0,
            )
            with PlaywrightSource(shop_settings, sleep=lambda _seconds: None) as source:
                page = source._ensure_browser()
                page.goto(base + "/", wait_until="domcontentloaded", timeout=5000)
                page.evaluate(
                    "(url) => { try { return new WebSocket(url).readyState; }"
                    " catch (err) { return String(err); } }",
                    f"ws://127.0.0.1:{foreign_port}/socket",
                )
                page.wait_for_timeout(400)
    finally:
        stop.set()
        listener.close()
        thread.join(timeout=1.0)

    assert accepted == []
