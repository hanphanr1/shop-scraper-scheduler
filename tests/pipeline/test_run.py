"""Tests for single-run pipeline orchestration, edge cases, triggers, and secret hygiene."""

from __future__ import annotations

import logging
import random
import threading
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import Engine, select
from tests.support.fake_render import render_catalogue

from demo_shop.market import ShopProduct, market_date, snapshot
from shop_scraper.alerts.client import SendResult
from shop_scraper.clock import FixedClock
from shop_scraper.config import Settings
from shop_scraper.db.engine import make_session_factory
from shop_scraper.db.models import Alert, Change, Observation, Product, Reject, Run
from shop_scraper.logging_setup import configure_logging
from shop_scraper.pipeline.lock import RunLock, RunLockBusy
from shop_scraper.pipeline.run import (
    PipelineDeps,
    RunSummary,
    make_run_trigger,
    run_once,
)
from shop_scraper.schemas import AlertStatus, RunStatus, RunTrigger, StockState, TriggerOutcome
from shop_scraper.scraper.robots import RobotsGate
from shop_scraper.scraper.source import PageFetchError, PageSource, RenderedPage


class _StubSource:
    """Deterministic PageSource returning queued RenderedPage or raising queued errors."""

    def __init__(self, responses: list[RenderedPage | BaseException]) -> None:
        self._responses = list(responses)
        self.calls: list[str] = []

    def fetch(self, url: str) -> RenderedPage:
        self.calls.append(url)
        item = self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]
        if isinstance(item, BaseException):
            raise item
        return item


def _source_factory(source: PageSource) -> AbstractContextManager[PageSource]:
    @contextmanager
    def _cm() -> Iterator[PageSource]:
        yield source

    return _cm()


def _robots_gate(body: str = "User-agent: *\nAllow: /\n", status: int = 200) -> RobotsGate:
    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/robots.txt"
        return httpx.Response(status, text=body)

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    return RobotsGate(client, "shop-scraper-scheduler/0.1 (+https://example.com/bot)", timeout=2.0)


def _sample_products() -> list[ShopProduct]:
    return [
        ShopProduct(
            id="P0001",
            title="Trailhead Merino Beanie",
            brand="Northwind Gear",
            price_minor=2000,
            currency="EUR",
            stock=StockState.IN_STOCK,
            stock_qty=12,
            url="/product/P0001",
        ),
        ShopProduct(
            id="P0002",
            title="Cedar Camp Mug",
            brand="Bluefern Supply",
            price_minor=1500,
            currency="EUR",
            stock=StockState.OUT_OF_STOCK,
            stock_qty=0,
            url="/product/P0002",
        ),
    ]


class _FakeAlertSender:
    def __init__(self, results: list[SendResult] | None = None) -> None:
        self._results = list(results or [SendResult(ok=True, retryable=False, message_id="1")])
        self.sent_texts: list[str] = []

    def send(self, text: str) -> SendResult:
        self.sent_texts.append(text)
        if len(self._results) > 1:
            return self._results.pop(0)
        return self._results[0]


def _make_deps(
    settings: Settings,
    engine: Engine,
    source: PageSource,
    *,
    robots: RobotsGate | None = None,
    chat_client: _FakeAlertSender | None = None,
    clock: FixedClock | None = None,
    sleeps: list[float] | None = None,
) -> PipelineDeps:
    effective_clock = clock or FixedClock(
        datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC),
        step=timedelta(seconds=1),
    )

    def _sleep(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)
        effective_clock.advance(seconds)

    return PipelineDeps(
        settings=settings,
        session_factory=make_session_factory(engine),
        source_factory=lambda: _source_factory(source),
        robots=robots or _robots_gate(),
        chat_client=chat_client,
        clock=effective_clock,
        sleep=_sleep,
        rng=random.Random(20260101),
    )


def test_run_once_happy_path_exports_and_dispatches(
    tmp_path: Path,
    engine: Engine,
) -> None:
    token = "synth-pipeline-token-001"
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        data_dir=tmp_path / "data",
        export_dir=tmp_path / "exports",
        target_url="http://127.0.0.1:8611/",
        min_interval_seconds=0.0,
        backoff_base_seconds=0.01,
        backoff_cap_seconds=0.05,
        chat_base_url="http://127.0.0.1:8612",
        chat_bot_token=SecretStr(token),
        chat_id="1001",
    )
    day0_html = render_catalogue(_sample_products(), date(2026, 1, 1), complete=True)
    sender = _FakeAlertSender(
        [
            SendResult(ok=True, retryable=False, message_id="10"),
            SendResult(ok=True, retryable=False, message_id="11"),
        ]
    )
    clock = FixedClock(datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC), step=timedelta(seconds=1))
    deps = _make_deps(
        settings,
        engine,
        _StubSource([RenderedPage(html=day0_html, final_url=settings.target_url)]),
        chat_client=sender,
        clock=clock,
    )

    summary0 = run_once(deps, RunTrigger.CLI)
    assert isinstance(summary0, RunSummary)
    assert summary0.status == RunStatus.SUCCESS
    assert summary0.obs_day == date(2026, 1, 1)
    assert summary0.attempts == 1
    assert summary0.items_seen == 2
    assert summary0.items_valid == 2
    assert summary0.observations_inserted == 2
    assert summary0.rejects_count == 0
    assert summary0.changes_count == 2
    assert summary0.alerts_enqueued == 0
    assert summary0.alerts_sent == 0
    assert summary0.observations_exported == 2
    assert summary0.changes_exported == 2
    assert summary0.latest_exported == 2
    assert (settings.export_dir / "observations.csv").is_file()
    assert (settings.export_dir / "changes.csv").is_file()
    assert (settings.export_dir / "latest_prices.csv").is_file()

    # Day 1: P0001 drops 20% and P0002 comes back in stock -> 2 alerts enqueued and sent.
    day1_products = [
        ShopProduct(
            id="P0001",
            title="Trailhead Merino Beanie",
            brand="Northwind Gear",
            price_minor=1600,
            currency="EUR",
            stock=StockState.IN_STOCK,
            stock_qty=12,
            url="/product/P0001",
        ),
        ShopProduct(
            id="P0002",
            title="Cedar Camp Mug",
            brand="Bluefern Supply",
            price_minor=1500,
            currency="EUR",
            stock=StockState.IN_STOCK,
            stock_qty=8,
            url="/product/P0002",
        ),
    ]
    day1_html = render_catalogue(day1_products, date(2026, 1, 2), complete=True)
    deps1 = _make_deps(
        settings,
        engine,
        _StubSource([RenderedPage(html=day1_html, final_url=settings.target_url)]),
        chat_client=sender,
        clock=clock,
    )
    summary1 = run_once(deps1, RunTrigger.CLI)
    assert summary1.status == RunStatus.SUCCESS
    assert summary1.changes_count == 2
    assert summary1.alerts_enqueued == 2
    assert summary1.alerts_sent == 2
    assert summary1.alerts_pending == 0
    assert len(sender.sent_texts) == 2

    with make_session_factory(engine)() as db:
        run_row = db.get(Run, summary1.run_id)
        assert run_row is not None
        assert run_row.status == RunStatus.SUCCESS.value
        assert run_row.finished_at is not None
        assert run_row.alerts_enqueued == 2
        alerts = db.scalars(select(Alert).order_by(Alert.id.asc())).all()
        assert [a.status for a in alerts] == [AlertStatus.SENT.value, AlertStatus.SENT.value]


def test_run_once_partial_and_failed_statuses(
    settings: Settings,
    engine: Engine,
) -> None:
    # Partial: one item missing price -> 1 valid, 1 reject, status partial.
    raw_items = [
        _sample_products()[0].to_api_dict(),
        _sample_products()[1].to_api_dict(omit_price=True),
    ]
    partial_html = render_catalogue(raw_items, date(2026, 1, 1), complete=True)
    fast_settings = settings.model_copy(
        update={
            "max_attempts": 2,
            "min_interval_seconds": 0.0,
            "backoff_base_seconds": 0.01,
            "backoff_cap_seconds": 0.02,
        }
    )
    deps_partial = _make_deps(
        fast_settings,
        engine,
        _StubSource([RenderedPage(html=partial_html, final_url=fast_settings.target_url)]),
    )
    partial_summary = run_once(deps_partial, RunTrigger.CLI)
    assert partial_summary.status == RunStatus.PARTIAL
    assert partial_summary.items_valid == 1
    assert partial_summary.rejects_count == 1
    assert partial_summary.attempts == 2

    # Failed: navigation error on every attempt -> status failed with error_code.
    deps_failed = _make_deps(
        fast_settings,
        engine,
        _StubSource([PageFetchError("nav_timeout", "timed out loading page")]),
    )
    failed_summary = run_once(deps_failed, RunTrigger.CLI)
    assert failed_summary.status == RunStatus.FAILED
    assert failed_summary.error_code == "nav_timeout"
    assert failed_summary.error_message is not None
    assert failed_summary.obs_day is None
    assert failed_summary.items_valid == 0


def test_run_once_lock_busy_inserts_no_run_row(
    settings: Settings,
    engine: Engine,
) -> None:
    source = _StubSource([RenderedPage(html="<html></html>", final_url=settings.target_url)])
    deps = _make_deps(settings, engine, source)

    with RunLock(settings.data_dir / "run.lock"), pytest.raises(RunLockBusy):
        run_once(deps, RunTrigger.CLI)

    assert source.calls == []
    with make_session_factory(engine)() as db:
        assert db.scalars(select(Run)).all() == []


def test_run_once_closes_stale_running_rows_as_interrupted(
    settings: Settings,
    engine: Engine,
) -> None:
    factory = make_session_factory(engine)
    stale_started = datetime(2026, 1, 1, 8, 0, 0, tzinfo=UTC)
    with factory() as db:
        stale = Run(
            target_url=settings.target_url,
            trigger=RunTrigger.CLI.value,
            status=RunStatus.RUNNING.value,
            started_at=stale_started,
        )
        db.add(stale)
        db.commit()
        stale_id = stale.id

    html = render_catalogue(_sample_products(), date(2026, 1, 1), complete=True)
    deps = _make_deps(
        settings,
        engine,
        _StubSource([RenderedPage(html=html, final_url=settings.target_url)]),
    )
    summary = run_once(deps, RunTrigger.CLI)
    assert summary.status == RunStatus.SUCCESS

    with factory() as db:
        stale_after = db.get(Run, stale_id)
        assert stale_after is not None
        assert stale_after.status == RunStatus.FAILED.value
        assert stale_after.error_code == "interrupted"
        assert stale_after.finished_at is not None


def test_run_once_export_failure_records_error_without_losing_stored_data(
    settings: Settings,
    engine: Engine,
) -> None:
    settings.export_dir.mkdir(parents=True, exist_ok=True)
    foreign_csv = settings.export_dir / "observations.csv"
    foreign_csv.write_text("foreign,header\n1,2\n", encoding="utf-8")

    html = render_catalogue(_sample_products(), date(2026, 1, 1), complete=True)
    deps = _make_deps(
        settings,
        engine,
        _StubSource([RenderedPage(html=html, final_url=settings.target_url)]),
    )
    summary = run_once(deps, RunTrigger.CLI)
    assert summary.status == RunStatus.SUCCESS
    assert summary.error_code == "export_failed"
    assert summary.observations_inserted == 2

    # Foreign file untouched and DB data still committed!
    assert foreign_csv.read_text(encoding="utf-8") == "foreign,header\n1,2\n"
    with make_session_factory(engine)() as db:
        assert len(db.scalars(select(Observation)).all()) == 2
        assert len(db.scalars(select(Product)).all()) == 2
        assert len(db.scalars(select(Change)).all()) == 2
        run_row = db.get(Run, summary.run_id)
        assert run_row is not None
        assert run_row.status == RunStatus.SUCCESS.value
        assert run_row.error_code == "export_failed"

    # Partial scrape + export failure preserves PARTIAL status and sets error_code=export_failed.
    partial_items = [
        _sample_products()[0].to_api_dict(),
        _sample_products()[1].to_api_dict(omit_price=True),
    ]
    partial_html = render_catalogue(partial_items, date(2026, 1, 2), complete=True)
    fast_settings = settings.model_copy(
        update={
            "max_attempts": 1,
            "min_interval_seconds": 0.0,
        }
    )
    deps_partial = _make_deps(
        fast_settings,
        engine,
        _StubSource([RenderedPage(html=partial_html, final_url=fast_settings.target_url)]),
    )
    partial_summary = run_once(deps_partial, RunTrigger.CLI)
    assert partial_summary.status == RunStatus.PARTIAL
    assert partial_summary.error_code == "export_failed"
    with make_session_factory(engine)() as db:
        partial_row = db.get(Run, partial_summary.run_id)
        assert partial_row is not None
        assert partial_row.status == RunStatus.PARTIAL.value
        assert partial_row.error_code == "export_failed"


def test_run_once_robots_disallow_fails_without_calling_source(
    settings: Settings,
    engine: Engine,
) -> None:
    source = _StubSource([RenderedPage(html="<html></html>", final_url=settings.target_url)])
    robots = _robots_gate("User-agent: *\nDisallow: /\n")
    deps = _make_deps(settings, engine, source, robots=robots)

    summary = run_once(deps, RunTrigger.CLI)
    assert summary.status == RunStatus.FAILED
    assert summary.error_code == "robots_disallowed"
    assert summary.attempts == 0
    assert source.calls == []


def test_dispatch_commits_each_alert_state_and_before_sleep(
    tmp_path: Path,
    engine: Engine,
) -> None:
    """Verify commit-before-dispatch, commit-between-sends, and commit-before-sleep."""
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        data_dir=tmp_path / "data",
        export_dir=tmp_path / "exports",
        target_url="http://127.0.0.1:8611/",
        min_interval_seconds=0.0,
        chat_base_url="http://127.0.0.1:8612",
        chat_bot_token=SecretStr("synth-commit-token"),
        chat_id="1001",
        alert_backoff_base_seconds=0.5,
        alert_backoff_cap_seconds=1.0,
        alert_max_wait_seconds=10.0,
    )
    factory = make_session_factory(engine)
    clock = FixedClock(datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC), step=timedelta(seconds=1))

    # Seed day 0 first.
    day0_html = render_catalogue(_sample_products(), date(2026, 1, 1), complete=True)
    run_once(
        _make_deps(
            settings,
            engine,
            _StubSource([RenderedPage(html=day0_html, final_url=settings.target_url)]),
            clock=clock,
        ),
        RunTrigger.CLI,
    )

    # Day 1 produces 2 alertable changes.
    # Alert 1 succeeds on send 1; Alert 2 gets 503 on send 2, then succeeds on send 3.
    observed_in_second_send: list[tuple[str, int]] = []
    observed_in_sleep: list[tuple[str, int]] = []

    class _InspectingSender:
        def __init__(self) -> None:
            self.call_num = 0

        def send(self, text: str) -> SendResult:
            _ = text
            self.call_num += 1
            if self.call_num == 1:
                # Step 5 transaction MUST already be committed before first alert send.
                with factory() as reader:
                    assert len(reader.scalars(select(Alert)).all()) == 2
                return SendResult(ok=True, retryable=False, message_id="101")
            if self.call_num == 2:
                # Alert 1's SENT state MUST already be committed before sending Alert 2!
                with factory() as reader:
                    rows = reader.scalars(select(Alert).order_by(Alert.id.asc())).all()
                    observed_in_second_send.extend((a.status, a.attempts) for a in rows)
                return SendResult(ok=False, retryable=True, retry_after=3, error="http_429")
            return SendResult(ok=True, retryable=False, message_id="102")

    def _inspecting_sleep(seconds: float) -> None:
        # Before sleeping for retry backoff, Alert 2's retry state MUST already be committed!
        with factory() as reader:
            rows = reader.scalars(select(Alert).order_by(Alert.id.asc())).all()
            observed_in_sleep.extend((a.status, a.attempts) for a in rows)
        clock.advance(seconds)

    day1_products = [
        ShopProduct(
            id="P0001",
            title="Trailhead Merino Beanie",
            brand="Northwind Gear",
            price_minor=1600,
            currency="EUR",
            stock=StockState.IN_STOCK,
            stock_qty=12,
            url="/product/P0001",
        ),
        ShopProduct(
            id="P0002",
            title="Cedar Camp Mug",
            brand="Bluefern Supply",
            price_minor=1500,
            currency="EUR",
            stock=StockState.IN_STOCK,
            stock_qty=8,
            url="/product/P0002",
        ),
    ]
    day1_html = render_catalogue(day1_products, date(2026, 1, 2), complete=True)
    deps1 = PipelineDeps(
        settings=settings,
        session_factory=factory,
        source_factory=lambda: _source_factory(
            _StubSource([RenderedPage(html=day1_html, final_url=settings.target_url)])
        ),
        robots=_robots_gate(),
        chat_client=_InspectingSender(),
        clock=clock,
        sleep=_inspecting_sleep,
        rng=random.Random(20260101),
    )

    summary = run_once(deps1, RunTrigger.CLI)
    assert summary.alerts_sent == 2
    assert summary.alerts_retried == 1
    assert observed_in_second_send == [
        (AlertStatus.SENT.value, 1),
        (AlertStatus.PENDING.value, 0),
    ]
    assert observed_in_sleep == [
        (AlertStatus.SENT.value, 1),
        (AlertStatus.PENDING.value, 1),
    ]


def test_make_run_trigger_runs_in_background_and_rejects_concurrent(
    settings: Settings,
    engine: Engine,
) -> None:
    started_event = threading.Event()
    release_event = threading.Event()
    done_event = threading.Event()
    completed: list[RunSummary] = []

    html = render_catalogue(_sample_products(), date(2026, 1, 1), complete=True)

    class _BlockingSource:
        def fetch(self, url: str) -> RenderedPage:
            started_event.set()
            release_event.wait(timeout=5.0)
            return RenderedPage(html=html, final_url=url)

    deps = _make_deps(settings, engine, _BlockingSource())

    def _on_complete(summary: RunSummary) -> None:
        completed.append(summary)
        done_event.set()

    trigger = make_run_trigger(deps, on_complete=_on_complete)

    assert trigger() == TriggerOutcome.STARTED
    assert started_event.wait(timeout=5.0)
    # Second trigger while first is in progress must return BUSY immediately.
    assert trigger() == TriggerOutcome.BUSY

    release_event.set()
    assert done_event.wait(timeout=5.0)
    assert len(completed) == 1
    assert completed[0].status == RunStatus.SUCCESS
    assert completed[0].trigger == RunTrigger.DASHBOARD

    with make_session_factory(engine)() as db:
        runs = db.scalars(select(Run)).all()
        assert len(runs) == 1
        assert runs[0].trigger == RunTrigger.DASHBOARD.value


def test_pipeline_error_message_and_repr_never_leak_secrets(
    tmp_path: Path,
    engine: Engine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_token = "synth-secret-pipeline-tok-987"
    secret_dsn_pass = "synth-db-pass-456"
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        data_dir=tmp_path / "data",
        export_dir=tmp_path / "exports",
        target_url="http://127.0.0.1:8611/",
        chat_base_url="http://127.0.0.1:8612",
        chat_bot_token=SecretStr(secret_token),
        chat_id="1001",
    )
    configure_logging("DEBUG", extra_secrets=(secret_token, secret_dsn_pass))
    caplog.set_level(logging.DEBUG, logger="shop_scraper.pipeline.run")

    class _ExplodingSourceFactory:
        def __enter__(self) -> PageSource:
            cred_url = "http://" + f"user:{secret_dsn_pass}@127.0.0.1/bot{secret_token}/sendMessage"
            raise RuntimeError(f"boom {cred_url}")

        def __exit__(self, *args: object) -> None:
            return None

    deps = PipelineDeps(
        settings=settings,
        session_factory=make_session_factory(engine),
        source_factory=_ExplodingSourceFactory,
        robots=_robots_gate(),
        clock=FixedClock(),
        sleep=lambda _s: None,
        rng=random.Random(1),
    )

    assert secret_token not in repr(deps)
    assert "sqlite" not in repr(deps)

    summary = run_once(deps, RunTrigger.CLI)
    assert summary.status == RunStatus.FAILED
    assert summary.error_code == "unexpected_error"
    assert summary.error_message is not None
    assert secret_token not in summary.error_message
    assert secret_dsn_pass not in summary.error_message
    assert "[REDACTED]" in summary.error_message or "[URL]" in summary.error_message

    # Verify DB rows across all tables are clean.
    with make_session_factory(engine)() as db:
        for run in db.scalars(select(Run)).all():
            blob = f"{run.target_url} {run.error_code} {run.error_message}"
            assert secret_token not in blob
            assert secret_dsn_pass not in blob
        for rej in db.scalars(select(Reject)).all():
            blob = f"{rej.product_id} {rej.detail} {rej.raw}"
            assert secret_token not in blob
            assert secret_dsn_pass not in blob

    # Verify logs captured the redacted message and never the secret.
    assert caplog.text
    assert secret_token not in caplog.text
    assert secret_dsn_pass not in caplog.text
    assert "[REDACTED]" in caplog.text


def test_store_records_uses_snapshot_for_default_seed(settings: Settings, engine: Engine) -> None:
    """Quick smoke that default shop snapshot passes cleanly through run_once."""
    day0 = snapshot(20260101, 60, 0)
    html = render_catalogue(day0, market_date(0), complete=True)
    deps = _make_deps(
        settings,
        engine,
        _StubSource([RenderedPage(html=html, final_url=settings.target_url)]),
    )
    summary = run_once(deps, RunTrigger.CLI)
    assert summary.status == RunStatus.SUCCESS
    assert summary.observations_inserted == len(day0)


def test_run_once_unexpected_error_in_store_records_finalizes_run_and_releases_lock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    engine: Engine,
) -> None:
    import shop_scraper.pipeline.run as run_mod

    secret = "synth-m1-store-secret-999"
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        data_dir=tmp_path / "data",
        export_dir=tmp_path / "exports",
        target_url="http://127.0.0.1:8611/",
        chat_base_url="http://127.0.0.1:8612",
        chat_bot_token=SecretStr(secret),
        chat_id="1001",
    )
    html = render_catalogue(_sample_products(), date(2026, 1, 1), complete=True)

    def _boom(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError(f"db exploded /bot{secret}/sendMessage")

    monkeypatch.setattr(run_mod, "store_records", _boom)

    deps = _make_deps(
        settings,
        engine,
        _StubSource([RenderedPage(html=html, final_url=settings.target_url)]),
    )
    summary = run_once(deps, RunTrigger.CLI)
    assert summary.status == RunStatus.FAILED
    assert summary.error_code == "unexpected_error"
    assert summary.error_message is not None
    assert secret not in summary.error_message

    # Lock must be released and immediately re-acquirable.
    with RunLock(settings.data_dir / "run.lock") as lock:
        assert lock.locked

    # Run row must be finalized as failed with finished_at and zero partial data.
    with make_session_factory(engine)() as db:
        run_row = db.get(Run, summary.run_id)
        assert run_row is not None
        assert run_row.status == RunStatus.FAILED.value
        assert run_row.error_code == "unexpected_error"
        assert run_row.error_message is not None
        assert secret not in run_row.error_message
        assert run_row.finished_at is not None
        assert db.scalars(select(Product)).all() == []
        assert db.scalars(select(Observation)).all() == []
        assert db.scalars(select(Change)).all() == []
        assert db.scalars(select(Reject)).all() == []
        assert db.scalars(select(Alert)).all() == []

    # Same behavior via dashboard trigger path.
    done = threading.Event()
    triggered: list[RunSummary] = []
    trigger = make_run_trigger(
        deps,
        on_complete=lambda s: (triggered.append(s), done.set()),
    )
    assert trigger() == TriggerOutcome.STARTED
    assert done.wait(timeout=5.0)
    assert len(triggered) == 1
    assert triggered[0].status == RunStatus.FAILED
    assert triggered[0].error_code == "unexpected_error"
    with make_session_factory(engine)() as db:
        dash_row = db.get(Run, triggered[0].run_id)
        assert dash_row is not None
        assert dash_row.status == RunStatus.FAILED.value
        assert dash_row.finished_at is not None
