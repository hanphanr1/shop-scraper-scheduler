"""Vendored htmx 2.0.4 pin, licence, and page configuration."""

from __future__ import annotations

import base64
import hashlib

from fastapi.testclient import TestClient
from sqlalchemy import Engine

from shop_scraper.config import Settings
from shop_scraper.dashboard.app import STATIC_DIR, TEMPLATES_DIR, create_app
from shop_scraper.db.engine import make_session_factory
from shop_scraper.schemas import TriggerOutcome

HTMX_SHA256 = "e209dda5c8235479f3166defc7750e1dbcd5a5c1808b7792fc2e6733768fb447"
HTMX_SIZE = 50_917
HTMX_PATH = STATIC_DIR / "vendor" / "htmx.min.js"
LICENSE_PATH = STATIC_DIR / "vendor" / "LICENSE"


def test_htmx_file_matches_pinned_digest_and_page_integrity(
    settings: Settings, engine: Engine
) -> None:
    data = HTMX_PATH.read_bytes()
    assert len(data) == HTMX_SIZE
    assert hashlib.sha256(data).hexdigest() == HTMX_SHA256
    assert b"\x00" not in data

    licence = LICENSE_PATH.read_text(encoding="utf-8")
    assert "Zero-Clause BSD" in licence
    assert len(licence) > 0

    integrity = "sha256-" + base64.b64encode(bytes.fromhex(HTMX_SHA256)).decode("ascii")
    template = (TEMPLATES_DIR / "base.html").read_text(encoding="utf-8")
    assert f'integrity="{integrity}"' in template
    assert 'src="/static/vendor/htmx.min.js"' in template
    assert 'name="htmx-config"' in template
    assert "includeIndicatorStyles" in template
    assert "false" in template
    assert "allowEval" in template

    app = create_app(settings, make_session_factory(engine), lambda: TriggerOutcome.STARTED)
    client = TestClient(app, base_url="http://127.0.0.1")
    page = client.get("/runs")
    assert page.status_code == 200
    assert integrity in page.text
    assert "includeIndicatorStyles" in page.text
    assert '"allowEval":false' in page.text or '"allowEval": false' in page.text

    script = client.get("/static/vendor/htmx.min.js")
    assert script.status_code == 200
    assert script.content == data
    assert script.headers["x-content-type-options"] == "nosniff"
