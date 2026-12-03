"""Change detection for newly stored product observations."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from datetime import date
from typing import Any, TypeVar

from sqlalchemy import select
from sqlalchemy.orm import Session

from shop_scraper.clock import Clock
from shop_scraper.db.engine import insert_ignore
from shop_scraper.db.models import Change, Observation, Product, Run
from shop_scraper.schemas import ChangeKind, RunStatus, StockState

_BATCH_SIZE = 200
_AVAILABLE_STOCK: frozenset[str] = frozenset(
    {StockState.IN_STOCK.value, StockState.LOW_STOCK.value}
)
_T = TypeVar("_T")


def _chunks(items: Sequence[_T], size: int = _BATCH_SIZE) -> Iterator[Sequence[_T]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def compute_pct_change_bp(old_price_minor: int, new_price_minor: int) -> int:
    """Compute basis-point price change using exact ROUND_HALF_UP (away from zero)."""
    if old_price_minor <= 0:
        raise ValueError("old_price_minor must be positive")
    diff = new_price_minor - old_price_minor
    if diff == 0:
        return 0
    sign = 1 if diff > 0 else -1
    quotient, remainder = divmod(abs(diff) * 10_000, old_price_minor)
    if remainder * 2 >= old_price_minor:
        quotient += 1
    return sign * quotient


def _has_removal_in_range(
    session: Session,
    product_id: str,
    *,
    after_day: date | None = None,
    up_to_day: date | None = None,
) -> bool:
    stmt = select(Change.id).where(
        Change.product_id == product_id,
        Change.kind == ChangeKind.REMOVED_PRODUCT.value,
    )
    if after_day is not None:
        stmt = stmt.where(Change.obs_day > after_day)
    if up_to_day is not None:
        stmt = stmt.where(Change.obs_day <= up_to_day)
    return session.scalars(stmt.limit(1)).first() is not None


def detect_changes(
    session: Session,
    run: Run,
    inserted_ids: Sequence[int],
    *,
    complete: bool,
    clock: Clock,
) -> list[Change]:
    """Detect changes for newly inserted observations and update product state.

    When ``complete`` is True, active products with ``last_seen_day < D`` that were
    not observed on day ``D`` emit ``removed_product`` and are marked ``active = False``.
    """
    session.flush()
    if run.id is None:
        raise ValueError("run must be persisted with an id before detecting changes")

    detected_at = clock.now()
    unique_ids = tuple(dict.fromkeys(inserted_ids))

    observations: list[Observation] = []
    if unique_ids:
        for id_batch in _chunks(unique_ids):
            observations.extend(
                session.scalars(select(Observation).where(Observation.id.in_(id_batch))).all()
            )
        observations.sort(key=lambda obs: (obs.obs_day, obs.product_id, obs.id))

    products_by_id: dict[str, Product] = {}
    if observations:
        obs_pids = tuple(dict.fromkeys(obs.product_id for obs in observations))
        for pid_batch in _chunks(obs_pids):
            for prod in session.scalars(select(Product).where(Product.product_id.in_(pid_batch))):
                products_by_id[prod.product_id] = prod

    candidate_rows: list[dict[str, Any]] = []

    for obs in observations:
        product = products_by_id[obs.product_id]
        prev_obs = session.scalars(
            select(Observation)
            .where(
                Observation.product_id == obs.product_id,
                Observation.obs_day < obs.obs_day,
            )
            .order_by(Observation.obs_day.desc())
            .limit(1)
        ).first()

        removed_after = _has_removal_in_range(session, obs.product_id, after_day=obs.obs_day)
        removed_between = prev_obs is not None and _has_removal_in_range(
            session,
            obs.product_id,
            after_day=prev_obs.obs_day,
            up_to_day=obs.obs_day,
        )
        is_relisted = prev_obs is not None and (
            (not product.active and not removed_after) or removed_between
        )

        if prev_obs is None or is_relisted:
            candidate_rows.append(
                {
                    "run_id": run.id,
                    "product_id": obs.product_id,
                    "obs_day": obs.obs_day,
                    "kind": ChangeKind.NEW_PRODUCT.value,
                    "old_price_minor": None,
                    "new_price_minor": obs.price_minor,
                    "pct_change_bp": None,
                    "old_stock": None,
                    "new_stock": obs.stock,
                    "created_at": detected_at,
                }
            )
        else:
            if obs.currency == prev_obs.currency and obs.price_minor != prev_obs.price_minor:
                kind = (
                    ChangeKind.PRICE_UP.value
                    if obs.price_minor > prev_obs.price_minor
                    else ChangeKind.PRICE_DOWN.value
                )
                candidate_rows.append(
                    {
                        "run_id": run.id,
                        "product_id": obs.product_id,
                        "obs_day": obs.obs_day,
                        "kind": kind,
                        "old_price_minor": prev_obs.price_minor,
                        "new_price_minor": obs.price_minor,
                        "pct_change_bp": compute_pct_change_bp(
                            prev_obs.price_minor, obs.price_minor
                        ),
                        "old_stock": None,
                        "new_stock": None,
                        "created_at": detected_at,
                    }
                )

            stock_kind: str | None = None
            if prev_obs.stock in _AVAILABLE_STOCK and obs.stock == StockState.OUT_OF_STOCK.value:
                stock_kind = ChangeKind.OUT_OF_STOCK.value
            elif prev_obs.stock == StockState.OUT_OF_STOCK.value and obs.stock in _AVAILABLE_STOCK:
                stock_kind = ChangeKind.BACK_IN_STOCK.value

            if stock_kind is not None:
                candidate_rows.append(
                    {
                        "run_id": run.id,
                        "product_id": obs.product_id,
                        "obs_day": obs.obs_day,
                        "kind": stock_kind,
                        "old_price_minor": None,
                        "new_price_minor": None,
                        "pct_change_bp": None,
                        "old_stock": prev_obs.stock,
                        "new_stock": obs.stock,
                        "created_at": detected_at,
                    }
                )

        if obs.obs_day < product.first_seen_day:
            product.first_seen_day = obs.obs_day
        if obs.obs_day >= product.last_seen_day:
            product.last_seen_day = obs.obs_day
            product.title = obs.title
            product.brand = obs.brand
            product.url = obs.url
            product.currency = obs.currency
            product.latest_price_minor = obs.price_minor
            product.latest_stock = obs.stock
            if not removed_after:
                product.active = True

    session.flush()

    current_day: date | None = run.obs_day
    if current_day is None and observations:
        current_day = max(obs.obs_day for obs in observations)

    allow_removals = complete and run.status not in {
        RunStatus.PARTIAL.value,
        RunStatus.FAILED.value,
    }
    if allow_removals and current_day is not None:
        observed_on_day = (
            select(Observation.id)
            .where(
                Observation.product_id == Product.product_id,
                Observation.obs_day == current_day,
            )
            .exists()
        )
        stale_products = session.scalars(
            select(Product)
            .where(
                Product.active.is_(True),
                Product.last_seen_day < current_day,
                ~observed_on_day,
            )
            .order_by(Product.product_id.asc())
        ).all()
        for stale in stale_products:
            candidate_rows.append(
                {
                    "run_id": run.id,
                    "product_id": stale.product_id,
                    "obs_day": current_day,
                    "kind": ChangeKind.REMOVED_PRODUCT.value,
                    "old_price_minor": None,
                    "new_price_minor": None,
                    "pct_change_bp": None,
                    "old_stock": None,
                    "new_stock": None,
                    "created_at": detected_at,
                }
            )
            stale.active = False

    session.flush()

    inserted_change_ids: list[int] = []
    for batch in _chunks(candidate_rows):
        result = session.execute(insert_ignore(Change).values(list(batch)).returning(Change.id))
        inserted_change_ids.extend(int(cid) for cid in result.scalars().all())

    session.flush()
    if not inserted_change_ids:
        return []

    changes: list[Change] = []
    for id_batch in _chunks(inserted_change_ids):
        changes.extend(session.scalars(select(Change).where(Change.id.in_(id_batch))).all())
    changes.sort(key=lambda chg: chg.id)
    return changes
