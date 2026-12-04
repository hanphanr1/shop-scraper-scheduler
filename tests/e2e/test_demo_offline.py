"""Real headless-Chromium end-to-end tests for the 9-step offline demo (S7.9, S7.10, AC24)."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest
from tests.conftest import DemoRunResult

from shop_scraper.pipeline.demo import DEMO_BOT_TOKEN, render_summary, run_demo_offline

pytestmark = pytest.mark.browser


def test_demo_offline_runs_twice_byte_identical_within_budget(
    shared_demo_offline_run: DemoRunResult,
    tmp_path: Path,
) -> None:
    first = shared_demo_offline_run.summary
    started = time.monotonic()
    second = run_demo_offline(out_dir=tmp_path / "run2")
    elapsed = shared_demo_offline_run.elapsed_seconds + (time.monotonic() - started)
    assert elapsed <= 90.0, f"Two offline demo runs took {elapsed:.2f}s (> 90s)"

    text1 = render_summary(first)
    text2 = render_summary(second)
    assert text1 == text2
    assert text1.encode("utf-8") == text2.encode("utf-8")

    # Verify key AC24 milestones are captured and no secret leaks into summary or exports.
    assert first.lock_refused is True
    assert first.total_alerts_dead == 1
    assert first.total_alerts_sent > 0
    assert first.csv_observations_rows == first.total_observations
    assert first.csv_changes_rows == first.total_changes
    assert first.csv_latest_rows == first.total_products
    assert DEMO_BOT_TOKEN not in text1

    for name in ("observations.csv", "changes.csv", "latest_prices.csv"):
        csv_path = shared_demo_offline_run.out_dir / "exports" / name
        assert csv_path.is_file()
        assert DEMO_BOT_TOKEN not in csv_path.read_text(encoding="utf-8")


def test_demo_offline_cli_runs_twice_byte_identical() -> None:
    first = subprocess.run(
        [sys.executable, "-m", "shop_scraper", "demo-offline"],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert first.returncode == 0, first.stderr

    second = subprocess.run(
        [sys.executable, "-m", "shop_scraper", "demo-offline"],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert second.returncode == 0, second.stderr

    assert first.stdout
    assert first.stdout == second.stdout
    assert DEMO_BOT_TOKEN not in first.stdout
    assert DEMO_BOT_TOKEN not in first.stderr
