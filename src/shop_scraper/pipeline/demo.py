"""Self-contained 9-step offline demo scenario with real headless Chromium (AC24)."""

from __future__ import annotations

import csv
import random
import tempfile
import time
from collections import deque
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

import httpx
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from demo_shop.app import create_app as create_shop_app
from demo_shop.market import ShopProduct, market_date, snapshot
from mock_chat.app import create_app as create_chat_app
from shop_scraper.alerts.client import ChatClient
from shop_scraper.alerts.rules import select_alertable
from shop_scraper.clock import FixedClock
from shop_scraper.config import Settings, ShopConfig
from shop_scraper.db.engine import init_db, make_engine, make_session_factory
from shop_scraper.db.models import Alert, Change, Observation, Product, Reject, Run
from shop_scraper.export.csv_export import (
    CHANGES_HEADER,
    LATEST_PRICES_HEADER,
    OBSERVATIONS_HEADER,
)
from shop_scraper.localserver import serve_in_thread
from shop_scraper.logging_setup import configure_logging
from shop_scraper.pipeline.lock import RunLock, RunLockBusy
from shop_scraper.pipeline.run import PipelineDeps, RunSummary, run_once
from shop_scraper.schemas import (
    AlertStatus,
    ChangeKind,
    RejectReason,
    RunStatus,
    RunTrigger,
    StockState,
)
from shop_scraper.scraper.playwright_source import PlaywrightSource
from shop_scraper.scraper.robots import RobotsGate
from shop_scraper.storage.detect import compute_pct_change_bp

DEMO_SEED: Final[int] = 20260101
DEMO_CATALOGUE_SIZE: Final[int] = 60
DEMO_BOT_TOKEN: Final[str] = "demo-offline-token-2026"
DEMO_CHAT_ID: Final[str] = "demo-alerts-channel"

# Twelve transient chat failures across the 3 Day-4 alertable changes with alert_max_attempts=5
# deterministically drives 1 alert to dead (5 attempts) and 2 alerts to retried+sent.
_DAY4_FAIL_PLAN: Final[tuple[int, ...]] = (
    503,
    429,
    503,
    503,
    503,
    503,
    503,
    503,
    503,
    503,
    503,
    503,
)


class DemoConfigError(ValueError):
    """Raised when ``run_demo_offline`` is given an invalid or non-empty output directory."""


class DemoAssertionError(RuntimeError):
    """Raised when an AC24 offline demo verification check fails."""


@dataclass(frozen=True, slots=True)
class DemoStepSummary:
    """Deterministic summary row for one step of the offline demo."""

    step: int
    label: str
    market_day: int | None
    status: str
    attempts: int
    in_page_retries: int
    inserted: int
    rejects: int
    changes: int
    alerts_sent: int
    alerts_dead: int
    note: str


@dataclass(frozen=True, slots=True)
class DemoSummary:
    """Complete deterministic summary of the 9-step offline demo."""

    steps: tuple[DemoStepSummary, ...]
    total_runs: int
    total_products: int
    total_observations: int
    total_changes: int
    total_alerts_sent: int
    total_alerts_dead: int
    csv_observations_rows: int
    csv_changes_rows: int
    csv_latest_rows: int
    lock_refused: bool


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise DemoAssertionError(message)


def _day1_ground_truth(
    day0_items: list[ShopProduct],
    day1_items: list[ShopProduct],
) -> set[tuple[str, str, int | None, int | None, int | None, str | None, str | None]]:
    available = {StockState.IN_STOCK, StockState.LOW_STOCK}
    prev_map = {item.id: item for item in day0_items}
    cur_map = {item.id: item for item in day1_items}
    expected: set[tuple[str, str, int | None, int | None, int | None, str | None, str | None]] = (
        set()
    )

    for pid, item in cur_map.items():
        old = prev_map.get(pid)
        if old is None:
            expected.add(
                (
                    pid,
                    ChangeKind.NEW_PRODUCT.value,
                    None,
                    item.price_minor,
                    None,
                    None,
                    item.stock.value,
                )
            )
            continue
        if old.currency == item.currency and old.price_minor != item.price_minor:
            kind = (
                ChangeKind.PRICE_UP.value
                if item.price_minor > old.price_minor
                else ChangeKind.PRICE_DOWN.value
            )
            expected.add(
                (
                    pid,
                    kind,
                    old.price_minor,
                    item.price_minor,
                    compute_pct_change_bp(old.price_minor, item.price_minor),
                    None,
                    None,
                )
            )
        if old.stock in available and item.stock == StockState.OUT_OF_STOCK:
            expected.add(
                (
                    pid,
                    ChangeKind.OUT_OF_STOCK.value,
                    None,
                    None,
                    None,
                    old.stock.value,
                    item.stock.value,
                )
            )
        elif old.stock == StockState.OUT_OF_STOCK and item.stock in available:
            expected.add(
                (
                    pid,
                    ChangeKind.BACK_IN_STOCK.value,
                    None,
                    None,
                    None,
                    old.stock.value,
                    item.stock.value,
                )
            )

    for pid in sorted(set(prev_map) - set(cur_map)):
        expected.add((pid, ChangeKind.REMOVED_PRODUCT.value, None, None, None, None, None))
    return expected


def _count_csv_rows(path: Path, expected_header: tuple[str, ...]) -> int:
    _require(path.is_file(), f"missing CSV export: {path.name}")
    text = path.read_text(encoding="utf-8")
    _require(DEMO_BOT_TOKEN not in text, f"bot token leaked in {path.name}")
    rows = list(csv.reader(text.splitlines()))
    _require(bool(rows), f"empty CSV export: {path.name}")
    _require(tuple(rows[0]) == expected_header, f"unexpected header in {path.name}")
    return len(rows) - 1


def _step_from_run(
    step: int,
    label: str,
    market_day: int,
    summary: RunSummary,
    note: str,
) -> DemoStepSummary:
    return DemoStepSummary(
        step=step,
        label=label,
        market_day=market_day,
        status=summary.status.value,
        attempts=summary.attempts,
        in_page_retries=summary.in_page_retries,
        inserted=summary.observations_inserted,
        rejects=summary.rejects_count,
        changes=summary.changes_count,
        alerts_sent=summary.alerts_sent,
        alerts_dead=summary.alerts_dead,
        note=note,
    )


def _db_count(session: Session, model: type[object]) -> int:
    val = session.scalar(select(func.count()).select_from(model))
    return int(val or 0)


def run_demo_offline(out_dir: Path | str | None = None) -> DemoSummary:
    """Run the complete 9-step AC24 offline demo and assert every invariant."""
    if out_dir is not None:
        candidate_dir = Path(out_dir)
        if candidate_dir.exists():
            if not candidate_dir.is_dir():
                raise DemoConfigError("demo output directory must be a directory")
            if any(candidate_dir.iterdir()):
                raise DemoConfigError("demo output directory must be empty")

    configure_logging("WARNING", extra_secrets=(DEMO_BOT_TOKEN,))

    with ExitStack() as stack:
        if out_dir is None:
            work_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ss-demo-")))
        else:
            work_dir = Path(out_dir)
            work_dir.mkdir(parents=True, exist_ok=True)

        data_dir = work_dir / "data"
        export_dir = work_dir / "exports"
        db_path = work_dir / "demo.db"

        clock = FixedClock(datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC), step=timedelta(0))

        shop_cfg = ShopConfig(
            host="127.0.0.1",
            seed=DEMO_SEED,
            catalogue_size=DEMO_CATALOGUE_SIZE,
            clock="fixed",
            day=0,
        )
        shop_app = create_shop_app(shop_cfg, allow_container=False)
        chat_app = create_chat_app(DEMO_BOT_TOKEN, clock=clock, retry_after=0)

        shop_url = stack.enter_context(serve_in_thread(shop_app, host="127.0.0.1", port=0))
        chat_url = stack.enter_context(serve_in_thread(chat_app, host="127.0.0.1", port=0))

        settings = Settings(
            database_url=f"sqlite:///{db_path}",
            data_dir=data_dir,
            export_dir=export_dir,
            log_level="WARNING",
            target_url=f"{shop_url}/",
            allowed_target_hosts=("127.0.0.1",),
            min_interval_seconds=0.05,
            scroll_pause_ms=40,
            robots_timeout_seconds=5.0,
            nav_timeout_seconds=15.0,
            element_timeout_seconds=5.0,
            pass_timeout_seconds=45.0,
            inpage_retries=3,
            max_attempts=2,
            backoff_base_seconds=0.05,
            backoff_cap_seconds=0.15,
            chat_base_url=chat_url,
            chat_bot_token=SecretStr(DEMO_BOT_TOKEN),
            chat_id=DEMO_CHAT_ID,
            allowed_chat_hosts=("127.0.0.1",),
            alert_price_drop_pct=10.0,
            alert_price_rise_pct=None,
            alert_kinds=(ChangeKind.BACK_IN_STOCK,),
            alert_timeout_seconds=5.0,
            alert_max_attempts=5,
            alert_backoff_base_seconds=0.5,
            alert_backoff_cap_seconds=2.0,
            alert_max_wait_seconds=60.0,
        )

        engine = make_engine(settings.database_url)
        stack.callback(engine.dispose)
        init_db(engine)
        session_factory = make_session_factory(engine)

        robots_http = stack.enter_context(httpx.Client(timeout=settings.robots_timeout_seconds))
        chat_http = stack.enter_context(httpx.Client(timeout=settings.alert_timeout_seconds))

        robots = RobotsGate(
            robots_http,
            settings.user_agent,
            timeout=settings.robots_timeout_seconds,
        )
        chat_client = ChatClient(
            chat_http,
            base_url=chat_url,
            token=SecretStr(DEMO_BOT_TOKEN),
            chat_id=DEMO_CHAT_ID,
            timeout=settings.alert_timeout_seconds,
            allowed_hosts=settings.allowed_chat_hosts,
        )

        browser_rng = random.Random(DEMO_SEED)
        pipeline_rng = random.Random(DEMO_SEED)

        def _demo_sleep(seconds: float) -> None:
            if seconds > 0.0:
                clock.advance(timedelta(seconds=seconds) + timedelta(microseconds=1))

        shared_source = stack.enter_context(
            PlaywrightSource(settings, sleep=time.sleep, rng=browser_rng)
        )

        deps = PipelineDeps(
            settings=settings,
            session_factory=session_factory,
            source_factory=lambda: nullcontext(shared_source),
            robots=robots,
            chat_client=chat_client,
            clock=clock,
            sleep=_demo_sleep,
            rng=pipeline_rng,
        )

        steps: list[DemoStepSummary] = []

        # Step 1: Day 0 baseline — all listed products stored as new_product, zero alerts.
        shop_app.state.faults.reset()
        shop_app.state.market.set_day(0)
        day0_snap = snapshot(DEMO_SEED, DEMO_CATALOGUE_SIZE, 0)
        run0 = run_once(deps, RunTrigger.DEMO)
        _require(run0.status == RunStatus.SUCCESS, f"step 1 status={run0.status}")
        _require(run0.obs_day == market_date(0), "step 1 wrong obs_day")
        _require(
            run0.observations_inserted == len(day0_snap),
            f"step 1 inserted={run0.observations_inserted} expected={len(day0_snap)}",
        )
        _require(run0.changes_count == len(day0_snap), "step 1 changes mismatch")
        _require(run0.alerts_enqueued == 0 and run0.alerts_sent == 0, "step 1 unexpected alerts")
        _require(len(chat_app.state.messages) == 0, "step 1 chat received unexpected message")
        with session_factory() as db:
            kinds0 = set(db.scalars(select(Change.kind).where(Change.run_id == run0.run_id)).all())
            _require(kinds0 == {ChangeKind.NEW_PRODUCT.value}, f"step 1 kinds={kinds0}")
        steps.append(_step_from_run(1, "day0-baseline", 0, run0, "baseline new_product, 0 alerts"))

        # Step 2: Day 1 — changes match ground truth; matching alerts delivered to chat.
        clock.advance(timedelta(days=1))
        shop_app.state.market.set_day(1)
        day1_snap = snapshot(DEMO_SEED, DEMO_CATALOGUE_SIZE, 1)
        run1 = run_once(deps, RunTrigger.DEMO)
        _require(run1.status == RunStatus.SUCCESS, f"step 2 status={run1.status}")
        with session_factory() as db:
            day1_rows = db.scalars(select(Change).where(Change.run_id == run1.run_id)).all()
            actual_day1 = {
                (
                    c.product_id,
                    c.kind,
                    c.old_price_minor,
                    c.new_price_minor,
                    c.pct_change_bp,
                    c.old_stock,
                    c.new_stock,
                )
                for c in day1_rows
            }
        expected_day1 = _day1_ground_truth(day0_snap, day1_snap)
        _require(actual_day1 == expected_day1, "step 2 changes did not match ground truth")
        expected_day1_alert_ids = {chg.id for chg in select_alertable(day1_rows, settings)}
        with session_factory() as db:
            actual_day1_alert_ids = set(
                db.scalars(
                    select(Alert.change_id)
                    .join(Change, Alert.change_id == Change.id)
                    .where(Change.run_id == run1.run_id, Alert.status == AlertStatus.SENT.value)
                ).all()
            )
        _require(
            actual_day1_alert_ids == expected_day1_alert_ids,
            "step 2 alerted change IDs did not match alert rule selection",
        )
        _require(run1.alerts_enqueued > 0, "step 2 expected alertable changes")
        _require(run1.alerts_sent == run1.alerts_enqueued, "step 2 not all alerts sent")
        _require(
            len(chat_app.state.messages) == run1.alerts_sent,
            "step 2 chat message count mismatch",
        )
        steps.append(_step_from_run(2, "day1-changes", 1, run1, "ground-truth + alerts delivered"))

        # Step 3: Day 2 with error-burst + latency faults -> success with >=1 in-page retry.
        clock.advance(timedelta(days=1))
        shop_app.state.faults.reset()
        shop_app.state.market.set_day(2)
        shop_app.state.faults.error_burst = 1
        shop_app.state.faults.latency_ms = 25
        run2 = run_once(deps, RunTrigger.DEMO)
        _require(run2.status == RunStatus.SUCCESS, f"step 3 status={run2.status}")
        _require(run2.in_page_retries >= 1, f"step 3 in_page_retries={run2.in_page_retries}")
        _require(run2.rejects_count == 0, "step 3 unexpected rejects")
        steps.append(_step_from_run(3, "day2-fault-burst", 2, run2, "recovered via in-page retry"))

        # Step 4: Day 3 with missing-price (1 load) + reorder -> success with attempts == 2.
        clock.advance(timedelta(days=1))
        shop_app.state.faults.reset()
        shop_app.state.market.set_day(3)
        shop_app.state.faults.missing_price_loads = 1
        shop_app.state.faults.reorder = True
        run3 = run_once(deps, RunTrigger.DEMO)
        _require(run3.status == RunStatus.SUCCESS, f"step 4 status={run3.status}")
        _require(run3.attempts == 2, f"step 4 attempts={run3.attempts} expected=2")
        _require(run3.rejects_count == 0, "step 4 unexpected rejects after merge")
        steps.append(_step_from_run(4, "day3-reorder-retry", 3, run3, "merged clean in 2 attempts"))

        # Step 5: Day 4 with chat failures -> retried+sent alert and 1 dead at max attempts.
        clock.advance(timedelta(days=1))
        shop_app.state.faults.reset()
        shop_app.state.market.set_day(4)
        chat_app.state.fail_plan = deque(_DAY4_FAIL_PLAN)
        run4 = run_once(deps, RunTrigger.DEMO)
        _require(run4.status == RunStatus.SUCCESS, f"step 5 status={run4.status}")
        _require(run4.alerts_dead == 1, f"step 5 alerts_dead={run4.alerts_dead} expected=1")
        _require(run4.alerts_sent >= 1, f"step 5 alerts_sent={run4.alerts_sent}")
        _require(run4.alerts_retried >= 1, "step 5 expected alert retries")
        with session_factory() as db:
            day4_alerts = db.scalars(
                select(Alert)
                .join(Change, Alert.change_id == Change.id)
                .where(Change.run_id == run4.run_id)
                .order_by(Alert.id.asc())
            ).all()
            retried_and_sent = [
                a for a in day4_alerts if a.status == AlertStatus.SENT.value and a.attempts > 1
            ]
            dead_at_max = [
                a
                for a in day4_alerts
                if a.status == AlertStatus.DEAD.value and a.attempts == settings.alert_max_attempts
            ]
            _require(len(retried_and_sent) >= 1, "step 5 expected at least one retried+sent alert")
            _require(len(dead_at_max) == 1, "step 5 expected one dead alert at max attempts")
        steps.append(
            _step_from_run(5, "day4-chat-faults", 4, run4, "retried->sent + 1 dead-letter")
        )

        # Step 6: Day 4 again -> zero new observations, changes, alerts, and export bytes.
        clock.advance(timedelta(minutes=5))
        chat_app.state.fail_plan.clear()
        obs_bytes_before = (export_dir / "observations.csv").read_bytes()
        chg_bytes_before = (export_dir / "changes.csv").read_bytes()
        lat_bytes_before = (export_dir / "latest_prices.csv").read_bytes()
        run4_repeat = run_once(deps, RunTrigger.DEMO)
        _require(run4_repeat.status == RunStatus.SUCCESS, f"step 6 status={run4_repeat.status}")
        _require(run4_repeat.observations_inserted == 0, "step 6 inserted unexpected observations")
        _require(run4_repeat.changes_count == 0, "step 6 detected unexpected changes")
        _require(run4_repeat.alerts_enqueued == 0, "step 6 enqueued unexpected alerts")
        _require(run4_repeat.alerts_sent == 0, "step 6 sent unexpected alerts")
        _require(
            (export_dir / "observations.csv").read_bytes() == obs_bytes_before,
            "step 6 observations.csv bytes changed",
        )
        _require(
            (export_dir / "changes.csv").read_bytes() == chg_bytes_before,
            "step 6 changes.csv bytes changed",
        )
        _require(
            (export_dir / "latest_prices.csv").read_bytes() == lat_bytes_before,
            "step 6 latest_prices.csv bytes changed",
        )
        steps.append(
            _step_from_run(6, "day4-idempotent", 4, run4_repeat, "0 new rows/export bytes")
        )

        # Step 7: Day 5 persistent missing price (partial, 1 reject, 0 removals), then clean re-run.
        clock.advance(timedelta(days=1))
        shop_app.state.faults.reset()
        shop_app.state.market.set_day(5)
        shop_app.state.faults.missing_price_loads = -1
        run5_partial = run_once(deps, RunTrigger.DEMO)
        _require(run5_partial.status == RunStatus.PARTIAL, f"step 7a status={run5_partial.status}")
        _require(run5_partial.rejects_count == 1, f"step 7a rejects={run5_partial.rejects_count}")
        with session_factory() as db:
            rejects_7a = db.scalars(
                select(Reject).where(Reject.run_id == run5_partial.run_id)
            ).all()
            _require(
                len(rejects_7a) == 1 and rejects_7a[0].reason == RejectReason.MISSING_PRICE.value,
                "step 7a expected single missing_price reject",
            )
            removals_7a = db.scalars(
                select(Change).where(
                    Change.run_id == run5_partial.run_id,
                    Change.kind == ChangeKind.REMOVED_PRODUCT.value,
                )
            ).all()
            _require(len(removals_7a) == 0, "step 7a partial run emitted removed_product")
        steps.append(
            _step_from_run(7, "day5-partial", 5, run5_partial, "1 missing_price reject, 0 removals")
        )

        clock.advance(timedelta(minutes=5))
        shop_app.state.faults.reset()
        run5_clean = run_once(deps, RunTrigger.DEMO)
        _require(run5_clean.status == RunStatus.SUCCESS, f"step 7b status={run5_clean.status}")
        _require(
            run5_clean.observations_inserted == 1,
            f"step 7b inserted={run5_clean.observations_inserted} expected=1",
        )
        _require(run5_clean.rejects_count == 0, "step 7b unexpected rejects")
        with session_factory() as db:
            removals_7b = db.scalars(
                select(Change).where(
                    Change.run_id == run5_clean.run_id,
                    Change.kind == ChangeKind.REMOVED_PRODUCT.value,
                )
            ).all()
            _require(len(removals_7b) >= 1, "step 7b expected removed_product after clean re-run")
        steps.append(
            _step_from_run(7, "day5-recovery", 5, run5_clean, "1 missing product + removals")
        )

        # Step 8: Concurrent run attempt refused by the run lock without adding a run row.
        with session_factory() as db:
            runs_before_lock = _db_count(db, Run)
        lock_refused = False
        with RunLock(settings.data_dir / "run.lock"):
            try:
                run_once(deps, RunTrigger.DEMO)
            except RunLockBusy:
                lock_refused = True
        _require(lock_refused, "step 8 expected RunLockBusy when lock held")
        with session_factory() as db:
            runs_after_lock = _db_count(db, Run)
        _require(runs_after_lock == runs_before_lock, "step 8 lock-busy inserted a run row")
        steps.append(
            DemoStepSummary(
                step=8,
                label="lock-busy-check",
                market_day=None,
                status="refused",
                attempts=0,
                in_page_retries=0,
                inserted=0,
                rejects=0,
                changes=0,
                alerts_sent=0,
                alerts_dead=0,
                note="concurrent run blocked by flock",
            )
        )

        # Step 9: Verify all three CSV exports match DB counts and contain no secrets.
        csv_obs = _count_csv_rows(export_dir / "observations.csv", OBSERVATIONS_HEADER)
        csv_chg = _count_csv_rows(export_dir / "changes.csv", CHANGES_HEADER)
        csv_lat = _count_csv_rows(export_dir / "latest_prices.csv", LATEST_PRICES_HEADER)

        with session_factory() as db:
            total_runs = _db_count(db, Run)
            total_products = _db_count(db, Product)
            total_observations = _db_count(db, Observation)
            total_changes = _db_count(db, Change)
            total_alerts_sent = int(
                db.scalar(
                    select(func.count())
                    .select_from(Alert)
                    .where(Alert.status == AlertStatus.SENT.value)
                )
                or 0
            )
            total_alerts_dead = int(
                db.scalar(
                    select(func.count())
                    .select_from(Alert)
                    .where(Alert.status == AlertStatus.DEAD.value)
                )
                or 0
            )
            # Confirm no DB error field contains the bot token.
            for run_row in db.scalars(select(Run)).all():
                blob = f"{run_row.target_url} {run_row.error_code} {run_row.error_message}"
                _require(DEMO_BOT_TOKEN not in blob, "bot token leaked in runs table")
            for alert_row in db.scalars(select(Alert)).all():
                blob = f"{alert_row.last_error} {alert_row.message_id}"
                _require(DEMO_BOT_TOKEN not in blob, "bot token leaked in alerts table")

        _require(
            csv_obs == total_observations,
            f"step 9 observations.csv ({csv_obs}) != DB ({total_observations})",
        )
        _require(
            csv_chg == total_changes,
            f"step 9 changes.csv ({csv_chg}) != DB ({total_changes})",
        )
        _require(
            csv_lat == total_products,
            f"step 9 latest_prices.csv ({csv_lat}) != DB ({total_products})",
        )
        steps.append(
            DemoStepSummary(
                step=9,
                label="csv-parity-check",
                market_day=None,
                status="verified",
                attempts=0,
                in_page_retries=0,
                inserted=0,
                rejects=0,
                changes=0,
                alerts_sent=0,
                alerts_dead=0,
                note=f"obs={csv_obs} chg={csv_chg} latest={csv_lat}",
            )
        )

        return DemoSummary(
            steps=tuple(steps),
            total_runs=total_runs,
            total_products=total_products,
            total_observations=total_observations,
            total_changes=total_changes,
            total_alerts_sent=total_alerts_sent,
            total_alerts_dead=total_alerts_dead,
            csv_observations_rows=csv_obs,
            csv_changes_rows=csv_chg,
            csv_latest_rows=csv_lat,
            lock_refused=lock_refused,
        )


def render_summary(summary: DemoSummary) -> str:
    """Render a deterministic, secret-free summary table suitable for byte-identical comparison."""
    headers = (
        "Step",
        "Scenario",
        "Day",
        "Status",
        "Att",
        "Retry",
        "Ins",
        "Rej",
        "Chg",
        "Sent",
        "Dead",
        "Notes",
    )
    rows: list[tuple[str, ...]] = [
        (
            str(s.step),
            s.label,
            "-" if s.market_day is None else str(s.market_day),
            s.status,
            str(s.attempts),
            str(s.in_page_retries),
            str(s.inserted),
            str(s.rejects),
            str(s.changes),
            str(s.alerts_sent),
            str(s.alerts_dead),
            s.note,
        )
        for s in summary.steps
    ]
    widths = [max(len(headers[i]), *(len(row[i]) for row in rows)) for i in range(len(headers))]

    def _fmt(cols: tuple[str, ...]) -> str:
        return " | ".join(cols[i].ljust(widths[i]) for i in range(len(cols))).rstrip()

    sep = "-+-".join("-" * w for w in widths)
    lines = [
        "Offline Demo Summary (seed=20260101, catalogue=60)",
        _fmt(headers),
        sep,
        *(_fmt(row) for row in rows),
        "",
        (
            f"Totals: runs={summary.total_runs} products={summary.total_products} "
            f"observations={summary.total_observations} changes={summary.total_changes} "
            f"alerts_sent={summary.total_alerts_sent} alerts_dead={summary.total_alerts_dead}"
        ),
        (
            f"CSV parity: observations.csv={summary.csv_observations_rows} "
            f"changes.csv={summary.csv_changes_rows} "
            f"latest_prices.csv={summary.csv_latest_rows} "
            f"lock_refused={'yes' if summary.lock_refused else 'no'}"
        ),
        "Result: PASS (all 9 AC24 checks verified)",
    ]
    return "\n".join(lines)
