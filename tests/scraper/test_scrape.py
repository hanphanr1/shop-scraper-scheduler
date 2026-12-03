"""Tests for PageSource, retry/backoff, merge-by-id, and robots short-circuit (AC8, AC10)."""

from __future__ import annotations

import random
from datetime import date
from pathlib import Path

import httpx

from shop_scraper.backoff import backoff_delay
from shop_scraper.config import Settings
from shop_scraper.schemas import RejectReason
from shop_scraper.scraper.robots import RobotsGate
from shop_scraper.scraper.scrape import ScrapeResult, scrape_catalogue
from shop_scraper.scraper.source import PageFetchError, RenderedPage

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "catalogue"
TARGET_URL = "http://127.0.0.1:8611/"


def _fixture(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


class StubSource:
    """Deterministic stub PageSource replaying a sequence of pages or exceptions."""

    def __init__(self, outcomes: list[RenderedPage | Exception]) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[str] = []

    def fetch(self, url: str) -> RenderedPage:
        self.calls.append(url)
        if not self._outcomes:
            raise AssertionError("StubSource ran out of outcomes")
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _robots_gate(status: int = 200, body: str = "User-agent: *\nAllow: /\n") -> RobotsGate:
    transport = httpx.MockTransport(lambda _req: httpx.Response(status, text=body))
    client = httpx.Client(transport=transport)
    return RobotsGate(client, "shop-scraper-scheduler/0.1 (+https://example.com/bot)", timeout=5.0)


def _settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "target_url": TARGET_URL,
        "max_attempts": 4,
        "min_interval_seconds": 1.0,
        "backoff_base_seconds": 0.5,
        "backoff_cap_seconds": 8.0,
    }
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


def test_rendered_page_repr_excludes_html_and_url_credentials() -> None:
    marker = "secret-url-cred-551"
    page = RenderedPage(
        html=f"<html><body>{marker}</body></html>",
        final_url="http://user:secret-url-cred-551@127.0.0.1:8611/?token=secret-url-cred-551",
        in_page_retries=1,
    )
    assert marker not in repr(page)
    assert marker not in str(page)


def test_robots_disallow_short_circuits_before_source_fetch() -> None:
    source = StubSource([RenderedPage(html=_fixture("day0_full.html"), final_url=TARGET_URL)])
    sleeps: list[float] = []
    gate = _robots_gate(200, "User-agent: *\nDisallow: /\n")

    result = scrape_catalogue(
        source,
        _settings(),
        robots=gate,
        sleep=sleeps.append,
        rng=random.Random(42),
    )

    assert isinstance(result, ScrapeResult)
    assert source.calls == []
    assert sleeps == []
    assert result.attempts == 0
    assert result.records == []
    assert result.complete is False
    assert result.error_code == "robots_disallowed"
    assert result.error_message is not None


def test_failure_then_success_stops_early_and_uses_seeded_backoff() -> None:
    source = StubSource(
        [
            PageFetchError("nav_timeout", "timed out"),
            RenderedPage(html=_fixture("day0_full.html"), final_url=TARGET_URL, in_page_retries=2),
        ]
    )
    sleeps: list[float] = []
    settings = _settings(
        min_interval_seconds=0.2, backoff_base_seconds=0.5, backoff_cap_seconds=8.0
    )

    expected_rng = random.Random(12345)
    expected_delay = max(0.2, backoff_delay(1, 0.5, 8.0, expected_rng))

    result = scrape_catalogue(
        source,
        settings,
        robots=_robots_gate(200, "User-agent: *\nAllow: /\n"),
        sleep=sleeps.append,
        rng=random.Random(12345),
    )

    assert result.attempts == 2
    assert result.in_page_retries == 2
    assert result.complete is True
    assert result.obs_day == date(2026, 1, 1)
    assert len(result.records) == 52
    assert result.rejects == []
    assert result.error_code is None
    assert result.error_message is None
    assert sleeps == [expected_delay]


def test_crawl_delay_raises_minimum_interval_between_attempts() -> None:
    source = StubSource(
        [
            PageFetchError("nav_timeout"),
            PageFetchError("nav_timeout"),
            RenderedPage(html=_fixture("day0_full.html"), final_url=TARGET_URL),
        ]
    )
    sleeps: list[float] = []
    settings = _settings(
        min_interval_seconds=0.5, backoff_base_seconds=0.2, backoff_cap_seconds=1.0
    )
    gate = _robots_gate(200, "User-agent: *\nAllow: /\nCrawl-delay: 3\n")

    result = scrape_catalogue(
        source,
        settings,
        robots=gate,
        sleep=sleeps.append,
        rng=random.Random(7),
    )

    assert result.attempts == 3
    assert len(sleeps) == 2
    assert all(delay >= 3.0 for delay in sleeps)


def test_merge_prefers_valid_record_over_prior_reject() -> None:
    source = StubSource(
        [
            RenderedPage(html=_fixture("missing_price.html"), final_url=TARGET_URL),
            RenderedPage(html=_fixture("day0_full.html"), final_url=TARGET_URL),
        ]
    )
    sleeps: list[float] = []

    result = scrape_catalogue(
        source,
        _settings(min_interval_seconds=0.0),
        robots=_robots_gate(),
        sleep=sleeps.append,
        rng=random.Random(9),
    )

    assert result.attempts == 2
    assert result.complete is True
    assert len(result.records) == 52
    assert result.rejects == []
    assert any(rec.product_id == "P0029" for rec in result.records)


def test_persistent_missing_price_exhausts_attempts_with_single_reject() -> None:
    html = _fixture("missing_price.html")
    source = StubSource([RenderedPage(html=html, final_url=TARGET_URL) for _ in range(4)])
    sleeps: list[float] = []

    result = scrape_catalogue(
        source,
        _settings(max_attempts=4, min_interval_seconds=0.0),
        robots=_robots_gate(),
        sleep=sleeps.append,
        rng=random.Random(11),
    )

    assert result.attempts == 4
    assert result.complete is True
    assert len(result.records) == 51
    assert len(result.rejects) == 1
    assert result.rejects[0].product_id == "P0029"
    assert result.rejects[0].reason is RejectReason.MISSING_PRICE
    assert result.error_code is None
    assert len(sleeps) == 3


def test_incomplete_pass_then_failures_produces_partial_result() -> None:
    source = StubSource(
        [
            RenderedPage(html=_fixture("incomplete.html"), final_url=TARGET_URL),
            PageFetchError("nav_timeout"),
            PageFetchError("nav_timeout"),
        ]
    )
    sleeps: list[float] = []

    result = scrape_catalogue(
        source,
        _settings(max_attempts=3, min_interval_seconds=0.0),
        robots=_robots_gate(),
        sleep=sleeps.append,
        rng=random.Random(13),
    )

    assert result.attempts == 3
    assert result.complete is False
    assert len(result.records) == 12
    assert result.rejects == []
    assert result.error_code is None


def test_all_attempts_failing_returns_sanitized_error_without_secrets() -> None:
    marker = "secret-err-token-909"
    source = StubSource(
        [
            PageFetchError(
                "nav_error",
                "failed on "
                "http://user:secret-err-token-909@127.0.0.1:8611/"
                "botsecret-err-token-909/x?secret=secret-err-token-909",
            ),
            RuntimeError(f"raw exception with {marker} and <html>secret page</html>"),
        ]
    )
    sleeps: list[float] = []

    result = scrape_catalogue(
        source,
        _settings(max_attempts=2, min_interval_seconds=0.0),
        robots=_robots_gate(),
        sleep=sleeps.append,
        rng=random.Random(15),
    )

    assert result.attempts == 2
    assert result.records == []
    assert result.complete is False
    assert result.error_code == "unexpected_error"
    assert result.error_message is not None
    assert len(result.error_message) <= 500
    assert marker not in result.error_message
    assert "<html>" not in result.error_message
    assert "secret=" not in result.error_message


def test_page_fetch_error_sanitizes_url_and_secrets_in_message() -> None:
    marker = "secret-fetch-marker-612"
    err = PageFetchError(
        "nav_error",
        "navigation failed for "
        "http://user:secret-fetch-marker-612@127.0.0.1:8611/"
        "botsecret-fetch-marker-612/?k=secret-fetch-marker-612",
    )
    assert err.code == "nav_error"
    assert marker not in str(err)
    assert marker not in err.sanitized_message
    assert "k=" not in err.sanitized_message

    rel_err = PageFetchError(
        "nav_error",
        "failed requesting /api/products?token=secret-fetch-marker-612",
    )
    assert marker not in rel_err.sanitized_message
    assert "token=" not in rel_err.sanitized_message


def test_scrape_catalogue_strips_credential_marker_from_all_outputs() -> None:
    marker = "synth-scrape-marker-7744"
    html = (
        '<main id="catalogue" data-market-date="2026-01-01">'
        '<article class="product-card" data-product-id="P0001">'
        '<h2 class="product-title">'
        '<a href="/product/P0001?token=synth-scrape-marker-7744">Trailhead Beanie</a>'
        "</h2>"
        '<p class="product-brand">Northwind Gear</p>'
        '<p class="product-price">€19.99</p>'
        '<p class="product-stock">In stock</p>'
        "</article>"
        '<article class="product-card" data-product-id="P0002">'
        '<h2 class="product-title">'
        '<a href="http://user:synth-scrape-marker-7744@127.0.0.1:8611/product/P0002">'
        "Bad Link Item</a>"
        "</h2>"
        '<p class="product-brand">Northwind Gear</p>'
        '<p class="product-price">€29.99</p>'
        '<p class="product-stock">In stock</p>'
        "</article>"
        '<p id="end-of-list" data-total="2">Showing all 2 products</p>'
        "</main>"
    )
    source = StubSource([RenderedPage(html=html, final_url=TARGET_URL)])
    result = scrape_catalogue(
        source,
        _settings(max_attempts=1, min_interval_seconds=0.0),
        robots=_robots_gate(),
        sleep=lambda _s: None,
        rng=random.Random(31),
    )

    assert len(result.records) == 1
    assert len(result.rejects) == 1
    assert result.rejects[0].reason is RejectReason.INVALID_URL
    assert marker not in repr(result)
    assert marker not in (result.error_message or "")
    for rec in result.records:
        assert marker not in repr(rec)
    for rej in result.rejects:
        assert marker not in (rej.product_id or "")
        assert marker not in rej.detail
        assert marker not in rej.raw


def test_duplicate_conflict_preserved_across_retries_and_cleared_by_clean_pass() -> None:
    dup_html = _fixture("duplicates.html")
    source_persistent = StubSource(
        [RenderedPage(html=dup_html, final_url=TARGET_URL) for _ in range(2)]
    )
    result_persistent = scrape_catalogue(
        source_persistent,
        _settings(max_attempts=2, min_interval_seconds=0.0),
        robots=_robots_gate(),
        sleep=lambda _s: None,
        rng=random.Random(19),
    )
    assert result_persistent.attempts == 2
    assert len(result_persistent.records) == 5
    assert len(result_persistent.rejects) == 1
    assert result_persistent.rejects[0].reason is RejectReason.DUPLICATE_CONFLICT

    source_recovered = StubSource(
        [
            RenderedPage(html=dup_html, final_url=TARGET_URL),
            RenderedPage(html=_fixture("day0_full.html"), final_url=TARGET_URL),
        ]
    )
    result_recovered = scrape_catalogue(
        source_recovered,
        _settings(max_attempts=3, min_interval_seconds=0.0),
        robots=_robots_gate(),
        sleep=lambda _s: None,
        rng=random.Random(21),
    )
    assert result_recovered.attempts == 2
    assert result_recovered.complete is True
    assert result_recovered.rejects == []
    assert len(result_recovered.records) == 52
