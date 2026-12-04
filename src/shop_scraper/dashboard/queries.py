"""Read-only queries for dashboard pages."""

from __future__ import annotations

import math
from dataclasses import dataclass

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from shop_scraper.dashboard.params import ParsedQuery, escape_like
from shop_scraper.dashboard.present import (
    format_bp,
    format_day,
    format_minor,
    format_ts,
    status_label,
)
from shop_scraper.dashboard.sanitize import sanitize_text, sanitize_url
from shop_scraper.dashboard.sparkline import sparkline_points
from shop_scraper.db.models import Alert, Change, Observation, Product, Reject, Run

SPARKLINE_WIDTH = 120
SPARKLINE_HEIGHT = 32


@dataclass(frozen=True, slots=True)
class RunRow:
    id: int
    status: str
    status_label: str
    trigger: str
    obs_day: str
    started_at: str
    finished_at: str
    attempts: int
    items_seen: int
    items_valid: int
    observations_inserted: int
    rejects_count: int
    changes_count: int
    alerts_enqueued: int
    error_code: str
    error_message: str
    target_url: str


@dataclass(frozen=True, slots=True)
class RejectRow:
    id: int
    product_id: str
    reason: str
    detail: str


@dataclass(frozen=True, slots=True)
class ChangeRow:
    id: int
    run_id: int
    product_id: str
    title: str
    obs_day: str
    kind: str
    old_price: str
    new_price: str
    pct_change: str
    old_stock: str
    new_stock: str


@dataclass(frozen=True, slots=True)
class RunDetail:
    run: RunRow
    rejects: list[RejectRow]
    changes: list[ChangeRow]


@dataclass(frozen=True, slots=True)
class ProductRow:
    product_id: str
    title: str
    brand: str
    price: str
    currency: str
    stock: str
    active_label: str
    url: str
    sparkline: str
    last_seen_day: str


@dataclass(frozen=True, slots=True)
class HistoryRow:
    obs_day: str
    price: str
    currency: str
    stock: str
    run_id: int


@dataclass(frozen=True, slots=True)
class ProductDetail:
    product: ProductRow
    history: list[HistoryRow]


@dataclass(frozen=True, slots=True)
class AlertRow:
    id: int
    status: str
    attempts: int
    last_error: str
    product_id: str
    title: str
    kind: str
    obs_day: str
    change_id: int


def list_runs(
    session: Session,
    parsed: ParsedQuery,
    extra_secrets: tuple[str, ...],
) -> tuple[list[RunRow], int]:
    filters = _run_filters(parsed)
    total = int(session.scalar(select(func.count()).select_from(Run).where(*filters)) or 0)
    stmt = (
        select(Run)
        .where(*filters)
        .order_by(Run.started_at.desc(), Run.id.desc())
        .offset((parsed.page - 1) * parsed.per_page)
        .limit(parsed.per_page)
    )
    rows = [run_row(run, extra_secrets) for run in session.scalars(stmt)]
    return rows, total


def get_run_detail(
    session: Session,
    run_id: int,
    extra_secrets: tuple[str, ...],
) -> RunDetail | None:
    run = session.get(Run, run_id)
    if run is None:
        return None
    rejects = session.scalars(
        select(Reject).where(Reject.run_id == run_id).order_by(Reject.id)
    ).all()
    change_rows = session.execute(
        select(Change, Product.title)
        .join(Product, Product.product_id == Change.product_id)
        .where(Change.run_id == run_id)
        .order_by(Change.id)
    ).all()
    return RunDetail(
        run=run_row(run, extra_secrets),
        rejects=[
            RejectRow(
                id=item.id,
                product_id=item.product_id or "",
                reason=item.reason,
                detail=sanitize_text(item.detail, extra_secrets),
            )
            for item in rejects
        ],
        changes=[_change_row(change, title, extra_secrets) for change, title in change_rows],
    )


def list_products(
    session: Session,
    parsed: ParsedQuery,
    extra_secrets: tuple[str, ...],
) -> tuple[list[ProductRow], int]:
    filters = _product_filters(parsed)
    total = int(session.scalar(select(func.count()).select_from(Product).where(*filters)) or 0)
    stmt = (
        select(Product)
        .where(*filters)
        .order_by(Product.product_id.asc())
        .offset((parsed.page - 1) * parsed.per_page)
        .limit(parsed.per_page)
    )
    products = list(session.scalars(stmt))
    prices = _prices_by_product(session, [item.product_id for item in products])
    rows = [_product_row(item, prices.get(item.product_id, []), extra_secrets) for item in products]
    return rows, total


def get_product_detail(
    session: Session,
    product_id: str,
    extra_secrets: tuple[str, ...],
) -> ProductDetail | None:
    product = session.get(Product, product_id)
    if product is None:
        return None
    observations = list(
        session.scalars(
            select(Observation)
            .where(Observation.product_id == product_id)
            .order_by(Observation.obs_day.asc(), Observation.id.asc())
        )
    )
    history = [
        HistoryRow(
            obs_day=format_day(item.obs_day),
            price=format_minor(item.price_minor),
            currency=item.currency,
            stock=item.stock,
            run_id=item.run_id,
        )
        for item in reversed(observations)
    ]
    return ProductDetail(
        product=_product_row(
            product,
            [item.price_minor for item in observations],
            extra_secrets,
        ),
        history=history,
    )


def list_changes(
    session: Session,
    parsed: ParsedQuery,
    extra_secrets: tuple[str, ...],
) -> tuple[list[ChangeRow], int]:
    filters = _change_filters(parsed)
    joined = select(Change, Product.title).join(Product, Product.product_id == Change.product_id)
    total = int(
        session.scalar(
            select(func.count())
            .select_from(Change)
            .join(Product, Product.product_id == Change.product_id)
            .where(*filters)
        )
        or 0
    )
    rows = session.execute(
        joined.where(*filters)
        .order_by(Change.obs_day.desc(), Change.id.desc())
        .offset((parsed.page - 1) * parsed.per_page)
        .limit(parsed.per_page)
    ).all()
    return [_change_row(change, title, extra_secrets) for change, title in rows], total


def list_alerts(
    session: Session,
    parsed: ParsedQuery,
    extra_secrets: tuple[str, ...],
) -> tuple[list[AlertRow], int]:
    filters: list[ColumnElement[bool]] = []
    if parsed.status:
        filters.append(Alert.status == parsed.status)
    total = int(
        session.scalar(
            select(func.count())
            .select_from(Alert)
            .join(Change, Change.id == Alert.change_id)
            .where(*filters)
        )
        or 0
    )
    rows = session.execute(
        select(Alert, Change, Product.title)
        .join(Change, Change.id == Alert.change_id)
        .join(Product, Product.product_id == Change.product_id)
        .where(*filters)
        .order_by(Alert.id.desc())
        .offset((parsed.page - 1) * parsed.per_page)
        .limit(parsed.per_page)
    ).all()
    rendered = [
        AlertRow(
            id=alert.id,
            status=alert.status,
            attempts=alert.attempts,
            last_error=sanitize_text(alert.last_error, extra_secrets),
            product_id=change.product_id,
            title=sanitize_text(title, extra_secrets),
            kind=change.kind,
            obs_day=format_day(change.obs_day),
            change_id=change.id,
        )
        for alert, change, title in rows
    ]
    return rendered, total


def page_count(total: int, per_page: int) -> int:
    if per_page <= 0:
        return 1
    return max(1, math.ceil(total / per_page))


def run_row(run: Run, extra_secrets: tuple[str, ...]) -> RunRow:
    return RunRow(
        id=run.id,
        status=run.status,
        status_label=status_label(run.status),
        trigger=run.trigger,
        obs_day=format_day(run.obs_day),
        started_at=format_ts(run.started_at),
        finished_at=format_ts(run.finished_at),
        attempts=run.attempts,
        items_seen=run.items_seen,
        items_valid=run.items_valid,
        observations_inserted=run.observations_inserted,
        rejects_count=run.rejects_count,
        changes_count=run.changes_count,
        alerts_enqueued=run.alerts_enqueued,
        error_code=sanitize_text(run.error_code, extra_secrets),
        error_message=sanitize_text(run.error_message, extra_secrets),
        target_url=sanitize_url(run.target_url, extra_secrets),
    )


def _change_row(change: Change, title: str | None, extra_secrets: tuple[str, ...]) -> ChangeRow:
    return ChangeRow(
        id=change.id,
        run_id=change.run_id,
        product_id=change.product_id,
        title=sanitize_text(title, extra_secrets),
        obs_day=format_day(change.obs_day),
        kind=change.kind,
        old_price=format_minor(change.old_price_minor),
        new_price=format_minor(change.new_price_minor),
        pct_change=format_bp(change.pct_change_bp),
        old_stock=change.old_stock or "",
        new_stock=change.new_stock or "",
    )


def _change_filters(parsed: ParsedQuery) -> list[ColumnElement[bool]]:
    filters: list[ColumnElement[bool]] = []
    if parsed.kind:
        filters.append(Change.kind == parsed.kind)
    if parsed.product_id:
        filters.append(Change.product_id == parsed.product_id)
    if parsed.from_day is not None:
        filters.append(Change.obs_day >= parsed.from_day)
    if parsed.to_day is not None:
        filters.append(Change.obs_day <= parsed.to_day)
    if parsed.q:
        pattern = f"%{escape_like(parsed.q)}%"
        filters.append(Product.title.ilike(pattern, escape="\\"))
    return filters


def _product_filters(parsed: ParsedQuery) -> list[ColumnElement[bool]]:
    filters: list[ColumnElement[bool]] = []
    if parsed.active == "true":
        filters.append(Product.active.is_(True))
    elif parsed.active == "false":
        filters.append(Product.active.is_(False))
    if parsed.q:
        pattern = f"%{escape_like(parsed.q)}%"
        filters.append(
            or_(
                Product.title.ilike(pattern, escape="\\"),
                Product.brand.ilike(pattern, escape="\\"),
            )
        )
    return filters


def _prices_by_product(session: Session, product_ids: list[str]) -> dict[str, list[int]]:
    grouped: dict[str, list[int]] = {product_id: [] for product_id in product_ids}
    if not product_ids:
        return grouped
    rows = session.execute(
        select(Observation.product_id, Observation.price_minor)
        .where(Observation.product_id.in_(product_ids))
        .order_by(Observation.product_id, Observation.obs_day, Observation.id)
    )
    for product_id, price_minor in rows:
        grouped.setdefault(str(product_id), []).append(int(price_minor))
    return grouped


def _product_row(
    product: Product,
    prices: list[int],
    extra_secrets: tuple[str, ...],
) -> ProductRow:
    return ProductRow(
        product_id=product.product_id,
        title=sanitize_text(product.title, extra_secrets),
        brand=sanitize_text(product.brand, extra_secrets),
        price=format_minor(product.latest_price_minor),
        currency=product.currency,
        stock=product.latest_stock,
        active_label="Yes" if product.active else "No",
        url=sanitize_url(product.url, extra_secrets),
        sparkline=sparkline_points(prices, SPARKLINE_WIDTH, SPARKLINE_HEIGHT),
        last_seen_day=format_day(product.last_seen_day),
    )


def _run_filters(parsed: ParsedQuery) -> list[ColumnElement[bool]]:
    filters: list[ColumnElement[bool]] = []
    if parsed.status:
        filters.append(Run.status == parsed.status)
    if parsed.trigger:
        filters.append(Run.trigger == parsed.trigger)
    if parsed.from_day is not None:
        filters.append(Run.obs_day >= parsed.from_day)
    if parsed.to_day is not None:
        filters.append(Run.obs_day <= parsed.to_day)
    if parsed.q:
        pattern = f"%{escape_like(parsed.q)}%"
        filters.append(
            or_(
                Run.error_code.ilike(pattern, escape="\\"),
                Run.error_message.ilike(pattern, escape="\\"),
            )
        )
    return filters
