"""Tests for CLI commands, exit codes, bind guards, serve wiring, and secret hygiene (S7.6-S7.8)."""

from __future__ import annotations

import logging
import random
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from tests.support.fake_render import render_catalogue

import shop_scraper.cli as cli_mod
from demo_shop.market import ShopProduct
from mock_chat.app import create_app as create_chat_app
from shop_scraper.alerts.rules import enqueue_alerts
from shop_scraper.clock import FixedClock
from shop_scraper.config import Settings, ShopConfig
from shop_scraper.dashboard.app import create_app as create_dashboard_app
from shop_scraper.db.engine import make_engine, make_session_factory
from shop_scraper.db.models import Alert, Change, Product, Run
from shop_scraper.localserver import serve_in_thread
from shop_scraper.pipeline.lock import RunLock
from shop_scraper.schemas import (
    AlertStatus,
    ChangeKind,
    RunStatus,
    RunTrigger,
    StockState,
    TriggerOutcome,
)
from shop_scraper.scraper.source import PageFetchError, PageSource, RenderedPage


class _StubSource:
    def __init__(self, responses: list[RenderedPage | BaseException]) -> None:
        self._responses = list(responses)
        self.urls: list[str] = []

    def fetch(self, url: str) -> RenderedPage:
        self.urls.append(url)
        item = self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]
        if isinstance(item, BaseException):
            raise item
        return item


def _base_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key in (
        "SCRAPER_DATABASE_URL",
        "SCRAPER_DATA_DIR",
        "SCRAPER_EXPORT_DIR",
        "SCRAPER_TARGET_URL",
        "SCRAPER_ALLOWED_TARGET_HOSTS",
        "SCRAPER_CHAT_BASE_URL",
        "SCRAPER_CHAT_BOT_TOKEN",
        "SCRAPER_CHAT_ID",
        "SCRAPER_ALLOWED_CHAT_HOSTS",
        "SCRAPER_DASHBOARD_HOST",
        "SCRAPER_DASHBOARD_PORT",
        "SCRAPER_CHAT_HOST",
        "SCRAPER_CHAT_PORT",
        "SCRAPER_ALLOW_CONTAINER_BIND",
        "SCRAPER_INTERVAL_SECONDS",
        "SCRAPER_MIN_INTERVAL_SECONDS",
        "SCRAPER_MAX_ATTEMPTS",
        "SCRAPER_BACKOFF_BASE_SECONDS",
        "SCRAPER_BACKOFF_CAP_SECONDS",
        "SHOP_HOST",
        "SHOP_PORT",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SCRAPER_DATABASE_URL", f"sqlite:///{tmp_path / 'cli.db'}")
    monkeypatch.setenv("SCRAPER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SCRAPER_EXPORT_DIR", str(tmp_path / "exports"))
    monkeypatch.setenv("SCRAPER_MIN_INTERVAL_SECONDS", "0")
    monkeypatch.setenv("SCRAPER_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("SCRAPER_BACKOFF_BASE_SECONDS", "0.01")
    monkeypatch.setenv("SCRAPER_BACKOFF_CAP_SECONDS", "0.02")


def _two_products() -> list[ShopProduct]:
    return [
        ShopProduct(
            id="P0001",
            title="Trailhead Merino Beanie",
            brand="Northwind Gear",
            price_minor=1999,
            currency="EUR",
            stock=StockState.IN_STOCK,
            stock_qty=10,
            url="/product/P0001",
        ),
        ShopProduct(
            id="P0002",
            title="Cedar Camp Mug",
            brand="Bluefern Supply",
            price_minor=1500,
            currency="EUR",
            stock=StockState.IN_STOCK,
            stock_qty=5,
            url="/product/P0002",
        ),
    ]


@pytest.fixture(autouse=True)
def _restore_root_log_handlers() -> Iterator[None]:
    root = logging.getLogger()
    original_handlers = list(root.handlers)
    try:
        yield
    finally:
        root.handlers[:] = original_handlers


def _mock_robots_client(
    monkeypatch: pytest.MonkeyPatch,
    *,
    body: str = "User-agent: *\nAllow: /\n",
    status: int = 200,
) -> list[httpx.Client]:
    created: list[httpx.Client] = []

    def _build(settings: Settings) -> httpx.Client:
        client = httpx.Client(
            transport=httpx.MockTransport(lambda _req: httpx.Response(status, text=body)),
            timeout=settings.robots_timeout_seconds,
        )
        created.append(client)
        return client

    monkeypatch.setattr(cli_mod, "_build_robots_client", _build)
    return created


def test_cli_init_db_and_export(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _base_env(monkeypatch, tmp_path)

    assert cli_mod.main(["init-db"]) == 0
    assert (tmp_path / "cli.db").is_file()
    out = capsys.readouterr()
    assert "initialized" in out.out.lower()
    assert str(tmp_path) not in out.out

    assert cli_mod.main(["export"]) == 0
    assert (tmp_path / "exports" / "observations.csv").is_file()
    assert (tmp_path / "exports" / "changes.csv").is_file()
    assert (tmp_path / "exports" / "latest_prices.csv").is_file()


def test_cli_export_foreign_header_returns_exit_1(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _base_env(monkeypatch, tmp_path)
    assert cli_mod.main(["init-db"]) == 0
    (tmp_path / "exports").mkdir(parents=True, exist_ok=True)
    (tmp_path / "exports" / "observations.csv").write_text("bad,header\n1,2\n", encoding="utf-8")

    code = cli_mod.main(["export"])
    assert code == 1
    captured = capsys.readouterr()
    assert "export" in captured.err.lower()


def test_cli_config_error_and_malformed_chat_token_return_exit_2(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _base_env(monkeypatch, tmp_path)

    # Disallowed target host -> exit 2, no secret echoed.
    monkeypatch.setenv("SCRAPER_TARGET_URL", "https://user:synth-pw-123@blocked.invalid/")
    assert cli_mod.main(["run-once"]) == 2
    err = capsys.readouterr().err
    assert "synth-pw-123" not in err

    # Malformed URL with fullwidth solidus (U+FF0F) -> exit 2, no secret echoed.
    malformed_url = "http://" + "user:synth-solidus-99@127.0.0.1" + "\uff0f" + "path"
    monkeypatch.setenv("SCRAPER_TARGET_URL", malformed_url)
    assert cli_mod.main(["run-once"]) == 2
    err_solidus = capsys.readouterr().err
    assert "synth-solidus-99" not in err_solidus

    # Malformed chat bot token (contains space/slash) -> ChatClient raises ValueError -> exit 2.
    monkeypatch.setenv("SCRAPER_TARGET_URL", "http://127.0.0.1:8611/")
    bad_token = "bad token/synth-secret-777"
    monkeypatch.setenv("SCRAPER_CHAT_BASE_URL", "http://127.0.0.1:8612")
    monkeypatch.setenv("SCRAPER_CHAT_BOT_TOKEN", bad_token)
    monkeypatch.setenv("SCRAPER_CHAT_ID", "42")

    assert cli_mod.main(["run-once"]) == 2
    err2 = capsys.readouterr().err
    assert bad_token not in err2
    assert "synth-secret-777" not in err2

    assert cli_mod.main(["alerts", "dispatch"]) == 2
    err3 = capsys.readouterr().err
    assert "synth-secret-777" not in err3

    # Invalid SCRAPER_DATABASE_URL (parse error or unknown dialect) -> exit 2, fixed msg, no trace.
    monkeypatch.delenv("SCRAPER_CHAT_BASE_URL", raising=False)
    monkeypatch.delenv("SCRAPER_CHAT_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SCRAPER_CHAT_ID", raising=False)
    for bad_dsn in ("not a url synth-dsn-marker-1", "unknown_dialect://user:synth-dsn-marker-2@h"):
        monkeypatch.setenv("SCRAPER_DATABASE_URL", bad_dsn)
        for argv in (["init-db"], ["export"], ["run-once"], ["serve", "--no-scheduler"]):
            assert cli_mod.main(argv) == 2
            captured = capsys.readouterr()
            assert "invalid database URL" in captured.err
            assert "Traceback" not in captured.err
            assert "synth-dsn-marker" not in captured.err
            assert "synth-dsn-marker" not in captured.out


def test_cli_shop_and_chat_delegate_to_run_helpers_with_bind_guard(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _base_env(monkeypatch, tmp_path)

    shop_calls: list[ShopConfig] = []
    monkeypatch.setattr(cli_mod, "run_shop", lambda cfg, **_kw: shop_calls.append(cfg))
    assert cli_mod.main(["shop"]) == 0
    assert len(shop_calls) == 1
    assert shop_calls[0].host == "127.0.0.1"

    # Non-loopback shop bind without container flag -> exit 2.
    monkeypatch.setenv("SHOP_HOST", "0.0.0.0")
    monkeypatch.setattr(
        cli_mod,
        "run_shop",
        lambda cfg, **_kw: (_ for _ in ()).throw(ValueError("Refusing non-loopback bind host")),
    )
    assert cli_mod.main(["shop"]) == 2
    capsys.readouterr()

    # Chat command without token -> exit 2.
    assert cli_mod.main(["chat"]) == 2
    capsys.readouterr()

    # Chat command with token delegates to mock_chat.app.run_server.
    chat_calls: list[tuple[str, str, int, bool]] = []
    token = "synth-chat-cmd-token-1"
    monkeypatch.setenv("SCRAPER_CHAT_BOT_TOKEN", token)
    monkeypatch.setattr(
        cli_mod,
        "run_chat_server",
        lambda tok, host, port, *, allow_container: chat_calls.append(
            (tok, host, port, allow_container)
        ),
    )
    assert cli_mod.main(["chat"]) == 0
    assert chat_calls == [(token, "127.0.0.1", 8612, False)]
    out = capsys.readouterr()
    assert token not in out.out
    assert token not in out.err


def test_cli_alerts_disabled_dispatch_and_requeue_dead(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _base_env(monkeypatch, tmp_path)
    assert cli_mod.main(["init-db"]) == 0
    capsys.readouterr()

    # When alerts are disabled, no ChatClient is created and exit code is 0.
    created_clients: list[object] = []
    monkeypatch.setattr(
        cli_mod,
        "ChatClient",
        lambda *a, **kw: created_clients.append((a, kw)),
    )
    assert cli_mod.main(["alerts", "dispatch"]) == 0
    assert created_clients == []
    assert "disabled" in capsys.readouterr().out.lower()


def test_cli_alerts_dispatch_and_requeue_dead_against_inprocess_chat(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _base_env(monkeypatch, tmp_path)
    token = "synth-cli-alert-token-01"
    chat_app = create_chat_app(token)

    with serve_in_thread(chat_app, host="127.0.0.1", port=0) as chat_url:
        monkeypatch.setenv("SCRAPER_CHAT_BASE_URL", chat_url)
        monkeypatch.setenv("SCRAPER_CHAT_BOT_TOKEN", token)
        monkeypatch.setenv("SCRAPER_CHAT_ID", "9001")
        assert cli_mod.main(["init-db"]) == 0
        capsys.readouterr()

        # Seed a dead alert directly in DB.
        eng = make_engine(f"sqlite:///{tmp_path / 'cli.db'}")
        factory = make_session_factory(eng)
        clock = FixedClock(datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC), step=timedelta(seconds=1))
        settings = cli_mod.load_settings()
        try:
            with factory() as db:
                run = Run(
                    target_url="http://127.0.0.1:8611/",
                    trigger=RunTrigger.CLI.value,
                    status=RunStatus.SUCCESS.value,
                    started_at=clock.now(),
                )
                db.add(run)
                db.add(
                    Product(
                        product_id="P0001",
                        title="Trailhead Merino Beanie",
                        brand="Northwind Gear",
                        url="http://127.0.0.1:8611/product/P0001",
                        currency="EUR",
                        first_seen_day=date(2026, 1, 1),
                        last_seen_day=date(2026, 1, 1),
                        active=True,
                        latest_price_minor=1600,
                        latest_stock=StockState.IN_STOCK.value,
                    )
                )
                db.flush()
                change = Change(
                    run_id=run.id,
                    product_id="P0001",
                    obs_day=date(2026, 1, 1),
                    kind=ChangeKind.PRICE_DOWN.value,
                    old_price_minor=2000,
                    new_price_minor=1600,
                    pct_change_bp=-2000,
                    created_at=clock.now(),
                )
                db.add(change)
                db.flush()
                assert enqueue_alerts(db, [change], settings, clock) == 1
                alert = db.scalars(select(Alert)).one()
                alert.status = AlertStatus.DEAD.value
                alert.attempts = 5
                db.commit()

            assert cli_mod.main(["alerts", "requeue-dead"]) == 0
            out_req = capsys.readouterr().out
            assert "requeued=1" in out_req
            assert token not in out_req

            assert cli_mod.main(["alerts", "dispatch"]) == 0
            out_disp = capsys.readouterr().out
            assert "sent=1" in out_disp
            assert token not in out_disp
            assert len(chat_app.state.messages) == 1
        finally:
            eng.dispose()


def test_cli_run_once_exit_codes_0_1_3_4_and_closes_robots_client(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _base_env(monkeypatch, tmp_path)
    robots_clients = _mock_robots_client(monkeypatch)

    def _patch_source(source: PageSource) -> None:
        @contextmanager
        def _cm() -> Iterator[PageSource]:
            yield source

        monkeypatch.setattr(cli_mod, "_build_source_factory", lambda _s, _sl, _r: _cm)

    # Exit 0: success.
    ok_html = render_catalogue(_two_products(), date(2026, 1, 1), complete=True)
    _patch_source(_StubSource([RenderedPage(html=ok_html, final_url="http://127.0.0.1:8611/")]))
    assert cli_mod.main(["run-once"]) == 0
    assert robots_clients and all(client.is_closed for client in robots_clients)
    assert "status=success" in capsys.readouterr().out

    # Exit 4: partial (one missing price).
    partial_items = [
        _two_products()[0].to_api_dict(),
        _two_products()[1].to_api_dict(omit_price=True),
    ]
    partial_html = render_catalogue(partial_items, date(2026, 1, 2), complete=True)
    _patch_source(
        _StubSource([RenderedPage(html=partial_html, final_url="http://127.0.0.1:8611/")])
    )
    assert cli_mod.main(["run-once"]) == 4
    assert "status=partial" in capsys.readouterr().out

    # Exit 1: failed (navigation error).
    _patch_source(_StubSource([PageFetchError("nav_timeout", "timed out")]))
    assert cli_mod.main(["run-once"]) == 1
    assert "status=failed" in capsys.readouterr().out

    # Exit 3: lock busy.
    with RunLock(tmp_path / "data" / "run.lock"):
        assert cli_mod.main(["run-once"]) == 3
    assert "busy" in capsys.readouterr().err.lower()


def test_cli_run_once_with_demo_shop_overrides_configured_target(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _base_env(monkeypatch, tmp_path)
    # Set a disallowed external target in env — --with-demo-shop MUST ignore it completely!
    monkeypatch.setenv("SCRAPER_TARGET_URL", "https://blocked.invalid/should-never-be-called")

    seen_urls: list[str] = []

    def _source_from_live_shop(
        settings: Settings,
        _sleep: Callable[[float], None],
        _rng: random.Random,
    ) -> Callable[[], AbstractContextManager[PageSource]]:
        class _HttpApiSource:
            def fetch(self, url: str) -> RenderedPage:
                seen_urls.append(url)
                pages: list[dict[str, Any]] = []
                cursor: str | None = None
                with httpx.Client(timeout=5.0) as client:
                    while True:
                        params = {"cursor": cursor} if cursor is not None else {}
                        resp = client.get(f"{url.rstrip('/')}/api/products", params=params)
                        assert resp.status_code == 200
                        body = resp.json()
                        pages.append(body)
                        cursor = body["next_cursor"]
                        if cursor is None:
                            break
                return RenderedPage(html=render_catalogue(pages, complete=True), final_url=url)

        @contextmanager
        def _cm() -> Iterator[PageSource]:
            yield _HttpApiSource()

        _ = settings
        return _cm

    monkeypatch.setattr(cli_mod, "_build_source_factory", _source_from_live_shop)

    assert cli_mod.main(["run-once", "--with-demo-shop"]) == 0
    assert len(seen_urls) == 1
    assert seen_urls[0].startswith("http://127.0.0.1:")
    assert "blocked.invalid" not in seen_urls[0]


def test_cli_serve_wires_dashboard_trigger_409_and_scheduler(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _base_env(monkeypatch, tmp_path)
    _mock_robots_client(monkeypatch)
    monkeypatch.setenv("SCRAPER_INTERVAL_SECONDS", "10")

    ok_html = render_catalogue(_two_products(), date(2026, 1, 1), complete=True)

    @contextmanager
    def _stub_cm() -> Iterator[PageSource]:
        yield _StubSource([RenderedPage(html=ok_html, final_url="http://127.0.0.1:8611/")])

    monkeypatch.setattr(cli_mod, "_build_source_factory", lambda _s, _sl, _r: _stub_cm)

    # 1. Test --no-scheduler via mocked run_dashboard that mounts TestClient and tests 409/202.
    observed_triggers: list[tuple[int, int]] = []

    def _fake_run_dashboard_no_sched(
        settings: Settings,
        session_factory: sessionmaker[Session],
        run_trigger: Callable[[], TriggerOutcome],
        *,
        allow_container: bool | None = None,
    ) -> None:
        _ = allow_container
        app = create_dashboard_app(settings, session_factory, run_trigger)
        headers = {
            "HX-Request": "true",
            "Origin": "http://127.0.0.1",
            "Sec-Fetch-Site": "same-origin",
        }
        with TestClient(app, base_url="http://127.0.0.1") as client:
            assert client.get("/healthz").status_code == 200
            with RunLock(settings.data_dir / "run.lock"):
                busy_resp = client.post("/runs/trigger", headers=headers)
            ok_resp = client.post("/runs/trigger", headers=headers)
            observed_triggers.append((busy_resp.status_code, ok_resp.status_code))

    monkeypatch.setattr(cli_mod, "run_dashboard", _fake_run_dashboard_no_sched)
    assert cli_mod.main(["serve", "--no-scheduler"]) == 0
    assert observed_triggers == [(409, 202)]

    # 2. Test serve with scheduler enabled (smoke with stub job; verify scheduler starts & stops).
    sched_ran = threading.Event()
    sched_stopped_instances: list[bool] = []
    real_scheduler_cls = cli_mod.IntervalScheduler

    class _ObservedScheduler(real_scheduler_cls):
        def stop(self, timeout: float = 5.0) -> None:
            super().stop(timeout=timeout)
            sched_stopped_instances.append(True)

    def _counting_source_factory(
        _s: Settings,
        _sl: Callable[[float], None],
        _r: random.Random,
    ) -> Callable[[], AbstractContextManager[PageSource]]:
        @contextmanager
        def _cm() -> Iterator[PageSource]:
            sched_ran.set()
            yield _StubSource([RenderedPage(html=ok_html, final_url="http://127.0.0.1:8611/")])

        return _cm

    monkeypatch.setattr(cli_mod, "IntervalScheduler", _ObservedScheduler)
    monkeypatch.setattr(cli_mod, "_build_source_factory", _counting_source_factory)

    def _fake_run_dashboard_wait(
        settings: Settings,
        session_factory: sessionmaker[Session],
        run_trigger: Callable[[], TriggerOutcome],
        *,
        allow_container: bool | None = None,
    ) -> None:
        _ = (settings, session_factory, run_trigger, allow_container)
        assert sched_ran.wait(timeout=5.0)

    monkeypatch.setattr(cli_mod, "run_dashboard", _fake_run_dashboard_wait)
    assert cli_mod.main(["serve", "--interval-seconds", "15"]) == 0
    assert sched_stopped_instances == [True]

    # 3. Invalid --interval-seconds < 10 -> exit 2.
    assert cli_mod.main(["serve", "--interval-seconds", "5"]) == 2

    # 4. Non-loopback dashboard host without container flag -> exit 2 (scheduler never started).
    monkeypatch.setenv("SCRAPER_DASHBOARD_HOST", "0.0.0.0")
    assert cli_mod.main(["serve", "--no-scheduler"]) == 2


def test_cli_serve_runs_shipped_run_dashboard_with_uvicorn_redaction(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import uvicorn

    _base_env(monkeypatch, tmp_path)
    _mock_robots_client(monkeypatch)
    secret = "synth-serve-uvicorn-token-555"
    monkeypatch.setenv("SCRAPER_CHAT_BASE_URL", "http://127.0.0.1:8612")
    monkeypatch.setenv("SCRAPER_CHAT_BOT_TOKEN", secret)
    monkeypatch.setenv("SCRAPER_CHAT_ID", "101")

    uv_logger = logging.getLogger("uvicorn.error")

    def _mock_uvicorn_run(self: uvicorn.Server, sockets: object = None) -> None:
        _ = (self, sockets)
        try:
            raise RuntimeError(f"boom /bot{secret}/sendMessage")
        except RuntimeError:
            uv_logger.exception("request failed at /bot%s/sendMessage", secret)

    monkeypatch.setattr(uvicorn.Server, "run", _mock_uvicorn_run)
    assert cli_mod.main(["serve", "--no-scheduler"]) == 0

    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "/bot[REDACTED]/sendMessage" in combined
    assert secret not in combined


def test_cli_run_once_robots_disallow_never_launches_playwright(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import shop_scraper.scraper.playwright_source as pw_mod

    _base_env(monkeypatch, tmp_path)
    _mock_robots_client(monkeypatch, body="User-agent: *\nDisallow: /\n")

    def _forbid_playwright() -> object:
        raise AssertionError("sync_playwright must not be called when robots disallows")

    monkeypatch.setattr(pw_mod, "sync_playwright", _forbid_playwright)

    assert cli_mod.main(["run-once"]) == 1
    out = capsys.readouterr().out
    assert "status=failed" in out
    assert "error_code=robots_disallowed" in out


def test_cli_help_returns_zero(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli_mod.main(["--help"]) == 0
    help_text = capsys.readouterr().out
    for cmd in ("init-db", "shop", "chat", "export", "alerts", "run-once", "serve", "demo-offline"):
        assert cmd in help_text


def test_cli_export_returns_exit_3_when_lock_busy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _base_env(monkeypatch, tmp_path)
    assert cli_mod.main(["init-db"]) == 0
    capsys.readouterr()

    with RunLock(tmp_path / "data" / "run.lock"):
        assert cli_mod.main(["export"]) == 3

    err = capsys.readouterr().err
    assert "busy" in err.lower()


def test_cli_run_once_export_failed_exits_1_while_preserving_status(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _base_env(monkeypatch, tmp_path)
    _mock_robots_client(monkeypatch)
    (tmp_path / "exports").mkdir(parents=True, exist_ok=True)
    (tmp_path / "exports" / "observations.csv").write_text("bad,header\n1,2\n", encoding="utf-8")

    ok_html = render_catalogue(_two_products(), date(2026, 1, 1), complete=True)

    @contextmanager
    def _cm() -> Iterator[PageSource]:
        yield _StubSource([RenderedPage(html=ok_html, final_url="http://127.0.0.1:8611/")])

    monkeypatch.setattr(cli_mod, "_build_source_factory", lambda _s, _sl, _r: _cm)
    assert cli_mod.main(["run-once"]) == 1
    out = capsys.readouterr().out
    assert "status=success" in out
    assert "error_code=export_failed" in out


def test_cli_value_error_inside_run_exits_1_without_echoing_text(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _base_env(monkeypatch, tmp_path)
    _mock_robots_client(monkeypatch)

    secret_detail = "synth-internal-value-error-4242"

    def _boom_run_once(*_args: object, **_kwargs: object) -> object:
        raise ValueError(f"internal parse failure {secret_detail}")

    monkeypatch.setattr(cli_mod, "run_once", _boom_run_once)
    assert cli_mod.main(["run-once"]) == 1
    captured = capsys.readouterr()
    assert "unexpected ValueError" in captured.err
    assert secret_detail not in captured.out
    assert secret_detail not in captured.err
    assert "Traceback" not in captured.err


def test_cli_serve_sigterm_inprocess_runs_cleanup_and_restores_handler(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import signal

    import uvicorn

    _base_env(monkeypatch, tmp_path)
    _mock_robots_client(monkeypatch)
    ok_html = render_catalogue(_two_products(), date(2026, 1, 1), complete=True)

    @contextmanager
    def _stub_cm() -> Iterator[PageSource]:
        yield _StubSource([RenderedPage(html=ok_html, final_url="http://127.0.0.1:8611/")])

    monkeypatch.setattr(cli_mod, "_build_source_factory", lambda _s, _sl, _r: _stub_cm)

    stopped: list[bool] = []
    real_scheduler_cls = cli_mod.IntervalScheduler

    class _ObservedScheduler(real_scheduler_cls):
        def stop(self, timeout: float = 5.0) -> None:
            super().stop(timeout=timeout)
            stopped.append(True)

    monkeypatch.setattr(cli_mod, "IntervalScheduler", _ObservedScheduler)

    prev_handler = signal.getsignal(signal.SIGTERM)

    def _mock_run_raises_sigterm(self: uvicorn.Server, sockets: object = None) -> None:
        _ = (self, sockets)
        signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(uvicorn.Server, "run", _mock_run_raises_sigterm)
    assert cli_mod.main(["serve", "--interval-seconds", "15"]) == 0
    assert stopped == [True]
    assert signal.getsignal(signal.SIGTERM) == prev_handler


def test_cli_serve_sigterm_subprocess_exits_cleanly_with_code_0(tmp_path: Path) -> None:
    import os
    import signal
    import socket
    import subprocess
    import sys
    import time

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = int(probe.getsockname()[1])

    env = dict(os.environ)
    env.update(
        {
            "SCRAPER_DATABASE_URL": f"sqlite:///{tmp_path / 'serve.db'}",
            "SCRAPER_DATA_DIR": str(tmp_path / "data"),
            "SCRAPER_EXPORT_DIR": str(tmp_path / "exports"),
            "SCRAPER_DASHBOARD_HOST": "127.0.0.1",
            "SCRAPER_DASHBOARD_PORT": str(port),
        }
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", "shop_scraper", "serve", "--no-scheduler"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 8.0
        ready = False
        with httpx.Client(timeout=0.5) as client:
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                try:
                    resp = client.get(f"http://127.0.0.1:{port}/healthz")
                    if resp.status_code == 200:
                        ready = True
                        break
                except httpx.HTTPError:
                    time.sleep(0.05)
        assert ready, f"serve did not become ready (rc={proc.poll()}, err={proc.stderr})"

        proc.send_signal(signal.SIGTERM)
        exit_code = proc.wait(timeout=8.0)
        assert exit_code == 0, f"expected exit 0 on SIGTERM, got {exit_code}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()


def test_cli_demo_offline_refuses_non_empty_or_file_out_dir_with_exit_2(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    non_empty = tmp_path / "synth-nonempty-dir"
    non_empty.mkdir()
    (non_empty / "existing.txt").write_text("already here\n", encoding="utf-8")

    assert cli_mod.main(["demo-offline", "--out-dir", str(non_empty)]) == 2
    captured = capsys.readouterr()
    assert "demo output directory must be empty" in captured.err
    assert "Traceback" not in captured.err
    assert "synth-nonempty-dir" not in captured.err
    assert "synth-nonempty-dir" not in captured.out

    not_a_dir = tmp_path / "synth-file-target"
    not_a_dir.write_text("file\n", encoding="utf-8")
    assert cli_mod.main(["demo-offline", "--out-dir", str(not_a_dir)]) == 2
    captured2 = capsys.readouterr()
    assert "demo output directory must be a directory" in captured2.err
    assert "Traceback" not in captured2.err
    assert "synth-file-target" not in captured2.err
