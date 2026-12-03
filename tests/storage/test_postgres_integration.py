"""PostgreSQL integration tests for constraints, idempotent ingest, and change detection."""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import Engine, event, func, select
from sqlalchemy.engine.url import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema
from tests.storage.builders import make_alert, make_record, make_reject, make_run, seed_day

from shop_scraper.clock import FixedClock
from shop_scraper.db.engine import init_db, make_engine, make_session_factory
from shop_scraper.db.models import Alert, Change, Observation, Product, Run
from shop_scraper.schemas import (
    AlertStatus,
    ChangeKind,
    RejectReason,
    RunStatus,
    RunTrigger,
    StockState,
)
from shop_scraper.storage.detect import detect_changes
from shop_scraper.storage.ingest import store_records

_SCHEMA_NAME_RE = re.compile(r"\Atest_[0-9a-f]{32}\Z")


def _validated_postgres_url(raw_url: str) -> str:
    """Validate that raw_url is a PostgreSQL DSN without echoing credentials on error."""
    try:
        parsed = make_url(raw_url)
    except Exception:
        raise ValueError("invalid TEST_POSTGRES_URL") from None
    if parsed.get_backend_name() != "postgresql":
        raise ValueError("TEST_POSTGRES_URL must use a postgresql scheme")
    return raw_url


def _make_test_schema_name() -> str:
    """Generate a collision-free schema identifier for one PostgreSQL test."""
    name = f"test_{uuid.uuid4().hex}"
    if _SCHEMA_NAME_RE.fullmatch(name) is None:  # pragma: no cover - defensive
        raise ValueError("invalid test schema identifier")
    return name


def _bind_isolated_schema(engine: Engine, schema_name: str) -> Engine:
    """Bind connections to an isolated schema via search_path and schema_translate_map."""
    if _SCHEMA_NAME_RE.fullmatch(schema_name) is None:
        raise ValueError("invalid test schema identifier")

    if engine.dialect.name == "postgresql":

        def _set_search_path(dbapi_connection: Any, _connection_record: Any) -> None:
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute(f'SET search_path TO "{schema_name}"')
            finally:
                cursor.close()

        event.listen(engine, "connect", _set_search_path)
        engine.dispose()

    return engine.execution_options(schema_translate_map={None: schema_name})


@pytest.fixture
def pg_session() -> Iterator[Session]:
    """Yield an isolated per-test PostgreSQL schema session when TEST_POSTGRES_URL is set."""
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

        scoped_engine = _bind_isolated_schema(engine, schema_name)
        init_db(scoped_engine)
        factory = make_session_factory(scoped_engine)
        with factory() as session:
            yield session
            session.rollback()
    finally:
        if schema_created:
            with engine.begin() as conn:
                conn.execute(DropSchema(schema_name, cascade=True, if_exists=True))
        engine.dispose()


@pytest.mark.integration
def test_postgres_unique_and_integrity_constraints(pg_session: Session) -> None:
    current_schema = pg_session.execute(select(func.current_schema())).scalar_one()
    assert isinstance(current_schema, str) and current_schema.startswith("test_")
    clock = FixedClock(
        start=datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
        step=timedelta(seconds=1),
    )
    day0 = date(2026, 1, 1)
    day1 = date(2026, 1, 2)

    run1 = make_run(pg_session, obs_day=day0, clock=clock)
    run2 = make_run(pg_session, obs_day=day0, clock=clock)
    stats = store_records(pg_session, run1, day0, [make_record("P0001")], [], clock)
    changes = detect_changes(pg_session, run1, stats.inserted_ids, complete=True, clock=clock)
    assert len(changes) == 1
    make_alert(pg_session, changes[0], status=AlertStatus.PENDING, clock=clock)
    pg_session.commit()

    # UNIQUE(run_id, product_id)
    with pytest.raises(IntegrityError), pg_session.begin_nested():
        pg_session.add(
            Observation(
                run_id=run1.id,
                product_id="P0001",
                obs_day=day1,
                observed_at=clock.now(),
                title="Trailhead Merino Beanie",
                brand="Northwind Gear",
                url="http://127.0.0.1:8611/product/P0001",
                price_minor=1999,
                currency="EUR",
                stock=StockState.IN_STOCK.value,
            )
        )
        pg_session.flush()

    # UNIQUE(product_id, obs_day)
    with pytest.raises(IntegrityError), pg_session.begin_nested():
        pg_session.add(
            Observation(
                run_id=run2.id,
                product_id="P0001",
                obs_day=day0,
                observed_at=clock.now(),
                title="Trailhead Merino Beanie",
                brand="Northwind Gear",
                url="http://127.0.0.1:8611/product/P0001",
                price_minor=1899,
                currency="EUR",
                stock=StockState.IN_STOCK.value,
            )
        )
        pg_session.flush()

    # UNIQUE(product_id, obs_day, kind)
    with pytest.raises(IntegrityError), pg_session.begin_nested():
        pg_session.add(
            Change(
                run_id=run2.id,
                product_id="P0001",
                obs_day=day0,
                kind=ChangeKind.NEW_PRODUCT.value,
                new_price_minor=1999,
                new_stock=StockState.IN_STOCK.value,
                created_at=clock.now(),
            )
        )
        pg_session.flush()

    # UNIQUE(change_id) on alerts
    with pytest.raises(IntegrityError), pg_session.begin_nested():
        pg_session.add(
            Alert(
                change_id=changes[0].id,
                status=AlertStatus.PENDING.value,
                attempts=0,
                next_attempt_at=clock.now(),
                created_at=clock.now(),
                updated_at=clock.now(),
            )
        )
        pg_session.flush()

    # Foreign key constraint on observations.product_id
    with pytest.raises(IntegrityError), pg_session.begin_nested():
        pg_session.add(
            Observation(
                run_id=run2.id,
                product_id="UNKNOWN_ID",
                obs_day=day1,
                observed_at=clock.now(),
                title="Missing Parent",
                brand="Northwind Gear",
                url="http://127.0.0.1:8611/product/UNKNOWN_ID",
                price_minor=500,
                currency="EUR",
                stock=StockState.IN_STOCK.value,
            )
        )
        pg_session.flush()

    # CHECK constraint on runs.status
    with pytest.raises(IntegrityError), pg_session.begin_nested():
        pg_session.add(
            Run(
                target_url="http://127.0.0.1:8611/",
                trigger=RunTrigger.CLI.value,
                status="invalid_status",
                started_at=clock.now(),
            )
        )
        pg_session.flush()


@pytest.mark.integration
def test_postgres_idempotent_ingest_and_partial_recovery(pg_session: Session) -> None:
    clock = FixedClock(
        start=datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
        step=timedelta(seconds=1),
    )
    day0 = date(2026, 1, 1)

    run_partial = make_run(pg_session, clock=clock)
    stats_partial = store_records(
        pg_session,
        run_partial,
        day0,
        [make_record("P0001", price_minor=1999)],
        [make_reject(product_id="P0002", reason=RejectReason.MISSING_PRICE)],
        clock,
    )
    assert len(stats_partial.inserted_ids) == 1
    assert stats_partial.rejects_count == 1
    pg_session.commit()

    run_full = make_run(pg_session, clock=clock)
    stats_full = store_records(
        pg_session,
        run_full,
        day0,
        [
            make_record("P0001", price_minor=9999),
            make_record("P0002", price_minor=3500, stock=StockState.LOW_STOCK),
        ],
        [],
        clock,
    )
    assert len(stats_full.inserted_ids) == 1
    pg_session.commit()

    # Re-running the complete day inserts zero rows and leaves products unchanged.
    run_again = make_run(pg_session, clock=clock)
    stats_again = store_records(
        pg_session,
        run_again,
        day0,
        [
            make_record("P0001", price_minor=1111),
            make_record("P0002", price_minor=2222),
        ],
        [],
        clock,
    )
    assert stats_again.inserted_ids == ()
    pg_session.commit()

    p1 = pg_session.get(Product, "P0001")
    p2 = pg_session.get(Product, "P0002")
    assert p1 is not None and p1.latest_price_minor == 1999
    assert p2 is not None and p2.latest_price_minor == 3500
    assert pg_session.scalar(select(func.count(Observation.id))) == 2


@pytest.mark.integration
def test_postgres_detect_changes_full_lifecycle(pg_session: Session) -> None:
    clock = FixedClock(
        start=datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
        step=timedelta(seconds=1),
    )
    day0 = date(2026, 1, 1)
    day1 = date(2026, 1, 2)
    day2 = date(2026, 1, 3)

    _, _, c0 = seed_day(
        pg_session,
        day0,
        [
            make_record("P0001", price_minor=2000, stock=StockState.OUT_OF_STOCK),
            make_record("P0002", price_minor=1500, stock=StockState.IN_STOCK),
            make_record("P0003", price_minor=3000, stock=StockState.IN_STOCK),
        ],
        complete=True,
        clock=clock,
    )
    pg_session.commit()
    assert len(c0) == 3
    assert all(c.kind == ChangeKind.NEW_PRODUCT.value for c in c0)

    # Day1: P0001 drops 20% and returns in stock; P0002 shifts in_stock->low_stock (no-op);
    # P0003 is absent -> removed_product.
    _, _, c1 = seed_day(
        pg_session,
        day1,
        [
            make_record("P0001", price_minor=1600, stock=StockState.IN_STOCK),
            make_record("P0002", price_minor=1500, stock=StockState.LOW_STOCK),
        ],
        complete=True,
        clock=clock,
    )
    pg_session.commit()
    assert {(c.product_id, c.kind) for c in c1} == {
        ("P0001", ChangeKind.PRICE_DOWN.value),
        ("P0001", ChangeKind.BACK_IN_STOCK.value),
        ("P0003", ChangeKind.REMOVED_PRODUCT.value),
    }

    p3 = pg_session.get(Product, "P0003")
    assert p3 is not None and p3.active is False

    # Day2: P0003 re-listed -> new_product; re-run of Day2 -> zero new changes.
    _, _, c2 = seed_day(
        pg_session,
        day2,
        [
            make_record("P0001", price_minor=1600, stock=StockState.IN_STOCK),
            make_record("P0002", price_minor=1500, stock=StockState.LOW_STOCK),
            make_record("P0003", price_minor=2800, stock=StockState.IN_STOCK),
        ],
        complete=True,
        clock=clock,
    )
    pg_session.commit()
    assert [(c.product_id, c.kind) for c in c2] == [("P0003", ChangeKind.NEW_PRODUCT.value)]
    assert p3.active is True

    run_check = pg_session.scalars(select(Run).order_by(Run.id.asc()).limit(1)).one()
    assert run_check.started_at.tzinfo is not None
    assert run_check.started_at.utcoffset() == timedelta(0)
    assert run_check.status == RunStatus.SUCCESS.value

    _, stats_dup, c2_dup = seed_day(
        pg_session,
        day2,
        [
            make_record("P0001", price_minor=1600, stock=StockState.IN_STOCK),
            make_record("P0002", price_minor=1500, stock=StockState.LOW_STOCK),
            make_record("P0003", price_minor=2800, stock=StockState.IN_STOCK),
        ],
        complete=True,
        clock=clock,
    )
    pg_session.commit()
    assert stats_dup.inserted_ids == ()
    assert c2_dup == []
