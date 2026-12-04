"""Headless Chromium coverage for the run-history dashboard (AC29)."""

from __future__ import annotations

from datetime import date

import pytest
from playwright.sync_api import ConsoleMessage, Page, sync_playwright
from tests.storage.builders import make_record, make_run, seed_day

from shop_scraper.config import Settings
from shop_scraper.dashboard.app import create_app
from shop_scraper.db.engine import init_db, make_engine, make_session_factory
from shop_scraper.localserver import serve_in_thread
from shop_scraper.schemas import RunStatus, RunTrigger, TriggerOutcome

pytestmark = pytest.mark.browser

_STUB = "dashboard-stub"
_CSP_INIT = """
window.__cspViolations = [];
document.addEventListener("securitypolicyviolation", (event) => {
  window.__cspViolations.push(
    String(event.violatedDirective) + " " + String(event.blockedURI)
  );
});
"""


def _record_console(message: ConsoleMessage, errors: list[str]) -> None:
    if message.type == "error":
        errors.append(message.text)


def _visit(page: Page, base_url: str, path: str) -> None:
    response = page.goto(f"{base_url}{path}", wait_until="load")
    assert response is not None
    assert response.status == 200, path
    page.wait_for_function("() => window.htmx !== undefined")


def test_dashboard_pages_load_clean_and_run_now_inserts_a_row(
    browser_settings: Settings,
) -> None:
    engine = make_engine(browser_settings.database_url)
    factory = make_session_factory(engine)
    init_db(engine)
    with factory() as session:
        run, _stats, _changes = seed_day(
            session,
            date(2026, 1, 1),
            [make_record("P0001", title="Cedar Canvas Tent")],
        )
        session.commit()
        run_id = run.id

    def trigger() -> TriggerOutcome:
        write = factory()
        try:
            make_run(
                write,
                target_url="http://127.0.0.1/",
                trigger=RunTrigger.DASHBOARD,
                status=RunStatus.SUCCESS,
                error_code=_STUB,
            )
            write.commit()
        finally:
            write.close()
        return TriggerOutcome.STARTED

    app = create_app(browser_settings, factory, trigger)
    console_errors: list[str] = []
    page_errors: list[str] = []
    try:
        with (
            serve_in_thread(app, host="127.0.0.1", port=0) as base_url,
            sync_playwright() as playwright,
        ):
            browser = playwright.chromium.launch(headless=True)
            try:
                context = browser.new_context()
                context.add_init_script(_CSP_INIT)
                page = context.new_page()
                page.on(
                    "console",
                    lambda message: _record_console(message, console_errors),
                )
                page.on("pageerror", lambda error: page_errors.append(str(error)))

                _visit(page, base_url, "/runs")
                assert page.locator("#run-now").inner_text() == "Run now"
                _visit(page, base_url, "/products")
                assert page.get_by_text("Cedar Canvas Tent").count() >= 1
                _visit(page, base_url, "/products/P0001")
                _visit(page, base_url, "/changes")
                _visit(page, base_url, "/alerts")
                _visit(page, base_url, f"/runs/{run_id}")

                _visit(page, base_url, "/runs")
                page.locator("#run-now").click()
                page.locator("#runs-list").get_by_text(_STUB).wait_for()

                violations = page.evaluate("() => window.__cspViolations")
                assert console_errors == []
                assert page_errors == []
                assert violations == []
            finally:
                browser.close()
    finally:
        engine.dispose()
