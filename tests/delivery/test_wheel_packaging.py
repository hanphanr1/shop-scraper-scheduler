"""Static tests verifying wheel packaging includes dashboard and demo-shop assets."""

from __future__ import annotations

import subprocess
import tomllib
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DASHBOARD_DIR = REPO_ROOT / "src" / "shop_scraper" / "dashboard"
DEMO_SHOP_STATIC_DIR = REPO_ROOT / "src" / "demo_shop" / "static"


def test_pyproject_explicitly_includes_dashboard_and_shop_assets() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    wheel_cfg = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]

    assert set(wheel_cfg["packages"]) >= {
        "src/shop_scraper",
        "src/demo_shop",
        "src/mock_chat",
    }

    artifacts = set(wheel_cfg.get("artifacts", []))
    assert "src/shop_scraper/dashboard/templates/**" in artifacts
    assert "src/shop_scraper/dashboard/static/**" in artifacts
    assert "src/demo_shop/static/**" in artifacts


def test_built_wheel_contains_all_dashboard_templates_and_static_assets(tmp_path: Path) -> None:
    result = subprocess.run(
        ["uv", "build", "--wheel", "--offline", "--out-dir", str(tmp_path)],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0

    wheels = list(tmp_path.glob("*.whl"))
    assert len(wheels) == 1

    with zipfile.ZipFile(wheels[0]) as zf:
        members = set(zf.namelist())

    expected_templates = {
        f"shop_scraper/dashboard/templates/{p.relative_to(DASHBOARD_DIR / 'templates').as_posix()}"
        for p in (DASHBOARD_DIR / "templates").rglob("*")
        if p.is_file()
    }
    expected_dashboard_static = {
        f"shop_scraper/dashboard/static/{p.relative_to(DASHBOARD_DIR / 'static').as_posix()}"
        for p in (DASHBOARD_DIR / "static").rglob("*")
        if p.is_file()
    }
    expected_shop_static = {
        f"demo_shop/static/{p.relative_to(DEMO_SHOP_STATIC_DIR).as_posix()}"
        for p in DEMO_SHOP_STATIC_DIR.rglob("*")
        if p.is_file()
    }

    assert expected_templates, "Expected dashboard template files to exist"
    assert expected_dashboard_static, "Expected dashboard static files to exist"
    assert expected_shop_static, "Expected demo shop static files to exist"

    missing = (expected_templates | expected_dashboard_static | expected_shop_static) - members
    assert not missing, f"Wheel is missing packaged assets: {sorted(missing)}"

    # Confirm Python packages are still included alongside artifacts.
    assert "shop_scraper/__init__.py" in members
    assert "shop_scraper/dashboard/app.py" in members
    assert "demo_shop/app.py" in members
    assert "mock_chat/app.py" in members
