"""Tests for observation ingest, product upsert, reject persistence, and idempotency."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from tests.storage.builders import make_record, make_reject, make_run, seed_day

from shop_scraper.clock import FixedClock
from shop_scraper.db.models import Base, Observation, Product, Reject, Run
from shop_scraper.schemas import ProductRecord, RejectReason, RunStatus, RunTrigger, StockState
from shop_scraper.storage.ingest import IngestStats, store_records


def test_store_records_inserts_products_observations_and_rejects(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day0 = date(2026, 1, 1)
    run = make_run(session, clock=fixed_clock)
    records = [
        make_record(
            "P0001",
            title="Trailhead Merino Beanie",
            brand="Northwind Gear",
            price_minor=1999,
            currency="EUR",
            stock=StockState.IN_STOCK,
        ),
        make_record(
            "P0002",
            title="Alpine Fleece Gloves",
            brand="Bluefern Supply",
            price_minor=3450,
            currency="EUR",
            stock=StockState.LOW_STOCK,
        ),
    ]
    rejects = [
        make_reject(
            product_id="P0003",
            reason=RejectReason.MISSING_PRICE,
            detail="no price element",
            raw='{"product_id":"P0003"}',
        ),
        make_reject(
            product_id=None,
            reason=RejectReason.MISSING_ID,
            detail="missing data-product-id",
            raw="{}",
        ),
    ]

    stats = store_records(session, run, day0, records, rejects, fixed_clock)

    assert isinstance(stats, IngestStats)
    assert len(stats.inserted_ids) == 2
    assert stats.seen_product_ids == frozenset({"P0001", "P0002"})
    assert stats.rejects_count == 2
    assert run.obs_day == day0

    p1 = session.get(Product, "P0001")
    assert p1 is not None
    assert p1.title == "Trailhead Merino Beanie"
    assert p1.brand == "Northwind Gear"
    assert p1.url == "http://127.0.0.1:8611/product/P0001"
    assert p1.currency == "EUR"
    assert p1.first_seen_day == day0
    assert p1.last_seen_day == day0
    assert p1.active is True
    assert p1.latest_price_minor == 1999
    assert p1.latest_stock == StockState.IN_STOCK.value

    obs_rows = list(session.scalars(select(Observation).order_by(Observation.id)))
    assert [o.id for o in obs_rows] == list(stats.inserted_ids)
    assert [o.product_id for o in obs_rows] == ["P0001", "P0002"]
    assert all(o.run_id == run.id for o in obs_rows)
    assert all(o.obs_day == day0 for o in obs_rows)

    rej_rows = list(session.scalars(select(Reject).order_by(Reject.id)))
    assert len(rej_rows) == 2
    assert rej_rows[0].product_id == "P0003"
    assert rej_rows[0].reason == RejectReason.MISSING_PRICE.value
    assert rej_rows[1].product_id is None
    assert rej_rows[1].reason == RejectReason.MISSING_ID.value


def test_store_records_updates_existing_product_on_newer_day(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day0 = date(2026, 1, 1)
    day1 = date(2026, 1, 2)

    run0 = make_run(session, clock=fixed_clock)
    store_records(
        session,
        run0,
        day0,
        [make_record("P0001", title="Original Title", price_minor=1999, stock=StockState.IN_STOCK)],
        [],
        fixed_clock,
    )

    run1 = make_run(session, clock=fixed_clock)
    stats1 = store_records(
        session,
        run1,
        day1,
        [
            make_record(
                "P0001",
                title="Updated Title",
                brand="Cedarline Co",
                price_minor=1599,
                stock=StockState.OUT_OF_STOCK,
            )
        ],
        [],
        fixed_clock,
    )

    assert len(stats1.inserted_ids) == 1
    p1 = session.get(Product, "P0001")
    assert p1 is not None
    assert p1.first_seen_day == day0
    assert p1.last_seen_day == day1
    assert p1.title == "Updated Title"
    assert p1.brand == "Cedarline Co"
    assert p1.latest_price_minor == 1599
    assert p1.latest_stock == StockState.OUT_OF_STOCK.value


def test_store_records_handles_empty_inputs_and_in_batch_duplicates(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day0 = date(2026, 1, 1)
    run0 = make_run(session, clock=fixed_clock)
    empty_stats = store_records(session, run0, day0, [], [], fixed_clock)
    assert empty_stats == IngestStats(
        inserted_ids=(),
        seen_product_ids=frozenset(),
        rejects_count=0,
    )
    assert run0.obs_day == day0

    run1 = make_run(session, clock=fixed_clock)
    dup_stats = store_records(
        session,
        run1,
        day0,
        [
            make_record("P0001", price_minor=1999),
            make_record("P0001", price_minor=2500),
        ],
        [],
        fixed_clock,
    )
    assert len(dup_stats.inserted_ids) == 1
    assert dup_stats.seen_product_ids == frozenset({"P0001"})
    obs = session.scalars(select(Observation)).one()
    assert obs.price_minor == 1999
    assert session.scalar(select(func.count(Product.product_id))) == 1


def test_store_records_out_of_order_earlier_day_preserves_latest_fields(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day2 = date(2026, 1, 3)
    day0 = date(2026, 1, 1)

    run_new = make_run(session, clock=fixed_clock)
    store_records(
        session,
        run_new,
        day2,
        [make_record("P0001", title="Day 2 Title", price_minor=2500, stock=StockState.LOW_STOCK)],
        [],
        fixed_clock,
    )

    run_old = make_run(session, clock=fixed_clock)
    stats_old = store_records(
        session,
        run_old,
        day0,
        [make_record("P0001", title="Day 0 Title", price_minor=1800, stock=StockState.IN_STOCK)],
        [],
        fixed_clock,
    )

    assert len(stats_old.inserted_ids) == 1
    p1 = session.get(Product, "P0001")
    assert p1 is not None
    assert p1.first_seen_day == day0
    assert p1.last_seen_day == day2
    assert p1.title == "Day 2 Title"
    assert p1.latest_price_minor == 2500
    assert p1.latest_stock == StockState.LOW_STOCK.value


def _product_snapshot(product: Product) -> tuple[object, ...]:
    return (
        product.product_id,
        product.title,
        product.brand,
        product.url,
        product.currency,
        product.first_seen_day,
        product.last_seen_day,
        product.active,
        product.latest_price_minor,
        product.latest_stock,
    )


def test_store_records_same_day_twice_is_idempotent_and_leaves_products_unchanged(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day0 = date(2026, 1, 1)
    run1 = make_run(session, clock=fixed_clock)
    first_records = [
        make_record(
            "P0001",
            title="Trailhead Merino Beanie",
            brand="Northwind Gear",
            price_minor=1999,
            stock=StockState.IN_STOCK,
        ),
        make_record(
            "P0002",
            title="Alpine Fleece Gloves",
            brand="Bluefern Supply",
            price_minor=3450,
            stock=StockState.LOW_STOCK,
        ),
    ]
    stats1 = store_records(session, run1, day0, first_records, [], fixed_clock)
    assert len(stats1.inserted_ids) == 2

    before = {
        p.product_id: _product_snapshot(p)
        for p in session.scalars(select(Product).order_by(Product.product_id))
    }

    # Re-run same day with altered titles/prices/stocks and a new reject:
    # first stored observation must win, products stay untouched, rejects still logged.
    run2 = make_run(session, clock=fixed_clock)
    mutated_records = [
        make_record(
            "P0001",
            title="Mutated Title",
            brand="Other Brand",
            price_minor=9999,
            stock=StockState.OUT_OF_STOCK,
        ),
        make_record(
            "P0002",
            title="Mutated Gloves",
            brand="Other Brand",
            price_minor=1111,
            stock=StockState.OUT_OF_STOCK,
        ),
    ]
    stats2 = store_records(
        session,
        run2,
        day0,
        mutated_records,
        [make_reject(product_id="P0099", reason=RejectReason.INVALID_PRICE)],
        fixed_clock,
    )

    assert stats2.inserted_ids == ()
    assert stats2.seen_product_ids == frozenset({"P0001", "P0002"})
    assert stats2.rejects_count == 1

    after = {
        p.product_id: _product_snapshot(p)
        for p in session.scalars(select(Product).order_by(Product.product_id))
    }
    assert after == before

    assert session.scalar(select(func.count(Observation.id))) == 2
    obs1 = session.scalars(select(Observation).where(Observation.product_id == "P0001")).one()
    assert obs1.price_minor == 1999
    assert obs1.title == "Trailhead Merino Beanie"
    assert obs1.run_id == run1.id

    # Reject on run2 is persisted as part of the run log.
    run2_rejects = list(session.scalars(select(Reject).where(Reject.run_id == run2.id)))
    assert len(run2_rejects) == 1
    assert run2_rejects[0].reason == RejectReason.INVALID_PRICE.value


def test_store_records_partial_day_then_full_rerun_inserts_only_missing(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day0 = date(2026, 1, 1)

    run_partial = make_run(session, clock=fixed_clock)
    stats_partial = store_records(
        session,
        run_partial,
        day0,
        [
            make_record("P0001", price_minor=1999),
            make_record("P0002", price_minor=3450),
        ],
        [make_reject(product_id="P0003", reason=RejectReason.MISSING_PRICE)],
        fixed_clock,
    )
    assert len(stats_partial.inserted_ids) == 2

    run_full = make_run(session, clock=fixed_clock)
    stats_full = store_records(
        session,
        run_full,
        day0,
        [
            make_record("P0001", price_minor=7777),
            make_record("P0002", price_minor=8888),
            make_record("P0003", price_minor=4200, stock=StockState.LOW_STOCK),
        ],
        [],
        fixed_clock,
    )

    assert len(stats_full.inserted_ids) == 1
    assert stats_full.seen_product_ids == frozenset({"P0001", "P0002", "P0003"})
    assert stats_full.rejects_count == 0

    inserted_obs = session.get(Observation, stats_full.inserted_ids[0])
    assert inserted_obs is not None
    assert inserted_obs.product_id == "P0003"
    assert inserted_obs.price_minor == 4200
    assert inserted_obs.run_id == run_full.id

    # Earlier products stayed unchanged; missing product was created.
    p1 = session.get(Product, "P0001")
    p3 = session.get(Product, "P0003")
    assert p1 is not None and p1.latest_price_minor == 1999
    assert p3 is not None and p3.latest_price_minor == 4200
    assert p3.latest_stock == StockState.LOW_STOCK.value
    assert session.scalar(select(func.count(Observation.id))) == 3

    # A third run of the same full day inserts nothing.
    run_again = make_run(session, clock=fixed_clock)
    stats_again = store_records(
        session,
        run_again,
        day0,
        [
            make_record("P0001", price_minor=1999),
            make_record("P0002", price_minor=3450),
            make_record("P0003", price_minor=4200, stock=StockState.LOW_STOCK),
        ],
        [],
        fixed_clock,
    )
    assert stats_again.inserted_ids == ()
    assert session.scalar(select(func.count(Observation.id))) == 3


def test_store_records_preserves_inactive_flag_for_detect_changes(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day0 = date(2026, 1, 1)
    day2 = date(2026, 1, 3)

    run0 = make_run(session, clock=fixed_clock)
    store_records(session, run0, day0, [make_record("P0001", price_minor=1000)], [], fixed_clock)
    p1 = session.get(Product, "P0001")
    assert p1 is not None
    p1.active = False
    session.flush()

    run2 = make_run(session, clock=fixed_clock)
    stats2 = store_records(
        session,
        run2,
        day2,
        [make_record("P0001", price_minor=1200)],
        [],
        fixed_clock,
    )
    assert len(stats2.inserted_ids) == 1
    assert p1.active is False
    assert p1.last_seen_day == day2
    assert p1.latest_price_minor == 1200


def test_store_records_large_batch_chunks_cleanly_and_is_idempotent(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day0 = date(2026, 1, 1)
    records = [make_record(f"P{i:04d}", price_minor=1000 + i) for i in range(1, 251)]

    run1 = make_run(session, clock=fixed_clock)
    stats1 = store_records(session, run1, day0, records, [], fixed_clock)
    assert len(stats1.inserted_ids) == 250
    assert len(stats1.seen_product_ids) == 250

    run2 = make_run(session, clock=fixed_clock)
    stats2 = store_records(session, run2, day0, records, [], fixed_clock)
    assert stats2.inserted_ids == ()
    assert session.scalar(select(func.count(Observation.id))) == 250


def test_store_records_rejects_unpersisted_run_and_stats_repr_has_no_urls(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    detached_run = Run(
        target_url="http://127.0.0.1:8611/",
        trigger=RunTrigger.CLI.value,
        status=RunStatus.RUNNING.value,
        started_at=datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
    )
    with pytest.raises(ValueError, match="run must be persisted"):
        store_records(session, detached_run, date(2026, 1, 1), [], [], fixed_clock)

    run = make_run(session, clock=fixed_clock)
    stats = store_records(
        session,
        run,
        date(2026, 1, 1),
        [make_record("P0001", url="http://127.0.0.1:8611/product/P0001")],
        [],
        fixed_clock,
    )
    rendered = f"{stats!r} {stats!s}"
    assert "http://" not in rendered
    assert "127.0.0.1" not in rendered


def _assert_marker_absent_from_db(session: Session, marker: str) -> None:
    for product in session.scalars(select(Product)):
        fields = (product.product_id, product.title, product.brand, product.url)
        assert all(marker not in value for value in fields)
    for obs in session.scalars(select(Observation)):
        fields = (obs.product_id, obs.title, obs.brand, obs.url)
        assert all(marker not in value for value in fields)
    for rej in session.scalars(select(Reject)):
        fields = (rej.product_id or "", rej.reason, rej.detail, rej.raw)
        assert all(marker not in value for value in fields)


def test_store_records_rejects_credential_and_unparsable_product_urls(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day0 = date(2026, 1, 1)
    marker = "synth_prod_url_secret_9911"
    scheme = "http://"
    run = make_run(session, clock=fixed_clock)

    bad_userinfo = make_record(
        "P0001",
        url=f"{scheme}operator:{marker}@127.0.0.1:8611/product/P0001",
    )
    bad_unicode_slash = ProductRecord.model_construct(
        product_id="P0002",
        title="Unicode Slash Item",
        brand="Northwind Gear",
        price_minor=1500,
        currency="EUR",
        stock=StockState.IN_STOCK,
        url=f"{scheme}operator:{marker}@127.0.0.1\uff0fpath",
    )
    bad_unparsable = ProductRecord.model_construct(
        product_id="P0003",
        title="Broken URL Item",
        brand="Northwind Gear",
        price_minor=1200,
        currency="EUR",
        stock=StockState.IN_STOCK,
        url=f"{scheme}[invalid:{marker}:port/product/P0003",
    )
    bad_query_secret = make_record(
        "P0004",
        url=f"{scheme}127.0.0.1:8611/product/P0004?token={marker}",
    )
    valid_rec = make_record(
        "P0005",
        url="http://127.0.0.1:8611/product/P0005",
    )

    stats = store_records(
        session,
        run,
        day0,
        [bad_userinfo, bad_unicode_slash, bad_unparsable, bad_query_secret, valid_rec],
        [],
        fixed_clock,
    )

    assert len(stats.inserted_ids) == 1
    assert stats.seen_product_ids == frozenset({"P0005"})
    assert stats.rejects_count == 4

    assert session.get(Product, "P0001") is None
    assert session.get(Product, "P0002") is None
    assert session.get(Product, "P0003") is None
    assert session.get(Product, "P0004") is None
    assert session.get(Product, "P0005") is not None

    stored_rejects = list(session.scalars(select(Reject).order_by(Reject.id)))
    assert len(stored_rejects) == 4
    assert [r.product_id for r in stored_rejects] == ["P0001", "P0002", "P0003", "P0004"]
    assert all(r.reason == RejectReason.INVALID_URL.value for r in stored_rejects)
    _assert_marker_absent_from_db(session, marker)


def test_store_records_sanitizes_reject_detail_raw_and_caps_length(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day0 = date(2026, 1, 1)
    marker = "synth_rej_secret_8822"
    scheme = "http://"
    run = make_run(session, clock=fixed_clock)

    u_slash = "\uff0f"
    long_url_prefix = f"{scheme}u:x@127.0.0.1/p?" + "&".join(f"k{i}=v" for i in range(180))
    rejects = [
        make_reject(
            product_id=f"{scheme}user:{marker}@127.0.0.1/id",
            reason=RejectReason.INVALID_URL,
            detail=(
                f"bad url {scheme}user:{marker}@127.0.0.1:8611/p?token={marker} "
                f"and {scheme}user:{marker}@127.0.0.1{u_slash}path "
                f"and Bearer {marker} and password={marker}"
            ),
            raw=(
                '{"href":"'
                + scheme
                + "user:"
                + marker
                + r"\u0040"
                + f'127.0.0.1:8611/bot123:{marker}/sendMessage?api_key={marker}&bare#{marker}",'
                + '"product_id":"P0099"}'
            ),
        ),
        make_reject(
            product_id="P0100",
            reason=RejectReason.MISSING_PRICE,
            detail=long_url_prefix[:495],
            raw=long_url_prefix[:1995],
        ),
    ]

    stats = store_records(session, run, day0, [make_record("P0001")], rejects, fixed_clock)
    assert stats.rejects_count == 2

    stored_rejects = list(session.scalars(select(Reject).order_by(Reject.id)))
    assert len(stored_rejects) == 2
    assert "[REDACTED]" in stored_rejects[0].detail
    assert "[REDACTED]" in stored_rejects[0].raw
    assert len(stored_rejects[1].detail) <= 500
    assert len(stored_rejects[1].raw) <= 2000
    assert all(len(r.product_id or "") <= 256 for r in stored_rejects)
    _assert_marker_absent_from_db(session, marker)


def test_seed_day_redacts_sensitive_json_keys_across_entire_database(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    import json

    marker = "synth_json_secret_marker_7741"
    numeric_marker = 9988776655
    day0 = date(2026, 1, 1)

    sensitive_payload = {
        "product_id": "P0099",
        "price_text": None,
        "password": marker,
        "PASSWD": marker,
        "user_secret": marker,
        "bot_token": marker,
        "api_key": marker,
        "apikey": marker,
        "Authorization": f"Basic {marker}",
        "auth_header": marker,
        "cookie": f"sid={marker}",
        "session_id": numeric_marker,
        "credentials": {"user": "alice", "inner": marker, "codes": [numeric_marker, marker]},
        "private_key": ["line1", marker],
        "nested": {
            "x_session": {"raw": marker},
            "client_secret": numeric_marker,
            "user_credential": marker,
        },
    }
    truncated_json = (
        f'{{"product_id":"P0098","password":"{marker}","api_key":{numeric_marker},'
        f'"credentials":{{"nested":{{"val":"{marker}"}}}}'
    )

    rejects = [
        make_reject(
            product_id="P0099",
            reason=RejectReason.MISSING_PRICE,
            detail=(
                f'parse failed: "password": "{marker}", '
                f'"credentials": {{"deep": ["{marker}", {numeric_marker}]}}, '
                f"Authorization: Basic {marker}"
            ),
            raw=json.dumps(sensitive_payload),
        ),
        make_reject(
            product_id="P0098",
            reason=RejectReason.INVALID_PRICE,
            detail=f"session_id={numeric_marker} cookie={marker}",
            raw=truncated_json,
        ),
        make_reject(
            product_id="P0097",
            reason=RejectReason.INVALID_URL,
            detail=(
                f'password: {{"inner": "{marker}"}} '
                f"token: [{numeric_marker}, {marker}] "
                f'credentials: {{"deep": "{marker}"}}'
            ),
            raw="not-json",
        ),
    ]

    run, stats, _ = seed_day(
        session,
        day0,
        [make_record("P0001")],
        rejects=rejects,
        complete=True,
        clock=fixed_clock,
    )
    session.commit()

    assert run.status == RunStatus.PARTIAL.value
    assert stats.rejects_count == 3

    # Scan every column of every row in every table for both string and numeric secret markers.
    total_rows_scanned = 0
    for table in Base.metadata.sorted_tables:
        rows = session.execute(select(table)).all()
        total_rows_scanned += len(rows)
        for row in rows:
            for col_name, value in zip(table.columns.keys(), row, strict=True):
                rendered = str(value)
                assert marker not in rendered, f"marker leaked in {table.name}.{col_name}"
                assert str(numeric_marker) not in rendered, (
                    f"numeric marker leaked in {table.name}.{col_name}"
                )
    assert total_rows_scanned > 0

    # Benign fields in Reject.raw remain intact while sensitive keys are redacted completely.
    stored_first = session.scalars(
        select(Reject).where(Reject.product_id == "P0099").order_by(Reject.id)
    ).one()
    parsed = json.loads(stored_first.raw)
    assert parsed["product_id"] == "P0099"
    assert parsed["price_text"] is None
    assert parsed["password"] == "[REDACTED]"
    assert parsed["session_id"] == "[REDACTED]"
    assert parsed["credentials"] == "[REDACTED]"
    assert parsed["private_key"] == "[REDACTED]"
    assert parsed["nested"]["x_session"] == "[REDACTED]"
    assert parsed["nested"]["client_secret"] == "[REDACTED]"
