"""Request helpers for dashboard routes."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, cast

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker
from starlette.requests import Request
from starlette.responses import Response

from shop_scraper.config import Settings


def render(
    request: Request,
    name: str,
    context: dict[str, Any] | None = None,
    status_code: int = 200,
) -> Response:
    """Render an autoescaped template."""
    templates = request.app.state.templates
    rendered = templates.TemplateResponse(request, name, context or {}, status_code=status_code)
    return cast(Response, rendered)


def not_found(request: Request) -> Response:
    """Fixed not-found page that does not echo the request."""
    return render(request, "not_found.html", status_code=404)


def wants_fragment(request: Request) -> bool:
    """True when htmx wants a partial and this is not a history restore."""
    hx_request = request.headers.get("hx-request", "")
    restore = request.headers.get("hx-history-restore-request", "")
    return hx_request == "true" and restore != "true"


def display_secrets(settings: Settings) -> tuple[str, ...]:
    """Configured secret values that must be stripped from rendered pages."""
    token = settings.chat_bot_token
    if token is None:
        return ()
    raw = token.get_secret_value()
    if not raw:
        return ()
    return (raw,)


@contextmanager
def read_session(factory: sessionmaker[Session]) -> Iterator[Session]:
    """Open a short read-only session and always release it."""
    session = factory()
    dialect = ""
    try:
        bind = session.get_bind()
        dialect = bind.dialect.name
        if dialect == "sqlite":
            session.execute(text("PRAGMA query_only=ON"))
        elif dialect == "postgresql":
            session.execute(text("SET TRANSACTION READ ONLY"))
        yield session
    finally:
        try:
            if dialect == "sqlite":
                session.execute(text("PRAGMA query_only=OFF"))
        finally:
            session.close()
