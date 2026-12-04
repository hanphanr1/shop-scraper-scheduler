"""Tests for CSV export formatting helpers, append-only exports, and snapshot export."""

from __future__ import annotations

import csv
import io
import os
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy.orm import Session
from tests.storage.builders import make_record, seed_day

from shop_scraper.clock import FixedClock
from shop_scraper.export.csv_export import (
    CHANGES_HEADER,
    LATEST_PRICES_HEADER,
    OBSERVATIONS_HEADER,
    ExportError,
    ExportStats,
    export_all,
    export_changes,
    export_latest_prices,
    export_observations,
    format_iso_date,
    format_pct_change,
    format_price_decimal,
    format_utc_timestamp,
    neutralize_formula,
    validate_existing_csv,
)
from shop_scraper.schemas import StockState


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


def test_export_observations_append_only_idempotent_and_formula_safe(
    session: Session,
    tmp_path: Path,
) -> None:
    clock = FixedClock(start=datetime(2026, 1, 1, 8, 0, 0, tzinfo=UTC), step=timedelta(seconds=5))
    seed_day(
        session,
        date(2026, 1, 1),
        [
            make_record(
                "P0001",
                title='=HYPERLINK("http://127.0.0.1/")',
                brand='Northwind, "Alpine"',
                price_minor=1999,
                stock=StockState.IN_STOCK,
            ),
            make_record(
                "P0002",
                title="+Summit Jacket",
                brand="@Bluefern",
                price_minor=129900,
                stock=StockState.LOW_STOCK,
            ),
        ],
        clock=clock,
    )
    session.commit()

    out_dir = tmp_path / "exports"
    appended1 = export_observations(session, out_dir)
    assert appended1 == 2

    obs_path = out_dir / "observations.csv"
    bytes_day1 = obs_path.read_bytes()
    assert not bytes_day1.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in bytes_day1

    rows_day1 = list(csv.reader(io.StringIO(bytes_day1.decode("utf-8"), newline="")))
    assert rows_day1[0] == list(OBSERVATIONS_HEADER)
    assert len(rows_day1) == 3
    assert [int(r[0]) for r in rows_day1[1:]] == sorted(int(r[0]) for r in rows_day1[1:])
    assert rows_day1[1][4] == "P0001"
    assert rows_day1[1][5] == '\'=HYPERLINK("http://127.0.0.1/")'
    assert rows_day1[1][6] == 'Northwind, "Alpine"'
    assert rows_day1[1][7] == "1999"
    assert rows_day1[1][8] == "19.99"
    assert rows_day1[1][9] == "EUR"
    assert rows_day1[1][10] == "in_stock"
    assert rows_day1[2][5] == "'+Summit Jacket"
    assert rows_day1[2][6] == "'@Bluefern"
    assert rows_day1[2][8] == "1299.00"

    # Second export without new data is byte-identical.
    appended_repeat = export_observations(session, out_dir)
    assert appended_repeat == 0
    assert obs_path.read_bytes() == bytes_day1

    # Add a second day -> old file is an exact byte prefix of the new file.
    seed_day(
        session,
        date(2026, 1, 2),
        [
            make_record("P0001", price_minor=1699, stock=StockState.IN_STOCK),
        ],
        clock=clock,
    )
    session.commit()

    appended2 = export_observations(session, out_dir)
    assert appended2 == 1
    bytes_day2 = obs_path.read_bytes()
    assert bytes_day2.startswith(bytes_day1)
    assert len(bytes_day2) > len(bytes_day1)

    rows_day2 = list(csv.reader(io.StringIO(bytes_day2.decode("utf-8"), newline="")))
    assert len(rows_day2) == 4
    assert [int(r[0]) for r in rows_day2[1:]] == sorted(int(r[0]) for r in rows_day2[1:])


def test_export_changes_append_only_prefix_numeric_pct_exempt_and_idempotent(
    session: Session,
    tmp_path: Path,
) -> None:
    clock = FixedClock(start=datetime(2026, 1, 1, 8, 0, 0, tzinfo=UTC), step=timedelta(seconds=5))
    seed_day(
        session,
        date(2026, 1, 1),
        [
            make_record(
                "P0001",
                title="-Trailhead Beanie",
                price_minor=2000,
                stock=StockState.OUT_OF_STOCK,
            ),
        ],
        clock=clock,
    )
    session.commit()

    out_dir = tmp_path / "exports"
    assert export_changes(session, out_dir) == 1
    chg_path = out_dir / "changes.csv"
    bytes_day1 = chg_path.read_bytes()

    # Exporting again is byte-identical.
    assert export_changes(session, out_dir) == 0
    assert chg_path.read_bytes() == bytes_day1

    # Day 2: price drop (-15.00%) and back_in_stock.
    seed_day(
        session,
        date(2026, 1, 2),
        [
            make_record(
                "P0001",
                title="-Trailhead Beanie",
                price_minor=1700,
                stock=StockState.IN_STOCK,
            ),
        ],
        clock=clock,
    )
    session.commit()

    assert export_changes(session, out_dir) == 2
    bytes_day2 = chg_path.read_bytes()
    assert bytes_day2.startswith(bytes_day1)

    rows = list(csv.reader(io.StringIO(bytes_day2.decode("utf-8"), newline="")))
    assert rows[0] == list(CHANGES_HEADER)
    assert len(rows) == 4
    assert [int(r[0]) for r in rows[1:]] == sorted(int(r[0]) for r in rows[1:])

    by_kind = {r[6]: r for r in rows[1:]}
    price_down_row = by_kind["price_down"]
    # Title is formula-neutralised; generated negative pct_change is exempt.
    assert price_down_row[5] == "'-Trailhead Beanie"
    assert price_down_row[7] == "2000"
    assert price_down_row[8] == "1700"
    assert price_down_row[9] == "-15.00"
    assert price_down_row[10] == ""
    assert price_down_row[11] == ""

    back_row = by_kind["back_in_stock"]
    assert back_row[7] == ""
    assert back_row[8] == ""
    assert back_row[9] == ""
    assert back_row[10] == "out_of_stock"
    assert back_row[11] == "in_stock"


def test_export_empty_database_writes_headers_and_stays_idempotent(
    session: Session,
    tmp_path: Path,
) -> None:
    out_dir = tmp_path / "empty_exports"
    assert export_observations(session, out_dir) == 0
    assert export_changes(session, out_dir) == 0

    obs_bytes = (out_dir / "observations.csv").read_bytes()
    chg_bytes = (out_dir / "changes.csv").read_bytes()
    assert obs_bytes == (",".join(OBSERVATIONS_HEADER) + "\n").encode("utf-8")
    assert chg_bytes == (",".join(CHANGES_HEADER) + "\n").encode("utf-8")

    assert export_observations(session, out_dir) == 0
    assert export_changes(session, out_dir) == 0
    assert (out_dir / "observations.csv").read_bytes() == obs_bytes
    assert (out_dir / "changes.csv").read_bytes() == chg_bytes


def test_export_latest_prices_sorted_atomic_and_tracks_active_flag(
    session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FixedClock(start=datetime(2026, 1, 1, 9, 0, 0, tzinfo=UTC), step=timedelta(seconds=2))
    seed_day(
        session,
        date(2026, 1, 1),
        [
            make_record("P0010", title="=Formula Pack", brand="Northwind", price_minor=4500),
            make_record("P0002", title="Wool Socks", brand="Bluefern", price_minor=1250),
            make_record("P0001", title="Merino Beanie", brand="Northwind", price_minor=1999),
        ],
        complete=True,
        clock=clock,
    )
    session.commit()

    replace_calls: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def spy_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        replace_calls.append((Path(src), Path(dst)))
        real_replace(src, dst)

    monkeypatch.setattr("shop_scraper.export.csv_export.os.replace", spy_replace)

    out_dir = tmp_path / "exports"
    count = export_latest_prices(session, out_dir)
    assert count == 3
    assert len(replace_calls) == 1
    assert replace_calls[0][1] == out_dir / "latest_prices.csv"
    assert list(out_dir.glob("*.tmp")) == []

    latest_path = out_dir / "latest_prices.csv"
    rows = list(csv.reader(io.StringIO(latest_path.read_text(encoding="utf-8"), newline="")))
    assert rows[0] == list(LATEST_PRICES_HEADER)
    assert [r[0] for r in rows[1:]] == ["P0001", "P0002", "P0010"]
    assert rows[3][1] == "'=Formula Pack"
    assert rows[1][3] == "1999"
    assert rows[1][4] == "19.99"
    assert rows[1][7] == "true"
    assert rows[1][8] == "2026-01-01"

    # Day 2 removes P0002 and updates P0001 price.
    seed_day(
        session,
        date(2026, 1, 2),
        [
            make_record("P0010", title="=Formula Pack", brand="Northwind", price_minor=4500),
            make_record("P0001", title="Merino Beanie", brand="Northwind", price_minor=1799),
        ],
        complete=True,
        clock=clock,
    )
    session.commit()

    assert export_latest_prices(session, out_dir) == 3
    rows2 = list(csv.reader(io.StringIO(latest_path.read_text(encoding="utf-8"), newline="")))
    assert [r[0] for r in rows2[1:]] == ["P0001", "P0002", "P0010"]
    by_id = {r[0]: r for r in rows2[1:]}
    assert by_id["P0001"][4] == "17.99"
    assert by_id["P0001"][7] == "true"
    assert by_id["P0001"][8] == "2026-01-02"
    assert by_id["P0002"][7] == "false"
    assert by_id["P0002"][8] == "2026-01-01"


def test_export_all_full_lifecycle_byte_identical_and_prefix_preserved(
    session: Session,
    tmp_path: Path,
) -> None:
    clock = FixedClock(start=datetime(2026, 1, 1, 10, 0, 0, tzinfo=UTC), step=timedelta(seconds=1))
    seed_day(
        session,
        date(2026, 1, 1),
        [
            make_record("P0002", price_minor=3000),
            make_record("P0001", price_minor=2000),
        ],
        clock=clock,
    )
    session.commit()

    out_dir = tmp_path / "all_exports"
    stats1 = export_all(session, out_dir)
    assert stats1 == ExportStats(observations_appended=2, changes_appended=2, latest_rows=2)

    snap1 = {
        name: (out_dir / name).read_bytes()
        for name in ("observations.csv", "changes.csv", "latest_prices.csv")
    }

    # Second call with no new data produces zero appends and byte-identical files.
    stats_repeat = export_all(session, out_dir)
    assert stats_repeat == ExportStats(observations_appended=0, changes_appended=0, latest_rows=2)
    for name, before in snap1.items():
        assert (out_dir / name).read_bytes() == before

    # Day 2 updates P0001 price.
    seed_day(
        session,
        date(2026, 1, 2),
        [
            make_record("P0001", price_minor=1600),
            make_record("P0002", price_minor=3000),
        ],
        clock=clock,
    )
    session.commit()

    stats2 = export_all(session, out_dir)
    assert stats2 == ExportStats(observations_appended=2, changes_appended=1, latest_rows=2)
    assert (out_dir / "observations.csv").read_bytes().startswith(snap1["observations.csv"])
    assert (out_dir / "changes.csv").read_bytes().startswith(snap1["changes.csv"])
    assert (out_dir / "latest_prices.csv").read_bytes() != snap1["latest_prices.csv"]


@pytest.mark.parametrize("filename", ["observations.csv", "changes.csv", "latest_prices.csv"])
def test_export_all_refuses_foreign_header_without_overwriting_any_file(
    session: Session,
    tmp_path: Path,
    filename: str,
) -> None:
    seed_day(session, date(2026, 1, 1), [make_record("P0001")])
    session.commit()

    out_dir = tmp_path / "foreign_check"
    out_dir.mkdir(parents=True, exist_ok=True)
    foreign_bytes = b"foreign_a,foreign_b\nfoo,bar\n"
    target = out_dir / filename
    target.write_bytes(foreign_bytes)

    with pytest.raises(ExportError, match="header"):
        export_all(session, out_dir)

    assert target.read_bytes() == foreign_bytes
    for other in ("observations.csv", "changes.csv", "latest_prices.csv"):
        if other != filename:
            assert not (out_dir / other).exists()


def test_export_write_failure_raises_export_error_without_absolute_paths(
    session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_day(session, date(2026, 1, 1), [make_record("P0001")])
    session.commit()
    out_dir = tmp_path / "exports"

    def failing_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        raise PermissionError(13, "Permission denied", str(dst))

    monkeypatch.setattr("shop_scraper.export.csv_export.os.replace", failing_replace)

    with pytest.raises(ExportError) as exc_info:
        export_all(session, out_dir)

    message = str(exc_info.value)
    assert "observations.csv" in message
    assert "Permission denied" in message
    assert str(tmp_path) not in message
    assert exc_info.value.__cause__ is None
    assert list(out_dir.glob("*.tmp")) == []
    assert not (out_dir / "observations.csv").exists()


def test_export_dir_creation_failure_does_not_echo_path(tmp_path: Path, session: Session) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_bytes(b"")
    with pytest.raises(ExportError) as exc_info:
        export_all(session, blocker / "nested")
    assert str(tmp_path) not in str(exc_info.value)


def _obs_line(key: str) -> str:
    return f"{key},1,2026-01-01,2026-01-01T00:00:00Z,P0001,A,B,100,1.00,EUR,in_stock,http://127.0.0.1/\n"


@pytest.mark.parametrize(
    "key",
    ["+5", "-5", " 5", "5 ", "1_000", "0", "007", "٣", "9223372036854775808", "9" * 5000],
)
def test_validate_existing_csv_rejects_non_canonical_or_oversized_keys(
    tmp_path: Path, key: str
) -> None:
    path = tmp_path / "observations.csv"
    path.write_text(",".join(OBSERVATIONS_HEADER) + "\n" + _obs_line(key), encoding="utf-8")
    with pytest.raises(ExportError, match="invalid integer key on row 2") as exc_info:
        validate_existing_csv(path, OBSERVATIONS_HEADER, read_keys=True)
    assert len(str(exc_info.value)) < 120


def test_validate_existing_csv_accepts_largest_bigint_key(tmp_path: Path) -> None:
    path = tmp_path / "observations.csv"
    key = "9223372036854775807"
    path.write_text(",".join(OBSERVATIONS_HEADER) + "\n" + _obs_line(key), encoding="utf-8")
    parsed = validate_existing_csv(path, OBSERVATIONS_HEADER, read_keys=True)
    assert parsed is not None
    assert parsed[1] == {2**63 - 1}
