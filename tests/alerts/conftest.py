"""Shared fixtures for alert rule, client, and dispatch tests."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import SecretStr
from tests.storage.test_postgres_integration import (  # noqa: F401  (fixture re-export)
    pg_session,
)

from shop_scraper.config import Settings

CHAT_TOKEN = "424242:synthetic-chat-token-marker-ZQX"
CHAT_BASE_URL = "http://127.0.0.1:8612"
CHAT_ID = "-1001234"
ALLOWED_HOSTS = ("127.0.0.1", "localhost")


def make_alert_settings(tmp_path: Path, **overrides: object) -> Settings:
    """Settings with alerts enabled against the in-process mock chat."""
    values: dict[str, object] = {
        "database_url": f"sqlite:///{tmp_path / 'alerts.db'}",
        "data_dir": tmp_path / "data",
        "export_dir": tmp_path / "exports",
        "chat_base_url": CHAT_BASE_URL,
        "chat_bot_token": SecretStr(CHAT_TOKEN),
        "chat_id": CHAT_ID,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


@pytest.fixture
def alert_settings(tmp_path: Path) -> Settings:
    return make_alert_settings(tmp_path)
