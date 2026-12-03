"""Injected UTC clock implementations for deterministic testing."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Protocol, runtime_checkable


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("clock timestamps must be timezone-aware")
    return value.astimezone(UTC)


def _to_timedelta(value: timedelta | float | int) -> timedelta:
    if isinstance(value, timedelta):
        return value
    return timedelta(seconds=float(value))


@runtime_checkable
class Clock(Protocol):
    """Protocol for reading the current UTC timestamp."""

    def now(self) -> datetime: ...


class SystemClock:
    """Real wall-clock returning timezone-aware UTC datetimes."""

    def now(self) -> datetime:
        return datetime.now(UTC)


class FixedClock:
    """Deterministic clock with an optional step per call."""

    def __init__(
        self,
        start: datetime | None = None,
        step: timedelta | float | int = timedelta(0),
    ) -> None:
        initial = start if start is not None else datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        self._current = _ensure_utc(initial)
        self._step = _to_timedelta(step)

    def now(self) -> datetime:
        current = self._current
        self._current = current + self._step
        return current

    def advance(self, delta: timedelta | float | int) -> datetime:
        self._current = self._current + _to_timedelta(delta)
        return self._current

    def set(self, moment: datetime) -> None:
        self._current = _ensure_utc(moment)
