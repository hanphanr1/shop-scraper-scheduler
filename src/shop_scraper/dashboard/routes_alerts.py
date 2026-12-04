"""Alert history routes."""

from __future__ import annotations

from fastapi import APIRouter, Request
from starlette.responses import Response

from shop_scraper.dashboard.deps import render
from shop_scraper.dashboard.params import ALERTS_QUERY, parse_request

router = APIRouter()


@router.get("/alerts")
def alerts_page(request: Request) -> Response:
    parse_request(request, ALERTS_QUERY)
    return render(request, "alerts.html")
