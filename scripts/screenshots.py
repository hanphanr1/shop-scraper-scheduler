"""Capture deterministic 1280x800 dashboard and demo-shop screenshots (PLAN S10.1)."""

from __future__ import annotations

import argparse
import struct
import tempfile
from contextlib import ExitStack
from pathlib import Path
from typing import Final
from urllib.parse import urlparse, urlsplit, urlunsplit

from playwright.sync_api import Page, Route, sync_playwright
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from demo_shop.app import create_app as create_shop_app
from shop_scraper.config import Settings, ShopConfig
from shop_scraper.dashboard.app import create_app as create_dashboard_app
from shop_scraper.db.engine import make_engine, make_session_factory
from shop_scraper.db.models import Change, Observation, Product, Run
from shop_scraper.localserver import serve_in_thread
from shop_scraper.pipeline.demo import (
    DEMO_CATALOGUE_SIZE,
    DEMO_SEED,
    run_demo_offline,
)
from shop_scraper.schemas import ChangeKind, RunStatus, TriggerOutcome

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT_DIR: Final[Path] = REPO_ROOT / "docs" / "screenshots"
VIEWPORT_WIDTH: Final[int] = 1280
VIEWPORT_HEIGHT: Final[int] = 800
MAX_PNG_BYTES: Final[int] = 300 * 1024
CANONICAL_DEMO_SHOP_ORIGIN: Final[str] = "http://127.0.0.1:8611"
_PNG_MAGIC: Final[bytes] = b"\x89PNG\r\n\x1a\n"
_LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset({"127.0.0.1", "localhost"})


def _replace_loopback_origin(url: str, canonical_origin: str) -> str:
    """Replace an ephemeral loopback scheme://host:port with the canonical demo-shop origin."""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        return url
    target = urlsplit(canonical_origin)
    return urlunsplit((target.scheme, target.netloc, parsed.path, parsed.query, parsed.fragment))


def _normalize_demo_origin(
    session_factory: sessionmaker[Session],
    *,
    canonical_origin: str = CANONICAL_DEMO_SHOP_ORIGIN,
) -> None:
    """Rewrite ephemeral loopback demo-shop ports in the temporary screenshot DB."""
    with session_factory() as session:
        for run in session.scalars(select(Run)).all():
            run.target_url = _replace_loopback_origin(run.target_url, canonical_origin)
        for product in session.scalars(select(Product)).all():
            product.url = _replace_loopback_origin(product.url, canonical_origin)
        for obs in session.scalars(select(Observation)).all():
            obs.url = _replace_loopback_origin(obs.url, canonical_origin)
        session.commit()


def _select_featured_run_id(session_factory: sessionmaker[Session]) -> int:
    """Return the first partial run ID (shows rejects + changes), falling back to earliest run."""
    with session_factory() as session:
        partial_id = session.scalar(
            select(Run.id).where(Run.status == RunStatus.PARTIAL.value).order_by(Run.id.asc())
        )
        if partial_id is not None:
            return int(partial_id)
        first_id = session.scalar(select(Run.id).order_by(Run.id.asc()))
        if first_id is None:
            raise RuntimeError("offline demo database contains no runs")
        return int(first_id)


def _select_featured_product_id(session_factory: sessionmaker[Session]) -> str:
    """Return a deterministic active product with multiple price changes for a rich history view."""
    price_kinds = (ChangeKind.PRICE_DOWN.value, ChangeKind.PRICE_UP.value)
    with session_factory() as session:
        stmt = (
            select(Product.product_id)
            .join(Change, Change.product_id == Product.product_id)
            .where(Product.active.is_(True), Change.kind.in_(price_kinds))
            .group_by(Product.product_id)
            .order_by(func.count(Change.id).desc(), Product.product_id.asc())
            .limit(1)
        )
        product_id = session.scalar(stmt)
        if product_id is not None:
            return str(product_id)
        fallback = session.scalar(select(Product.product_id).order_by(Product.product_id.asc()))
        if fallback is None:
            raise RuntimeError("offline demo database contains no products")
        return str(fallback)


def _read_png_dimensions(data: bytes) -> tuple[int, int]:
    if len(data) < 24 or not data.startswith(_PNG_MAGIC) or data[12:16] != b"IHDR":
        raise RuntimeError("captured file is not a valid PNG")
    width, height = struct.unpack(">II", data[16:24])
    return int(width), int(height)


def _loopback_only_route(route: Route) -> None:
    host = (urlparse(route.request.url).hostname or "").lower()
    if host in _LOOPBACK_HOSTS:
        route.continue_()
    else:
        route.abort()


def _capture_page(
    page: Page,
    url: str,
    dest: Path,
    *,
    wait_selector: str,
) -> int:
    response = page.goto(url, wait_until="networkidle", timeout=15_000)
    if response is None or response.status != 200:
        status = None if response is None else response.status
        raise RuntimeError(f"unexpected HTTP status {status} for {dest.name}")
    page.wait_for_selector(wait_selector, state="visible", timeout=10_000)
    raw = page.screenshot(type="png", full_page=False)
    width, height = _read_png_dimensions(raw)
    if (width, height) != (VIEWPORT_WIDTH, VIEWPORT_HEIGHT):
        raise RuntimeError(
            f"{dest.name} dimensions {width}x{height} != {VIEWPORT_WIDTH}x{VIEWPORT_HEIGHT}"
        )
    if len(raw) >= MAX_PNG_BYTES:
        raise RuntimeError(f"{dest.name} is {len(raw)} bytes (limit: < {MAX_PNG_BYTES})")
    dest.write_bytes(raw)
    return len(raw)


def capture_screenshots(output_dir: Path = DEFAULT_OUTPUT_DIR) -> dict[str, int]:
    """Run the offline demo into a temp dir and capture 7 deterministic 1280x800 PNGs."""
    output_dir.mkdir(parents=True, exist_ok=True)
    sizes: dict[str, int] = {}

    with ExitStack() as stack:
        tmp_root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ss-shots-")))
        demo_dir = tmp_root / "demo"
        run_demo_offline(out_dir=demo_dir)

        db_path = demo_dir / "demo.db"
        engine = make_engine(f"sqlite:///{db_path}")
        stack.callback(engine.dispose)
        session_factory = make_session_factory(engine)
        _normalize_demo_origin(session_factory)

        run_id = _select_featured_run_id(session_factory)
        product_id = _select_featured_product_id(session_factory)

        dash_settings = Settings(
            database_url=f"sqlite:///{db_path}",
            data_dir=demo_dir / "data",
            export_dir=demo_dir / "exports",
            dashboard_allowed_hosts=("127.0.0.1", "localhost"),
        )
        dash_app = create_dashboard_app(
            dash_settings,
            session_factory,
            lambda: TriggerOutcome.STARTED,
        )
        shop_cfg = ShopConfig(
            host="127.0.0.1",
            seed=DEMO_SEED,
            catalogue_size=DEMO_CATALOGUE_SIZE,
            clock="fixed",
            day=5,
        )
        shop_app = create_shop_app(shop_cfg, allow_container=False)

        dash_url = stack.enter_context(serve_in_thread(dash_app, host="127.0.0.1", port=0))
        shop_url = stack.enter_context(serve_in_thread(shop_app, host="127.0.0.1", port=0))

        targets: tuple[tuple[str, str, str], ...] = (
            ("runs.png", f"{dash_url}/runs", "#runs-list table"),
            ("run-detail.png", f"{dash_url}/runs/{run_id}", "main.page h1"),
            ("products.png", f"{dash_url}/products", "#products-list table"),
            ("product-detail.png", f"{dash_url}/products/{product_id}", "main.page h1"),
            ("changes.png", f"{dash_url}/changes", "#changes-list table"),
            ("alerts.png", f"{dash_url}/alerts", "#alerts-list table"),
            ("demo-shop.png", f"{shop_url}/", "article.product-card"),
        )

        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        context = browser.new_context(
            viewport={"width": VIEWPORT_WIDTH, "height": VIEWPORT_HEIGHT},
            device_scale_factor=1,
            reduced_motion="reduce",
        )
        stack.callback(context.close)
        context.route("**/*", _loopback_only_route)

        page = context.new_page()
        console_errors: list[str] = []
        page_errors: list[str] = []
        page.on(
            "console",
            lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
        )
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        for filename, url, selector in targets:
            sizes[filename] = _capture_page(
                page,
                url,
                output_dir / filename,
                wait_selector=selector,
            )

        if console_errors or page_errors:
            raise RuntimeError(
                f"browser errors during screenshot capture: "
                f"console={console_errors!r} page={page_errors!r}"
            )

    return sizes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Capture deterministic dashboard and demo-shop screenshots.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Destination directory for PNG files (default: docs/screenshots)",
    )
    args = parser.parse_args(argv)
    sizes = capture_screenshots(args.output_dir)
    for name, size in sizes.items():
        print(f"captured {name} ({size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
