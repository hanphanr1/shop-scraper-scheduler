"""Tests for demo-shop static JS/CSS assets and safety invariants."""

from __future__ import annotations

import re

from fastapi.testclient import TestClient

from demo_shop.app import create_app

_EXTERNAL_URL_RE = re.compile(r"https?://", re.IGNORECASE)
_UNSAFE_DOM_RE = re.compile(r"\b(?:innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval)\b")


def test_static_js_and_css_are_served_without_external_urls() -> None:
    client = TestClient(create_app())

    js_resp = client.get("/static/app.js")
    assert js_resp.status_code == 200
    assert "javascript" in js_resp.headers["content-type"]
    js_text = js_resp.text
    assert js_text.strip()
    assert _EXTERNAL_URL_RE.search(js_text) is None
    assert _UNSAFE_DOM_RE.search(js_text) is None
    assert "textContent" in js_text
    assert "IntersectionObserver" in js_text
    assert "pushState" in js_text

    # Required DOM contract hooks referenced by client code
    for hook in (
        "data-market-date",
        "product-card",
        "data-product-id",
        "product-title",
        "product-brand",
        "product-price",
        "product-stock",
        "load-more",
        "list-error",
        "list-retry",
        "end-of-list",
        "data-total",
        "/api/products",
    ):
        assert hook in js_text

    css_resp = client.get("/static/styles.css")
    assert css_resp.status_code == 200
    assert "text/css" in css_resp.headers["content-type"]
    css_text = css_resp.text
    assert css_text.strip()
    assert _EXTERNAL_URL_RE.search(css_text) is None
    assert "@import" not in css_text.lower()
