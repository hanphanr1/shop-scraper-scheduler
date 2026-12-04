"""Tests for CSV export formatting helpers, append-only exports, and snapshot export."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from shop_scraper.export.csv_export import (
    CHANGES_HEADER,
    LATEST_PRICES_HEADER,
    OBSERVATIONS_HEADER,
    ExportError,
    format_iso_date,
    format_pct_change,
    format_price_decimal,
    format_utc_timestamp,
    neutralize_formula,
    validate_existing_csv,
)


def test_csv_headers_match_spec_exact_column_order() -> None:
    assert OBSERVATIONS_HEADER == (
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
    assert CHANGES_HEADER == (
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
    assert LATEST_PRICES_HEADER == (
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


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("=SUM(A1:A2)", "'=SUM(A1:A2)"),
        ("+1+2", "'+1+2"),
        ("-2+3", "'-2+3"),
        ("@SUM(1,1)", "'@SUM(1,1)"),
        ("\tTabbed", "'\tTabbed"),
        ("\rCarriage", "'\rCarriage"),
        ('  =HYPERLINK("http://127.0.0.1/")', '\'  =HYPERLINK("http://127.0.0.1/")'),
        ("\n+cmd", "'\n+cmd"),
        ("", ""),
        ("Trailhead Merino Beanie", "Trailhead Merino Beanie"),
        ("Northwind - Alpine Gear", "Northwind - Alpine Gear"),
        ("  plain leading spaces", "  plain leading spaces"),
        ("http://127.0.0.1:8611/product/P0001", "http://127.0.0.1:8611/product/P0001"),
    ],
)
def test_neutralize_formula(raw: str, expected: str) -> None:
    assert neutralize_formula(raw) == expected


@pytest.mark.parametrize(
    ("price_minor", "expected"),
    [
        (1, "0.01"),
        (5, "0.05"),
        (100, "1.00"),
        (1999, "19.99"),
        (129900, "1299.00"),
        (1_000_000_000, "10000000.00"),
    ],
)
def test_format_price_decimal(price_minor: int, expected: str) -> None:
    assert format_price_decimal(price_minor) == expected


@pytest.mark.parametrize(
    ("bp", "expected"),
    [
        (None, ""),
        (0, "0.00"),
        (-1500, "-15.00"),
        (525, "5.25"),
        (-5, "-0.05"),
        (10000, "100.00"),
    ],
)
def test_format_pct_change(bp: int | None, expected: str) -> None:
    assert format_pct_change(bp) == expected


def test_format_date_and_utc_timestamp() -> None:
    assert format_iso_date(date(2026, 1, 4)) == "2026-01-04"

    dt_utc = datetime(2026, 1, 4, 9, 15, 30, 123456, tzinfo=UTC)
    assert format_utc_timestamp(dt_utc) == "2026-01-04T09:15:30Z"

    dt_plus2 = datetime(2026, 1, 4, 11, 15, 30, tzinfo=timezone(timedelta(hours=2)))
    assert format_utc_timestamp(dt_plus2) == "2026-01-04T09:15:30Z"

    with pytest.raises(ValueError, match="timezone-aware"):
        format_utc_timestamp(datetime(2026, 1, 4, 9, 15, 30))


def test_validate_existing_csv_handles_missing_valid_and_invalid_files(tmp_path: Path) -> None:
    missing = tmp_path / "observations.csv"
    assert validate_existing_csv(missing, OBSERVATIONS_HEADER, read_keys=True) is None

    valid_path = tmp_path / "valid.csv"
    header_line = ",".join(OBSERVATIONS_HEADER) + "\n"
    row_line = (
        "10,1,2026-01-01,2026-01-01T00:00:00Z,P0001,Beanie,Northwind,1999,19.99,EUR,"
        "in_stock,http://127.0.0.1:8611/product/P0001\n"
    )
    valid_bytes = (header_line + row_line).encode("utf-8")
    valid_path.write_bytes(valid_bytes)

    parsed = validate_existing_csv(valid_path, OBSERVATIONS_HEADER, read_keys=True)
    assert parsed is not None
    raw_bytes, keys = parsed
    assert raw_bytes == valid_bytes
    assert keys == {10}

    foreign = tmp_path / "foreign.csv"
    foreign.write_text("col_a,col_b\n1,2\n", encoding="utf-8")
    with pytest.raises(ExportError, match="header"):
        validate_existing_csv(foreign, OBSERVATIONS_HEADER, read_keys=True)

    bom_file = tmp_path / "bom.csv"
    bom_file.write_bytes(b"\xef\xbb\xbf" + header_line.encode("utf-8"))
    with pytest.raises(ExportError, match="BOM"):
        validate_existing_csv(bom_file, OBSERVATIONS_HEADER, read_keys=True)

    empty_file = tmp_path / "empty.csv"
    empty_file.write_bytes(b"")
    with pytest.raises(ExportError, match="empty|header"):
        validate_existing_csv(empty_file, OBSERVATIONS_HEADER, read_keys=True)

    bad_utf8 = tmp_path / "bad_utf8.csv"
    bad_utf8.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(ExportError, match="UTF-8"):
        validate_existing_csv(bad_utf8, OBSERVATIONS_HEADER, read_keys=True)

    bad_key = tmp_path / "bad_key.csv"
    bad_key.write_text(
        header_line
        + "not_an_int,1,2026-01-01,2026-01-01T00:00:00Z,P0001,A,B,100,1.00,EUR,in_stock,http://127.0.0.1/\n",
        encoding="utf-8",
    )
    with pytest.raises(ExportError, match="key"):
        validate_existing_csv(bad_key, OBSERVATIONS_HEADER, read_keys=True)

    bad_width = tmp_path / "bad_width.csv"
    bad_width.write_text(header_line + "1,2,3\n", encoding="utf-8")
    with pytest.raises(ExportError, match="column"):
        validate_existing_csv(bad_width, OBSERVATIONS_HEADER, read_keys=True)
