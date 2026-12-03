"""Static tests for .env.example placeholders and CI workflow hardening."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from shop_scraper.config import Settings, ShopConfig

REPO_ROOT = Path(__file__).resolve().parents[2]
SHA_PIN_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40}$")
REAL_SECRET_RE = re.compile(r"^(?:\d{8,}:[A-Za-z0-9_-]{25,}|ghp_|github_pat_|sk-|xox[baprs]-)")


def _parse_env_example(path: Path) -> dict[str, str]:
    entries: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        assert "=" in line, f"Malformed .env.example line: {raw_line!r}"
        key, value = line.split("=", 1)
        entries[key.strip()] = value.strip()
    return entries


def test_env_example_documents_all_settings_with_placeholders_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_example = REPO_ROOT / ".env.example"
    assert env_example.is_file()
    entries = _parse_env_example(env_example)

    expected_scraper_keys = {f"SCRAPER_{name.upper()}" for name in Settings.model_fields}
    expected_shop_keys = {f"SHOP_{name.upper()}" for name in ShopConfig.model_fields}
    expected = expected_scraper_keys | expected_shop_keys
    assert expected.issubset(entries.keys()), (
        f"Missing keys in .env.example: {sorted(expected - entries.keys())}"
    )

    for key, value in entries.items():
        assert not REAL_SECRET_RE.match(value), f"Key {key} looks like a real secret"
        if any(marker in key for marker in ("TOKEN", "SECRET", "PASSWORD", "API_KEY")):
            assert value == "" or value.startswith("replace-with-"), (
                f"Secret key {key} must be empty or a replace-with-* placeholder, got {value!r}"
            )

    # Confirm all values from .env.example parse cleanly through Settings and ShopConfig
    for key, value in entries.items():
        monkeypatch.setenv(key, value)
    s = Settings()
    shop = ShopConfig()
    assert s.target_url == "http://127.0.0.1:8611/"
    assert shop.host == "127.0.0.1"


def test_ci_workflow_pins_actions_permissions_and_matrix() -> None:
    ci_file = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    assert ci_file.is_file()
    data: dict[str, Any] = yaml.safe_load(ci_file.read_text(encoding="utf-8"))

    assert data.get("permissions") == {"contents": "read"}

    jobs: dict[str, Any] = data["jobs"]
    assert "check" in jobs
    check_job = jobs["check"]
    matrix_versions = check_job["strategy"]["matrix"]["python-version"]
    assert set(matrix_versions) == {"3.11", "3.12"}

    steps: list[dict[str, Any]] = check_job["steps"]
    uses_steps = [step["uses"] for step in steps if "uses" in step]
    assert len(uses_steps) >= 2
    for uses in uses_steps:
        assert SHA_PIN_RE.match(uses), f"Action not pinned to 40-hex commit SHA: {uses!r}"

    setup_uv_steps = [s for s in steps if s.get("uses", "").startswith("astral-sh/setup-uv@")]
    assert len(setup_uv_steps) == 1
    assert setup_uv_steps[0]["with"]["version"] == "0.13.12"

    run_commands = [step.get("run", "") for step in steps]
    assert any("make check" in cmd for cmd in run_commands)
