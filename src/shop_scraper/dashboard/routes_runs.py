"""Run list, manual trigger, and run detail routes."""

from __future__ import annotations

import hmac
from typing import Any

from fastapi import APIRouter, Request
from starlette.responses import JSONResponse, Response

from shop_scraper.dashboard.deps import (
    display_secrets,
    not_found,
    read_session,
    render,
    wants_fragment,
)
from shop_scraper.dashboard.params import (
    DETAIL_QUERY,
    RUN_STATUS_VALUES,
    RUN_TRIGGER_VALUES,
    RUNS_QUERY,
    NotFoundId,
    ParsedQuery,
    QuerySpec,
    parse_int_id,
    parse_request,
)
from shop_scraper.dashboard.present import format_day, page_href
from shop_scraper.dashboard.queries import get_run_detail, list_runs, page_count
from shop_scraper.netguard import _safe_urlparse
from shop_scraper.schemas import TriggerOutcome

router = APIRouter()
_TRIGGER_QUERY = QuerySpec(enums={}, allow_page=False)


def _format_origin(scheme: str, host: str, port: int | None) -> str:
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def _header_origin(value: str) -> str:
    """Return the origin of a header value, or raise ValueError without echoing it."""
    parsed = _safe_urlparse(value)
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("invalid URL")
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if scheme not in {"http", "https"} or host == "":
        raise ValueError("invalid URL")
    return _format_origin(scheme, host, parsed.port)


def _request_origin(request: Request) -> str:
    url = request.url
    try:
        scheme = url.scheme.lower()
        host = (url.hostname or "").lower()
        port = url.port
    except ValueError:
        raise ValueError("invalid URL") from None
    if scheme not in {"http", "https"} or host == "":
        raise ValueError("invalid URL")
    return _format_origin(scheme, host, port)


def _origins_equal(left: str, right: str) -> bool:
    try:
        left_raw = left.encode("ascii")
        right_raw = right.encode("ascii")
    except UnicodeEncodeError:
        return False
    if len(left_raw) != len(right_raw):
        return False
    return hmac.compare_digest(left_raw, right_raw)


def _trigger_permitted(request: Request) -> bool:
    if request.headers.get("hx-request") != "true":
        return False
    site = request.headers.get("sec-fetch-site")
    if site is not None and site != "same-origin":
        return False
    supplied = request.headers.get("origin")
    if supplied is None or supplied == "":
        supplied = request.headers.get("referer")
    if supplied is None or supplied == "":
        return False
    try:
        actual = _header_origin(supplied)
        expected = _request_origin(request)
    except ValueError:
        return False
    return _origins_equal(actual, expected)


def _runs_context(request: Request, parsed: ParsedQuery) -> dict[str, Any]:
    secrets = display_secrets(request.app.state.settings)
    with read_session(request.app.state.session_factory) as session:
        rows, total = list_runs(session, parsed, secrets)
    fields = {
        "status": parsed.status or "",
        "trigger": parsed.trigger or "",
        "q": parsed.q or "",
        "from": format_day(parsed.from_day),
        "to": format_day(parsed.to_day),
    }
    pages = page_count(total, parsed.per_page)
    return {
        "runs": rows,
        "page": parsed.page,
        "pages": pages,
        "total": total,
        "has_prev": parsed.page > 1,
        "has_next": parsed.page * parsed.per_page < total,
        "prev_href": page_href("/runs", parsed, page=parsed.page - 1, fields=fields),
        "next_href": page_href("/runs", parsed, page=parsed.page + 1, fields=fields),
        "selected_status": parsed.status or "",
        "selected_trigger": parsed.trigger or "",
        "q": parsed.q or "",
        "from_day": format_day(parsed.from_day),
        "to_day": format_day(parsed.to_day),
        "per_page": parsed.per_page,
        "status_options": sorted(RUN_STATUS_VALUES),
        "trigger_options": sorted(RUN_TRIGGER_VALUES),
    }


@router.get("/runs")
def runs_page(request: Request) -> Response:
    parsed = parse_request(request, RUNS_QUERY)
    context = _runs_context(request, parsed)
    template = "runs_region.html" if wants_fragment(request) else "runs.html"
    return render(request, template, context)


@router.api_route("/runs/trigger", methods=["GET", "POST"])
def trigger_run(request: Request) -> Response:
    if request.method != "POST":
        return JSONResponse({"error": "method_not_allowed"}, status_code=405)
    parse_request(request, _TRIGGER_QUERY)
    if not _trigger_permitted(request):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    outcome = request.app.state.run_trigger()
    if outcome == TriggerOutcome.BUSY:
        return JSONResponse({"error": "busy"}, status_code=409)
    context = _runs_context(request, ParsedQuery())
    return render(request, "runs_list.html", context, status_code=202)


@router.get("/runs/{run_id}")
def run_detail(request: Request, run_id: str) -> Response:
    try:
        pk = parse_int_id(run_id)
    except NotFoundId:
        return not_found(request)
    parse_request(request, DETAIL_QUERY)
    secrets = display_secrets(request.app.state.settings)
    with read_session(request.app.state.session_factory) as session:
        detail = get_run_detail(session, pk, secrets)
    if detail is None:
        return not_found(request)
    return render(request, "run_detail.html", {"detail": detail})
