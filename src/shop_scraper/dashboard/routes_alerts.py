"""Alert history routes."""

from __future__ import annotations

from fastapi import APIRouter, Request
from starlette.responses import Response

from shop_scraper.dashboard.deps import display_secrets, read_session, render, wants_fragment
from shop_scraper.dashboard.params import ALERT_STATUS_VALUES, ALERTS_QUERY, parse_request
from shop_scraper.dashboard.present import page_href
from shop_scraper.dashboard.queries import list_alerts, page_count

router = APIRouter()


@router.get("/alerts")
def alerts_page(request: Request) -> Response:
    parsed = parse_request(request, ALERTS_QUERY)
    secrets = display_secrets(request.app.state.settings)
    with read_session(request.app.state.session_factory) as session:
        rows, total = list_alerts(session, parsed, secrets)
    fields = {"status": parsed.status or ""}
    context = {
        "alerts": rows,
        "page": parsed.page,
        "pages": page_count(total, parsed.per_page),
        "has_prev": parsed.page > 1,
        "has_next": parsed.page * parsed.per_page < total,
        "prev_href": page_href("/alerts", parsed, page=parsed.page - 1, fields=fields),
        "next_href": page_href("/alerts", parsed, page=parsed.page + 1, fields=fields),
        "selected_status": parsed.status or "",
        "per_page": parsed.per_page,
        "status_options": sorted(ALERT_STATUS_VALUES),
    }
    template = "alerts_region.html" if wants_fragment(request) else "alerts.html"
    return render(request, template, context)
