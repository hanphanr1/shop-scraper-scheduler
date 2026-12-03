"""Tests for clock, backoff, and netguard helpers."""

from __future__ import annotations

import ipaddress
import random
from datetime import UTC, datetime, timedelta, timezone

import pytest

from shop_scraper.backoff import backoff_delay
from shop_scraper.clock import Clock, FixedClock, SystemClock
from shop_scraper.netguard import require_allowed_host, require_loopback_bind


def test_system_clock_returns_utc_aware_datetime() -> None:
    clock = SystemClock()
    assert isinstance(clock, Clock)
    now = clock.now()
    assert now.tzinfo is not None
    assert now.utcoffset() == timedelta(0)


def test_fixed_clock_steps_and_advances() -> None:
    start = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    clock = FixedClock(start=start, step=timedelta(seconds=5))
    assert isinstance(clock, Clock)
    assert clock.now() == start
    assert clock.now() == start + timedelta(seconds=5)
    assert clock.now() == start + timedelta(seconds=10)

    clock.advance(timedelta(minutes=1))
    assert clock.now() == start + timedelta(seconds=75)

    clock.set(start)
    assert clock.now() == start


def test_fixed_clock_converts_non_utc_and_rejects_naive() -> None:
    plus_two = timezone(timedelta(hours=2))
    aware = datetime(2026, 1, 1, 14, 0, 0, tzinfo=plus_two)
    clock = FixedClock(start=aware)
    assert clock.now() == datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)

    with pytest.raises(ValueError, match="timezone-aware"):
        FixedClock(start=datetime(2026, 1, 1, 12, 0, 0))


def test_backoff_delay_bounds_cap_and_determinism() -> None:
    rng1 = random.Random(42)
    rng2 = random.Random(42)

    seq1 = [backoff_delay(attempt, base=0.5, cap=8.0, rng=rng1) for attempt in range(1, 10)]
    seq2 = [backoff_delay(attempt, base=0.5, cap=8.0, rng=rng2) for attempt in range(1, 10)]
    assert seq1 == seq2

    rng = random.Random(99)
    for attempt in range(1, 15):
        expected_upper = min(8.0, 0.5 * (2 ** (attempt - 1)))
        for _ in range(20):
            delay = backoff_delay(attempt, base=0.5, cap=8.0, rng=rng)
            assert 0.0 <= delay <= expected_upper

    # Large attempt should clamp cleanly without float overflow
    huge = backoff_delay(10_000, base=0.5, cap=8.0, rng=random.Random(7))
    assert 0.0 <= huge <= 8.0


def test_backoff_delay_attempt_61_boundary_respects_exponential_bound() -> None:
    class _MaxRng(random.Random):
        def uniform(self, a: float, b: float) -> float:
            return b

    # At attempt 61 with base=2**-60 and cap=8, base * 2**60 == 1.0 (< cap)
    assert backoff_delay(61, base=2.0**-60, cap=8.0, rng=_MaxRng()) == pytest.approx(1.0)
    assert backoff_delay(63, base=2.0**-60, cap=8.0, rng=_MaxRng()) == pytest.approx(4.0)
    assert backoff_delay(64, base=2.0**-60, cap=8.0, rng=_MaxRng()) == pytest.approx(8.0)
    assert backoff_delay(10_000, base=2.0**-60, cap=8.0, rng=_MaxRng()) == pytest.approx(8.0)

    rng = random.Random(123)
    samples = [backoff_delay(61, base=2.0**-60, cap=8.0, rng=rng) for _ in range(50)]
    assert all(0.0 <= s <= 1.0 for s in samples)


@pytest.mark.parametrize(
    ("attempt", "base", "cap"),
    [
        (0, 0.5, 8.0),
        (-1, 0.5, 8.0),
        (1, -0.1, 8.0),
        (1, 0.5, -1.0),
    ],
)
def test_backoff_delay_rejects_invalid_args(attempt: int, base: float, cap: float) -> None:
    with pytest.raises(ValueError):
        backoff_delay(attempt, base=base, cap=cap, rng=random.Random(1))


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", "LOCALHOST"])
def test_require_loopback_bind_allows_loopback(host: str) -> None:
    assert require_loopback_bind(host, allow_container=False) == host


def test_require_loopback_bind_blocks_non_loopback_unless_container_allowed() -> None:
    non_loopback = str(ipaddress.IPv4Address(0xC6336401))
    for host in ("0.0.0.0", "::", non_loopback, "shop.test"):
        with pytest.raises(ValueError):
            require_loopback_bind(host, allow_container=False)
        assert require_loopback_bind(host, allow_container=True) == host

    with pytest.raises(ValueError):
        require_loopback_bind("", allow_container=True)


def test_require_allowed_host() -> None:
    assert (
        require_allowed_host("http://127.0.0.1:8611/api/products", ("127.0.0.1", "localhost"))
        == "http://127.0.0.1:8611/api/products"
    )
    assert (
        require_allowed_host("https://LOCALHOST:8443/", ("localhost",)) == "https://LOCALHOST:8443/"
    )

    with pytest.raises(ValueError):
        require_allowed_host("http://other.test/", ("127.0.0.1", "localhost"))

    with pytest.raises(ValueError):
        require_allowed_host("ftp://127.0.0.1/", ("127.0.0.1",))

    with pytest.raises(ValueError):
        require_allowed_host("/relative/path", ("127.0.0.1",))

    with pytest.raises(ValueError) as cred_exc:
        require_allowed_host("http://user:synth-net-pass@127.0.0.1:8611/", ("127.0.0.1",))
    assert "synth-net-pass" not in str(cred_exc.value)

    malformed_url = "http://user:synthetic-marker@127.0.0.1" + "\uff0f" + "path"
    with pytest.raises(ValueError, match="^invalid URL$") as malformed_exc:
        require_allowed_host(malformed_url, ("127.0.0.1",))
    assert malformed_exc.value.__cause__ is None
    assert "synthetic-marker" not in str(malformed_exc.value)
