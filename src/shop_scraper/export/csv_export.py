"""Sheets-compatible CSV exporters with formula neutralisation and idempotent appends."""

from __future__ import annotations

import contextlib
import csv
import io
import os
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Final

_UTF8_BOM: Final[bytes] = b"\xef\xbb\xbf"
_FORMULA_LEAD_CHARS: Final[frozenset[str]] = frozenset({"=", "+", "-", "@", "\t", "\r"})
_FORMULA_TRIGGER_CHARS: Final[frozenset[str]] = frozenset({"=", "+", "-", "@"})
_TWO_DECIMALS: Final[Decimal] = Decimal("0.01")
_HUNDRED: Final[Decimal] = Decimal(100)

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
        raise ExportError(f"failed to read existing CSV {path.name}: {exc}") from None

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
            if not raw_key or not raw_key.isascii():
                raise ExportError(f"invalid integer key on row {line_idx} in {path.name}")
            try:
                key = int(raw_key)
            except ValueError:
                raise ExportError(f"invalid integer key on row {line_idx} in {path.name}") from None
            keys.add(key)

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
        raise ExportError(f"failed to write CSV {target_path.name}: {exc}") from None
