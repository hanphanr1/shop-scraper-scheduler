"""Product list and product detail routes."""

from __future__ import annotations

from fastapi import APIRouter, Request
from starlette.responses import Response

from shop_scraper.dashboard.deps import not_found, read_session, render
from shop_scraper.dashboard.params import (
    DETAIL_QUERY,
    PRODUCTS_QUERY,
    NotFoundId,
    parse_product_id,
    parse_request,
)
from shop_scraper.db.models import Product

router = APIRouter()


@router.get("/products")
def products_page(request: Request) -> Response:
    parse_request(request, PRODUCTS_QUERY)
    return render(request, "products.html")


@router.get("/products/{product_id}")
def product_detail(request: Request, product_id: str) -> Response:
    try:
        pk = parse_product_id(product_id)
    except NotFoundId:
        return not_found(request)
    parse_request(request, DETAIL_QUERY)
    with read_session(request.app.state.session_factory) as session:
        row = session.get(Product, pk)
    if row is None:
        return not_found(request)
    return render(request, "product_detail.html", {"product_id": pk})
