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
from shop_scraper.db.models import Change, Product, Reject, Run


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
        changes=[
            ChangeRow(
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
            for change, title in change_rows
        ],
    )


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
