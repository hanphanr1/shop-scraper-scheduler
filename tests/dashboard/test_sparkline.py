"""Server-rendered sparkline geometry."""

from __future__ import annotations

import pytest

from shop_scraper.dashboard.sparkline import sparkline_points


def test_empty_series_has_no_points() -> None:
    assert sparkline_points([], 120, 32) == ""


def test_single_point_sits_in_the_middle() -> None:
    assert sparkline_points([4], 10, 8) == "5,4"


def test_flat_series_is_a_horizontal_midline() -> None:
    assert sparkline_points([2, 2, 2], 10, 10) == "0,5 5,5 10,5"


def test_series_scales_between_min_and_max() -> None:
    assert sparkline_points([0, 10, 5], 10, 10) == "0,10 5,0 10,5"
    assert sparkline_points([-10, 10], 8, 4) == "0,4 8,0"


def test_negative_size_is_rejected() -> None:
    with pytest.raises(ValueError, match="non-negative"):
        sparkline_points([1], -1, 4)
