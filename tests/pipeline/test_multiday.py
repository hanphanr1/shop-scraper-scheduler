"""Multi-day pipeline integration test over the in-process demo shop API (S7.4, AC23)."""

from __future__ import annotations

import random
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from tests.support.fake_render import render_catalogue

from demo_shop.app import create_app as create_shop_app
from demo_shop.market import ShopProduct, snapshot
from shop_scraper.clock import FixedClock
from shop_scraper.config import Settings, ShopConfig
from shop_scraper.db.engine import make_session_factory
from shop_scraper.db.models import Change, Observation
from shop_scraper.pipeline.run import PipelineDeps, run_once
from shop_scraper.schemas import ChangeKind, RunStatus, RunTrigger, StockState
from shop_scraper.scraper.robots import RobotsGate
from shop_scraper.scraper.source import PageSource, RenderedPage
from shop_scraper.storage.detect import compute_pct_change_bp


class _ApiRenderedSource:
    """PageSource that paginates the demo shop's /api/products via TestClient and renders DOM."""

    def __init__(self, client: TestClient) -> None:
        self._client = client

    def fetch(self, url: str) -> RenderedPage:
        pages: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {}
            if cursor is not None:
                params["cursor"] = cursor
            response = self._client.get("/api/products", params=params)
            assert response.status_code == 200
            body = response.json()
            pages.append(body)
            cursor = body["next_cursor"]
            if cursor is None:
                break
        html = render_catalogue(pages, complete=True)
        return RenderedPage(html=html, final_url=url)


def _expected_snapshot_diffs(
    seed: int,
    size: int,
    days: range,
) -> dict[int, set[tuple[str, str, int | None, int | None, int | None, str | None, str | None]]]:
    """Compute ground-truth changes directly from consecutive pure shop snapshots."""
    available = {StockState.IN_STOCK, StockState.LOW_STOCK}
    prev_seen: dict[str, ShopProduct] = {}
    active_ids: set[str] = set()
    by_day: dict[
        int, set[tuple[str, str, int | None, int | None, int | None, str | None, str | None]]
    ] = {}

    for day in days:
        current = {item.id: item for item in snapshot(seed, size, day)}
        day_changes: set[
            tuple[str, str, int | None, int | None, int | None, str | None, str | None]
        ] = set()

        for pid, item in current.items():
            if pid not in prev_seen or pid not in active_ids:
                day_changes.add(
                    (
                        pid,
                        ChangeKind.NEW_PRODUCT.value,
                        None,
                        item.price_minor,
                        None,
                        None,
                        item.stock.value,
                    )
                )
            else:
                old = prev_seen[pid]
                if old.currency == item.currency and old.price_minor != item.price_minor:
                    kind = (
                        ChangeKind.PRICE_UP.value
                        if item.price_minor > old.price_minor
                        else ChangeKind.PRICE_DOWN.value
                    )
                    day_changes.add(
                        (
                            pid,
                            kind,
                            old.price_minor,
                            item.price_minor,
                            compute_pct_change_bp(old.price_minor, item.price_minor),
                            None,
                            None,
                        )
                    )
                if old.stock in available and item.stock == StockState.OUT_OF_STOCK:
                    day_changes.add(
                        (
                            pid,
                            ChangeKind.OUT_OF_STOCK.value,
                            None,
                            None,
                            None,
                            old.stock.value,
                            item.stock.value,
                        )
                    )
                elif old.stock == StockState.OUT_OF_STOCK and item.stock in available:
                    day_changes.add(
                        (
                            pid,
                            ChangeKind.BACK_IN_STOCK.value,
                            None,
                            None,
                            None,
                            old.stock.value,
                            item.stock.value,
                        )
                    )
            prev_seen[pid] = item
            active_ids.add(pid)

        for pid in sorted(active_ids - set(current.keys())):
            day_changes.add((pid, ChangeKind.REMOVED_PRODUCT.value, None, None, None, None, None))
            active_ids.remove(pid)

        by_day[day] = day_changes

    return by_day


def test_multiday_pipeline_matches_shop_snapshot_diffs_and_rerun_is_noop(
    tmp_path: Path,
    engine: Engine,
) -> None:
    shop_cfg = ShopConfig()
    shop_app = create_shop_app(shop_cfg)
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        data_dir=tmp_path / "data",
        export_dir=tmp_path / "exports",
        target_url="http://127.0.0.1:8611/",
        min_interval_seconds=0.0,
    )
    clock = FixedClock(datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC), step=timedelta(seconds=1))
    factory = make_session_factory(engine)
    expected = _expected_snapshot_diffs(shop_cfg.seed, shop_cfg.catalogue_size, range(6))

    with TestClient(shop_app, base_url="http://127.0.0.1:8611") as shop_client:
        robots = RobotsGate(shop_client, settings.user_agent, timeout=2.0)

        @contextmanager
        def _source_cm() -> Iterator[PageSource]:
            yield _ApiRenderedSource(shop_client)

        deps = PipelineDeps(
            settings=settings,
            session_factory=factory,
            source_factory=_source_cm,
            robots=robots,
            chat_client=None,
            clock=clock,
            sleep=lambda _s: None,
            rng=random.Random(20260101),
        )

        all_kinds_seen: set[str] = set()
        for day in range(6):
            shop_app.state.market.set_day(day)
            summary = run_once(deps, RunTrigger.CLI)
            assert summary.status == RunStatus.SUCCESS
            assert summary.rejects_count == 0

            with factory() as db:
                day_rows = db.scalars(select(Change).where(Change.run_id == summary.run_id)).all()
                actual_tuples = {
                    (
                        c.product_id,
                        c.kind,
                        c.old_price_minor,
                        c.new_price_minor,
                        c.pct_change_bp,
                        c.old_stock,
                        c.new_stock,
                    )
                    for c in day_rows
                }
            assert actual_tuples == expected[day], f"Mismatch on day {day}"
            all_kinds_seen.update(row[1] for row in actual_tuples)

        # All six change kinds occur across days 0..5 for the default seed.
        assert all_kinds_seen == {kind.value for kind in ChangeKind}

        # Re-running day 5 must be a complete no-op for observations, changes, and CSV bytes.
        before_obs_bytes = (settings.export_dir / "observations.csv").read_bytes()
        before_chg_bytes = (settings.export_dir / "changes.csv").read_bytes()
        before_latest_bytes = (settings.export_dir / "latest_prices.csv").read_bytes()
        with factory() as db:
            obs_count_before = len(db.scalars(select(Observation)).all())
            chg_count_before = len(db.scalars(select(Change)).all())

        rerun = run_once(deps, RunTrigger.CLI)
        assert rerun.status == RunStatus.SUCCESS
        assert rerun.observations_inserted == 0
        assert rerun.changes_count == 0
        assert rerun.observations_exported == 0
        assert rerun.changes_exported == 0

        with factory() as db:
            assert len(db.scalars(select(Observation)).all()) == obs_count_before
            assert len(db.scalars(select(Change)).all()) == chg_count_before
        assert (settings.export_dir / "observations.csv").read_bytes() == before_obs_bytes
        assert (settings.export_dir / "changes.csv").read_bytes() == before_chg_bytes
        assert (settings.export_dir / "latest_prices.csv").read_bytes() == before_latest_bytes
