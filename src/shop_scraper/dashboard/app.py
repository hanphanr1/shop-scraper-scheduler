"""FastAPI application for the loopback run-history dashboard."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader
from sqlalchemy.orm import Session, sessionmaker
from starlette.exceptions import HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.templating import Jinja2Templates
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from shop_scraper.config import Settings
from shop_scraper.dashboard.params import InvalidQuery, QueryEncodingError, decode_query
from shop_scraper.dashboard.routes_alerts import router as alerts_router
from shop_scraper.dashboard.routes_changes import router as changes_router
from shop_scraper.dashboard.routes_products import router as products_router
from shop_scraper.dashboard.routes_runs import router as runs_router
from shop_scraper.logging_setup import (
    KeyValueFormatter,
    RedactingFilter,
    RedactingFormatterWrapper,
)
from shop_scraper.netguard import require_loopback_bind
from shop_scraper.schemas import TriggerOutcome

_PACKAGE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = _PACKAGE_DIR / "templates"
STATIC_DIR = _PACKAGE_DIR / "static"
FAVICON_PATH = STATIC_DIR / "favicon.svg"
logger = logging.getLogger(__name__)

CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data:; connect-src 'self'; form-action 'self'; "
    "base-uri 'none'; frame-ancestors 'none'"
)

_SECURITY_HEADER_NAMES = frozenset(
    {
        b"content-security-policy",
        b"x-content-type-options",
        b"referrer-policy",
        b"x-frame-options",
        b"cache-control",
        b"vary",
    }
)


def _apply_security_headers(raw_headers: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    content_type = ""
    kept: list[tuple[bytes, bytes]] = []
    for key, value in raw_headers:
        lowered = key.lower()
        if lowered == b"content-type":
            content_type = value.decode("latin-1")
        if lowered in _SECURITY_HEADER_NAMES:
            continue
        kept.append((key, value))
    kept.extend(
        (
            (b"content-security-policy", CSP.encode("ascii")),
            (b"x-content-type-options", b"nosniff"),
            (b"referrer-policy", b"no-referrer"),
            (b"x-frame-options", b"DENY"),
        )
    )
    if content_type.lower().startswith("text/html"):
        kept.append((b"cache-control", b"no-store"))
        kept.append((b"vary", b"HX-Request, HX-History-Restore-Request"))
    return kept


class QueryEncodingMiddleware:
    """Reject query strings that are not strict UTF-8 before a route reads them."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        raw = scope.get("query_string", b"")
        if isinstance(raw, (bytes, bytearray)) and raw:
            try:
                decode_query(bytes(raw))
            except QueryEncodingError:
                response = JSONResponse({"error": "bad_request"}, status_code=400)
                await response(scope, receive, send)
                return
            except InvalidQuery:
                response = JSONResponse({"error": "invalid_query"}, status_code=422)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


class SecurityHeadersMiddleware:
    """Attach the dashboard security headers to every HTTP response, including errors."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = False

        async def send_with_headers(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = _apply_security_headers(list(message.get("headers", [])))
                message = {**message, "headers": headers}
            await send(message)

        path = scope.get("path", "")
        if isinstance(path, str) and len(path) > 1 and path.endswith("/"):
            response = HTMLResponse("Not found", status_code=404)
            await response(scope, receive, send_with_headers)
            return

        try:
            await self.app(scope, receive, send_with_headers)
        except Exception:
            logger.exception("unhandled dashboard error")
            if started:
                raise
            response = HTMLResponse("Internal error", status_code=500)
            await response(scope, receive, send_with_headers)


def _templates() -> Jinja2Templates:
    env = Environment(autoescape=True, loader=FileSystemLoader(str(TEMPLATES_DIR)))
    return Jinja2Templates(env=env)


def _install_uvicorn_redaction() -> None:
    """Apply final-output redaction to Uvicorn's effective error and server handlers."""
    redactor = RedactingFilter()
    seen: set[int] = set()
    for logger_name in ("uvicorn", "uvicorn.error", "uvicorn.asgi", ""):
        logger: logging.Logger | None = logging.getLogger(logger_name)
        while logger is not None:
            for handler in logger.handlers:
                handler_id = id(handler)
                if handler_id in seen:
                    continue
                seen.add(handler_id)
                handler.filters = [
                    item for item in handler.filters if not isinstance(item, RedactingFilter)
                ]
                handler.addFilter(redactor)
                current = handler.formatter
                if isinstance(current, (KeyValueFormatter, RedactingFormatterWrapper)):
                    continue
                inner = current if current is not None else logging.Formatter()
                handler.setFormatter(RedactingFormatterWrapper(inner))
            if not logger.propagate:
                break
            logger = logger.parent


def create_app(
    settings: Settings,
    session_factory: sessionmaker[Session],
    run_trigger: Callable[[], TriggerOutcome],
) -> FastAPI:
    """Create the run-history dashboard application."""
    templates = _templates()
    app = FastAPI(
        title="Run history",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )
    app.state.settings = settings
    app.state.session_factory = session_factory
    app.state.run_trigger = run_trigger
    app.state.templates = templates

    @app.exception_handler(HTTPException)
    async def handle_http_exception(request: Request, exc: HTTPException) -> Response:
        if exc.status_code == 404:
            return templates.TemplateResponse(
                request,
                "not_found.html",
                {"request": request},
                status_code=404,
            )
        if exc.status_code == 405:
            return JSONResponse({"error": "method_not_allowed"}, status_code=405)
        return JSONResponse({"error": "error"}, status_code=exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        _ = (request, exc)
        return JSONResponse({"error": "invalid_query"}, status_code=422)

    @app.exception_handler(InvalidQuery)
    async def handle_invalid_query(request: Request, exc: InvalidQuery) -> JSONResponse:
        _ = (request, exc)
        return JSONResponse({"error": "invalid_query"}, status_code=422)

    @app.exception_handler(QueryEncodingError)
    async def handle_query_encoding(request: Request, exc: QueryEncodingError) -> JSONResponse:
        _ = (request, exc)
        return JSONResponse({"error": "bad_request"}, status_code=400)

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> FileResponse:
        return FileResponse(FAVICON_PATH, media_type="image/svg+xml")

    @app.get("/healthz")
    def healthz() -> JSONResponse:
        return JSONResponse({"status": "ok"})

    @app.get("/")
    def root() -> RedirectResponse:
        return RedirectResponse(url="/runs", status_code=302)

    app.include_router(runs_router)
    app.include_router(products_router)
    app.include_router(changes_router)
    app.include_router(alerts_router)

    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=list(settings.dashboard_allowed_hosts),
    )
    app.add_middleware(QueryEncodingMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    return app


def run_dashboard(
    settings: Settings,
    session_factory: sessionmaker[Session],
    run_trigger: Callable[[], TriggerOutcome],
    *,
    allow_container: bool | None = None,
) -> None:
    """Serve the dashboard on the loopback address unless container bind is allowed."""
    allowed = settings.allow_container_bind if allow_container is None else allow_container
    safe_host = require_loopback_bind(settings.dashboard_host, allow_container=allowed)
    app = create_app(settings, session_factory, run_trigger)
    server_config = uvicorn.Config(
        app=app,
        host=safe_host,
        port=settings.dashboard_port,
        log_level="info",
        access_log=False,
    )
    _install_uvicorn_redaction()
    uvicorn.Server(server_config).run()
