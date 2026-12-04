"""Runs list, filters, pagination, fragments, and run detail (AC25)."""

from __future__ import annotations

from datetime import UTC, date, datetime

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.orm import Session, sessionmaker
from tests.storage.builders import make_record, make_reject, make_run, seed_day

from shop_scraper.config import Settings
from shop_scraper.dashboard.app import create_app
from shop_scraper.schemas import RunStatus, RunTrigger, TriggerOutcome


def _seed(session: Session) -> tuple[int, int, int]:
    first, _, _ = seed_day(
        session,
        date(2026, 1, 1),
        [make_record("P0001")],
        trigger=RunTrigger.CLI,
    )
    second, _, _ = seed_day(
        session,
        date(2026, 1, 2),
        [make_record("P0002", title="Cedar Canvas Tent")],
        rejects=[make_reject(detail="missing price element")],
        complete=False,
        trigger=RunTrigger.SCHEDULER,
    )
    failed = make_run(
        session,
        status=RunStatus.FAILED,
        trigger=RunTrigger.DEMO,
        obs_day=date(2026, 1, 3),
        started_at=datetime(2026, 1, 3, 0, 0, tzinfo=UTC),
        finished_at=datetime(2026, 1, 3, 0, 5, tzinfo=UTC),
        attempts=2,
        error_code="navigation_failed",
        error_message="upstream timeout",
    )
    session.commit()
    return first.id, second.id, failed.id


def test_runs_list_shows_rows_partial_label_filters_and_pages(
    session: Session,
    client: TestClient,
) -> None:
    first_id, partial_id, failed_id = _seed(session)

    page = client.get("/runs")
    assert page.status_code == 200
    assert "<!doctype html>" in page.text.lower()
    for run_id in (first_id, partial_id, failed_id):
        assert f"/runs/{run_id}" in page.text
    assert "Partial" in page.text
    assert "Success" in page.text
    assert "navigation_failed" in page.text

    only_partial = client.get("/runs", params={"status": "partial"})
    assert f"/runs/{partial_id}" in only_partial.text
    assert f"/runs/{first_id}" not in only_partial.text
    assert f"/runs/{failed_id}" not in only_partial.text

    only_day = client.get("/runs", params={"from": "2026-01-03", "to": "2026-01-03"})
    assert f"/runs/{failed_id}" in only_day.text
    assert f"/runs/{partial_id}" not in only_day.text

    by_code = client.get("/runs", params={"q": "navigation"})
    assert f"/runs/{failed_id}" in by_code.text
    assert f"/runs/{first_id}" not in by_code.text

    wildcard = client.get("/runs", params={"q": "%"})
    assert f"/runs/{failed_id}" not in wildcard.text
    assert "No runs yet" in wildcard.text

    middle = client.get("/runs", params={"page": 2, "per_page": 1})
    assert f"/runs/{partial_id}" in middle.text
    assert f"/runs/{failed_id}" not in middle.text
    assert f"/runs/{first_id}" not in middle.text
    assert "Page 2" in middle.text


def test_runs_fragment_and_history_restore(session: Session, client: TestClient) -> None:
    first_id, _, _ = _seed(session)

    fragment = client.get("/runs", headers={"HX-Request": "true"})
    assert fragment.status_code == 200
    assert "<!doctype html>" not in fragment.text.lower()
    assert f"/runs/{first_id}" in fragment.text
    assert fragment.headers["vary"] == "HX-Request, HX-History-Restore-Request"

    restore = client.get(
        "/runs",
        headers={"HX-Request": "true", "HX-History-Restore-Request": "true"},
    )
    assert "<!doctype html>" in restore.text.lower()
    assert f"/runs/{first_id}" in restore.text


def test_run_detail_shows_counts_rejects_changes_and_hides_credentials(
    session: Session,
    settings: Settings,
    session_factory: sessionmaker[Session],
) -> None:
    token = "synth-run-token-abc123"
    first, _, _ = seed_day(session, date(2026, 1, 1), [make_record("P0001")])
    partial, _, _ = seed_day(
        session,
        date(2026, 1, 2),
        [make_record("P0002")],
        rejects=[
            make_reject(
                detail=f"see http://user:marker@127.0.0.1/bot{token}/sendMessage",
            )
        ],
        complete=False,
    )
    partial.error_message = f"failed http://user:marker@127.0.0.1/bot{token}/sendMessage"
    partial.error_code = "navigation_failed"
    session.commit()

    configured = Settings(
        database_url=settings.database_url,
        data_dir=settings.data_dir,
        export_dir=settings.export_dir,
        chat_base_url="http://127.0.0.1:8612",
        chat_bot_token=SecretStr(token),
        chat_id="42",
    )
    app = create_app(configured, session_factory, lambda: TriggerOutcome.STARTED)
    client = TestClient(app, base_url="http://127.0.0.1")

    success = client.get(f"/runs/{first.id}")
    assert success.status_code == 200
    assert "Success" in success.text
    assert "P0001" in success.text
    assert "new_product" in success.text
    assert "Observations inserted" in success.text

    detail = client.get(f"/runs/{partial.id}")
    assert detail.status_code == 200
    assert "Partial" in detail.text
    assert "missing_price" in detail.text
    assert "navigation_failed" in detail.text
    assert "bot[REDACTED]" in detail.text
    assert token not in detail.text
    assert "marker" not in detail.text
    for value in detail.headers.values():
        assert token not in value
        assert "marker" not in value
