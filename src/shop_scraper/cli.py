"""Command-line interface for shop-scraper-scheduler."""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import random
import signal
import sys
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, ExitStack
from pathlib import Path
from types import FrameType
from typing import Any, Final

import httpx
from pydantic import ValidationError
from sqlalchemy import Engine
from sqlalchemy.exc import ArgumentError, NoSuchModuleError

from demo_shop.app import create_app as create_shop_app
from demo_shop.app import run_shop, validate_bind_host
from mock_chat.app import run_server as run_chat_server
from shop_scraper.alerts.client import ChatClient
from shop_scraper.alerts.dispatch import requeue_dead
from shop_scraper.clock import SystemClock
from shop_scraper.config import (
    ConfigError,
    Settings,
    ShopConfig,
    load_settings,
    load_shop_config,
)
from shop_scraper.dashboard.app import run_dashboard
from shop_scraper.db.engine import init_db, make_engine, make_session_factory
from shop_scraper.export.csv_export import ExportError, export_all
from shop_scraper.localserver import serve_in_thread
from shop_scraper.logging_setup import configure_logging
from shop_scraper.netguard import require_loopback_bind
from shop_scraper.pipeline.demo import DemoConfigError, render_summary, run_demo_offline
from shop_scraper.pipeline.lock import RunLock, RunLockBusy
from shop_scraper.pipeline.run import (
    PipelineDeps,
    RunSummary,
    dispatch_alerts_committed,
    extract_extra_secrets,
    make_run_trigger,
    run_once,
    sanitize_pipeline_error,
)
from shop_scraper.pipeline.scheduler import IntervalScheduler
from shop_scraper.schemas import RunStatus, RunTrigger
from shop_scraper.scraper.playwright_source import PlaywrightSource
from shop_scraper.scraper.robots import RobotsGate
from shop_scraper.scraper.source import PageSource

EXIT_SUCCESS: Final[int] = 0
EXIT_FAILED: Final[int] = 1
EXIT_CONFIG_ERROR: Final[int] = 2
EXIT_LOCK_BUSY: Final[int] = 3
EXIT_PARTIAL: Final[int] = 4

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)


def _load_settings_with_overrides(**overrides: Any) -> Settings:
    if not overrides:
        return load_settings()
    try:
        return Settings(**overrides)
    except ValidationError as exc:
        raise ConfigError.from_validation_error(exc) from None


def _load_shop_config_with_overrides(**overrides: Any) -> ShopConfig:
    if not overrides:
        return load_shop_config()
    try:
        return ShopConfig(**overrides)
    except ValidationError as exc:
        raise ConfigError.from_validation_error(exc) from None


def _build_robots_client(settings: Settings) -> httpx.Client:
    return httpx.Client(timeout=settings.robots_timeout_seconds)


def _build_chat_http_client(settings: Settings) -> httpx.Client:
    return httpx.Client(timeout=settings.alert_timeout_seconds)


def _build_source_factory(
    settings: Settings,
    sleep: Callable[[float], None],
    rng: random.Random,
) -> Callable[[], AbstractContextManager[PageSource]]:
    return lambda: PlaywrightSource(settings, sleep=sleep, rng=rng)


def _config_error(loc: tuple[str, ...], msg: str) -> ConfigError:
    return ConfigError([{"loc": loc, "type": "value_error", "msg": msg}])


def _make_engine_or_config_error(url: str) -> Engine:
    try:
        return make_engine(url)
    except (ArgumentError, NoSuchModuleError):
        raise _config_error(("database_url",), "invalid database URL") from None


def _require_bind_or_config_error(
    host: str,
    *,
    allow_container: bool | None = None,
    use_shop_env: bool = False,
) -> str:
    try:
        if use_shop_env:
            return validate_bind_host(host, allow_container=allow_container)
        return require_loopback_bind(host, allow_container=bool(allow_container))
    except ValueError as exc:
        raise _config_error(("host",), str(exc)) from None


def _build_chat_client(settings: Settings, stack: ExitStack) -> ChatClient | None:
    """Create a validated ChatClient when alerts are enabled, or None when disabled."""
    if not settings.alerts_enabled:
        return None
    assert settings.chat_base_url is not None
    assert settings.chat_bot_token is not None
    assert settings.chat_id is not None
    http = stack.enter_context(_build_chat_http_client(settings))
    try:
        return ChatClient(
            http,
            base_url=settings.chat_base_url,
            token=settings.chat_bot_token,
            chat_id=settings.chat_id,
            timeout=settings.alert_timeout_seconds,
            allowed_hosts=settings.allowed_chat_hosts,
        )
    except ValueError as exc:
        raise _config_error(("chat",), str(exc)) from None


def _print_err(message: str, settings: Settings | None = None) -> None:
    safe = sanitize_pipeline_error(message, settings)
    env_token = os.environ.get("SCRAPER_CHAT_BOT_TOKEN", "").strip()
    if env_token:
        safe = safe.replace(env_token, "[REDACTED]")
    print(f"error: {safe}", file=sys.stderr)


def _format_run_summary_line(summary: RunSummary) -> str:
    day = summary.obs_day.isoformat() if summary.obs_day is not None else "none"
    parts = [
        f"run_id={summary.run_id}",
        f"trigger={summary.trigger.value}",
        f"status={summary.status.value}",
        f"obs_day={day}",
        f"attempts={summary.attempts}",
        f"valid={summary.items_valid}",
        f"inserted={summary.observations_inserted}",
        f"rejects={summary.rejects_count}",
        f"changes={summary.changes_count}",
        f"alerts_enqueued={summary.alerts_enqueued}",
        f"alerts_sent={summary.alerts_sent}",
    ]
    if summary.error_code is not None:
        parts.append(f"error_code={summary.error_code}")
    return " ".join(parts)


def _exit_code_for_summary(summary: RunSummary) -> int:
    if summary.error_code == "export_failed":
        return EXIT_FAILED
    if summary.status == RunStatus.SUCCESS:
        return EXIT_SUCCESS
    if summary.status == RunStatus.PARTIAL:
        return EXIT_PARTIAL
    return EXIT_FAILED


def _cmd_init_db(_args: argparse.Namespace) -> int:
    settings = load_settings()
    configure_logging(settings.log_level, extra_secrets=extract_extra_secrets(settings))
    engine = _make_engine_or_config_error(settings.database_url)
    try:
        init_db(engine)
    finally:
        engine.dispose()
    print("database initialized")
    return EXIT_SUCCESS


def _cmd_shop(args: argparse.Namespace) -> int:
    overrides: dict[str, Any] = {}
    if args.host is not None:
        overrides["host"] = args.host
    if args.port is not None:
        overrides["port"] = args.port
    shop_cfg = _load_shop_config_with_overrides(**overrides)
    _require_bind_or_config_error(shop_cfg.host, use_shop_env=True)
    run_shop(shop_cfg)
    return EXIT_SUCCESS


def _cmd_chat(args: argparse.Namespace) -> int:
    overrides: dict[str, Any] = {}
    if args.host is not None:
        overrides["chat_host"] = args.host
    if args.port is not None:
        overrides["chat_port"] = args.port
    settings = _load_settings_with_overrides(**overrides)
    configure_logging(settings.log_level, extra_secrets=extract_extra_secrets(settings))
    _require_bind_or_config_error(
        settings.chat_host,
        allow_container=settings.allow_container_bind,
    )
    if settings.chat_bot_token is None or not settings.chat_bot_token.get_secret_value().strip():
        _print_err("SCRAPER_CHAT_BOT_TOKEN must be set to run the mock chat server", settings)
        return EXIT_CONFIG_ERROR
    run_chat_server(
        settings.chat_bot_token.get_secret_value(),
        host=settings.chat_host,
        port=settings.chat_port,
        allow_container=settings.allow_container_bind,
    )
    return EXIT_SUCCESS


def _cmd_export(args: argparse.Namespace) -> int:
    settings = load_settings()
    configure_logging(settings.log_level, extra_secrets=extract_extra_secrets(settings))
    out_dir = Path(args.out_dir) if args.out_dir is not None else settings.export_dir
    engine = _make_engine_or_config_error(settings.database_url)
    try:
        init_db(engine)
        session_factory = make_session_factory(engine)
        lock = RunLock(settings.data_dir / "run.lock")
        with lock, session_factory() as session:
            stats = export_all(session, out_dir)
    except RunLockBusy:
        _print_err("run lock busy", settings)
        return EXIT_LOCK_BUSY
    except ExportError as exc:
        _print_err(f"export failed: {exc}", settings)
        return EXIT_FAILED
    finally:
        engine.dispose()
    print(
        f"observations_appended={stats.observations_appended} "
        f"changes_appended={stats.changes_appended} "
        f"latest_rows={stats.latest_rows}"
    )
    return EXIT_SUCCESS


def _cmd_alerts_dispatch(_args: argparse.Namespace) -> int:
    settings = load_settings()
    configure_logging(settings.log_level, extra_secrets=extract_extra_secrets(settings))
    if not settings.alerts_enabled:
        print("alerts are disabled")
        return EXIT_SUCCESS

    with ExitStack() as stack:
        chat_client = _build_chat_client(settings, stack)
        assert chat_client is not None
        engine = _make_engine_or_config_error(settings.database_url)
        stack.callback(engine.dispose)
        init_db(engine)
        session_factory = make_session_factory(engine)
        clock = SystemClock()
        rng = random.Random()
        lock = RunLock(settings.data_dir / "run.lock")
        try:
            with lock, session_factory() as session:
                stats = dispatch_alerts_committed(
                    session,
                    chat_client,
                    settings,
                    clock,
                    rng,
                    sleep=time.sleep,
                )
        except RunLockBusy:
            _print_err("run lock busy", settings)
            return EXIT_LOCK_BUSY
    print(
        f"attempted={stats.attempted} sent={stats.sent} "
        f"retried={stats.retried} dead={stats.dead} pending={stats.pending}"
    )
    return EXIT_SUCCESS


def _cmd_alerts_requeue_dead(_args: argparse.Namespace) -> int:
    settings = load_settings()
    configure_logging(settings.log_level, extra_secrets=extract_extra_secrets(settings))
    engine = _make_engine_or_config_error(settings.database_url)
    try:
        init_db(engine)
        session_factory = make_session_factory(engine)
        lock = RunLock(settings.data_dir / "run.lock")
        with lock, session_factory() as session:
            count = requeue_dead(session, SystemClock())
            session.commit()
    except RunLockBusy:
        _print_err("run lock busy", settings)
        return EXIT_LOCK_BUSY
    finally:
        engine.dispose()
    print(f"requeued={count}")
    return EXIT_SUCCESS


def _cmd_run_once(args: argparse.Namespace) -> int:
    trigger = RunTrigger(args.trigger)
    with ExitStack() as stack:
        if args.with_demo_shop:
            shop_cfg = _load_shop_config_with_overrides(host="127.0.0.1")
            shop_app = create_shop_app(shop_cfg, allow_container=False)
            shop_url = stack.enter_context(serve_in_thread(shop_app, host="127.0.0.1", port=0))
            settings = _load_settings_with_overrides(
                target_url=f"{shop_url}/",
                allowed_target_hosts=("127.0.0.1",),
            )
        else:
            settings = load_settings()

        configure_logging(settings.log_level, extra_secrets=extract_extra_secrets(settings))
        chat_client = _build_chat_client(settings, stack)
        robots_http = stack.enter_context(_build_robots_client(settings))
        robots = RobotsGate(
            robots_http,
            settings.user_agent,
            timeout=settings.robots_timeout_seconds,
        )

        engine = _make_engine_or_config_error(settings.database_url)
        stack.callback(engine.dispose)
        init_db(engine)
        session_factory = make_session_factory(engine)

        rng = random.Random()
        deps = PipelineDeps(
            settings=settings,
            session_factory=session_factory,
            source_factory=_build_source_factory(settings, time.sleep, rng),
            robots=robots,
            chat_client=chat_client,
            clock=SystemClock(),
            sleep=time.sleep,
            rng=rng,
        )
        try:
            summary = run_once(deps, trigger)
        except RunLockBusy:
            _print_err("run lock busy", settings)
            return EXIT_LOCK_BUSY

    print(_format_run_summary_line(summary))
    return _exit_code_for_summary(summary)


def _cmd_serve(args: argparse.Namespace) -> int:
    overrides: dict[str, Any] = {}
    if args.interval_seconds is not None:
        overrides["interval_seconds"] = args.interval_seconds
    settings = _load_settings_with_overrides(**overrides)
    configure_logging(settings.log_level, extra_secrets=extract_extra_secrets(settings))

    # Validate bind host before allocating DB/scheduler resources.
    _require_bind_or_config_error(
        settings.dashboard_host,
        allow_container=settings.allow_container_bind,
    )

    with ExitStack() as stack:
        chat_client = _build_chat_client(settings, stack)
        robots_http = stack.enter_context(_build_robots_client(settings))
        robots = RobotsGate(
            robots_http,
            settings.user_agent,
            timeout=settings.robots_timeout_seconds,
        )

        engine = _make_engine_or_config_error(settings.database_url)
        stack.callback(engine.dispose)
        init_db(engine)
        session_factory = make_session_factory(engine)

        rng = random.Random()
        deps = PipelineDeps(
            settings=settings,
            session_factory=session_factory,
            source_factory=_build_source_factory(settings, time.sleep, rng),
            robots=robots,
            chat_client=chat_client,
            clock=SystemClock(),
            sleep=time.sleep,
            rng=rng,
        )
        run_trigger = make_run_trigger(deps)

        scheduler: IntervalScheduler | None = None
        if not args.no_scheduler:
            scheduler = IntervalScheduler(
                interval=float(settings.interval_seconds),
                job=lambda: run_once(deps, RunTrigger.SCHEDULER),
                run_on_start=True,
            )
            scheduler.start()

        def _handle_sigterm(_signum: int, _frame: FrameType | None) -> None:
            raise KeyboardInterrupt

        is_main_thread = threading.current_thread() is threading.main_thread()
        prev_sigterm = signal.getsignal(signal.SIGTERM) if is_main_thread else None
        if is_main_thread:
            signal.signal(signal.SIGTERM, _handle_sigterm)
        try:
            with contextlib.suppress(KeyboardInterrupt):
                run_dashboard(
                    settings,
                    session_factory,
                    run_trigger,
                    allow_container=settings.allow_container_bind,
                )
        finally:
            if is_main_thread and prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)
            # stop() and wait_idle() wait up to 5 s for an in-flight run; if a long scrape
            # is still running on its daemon thread when shutdown returns, the next run's
            # startup recovery closes any leftover 'running' row as failed/interrupted.
            if scheduler is not None:
                scheduler.stop()
            run_trigger.wait_idle(timeout=5.0)

    return EXIT_SUCCESS


def _cmd_demo_offline(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir) if args.out_dir is not None else None
    try:
        summary = run_demo_offline(out_dir=out_dir)
    except DemoConfigError as exc:
        raise _config_error(("out_dir",), str(exc)) from None
    print(render_summary(summary))
    return EXIT_SUCCESS


def build_parser() -> argparse.ArgumentParser:
    """Construct the top-level CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="shop-scraper",
        description="Polite scheduled web data extraction pipeline for the self-hosted demo shop.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    init_p = sub.add_parser("init-db", help="Initialize database tables")
    init_p.set_defaults(handler=_cmd_init_db)

    shop_p = sub.add_parser("shop", help="Run the bundled self-hosted demo shop")
    shop_p.add_argument("--host", default=None, help="Bind host (loopback by default)")
    shop_p.add_argument("--port", type=int, default=None, help="Bind port (default SHOP_PORT)")
    shop_p.set_defaults(handler=_cmd_shop)

    chat_p = sub.add_parser("chat", help="Run the self-hosted mock chat API")
    chat_p.add_argument("--host", default=None, help="Bind host (loopback by default)")
    chat_p.add_argument("--port", type=int, default=None, help="Bind port (default 8612)")
    chat_p.set_defaults(handler=_cmd_chat)

    export_p = sub.add_parser("export", help="Export observations, changes, and latest prices CSVs")
    export_p.add_argument("--out-dir", default=None, help="Override export directory")
    export_p.set_defaults(handler=_cmd_export)

    alerts_p = sub.add_parser("alerts", help="Manage alert delivery")
    alerts_sub = alerts_p.add_subparsers(dest="alerts_command", required=True)
    dispatch_p = alerts_sub.add_parser("dispatch", help="Dispatch due pending alerts")
    dispatch_p.set_defaults(handler=_cmd_alerts_dispatch)
    requeue_p = alerts_sub.add_parser("requeue-dead", help="Reset dead alerts back to pending")
    requeue_p.set_defaults(handler=_cmd_alerts_requeue_dead)

    run_p = sub.add_parser("run-once", help="Execute a single scrape-store-export-alert run")
    run_p.add_argument(
        "--with-demo-shop",
        action="store_true",
        help="Start the bundled demo shop on a loopback ephemeral port and target it",
    )
    run_p.add_argument(
        "--trigger",
        choices=[entry.value for entry in RunTrigger],
        default=RunTrigger.CLI.value,
        help="Trigger label stored on the run row",
    )
    run_p.set_defaults(handler=_cmd_run_once)

    serve_p = sub.add_parser("serve", help="Run the dashboard and interval scheduler")
    serve_p.add_argument(
        "--interval-seconds",
        type=int,
        default=None,
        help="Override SCRAPER_INTERVAL_SECONDS (>= 10)",
    )
    serve_p.add_argument(
        "--no-scheduler",
        action="store_true",
        help="Serve the dashboard without starting the interval scheduler",
    )
    serve_p.set_defaults(handler=_cmd_serve)

    demo_p = sub.add_parser(
        "demo-offline",
        help="Run the self-contained 9-step offline demo scenario",
    )
    demo_p.add_argument(
        "--out-dir",
        default=None,
        help="Optional output directory for demo database and CSV exports",
    )
    demo_p.set_defaults(handler=_cmd_demo_offline)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments and execute the selected shop-scraper subcommand."""
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else EXIT_CONFIG_ERROR

    handler: Callable[[argparse.Namespace], int] = args.handler
    try:
        return handler(args)
    except ConfigError as exc:
        _print_err(str(exc))
        return EXIT_CONFIG_ERROR
    except Exception as exc:
        _LOGGER.error("unhandled CLI error type=%s", type(exc).__name__)
        _print_err(f"unexpected {type(exc).__name__}")
        return EXIT_FAILED
