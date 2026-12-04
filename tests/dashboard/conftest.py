"""Dashboard test client bound to the temporary database."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from shop_scraper.config import Settings
from shop_scraper.dashboard.app import create_app
from shop_scraper.db.engine import make_session_factory
from shop_scraper.schemas import TriggerOutcome


@pytest.fixture
def session_factory(engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(engine)


@pytest.fixture
def dashboard_app(settings: Settings, session_factory: sessionmaker[Session]) -> object:
    return create_app(settings, session_factory, lambda: TriggerOutcome.STARTED)


@pytest.fixture
def client(dashboard_app: object) -> TestClient:
    return TestClient(dashboard_app, base_url="http://127.0.0.1")


@pytest.fixture
def noop_trigger() -> Callable[[], TriggerOutcome]:
    return lambda: TriggerOutcome.STARTED
