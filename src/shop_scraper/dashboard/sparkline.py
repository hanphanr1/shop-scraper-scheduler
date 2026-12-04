"""Pure geometry for server-rendered price sparklines."""

from __future__ import annotations

from collections.abc import Sequence


def sparkline_points(values: Sequence[float], width: float, height: float) -> str:
    """Return an SVG polyline points string. Higher values sit toward the top."""
    if width < 0 or height < 0:
        raise ValueError("sparkline size must be non-negative")
    if not values:
        return ""

    numbers = [float(value) for value in values]
    low = min(numbers)
    high = max(numbers)
    span = high - low
    last = len(numbers) - 1
    parts: list[str] = []
    for index, value in enumerate(numbers):
        x = width / 2 if last == 0 else index * width / last
        y = height / 2 if span == 0 else height - (value - low) / span * height
        parts.append(f"{_coord(x)},{_coord(y)}")
    return " ".join(parts)


def _coord(number: float) -> str:
    rounded = round(number, 4)
    if rounded == int(rounded):
        return str(int(rounded))
    text = f"{rounded:.4f}".rstrip("0").rstrip(".")
    return text
