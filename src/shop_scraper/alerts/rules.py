"""Alert selection rules, idempotent enqueueing, and plain-text message formatting."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final
from urllib.parse import urljoin

from sqlalchemy.orm import Session

from shop_scraper.clock import Clock
from shop_scraper.config import Settings
from shop_scraper.db.engine import insert_ignore
from shop_scraper.db.models import Alert, Change, Product
from shop_scraper.export.csv_export import format_price_decimal
from shop_scraper.schemas import AlertStatus, ChangeKind

MAX_MESSAGE_LENGTH: Final[int] = 4096
_ELLIPSIS: Final[str] = "…"
_ENQUEUE_BATCH: Final[int] = 500
_ONE_DECIMAL: Final[Decimal] = Decimal("0.1")
_HUNDRED: Final[Decimal] = Decimal(100)


def _threshold_bp(pct: float) -> Decimal:
    """Convert a percent setting to basis points without binary float drift (0.1 -> 10)."""
    return Decimal(str(pct)) * _HUNDRED


def _is_alertable(change: Change, settings: Settings) -> bool:
    kind = change.kind
    if kind == ChangeKind.PRICE_DOWN:
        drop = settings.alert_price_drop_pct
        bp = change.pct_change_bp
        return drop is not None and bp is not None and abs(bp) >= _threshold_bp(drop)
    if kind == ChangeKind.PRICE_UP:
        rise = settings.alert_price_rise_pct
        bp = change.pct_change_bp
        return rise is not None and bp is not None and bp >= _threshold_bp(rise)
    return kind in {k.value for k in settings.alert_kinds}


def select_alertable(changes: Sequence[Change], settings: Settings) -> list[Change]:
    """Return the changes that match the alert rules, in input order.

    Nothing is selected while alerts are disabled (chat URL, token or chat id missing).
    """
    if not settings.alerts_enabled:
        return []
    return [change for change in changes if _is_alertable(change, settings)]


def enqueue_alerts(
    session: Session,
    changes: Sequence[Change],
    settings: Settings,
    clock: Clock,
) -> int:
    """Insert one ``pending`` alert per alertable change; returns how many were new.

    Uses ``ON CONFLICT DO NOTHING`` on ``change_id`` so a change is alerted at most once.
    Flushes only; the caller owns the transaction.
    """
    selected = select_alertable(changes, settings)
    if not selected:
        return 0
    session.flush()
    now = clock.now()
    rows: list[dict[str, Any]] = []
    for change in selected:
        if change.id is None:
            raise ValueError("changes must be persisted before alerts are enqueued")
        rows.append(
            {
                "change_id": change.id,
                "status": AlertStatus.PENDING.value,
                "attempts": 0,
                "next_attempt_at": now,
                "last_error": None,
                "message_id": None,
                "sent_at": None,
                "created_at": now,
                "updated_at": now,
            }
        )
    inserted = 0
    for start in range(0, len(rows), _ENQUEUE_BATCH):
        batch = rows[start : start + _ENQUEUE_BATCH]
        result = session.execute(insert_ignore(Alert).values(batch).returning(Alert.id))
        inserted += len(result.scalars().all())
    session.flush()
    return inserted


def _clean(text: str) -> str:
    return " ".join(text.split())


def _format_pct(pct_change_bp: int | None) -> str:
    if pct_change_bp is None:
        return ""
    pct = (Decimal(pct_change_bp) / _HUNDRED).quantize(_ONE_DECIMAL, rounding=ROUND_HALF_UP)
    return f" ({pct:+.1f}%)"


def _price_move(change: Change, currency: str) -> str:
    old = change.old_price_minor
    new = change.new_price_minor
    if old is None or new is None:
        return ""
    move = f" {format_price_decimal(old)} → {format_price_decimal(new)} {currency}"
    return move + _format_pct(change.pct_change_bp)


def _price(price_minor: int | None, currency: str) -> str:
    if price_minor is None:
        return ""
    return f" {format_price_decimal(price_minor)} {currency}"


def _truncate(body: str, url: str) -> str:
    message = f"{body} {url}"
    if len(message) <= MAX_MESSAGE_LENGTH:
        return message
    keep_body = MAX_MESSAGE_LENGTH - len(url) - len(_ELLIPSIS) - 1
    if keep_body > 0:
        return f"{body[:keep_body]}{_ELLIPSIS} {url}"
    return message[: MAX_MESSAGE_LENGTH - len(_ELLIPSIS)] + _ELLIPSIS


def format_message(change: Change, product: Product, target_url: str) -> str:
    """Build the plain-text chat message for ``change`` (at most 4096 characters)."""
    label = f"{_clean(product.title)} ({_clean(product.brand)})"
    currency = product.currency
    kind = change.kind
    if kind == ChangeKind.PRICE_DOWN:
        body = f"Price drop: {label}{_price_move(change, currency)}"
    elif kind == ChangeKind.PRICE_UP:
        body = f"Price rise: {label}{_price_move(change, currency)}"
    elif kind == ChangeKind.BACK_IN_STOCK:
        body = f"Back in stock: {label}{_price(product.latest_price_minor, currency)}"
    elif kind == ChangeKind.OUT_OF_STOCK:
        body = f"Out of stock: {label}"
    elif kind == ChangeKind.NEW_PRODUCT:
        body = f"New product: {label}{_price(change.new_price_minor, currency)}"
    elif kind == ChangeKind.REMOVED_PRODUCT:
        body = f"Removed: {label}"
    else:
        body = f"Change ({_clean(kind)}): {label}"
    url = urljoin(target_url, product.url)
    return _truncate(body, url)
