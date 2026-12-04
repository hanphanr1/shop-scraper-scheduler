"""Dashboard shell, bind guard, and security headers (AC27)."""

from __future__ import annotations

import asyncio
import io
import logging
import sys
from typing import Any

import pytest
import uvicorn
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from shop_scraper.config import Settings
from shop_scraper.dashboard.app import SecurityHeadersMiddleware, create_app, run_dashboard
from shop_scraper.db.engine import make_session_factory
from shop_scraper.logging_setup import configure_logging
from shop_scraper.schemas import TriggerOutcome

CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data:; connect-src 'self'; form-action 'self'; "
    "base-uri 'none'; frame-ancestors 'none'"
)


def _app(settings: Settings, factory: sessionmaker[Session]) -> Any:
    return create_app(settings, factory, lambda: TriggerOutcome.STARTED)


def _client(app: Any, base_url: str = "http://127.0.0.1") -> TestClient:
    return TestClient(app, base_url=base_url)


def test_healthz_and_root_redirect(settings: Settings, engine: Any) -> None:
    app = _app(settings, make_session_factory(engine))
    client = _client(app)

    health = client.get("/healthz")
    assert health.status_code == 200
    assert health.json() == {"status": "ok"}

    root = client.get("/", follow_redirects=False)
    assert root.status_code == 302
    assert root.headers["location"] == "/runs"

    runs = client.get("/runs")
    assert runs.status_code == 200
    assert "Runs" in runs.text
    assert "<!doctype html>" in runs.text.lower()


def test_security_headers_on_html_json_static_errors_and_unknown_host(
    settings: Settings,
    engine: Any,
) -> None:
    app = _app(settings, make_session_factory(engine))
    client = _client(app)
    secret = "synth-header-secret-918273"

    responses = [
        client.get("/healthz", headers={"Authorization": f"Bearer {secret}"}),
        client.get("/runs", headers={"X-Token": secret}),
        client.get("/static/styles.css"),
        client.get("/favicon.ico"),
        client.get("/missing-page", headers={"X-Token": secret}),
        client.post("/healthz"),
        client.get("/", follow_redirects=False),
    ]

    for resp in responses:
        assert resp.headers["content-security-policy"] == CSP
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["referrer-policy"] == "no-referrer"
        assert resp.headers["x-frame-options"] == "DENY"
        assert secret not in resp.text
        for value in resp.headers.values():
            assert secret not in value

    html = [resp for resp in responses if "text/html" in resp.headers.get("content-type", "")]
    assert html
    for resp in html:
        assert resp.headers["cache-control"] == "no-store"
        assert resp.headers["vary"] == "HX-Request, HX-History-Restore-Request"

    css = client.get("/static/styles.css")
    assert css.status_code == 200
    assert "text/css" in css.headers["content-type"]
    assert "cache-control" not in css.headers

    unknown = _client(app, "http://example.com")
    rejected = unknown.get("/healthz", headers={"X-Token": secret})
    assert rejected.status_code == 400
    assert secret not in rejected.text
    assert "example.com" not in rejected.text
    assert rejected.headers["content-security-policy"] == CSP


@pytest.mark.parametrize(
    "path",
    ["/healthz/", "/runs/", "/static/styles.css/"],
)
def test_trailing_slash_is_not_a_redirect(settings: Settings, engine: Any, path: str) -> None:
    app = _app(settings, make_session_factory(engine))
    client = _client(app)
    secret = "synth-redirect-secret-667788"
    resp = client.get(path, params={"q": secret}, follow_redirects=False)

    assert resp.status_code == 404
    assert "location" not in {key.lower() for key in resp.headers}
    assert secret not in resp.text
    for value in resp.headers.values():
        assert secret not in value


def test_localhost_host_is_allowed(settings: Settings, engine: Any) -> None:
    app = _app(settings, make_session_factory(engine))
    client = _client(app, "http://localhost")
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_run_dashboard_refuses_non_loopback_and_redacts_uvicorn_tracebacks(
    settings: Settings,
    engine: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory = make_session_factory(engine)
    public = Settings(
        database_url=settings.database_url,
        data_dir=settings.data_dir,
        export_dir=settings.export_dir,
        dashboard_host="0.0.0.0",
    )
    with pytest.raises(ValueError, match="SCRAPER_ALLOW_CONTAINER_BIND"):
        run_dashboard(public, factory, lambda: TriggerOutcome.STARTED)

    token = "synth-uvicorn-tb-token-994411"
    stderr_buf = io.StringIO()
    logger_names = ("uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi")
    saved_state: dict[str, tuple[list[logging.Handler], int, bool]] = {}
    for name in logger_names:
        logger = logging.getLogger(name)
        saved_state[name] = (list(logger.handlers), logger.level, logger.propagate)

    called = False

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
        run_dashboard(settings, factory, lambda: TriggerOutcome.STARTED)
    finally:
        for name, (handlers, level, propagate) in saved_state.items():
            logger = logging.getLogger(name)
            logger.handlers = handlers
            logger.level = level
            logger.propagate = propagate

    assert called is True
    output = stderr_buf.getvalue()
    assert "RuntimeError" in output
    assert "/bot[REDACTED]" in output
    assert token not in output


def test_security_headers_middleware_logs_unexpected_exception_without_secret(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "synth-mw-token-778899"

    async def explode(scope: dict[str, Any], receive: Any, send: Any) -> None:
        _ = (scope, receive, send)
        raise RuntimeError(f"upstream failed at http://127.0.0.1:8612/bot{secret}/sendMessage")

    root = logging.getLogger()
    saved_handlers = [
        (handler, list(handler.filters), handler.formatter) for handler in root.handlers
    ]
    configure_logging("INFO")
    caplog.set_level(logging.ERROR, logger="shop_scraper.dashboard.app")

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    messages: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    scope: dict[str, Any] = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/boom",
        "raw_path": b"/boom",
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 1234),
        "server": ("127.0.0.1", 8610),
    }
    try:
        asyncio.run(SecurityHeadersMiddleware(explode)(scope, receive, send))
    finally:
        for handler, filters, formatter in saved_handlers:
            handler.filters = list(filters)
            handler.setFormatter(formatter)
        root.handlers = [handler for handler, _filters, _formatter in saved_handlers]

    status = next(
        message["status"] for message in messages if message["type"] == "http.response.start"
    )
    body = b"".join(
        message.get("body", b"") for message in messages if message["type"] == "http.response.body"
    )
    assert status == 500
    assert body == b"Internal error"
    assert secret.encode() not in body
    assert "RuntimeError" in caplog.text
    assert "/bot[REDACTED]/sendMessage" in caplog.text
    assert secret not in caplog.text
