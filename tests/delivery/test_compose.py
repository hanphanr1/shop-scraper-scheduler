"""Static tests for docker-compose.yml security, pinning, wiring, and placeholders (AC34)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from shop_scraper.config import Settings, ShopConfig

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = REPO_ROOT / "docker-compose.yml"

LOOPBACK_PORT_RE = re.compile(r"^127\.0\.0\.1:([0-9]{1,5}):([0-9]{1,5})$")
ENV_VAR_DEFAULT_RE = re.compile(r"\$\{([A-Z0-9_]+):-([^}]*)\}")
REAL_SECRET_RE = re.compile(r"^(?:\d{8,}:[A-Za-z0-9_-]{25,}|ghp_|github_pat_|sk-|xox[baprs]-)")


def _load_compose() -> dict[str, Any]:
    assert COMPOSE_FILE.is_file(), "docker-compose.yml is missing"
    data = yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _env_as_dict(service: dict[str, Any]) -> dict[str, str]:
    raw_env = service.get("environment", {})
    if isinstance(raw_env, dict):
        return {str(k): str(v) for k, v in raw_env.items()}
    result: dict[str, str] = {}
    for entry in raw_env:
        key, value = str(entry).split("=", 1)
        result[key] = value
    return result


def _expand_compose_defaults(value: str) -> str:
    return ENV_VAR_DEFAULT_RE.sub(lambda m: m.group(2), value)


def test_compose_services_images_and_loopback_ports() -> None:
    data = _load_compose()
    services: dict[str, dict[str, Any]] = data["services"]
    assert set(services.keys()) == {"app", "demo-shop", "mock-chat", "postgres"}

    assert services["postgres"]["image"] == "postgres:17.12-alpine"

    expected_ports = {
        "app": "127.0.0.1:8610:8610",
        "demo-shop": "127.0.0.1:8611:8611",
        "mock-chat": "127.0.0.1:8612:8612",
        "postgres": "127.0.0.1:5432:5432",
    }

    for name, svc in services.items():
        image = svc.get("image")
        if image is not None:
            image_str = str(image)
            assert ":latest" not in image_str.lower(), f"{name} must not use :latest"
            assert ":" in image_str or "@sha256:" in image_str, f"{name} image must be pinned"
        else:
            assert "build" in svc, f"{name} must define pinned image or build"

        ports = svc.get("ports", [])
        assert ports, f"{name} must publish its loopback port"
        for entry in ports:
            port_str = str(entry)
            match = LOOPBACK_PORT_RE.match(port_str)
            assert match is not None, f"{name} publishes non-loopback port: {port_str!r}"
            assert match.group(1) == match.group(2), f"{name} must publish <p>:<p>: {port_str!r}"
        assert expected_ports[name] in [str(p) for p in ports]

    app_image_services = ("demo-shop", "mock-chat", "app")
    for name in app_image_services:
        assert services[name].get("image") == "shop-scraper-scheduler:0.1.0"

    build_services = [name for name, svc in services.items() if "build" in svc]
    assert len(build_services) == 1, (
        f"Exactly one service should declare build:, got {build_services!r}"
    )
    builder_service = build_services[0]
    assert builder_service in app_image_services

    for name in app_image_services:
        if name == builder_service:
            continue
        deps = services[name].get("depends_on", {})
        dep_names = set(deps.keys()) if isinstance(deps, dict) else set(deps)
        assert builder_service in dep_names, (
            f"{name} reuses {builder_service}'s built image and must depend on {builder_service}"
        )


def test_compose_hardening_healthchecks_depends_on_and_volumes() -> None:
    data = _load_compose()
    services: dict[str, dict[str, Any]] = data["services"]

    for name, svc in services.items():
        assert svc.get("init") is True, f"{name} must set init: true"
        assert "ALL" in svc.get("cap_drop", []), f"{name} must drop ALL capabilities"
        assert "no-new-privileges:true" in svc.get("security_opt", []), (
            f"{name} must set security_opt: [no-new-privileges:true]"
        )
        assert not svc.get("privileged", False), f"{name} must not be privileged"
        assert svc.get("network_mode") != "host", f"{name} must not use host networking"
        assert "env_file" not in svc, f"{name} must not load .env files"

        user = str(svc.get("user", "")).strip().lower()
        assert user not in {"root", "0", "0:0"}, f"{name} must not run as root"

        hc = svc.get("healthcheck")
        assert isinstance(hc, dict), f"{name} must define a healthcheck"
        assert hc.get("test"), f"{name} healthcheck must define test"
        assert hc.get("interval") and hc.get("timeout") and hc.get("retries")

    # Postgres image starts as root by default unless non-root user is configured.
    pg_user = str(services["postgres"].get("user", "")).strip().lower()
    assert pg_user and pg_user not in {"root", "0", "0:0"}

    depends_on = services["app"]["depends_on"]
    for dep in ("postgres", "demo-shop", "mock-chat"):
        assert depends_on[dep]["condition"] == "service_healthy"

    volumes = data.get("volumes", {})
    assert {"app_data", "app_exports", "postgres_data"}.issubset(set(volumes.keys()))
    assert "app_data:/app/data" in services["app"]["volumes"]
    assert "app_exports:/app/exports" in services["app"]["volumes"]
    assert "postgres_data:/var/lib/postgresql/data" in services["postgres"]["volumes"]


def test_compose_commands_placeholders_and_config_validity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = _load_compose()
    services: dict[str, dict[str, Any]] = data["services"]

    assert services["app"]["command"] == ["shop-scraper", "serve"]
    assert services["demo-shop"]["command"] == ["shop-scraper", "shop"]
    assert services["mock-chat"]["command"] == ["shop-scraper", "chat"]

    for name, svc in services.items():
        env = _env_as_dict(svc)
        for key, raw_val in env.items():
            expanded = _expand_compose_defaults(raw_val)
            assert not REAL_SECRET_RE.match(expanded), (
                f"{name}.{key} looks like a real secret: {raw_val!r}"
            )
            if any(marker in key for marker in ("TOKEN", "SECRET", "PASSWORD", "API_KEY")):
                assert "${" in raw_val, f"{name}.{key} must use env substitution placeholder"
                assert "replace-with-" in expanded, (
                    f"{name}.{key} default must use replace-with-* placeholder, got {raw_val!r}"
                )

    app_env = {k: _expand_compose_defaults(v) for k, v in _env_as_dict(services["app"]).items()}
    shop_env = {
        k: _expand_compose_defaults(v) for k, v in _env_as_dict(services["demo-shop"]).items()
    }
    chat_env = {
        k: _expand_compose_defaults(v) for k, v in _env_as_dict(services["mock-chat"]).items()
    }

    assert shop_env["SHOP_CLOCK"] == "wall"
    assert app_env["SCRAPER_TARGET_URL"] == "http://demo-shop:8611/"
    assert app_env["SCRAPER_CHAT_BASE_URL"] == "http://mock-chat:8612"
    assert app_env["SCRAPER_DATABASE_URL"].startswith("postgresql+psycopg://")
    assert "@postgres:5432/" in app_env["SCRAPER_DATABASE_URL"]
    assert chat_env["SCRAPER_CHAT_BOT_TOKEN"] == app_env["SCRAPER_CHAT_BOT_TOKEN"]

    # Confirm the expanded compose environment parses cleanly through Settings and ShopConfig.
    for key in list(app_env) + list(shop_env):
        monkeypatch.delenv(key, raising=False)
    for key, val in app_env.items():
        monkeypatch.setenv(key, val)
    settings = Settings()
    assert settings.allow_container_bind is True
    assert settings.alerts_enabled is True
    assert "demo-shop" in settings.allowed_target_hosts
    assert "mock-chat" in settings.allowed_chat_hosts

    for key, val in shop_env.items():
        monkeypatch.setenv(key, val)
    shop_cfg = ShopConfig()
    assert shop_cfg.clock == "wall"
    assert shop_cfg.port == 8611
