"""Stored markup stays inert and templates carry no inline active content (AC26, AC27)."""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from shop_scraper.dashboard.app import TEMPLATES_DIR
from tests.storage.builders import make_alert, make_record, seed_day

_SCRIPT_TAG = re.compile(r"<script\b([^>]*)>", re.IGNORECASE)
_STYLE_TAG = re.compile(r"<style\b", re.IGNORECASE)
_STYLE_ATTR = re.compile(r"(?:^|[\s<])style\s*=", re.IGNORECASE)
_HANDLER_ATTR = re.compile(r"(?:^|[\s<])on[a-z]+\s*=", re.IGNORECASE)
_SAFE_FILTER = re.compile(r"\|\s*safe\b")
_MARKUP = re.compile(r"\bMarkup\s*\(")


def test_templates_have_no_inline_active_content() -> None:
    paths = sorted(Path(TEMPLATES_DIR).glob("*.html"))
    assert paths
    for path in paths:
        text = path.read_text(encoding="utf-8")
        assert _STYLE_TAG.search(text) is None, path.name
        assert _STYLE_ATTR.search(text) is None, path.name
        assert _HANDLER_ATTR.search(text) is None, path.name
        assert _SAFE_FILTER.search(text) is None, path.name
        assert _MARKUP.search(text) is None, path.name
        for match in _SCRIPT_TAG.finditer(text):
            assert "src=" in match.group(1), path.name


def test_stored_markup_title_is_escaped(session: Session, client: TestClient) -> None:
    hostile = "<script>alert(1)</script>"
    run, _stats, changes = seed_day(
        session,
        date(2026, 1, 1),
        [make_record("P0001", title=hostile, brand="Northwind Gear")],
    )
    make_alert(session, changes[0])
    session.commit()

    # The runs list has no product title. Every page that renders one must escape it.
    paths = [
        "/products",
        "/products/P0001",
        "/changes",
        "/alerts",
        f"/runs/{run.id}",
    ]
    for path in paths:
        response = client.get(path)
        assert response.status_code == 200, path
        assert hostile not in response.text, path
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in response.text, path
