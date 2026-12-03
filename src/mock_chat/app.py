"""Self-hosted Telegram-style mock chat API for alert delivery and demos."""

from __future__ import annotations

import json
import threading
from collections import deque
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from shop_scraper.clock import Clock, SystemClock


async def _read_raw_body(request: Request) -> bytes:
    """Read raw request bytes so the endpoint controls all payload parsing."""
    return await request.body()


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
        _ = bot_token

        payload = json.loads(raw_body.decode("utf-8"))
        chat_id = payload["chat_id"]
        text = payload["text"]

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
