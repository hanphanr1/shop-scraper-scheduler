"""PostgreSQL integration tests for dashboard read-only sessions and routes.

Skipped unless TEST_POSTGRES_URL is set. Each test uses a unique throwaway schema
(created and dropped in finally); nothing else in the target database is touched.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema
from tests.storage.builders import make_alert, make_record, seed_day
from tests.storage.test_postgres_integration import (
    _SCHEMA_NAME_RE,
    _make_test_schema_name,
    _validated_postgres_url,
)

from shop_scraper.clock import FixedClock
from shop_scraper.config import Settings
from shop_scraper.dashboard.app import create_app
from shop_scraper.dashboard.deps import read_session
from shop_scraper.db.engine import init_db, make_engine, make_session_factory
from shop_scraper.db.models import Run
from shop_scraper.schemas import AlertStatus, RunStatus, RunTrigger, StockState, TriggerOutcome

pytestmark = pytest.mark.integration


def _bind_isolated_pg_schema(engine: Engine, schema_name: str) -> Engine:
    """Bind PostgreSQL connections to an isolated schema with a clean idle transaction state."""
    if _SCHEMA_NAME_RE.fullmatch(schema_name) is None:
        raise ValueError("invalid test schema identifier")

    def _set_search_path(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute(f'SET search_path TO "{schema_name}"')
        finally:
            cursor.close()
        dbapi_connection.commit()

    event.listen(engine, "connect", _set_search_path)
    engine.dispose()
    return engine.execution_options(schema_translate_map={None: schema_name})


@pytest.fixture
def pg_session_factory() -> Iterator[sessionmaker[Session]]:
    """Yield a session factory scoped to an isolated per-test PostgreSQL schema."""
    raw_url = os.environ.get("TEST_POSTGRES_URL", "").strip()
    if not raw_url:
        pytest.skip("TEST_POSTGRES_URL is not set")

    dsn = _validated_postgres_url(raw_url)
    schema_name = _make_test_schema_name()
    engine = make_engine(dsn)
    schema_created = False
    try:
        with engine.begin() as conn:
            conn.execute(CreateSchema(schema_name, if_not_exists=False))
        schema_created = True

        scoped_engine = _bind_isolated_pg_schema(engine, schema_name)
        init_db(scoped_engine)
        yield make_session_factory(scoped_engine)
    finally:
        if schema_created:
            with engine.begin() as conn:
                conn.execute(DropSchema(schema_name, cascade=True, if_exists=True))
        engine.dispose()


def test_dashboard_read_session_enforces_postgres_read_only_transaction(
    pg_session_factory: sessionmaker[Session],
) -> None:
    clock = FixedClock(
        start=datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
        step=timedelta(seconds=1),
    )

    with read_session(pg_session_factory) as session:
        mode = session.execute(text("SHOW transaction_read_only")).scalar_one()
        assert mode == "on"

        with pytest.raises(DBAPIError) as exc_info:
            session.add(
                Run(
                    target_url="http://127.0.0.1:8611/",
                    trigger=RunTrigger.CLI.value,
                    status=RunStatus.SUCCESS.value,
                    started_at=clock.now(),
                )
            )
            session.flush()

        # PostgreSQL SQLSTATE 25006 = read_only_sql_transaction
        orig = exc_info.value.orig
        assert (
            getattr(orig, "sqlstate", None) == "25006" or "read-only" in str(exc_info.value).lower()
        )


def test_dashboard_routes_render_against_postgres_read_only_sessions(
    pg_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    clock = FixedClock(
        start=datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
        step=timedelta(seconds=1),
    )
    with pg_session_factory() as session:
        run, _, changes = seed_day(
            session,
            date(2026, 1, 1),
            [
                make_record("P0001", price_minor=1999, stock=StockState.IN_STOCK),
                make_record("P0002", price_minor=2999, stock=StockState.LOW_STOCK),
            ],
            complete=True,
            clock=clock,
        )
        make_alert(session, changes[0], status=AlertStatus.SENT, clock=clock)
        session.commit()
        run_id = run.id

    settings = Settings(
        data_dir=tmp_path / "data",
        export_dir=tmp_path / "exports",
    )
    app = create_app(settings, pg_session_factory, lambda: TriggerOutcome.STARTED)

    with TestClient(app, base_url="http://127.0.0.1") as client:
        for path in (
            "/healthz",
            "/runs",
            f"/runs/{run_id}",
            "/products",
            "/products/P0001",
            "/changes",
            "/alerts",
        ):
            response = client.get(path)
            assert response.status_code == 200, f"{path} returned {response.status_code}"
