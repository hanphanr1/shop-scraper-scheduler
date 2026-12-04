"""Change feed routes."""

from __future__ import annotations

from fastapi import APIRouter, Request
from starlette.responses import Response

from shop_scraper.dashboard.deps import render
from shop_scraper.dashboard.params import CHANGES_QUERY, parse_request

router = APIRouter()


@router.get("/changes")
def changes_page(request: Request) -> Response:
    parse_request(request, CHANGES_QUERY)
    return render(request, "changes.html")
