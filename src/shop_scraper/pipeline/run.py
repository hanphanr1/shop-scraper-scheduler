"""Single-run pipeline orchestration, committed alert dispatch, and background run trigger."""

from __future__ import annotations

import logging
import random
import re
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Final

from sqlalchemy import select
from sqlalchemy.engine.url import make_url
from sqlalchemy.orm import Session, sessionmaker

from shop_scraper.alerts.client import SendResult
from shop_scraper.alerts.dispatch import (
    AlertSender,
    DispatchStats,
    dispatch_until_settled,
)
from shop_scraper.alerts.rules import enqueue_alerts
from shop_scraper.clock import Clock, SystemClock
from shop_scraper.config import Settings
from shop_scraper.db.models import Run
from shop_scraper.export.csv_export import ExportStats, export_all
from shop_scraper.logging_setup import redact
from shop_scraper.netguard import require_allowed_host
from shop_scraper.pipeline.lock import RunLock, RunLockBusy
from shop_scraper.schemas import RunStatus, RunTrigger, TriggerOutcome
from shop_scraper.scraper._url import sanitize_error_message
from shop_scraper.scraper.robots import RobotsGate
from shop_scraper.scraper.scrape import ScrapeResult, scrape_catalogue
from shop_scraper.scraper.source import PageSource
from shop_scraper.storage.detect import detect_changes
from shop_scraper.storage.ingest import store_records

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)
_ANY_SCHEME_URL_RE: Final[re.Pattern[str]] = re.compile(
    r"[A-Za-z][A-Za-z0-9+.-]*://\S+",
)


def extract_extra_secrets(settings: Settings) -> tuple[str, ...]:
    """Collect configured secrets (bot token, DB credentials) for log and error redaction."""
    secrets: list[str] = []
    if settings.chat_bot_token is not None:
        raw_token = settings.chat_bot_token.get_secret_value().strip()
        if raw_token:
            secrets.append(raw_token)
    try:
        parsed_dsn = make_url(settings.database_url)
    except Exception:
        parsed_dsn = None
    if parsed_dsn is not None and parsed_dsn.password:
        secrets.append(str(parsed_dsn.password))
    return tuple(dict.fromkeys(secrets))


def sanitize_pipeline_error(
    message: str,
    settings: Settings | None = None,
    *,
    max_length: int = 500,
) -> str:
    """Redact secrets, tokens, credentials, and URLs/DSNs from error text."""
    extra = extract_extra_secrets(settings) if settings is not None else ()
    cleaned = redact(message, extra)
    cleaned = sanitize_error_message(cleaned, max_length=max_length * 2)
    cleaned = _ANY_SCHEME_URL_RE.sub("[URL]", cleaned)
    if len(cleaned) > max_length:
        return cleaned[:max_length]
    return cleaned


@dataclass(frozen=True, slots=True)
class PipelineDeps:
    """Injected runtime dependencies for one or more pipeline runs."""

    settings: Settings = field(repr=False)
    session_factory: sessionmaker[Session] = field(repr=False)
    source_factory: Callable[[], AbstractContextManager[PageSource]] = field(repr=False)
    robots: RobotsGate = field(repr=False)
    chat_client: AlertSender | None = field(default=None, repr=False)
    clock: Clock = field(default_factory=SystemClock, repr=False)
    sleep: Callable[[float], None] = field(default=time.sleep, repr=False)
    rng: random.Random = field(default_factory=random.Random, repr=False)

    def __repr__(self) -> str:
        return f"PipelineDeps(alerts_enabled={self.settings.alerts_enabled})"


@dataclass(frozen=True, slots=True)
class RunSummary:
    """Structured outcome returned by ``run_once``."""

    run_id: int
    trigger: RunTrigger
    status: RunStatus
    obs_day: date | None
    attempts: int
    in_page_retries: int
    items_seen: int
    items_valid: int
    observations_inserted: int
    rejects_count: int
    changes_count: int
    alerts_enqueued: int
    alerts_sent: int
    alerts_retried: int
    alerts_dead: int
    alerts_pending: int
    observations_exported: int
    changes_exported: int
    latest_exported: int
    error_code: str | None = None
    error_message: str | None = None


class _CommittingAlertSender:
    """Wrap an AlertSender so prior alert state changes commit before the next send."""

    def __init__(self, inner: AlertSender, session: Session) -> None:
        self._inner = inner
        self._session = session
        self.commit_error: BaseException | None = None

    def send(self, text: str) -> SendResult:
        if self._session.dirty or self._session.new or self._session.deleted:
            try:
                self._session.commit()
            except BaseException as exc:
                self.commit_error = exc
                raise
        return self._inner.send(text)


def dispatch_alerts_committed(
    session: Session,
    client: AlertSender,
    settings: Settings,
    clock: Clock,
    rng: random.Random,
    *,
    sleep: Callable[[float], None],
    max_wait: float | None = None,
) -> DispatchStats:
    """Dispatch due alerts while committing each alert state change and before every sleep.

    The underlying alert dispatcher flushes only. Wrapping sends and sleeps ensures:
    - Any pending ingest/enqueue transaction is committed before alert dispatch begins.
    - Each alert's updated state (``sent``, retry schedule, or ``dead``) is committed
      before the next alert is sent and before any retry backoff sleep.
    - Remaining at-least-once semantics (SPEC §15): a process crash in the narrow window
      after a single HTTP ``sendMessage`` succeeds and before its commit may resend that
      one message on a later run.
    """
    sender = _CommittingAlertSender(client, session)

    def _sleep_after_commit(seconds: float) -> None:
        session.commit()
        sleep(seconds)

    stats = dispatch_until_settled(
        session,
        sender,
        settings,
        clock,
        rng,
        sleep=_sleep_after_commit,
        max_wait=max_wait,
    )
    if sender.commit_error is not None:
        raise sender.commit_error
    session.commit()
    return stats


def _close_stale_running_rows(session: Session, now: datetime) -> int:
    stale_runs = session.scalars(
        select(Run).where(Run.status == RunStatus.RUNNING.value).order_by(Run.id.asc())
    ).all()
    for stale in stale_runs:
        stale.status = RunStatus.FAILED.value
        stale.error_code = "interrupted"
        stale.error_message = "previous run interrupted before completion"
        stale.finished_at = now
    return len(stale_runs)


def _classify_scrape_outcome(result: ScrapeResult) -> tuple[RunStatus, str | None, str | None]:
    if result.error_code is not None and not result.records:
        return (RunStatus.FAILED, result.error_code, result.error_message)
    if result.complete and not result.rejects and result.error_code is None:
        return (RunStatus.SUCCESS, None, None)
    if result.records:
        return (RunStatus.PARTIAL, result.error_code, result.error_message)
    return (
        RunStatus.FAILED,
        result.error_code or "no_valid_records",
        result.error_message or "no valid product records extracted",
    )


def _run_once_locked(deps: PipelineDeps, trigger: RunTrigger) -> RunSummary:
    """Execute one full pipeline run while the caller already holds the run lock."""
    safe_target_url = require_allowed_host(
        deps.settings.target_url,
        deps.settings.allowed_target_hosts,
    )
    started_at = deps.clock.now()

    # Steps 2 & 3: close stale running rows and insert the new running row.
    with deps.session_factory() as session:
        interrupted = _close_stale_running_rows(session, started_at)
        if interrupted:
            _LOGGER.warning("closed stale running rows count=%d", interrupted)
        run = Run(
            target_url=safe_target_url,
            trigger=trigger.value,
            status=RunStatus.RUNNING.value,
            started_at=started_at,
        )
        session.add(run)
        session.commit()
        run_id = run.id

    # Steps 4-7: wrapped so any unexpected error finalizes the run row as failed.
    try:
        # Step 4: robots gate -> scrape -> parse -> validate (Playwright launches lazily).
        with deps.source_factory() as source:
            scrape_result = scrape_catalogue(
                source,
                deps.settings,
                robots=deps.robots,
                sleep=deps.sleep,
                rng=deps.rng,
            )

        preliminary_status, err_code, err_msg = _classify_scrape_outcome(scrape_result)
        if err_msg is not None:
            err_msg = sanitize_pipeline_error(err_msg, deps.settings)

        items_seen = len(scrape_result.records) + len(scrape_result.rejects)
        items_valid = 0
        observations_inserted = 0
        rejects_count = len(scrape_result.rejects)
        changes_count = 0
        alerts_enqueued = 0
        effective_obs_day: date | None = scrape_result.obs_day

        # Step 5: single transaction for ingest, change detection, and alert enqueueing.
        with deps.session_factory() as session:
            try:
                db_run = session.get(Run, run_id)
                if db_run is None:  # pragma: no cover - defensive
                    raise RuntimeError("run row disappeared during pipeline execution")

                should_ingest = bool(
                    scrape_result.records
                    or scrape_result.rejects
                    or preliminary_status == RunStatus.SUCCESS
                )
                if should_ingest:
                    if effective_obs_day is None:
                        effective_obs_day = started_at.date()
                    ingest_stats = store_records(
                        session,
                        db_run,
                        effective_obs_day,
                        scrape_result.records,
                        scrape_result.rejects,
                        deps.clock,
                    )
                    items_valid = len(ingest_stats.seen_product_ids)
                    observations_inserted = len(ingest_stats.inserted_ids)
                    rejects_count = ingest_stats.rejects_count

                    if rejects_count > 0:
                        if items_valid > 0:
                            preliminary_status = RunStatus.PARTIAL
                        else:
                            preliminary_status = RunStatus.FAILED
                            err_code = err_code or "no_valid_records"
                            err_msg = err_msg or "no valid product records extracted"

                    changes = detect_changes(
                        session,
                        db_run,
                        ingest_stats.inserted_ids,
                        complete=(preliminary_status == RunStatus.SUCCESS),
                        clock=deps.clock,
                    )
                    changes_count = len(changes)
                    alerts_enqueued = enqueue_alerts(session, changes, deps.settings, deps.clock)

                db_run.obs_day = effective_obs_day
                db_run.attempts = scrape_result.attempts
                db_run.items_seen = items_seen
                db_run.items_valid = items_valid
                db_run.observations_inserted = observations_inserted
                db_run.rejects_count = rejects_count
                db_run.changes_count = changes_count
                db_run.alerts_enqueued = alerts_enqueued
                # Commit stored data and enqueued alerts BEFORE export and alert dispatch sleeps.
                session.commit()
            except Exception:
                session.rollback()
                raise

        final_status = preliminary_status
        final_error_code = err_code
        final_error_message = err_msg
        export_stats = ExportStats(observations_appended=0, changes_appended=0, latest_rows=0)
        dispatch_stats = DispatchStats()

        # Step 6: export CSVs and dispatch due alerts without mutating Step 5 data on failure.
        if preliminary_status != RunStatus.FAILED:
            with deps.session_factory() as session:
                try:
                    export_stats = export_all(session, deps.settings.export_dir)
                except Exception as exc:
                    _LOGGER.exception("pipeline export failed run_id=%d", run_id)
                    final_error_code = "export_failed"
                    final_error_message = sanitize_pipeline_error(
                        str(exc) or type(exc).__name__,
                        deps.settings,
                    )

            if deps.settings.alerts_enabled and deps.chat_client is not None:
                with deps.session_factory() as session:
                    try:
                        dispatch_stats = dispatch_alerts_committed(
                            session,
                            deps.chat_client,
                            deps.settings,
                            deps.clock,
                            deps.rng,
                            sleep=deps.sleep,
                        )
                    except Exception:
                        session.rollback()
                        _LOGGER.exception("pipeline alert dispatch failed run_id=%d", run_id)

        # Step 7: finalise run status and timestamp.
        finished_at = deps.clock.now()
        with deps.session_factory() as session:
            try:
                db_run = session.get(Run, run_id)
                if db_run is not None:
                    db_run.status = final_status.value
                    db_run.error_code = final_error_code
                    db_run.error_message = final_error_message
                    db_run.finished_at = finished_at
                    session.commit()
            except Exception:
                session.rollback()
                raise
    except Exception as exc:
        _LOGGER.exception("pipeline run failed unexpectedly run_id=%d", run_id)
        safe_msg = sanitize_pipeline_error(
            f"{type(exc).__name__}: {exc}",
            deps.settings,
        )
        finished_at = deps.clock.now()
        try:
            with deps.session_factory() as recovery:
                db_run = recovery.get(Run, run_id)
                if db_run is not None:
                    db_run.status = RunStatus.FAILED.value
                    db_run.error_code = "unexpected_error"
                    db_run.error_message = safe_msg
                    db_run.finished_at = finished_at
                    recovery.commit()
        except Exception:  # pragma: no cover - defensive
            _LOGGER.exception("failed to persist unexpected_error state for run_id=%d", run_id)
        return RunSummary(
            run_id=run_id,
            trigger=trigger,
            status=RunStatus.FAILED,
            obs_day=None,
            attempts=0,
            in_page_retries=0,
            items_seen=0,
            items_valid=0,
            observations_inserted=0,
            rejects_count=0,
            changes_count=0,
            alerts_enqueued=0,
            alerts_sent=0,
            alerts_retried=0,
            alerts_dead=0,
            alerts_pending=0,
            observations_exported=0,
            changes_exported=0,
            latest_exported=0,
            error_code="unexpected_error",
            error_message=safe_msg,
        )

    _LOGGER.info(
        "run finished run_id=%d trigger=%s status=%s attempts=%d valid=%d "
        "inserted=%d rejects=%d changes=%d alerts_enqueued=%d alerts_sent=%d",
        run_id,
        trigger.value,
        final_status.value,
        scrape_result.attempts,
        items_valid,
        observations_inserted,
        rejects_count,
        changes_count,
        alerts_enqueued,
        dispatch_stats.sent,
    )

    return RunSummary(
        run_id=run_id,
        trigger=trigger,
        status=final_status,
        obs_day=effective_obs_day,
        attempts=scrape_result.attempts,
        in_page_retries=scrape_result.in_page_retries,
        items_seen=items_seen,
        items_valid=items_valid,
        observations_inserted=observations_inserted,
        rejects_count=rejects_count,
        changes_count=changes_count,
        alerts_enqueued=alerts_enqueued,
        alerts_sent=dispatch_stats.sent,
        alerts_retried=dispatch_stats.retried,
        alerts_dead=dispatch_stats.dead,
        alerts_pending=dispatch_stats.pending,
        observations_exported=export_stats.observations_appended,
        changes_exported=export_stats.changes_appended,
        latest_exported=export_stats.latest_rows,
        error_code=final_error_code,
        error_message=final_error_message,
    )


def run_once(deps: PipelineDeps, trigger: RunTrigger) -> RunSummary:
    """Acquire the run lock and execute one pipeline run end to end."""
    lock = RunLock(deps.settings.data_dir / "run.lock")
    with lock:
        return _run_once_locked(deps, trigger)


class RunTriggerHandle:
    """Callable dashboard run trigger that tracks its active background thread."""

    def __init__(
        self,
        deps: PipelineDeps,
        *,
        on_complete: Callable[[RunSummary], None] | None = None,
    ) -> None:
        self._deps = deps
        self._on_complete = on_complete
        self._guard = threading.Lock()
        self._active_thread: threading.Thread | None = None

    def __call__(self) -> TriggerOutcome:
        lock = RunLock(self._deps.settings.data_dir / "run.lock")
        try:
            lock.acquire()
        except RunLockBusy:
            return TriggerOutcome.BUSY

        def _worker() -> None:
            summary: RunSummary | None = None
            try:
                summary = _run_once_locked(self._deps, RunTrigger.DASHBOARD)
            except Exception:
                _LOGGER.exception("dashboard-triggered run failed unexpectedly")
            finally:
                lock.release()
                with self._guard:
                    if self._active_thread is threading.current_thread():
                        self._active_thread = None
            if summary is not None and self._on_complete is not None:
                self._on_complete(summary)

        thread = threading.Thread(target=_worker, name="dashboard-run-once", daemon=True)
        with self._guard:
            self._active_thread = thread
        try:
            thread.start()
        except Exception:
            with self._guard:
                if self._active_thread is thread:
                    self._active_thread = None
            lock.release()
            raise
        return TriggerOutcome.STARTED

    def wait_idle(self, timeout: float = 5.0) -> None:
        """Wait for any in-flight dashboard-triggered run thread to finish."""
        with self._guard:
            thread = self._active_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)


def make_run_trigger(
    deps: PipelineDeps,
    *,
    on_complete: Callable[[RunSummary], None] | None = None,
) -> RunTriggerHandle:
    """Return a dashboard trigger callback that runs in a background thread under the lock."""
    return RunTriggerHandle(deps, on_complete=on_complete)
