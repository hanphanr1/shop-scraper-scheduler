"""Small thread + Event interval scheduler with start-to-start pacing and overlap skips."""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable
from typing import Final

from shop_scraper.pipeline.lock import RunLockBusy

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)


class IntervalScheduler:
    """Run ``job`` on a fixed start-to-start interval inside a background thread.

    - When ``run_on_start`` is True, the first execution happens immediately.
    - Subsequent intervals are measured start-to-start; ticks overrun by a slow job
      are skipped rather than bursting catch-up runs.
    - ``RunLockBusy`` is logged as a skipped tick; unexpected exceptions are logged
      and never terminate the loop.
    - ``stop()`` wakes the wait immediately and joins the worker thread.
    """

    def __init__(
        self,
        interval: float,
        job: Callable[[], object],
        *,
        wait: Callable[[float], bool] | None = None,
        run_on_start: bool = True,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if isinstance(interval, bool) or not math.isfinite(interval) or interval <= 0.0:
            raise ValueError("interval must be a positive finite number of seconds")
        self._interval = float(interval)
        self._job = job
        self._run_on_start = run_on_start
        self._monotonic = monotonic
        self._stop_event = threading.Event()
        self._wait: Callable[[float], bool] = wait if wait is not None else self._stop_event.wait
        self._state_lock = threading.Lock()
        self._thread: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        with self._state_lock:
            return self._thread is not None and self._thread.is_alive()

    def _run_loop(self) -> None:
        if not self._run_on_start and self._should_stop_after_wait(self._interval):
            return

        while not self._stop_event.is_set():
            started = self._monotonic()
            try:
                self._job()
            except RunLockBusy:
                _LOGGER.info("scheduler tick skipped: run lock busy")
            except Exception:
                _LOGGER.exception("scheduler job raised an unexpected error")

            if self._stop_event.is_set():
                break

            elapsed = max(0.0, self._monotonic() - started)
            if elapsed >= self._interval:
                skipped = int(elapsed // self._interval)
                remainder = elapsed - skipped * self._interval
                next_delay = self._interval - remainder
                if next_delay <= 0.0:
                    next_delay = self._interval
                _LOGGER.info("scheduler skipped overlapping ticks count=%d", skipped)
            else:
                next_delay = self._interval - elapsed

            if self._should_stop_after_wait(next_delay):
                break

    def _should_stop_after_wait(self, delay: float) -> bool:
        if self._stop_event.is_set():
            return True
        if delay <= 0.0:
            return False
        stopped = bool(self._wait(delay))
        return stopped or self._stop_event.is_set()

    def start(self) -> None:
        """Start the background scheduler thread (idempotent if already running)."""
        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            thread = threading.Thread(
                target=self._run_loop,
                name="pipeline-scheduler",
                daemon=True,
            )
            self._thread = thread
            thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Signal the scheduler to stop and wait up to ``timeout`` seconds for its thread.

        If a job is mid-execution and takes longer than ``timeout`` seconds, ``stop()``
        returns while the daemon thread finishes or exits with the process; any run row
        left in ``running`` state is closed as ``failed`` / ``interrupted`` on the next run.
        """
        self._stop_event.set()
        with self._state_lock:
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        with self._state_lock:
            if thread is not None and self._thread is thread and not thread.is_alive():
                self._thread = None
