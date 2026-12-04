"""Run list and run detail routes."""

from __future__ import annotations

from fastapi import APIRouter, Request
from starlette.responses import Response

from shop_scraper.dashboard.deps import not_found, read_session, render
from shop_scraper.dashboard.params import (
    DETAIL_QUERY,
    RUNS_QUERY,
    NotFoundId,
    parse_int_id,
    parse_request,
)
from shop_scraper.db.models import Run

router = APIRouter()


@router.get("/runs")
def runs_page(request: Request) -> Response:
    parse_request(request, RUNS_QUERY)
    return render(request, "runs.html")


@router.get("/runs/{run_id}")
def run_detail(request: Request, run_id: str) -> Response:
    try:
        pk = parse_int_id(run_id)
    except NotFoundId:
        return not_found(request)
    parse_request(request, DETAIL_QUERY)
    with read_session(request.app.state.session_factory) as session:
        row = session.get(Run, pk)
    if row is None:
        return not_found(request)
    return render(request, "run_detail.html", {"run_id": pk})
