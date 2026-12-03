"""Tests for the loopback-only in-thread ASGI server helper."""

from __future__ import annotations

import ipaddress

import httpx
import pytest
from fastapi import FastAPI

from shop_scraper.localserver import serve_in_thread


def _tiny_app() -> FastAPI:
    app = FastAPI()

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app


def test_serve_in_thread_serves_and_stops_cleanly() -> None:
    app = _tiny_app()
    with serve_in_thread(app) as base_url:
        assert base_url.startswith("http://127.0.0.1:")
        with httpx.Client(timeout=2.0) as client:
            resp = client.get(f"{base_url}/healthz")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}

    # After context exit, the server is stopped and refuses connections
    with httpx.Client(timeout=1.0) as client, pytest.raises(httpx.ConnectError):
        client.get(f"{base_url}/healthz")


def test_serve_in_thread_refuses_non_loopback_host() -> None:
    app = _tiny_app()
    non_loopback = str(ipaddress.IPv4Address(0xC6336401))
    for bad_host in ("0.0.0.0", non_loopback, "shop.test"):
        with pytest.raises(ValueError), serve_in_thread(app, host=bad_host):
            pytest.fail("serve_in_thread should have rejected non-loopback host")
