"""Self-hosted Telegram-style mock chat API for alert delivery and demos."""

from __future__ import annotations

import copy
import hmac
import json
import threading
from collections import deque
from http import HTTPStatus
from typing import Any, Final

import uvicorn
import uvicorn.logging
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from shop_scraper.clock import Clock, SystemClock
from shop_scraper.logging_setup import RedactingFilter, RedactingFormatterWrapper
from shop_scraper.netguard import require_loopback_bind

MAX_TEXT_LENGTH: Final[int] = 4096
_MAX_JSON_INT_DIGITS: Final[int] = 32

_BOT_IDENTITY: Final[dict[str, Any]] = {
    "id": 100001,
    "is_bot": True,
    "first_name": "Northwind Alerts",
    "username": "northwind_alerts_bot",
}


async def _read_raw_body(request: Request) -> bytes:
    """Read raw request bytes so the endpoint controls all payload parsing."""
    return await request.body()


def _status_description(status_code: int) -> str:
    try:
        return HTTPStatus(status_code).phrase
    except ValueError:
        return "Error"


def _error_response(
    status_code: int,
    description: str,
    *,
    parameters: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "ok": False,
        "error_code": status_code,
        "description": description,
    }
    if parameters is not None:
        body["parameters"] = parameters
    return JSONResponse(status_code=status_code, content=body, headers=headers)


def _unauthorized_response() -> JSONResponse:
    return _error_response(401, "Unauthorized")


def _bad_request_response(description: str) -> JSONResponse:
    return _error_response(400, description)


def _fault_response(status_code: int, retry_after: int) -> JSONResponse:
    description = _status_description(status_code)
    if status_code == 429:
        effective_retry_after = max(0, retry_after)
        return _error_response(
            429,
            description,
            parameters={"retry_after": effective_retry_after},
            headers={"Retry-After": str(effective_retry_after)},
        )
    return _error_response(status_code, description)


def _is_valid_token(candidate: str, expected_bytes: bytes) -> bool:
    return hmac.compare_digest(candidate.encode("utf-8"), expected_bytes)


def _is_valid_utf8_str(value: str) -> bool:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _parse_bounded_int(number: str) -> int:
    """Parse a JSON integer, rejecting digit strings longer than 32 characters."""
    digits = number[1:] if number.startswith("-") else number
    if len(digits) > _MAX_JSON_INT_DIGITS:
        raise ValueError("integer exceeds digit limit")
    return int(number)


def _parse_send_message_payload(
    raw_body: bytes,
    *,
    expected_token: str,
) -> tuple[str | int, str] | JSONResponse:
    try:
        decoded = raw_body.decode("utf-8")
        payload = json.loads(decoded, parse_int=_parse_bounded_int)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return _bad_request_response("Bad Request: invalid JSON payload")

    if not isinstance(payload, dict):
        return _bad_request_response("Bad Request: JSON object required")

    chat_id = payload.get("chat_id")
    if isinstance(chat_id, bool) or not isinstance(chat_id, (str, int)):
        return _bad_request_response("Bad Request: chat_id is required")
    if isinstance(chat_id, str):
        if not chat_id.strip():
            return _bad_request_response("Bad Request: chat_id must not be empty")
        if not _is_valid_utf8_str(chat_id):
            return _bad_request_response("Bad Request: chat_id must be valid UTF-8")
    if expected_token in str(chat_id):
        return _bad_request_response("Bad Request: chat_id must not contain bot token")

    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        return _bad_request_response("Bad Request: message text is empty")
    if not _is_valid_utf8_str(text):
        return _bad_request_response("Bad Request: message text must be valid UTF-8")
    if len(text) > MAX_TEXT_LENGTH:
        return _bad_request_response(
            f"Bad Request: message text exceeds {MAX_TEXT_LENGTH} characters"
        )
    if expected_token in text:
        return _bad_request_response("Bad Request: message text must not contain bot token")

    return chat_id, text


def create_app(
    token: str,
    *,
    clock: Clock | None = None,
    retry_after: int = 1,
) -> FastAPI:
    """Create the mock chat FastAPI application.

    Exposes ``app.state.messages`` (recorded messages), ``app.state.fail_plan``
    (queued status codes for fault injection), and ``app.state.retry_after``
    (seconds returned on 429 responses).
    """
    if not isinstance(token, str) or not token.strip():
        raise ValueError("bot token must be a non-empty string")
    if isinstance(retry_after, bool) or retry_after < 0:
        raise ValueError("retry_after must be a non-negative integer")

    expected_token_bytes = token.encode("utf-8")
    effective_clock: Clock = clock if clock is not None else SystemClock()
    lock = threading.Lock()
    next_message_id = 1

    app = FastAPI(
        title="Mock Chat API",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )
    app.state.messages = []
    app.state.fail_plan = deque()
    app.state.retry_after = retry_after

    def _handle_validation_error(_request: Request, _exc: Exception) -> JSONResponse:
        return _bad_request_response("Bad Request")

    def _handle_http_exception(_request: Request, exc: Exception) -> JSONResponse:
        status_code = exc.status_code if isinstance(exc, StarletteHTTPException) else 500
        return _error_response(status_code, _status_description(status_code))

    def _handle_unexpected_error(_request: Request, _exc: Exception) -> JSONResponse:
        return _error_response(500, "Internal Server Error")

    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(StarletteHTTPException, _handle_http_exception)
    app.add_exception_handler(Exception, _handle_unexpected_error)

    @app.post("/bot{bot_token}/sendMessage")
    def send_message(
        bot_token: str,
        request: Request,
        raw_body: bytes = Depends(_read_raw_body),
    ) -> JSONResponse:
        nonlocal next_message_id

        if not _is_valid_token(bot_token, expected_token_bytes):
            return _unauthorized_response()

        planned_status: int | None = None
        current_retry_after = 1
        with lock:
            fail_plan: deque[int] = request.app.state.fail_plan
            if fail_plan:
                planned_status = int(fail_plan.popleft())
                current_retry_after = int(request.app.state.retry_after)

        if planned_status is not None:
            return _fault_response(planned_status, current_retry_after)

        parsed = _parse_send_message_payload(raw_body, expected_token=token)
        if isinstance(parsed, JSONResponse):
            return parsed
        chat_id, text = parsed

        with lock:
            message_id = next_message_id
            timestamp = int(effective_clock.now().timestamp())
            record: dict[str, Any] = {
                "message_id": message_id,
                "chat": {"id": chat_id},
                "text": text,
                "date": timestamp,
            }
            response = JSONResponse(
                status_code=200,
                content={
                    "ok": True,
                    "result": copy.deepcopy(record),
                },
            )
            next_message_id += 1
            messages: list[dict[str, Any]] = request.app.state.messages
            messages.append(record)

        return response

    @app.get("/bot{bot_token}/getMe")
    def get_me(bot_token: str) -> JSONResponse:
        if not _is_valid_token(bot_token, expected_token_bytes):
            return _unauthorized_response()
        return JSONResponse(
            status_code=200,
            content={"ok": True, "result": dict(_BOT_IDENTITY)},
        )

    @app.get("/bot{bot_token}/messages")
    def list_messages(bot_token: str, request: Request) -> JSONResponse:
        if not _is_valid_token(bot_token, expected_token_bytes):
            return _unauthorized_response()
        with lock:
            messages: list[dict[str, Any]] = request.app.state.messages
            snapshot = copy.deepcopy(list(messages))
        return JSONResponse(
            status_code=200,
            content={"ok": True, "result": snapshot},
        )

    @app.get("/healthz")
    def healthz() -> JSONResponse:
        return JSONResponse(status_code=200, content={"status": "ok"})

    return app


def _build_uvicorn_log_config(token: str) -> dict[str, Any]:
    """Build a Uvicorn dictConfig that redacts bot paths and the configured token."""
    secrets = (token,)

    def _make_filter() -> RedactingFilter:
        return RedactingFilter(secrets)

    def _make_default_formatter(
        *,
        fmt: str = "%(levelprefix)s %(message)s",
        use_colors: bool | None = None,
    ) -> RedactingFormatterWrapper:
        return RedactingFormatterWrapper(
            uvicorn.logging.DefaultFormatter(fmt=fmt, use_colors=use_colors),
            secrets,
        )

    def _make_access_formatter(
        *,
        fmt: str = '%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s',
        use_colors: bool | None = None,
    ) -> RedactingFormatterWrapper:
        return RedactingFormatterWrapper(
            uvicorn.logging.AccessFormatter(fmt=fmt, use_colors=use_colors),
            secrets,
        )

    return {
        "version": 1,
        "disable_existing_loggers": False,
        "filters": {
            "redacting": {"()": _make_filter},
        },
        "formatters": {
            "default": {
                "()": _make_default_formatter,
                "fmt": "%(levelprefix)s %(message)s",
                "use_colors": False,
            },
            "access": {
                "()": _make_access_formatter,
                "fmt": '%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s',
                "use_colors": False,
            },
        },
        "handlers": {
            "default": {
                "class": "logging.StreamHandler",
                "formatter": "default",
                "filters": ["redacting"],
                "stream": "ext://sys.stderr",
            },
            "access": {
                "class": "logging.StreamHandler",
                "formatter": "access",
                "filters": ["redacting"],
                "stream": "ext://sys.stdout",
            },
        },
        "loggers": {
            "uvicorn": {
                "handlers": ["default"],
                "level": "WARNING",
                "propagate": False,
            },
            "uvicorn.error": {
                "handlers": ["default"],
                "level": "WARNING",
                "propagate": False,
            },
            "uvicorn.access": {
                "handlers": [],
                "level": "WARNING",
                "propagate": False,
            },
        },
    }


def run_server(
    token: str,
    host: str = "127.0.0.1",
    port: int = 8612,
    *,
    allow_container: bool = False,
) -> None:
    """Serve the mock chat API on a guarded host with redacted, access-log-free Uvicorn logging."""
    safe_host = require_loopback_bind(host, allow_container=allow_container)
    app = create_app(token)
    uvicorn.run(
        app,
        host=safe_host,
        port=port,
        access_log=False,
        log_level="warning",
        log_config=_build_uvicorn_log_config(token),
    )
