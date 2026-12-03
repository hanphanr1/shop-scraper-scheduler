"""Tests for SQLAlchemy models, constraints, SQLite pragmas, and insert_ignore."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from shop_scraper.db.engine import (
    init_db,
    insert_ignore,
    make_engine,
    make_session_factory,
)
from shop_scraper.db.models import Alert, Change, Observation, Product, Reject, Run
from shop_scraper.schemas import (
    AlertStatus,
    ChangeKind,
    RejectReason,
    RunStatus,
    RunTrigger,
    StockState,
)


def _make_run(session: Session, started_at: datetime) -> Run:
    run = Run(
        target_url="http://127.0.0.1:8611/",
        trigger=RunTrigger.CLI,
        status=RunStatus.RUNNING,
        obs_day=date(2026, 1, 1),
        started_at=started_at,
    )
    session.add(run)
    session.flush()
    return run


def _make_product(session: Session, product_id: str = "P0001") -> Product:
    product = Product(
        product_id=product_id,
        title="Trailhead Merino Beanie",
        brand="Northwind Gear",
        url=f"http://127.0.0.1:8611/product/{product_id}",
        currency="EUR",
        first_seen_day=date(2026, 1, 1),
        last_seen_day=date(2026, 1, 1),
        active=True,
        latest_price_minor=1999,
        latest_stock=StockState.IN_STOCK,
    )
    session.add(product)
    session.flush()
    return product


def test_sqlite_pragmas_are_enabled(tmp_path: Path) -> None:
    db_file = tmp_path / "nested" / "shop.db"
    engine = make_engine(f"sqlite:///{db_file}")
    try:
        init_db(engine)
        with engine.connect() as conn:
            fk = conn.execute(text("PRAGMA foreign_keys")).scalar_one()
            journal = conn.execute(text("PRAGMA journal_mode")).scalar_one()
            busy = conn.execute(text("PRAGMA busy_timeout")).scalar_one()
        assert fk == 1
        assert str(journal).lower() == "wal"
        assert busy == 5000
    finally:
        engine.dispose()


def test_utc_timestamps_roundtrip_timezone_aware(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'ts.db'}")
    try:
        init_db(engine)
        factory = make_session_factory(engine)
        t0 = datetime(2026, 1, 1, 8, 30, 0, tzinfo=UTC)
        with factory() as session:
            run = _make_run(session, t0)
            session.commit()
            run_id = run.id

        with factory() as session:
            loaded = session.get(Run, run_id)
            assert loaded is not None
            assert loaded.started_at == t0
            assert loaded.started_at.tzinfo is not None
            assert loaded.started_at.utcoffset() == timedelta(0)
    finally:
        engine.dispose()


def test_unique_constraints_raise_integrity_error(session: Session) -> None:
    t0 = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    run1 = _make_run(session, t0)
    run2 = _make_run(session, t0 + timedelta(seconds=10))
    _make_product(session, "P0001")

    obs1 = Observation(
        run_id=run1.id,
        product_id="P0001",
        obs_day=date(2026, 1, 1),
        observed_at=t0,
        title="Trailhead Merino Beanie",
        brand="Northwind Gear",
        url="http://127.0.0.1:8611/product/P0001",
        price_minor=1999,
        currency="EUR",
        stock=StockState.IN_STOCK,
    )
    session.add(obs1)
    session.flush()

    # Duplicate (run_id, product_id)
    with pytest.raises(IntegrityError), session.begin_nested():
        session.add(
            Observation(
                run_id=run1.id,
                product_id="P0001",
                obs_day=date(2026, 1, 2),
                observed_at=t0,
                title="Trailhead Merino Beanie",
                brand="Northwind Gear",
                url="http://127.0.0.1:8611/product/P0001",
                price_minor=1999,
                currency="EUR",
                stock=StockState.IN_STOCK,
            )
        )
        session.flush()

    # Duplicate (product_id, obs_day) across a second run
    with pytest.raises(IntegrityError), session.begin_nested():
        session.add(
            Observation(
                run_id=run2.id,
                product_id="P0001",
                obs_day=date(2026, 1, 1),
                observed_at=t0,
                title="Trailhead Merino Beanie",
                brand="Northwind Gear",
                url="http://127.0.0.1:8611/product/P0001",
                price_minor=1899,
                currency="EUR",
                stock=StockState.IN_STOCK,
            )
        )
        session.flush()

    # Duplicate (product_id, obs_day, kind) on changes
    chg1 = Change(
        run_id=run1.id,
        product_id="P0001",
        obs_day=date(2026, 1, 1),
        kind=ChangeKind.NEW_PRODUCT,
        new_price_minor=1999,
        new_stock=StockState.IN_STOCK,
        created_at=t0,
    )
    session.add(chg1)
    session.flush()

    with pytest.raises(IntegrityError), session.begin_nested():
        session.add(
            Change(
                run_id=run2.id,
                product_id="P0001",
                obs_day=date(2026, 1, 1),
                kind=ChangeKind.NEW_PRODUCT,
                new_price_minor=1999,
                new_stock=StockState.IN_STOCK,
                created_at=t0,
            )
        )
        session.flush()

    # Duplicate change_id on alerts
    alert1 = Alert(
        change_id=chg1.id,
        status=AlertStatus.PENDING,
        attempts=0,
        next_attempt_at=t0,
        created_at=t0,
        updated_at=t0,
    )
    session.add(alert1)
    session.flush()

    with pytest.raises(IntegrityError), session.begin_nested():
        session.add(
            Alert(
                change_id=chg1.id,
                status=AlertStatus.PENDING,
                attempts=0,
                next_attempt_at=t0,
                created_at=t0,
                updated_at=t0,
            )
        )
        session.flush()


def test_check_and_foreign_key_constraints_raise_integrity_error(session: Session) -> None:
    t0 = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)

    # Bad Run.status check constraint
    with pytest.raises(IntegrityError), session.begin_nested():
        session.add(
            Run(
                target_url="http://127.0.0.1:8611/",
                trigger=RunTrigger.CLI,
                status="bogus_status",
                started_at=t0,
            )
        )
        session.flush()

    # Bad Reject.reason check constraint
    run = _make_run(session, t0)
    with pytest.raises(IntegrityError), session.begin_nested():
        session.add(
            Reject(
                run_id=run.id,
                product_id="P0001",
                reason="not_a_reason",
                detail="bad",
                raw="{}",
                created_at=t0,
            )
        )
        session.flush()

    # Valid reject works
    session.add(
        Reject(
            run_id=run.id,
            product_id=None,
            reason=RejectReason.MISSING_ID,
            detail="no id",
            raw="{}",
            created_at=t0,
        )
    )
    session.flush()

    # Foreign key violation on observations
    with pytest.raises(IntegrityError), session.begin_nested():
        session.add(
            Observation(
                run_id=run.id,
                product_id="NON_EXISTENT",
                obs_day=date(2026, 1, 1),
                observed_at=t0,
                title="Missing Product",
                brand="Northwind Gear",
                url="http://127.0.0.1:8611/product/NON_EXISTENT",
                price_minor=100,
                currency="EUR",
                stock=StockState.IN_STOCK,
            )
        )
        session.flush()


def test_insert_ignore_inserts_once_and_compiles_for_postgres(session: Session) -> None:
    t0 = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    run = _make_run(session, t0)
    _make_product(session, "P0001")

    row = {
        "run_id": run.id,
        "product_id": "P0001",
        "obs_day": date(2026, 1, 1),
        "observed_at": t0,
        "title": "Trailhead Merino Beanie",
        "brand": "Northwind Gear",
        "url": "http://127.0.0.1:8611/product/P0001",
        "price_minor": 1999,
        "currency": "EUR",
        "stock": StockState.IN_STOCK.value,
    }
    first = session.execute(insert_ignore(Observation).values(**row).returning(Observation.id))
    assert len(first.scalars().all()) == 1

    second = session.execute(insert_ignore(Observation).values(**row).returning(Observation.id))
    assert second.scalars().all() == []

    count = session.execute(select(func.count(Observation.id))).scalar_one()
    assert count == 1

    pg_sql = str(
        insert_ignore(Observation)
        .values(**row)
        .returning(Observation.id)
        .compile(dialect=postgresql.dialect())
    )
    assert "ON CONFLICT DO NOTHING" in pg_sql
    assert "RETURNING observations.id" in pg_sql
