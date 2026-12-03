"""Tests for structured key=value logging, token redaction, and quiet httpx logs."""

from __future__ import annotations

import io
import logging

import pytest

from shop_scraper.logging_setup import KeyValueFormatter, configure_logging, redact


def test_redact_replaces_bot_token_paths() -> None:
    secret = "123456:ABC-DEF_secret999"
    url = f"http://127.0.0.1:8612/bot{secret}/sendMessage"
    redacted = redact(url)
    assert secret not in redacted
    assert redacted == "http://127.0.0.1:8612/bot[REDACTED]/sendMessage"

    trailing = f"GET /bot{secret}"
    assert secret not in redact(trailing)
    assert redact(trailing) == "GET /bot[REDACTED]"


def test_key_value_formatter_formats_and_redacts_exception() -> None:
    secret = "tok-xyz-777"
    formatter = KeyValueFormatter()
    try:
        raise RuntimeError(f"failed POST http://127.0.0.1:8612/bot{secret}/sendMessage")
    except RuntimeError:
        import sys

        record = logging.LogRecord(
            name="shop_scraper.alerts",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="request failed for %s",
            args=(f"http://127.0.0.1:8612/bot{secret}/sendMessage",),
            exc_info=sys.exc_info(),
        )
    formatted = formatter.format(record)
    assert "level=ERROR" in formatted
    assert "logger=shop_scraper.alerts" in formatted
    assert "ts=" in formatted
    assert "msg=" in formatted
    assert secret not in formatted
    assert "/bot[REDACTED]/sendMessage" in formatted


def test_configure_logging_redacts_caplog_and_quiets_httpx(
    caplog: pytest.LogCaptureFixture,
) -> None:
    configure_logging("INFO")
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING

    secret = "demo-secret-token-42"
    logger = logging.getLogger("shop_scraper.test_alerts")
    with caplog.at_level(logging.INFO):
        logger.info("Sending to http://127.0.0.1:8612/bot%s/sendMessage", secret)
        logger.info(f"Direct URL http://127.0.0.1:8612/bot{secret}/getMe")

    assert secret not in caplog.text
    assert "/bot[REDACTED]/sendMessage" in caplog.text
    assert "/bot[REDACTED]/getMe" in caplog.text


def test_configure_logging_is_idempotent() -> None:
    configure_logging("DEBUG")
    configure_logging("INFO")
    managed = [
        h for h in logging.getLogger().handlers if getattr(h, "_shop_scraper_managed", False)
    ]
    assert len(managed) == 1


def test_configure_logging_redacts_exception_traceback_across_two_handlers() -> None:
    root = logging.getLogger()
    original_handlers = list(root.handlers)
    preexisting_buf = io.StringIO()
    preexisting_handler = logging.StreamHandler(preexisting_buf)
    preexisting_handler.setFormatter(logging.Formatter("%(levelname)s:%(name)s:%(message)s"))

    second_buf = io.StringIO()
    second_handler = logging.StreamHandler(second_buf)
    # Intentionally leave second_handler with no explicit formatter (None)

    root.handlers[:] = [preexisting_handler, second_handler]
    try:
        configure_logging("INFO")
        configure_logging("INFO")  # verify idempotent wrapping

        synthetic_token = "synth-trace-token-882244"
        logger = logging.getLogger("shop_scraper.test_exc")
        try:
            raise RuntimeError(
                f"POST http://127.0.0.1:8612/bot{synthetic_token}/sendMessage failed"
            )
        except RuntimeError:
            logger.exception("alert delivery crashed")

        out1 = preexisting_buf.getvalue()
        out2 = second_buf.getvalue()
        assert "alert delivery crashed" in out1
        assert "alert delivery crashed" in out2
        assert "RuntimeError" in out1
        assert "RuntimeError" in out2
        assert synthetic_token not in out1
        assert synthetic_token not in out2
        assert "/bot[REDACTED]/sendMessage" in out1
        assert "/bot[REDACTED]/sendMessage" in out2
    finally:
        root.handlers[:] = original_handlers
