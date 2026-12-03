"""SQLAlchemy 2.x ORM models for runs, products, observations, rejects, changes, and alerts."""

from __future__ import annotations

from datetime import UTC, date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator

from shop_scraper.schemas import (
    ALLOWED_CURRENCIES,
    AlertStatus,
    ChangeKind,
    RejectReason,
    RunStatus,
    RunTrigger,
    StockState,
)

IDType = BigInteger().with_variant(Integer, "sqlite")


def _in_list(values: tuple[str, ...]) -> str:
    quoted = ", ".join(f"'{v}'" for v in values)
    return f"({quoted})"


_RUN_TRIGGERS = tuple(e.value for e in RunTrigger)
_RUN_STATUSES = tuple(e.value for e in RunStatus)
_STOCK_STATES = tuple(e.value for e in StockState)
_CHANGE_KINDS = tuple(e.value for e in ChangeKind)
_ALERT_STATUSES = tuple(e.value for e in AlertStatus)
_REJECT_REASONS = tuple(e.value for e in RejectReason)
_CURRENCIES = tuple(sorted(ALLOWED_CURRENCIES))


class UTCDateTime(TypeDecorator[datetime]):
    """Timezone-aware UTC DateTime that always round-trips as aware UTC on SQLite and Postgres."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("UTCDateTime requires a timezone-aware datetime")
        return value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class Base(DeclarativeBase):
    """Declarative base for all ORM models."""


class Run(Base):
    __tablename__ = "runs"
    __table_args__ = (
        CheckConstraint(f"trigger IN {_in_list(_RUN_TRIGGERS)}", name="ck_runs_trigger"),
        CheckConstraint(f"status IN {_in_list(_RUN_STATUSES)}", name="ck_runs_status"),
        CheckConstraint("attempts >= 0", name="ck_runs_attempts_nonneg"),
        CheckConstraint("items_seen >= 0", name="ck_runs_items_seen_nonneg"),
        CheckConstraint("items_valid >= 0", name="ck_runs_items_valid_nonneg"),
        CheckConstraint(
            "observations_inserted >= 0",
            name="ck_runs_observations_inserted_nonneg",
        ),
        CheckConstraint("rejects_count >= 0", name="ck_runs_rejects_count_nonneg"),
        CheckConstraint("changes_count >= 0", name="ck_runs_changes_count_nonneg"),
        CheckConstraint("alerts_enqueued >= 0", name="ck_runs_alerts_enqueued_nonneg"),
    )

    id: Mapped[int] = mapped_column(IDType, primary_key=True, autoincrement=True)
    target_url: Mapped[str] = mapped_column(String(2000), nullable=False)
    trigger: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    obs_day: Mapped[date | None] = mapped_column(Date, nullable=True, default=None)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True, default=None)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    items_seen: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    items_valid: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    observations_inserted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rejects_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    changes_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    alerts_enqueued: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    error_message: Mapped[str | None] = mapped_column(String(500), nullable=True, default=None)

    observations: Mapped[list[Observation]] = relationship(back_populates="run")
    rejects: Mapped[list[Reject]] = relationship(back_populates="run")
    changes: Mapped[list[Change]] = relationship(back_populates="run")


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint(f"currency IN {_in_list(_CURRENCIES)}", name="ck_products_currency"),
        CheckConstraint("latest_price_minor >= 1", name="ck_products_latest_price_pos"),
        CheckConstraint(
            f"latest_stock IN {_in_list(_STOCK_STATES)}",
            name="ck_products_latest_stock",
        ),
    )

    product_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    brand: Mapped[str] = mapped_column(String(100), nullable=False)
    url: Mapped[str] = mapped_column(String(2000), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    first_seen_day: Mapped[date] = mapped_column(Date, nullable=False)
    last_seen_day: Mapped[date] = mapped_column(Date, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    latest_price_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    latest_stock: Mapped[str] = mapped_column(String(32), nullable=False)

    observations: Mapped[list[Observation]] = relationship(back_populates="product")
    changes: Mapped[list[Change]] = relationship(back_populates="product")


class Observation(Base):
    __tablename__ = "observations"
    __table_args__ = (
        UniqueConstraint("run_id", "product_id", name="uq_observations_run_product"),
        UniqueConstraint("product_id", "obs_day", name="uq_observations_product_day"),
        CheckConstraint("price_minor >= 1", name="ck_observations_price_pos"),
        CheckConstraint(f"currency IN {_in_list(_CURRENCIES)}", name="ck_observations_currency"),
        CheckConstraint(f"stock IN {_in_list(_STOCK_STATES)}", name="ck_observations_stock"),
    )

    id: Mapped[int] = mapped_column(IDType, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(IDType, ForeignKey("runs.id"), nullable=False)
    product_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("products.product_id"), nullable=False
    )
    obs_day: Mapped[date] = mapped_column(Date, nullable=False)
    observed_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    brand: Mapped[str] = mapped_column(String(100), nullable=False)
    url: Mapped[str] = mapped_column(String(2000), nullable=False)
    price_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    stock: Mapped[str] = mapped_column(String(32), nullable=False)

    run: Mapped[Run] = relationship(back_populates="observations")
    product: Mapped[Product] = relationship(back_populates="observations")


class Reject(Base):
    __tablename__ = "rejects"
    __table_args__ = (
        CheckConstraint(f"reason IN {_in_list(_REJECT_REASONS)}", name="ck_rejects_reason"),
    )

    id: Mapped[int] = mapped_column(IDType, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(IDType, ForeignKey("runs.id"), nullable=False, index=True)
    product_id: Mapped[str | None] = mapped_column(String(256), nullable=True, default=None)
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    detail: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    raw: Mapped[str] = mapped_column(String(2000), nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)

    run: Mapped[Run] = relationship(back_populates="rejects")


class Change(Base):
    __tablename__ = "changes"
    __table_args__ = (
        UniqueConstraint("product_id", "obs_day", "kind", name="uq_changes_product_day_kind"),
        CheckConstraint(f"kind IN {_in_list(_CHANGE_KINDS)}", name="ck_changes_kind"),
        CheckConstraint(
            f"old_stock IS NULL OR old_stock IN {_in_list(_STOCK_STATES)}",
            name="ck_changes_old_stock",
        ),
        CheckConstraint(
            f"new_stock IS NULL OR new_stock IN {_in_list(_STOCK_STATES)}",
            name="ck_changes_new_stock",
        ),
    )

    id: Mapped[int] = mapped_column(IDType, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(IDType, ForeignKey("runs.id"), nullable=False)
    product_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("products.product_id"), nullable=False
    )
    obs_day: Mapped[date] = mapped_column(Date, nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    old_price_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)
    new_price_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)
    pct_change_bp: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    old_stock: Mapped[str | None] = mapped_column(String(32), nullable=True, default=None)
    new_stock: Mapped[str | None] = mapped_column(String(32), nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)

    run: Mapped[Run] = relationship(back_populates="changes")
    product: Mapped[Product] = relationship(back_populates="changes")
    alert: Mapped[Alert | None] = relationship(back_populates="change", uselist=False)


class Alert(Base):
    __tablename__ = "alerts"
    __table_args__ = (
        UniqueConstraint("change_id", name="uq_alerts_change_id"),
        CheckConstraint(f"status IN {_in_list(_ALERT_STATUSES)}", name="ck_alerts_status"),
        CheckConstraint("attempts >= 0", name="ck_alerts_attempts_nonneg"),
    )

    id: Mapped[int] = mapped_column(IDType, primary_key=True, autoincrement=True)
    change_id: Mapped[int] = mapped_column(IDType, ForeignKey("changes.id"), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=AlertStatus.PENDING.value
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True, default=None)
    message_id: Mapped[str | None] = mapped_column(String(128), nullable=True, default=None)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)

    change: Mapped[Change] = relationship(back_populates="alert")
