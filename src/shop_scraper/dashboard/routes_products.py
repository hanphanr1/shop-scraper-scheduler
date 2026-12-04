"""Product list and product detail routes."""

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
    ACTIVE_VALUES,
    DETAIL_QUERY,
    PRODUCTS_QUERY,
    NotFoundId,
    parse_product_id,
    parse_request,
)
from shop_scraper.dashboard.present import page_href
from shop_scraper.dashboard.queries import get_product_detail, list_products, page_count

router = APIRouter()


@router.get("/products")
def products_page(request: Request) -> Response:
    parsed = parse_request(request, PRODUCTS_QUERY)
    secrets = display_secrets(request.app.state.settings)
    with read_session(request.app.state.session_factory) as session:
        rows, total = list_products(session, parsed, secrets)
    fields = {"q": parsed.q or "", "active": parsed.active or ""}
    context = {
        "products": rows,
        "page": parsed.page,
        "pages": page_count(total, parsed.per_page),
        "total": total,
        "has_prev": parsed.page > 1,
        "has_next": parsed.page * parsed.per_page < total,
        "prev_href": page_href("/products", parsed, page=parsed.page - 1, fields=fields),
        "next_href": page_href("/products", parsed, page=parsed.page + 1, fields=fields),
        "q": parsed.q or "",
        "selected_active": parsed.active or "",
        "per_page": parsed.per_page,
        "active_options": sorted(ACTIVE_VALUES),
    }
    template = "products_region.html" if wants_fragment(request) else "products.html"
    return render(request, template, context)


@router.get("/products/{product_id}")
def product_detail(request: Request, product_id: str) -> Response:
    try:
        pk = parse_product_id(product_id)
    except NotFoundId:
        return not_found(request)
    parse_request(request, DETAIL_QUERY)
    secrets = display_secrets(request.app.state.settings)
    with read_session(request.app.state.session_factory) as session:
        detail = get_product_detail(session, pk, secrets)
    if detail is None:
        return not_found(request)
    return render(request, "product_detail.html", {"detail": detail})
