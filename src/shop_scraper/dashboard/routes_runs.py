"""Run list and run detail routes."""

from __future__ import annotations

from fastapi import APIRouter, Request
from starlette.responses import Response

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
    parse_int_id,
    parse_request,
)
from shop_scraper.dashboard.present import format_day, page_href
from shop_scraper.dashboard.queries import get_run_detail, list_runs, page_count

router = APIRouter()


@router.get("/runs")
def runs_page(request: Request) -> Response:
    parsed = parse_request(request, RUNS_QUERY)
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
    context = {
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
    template = "runs_region.html" if wants_fragment(request) else "runs.html"
    return render(request, template, context)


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
