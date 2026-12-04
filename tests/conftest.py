"""Shared pytest configuration, fixtures, and suite budget enforcement."""

from __future__ import annotations

import os
import random
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from shop_scraper.clock import FixedClock
from shop_scraper.config import Settings
from shop_scraper.db.engine import init_db, make_engine, make_session_factory

if TYPE_CHECKING:
    from shop_scraper.pipeline.demo import DemoSummary

DEFAULT_SUITE_BUDGET_SECONDS = 45.0
_SESSION_START_KEY: pytest.StashKey[float] = pytest.StashKey()


def _is_xdist_worker(config: pytest.Config) -> bool:
    return hasattr(config, "workerinput")


def _budget_applies(config: pytest.Config) -> bool:
    if _is_xdist_worker(config):
        return False
    markexpr = (getattr(config.option, "markexpr", "") or "").strip()
    if "browser" in markexpr and "not browser" not in markexpr:
        return False
    return not ("integration" in markexpr and "not integration" not in markexpr)


def _configured_budget_seconds() -> float:
    raw = os.environ.get("SUITE_BUDGET_SECONDS")
    if raw is None or not raw.strip():
        return DEFAULT_SUITE_BUDGET_SECONDS
    return float(raw)


def pytest_sessionstart(session: pytest.Session) -> None:
    if _budget_applies(session.config):
        session.config.stash[_SESSION_START_KEY] = time.monotonic()


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if not _budget_applies(session.config):
        return
    started = session.config.stash.get(_SESSION_START_KEY, None)
    if started is None:
        return
    budget = _configured_budget_seconds()
    if budget <= 0:
        return
    elapsed = time.monotonic() - started
    if elapsed > budget and exitstatus == pytest.ExitCode.OK:
        print(
            f"\nERROR: Test suite exceeded budget: {elapsed:.2f}s > {budget:.2f}s "
            "(SUITE_BUDGET_SECONDS)",
            file=sys.stderr,
        )
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """Isolated Settings pointing at a temporary directory."""
    return Settings(
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        data_dir=tmp_path / "data",
        export_dir=tmp_path / "exports",
    )


@pytest.fixture
def engine(settings: Settings) -> Iterator[Engine]:
    """Initialized SQLite engine backed by a temporary database file."""
    eng = make_engine(settings.database_url)
    init_db(eng)
    try:
        yield eng
    finally:
        eng.dispose()


@pytest.fixture
def session(engine: Engine) -> Iterator[Session]:
    """Database session bound to the temporary test engine."""
    factory = make_session_factory(engine)
    with factory() as db_session:
        yield db_session


@pytest.fixture
def fixed_clock() -> FixedClock:
    """Deterministic UTC clock starting at 2026-01-01T00:00:00Z with 1s steps."""
    return FixedClock(
        start=datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
        step=timedelta(seconds=1),
    )


@pytest.fixture
def rng() -> random.Random:
    """Deterministic RNG for tests."""
    return random.Random(20260101)


@dataclass(frozen=True, slots=True)
class DemoRunResult:
    """Result and output directory from a single real offline demo run."""

    summary: DemoSummary
    out_dir: Path
    elapsed_seconds: float


@pytest.fixture(scope="session")
def shared_demo_offline_run(tmp_path_factory: pytest.TempPathFactory) -> DemoRunResult:
    """Lazily run the 9-step offline demo once per session for browser tests that request it."""
    from shop_scraper.pipeline.demo import run_demo_offline

    out_dir = tmp_path_factory.mktemp("shared-demo") / "run1"
    started = time.monotonic()
    summary = run_demo_offline(out_dir=out_dir)
    elapsed = time.monotonic() - started
    return DemoRunResult(summary=summary, out_dir=out_dir, elapsed_seconds=elapsed)
