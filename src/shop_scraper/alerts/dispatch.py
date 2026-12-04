"""Alert delivery: due-alert dispatch, retries with backoff, dead letters, and requeue.

All functions flush only; the caller owns the transaction and commits.
"""

from __future__ import annotations

import logging
import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from shop_scraper.alerts.client import SendResult
from shop_scraper.alerts.rules import format_message
from shop_scraper.backoff import backoff_delay
from shop_scraper.clock import Clock, SystemClock
from shop_scraper.config import Settings
from shop_scraper.db.models import Alert, Change
from shop_scraper.schemas import AlertStatus

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)

MAX_HONOURED_RETRY_AFTER_SECONDS: Final[int] = 60
_MAX_ROUNDS: Final[int] = 10_000
_MAX_ERROR_CODE_LENGTH: Final[int] = 64


class AlertSender(Protocol):
    """Anything that can deliver one message (``ChatClient`` or a test double)."""

    def send(self, text: str) -> SendResult: ...


@dataclass(frozen=True, slots=True)
class DispatchStats:
    """Counters for dispatch rounds; ``pending`` and ``next_due_at`` describe the end state."""

    attempted: int = 0
    sent: int = 0
    retried: int = 0
    dead: int = 0
    pending: int = 0
    next_due_at: datetime | None = None

    def combine(self, later: DispatchStats) -> DispatchStats:
        """Add counters of ``later`` and keep its end state."""
        return DispatchStats(
            attempted=self.attempted + later.attempted,
            sent=self.sent + later.sent,
            retried=self.retried + later.retried,
            dead=self.dead + later.dead,
            pending=later.pending,
            next_due_at=later.next_due_at,
        )


def _safe_error_code(result: SendResult) -> str:
    code = result.error or "unknown_error"
    if not code.isascii() or not code.replace("_", "").isalnum():
        return "unknown_error"
    return code[:_MAX_ERROR_CODE_LENGTH]


def _send(client: AlertSender, text: str) -> SendResult:
    try:
        return client.send(text)
    except Exception:
        # Never stringify the exception: client errors may carry request URLs.
        return SendResult(ok=False, retryable=True, error="client_error")


def _retry_delay(
    result: SendResult, attempts: int, settings: Settings, rng: random.Random
) -> float:
    delay = backoff_delay(
        attempts,
        settings.alert_backoff_base_seconds,
        settings.alert_backoff_cap_seconds,
        rng,
    )
    if result.retry_after is not None:
        delay = max(delay, float(min(result.retry_after, MAX_HONOURED_RETRY_AFTER_SECONDS)))
    return delay


def _pending_state(session: Session) -> tuple[int, datetime | None]:
    rows = session.scalars(
        select(Alert.next_attempt_at).where(Alert.status == AlertStatus.PENDING.value)
    ).all()
    return len(rows), (min(rows) if rows else None)


def dispatch_due(
    session: Session,
    client: AlertSender,
    settings: Settings,
    clock: Clock,
    rng: random.Random,
) -> DispatchStats:
    """Send every ``pending`` alert with ``next_attempt_at <= now`` once, in id order."""
    now = clock.now()
    due = session.scalars(
        select(Alert)
        .where(Alert.status == AlertStatus.PENDING.value, Alert.next_attempt_at <= now)
        .options(joinedload(Alert.change).joinedload(Change.product))
        .order_by(Alert.id.asc())
    ).all()

    attempted = sent = retried = dead = 0
    for alert in due:
        change = alert.change
        text = format_message(change, change.product, settings.target_url)
        result = _send(client, text)
        attempted += 1
        alert.attempts += 1
        alert.updated_at = now
        if result.ok:
            alert.status = AlertStatus.SENT.value
            alert.message_id = result.message_id
            alert.sent_at = now
            alert.last_error = None
            sent += 1
            _LOGGER.info("alert sent alert_id=%d attempts=%d", alert.id, alert.attempts)
            continue
        code = _safe_error_code(result)
        alert.last_error = code
        if result.retryable and alert.attempts < settings.alert_max_attempts:
            delay = _retry_delay(result, alert.attempts, settings, rng)
            alert.next_attempt_at = now + timedelta(seconds=delay)
            retried += 1
            _LOGGER.info(
                "alert retry scheduled alert_id=%d attempts=%d error=%s delay_s=%.1f",
                alert.id,
                alert.attempts,
                code,
                delay,
            )
        else:
            alert.status = AlertStatus.DEAD.value
            dead += 1
            _LOGGER.warning(
                "alert dead alert_id=%d attempts=%d error=%s", alert.id, alert.attempts, code
            )
    session.flush()

    pending, next_due_at = _pending_state(session)
    return DispatchStats(
        attempted=attempted,
        sent=sent,
        retried=retried,
        dead=dead,
        pending=pending,
        next_due_at=next_due_at,
    )


def dispatch_until_settled(
    session: Session,
    client: AlertSender,
    settings: Settings,
    clock: Clock,
    rng: random.Random,
    *,
    sleep: Callable[[float], None],
    max_wait: float | None = None,
) -> DispatchStats:
    """Dispatch repeatedly until nothing is pending or the wait budget is spent.

    The budget (default ``alert_max_wait_seconds``) bounds both the injected sleeps and the
    elapsed clock time. A wait that would exceed it is not started; leftovers stay ``pending``.
    """
    budget = settings.alert_max_wait_seconds if max_wait is None else max(0.0, float(max_wait))
    started = clock.now()
    slept = 0.0
    total = DispatchStats()
    for _ in range(_MAX_ROUNDS):
        total = total.combine(dispatch_due(session, client, settings, clock, rng))
        if total.pending == 0 or total.next_due_at is None:
            break
        now = clock.now()
        wait = max(0.0, (total.next_due_at - now).total_seconds())
        spent = max(slept, (now - started).total_seconds())
        if spent + wait > budget:
            break
        if wait > 0:
            sleep(wait)
            slept += wait
    return total


def requeue_dead(session: Session, clock: Clock | None = None) -> int:
    """Reset every ``dead`` alert to ``pending`` with zero attempts, due now."""
    now = (clock if clock is not None else SystemClock()).now()
    dead = session.scalars(
        select(Alert).where(Alert.status == AlertStatus.DEAD.value).order_by(Alert.id.asc())
    ).all()
    for alert in dead:
        alert.status = AlertStatus.PENDING.value
        alert.attempts = 0
        alert.last_error = None
        alert.next_attempt_at = now
        alert.updated_at = now
    session.flush()
    return len(dead)
