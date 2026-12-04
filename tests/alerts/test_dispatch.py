"""Alert delivery: retries with backoff, dead letters, requeue, bounded wait (SPEC 10.3, AC19)."""

from __future__ import annotations

import random
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session
from tests.alerts.conftest import (
    ALLOWED_HOSTS,
    CHAT_BASE_URL,
    CHAT_ID,
    CHAT_TOKEN,
    make_alert_settings,
)
from tests.storage.builders import make_record, seed_day

from mock_chat.app import create_app
from shop_scraper.alerts.client import ChatClient, SendResult
from shop_scraper.alerts.dispatch import (
    DispatchStats,
    dispatch_due,
    dispatch_until_settled,
    requeue_dead,
)
from shop_scraper.alerts.rules import enqueue_alerts
from shop_scraper.clock import FixedClock
from shop_scraper.config import Settings
from shop_scraper.db.models import Alert
from shop_scraper.schemas import AlertStatus, StockState

T0 = datetime(2026, 1, 2, 6, 0, 0, tzinfo=UTC)


@pytest.fixture
def chat_app() -> FastAPI:
    return create_app(CHAT_TOKEN)


@pytest.fixture
def chat_http(chat_app: FastAPI) -> Iterator[TestClient]:
    with TestClient(chat_app, base_url=CHAT_BASE_URL) as client:
        yield client


@pytest.fixture
def chat(chat_http: TestClient) -> ChatClient:
    return ChatClient(
        chat_http, CHAT_BASE_URL, CHAT_TOKEN, CHAT_ID, 5.0, allowed_hosts=ALLOWED_HOSTS
    )


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock(start=T0)


@pytest.fixture
def rng() -> random.Random:
    return random.Random(7)


def _seed_alerts(
    session: Session, settings: Settings, clock: FixedClock, products: int = 1
) -> list[Alert]:
    """Day 1 out of stock -> day 2 back in stock: one alert per product (default rules)."""
    ids = [f"P{n:04d}" for n in range(1, products + 1)]
    seed_day(
        session,
        date(2026, 1, 1),
        [make_record(pid, title=f"Beanie {pid}", stock=StockState.OUT_OF_STOCK) for pid in ids],
    )
    _, _, changes = seed_day(
        session,
        date(2026, 1, 2),
        [make_record(pid, title=f"Beanie {pid}", stock=StockState.IN_STOCK) for pid in ids],
    )
    assert enqueue_alerts(session, changes, settings, clock) == products
    return list(session.scalars(select(Alert).order_by(Alert.id)).all())


def test_sends_due_alerts_in_id_order_once_even_when_dispatch_repeats(
    tmp_path: Path,
    session: Session,
    chat_app: FastAPI,
    chat: ChatClient,
    clock: FixedClock,
    rng: random.Random,
) -> None:
    settings = make_alert_settings(tmp_path)
    alerts = _seed_alerts(session, settings, clock, products=3)

    stats = dispatch_due(session, chat, settings, clock, rng)
    assert stats == DispatchStats(attempted=3, sent=3, retried=0, dead=0, pending=0)
    assert [m["text"].split(" (")[0] for m in chat_app.state.messages] == [
        "Back in stock: Beanie P0001",
        "Back in stock: Beanie P0002",
        "Back in stock: Beanie P0003",
    ]
    for alert, expected_id in zip(alerts, ["1", "2", "3"], strict=True):
        assert alert.status == AlertStatus.SENT.value
        assert alert.message_id == expected_id
        assert alert.sent_at == T0
        assert alert.attempts == 1
        assert alert.last_error is None

    clock.advance(3600)
    again = dispatch_due(session, chat, settings, clock, rng)
    assert again == DispatchStats(attempted=0, sent=0, retried=0, dead=0, pending=0)
    assert len(chat_app.state.messages) == 3


def test_alerts_not_yet_due_are_left_pending(
    tmp_path: Path,
    session: Session,
    chat_app: FastAPI,
    chat: ChatClient,
    clock: FixedClock,
    rng: random.Random,
) -> None:
    settings = make_alert_settings(tmp_path)
    (alert,) = _seed_alerts(session, settings, clock)
    alert.next_attempt_at = T0 + timedelta(seconds=10)
    session.flush()

    stats = dispatch_due(session, chat, settings, clock, rng)
    assert stats == DispatchStats(
        attempted=0, sent=0, retried=0, dead=0, pending=1, next_due_at=T0 + timedelta(seconds=10)
    )
    assert chat_app.state.messages == []


def test_transient_failure_is_retried_with_backoff_then_sent(
    tmp_path: Path,
    session: Session,
    chat_app: FastAPI,
    chat: ChatClient,
    clock: FixedClock,
) -> None:
    settings = make_alert_settings(tmp_path)
    (alert,) = _seed_alerts(session, settings, clock)
    chat_app.state.fail_plan.extend([503, 500])

    rng = random.Random(7)
    expected_first = random.Random(7).uniform(0.0, 1.0)
    stats = dispatch_due(session, chat, settings, clock, rng)
    assert (stats.retried, stats.pending, stats.sent) == (1, 1, 0)
    assert alert.status == AlertStatus.PENDING.value
    assert alert.attempts == 1
    assert alert.last_error == "http_503"
    assert alert.next_attempt_at == T0 + timedelta(seconds=expected_first)

    clock.set(alert.next_attempt_at)
    dispatch_due(session, chat, settings, clock, rng)
    assert (alert.attempts, alert.last_error) == (2, "http_500")
    # Attempt 2 backoff window is [0, base * 2] = [0, 2] seconds.
    assert clock.now() <= alert.next_attempt_at <= clock.now() + timedelta(seconds=2)

    clock.set(alert.next_attempt_at)
    stats = dispatch_due(session, chat, settings, clock, rng)
    assert stats.sent == 1
    assert alert.status == AlertStatus.SENT.value
    assert alert.attempts == 3
    assert alert.last_error is None
    assert len(chat_app.state.messages) == 1


@pytest.mark.parametrize(("retry_after", "expected_wait"), [(7, 7), (60, 60), (500, 60)])
def test_429_retry_after_is_honoured_up_to_sixty_seconds(
    tmp_path: Path,
    session: Session,
    chat_app: FastAPI,
    chat: ChatClient,
    clock: FixedClock,
    rng: random.Random,
    retry_after: int,
    expected_wait: int,
) -> None:
    settings = make_alert_settings(tmp_path)
    (alert,) = _seed_alerts(session, settings, clock)
    chat_app.state.retry_after = retry_after
    chat_app.state.fail_plan.append(429)

    dispatch_due(session, chat, settings, clock, rng)
    assert alert.last_error == "http_429"
    assert alert.next_attempt_at == T0 + timedelta(seconds=expected_wait)


def test_max_attempts_transient_failures_end_dead(
    tmp_path: Path,
    session: Session,
    chat_app: FastAPI,
    chat: ChatClient,
    clock: FixedClock,
    rng: random.Random,
) -> None:
    settings = make_alert_settings(tmp_path, alert_max_attempts=3)
    (alert,) = _seed_alerts(session, settings, clock)
    chat_app.state.fail_plan.extend([503, 503, 503, 503])

    for expected_attempts in (1, 2):
        dispatch_due(session, chat, settings, clock, rng)
        assert (alert.status, alert.attempts) == (AlertStatus.PENDING.value, expected_attempts)
        clock.set(alert.next_attempt_at)

    stats = dispatch_due(session, chat, settings, clock, rng)
    assert stats == DispatchStats(attempted=1, sent=0, retried=0, dead=1, pending=0)
    assert (alert.status, alert.attempts, alert.last_error) == (
        AlertStatus.DEAD.value,
        3,
        "http_503",
    )
    clock.advance(3600)
    assert dispatch_due(session, chat, settings, clock, rng).attempted == 0
    assert chat_app.state.messages == []


def test_permanent_failure_ends_dead_immediately(
    tmp_path: Path,
    session: Session,
    chat_app: FastAPI,
    chat_http: TestClient,
    clock: FixedClock,
    rng: random.Random,
) -> None:
    settings = make_alert_settings(tmp_path)
    (alert,) = _seed_alerts(session, settings, clock)
    wrong = ChatClient(
        chat_http, CHAT_BASE_URL, "999:wrong-token", CHAT_ID, 5.0, allowed_hosts=ALLOWED_HOSTS
    )

    stats = dispatch_due(session, wrong, settings, clock, rng)
    assert stats == DispatchStats(attempted=1, sent=0, retried=0, dead=1, pending=0)
    assert (alert.status, alert.attempts, alert.last_error) == (
        AlertStatus.DEAD.value,
        1,
        "http_401",
    )
    assert chat_app.state.messages == []


class _RaisingClient:
    def send(self, text: str) -> SendResult:
        raise RuntimeError(f"boom with secret {CHAT_TOKEN} for {text}")


def test_unexpected_client_exception_is_retryable_without_exception_text(
    tmp_path: Path, session: Session, clock: FixedClock, rng: random.Random
) -> None:
    settings = make_alert_settings(tmp_path)
    (alert,) = _seed_alerts(session, settings, clock)
    stats = dispatch_due(session, _RaisingClient(), settings, clock, rng)
    assert stats.retried == 1
    assert alert.last_error == "client_error"


def test_requeue_dead_makes_dead_letters_deliverable_again(
    tmp_path: Path,
    session: Session,
    chat_app: FastAPI,
    chat_http: TestClient,
    chat: ChatClient,
    clock: FixedClock,
    rng: random.Random,
) -> None:
    settings = make_alert_settings(tmp_path)
    alerts = _seed_alerts(session, settings, clock, products=2)
    wrong = ChatClient(
        chat_http, CHAT_BASE_URL, "999:wrong-token", CHAT_ID, 5.0, allowed_hosts=ALLOWED_HOSTS
    )
    dispatch_due(session, wrong, settings, clock, rng)
    assert {a.status for a in alerts} == {AlertStatus.DEAD.value}

    clock.advance(120)
    assert requeue_dead(session, clock) == 2
    for alert in alerts:
        assert alert.status == AlertStatus.PENDING.value
        assert alert.attempts == 0
        assert alert.last_error is None
        assert alert.next_attempt_at == T0 + timedelta(seconds=120)
    assert requeue_dead(session, clock) == 0

    stats = dispatch_due(session, chat, settings, clock, rng)
    assert stats.sent == 2
    assert len(chat_app.state.messages) == 2


def test_dispatch_flushes_but_never_commits(
    tmp_path: Path,
    session: Session,
    chat: ChatClient,
    clock: FixedClock,
    rng: random.Random,
) -> None:
    settings = make_alert_settings(tmp_path)
    _seed_alerts(session, settings, clock)
    session.commit()

    dispatch_due(session, chat, settings, clock, rng)
    session.rollback()
    (alert,) = session.scalars(select(Alert)).all()
    assert alert.status == AlertStatus.PENDING.value

    dispatch_due(session, chat, settings, clock, rng)
    requeue_dead(session, clock)
    session.rollback()
    (alert,) = session.scalars(select(Alert)).all()
    assert alert.status == AlertStatus.PENDING.value


class _AdvancingSleep:
    def __init__(self, clock: FixedClock) -> None:
        self.clock = clock
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        self.clock.advance(seconds)


def test_dispatch_until_settled_retries_until_sent(
    tmp_path: Path,
    session: Session,
    chat_app: FastAPI,
    chat: ChatClient,
    clock: FixedClock,
    rng: random.Random,
) -> None:
    settings = make_alert_settings(tmp_path)
    (alert,) = _seed_alerts(session, settings, clock)
    chat_app.state.fail_plan.extend([503, 429, 500])
    chat_app.state.retry_after = 2
    sleep = _AdvancingSleep(clock)

    stats = dispatch_until_settled(session, chat, settings, clock, rng, sleep=sleep, max_wait=30)
    assert stats == DispatchStats(attempted=4, sent=1, retried=3, dead=0, pending=0)
    assert alert.status == AlertStatus.SENT.value
    assert len(sleep.calls) == 3
    assert all(s >= 0 for s in sleep.calls)
    assert sleep.calls[1] == pytest.approx(2.0)
    assert sum(sleep.calls) <= 30


def test_dispatch_until_settled_stops_at_budget_and_leaves_pending(
    tmp_path: Path,
    session: Session,
    chat_app: FastAPI,
    chat: ChatClient,
    clock: FixedClock,
    rng: random.Random,
) -> None:
    settings = make_alert_settings(tmp_path, alert_max_wait_seconds=30)
    (alert,) = _seed_alerts(session, settings, clock)
    chat_app.state.retry_after = 45
    chat_app.state.fail_plan.append(429)
    sleep = _AdvancingSleep(clock)

    stats = dispatch_until_settled(session, chat, settings, clock, rng, sleep=sleep)
    assert stats == DispatchStats(
        attempted=1,
        sent=0,
        retried=1,
        dead=0,
        pending=1,
        next_due_at=T0 + timedelta(seconds=45),
    )
    assert sleep.calls == []
    assert alert.status == AlertStatus.PENDING.value


def test_dispatch_until_settled_terminates_with_sleep_that_does_not_advance_clock(
    tmp_path: Path,
    session: Session,
    chat_app: FastAPI,
    chat: ChatClient,
    clock: FixedClock,
    rng: random.Random,
) -> None:
    settings = make_alert_settings(tmp_path)
    _seed_alerts(session, settings, clock)
    chat_app.state.retry_after = 5
    chat_app.state.fail_plan.append(429)
    calls: list[float] = []

    stats = dispatch_until_settled(
        session, chat, settings, clock, rng, sleep=calls.append, max_wait=12
    )
    assert stats.pending == 1
    assert sum(calls) <= 12
    assert calls == [5.0, 5.0]


def test_dispatch_until_settled_zero_budget_dispatches_once_without_sleeping(
    tmp_path: Path,
    session: Session,
    chat_app: FastAPI,
    chat: ChatClient,
    clock: FixedClock,
    rng: random.Random,
) -> None:
    settings = make_alert_settings(tmp_path)
    _seed_alerts(session, settings, clock)
    chat_app.state.fail_plan.append(503)
    calls: list[float] = []

    stats = dispatch_until_settled(
        session, chat, settings, clock, rng, sleep=calls.append, max_wait=0
    )
    assert (stats.attempted, stats.pending) == (1, 1)
    assert calls == []
