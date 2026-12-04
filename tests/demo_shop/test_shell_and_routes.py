"""Tests for demo-shop HTML shell, robots.txt, healthz, and bind guard (AC1, AC5)."""

from __future__ import annotations

import io
import ipaddress
import logging
import re
import sys
from typing import Any
from urllib.robotparser import RobotFileParser

import pytest
import uvicorn
from fastapi.testclient import TestClient

from demo_shop.app import create_app, run_shop, validate_bind_host
from demo_shop.market import snapshot
from demo_shop.words import BRANDS
from shop_scraper.config import ConfigError, ShopConfig

_EXTERNAL_URL_RE = re.compile(r"(?:https?:)?//", re.IGNORECASE)
_INLINE_SCRIPT_RE = re.compile(r"<script\b(?![^>]*\bsrc=)[^>]*>", re.IGNORECASE)


def test_shell_html_contains_no_catalogue_data_or_external_urls() -> None:
    cfg = ShopConfig(seed=20260101, catalogue_size=60, day=0)
    app = create_app(cfg)
    client = TestClient(app)

    root_resp = client.get("/")
    detail_resp = client.get("/product/P0001")

    assert root_resp.status_code == 200
    assert detail_resp.status_code == 200
    assert "text/html" in root_resp.headers["content-type"]
    assert root_resp.text == detail_resp.text

    html = root_resp.text
    # No product data in SSR shell (AC1)
    assert "P0001" not in html
    assert "article.product-card" not in html
    assert "product-card" not in html
    assert "end-of-list" not in html
    assert "In stock" not in html
    assert "Out of stock" not in html
    assert "€" not in html
    assert "$" not in html
    assert "£" not in html

    for brand in BRANDS:
        assert brand not in html
    for product in snapshot(cfg.seed, cfg.catalogue_size, 0):
        assert product.id not in html
        assert product.title not in html

    # No external URLs or inline scripts
    assert _EXTERNAL_URL_RE.search(html) is None
    assert _INLINE_SCRIPT_RE.search(html) is None
    assert 'href="/static/styles.css"' in html
    assert 'src="/static/app.js"' in html

    # Required shell hooks from DOM contract
    assert 'id="catalogue"' in html
    assert 'id="load-more"' in html
    assert 'id="list-error"' in html
    assert 'id="list-retry"' in html


def test_product_route_does_not_reflect_untrusted_path_segment() -> None:
    client = TestClient(create_app())
    marker = "UNEXPECTED_MARKER_9988"
    resp = client.get(f"/product/{marker}")
    assert resp.status_code == 200
    assert marker not in resp.text


def test_robots_txt_allows_catalogue_and_sets_crawl_delay() -> None:
    client = TestClient(create_app())
    resp = client.get("/robots.txt")
    assert resp.status_code == 200
    assert "text/plain" in resp.headers["content-type"]
    assert resp.text.strip() == "User-agent: *\nAllow: /\nCrawl-delay: 1"

    rp = RobotFileParser()
    rp.parse(resp.text.splitlines())
    assert rp.can_fetch("shop-scraper-scheduler/0.1", "/")
    assert rp.can_fetch("shop-scraper-scheduler/0.1", "/product/P0001")
    assert rp.crawl_delay("shop-scraper-scheduler/0.1") == 1


def test_healthz_reports_current_market_day_and_ignores_api_faults() -> None:
    app = create_app(ShopConfig(day=2, fault_error_burst=5))
    client = TestClient(app)

    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "market_day": 2}

    app.state.market.set_day(5)
    resp2 = client.get("/healthz")
    assert resp2.status_code == 200
    assert resp2.json() == {"status": "ok", "market_day": 5}


def test_bind_guard_refuses_non_loopback_without_container_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SCRAPER_ALLOW_CONTAINER_BIND", raising=False)
    non_loopback = str(ipaddress.IPv4Address(0xC6336401))

    assert validate_bind_host("127.0.0.1") == "127.0.0.1"
    assert validate_bind_host("localhost") == "localhost"

    for host in ("0.0.0.0", non_loopback, "shop.test"):
        with pytest.raises(ValueError, match="SCRAPER_ALLOW_CONTAINER_BIND"):
            validate_bind_host(host)
        with pytest.raises(ValueError, match="SCRAPER_ALLOW_CONTAINER_BIND"):
            create_app(ShopConfig(host=host))

    # Allowed when container flag is explicitly set via env or argument
    assert validate_bind_host("0.0.0.0", allow_container=True) == "0.0.0.0"
    monkeypatch.setenv("SCRAPER_ALLOW_CONTAINER_BIND", "1")
    app = create_app(ShopConfig(host="0.0.0.0"))
    assert app.state.config.host == "0.0.0.0"


def test_create_app_sanitizes_invalid_shop_env_without_echoing_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "synth-shop-secret-918273"
    monkeypatch.setenv("SHOP_CLOCK", secret)

    with pytest.raises(ConfigError) as exc_info:
        create_app()

    err = exc_info.value
    assert err.__cause__ is None
    for rendered in (str(err), repr(err), repr(err.errors()), err.json()):
        assert secret not in rendered


def test_http_responses_and_logs_never_echo_secrets_from_params_paths_or_headers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "synth-header-query-secret-554433"
    client = TestClient(create_app())
    headers = {"Authorization": f"Bearer {secret}", "X-Custom-Token": secret}

    with caplog.at_level("DEBUG"):
        responses = [
            client.get("/", headers=headers),
            client.get(f"/product/{secret}", headers=headers),
            client.get("/api/products", params={"limit": secret}, headers=headers),
            client.get("/api/products", params={"cursor": secret}, headers=headers),
            client.get(f"/api/products/{secret}", params={"day": secret}, headers=headers),
            client.get("/api/products/P0001", params={"day": secret}, headers=headers),
        ]

    for resp in responses:
        assert secret not in resp.text
        for h_val in resp.headers.values():
            assert secret not in h_val

    app_records = [r for r in caplog.records if not r.name.startswith(("httpx", "httpcore"))]
    for rec in app_records:
        assert secret not in rec.getMessage()


@pytest.mark.parametrize(
    "path",
    [
        "/api/products/",
        "/api/products/P0001/",
        "/product/P0001/",
        "/healthz/",
        "/robots.txt/",
    ],
)
def test_trailing_slash_does_not_redirect_or_echo_query_secret(path: str) -> None:
    secret = "synth-redirect-secret-667788"
    client = TestClient(create_app())
    resp = client.get(path, params={"limit": secret}, follow_redirects=False)

    assert resp.status_code == 404
    assert "location" not in {k.lower() for k in resp.headers}
    assert secret not in resp.text
    for h_val in resp.headers.values():
        assert secret not in h_val


def test_run_shop_redacts_uvicorn_error_traceback_and_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = "synth-uvicorn-tb-token-994411"
    stderr_buf = io.StringIO()
    logger_names = ("uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi")
    saved_state: dict[str, tuple[list[logging.Handler], int, bool]] = {}
    for name in logger_names:
        lg = logging.getLogger(name)
        saved_state[name] = (list(lg.handlers), lg.level, lg.propagate)

    called = False
    root = logging.getLogger()
    probe_formatter = logging.Formatter("%(message)s")
    probe_filter = logging.Filter()
    probe = logging.StreamHandler(io.StringIO())
    probe.setFormatter(probe_formatter)
    probe.addFilter(probe_filter)
    root.addHandler(probe)
    saved_root_handlers = [
        (handler, list(handler.filters), handler.formatter) for handler in root.handlers
    ]

    def fake_server_run(self: uvicorn.Server, sockets: Any = None) -> None:
        nonlocal called
        _ = sockets
        called = True
        self.started = True
        try:
            raise RuntimeError(f"upstream failed at http://127.0.0.1:8612/bot{token}/sendMessage")
        except RuntimeError:
            logging.getLogger("uvicorn.error").exception(
                "request error for http://127.0.0.1:8612/bot%s/getMe",
                token,
            )

    monkeypatch.setattr(sys, "stderr", stderr_buf)
    monkeypatch.setattr(uvicorn.Server, "run", fake_server_run)

    try:
        run_shop(ShopConfig())
    finally:
        for name, (handlers, level, propagate) in saved_state.items():
            lg = logging.getLogger(name)
            lg.handlers = handlers
            lg.level = level
            lg.propagate = propagate
        for handler, filters, formatter in saved_root_handlers:
            handler.filters = list(filters)
            handler.setFormatter(formatter)
        root.removeHandler(probe)

    assert called is True
    for handler, filters, formatter in saved_root_handlers:
        assert handler.formatter is formatter
        assert list(handler.filters) == filters
    output = stderr_buf.getvalue()
    assert "RuntimeError" in output
    assert "/bot[REDACTED]" in output
    assert token not in output
