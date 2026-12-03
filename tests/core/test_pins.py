"""Verify pinned dependency versions."""

from __future__ import annotations

import importlib.metadata
import tomllib
from pathlib import Path

EXPECTED_PLAYWRIGHT_VERSION = "1.65.3"
REPO_ROOT = Path(__file__).resolve().parents[2]


def test_pyproject_pins_exact_playwright_version() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps: list[str] = pyproject["project"]["dependencies"]
    assert f"playwright=={EXPECTED_PLAYWRIGHT_VERSION}" in deps


def test_installed_playwright_version_matches_pin() -> None:
    assert importlib.metadata.version("playwright") == EXPECTED_PLAYWRIGHT_VERSION
