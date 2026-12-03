"""Tests for change detection rules, basis-point rounding, removals, and re-listings."""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from tests.storage.builders import make_record, make_reject, make_run, seed_day

from shop_scraper.clock import FixedClock
from shop_scraper.db.models import Change, Observation, Product
from shop_scraper.schemas import ChangeKind, RejectReason, RunStatus, StockState
from shop_scraper.storage.detect import compute_pct_change_bp, detect_changes
from shop_scraper.storage.ingest import store_records


@pytest.mark.parametrize(
    ("old_price", "new_price", "expected_bp"),
    [
        (1000, 1000, 0),
        (1000, 1100, 1000),
        (1000, 900, -1000),
        (1000, 2000, 10000),
        (2000, 1000, -5000),
        # Exact .5 halves round away from zero (ROUND_HALF_UP)
        (800, 801, 13),
        (800, 799, -13),
        (20000, 20001, 1),
        (20000, 19999, -1),
        # Just below .5 rounds toward zero
        (20001, 20002, 0),
        (20001, 20000, 0),
        # Repeating thirds
        (3, 4, 3333),
        (3, 5, 6667),
        (3, 2, -3333),
        (3, 1, -6667),
        # Realistic EUR minor-unit price changes
        (1999, 1699, -1501),
        (1999, 2299, 1501),
        (1_000_000_000, 900_000_000, -1000),
    ],
)
def test_compute_pct_change_bp_rounding_table(
    old_price: int,
    new_price: int,
    expected_bp: int,
) -> None:
    assert compute_pct_change_bp(old_price, new_price) == expected_bp


@pytest.mark.parametrize("bad_old_price", [0, -1, -500])
def test_compute_pct_change_bp_rejects_non_positive_old_price(bad_old_price: int) -> None:
    with pytest.raises(ValueError, match="old_price_minor must be positive"):
        compute_pct_change_bp(bad_old_price, 1000)


def test_detect_changes_new_product_on_first_observation(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day0 = date(2026, 1, 1)
    run0 = make_run(session, clock=fixed_clock)
    stats0 = store_records(
        session,
        run0,
        day0,
        [
            make_record("P0001", price_minor=1999, stock=StockState.IN_STOCK),
            make_record("P0002", price_minor=3450, stock=StockState.OUT_OF_STOCK),
        ],
        [],
        fixed_clock,
    )

    changes = detect_changes(session, run0, stats0.inserted_ids, complete=True, clock=fixed_clock)

    assert len(changes) == 2
    by_pid = {c.product_id: c for c in changes}
    assert by_pid["P0001"].kind == ChangeKind.NEW_PRODUCT.value
    assert by_pid["P0001"].obs_day == day0
    assert by_pid["P0001"].old_price_minor is None
    assert by_pid["P0001"].new_price_minor == 1999
    assert by_pid["P0001"].pct_change_bp is None
    assert by_pid["P0001"].old_stock is None
    assert by_pid["P0001"].new_stock == StockState.IN_STOCK.value

    assert by_pid["P0002"].kind == ChangeKind.NEW_PRODUCT.value
    assert by_pid["P0002"].new_price_minor == 3450
    assert by_pid["P0002"].new_stock == StockState.OUT_OF_STOCK.value


def test_detect_changes_price_up_price_down_and_unchanged(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day0 = date(2026, 1, 1)
    day1 = date(2026, 1, 2)

    run0 = make_run(session, clock=fixed_clock)
    stats0 = store_records(
        session,
        run0,
        day0,
        [
            make_record("P0001", price_minor=1999, stock=StockState.IN_STOCK),
            make_record("P0002", price_minor=800, stock=StockState.IN_STOCK),
            make_record("P0003", price_minor=2500, stock=StockState.IN_STOCK),
        ],
        [],
        fixed_clock,
    )
    detect_changes(session, run0, stats0.inserted_ids, complete=True, clock=fixed_clock)

    run1 = make_run(session, clock=fixed_clock)
    stats1 = store_records(
        session,
        run1,
        day1,
        [
            make_record("P0001", price_minor=1699, stock=StockState.IN_STOCK),
            make_record("P0002", price_minor=801, stock=StockState.IN_STOCK),
            make_record("P0003", price_minor=2500, stock=StockState.IN_STOCK),
        ],
        [],
        fixed_clock,
    )
    changes = detect_changes(session, run1, stats1.inserted_ids, complete=True, clock=fixed_clock)

    assert len(changes) == 2
    by_pid = {c.product_id: c for c in changes}

    drop = by_pid["P0001"]
    assert drop.kind == ChangeKind.PRICE_DOWN.value
    assert drop.obs_day == day1
    assert drop.old_price_minor == 1999
    assert drop.new_price_minor == 1699
    assert drop.pct_change_bp == -1501
    assert drop.old_stock is None
    assert drop.new_stock is None

    rise = by_pid["P0002"]
    assert rise.kind == ChangeKind.PRICE_UP.value
    assert rise.old_price_minor == 800
    assert rise.new_price_minor == 801
    assert rise.pct_change_bp == 13

    p1 = session.get(Product, "P0001")
    assert p1 is not None
    assert p1.latest_price_minor == 1699
    assert p1.last_seen_day == day1
    assert p1.active is True


@pytest.mark.parametrize(
    ("old_stock", "new_stock", "expected_kind"),
    [
        (StockState.IN_STOCK, StockState.OUT_OF_STOCK, ChangeKind.OUT_OF_STOCK),
        (StockState.LOW_STOCK, StockState.OUT_OF_STOCK, ChangeKind.OUT_OF_STOCK),
        (StockState.OUT_OF_STOCK, StockState.IN_STOCK, ChangeKind.BACK_IN_STOCK),
        (StockState.OUT_OF_STOCK, StockState.LOW_STOCK, ChangeKind.BACK_IN_STOCK),
        (StockState.IN_STOCK, StockState.LOW_STOCK, None),
        (StockState.LOW_STOCK, StockState.IN_STOCK, None),
        (StockState.IN_STOCK, StockState.IN_STOCK, None),
        (StockState.LOW_STOCK, StockState.LOW_STOCK, None),
        (StockState.OUT_OF_STOCK, StockState.OUT_OF_STOCK, None),
    ],
)
def test_detect_changes_stock_transition_matrix(
    session: Session,
    fixed_clock: FixedClock,
    old_stock: StockState,
    new_stock: StockState,
    expected_kind: ChangeKind | None,
) -> None:
    seed_day(
        session,
        date(2026, 1, 1),
        [make_record("P0001", price_minor=1999, stock=old_stock)],
        clock=fixed_clock,
    )
    _, _, changes = seed_day(
        session,
        date(2026, 1, 2),
        [make_record("P0001", price_minor=1999, stock=new_stock)],
        clock=fixed_clock,
    )

    if expected_kind is None:
        assert changes == []
    else:
        assert len(changes) == 1
        chg = changes[0]
        assert chg.kind == expected_kind.value
        assert chg.old_stock == old_stock.value
        assert chg.new_stock == new_stock.value
        assert chg.old_price_minor is None
        assert chg.new_price_minor is None
        assert chg.pct_change_bp is None


def test_detect_changes_emits_multiple_changes_for_one_observation(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    seed_day(
        session,
        date(2026, 1, 1),
        [
            make_record("P0001", price_minor=2000, stock=StockState.OUT_OF_STOCK),
            make_record("P0002", price_minor=1000, stock=StockState.IN_STOCK),
        ],
        clock=fixed_clock,
    )
    _, _, changes = seed_day(
        session,
        date(2026, 1, 2),
        [
            make_record("P0001", price_minor=1600, stock=StockState.IN_STOCK),
            make_record("P0002", price_minor=1250, stock=StockState.OUT_OF_STOCK),
        ],
        clock=fixed_clock,
    )

    by_key = {(c.product_id, c.kind): c for c in changes}
    assert set(by_key.keys()) == {
        ("P0001", ChangeKind.PRICE_DOWN.value),
        ("P0001", ChangeKind.BACK_IN_STOCK.value),
        ("P0002", ChangeKind.PRICE_UP.value),
        ("P0002", ChangeKind.OUT_OF_STOCK.value),
    }
    assert by_key[("P0001", ChangeKind.PRICE_DOWN.value)].pct_change_bp == -2000
    assert by_key[("P0001", ChangeKind.BACK_IN_STOCK.value)].new_stock == StockState.IN_STOCK.value
    assert by_key[("P0002", ChangeKind.PRICE_UP.value)].pct_change_bp == 2500
    oos = by_key[("P0002", ChangeKind.OUT_OF_STOCK.value)]
    assert oos.new_stock == StockState.OUT_OF_STOCK.value


def test_detect_changes_currency_change_emits_no_price_change(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    seed_day(
        session,
        date(2026, 1, 1),
        [
            make_record("P0001", price_minor=2000, currency="EUR", stock=StockState.IN_STOCK),
            make_record("P0002", price_minor=2000, currency="EUR", stock=StockState.OUT_OF_STOCK),
        ],
        clock=fixed_clock,
    )
    _, _, changes = seed_day(
        session,
        date(2026, 1, 2),
        [
            make_record("P0001", price_minor=2200, currency="USD", stock=StockState.IN_STOCK),
            make_record("P0002", price_minor=1500, currency="GBP", stock=StockState.IN_STOCK),
        ],
        clock=fixed_clock,
    )

    assert len(changes) == 1
    assert changes[0].product_id == "P0002"
    assert changes[0].kind == ChangeKind.BACK_IN_STOCK.value
    p1 = session.get(Product, "P0001")
    assert p1 is not None and p1.currency == "USD" and p1.latest_price_minor == 2200


def test_detect_changes_removed_product_only_when_complete(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day0 = date(2026, 1, 1)
    day1 = date(2026, 1, 2)
    day2 = date(2026, 1, 3)
    day3 = date(2026, 1, 4)

    seed_day(
        session,
        day0,
        [make_record("P0001", price_minor=1000), make_record("P0002", price_minor=2000)],
        complete=True,
        clock=fixed_clock,
    )

    # Partial run missing P0002 must NOT emit removed_product.
    _, _, partial_changes = seed_day(
        session,
        day1,
        [make_record("P0001", price_minor=1000)],
        complete=False,
        clock=fixed_clock,
    )
    assert partial_changes == []
    p2 = session.get(Product, "P0002")
    assert p2 is not None and p2.active is True

    # Complete run missing P0002 emits removed_product and marks P0002 inactive.
    _, _, complete_changes = seed_day(
        session,
        day2,
        [make_record("P0001", price_minor=1000)],
        complete=True,
        clock=fixed_clock,
    )
    assert len(complete_changes) == 1
    rem = complete_changes[0]
    assert rem.product_id == "P0002"
    assert rem.obs_day == day2
    assert rem.kind == ChangeKind.REMOVED_PRODUCT.value
    assert rem.old_price_minor is None
    assert rem.new_price_minor is None
    assert rem.pct_change_bp is None
    assert rem.old_stock is None
    assert rem.new_stock is None
    assert p2.active is False

    # Next complete day still without P0002 must NOT emit another removal.
    _, _, day3_changes = seed_day(
        session,
        day3,
        [make_record("P0001", price_minor=1000)],
        complete=True,
        clock=fixed_clock,
    )
    assert day3_changes == []


def test_detect_changes_partial_then_complete_same_day_recovery_and_delist(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day0 = date(2026, 1, 1)
    day1 = date(2026, 1, 2)

    seed_day(
        session,
        day0,
        [
            make_record("P0001", price_minor=1000),
            make_record("P0002", price_minor=2000),
            make_record("P0003", price_minor=3000),
        ],
        complete=True,
        clock=fixed_clock,
    )

    # Partial run on day1 sees only P0001 -> no removals yet.
    _, _, partial_changes = seed_day(
        session,
        day1,
        [make_record("P0001", price_minor=1100)],
        complete=False,
        clock=fixed_clock,
    )
    assert [(c.product_id, c.kind) for c in partial_changes] == [
        ("P0001", ChangeKind.PRICE_UP.value)
    ]

    # Complete re-run on day1 recovers P0002 (price drop), while P0003 is genuinely delisted.
    _, stats_full, full_changes = seed_day(
        session,
        day1,
        [
            make_record("P0001", price_minor=1100),
            make_record("P0002", price_minor=1800),
        ],
        complete=True,
        clock=fixed_clock,
    )
    assert len(stats_full.inserted_ids) == 1
    assert {(c.product_id, c.kind) for c in full_changes} == {
        ("P0002", ChangeKind.PRICE_DOWN.value),
        ("P0003", ChangeKind.REMOVED_PRODUCT.value),
    }

    p2 = session.get(Product, "P0002")
    p3 = session.get(Product, "P0003")
    assert p2 is not None and p2.active is True and p2.last_seen_day == day1
    assert p3 is not None and p3.active is False and p3.last_seen_day == day0


def test_detect_changes_relisting_emits_new_product_and_reactivates(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day0 = date(2026, 1, 1)
    day1 = date(2026, 1, 2)
    day2 = date(2026, 1, 3)
    day3 = date(2026, 1, 4)

    seed_day(
        session,
        day0,
        [make_record("P0001", price_minor=1000, stock=StockState.IN_STOCK)],
        complete=True,
        clock=fixed_clock,
    )
    seed_day(
        session,
        day1,
        [make_record("P0002", price_minor=2000, stock=StockState.IN_STOCK)],
        complete=True,
        clock=fixed_clock,
    )
    p1 = session.get(Product, "P0001")
    assert p1 is not None and p1.active is False

    # Re-listed on day2 with different price & stock: emits ONLY new_product and reactivates.
    _, _, relist_changes = seed_day(
        session,
        day2,
        [
            make_record("P0001", price_minor=1500, stock=StockState.OUT_OF_STOCK),
            make_record("P0002", price_minor=2000, stock=StockState.IN_STOCK),
        ],
        complete=True,
        clock=fixed_clock,
    )
    assert len(relist_changes) == 1
    relist = relist_changes[0]
    assert relist.product_id == "P0001"
    assert relist.obs_day == day2
    assert relist.kind == ChangeKind.NEW_PRODUCT.value
    assert relist.old_price_minor is None
    assert relist.new_price_minor == 1500
    assert relist.old_stock is None
    assert relist.new_stock == StockState.OUT_OF_STOCK.value
    assert p1.active is True
    assert p1.last_seen_day == day2
    assert p1.latest_price_minor == 1500

    # Day3 compares normally against day2's re-listed observation.
    _, _, day3_changes = seed_day(
        session,
        day3,
        [
            make_record("P0001", price_minor=1200, stock=StockState.IN_STOCK),
            make_record("P0002", price_minor=2000, stock=StockState.IN_STOCK),
        ],
        complete=True,
        clock=fixed_clock,
    )
    assert {(c.product_id, c.kind) for c in day3_changes} == {
        ("P0001", ChangeKind.PRICE_DOWN.value),
        ("P0001", ChangeKind.BACK_IN_STOCK.value),
    }


def test_detect_changes_uniqueness_on_rerun_and_direct_reinvocation(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day0 = date(2026, 1, 1)
    day1 = date(2026, 1, 2)
    day2 = date(2026, 1, 3)

    seed_day(session, day0, [make_record("P0001", price_minor=1000)], clock=fixed_clock)
    seed_day(session, day1, [make_record("P0002", price_minor=2000)], clock=fixed_clock)

    # Day2 re-lists P0001 and changes P0002 price.
    run2 = make_run(session, clock=fixed_clock)
    stats2 = store_records(
        session,
        run2,
        day2,
        [
            make_record("P0001", price_minor=1400),
            make_record("P0002", price_minor=2500),
        ],
        [],
        fixed_clock,
    )
    first = detect_changes(session, run2, stats2.inserted_ids, complete=True, clock=fixed_clock)
    assert {(c.product_id, c.kind) for c in first} == {
        ("P0001", ChangeKind.NEW_PRODUCT.value),
        ("P0002", ChangeKind.PRICE_UP.value),
    }
    total_changes_before = session.scalar(select(func.count(Change.id)))

    # Direct second call with the same inserted_ids hits ON CONFLICT DO NOTHING -> empty list.
    second = detect_changes(session, run2, stats2.inserted_ids, complete=True, clock=fixed_clock)
    assert second == []
    assert session.scalar(select(func.count(Change.id))) == total_changes_before

    # Full re-run of day2 through store_records + detect_changes also emits nothing.
    _, stats_rerun, rerun_changes = seed_day(
        session,
        day2,
        [
            make_record("P0001", price_minor=1400),
            make_record("P0002", price_minor=2500),
        ],
        complete=True,
        clock=fixed_clock,
    )
    assert stats_rerun.inserted_ids == ()
    assert rerun_changes == []
    assert session.scalar(select(func.count(Change.id))) == total_changes_before


def test_detect_changes_out_of_order_older_day_does_not_rewrite_later_history(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day0 = date(2026, 1, 1)
    day1 = date(2026, 1, 2)
    day2 = date(2026, 1, 3)

    seed_day(session, day0, [make_record("P0001", price_minor=1000)], clock=fixed_clock)
    _, _, day2_changes = seed_day(
        session, day2, [make_record("P0001", price_minor=1200)], clock=fixed_clock
    )
    assert len(day2_changes) == 1
    day2_change_id = day2_changes[0].id
    assert day2_changes[0].old_price_minor == 1000
    assert day2_changes[0].new_price_minor == 1200
    assert day2_changes[0].pct_change_bp == 2000

    # Day1 arrives late (older than latest stored day2).
    _, stats1, day1_changes = seed_day(
        session, day1, [make_record("P0001", price_minor=1100)], complete=True, clock=fixed_clock
    )
    assert len(stats1.inserted_ids) == 1
    assert len(day1_changes) == 1
    assert day1_changes[0].obs_day == day1
    assert day1_changes[0].kind == ChangeKind.PRICE_UP.value
    assert day1_changes[0].old_price_minor == 1000
    assert day1_changes[0].new_price_minor == 1100
    assert day1_changes[0].pct_change_bp == 1000

    # Day2's stored change was NOT re-evaluated or altered.
    reloaded_day2 = session.get(Change, day2_change_id)
    assert reloaded_day2 is not None
    assert reloaded_day2.old_price_minor == 1000
    assert reloaded_day2.new_price_minor == 1200
    assert reloaded_day2.pct_change_bp == 2000

    # Product's latest fields remain on day2, and all 3 observations exist.
    p1 = session.get(Product, "P0001")
    assert p1 is not None
    assert p1.first_seen_day == day0
    assert p1.last_seen_day == day2
    assert p1.latest_price_minor == 1200
    assert p1.active is True
    assert session.scalar(select(func.count(Observation.id))) == 3


def test_detect_changes_out_of_order_before_later_removal_stays_inactive(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day0 = date(2026, 1, 1)
    day1 = date(2026, 1, 2)
    day2 = date(2026, 1, 3)

    seed_day(
        session,
        day0,
        [make_record("P0001", price_minor=1000), make_record("P0002", price_minor=2000)],
        complete=True,
        clock=fixed_clock,
    )
    # Day2 removes P0001.
    seed_day(
        session,
        day2,
        [make_record("P0002", price_minor=2000)],
        complete=True,
        clock=fixed_clock,
    )
    p1 = session.get(Product, "P0001")
    assert p1 is not None and p1.active is False

    # Late arrival of Day1 with P0001 must NOT undo Day2's removal.
    _, _, late_changes = seed_day(
        session,
        day1,
        [make_record("P0001", price_minor=1050)],
        complete=True,
        clock=fixed_clock,
    )
    assert [(c.product_id, c.kind) for c in late_changes] == [("P0001", ChangeKind.PRICE_UP.value)]
    assert p1.active is False
    p2 = session.get(Product, "P0002")
    assert p2 is not None and p2.active is True


def test_detect_changes_complete_rerun_with_zero_new_inserts_still_removes_delisted(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day0 = date(2026, 1, 1)
    day1 = date(2026, 1, 2)

    seed_day(
        session,
        day0,
        [make_record("P0001", price_minor=1000), make_record("P0002", price_minor=2000)],
        complete=True,
        clock=fixed_clock,
    )
    # Partial run on day1 sees P0001 only (no removal yet).
    seed_day(
        session,
        day1,
        [make_record("P0001", price_minor=1000)],
        complete=False,
        clock=fixed_clock,
    )
    # Complete re-run on day1 also sees P0001 only -> zero new observations, but P0002 is removed.
    _, stats_full, full_changes = seed_day(
        session,
        day1,
        [make_record("P0001", price_minor=1000)],
        complete=True,
        clock=fixed_clock,
    )
    assert stats_full.inserted_ids == ()
    assert [(c.product_id, c.kind) for c in full_changes] == [
        ("P0002", ChangeKind.REMOVED_PRODUCT.value)
    ]
    p2 = session.get(Product, "P0002")
    assert p2 is not None and p2.active is False


def test_seed_day_failed_and_partial_runs_never_emit_removed_product(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day0 = date(2026, 1, 1)
    day1 = date(2026, 1, 2)
    day2 = date(2026, 1, 3)

    seed_day(
        session,
        day0,
        [make_record("P0001", price_minor=1000), make_record("P0002", price_minor=2000)],
        complete=True,
        clock=fixed_clock,
    )

    # Failed run (only rejects, zero valid records) even with complete=True must NOT remove items.
    failed_run, failed_stats, failed_changes = seed_day(
        session,
        day1,
        [],
        rejects=[make_reject(product_id="P0001", reason=RejectReason.MISSING_PRICE)],
        complete=True,
        clock=fixed_clock,
    )
    assert failed_run.status == RunStatus.FAILED.value
    assert failed_stats.inserted_ids == ()
    assert failed_changes == []
    p1 = session.get(Product, "P0001")
    p2 = session.get(Product, "P0002")
    assert p1 is not None and p1.active is True
    assert p2 is not None and p2.active is True

    # Partial run (valid record + a reject, even with complete=True) must NOT remove P0002.
    partial_run, _, partial_changes = seed_day(
        session,
        day2,
        [make_record("P0001", price_minor=1000)],
        rejects=[make_reject(product_id="P0002", reason=RejectReason.MISSING_PRICE)],
        complete=True,
        clock=fixed_clock,
    )
    assert partial_run.status == RunStatus.PARTIAL.value
    assert partial_changes == []
    assert p1.active is True
    assert p2.active is True

    # Empty failed run (zero records, zero rejects) even with complete=True must NOT remove items.
    empty_run, _, empty_changes = seed_day(
        session,
        date(2026, 1, 4),
        [],
        complete=True,
        clock=fixed_clock,
    )
    assert empty_run.status == RunStatus.FAILED.value
    assert empty_changes == []
    assert p1.active is True
    assert p2.active is True
