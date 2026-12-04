"""Tests for IntervalScheduler with injected waits and monotonic clocks (S7.5, AC21)."""

from __future__ import annotations

import logging
import threading

import pytest

from shop_scraper.logging_setup import configure_logging
from shop_scraper.pipeline.lock import RunLockBusy
from shop_scraper.pipeline.scheduler import IntervalScheduler


def test_scheduler_rejects_non_positive_or_non_finite_interval() -> None:
    for bad in (0.0, -5.0, float("inf"), float("nan")):
        with pytest.raises(ValueError, match="interval"):
            IntervalScheduler(bad, lambda: None)


def test_scheduler_runs_on_start_and_measures_start_to_start_interval() -> None:
    now = [100.0]
    waits: list[float] = []
    runs = 0
    done = threading.Event()

    def fake_monotonic() -> float:
        return now[0]

    def job() -> None:
        nonlocal runs
        runs += 1
        now[0] += 3.0  # job takes 3s of a 10s interval

    def fake_wait(seconds: float) -> bool:
        waits.append(seconds)
        now[0] += seconds
        if len(waits) >= 3:
            done.set()
            return True
        return False

    scheduler = IntervalScheduler(
        10.0,
        job,
        wait=fake_wait,
        run_on_start=True,
        monotonic=fake_monotonic,
    )
    scheduler.start()
    try:
        assert done.wait(timeout=5.0)
    finally:
        scheduler.stop()

    assert runs == 3
    assert waits == [pytest.approx(7.0), pytest.approx(7.0), pytest.approx(7.0)]


def test_scheduler_can_defer_first_run_when_run_on_start_false() -> None:
    events: list[str] = []
    done = threading.Event()

    def job() -> None:
        events.append("job")

    def fake_wait(seconds: float) -> bool:
        events.append(f"wait:{int(seconds)}")
        if events.count("job") >= 2:
            done.set()
            return True
        return False

    scheduler = IntervalScheduler(
        15.0,
        job,
        wait=fake_wait,
        run_on_start=False,
        monotonic=lambda: 0.0,
    )
    scheduler.start()
    try:
        assert done.wait(timeout=5.0)
    finally:
        scheduler.stop()

    assert events == ["wait:15", "job", "wait:15", "job", "wait:15"]


def test_scheduler_skips_overlapping_ticks_and_logs_skip(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = [0.0]
    waits: list[float] = []
    runs = 0
    done = threading.Event()

    caplog.set_level(logging.INFO, logger="shop_scraper.pipeline.scheduler")

    def fake_monotonic() -> float:
        return now[0]

    def slow_job() -> None:
        nonlocal runs
        runs += 1
        if runs == 1:
            now[0] += 25.0  # overruns two 10s ticks (at t=10 and t=20)
        else:
            now[0] += 1.0

    def fake_wait(seconds: float) -> bool:
        waits.append(seconds)
        now[0] += seconds
        if len(waits) >= 2:
            done.set()
            return True
        return False

    scheduler = IntervalScheduler(
        10.0,
        slow_job,
        wait=fake_wait,
        run_on_start=True,
        monotonic=fake_monotonic,
    )
    scheduler.start()
    try:
        assert done.wait(timeout=5.0)
    finally:
        scheduler.stop()

    assert runs == 2
    assert waits == [pytest.approx(5.0), pytest.approx(9.0)]
    assert "skipped" in caplog.text.lower()


def test_scheduler_survives_raising_job_and_lock_busy_with_redaction(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "synth-sched-token-999"
    configure_logging("INFO", extra_secrets=(secret,))
    caplog.set_level(logging.INFO, logger="shop_scraper.pipeline.scheduler")

    calls = 0
    done = threading.Event()

    def flaky_job() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError(f"boom /bot{secret}/sendMessage")
        if calls == 2:
            raise RunLockBusy("lock held elsewhere")

    def fake_wait(_seconds: float) -> bool:
        if calls >= 3:
            done.set()
            return True
        return False

    scheduler = IntervalScheduler(10.0, flaky_job, wait=fake_wait, run_on_start=True)
    scheduler.start()
    try:
        assert done.wait(timeout=5.0)
    finally:
        scheduler.stop()

    assert calls == 3
    assert secret not in caplog.text
    assert "/bot[REDACTED]" in caplog.text
    assert "lock busy" in caplog.text.lower()


def test_scheduler_stops_promptly_when_using_default_event_wait() -> None:
    ran = threading.Event()

    def job() -> None:
        ran.set()

    scheduler = IntervalScheduler(600.0, job, run_on_start=True)
    scheduler.start()
    try:
        assert ran.wait(timeout=2.0)
        assert scheduler.is_running
    finally:
        scheduler.stop(timeout=2.0)

    assert not scheduler.is_running
