"""Reusable database and record builders for storage, export, alert, and dashboard tests."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta

from sqlalchemy.orm import Session

from shop_scraper.clock import Clock, FixedClock
from shop_scraper.db.models import Alert, Change, Run
from shop_scraper.schemas import (
    AlertStatus,
    ProductRecord,
    RejectReason,
    RejectRecord,
    RunStatus,
    RunTrigger,
    StockState,
)
from shop_scraper.storage.detect import detect_changes
from shop_scraper.storage.ingest import IngestStats, store_records

DEFAULT_TARGET_URL = "http://127.0.0.1:8611/"


def make_record(
    product_id: str = "P0001",
    *,
    title: str = "Trailhead Merino Beanie",
    brand: str = "Northwind Gear",
    price_minor: int = 1999,
    currency: str = "EUR",
    stock: StockState = StockState.IN_STOCK,
    url: str | None = None,
) -> ProductRecord:
    """Build a valid synthetic ProductRecord."""
    resolved_url = url if url is not None else f"{DEFAULT_TARGET_URL}product/{product_id}"
    return ProductRecord(
        product_id=product_id,
        title=title,
        brand=brand,
        price_minor=price_minor,
        currency=currency,
        stock=stock,
        url=resolved_url,
    )


def make_reject(
    *,
    product_id: str | None = "P0099",
    reason: RejectReason = RejectReason.MISSING_PRICE,
    detail: str = "missing price element",
    raw: str = '{"product_id":"P0099"}',
) -> RejectRecord:
    """Build a synthetic RejectRecord."""
    return RejectRecord(
        product_id=product_id,
        reason=reason,
        detail=detail,
        raw=raw,
    )


def make_run(
    session: Session,
    *,
    target_url: str = DEFAULT_TARGET_URL,
    trigger: RunTrigger = RunTrigger.CLI,
    status: RunStatus = RunStatus.RUNNING,
    obs_day: date | None = None,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
    attempts: int = 1,
    items_seen: int = 0,
    items_valid: int = 0,
    observations_inserted: int = 0,
    rejects_count: int = 0,
    changes_count: int = 0,
    alerts_enqueued: int = 0,
    error_code: str | None = None,
    error_message: str | None = None,
    clock: Clock | None = None,
) -> Run:
    """Insert and flush a Run row for testing."""
    if started_at is None:
        started_at = clock.now() if clock is not None else datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    run = Run(
        target_url=target_url,
        trigger=trigger.value,
        status=status.value,
        obs_day=obs_day,
        started_at=started_at,
        finished_at=finished_at,
        attempts=attempts,
        items_seen=items_seen,
        items_valid=items_valid,
        observations_inserted=observations_inserted,
        rejects_count=rejects_count,
        changes_count=changes_count,
        alerts_enqueued=alerts_enqueued,
        error_code=error_code,
        error_message=error_message,
    )
    session.add(run)
    session.flush()
    return run


def make_alert(
    session: Session,
    change: Change,
    *,
    status: AlertStatus = AlertStatus.PENDING,
    attempts: int = 0,
    next_attempt_at: datetime | None = None,
    last_error: str | None = None,
    message_id: str | None = None,
    sent_at: datetime | None = None,
    clock: Clock | None = None,
) -> Alert:
    """Insert and flush an Alert row tied to change."""
    now = clock.now() if clock is not None else datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    alert = Alert(
        change_id=change.id,
        status=status.value,
        attempts=attempts,
        next_attempt_at=next_attempt_at if next_attempt_at is not None else now,
        last_error=last_error,
        message_id=message_id,
        sent_at=sent_at,
        created_at=now,
        updated_at=now,
    )
    session.add(alert)
    session.flush()
    return alert


def seed_day(
    session: Session,
    obs_day: date,
    records: Sequence[ProductRecord],
    *,
    rejects: Sequence[RejectRecord] = (),
    complete: bool = True,
    trigger: RunTrigger = RunTrigger.CLI,
    target_url: str = DEFAULT_TARGET_URL,
    clock: Clock | None = None,
) -> tuple[Run, IngestStats, list[Change]]:
    """Create a run, store records/rejects, detect changes, and finalise run counts."""
    effective_clock = (
        clock
        if clock is not None
        else FixedClock(
            start=datetime(obs_day.year, obs_day.month, obs_day.day, 0, 0, 0, tzinfo=UTC),
            step=timedelta(seconds=1),
        )
    )
    run = make_run(
        session,
        target_url=target_url,
        trigger=trigger,
        status=RunStatus.RUNNING,
        obs_day=obs_day,
        clock=effective_clock,
    )
    stats = store_records(session, run, obs_day, records, rejects, effective_clock)
    valid_count = len(stats.seen_product_ids)
    if valid_count == 0:
        final_status = RunStatus.FAILED
    elif complete and stats.rejects_count == 0:
        final_status = RunStatus.SUCCESS
    else:
        final_status = RunStatus.PARTIAL

    changes = detect_changes(
        session,
        run,
        stats.inserted_ids,
        complete=(final_status is RunStatus.SUCCESS),
        clock=effective_clock,
    )
    run.items_seen = len(records) + len(rejects)
    run.items_valid = valid_count
    run.observations_inserted = len(stats.inserted_ids)
    run.rejects_count = stats.rejects_count
    run.changes_count = len(changes)
    run.status = final_status.value
    run.finished_at = effective_clock.now()
    session.flush()
    return run, stats, changes
