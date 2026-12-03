"""Real headless-Chromium browser tests against the in-process demo shop (AC11, AC12)."""

from __future__ import annotations

import random
import time

import httpx
import pytest
from tests.e2e.conftest import LiveShop
from tests.support.fake_render import render_catalogue

from demo_shop.faults import missing_price_product_id
from demo_shop.market import ShopProduct, market_date, snapshot
from shop_scraper.config import Settings
from shop_scraper.schemas import ProductRecord, RejectReason
from shop_scraper.scraper.parse import parse_catalogue
from shop_scraper.scraper.playwright_source import PlaywrightSource
from shop_scraper.scraper.robots import RobotsGate
from shop_scraper.scraper.scrape import scrape_catalogue
from shop_scraper.scraper.validate import validate_items

pytestmark = pytest.mark.browser


def _expected_records(live_shop: LiveShop, day: int = 0) -> list[ProductRecord]:
    cfg = live_shop.app.state.config
    products: list[ShopProduct] = snapshot(cfg.seed, cfg.catalogue_size, day)
    return [
        ProductRecord(
            product_id=item.id,
            title=item.title,
            brand=item.brand,
            price_minor=item.price_minor,
            currency=item.currency,
            stock=item.stock,
            url=f"{live_shop.base_url}{item.url}",
        )
        for item in products
    ]


def test_browser_extracts_exact_snapshot_by_scroll_and_detail_route_and_parity(
    live_shop: LiveShop,
    browser_settings: Settings,
) -> None:
    expected = _expected_records(live_shop, day=0)
    cfg = live_shop.app.state.config
    snap = snapshot(cfg.seed, cfg.catalogue_size, 0)

    with (
        httpx.Client() as http_client,
        PlaywrightSource(browser_settings, sleep=time.sleep, rng=random.Random(101)) as source,
    ):
        robots = RobotsGate(
            http_client,
            browser_settings.user_agent,
            timeout=browser_settings.robots_timeout_seconds,
        )
        rendered = source.fetch(browser_settings.target_url)

        # AC11 parity: parsing the real DOM equals parsing fake_render output.
        real_parsed = parse_catalogue(rendered.html, browser_settings.target_url)
        fake_html = render_catalogue(snap, market_date(0), complete=True)
        fake_parsed = parse_catalogue(fake_html, browser_settings.target_url)
        assert real_parsed == fake_parsed

        real_records, real_rejects = validate_items(real_parsed.items, browser_settings.target_url)
        fake_records, fake_rejects = validate_items(fake_parsed.items, browser_settings.target_url)
        assert real_rejects == []
        assert fake_rejects == []
        assert real_records == fake_records == expected

        # AC11 detail route opens and renders product information.
        first_item = snap[0]
        source.page.locator(f'article.product-card[data-product-id="{first_item.id}"] a').click()
        detail_card = source.page.locator(f'article.detail-card[data-product-id="{first_item.id}"]')
        detail_card.wait_for(state="visible", timeout=5000)
        assert source.page.url == f"{live_shop.base_url}/product/{first_item.id}"
        assert detail_card.locator(".detail-title").text_content() == first_item.title
        assert detail_card.locator(".detail-brand").text_content() == first_item.brand

        # Full scrape_catalogue run against the shop returns exact day-0 snapshot.
        result = scrape_catalogue(
            source,
            browser_settings,
            robots=robots,
            sleep=time.sleep,
            rng=random.Random(102),
        )
        assert result.complete is True
        assert result.attempts == 1
        assert result.rejects == []
        assert result.obs_day == market_date(0)
        assert result.records == expected


def test_browser_load_more_fallback_without_intersection_observer(
    live_shop: LiveShop,
    browser_settings: Settings,
) -> None:
    expected = _expected_records(live_shop, day=0)
    with (
        httpx.Client() as http_client,
        PlaywrightSource(
            browser_settings,
            sleep=time.sleep,
            rng=random.Random(103),
            init_scripts=("delete window.IntersectionObserver;",),
        ) as source,
    ):
        robots = RobotsGate(
            http_client,
            browser_settings.user_agent,
            timeout=browser_settings.robots_timeout_seconds,
        )
        result = scrape_catalogue(
            source,
            browser_settings,
            robots=robots,
            sleep=time.sleep,
            rng=random.Random(103),
        )

    assert result.complete is True
    assert result.attempts == 1
    assert result.rejects == []
    assert result.records == expected


def test_browser_recovers_from_error_burst_and_latency(
    live_shop: LiveShop,
    browser_settings: Settings,
) -> None:
    expected = _expected_records(live_shop, day=0)
    live_shop.app.state.faults.error_burst = 2
    live_shop.app.state.faults.latency_ms = 80

    with (
        httpx.Client() as http_client,
        PlaywrightSource(browser_settings, sleep=time.sleep, rng=random.Random(104)) as source,
    ):
        robots = RobotsGate(
            http_client,
            browser_settings.user_agent,
            timeout=browser_settings.robots_timeout_seconds,
        )
        result = scrape_catalogue(
            source,
            browser_settings,
            robots=robots,
            sleep=time.sleep,
            rng=random.Random(104),
        )

    assert result.complete is True
    assert result.rejects == []
    assert result.in_page_retries >= 2
    assert result.records == expected


def test_browser_persistent_missing_price_ends_partial_with_one_reject(
    live_shop: LiveShop,
    browser_settings: Settings,
) -> None:
    cfg = live_shop.app.state.config
    snap = snapshot(cfg.seed, cfg.catalogue_size, 0)
    omitted_id = missing_price_product_id(cfg.seed, 0, snap)
    assert omitted_id is not None

    live_shop.app.state.faults.missing_price_loads = -1
    short_settings = browser_settings.model_copy(update={"max_attempts": 2})

    with (
        httpx.Client() as http_client,
        PlaywrightSource(short_settings, sleep=time.sleep, rng=random.Random(105)) as source,
    ):
        robots = RobotsGate(
            http_client,
            short_settings.user_agent,
            timeout=short_settings.robots_timeout_seconds,
        )
        result = scrape_catalogue(
            source,
            short_settings,
            robots=robots,
            sleep=time.sleep,
            rng=random.Random(105),
        )

    assert result.attempts == 2
    assert result.complete is True
    assert len(result.records) == len(snap) - 1
    assert all(rec.product_id != omitted_id for rec in result.records)
    assert len(result.rejects) == 1
    assert result.rejects[0].product_id == omitted_id
    assert result.rejects[0].reason is RejectReason.MISSING_PRICE
    assert result.error_code is None


def test_browser_reorder_fault_returns_same_record_set(
    live_shop: LiveShop,
    browser_settings: Settings,
) -> None:
    expected_by_id = {rec.product_id: rec for rec in _expected_records(live_shop, day=0)}
    live_shop.app.state.faults.reorder = True

    with (
        httpx.Client() as http_client,
        PlaywrightSource(browser_settings, sleep=time.sleep, rng=random.Random(106)) as source,
    ):
        robots = RobotsGate(
            http_client,
            browser_settings.user_agent,
            timeout=browser_settings.robots_timeout_seconds,
        )
        first = scrape_catalogue(
            source,
            browser_settings,
            robots=robots,
            sleep=time.sleep,
            rng=random.Random(106),
        )
        second = scrape_catalogue(
            source,
            browser_settings,
            robots=robots,
            sleep=time.sleep,
            rng=random.Random(107),
        )

    assert first.complete is True
    assert second.complete is True
    assert first.rejects == []
    assert second.rejects == []
    assert [r.product_id for r in first.records] != [r.product_id for r in second.records]
    assert {r.product_id: r for r in first.records} == expected_by_id
    assert {r.product_id: r for r in second.records} == expected_by_id


def test_browser_enforces_same_origin_route_guard_and_user_agent(
    live_shop: LiveShop,
    browser_settings: Settings,
) -> None:
    cross_origin_script = (
        "window.addEventListener('DOMContentLoaded', function () {"
        "  fetch('https://blocked.invalid/probe.json').catch(function () {});"
        "});"
    )
    with (
        httpx.Client() as http_client,
        PlaywrightSource(
            browser_settings,
            sleep=time.sleep,
            rng=random.Random(108),
            init_scripts=(cross_origin_script,),
        ) as source,
    ):
        robots = RobotsGate(
            http_client,
            browser_settings.user_agent,
            timeout=browser_settings.robots_timeout_seconds,
        )
        result = scrape_catalogue(
            source,
            browser_settings,
            robots=robots,
            sleep=time.sleep,
            rng=random.Random(108),
        )

    assert result.complete is True
    assert source.observed_request_origins
    assert set(source.observed_request_origins) <= {live_shop.base_url}
    assert "https://blocked.invalid" in source.blocked_request_origins
    assert live_shop.user_agents
    assert set(live_shop.user_agents) == {browser_settings.user_agent}
    assert "/robots.txt" in live_shop.request_paths
    assert "/api/products" in live_shop.request_paths
