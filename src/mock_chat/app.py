"""Self-hosted Telegram-style mock chat API for alert delivery and demos."""

from __future__ import annotations

import hmac
import json
import threading
from collections import deque
from typing import Any, Final

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from shop_scraper.clock import Clock, SystemClock

MAX_TEXT_LENGTH: Final[int] = 4096


async def _read_raw_body(request: Request) -> bytes:
    """Read raw request bytes so the endpoint controls all payload parsing."""
    return await request.body()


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


def _is_valid_token(candidate: str, expected_bytes: bytes) -> bool:
    return hmac.compare_digest(candidate.encode("utf-8"), expected_bytes)


def _parse_send_message_payload(raw_body: bytes) -> tuple[str | int, str] | JSONResponse:
    try:
        decoded = raw_body.decode("utf-8")
        payload = json.loads(decoded)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _bad_request_response("Bad Request: invalid JSON payload")

    if not isinstance(payload, dict):
        return _bad_request_response("Bad Request: JSON object required")

    chat_id = payload.get("chat_id")
    if isinstance(chat_id, bool) or not isinstance(chat_id, (str, int)):
        return _bad_request_response("Bad Request: chat_id is required")
    if isinstance(chat_id, str) and not chat_id.strip():
        return _bad_request_response("Bad Request: chat_id must not be empty")

    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        return _bad_request_response("Bad Request: message text is empty")
    if len(text) > MAX_TEXT_LENGTH:
        return _bad_request_response(
            f"Bad Request: message text exceeds {MAX_TEXT_LENGTH} characters"
        )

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
    )
    app.state.messages = []
    app.state.fail_plan = deque()
    app.state.retry_after = retry_after

    @app.post("/bot{bot_token}/sendMessage")
    def send_message(
        bot_token: str,
        request: Request,
        raw_body: bytes = Depends(_read_raw_body),
    ) -> JSONResponse:
        nonlocal next_message_id

        if not _is_valid_token(bot_token, expected_token_bytes):
            return _unauthorized_response()

        parsed = _parse_send_message_payload(raw_body)
        if isinstance(parsed, JSONResponse):
            return parsed
        chat_id, text = parsed

        with lock:
            message_id = next_message_id
            next_message_id += 1
            timestamp = int(effective_clock.now().timestamp())
            record: dict[str, Any] = {
                "message_id": message_id,
                "chat": {"id": chat_id},
                "text": text,
                "date": timestamp,
            }
            messages: list[dict[str, Any]] = request.app.state.messages
            messages.append(record)

        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "result": {
                    "message_id": record["message_id"],
                    "chat": {"id": record["chat"]["id"]},
                    "text": record["text"],
                    "date": record["date"],
                },
            },
        )

    return app
