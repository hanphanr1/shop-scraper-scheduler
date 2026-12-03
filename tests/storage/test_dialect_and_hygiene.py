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
