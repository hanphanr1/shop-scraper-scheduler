"""Sheets-compatible CSV exporters with formula neutralisation and idempotent appends."""

from __future__ import annotations

import contextlib
import csv
import io
import os
import re
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from shop_scraper.db.models import Change, Observation, Product

_UTF8_BOM: Final[bytes] = b"\xef\xbb\xbf"
_FORMULA_LEAD_CHARS: Final[frozenset[str]] = frozenset({"=", "+", "-", "@", "\t", "\r"})
_FORMULA_TRIGGER_CHARS: Final[frozenset[str]] = frozenset({"=", "+", "-", "@"})
_TWO_DECIMALS: Final[Decimal] = Decimal("0.01")
_HUNDRED: Final[Decimal] = Decimal(100)
_KEY_RE: Final[re.Pattern[str]] = re.compile(r"[1-9][0-9]{0,18}")
_MAX_KEY: Final[int] = 2**63 - 1

OBSERVATIONS_HEADER: Final[tuple[str, ...]] = (
    "observation_id",
    "run_id",
    "obs_day",
    "observed_at",
    "product_id",
    "title",
    "brand",
    "price_minor",
    "price",
    "currency",
    "stock",
    "url",
)

CHANGES_HEADER: Final[tuple[str, ...]] = (
    "change_id",
    "run_id",
    "obs_day",
    "detected_at",
    "product_id",
    "title",
    "kind",
    "old_price_minor",
    "new_price_minor",
    "pct_change",
    "old_stock",
    "new_stock",
)

LATEST_PRICES_HEADER: Final[tuple[str, ...]] = (
    "product_id",
    "title",
    "brand",
    "price_minor",
    "price",
    "currency",
    "stock",
    "active",
    "last_seen_day",
    "url",
)


class ExportError(Exception):
    """Raised when CSV export fails validation or file replacement."""


def _os_reason(exc: OSError) -> str:
    """Return the OS error reason without the filename (which may be an absolute path)."""
    return exc.strerror or type(exc).__name__


@dataclass(frozen=True, slots=True)
class ExportStats:
    """Row counts produced by ``export_all``."""

    observations_appended: int
    changes_appended: int
    latest_rows: int


def neutralize_formula(value: str) -> str:
    """Prefix spreadsheet formula trigger characters with a single quote."""
    if not value:
        return value
    if value[0] in _FORMULA_LEAD_CHARS:
        return f"'{value}"
    stripped = value.lstrip(" \t\r\n")
    if stripped and stripped[0] in _FORMULA_TRIGGER_CHARS:
        return f"'{value}"
    return value


def format_price_decimal(price_minor: int) -> str:
    """Format integer minor units as a plain two-decimal string (e.g. 1999 -> '19.99')."""
    amount = (Decimal(price_minor) / _HUNDRED).quantize(_TWO_DECIMALS)
    return f"{amount:.2f}"


def format_pct_change(pct_change_bp: int | None) -> str:
    """Format integer basis points as a plain two-decimal percentage string."""
    if pct_change_bp is None:
        return ""
    pct = (Decimal(pct_change_bp) / _HUNDRED).quantize(_TWO_DECIMALS)
    return f"{pct:.2f}"


def format_iso_date(value: date) -> str:
    """Format a date as YYYY-MM-DD."""
    return value.isoformat()


def format_utc_timestamp(value: datetime) -> str:
    """Format a timezone-aware datetime as YYYY-MM-DDTHH:MM:SSZ."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_csv_rows(rows: Sequence[Sequence[str]]) -> bytes:
    """Serialize rows as UTF-8 RFC 4180 CSV with LF line endings and no BOM."""
    buf = io.StringIO(newline="")
    writer = csv.writer(
        buf,
        delimiter=",",
        quotechar='"',
        doublequote=True,
        quoting=csv.QUOTE_MINIMAL,
        lineterminator="\n",
    )
    for row in rows:
        writer.writerow(row)
    return buf.getvalue().encode("utf-8")


def validate_existing_csv(
    path: Path,
    expected_header: Sequence[str],
    *,
    read_keys: bool,
) -> tuple[bytes, set[int]] | None:
    """Validate an existing CSV file's encoding, BOM, header, and optional integer keys.

    Returns ``None`` when ``path`` does not exist; otherwise returns ``(raw_bytes, keys)``.
    Raises ``ExportError`` without modifying the file if validation fails.
    """
    if not path.exists():
        return None
    if not path.is_file():
        raise ExportError(f"export target is not a regular file: {path.name}")

    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise ExportError(f"failed to read existing CSV {path.name}: {_os_reason(exc)}") from None

    if not raw_bytes:
        raise ExportError(f"existing CSV {path.name} is empty (missing header)")
    if raw_bytes.startswith(_UTF8_BOM):
        raise ExportError(f"existing CSV {path.name} has an unexpected UTF-8 BOM")

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise ExportError(f"existing CSV {path.name} is not valid UTF-8") from None

    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        header = next(reader)
    except StopIteration:
        raise ExportError(f"existing CSV {path.name} is missing a header row") from None

    expected_list = list(expected_header)
    if header != expected_list:
        raise ExportError(f"unexpected CSV header in {path.name}")

    keys: set[int] = set()
    if read_keys:
        expected_width = len(expected_list)
        for line_idx, row in enumerate(reader, start=2):
            if len(row) != expected_width:
                raise ExportError(
                    f"malformed CSV row {line_idx} in {path.name}: unexpected column count"
                )
            raw_key = row[0]
            # Canonical positive ids only, width-capped before int(): ASCII digits, no sign,
            # no leading zero, no whitespace or underscores, and within BIGINT range.
            if _KEY_RE.fullmatch(raw_key) is None or int(raw_key) > _MAX_KEY:
                raise ExportError(f"invalid integer key on row {line_idx} in {path.name}")
            keys.add(int(raw_key))

    return raw_bytes, keys


def _atomic_write_bytes(target_path: Path, payload: bytes) -> None:
    """Atomically write payload to target_path via a same-directory temporary file."""
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target_path.parent,
            prefix=f".{target_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_path)
    except OSError as exc:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        raise ExportError(f"failed to write CSV {target_path.name}: {_os_reason(exc)}") from None


def _ensure_export_dir(out_dir: Path | str) -> Path:
    directory = Path(out_dir)
    if directory.exists() and not directory.is_dir():
        raise ExportError(f"export directory path is not a directory: {directory.name}")
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ExportError(f"failed to create export directory: {_os_reason(exc)}") from None
    return directory


def _write_append_only_csv(
    path: Path,
    header: Sequence[str],
    existing: tuple[bytes, set[int]] | None,
    new_rows: Sequence[Sequence[str]],
) -> int:
    if existing is None:
        payload = format_csv_rows([header, *new_rows])
        _atomic_write_bytes(path, payload)
        return len(new_rows)
    if not new_rows:
        return 0
    existing_bytes, _ = existing
    separator = b"\n" if existing_bytes and not existing_bytes.endswith(b"\n") else b""
    payload = existing_bytes + separator + format_csv_rows(new_rows)
    _atomic_write_bytes(path, payload)
    return len(new_rows)


def _export_observations_with_state(
    session: Session,
    path: Path,
    existing: tuple[bytes, set[int]] | None,
) -> int:
    existing_keys = existing[1] if existing is not None else set()
    rows = session.scalars(select(Observation).order_by(Observation.id.asc())).all()
    new_rows: list[list[str]] = []
    for obs in rows:
        if obs.id in existing_keys:
            continue
        new_rows.append(
            [
                str(obs.id),
                str(obs.run_id),
                format_iso_date(obs.obs_day),
                format_utc_timestamp(obs.observed_at),
                neutralize_formula(obs.product_id),
                neutralize_formula(obs.title),
                neutralize_formula(obs.brand),
                str(obs.price_minor),
                format_price_decimal(obs.price_minor),
                neutralize_formula(obs.currency),
                neutralize_formula(obs.stock),
                neutralize_formula(obs.url),
            ]
        )
    return _write_append_only_csv(path, OBSERVATIONS_HEADER, existing, new_rows)


def _export_changes_with_state(
    session: Session,
    path: Path,
    existing: tuple[bytes, set[int]] | None,
) -> int:
    existing_keys = existing[1] if existing is not None else set()
    stmt = (
        select(Change, Product.title)
        .join(Product, Change.product_id == Product.product_id)
        .order_by(Change.id.asc())
    )
    rows = session.execute(stmt).all()
    new_rows: list[list[str]] = []
    for change, product_title in rows:
        if change.id in existing_keys:
            continue
        new_rows.append(
            [
                str(change.id),
                str(change.run_id),
                format_iso_date(change.obs_day),
                format_utc_timestamp(change.created_at),
                neutralize_formula(change.product_id),
                neutralize_formula(product_title),
                neutralize_formula(change.kind),
                "" if change.old_price_minor is None else str(change.old_price_minor),
                "" if change.new_price_minor is None else str(change.new_price_minor),
                format_pct_change(change.pct_change_bp),
                "" if change.old_stock is None else neutralize_formula(change.old_stock),
                "" if change.new_stock is None else neutralize_formula(change.new_stock),
            ]
        )
    return _write_append_only_csv(path, CHANGES_HEADER, existing, new_rows)


def export_observations(session: Session, out_dir: Path | str) -> int:
    """Append missing observations to ``observations.csv`` in ascending id order."""
    directory = _ensure_export_dir(out_dir)
    path = directory / "observations.csv"
    existing = validate_existing_csv(path, OBSERVATIONS_HEADER, read_keys=True)
    return _export_observations_with_state(session, path, existing)


def export_changes(session: Session, out_dir: Path | str) -> int:
    """Append missing changes to ``changes.csv`` in ascending id order."""
    directory = _ensure_export_dir(out_dir)
    path = directory / "changes.csv"
    existing = validate_existing_csv(path, CHANGES_HEADER, read_keys=True)
    return _export_changes_with_state(session, path, existing)


def _export_latest_prices_to_path(session: Session, path: Path) -> int:
    products = session.scalars(select(Product).order_by(Product.product_id.asc())).all()
    rows: list[list[str]] = [
        [
            neutralize_formula(product.product_id),
            neutralize_formula(product.title),
            neutralize_formula(product.brand),
            str(product.latest_price_minor),
            format_price_decimal(product.latest_price_minor),
            neutralize_formula(product.currency),
            neutralize_formula(product.latest_stock),
            "true" if product.active else "false",
            format_iso_date(product.last_seen_day),
            neutralize_formula(product.url),
        ]
        for product in products
    ]
    payload = format_csv_rows([LATEST_PRICES_HEADER, *rows])
    _atomic_write_bytes(path, payload)
    return len(rows)


def export_latest_prices(session: Session, out_dir: Path | str) -> int:
    """Atomically rewrite ``latest_prices.csv`` sorted by ``product_id``."""
    directory = _ensure_export_dir(out_dir)
    path = directory / "latest_prices.csv"
    validate_existing_csv(path, LATEST_PRICES_HEADER, read_keys=False)
    return _export_latest_prices_to_path(session, path)


def export_all(session: Session, out_dir: Path | str) -> ExportStats:
    """Export observations, changes (append-only), and latest_prices (snapshot) CSVs.

    Validates all existing headers before modifying any file so a foreign header in
    any target refuses the export cleanly without partial overwrites.
    """
    directory = _ensure_export_dir(out_dir)
    obs_path = directory / "observations.csv"
    chg_path = directory / "changes.csv"
    latest_path = directory / "latest_prices.csv"

    obs_existing = validate_existing_csv(obs_path, OBSERVATIONS_HEADER, read_keys=True)
    chg_existing = validate_existing_csv(chg_path, CHANGES_HEADER, read_keys=True)
    validate_existing_csv(latest_path, LATEST_PRICES_HEADER, read_keys=False)

    obs_appended = _export_observations_with_state(session, obs_path, obs_existing)
    chg_appended = _export_changes_with_state(session, chg_path, chg_existing)
    latest_rows = _export_latest_prices_to_path(session, latest_path)

    return ExportStats(
        observations_appended=obs_appended,
        changes_appended=chg_appended,
        latest_rows=latest_rows,
    )
