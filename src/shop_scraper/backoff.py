"""Exponential backoff with full jitter using an injected RNG."""

from __future__ import annotations

import math
import random


def backoff_delay(
    attempt: int,
    base: float,
    cap: float,
    rng: random.Random,
) -> float:
    """Compute uniform(0, min(cap, base * 2^(attempt - 1))) without global RNG state."""
    if attempt < 1:
        raise ValueError("attempt must be >= 1")
    if base < 0.0:
        raise ValueError("base must be >= 0")
    if cap < 0.0:
        raise ValueError("cap must be >= 0")
    if base == 0.0 or cap == 0.0:
        return 0.0

    try:
        scaled = math.ldexp(base, attempt - 1)
    except OverflowError:
        scaled = cap
    upper = min(cap, scaled)
    return rng.uniform(0.0, upper)
