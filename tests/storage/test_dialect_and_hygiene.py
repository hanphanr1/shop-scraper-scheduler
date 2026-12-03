"""Default-suite tests for SQLite/PostgreSQL dialect compilation and secret hygiene."""

from __future__ import annotations

import ast
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session
from tests.storage.test_postgres_integration import _validated_postgres_url

from shop_scraper.clock import FixedClock
from shop_scraper.db.engine import insert_ignore
from shop_scraper.db.models import Change, Observation, Product, Run
from shop_scraper.schemas import ChangeKind, RunStatus, RunTrigger, StockState
from shop_scraper.storage.detect import detect_changes

STORAGE_SRC_DIR = Path(__file__).resolve().parents[2] / "src" / "shop_scraper" / "storage"


def test_insert_ignore_statements_compile_parameterised_for_sqlite_and_postgres() -> None:
    t0 = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    day0 = date(2026, 1, 1)
    marker = "synthetic_title_marker_9911"

    stmts = [
        insert_ignore(Product).values(
            product_id="P0001",
            title=marker,
            brand="Northwind Gear",
            url="http://127.0.0.1:8611/product/P0001",
            currency="EUR",
            first_seen_day=day0,
            last_seen_day=day0,
            active=True,
            latest_price_minor=1999,
            latest_stock=StockState.IN_STOCK.value,
        ),
        insert_ignore(Observation)
        .values(
            run_id=1,
            product_id="P0001",
            obs_day=day0,
            observed_at=t0,
            title=marker,
            brand="Northwind Gear",
            url="http://127.0.0.1:8611/product/P0001",
            price_minor=1999,
            currency="EUR",
            stock=StockState.IN_STOCK.value,
        )
        .returning(Observation.id, Observation.product_id),
        insert_ignore(Change)
        .values(
            run_id=1,
            product_id="P0001",
            obs_day=day0,
            kind=ChangeKind.NEW_PRODUCT.value,
            old_price_minor=None,
            new_price_minor=1999,
            pct_change_bp=None,
            old_stock=None,
            new_stock=StockState.IN_STOCK.value,
            created_at=t0,
        )
        .returning(Change.id),
    ]

    for dialect in (sqlite.dialect(), postgresql.dialect()):
        for stmt in stmts:
            compiled = str(stmt.compile(dialect=dialect))
            assert "ON CONFLICT DO NOTHING" in compiled
            assert marker not in compiled


def test_storage_modules_contain_no_raw_sql_text_calls() -> None:
    py_files = sorted(STORAGE_SRC_DIR.glob("*.py"))
    assert py_files
    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "sqlalchemy":
                imported = {alias.name for alias in node.names}
                assert "text" not in imported, f"Raw sqlalchemy.text imported in {path.name}"
            if isinstance(node, ast.Call):
                func_node = node.func
                name = (
                    func_node.id
                    if isinstance(func_node, ast.Name)
                    else func_node.attr
                    if isinstance(func_node, ast.Attribute)
                    else ""
                )
                assert name != "text", f"Raw text() call found in {path.name}"


@pytest.mark.parametrize(
    "bad_dsn",
    [
        "sqlite:///data/shop.db",
        "http://user:dsn_secret_marker@127.0.0.1" + "\uff0fpath",
        "postgresql+psycopg://user:dsn_secret_marker@127.0.0.1:badport/db",
    ],
)
def test_postgres_url_validator_never_echoes_credentials(bad_dsn: str) -> None:
    with pytest.raises(ValueError) as exc_info:
        _validated_postgres_url(bad_dsn)
    rendered = f"{exc_info.value!s} {exc_info.value!r}"
    assert "dsn_secret_marker" not in rendered
    assert "sqlite:///" not in rendered


def test_detect_changes_rejects_unpersisted_run(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    detached_run = Run(
        target_url="http://127.0.0.1:8611/",
        trigger=RunTrigger.CLI.value,
        status=RunStatus.RUNNING.value,
        started_at=datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
    )
    with pytest.raises(ValueError, match="run must be persisted"):
        detect_changes(session, detached_run, (), complete=True, clock=fixed_clock)


def test_postgres_integration_fixture_uses_isolated_schema_and_never_calls_drop_all() -> None:
    from sqlalchemy import create_engine, select
    from sqlalchemy.schema import CreateSchema, DropSchema
    from tests.storage.builders import make_record, seed_day
    from tests.storage.test_postgres_integration import (
        _bind_isolated_schema,
        _make_test_schema_name,
    )

    from shop_scraper.db.engine import init_db, make_session_factory
    from shop_scraper.db.models import Product

    pg_test_file = Path(__file__).with_name("test_postgres_integration.py")
    tree = ast.parse(pg_test_file.read_text(encoding="utf-8"), filename=str(pg_test_file))
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr != "drop_all", "test_postgres_integration.py must never call drop_all"

    schema_a = _make_test_schema_name()
    schema_b = _make_test_schema_name()
    assert schema_a != schema_b
    assert schema_a.startswith("test_")
    assert len(schema_a) == 5 + 32

    pg_dialect = postgresql.dialect()
    create_sql = str(CreateSchema(schema_a, if_not_exists=False).compile(dialect=pg_dialect))
    drop_sql = str(DropSchema(schema_a, cascade=True, if_exists=True).compile(dialect=pg_dialect))
    assert f"CREATE SCHEMA {schema_a}" in create_sql
    assert f"DROP SCHEMA IF EXISTS {schema_a} CASCADE" in drop_sql

    # Verify _bind_isolated_schema isolates DDL and DML away from the default schema.
    from sqlalchemy.pool import StaticPool

    attached_eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    try:
        with attached_eng.begin() as conn:
            conn.exec_driver_sql(f'ATTACH DATABASE ":memory:" AS "{schema_a}"')
        scoped = _bind_isolated_schema(attached_eng, schema_a)
        init_db(scoped)
        factory = make_session_factory(scoped)
        with factory() as db_session:
            seed_day(db_session, date(2026, 1, 1), [make_record("P0001")])
            db_session.commit()
            assert db_session.scalars(select(Product)).one().product_id == "P0001"
        with attached_eng.connect() as conn:
            main_tables = (
                conn.exec_driver_sql("SELECT name FROM main.sqlite_master WHERE type='table'")
                .scalars()
                .all()
            )
            iso_tables = (
                conn.exec_driver_sql(
                    f"SELECT name FROM \"{schema_a}\".sqlite_master WHERE type='table'"
                )
                .scalars()
                .all()
            )
        assert main_tables == []
        assert set(iso_tables) == {
            "alerts",
            "changes",
            "observations",
            "products",
            "rejects",
            "runs",
        }
    finally:
        attached_eng.dispose()
