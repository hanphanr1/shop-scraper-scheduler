"""Product upsert, idempotent observation ingest, and reject persistence."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date
from typing import TypeVar

from sqlalchemy import select
from sqlalchemy.orm import Session

from shop_scraper.clock import Clock
from shop_scraper.db.engine import insert_ignore
from shop_scraper.db.models import Observation, Product, Reject, Run
from shop_scraper.schemas import ProductRecord, RejectRecord

_BATCH_SIZE = 200
_T = TypeVar("_T")


def _chunks(items: Sequence[_T], size: int = _BATCH_SIZE) -> Iterator[Sequence[_T]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


@dataclass(frozen=True, slots=True)
class IngestStats:
    """Summary of records and rejects persisted for one run."""

    inserted_ids: tuple[int, ...]
    seen_product_ids: frozenset[str]
    rejects_count: int


def _dedupe_records(records: Sequence[ProductRecord]) -> list[ProductRecord]:
    """Keep the first record per product_id in arrival order."""
    seen: set[str] = set()
    unique: list[ProductRecord] = []
    for record in records:
        if record.product_id in seen:
            continue
        seen.add(record.product_id)
        unique.append(record)
    return unique


def store_records(
    session: Session,
    run: Run,
    obs_day: date,
    records: Sequence[ProductRecord],
    rejects: Sequence[RejectRecord],
    clock: Clock,
) -> IngestStats:
    """Persist products, deduplicated observations, and rejects for a single run.

    Existing products are left untouched when their (product_id, obs_day) observation
    already exists. For newly inserted observations on existing products, first_seen_day
    is lowered if obs_day is earlier, and latest_* / last_seen_day are updated only when
    obs_day >= last_seen_day. Existing products' ``active`` flag is preserved here so
    ``detect_changes`` can detect re-listings.
    """
    session.flush()
    if run.id is None:
        raise ValueError("run must be persisted with an id before storing records")

    run.obs_day = obs_day
    observed_at = clock.now()

    unique_records = _dedupe_records(records)
    records_by_id = {rec.product_id: rec for rec in unique_records}
    seen_product_ids = frozenset(records_by_id.keys())

    inserted_ids: list[int] = []
    inserted_product_ids: list[str] = []

    if unique_records:
        # 1. Ensure parent Product rows exist without modifying any existing product.
        product_rows = [
            {
                "product_id": rec.product_id,
                "title": rec.title,
                "brand": rec.brand,
                "url": rec.url,
                "currency": rec.currency,
                "first_seen_day": obs_day,
                "last_seen_day": obs_day,
                "active": True,
                "latest_price_minor": rec.price_minor,
                "latest_stock": rec.stock.value,
            }
            for rec in unique_records
        ]
        for batch in _chunks(product_rows):
            session.execute(insert_ignore(Product).values(list(batch)))

        # 2. Insert observations idempotently; first stored observation per (product_id, obs_day)
        #    wins on both SQLite and PostgreSQL.
        obs_rows = [
            {
                "run_id": run.id,
                "product_id": rec.product_id,
                "obs_day": obs_day,
                "observed_at": observed_at,
                "title": rec.title,
                "brand": rec.brand,
                "url": rec.url,
                "price_minor": rec.price_minor,
                "currency": rec.currency,
                "stock": rec.stock.value,
            }
            for rec in unique_records
        ]
        for batch in _chunks(obs_rows):
            result = session.execute(
                insert_ignore(Observation)
                .values(list(batch))
                .returning(Observation.id, Observation.product_id)
            )
            for obs_id, prod_id in result.all():
                inserted_ids.append(int(obs_id))
                inserted_product_ids.append(str(prod_id))

        # 3. Update existing products ONLY for newly inserted observations.
        for pid_batch in _chunks(inserted_product_ids):
            products = session.scalars(
                select(Product).where(Product.product_id.in_(pid_batch))
            ).all()
            for product in products:
                rec = records_by_id[product.product_id]
                if obs_day < product.first_seen_day:
                    product.first_seen_day = obs_day
                if obs_day >= product.last_seen_day:
                    product.last_seen_day = obs_day
                    product.title = rec.title
                    product.brand = rec.brand
                    product.url = rec.url
                    product.currency = rec.currency
                    product.latest_price_minor = rec.price_minor
                    product.latest_stock = rec.stock.value

    # 4. Persist rejects as part of the run log.
    for rej in rejects:
        session.add(
            Reject(
                run_id=run.id,
                product_id=rej.product_id,
                reason=rej.reason.value,
                detail=rej.detail,
                raw=rej.raw,
                created_at=observed_at,
            )
        )

    session.flush()
    return IngestStats(
        inserted_ids=tuple(inserted_ids),
        seen_product_ids=seen_product_ids,
        rejects_count=len(rejects),
    )
