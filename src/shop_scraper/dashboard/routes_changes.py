"""Change feed routes."""

from __future__ import annotations

from fastapi import APIRouter, Request
from starlette.responses import Response

from shop_scraper.dashboard.deps import display_secrets, read_session, render, wants_fragment
from shop_scraper.dashboard.params import CHANGE_KIND_VALUES, CHANGES_QUERY, parse_request
from shop_scraper.dashboard.present import format_day, page_href
from shop_scraper.dashboard.queries import list_changes, page_count

router = APIRouter()


@router.get("/changes")
def changes_page(request: Request) -> Response:
    parsed = parse_request(request, CHANGES_QUERY)
    secrets = display_secrets(request.app.state.settings)
    with read_session(request.app.state.session_factory) as session:
        rows, total = list_changes(session, parsed, secrets)
    fields = {
        "kind": parsed.kind or "",
        "product_id": parsed.product_id or "",
        "q": parsed.q or "",
        "from": format_day(parsed.from_day),
        "to": format_day(parsed.to_day),
    }
    context = {
        "changes": rows,
        "page": parsed.page,
        "pages": page_count(total, parsed.per_page),
        "has_prev": parsed.page > 1,
        "has_next": parsed.page * parsed.per_page < total,
        "prev_href": page_href("/changes", parsed, page=parsed.page - 1, fields=fields),
        "next_href": page_href("/changes", parsed, page=parsed.page + 1, fields=fields),
        "selected_kind": parsed.kind or "",
        "product_id": parsed.product_id or "",
        "q": parsed.q or "",
        "from_day": format_day(parsed.from_day),
        "to_day": format_day(parsed.to_day),
        "per_page": parsed.per_page,
        "kind_options": sorted(CHANGE_KIND_VALUES),
    }
    template = "changes_region.html" if wants_fragment(request) else "changes.html"
    return render(request, template, context)
