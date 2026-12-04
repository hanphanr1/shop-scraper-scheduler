"""Real headless-Chromium browser tests against the in-process demo shop (AC11, AC12)."""

from __future__ import annotations

import random
import time
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from tests.e2e.conftest import LiveShop
from tests.support.fake_render import render_catalogue

from demo_shop.faults import missing_price_product_id
from demo_shop.market import ShopProduct, market_date, snapshot
from shop_scraper.config import Settings
from shop_scraper.localserver import serve_in_thread
from shop_scraper.schemas import ProductRecord, RejectReason
from shop_scraper.scraper.parse import parse_catalogue
from shop_scraper.scraper.playwright_source import PlaywrightSource
from shop_scraper.scraper.robots import RobotsGate
from shop_scraper.scraper.scrape import scrape_catalogue
from shop_scraper.scraper.source import PageFetchError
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


def test_browser_blocks_cross_origin_redirect_chains_server_side(tmp_path: Path) -> None:
    second_server_hits: list[str] = []
    second_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)

    @second_app.api_route("/{full_path:path}", methods=["GET", "POST", "HEAD"])
    def catch_all(full_path: str) -> PlainTextResponse:
        second_server_hits.append(f"/{full_path}")
        return PlainTextResponse("foreign-server", status_code=200)

    with serve_in_thread(second_app, host="127.0.0.1", port=0) as second_base_url:
        target_app = FastAPI(
            docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False
        )

        @target_app.get("/robots.txt")
        def robots_txt() -> PlainTextResponse:
            return PlainTextResponse("User-agent: *\nAllow: /\n", status_code=200)

        @target_app.get("/")
        def root_redirect() -> RedirectResponse:
            return RedirectResponse(url=f"{second_base_url}/from-root", status_code=302)

        @target_app.get("/hop1")
        def hop1_redirect() -> RedirectResponse:
            return RedirectResponse(url="/hop2", status_code=302)

        @target_app.get("/hop2")
        def hop2_redirect() -> RedirectResponse:
            return RedirectResponse(url=f"{second_base_url}/from-hop2", status_code=302)

        @target_app.get("/api-page")
        def api_page() -> HTMLResponse:
            return HTMLResponse(
                '<!doctype html><html><body><main id="catalogue" data-market-date="2026-01-01">'
                '<article class="product-card" data-product-id="P0001">'
                '<h2 class="product-title"><a href="/product/P0001">Ok</a></h2>'
                '<p class="product-brand">Northwind Gear</p>'
                '<p class="product-price">€10.00</p>'
                '<p class="product-stock">In stock</p>'
                "</article>"
                '<p id="end-of-list" data-total="1">Showing all 1 products</p>'
                "</main></body></html>",
                status_code=200,
            )

        @target_app.get("/api/redirect-out")
        def api_redirect_out() -> RedirectResponse:
            return RedirectResponse(url=f"{second_base_url}/from-api", status_code=302)

        with serve_in_thread(target_app, host="127.0.0.1", port=0) as target_base_url:
            settings = Settings(
                database_url=f"sqlite:///{tmp_path / 'redir.db'}",
                data_dir=tmp_path / "data",
                export_dir=tmp_path / "exports",
                target_url=f"{target_base_url}/",
                min_interval_seconds=0.0,
                scroll_pause_ms=50,
                nav_timeout_seconds=5.0,
                element_timeout_seconds=2.0,
                pass_timeout_seconds=10.0,
                max_attempts=1,
            )

            api_fetch_script = (
                "window.addEventListener('DOMContentLoaded', function () {"
                "  fetch('/api/redirect-out').catch(function () {});"
                "});"
            )
            with PlaywrightSource(
                settings,
                sleep=time.sleep,
                rng=random.Random(201),
                init_scripts=(api_fetch_script,),
            ) as source:
                with pytest.raises(PageFetchError):
                    source.fetch(f"{target_base_url}/")

                with pytest.raises(PageFetchError):
                    source.fetch(f"{target_base_url}/hop1")

                rendered = source.fetch(f"{target_base_url}/api-page")
                assert "P0001" in rendered.html
                # Give any in-flight subresource redirect a brief beat before asserting.
                time.sleep(0.2)

                assert second_server_hits == []
                assert second_base_url in source.blocked_request_origins
                assert set(source.observed_request_origins) <= {target_base_url}
