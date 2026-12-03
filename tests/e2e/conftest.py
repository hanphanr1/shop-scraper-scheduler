"""Shared fixtures for offline headless-Chromium browser tests."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi import FastAPI, Request, Response

from demo_shop.app import create_app as create_shop_app
from shop_scraper.config import Settings, ShopConfig
from shop_scraper.localserver import serve_in_thread


@dataclass
class LiveShop:
    """In-process demo shop running on a loopback ephemeral port."""

    app: FastAPI
    base_url: str
    user_agents: list[str]
    request_paths: list[str]


@pytest.fixture(scope="module")
def _live_shop_server() -> Iterator[LiveShop]:
    app = create_shop_app(ShopConfig())
    user_agents: list[str] = []
    request_paths: list[str] = []

    @app.middleware("http")
    async def record_request_headers(
        request: Request,
        call_next: object,
    ) -> Response:
        user_agents.append(request.headers.get("user-agent", ""))
        request_paths.append(request.url.path)
        assert callable(call_next)
        response = await call_next(request)
        assert isinstance(response, Response)
        return response

    with serve_in_thread(app, host="127.0.0.1", port=0) as base_url:
        yield LiveShop(
            app=app,
            base_url=base_url,
            user_agents=user_agents,
            request_paths=request_paths,
        )


@pytest.fixture
def live_shop(_live_shop_server: LiveShop) -> LiveShop:
    """Reset shop state and request logs before each browser test."""
    _live_shop_server.app.state.faults.reset()
    _live_shop_server.app.state.market.set_day(0)
    _live_shop_server.user_agents.clear()
    _live_shop_server.request_paths.clear()
    return _live_shop_server


@pytest.fixture
def browser_settings(live_shop: LiveShop, tmp_path: Path) -> Settings:
    """Fast, offline Settings configured against the in-process live_shop."""
    return Settings(
        database_url=f"sqlite:///{tmp_path / 'browser.db'}",
        data_dir=tmp_path / "data",
        export_dir=tmp_path / "exports",
        target_url=f"{live_shop.base_url}/",
        min_interval_seconds=0.05,
        scroll_pause_ms=50,
        nav_timeout_seconds=10.0,
        element_timeout_seconds=5.0,
        pass_timeout_seconds=30.0,
        inpage_retries=3,
        max_attempts=4,
        backoff_base_seconds=0.05,
        backoff_cap_seconds=0.2,
    )
