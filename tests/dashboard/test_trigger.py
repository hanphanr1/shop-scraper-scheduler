"""POST /runs/trigger accepts only a same-origin htmx request (AC28)."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from starlette.responses import Response
from tests.storage.builders import make_run

from shop_scraper.config import Settings
from shop_scraper.dashboard.app import CSP, create_app
from shop_scraper.dashboard.routes_runs import _header_origin
from shop_scraper.db.engine import make_session_factory
from shop_scraper.schemas import RunStatus, RunTrigger, TriggerOutcome

_MARKER = "marker"
_SOLIDUS = "\uff0f"


def _credential_url(suffix: str) -> str:
    """Build a userinfo URL without leaving a bare user host in the source."""
    return "http://" + "user:" + _MARKER + "@127.0.0.1" + suffix


def _client(
    settings: Settings,
    engine: Engine,
    trigger: Callable[[], TriggerOutcome],
) -> TestClient:
    app = create_app(settings, make_session_factory(engine), trigger)
    return TestClient(app, base_url="http://127.0.0.1")


def _counting(outcome: TriggerOutcome) -> tuple[Callable[[], TriggerOutcome], dict[str, int]]:
    calls = {"n": 0}

    def trigger() -> TriggerOutcome:
        calls["n"] += 1
        return outcome

    return trigger, calls


def _assert_clean(response: Response, *needles: str, html: bool) -> None:
    assert response.headers["content-security-policy"] == CSP
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-frame-options"] == "DENY"
    assert "location" not in {name.lower() for name in response.headers}
    if html:
        assert "text/html" in response.headers["content-type"]
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["vary"] == "HX-Request, HX-History-Restore-Request"
    blob = response.text + "\n" + "\n".join(response.headers.values())
    for needle in needles:
        assert needle not in blob


def test_run_now_button_posts_outside_the_filter_form(client: TestClient) -> None:
    response = client.get("/runs")
    assert response.status_code == 200
    html = response.text
    head, _form, _rest = html.partition("<form")
    assert 'id="run-now"' in head
    assert 'type="button"' in head
    assert 'hx-post="/runs/trigger"' in head
    assert 'hx-target="#runs-list"' in head
    assert 'hx-swap="outerHTML"' in head
    assert ">Run now</button>" in head


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Origin": "http://127.0.0.1", "Sec-Fetch-Site": "same-origin"},
        {"HX-Request": "false", "Origin": "http://127.0.0.1"},
        {"HX-Request": "true"},
        {"HX-Request": "true", "Origin": "http://example.com"},
        {"HX-Request": "true", "Referer": "http://example.com/runs"},
        {
            "HX-Request": "true",
            "Origin": "http://127.0.0.1",
            "Sec-Fetch-Site": "cross-site",
        },
        {
            "HX-Request": "true",
            "Origin": "http://127.0.0.1",
            "Sec-Fetch-Site": "same-site",
        },
    ],
)
def test_trigger_rejects_incomplete_or_cross_origin_requests(
    settings: Settings,
    engine: Engine,
    headers: dict[str, str],
) -> None:
    trigger, calls = _counting(TriggerOutcome.STARTED)
    client = _client(settings, engine, trigger)
    response = client.post("/runs/trigger", headers=headers, follow_redirects=False)

    assert response.status_code == 403
    assert response.json() == {"error": "forbidden"}
    assert calls["n"] == 0
    _assert_clean(response, "example.com", html=False)


def test_malformed_origin_parser_does_not_echo_input() -> None:
    hostile = _credential_url(_SOLIDUS + "path")
    with pytest.raises(ValueError) as caught:
        _header_origin(hostile)
    assert str(caught.value) == "invalid URL"
    rendered = f"{caught.value!s} {caught.value!r}"
    assert _MARKER not in rendered
    assert _SOLIDUS not in rendered


@pytest.mark.parametrize(
    ("header_name", "value"),
    [
        ("Origin", _credential_url("/path")),
        ("Referer", _credential_url("/path")),
    ],
)
def test_credential_or_malformed_origin_is_not_echoed(
    settings: Settings,
    engine: Engine,
    header_name: str,
    value: str,
) -> None:
    trigger, calls = _counting(TriggerOutcome.STARTED)
    client = _client(settings, engine, trigger)
    response = client.post(
        "/runs/trigger",
        headers={
            "HX-Request": "true",
            header_name: value,
            "Sec-Fetch-Site": "same-origin",
        },
        follow_redirects=False,
    )

    assert response.status_code == 403
    assert response.json() == {"error": "forbidden"}
    assert calls["n"] == 0
    _assert_clean(response, _MARKER, _SOLIDUS, "user:", html=False)


def test_trigger_rejects_unexpected_query_keys(settings: Settings, engine: Engine) -> None:
    trigger, calls = _counting(TriggerOutcome.STARTED)
    client = _client(settings, engine, trigger)
    secret = "synth-trigger-query-secret"
    response = client.post(
        f"/runs/trigger?extra={secret}",
        headers={
            "HX-Request": "true",
            "Origin": "http://127.0.0.1",
            "Sec-Fetch-Site": "same-origin",
        },
        follow_redirects=False,
    )

    assert response.status_code == 422
    assert response.json() == {"error": "invalid_query"}
    assert calls["n"] == 0
    _assert_clean(response, secret, html=False)


def test_get_trigger_is_method_not_allowed(settings: Settings, engine: Engine) -> None:
    trigger, calls = _counting(TriggerOutcome.STARTED)
    client = _client(settings, engine, trigger)
    response = client.get("/runs/trigger", follow_redirects=False)

    assert response.status_code == 405
    assert response.json() == {"error": "method_not_allowed"}
    assert calls["n"] == 0
    _assert_clean(response, html=False)


def test_trigger_trailing_slash_is_not_a_redirect(settings: Settings, engine: Engine) -> None:
    trigger, calls = _counting(TriggerOutcome.STARTED)
    client = _client(settings, engine, trigger)
    secret = "synth-trigger-slash-secret"
    response = client.post(
        "/runs/trigger/",
        headers={"HX-Request": "true", "Origin": "http://127.0.0.1", "X-Token": secret},
        follow_redirects=False,
    )

    assert response.status_code == 404
    assert calls["n"] == 0
    _assert_clean(response, secret, html=True)
    assert "Not found" in response.text


def test_busy_trigger_returns_409(settings: Settings, engine: Engine) -> None:
    trigger, calls = _counting(TriggerOutcome.BUSY)
    client = _client(settings, engine, trigger)
    response = client.post(
        "/runs/trigger",
        headers={
            "HX-Request": "true",
            "Origin": "http://127.0.0.1",
            "Sec-Fetch-Site": "same-origin",
        },
        follow_redirects=False,
    )

    assert response.status_code == 409
    assert response.json() == {"error": "busy"}
    assert calls["n"] == 1
    _assert_clean(response, html=False)


@pytest.mark.parametrize(
    "headers",
    [
        {"HX-Request": "true", "Origin": "http://127.0.0.1", "Sec-Fetch-Site": "same-origin"},
        {"HX-Request": "true", "Origin": "http://127.0.0.1"},
        {"HX-Request": "true", "Referer": "http://127.0.0.1/runs"},
        {"HX-Request": "true", "Origin": "http://127.0.0.1:80", "Sec-Fetch-Site": "same-origin"},
    ],
)
def test_started_trigger_returns_the_runs_list(
    settings: Settings,
    engine: Engine,
    headers: dict[str, str],
) -> None:
    calls = {"n": 0}

    def trigger() -> TriggerOutcome:
        calls["n"] += 1
        factory = make_session_factory(engine)
        session = factory()
        try:
            make_run(
                session,
                target_url="http://127.0.0.1/",
                trigger=RunTrigger.DASHBOARD,
                status=RunStatus.SUCCESS,
                error_code="dashboard-stub",
            )
            session.commit()
        finally:
            session.close()
        return TriggerOutcome.STARTED

    client = _client(settings, engine, trigger)
    response = client.post("/runs/trigger", headers=headers, follow_redirects=False)

    assert response.status_code == 202
    assert calls["n"] == 1
    assert "<!doctype" not in response.text.lower()
    assert 'id="runs-list"' in response.text
    assert "dashboard-stub" in response.text
    assert "No runs yet." not in response.text
    _assert_clean(response, html=True)
