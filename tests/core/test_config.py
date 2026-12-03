"""Tests for Settings and ShopConfig configuration loading and validation."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from shop_scraper.config import (
    ConfigError,
    Settings,
    ShopConfig,
    load_settings,
    load_shop_config,
)
from shop_scraper.schemas import ChangeKind


def _clear_scraper_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith(("SCRAPER_", "SHOP_")):
            monkeypatch.delenv(key, raising=False)


def test_settings_defaults_match_spec(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_scraper_env(monkeypatch)
    s = load_settings()
    assert s.target_url == "http://127.0.0.1:8611/"
    assert s.allowed_target_hosts == ("127.0.0.1", "localhost")
    assert s.allowed_chat_hosts == ("127.0.0.1", "localhost")
    assert s.dashboard_allowed_hosts == ("127.0.0.1", "localhost")
    assert s.min_interval_seconds == 1.0
    assert s.scroll_pause_ms == 250
    assert s.robots_timeout_seconds == 5.0
    assert s.nav_timeout_seconds == 15.0
    assert s.element_timeout_seconds == 5.0
    assert s.pass_timeout_seconds == 60.0
    assert s.inpage_retries == 3
    assert s.max_attempts == 4
    assert s.backoff_base_seconds == 0.5
    assert s.backoff_cap_seconds == 8.0
    assert s.export_dir == Path("exports")
    assert s.data_dir == Path("data")
    assert s.alert_price_drop_pct == 10.0
    assert s.alert_price_rise_pct is None
    assert s.alert_kinds == (ChangeKind.BACK_IN_STOCK,)
    assert s.alert_timeout_seconds == 5.0
    assert s.alert_max_attempts == 5
    assert s.alert_backoff_base_seconds == 1.0
    assert s.alert_backoff_cap_seconds == 60.0
    assert s.alert_max_wait_seconds == 30.0
    assert s.interval_seconds == 1800
    assert s.dashboard_host == "127.0.0.1"
    assert s.dashboard_port == 8610
    assert s.chat_host == "127.0.0.1"
    assert s.chat_port == 8612
    assert s.allow_container_bind is False
    assert s.alerts_enabled is False


def test_shop_config_defaults_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_scraper_env(monkeypatch)
    cfg = load_shop_config()
    assert cfg.host == "127.0.0.1"
    assert cfg.port == 8611
    assert cfg.catalogue_size == 60
    assert cfg.page_size == 12
    assert cfg.clock == "fixed"
    assert cfg.day == 0
    assert cfg.fault_latency_ms == 0
    assert cfg.fault_error_burst == 0
    assert cfg.fault_error_every == 0
    assert cfg.fault_missing_price_loads == 0
    assert cfg.fault_reorder is False

    monkeypatch.setenv("SHOP_CLOCK", "wall")
    monkeypatch.setenv("SHOP_FAULT_MISSING_PRICE_LOADS", "-1")
    monkeypatch.setenv("SHOP_FAULT_REORDER", "1")
    cfg2 = ShopConfig()
    assert cfg2.clock == "wall"
    assert cfg2.fault_missing_price_loads == -1
    assert cfg2.fault_reorder is True


def test_settings_never_autoloads_dotenv(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_scraper_env(monkeypatch)
    (tmp_path / ".env").write_text(
        "SCRAPER_INTERVAL_SECONDS=99\nSHOP_DAY=9\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    assert load_settings().interval_seconds == 1800
    assert load_shop_config().day == 0


def test_target_host_allowlist_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_scraper_env(monkeypatch)
    with pytest.raises(ValidationError, match="allowed_target_hosts"):
        Settings(target_url="https://unapproved.test/")

    monkeypatch.setenv("SCRAPER_TARGET_URL", "http://demo-shop:8611/")
    monkeypatch.setenv("SCRAPER_ALLOWED_TARGET_HOSTS", "127.0.0.1, localhost, demo-shop")
    s = load_settings()
    assert s.allowed_target_hosts == ("127.0.0.1", "localhost", "demo-shop")
    assert s.target_url == "http://demo-shop:8611/"


def test_chat_host_allowlist_and_alerts_enabled_logic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_scraper_env(monkeypatch)

    # Disallowed chat host raises even if other alert fields are missing
    with pytest.raises(ValidationError, match="allowed_chat_hosts"):
        Settings(chat_base_url="https://chat.invalid/")

    # Partial config keeps alerts disabled
    partial = Settings(chat_base_url="http://127.0.0.1:8612", chat_id="1001")
    assert partial.alerts_enabled is False

    # Empty strings in env are treated as unset
    monkeypatch.setenv("SCRAPER_CHAT_BASE_URL", "")
    monkeypatch.setenv("SCRAPER_CHAT_BOT_TOKEN", "")
    monkeypatch.setenv("SCRAPER_CHAT_ID", "")
    assert load_settings().alerts_enabled is False

    # Complete config enables alerts
    secret = "test-bot-secret-token-987654"
    enabled = Settings(
        chat_base_url="http://127.0.0.1:8612",
        chat_bot_token=SecretStr(secret),
        chat_id="1001",
    )
    assert enabled.alerts_enabled is True
    assert secret not in repr(enabled)
    assert secret not in str(enabled)
    assert secret not in enabled.model_dump_json()


def test_interval_minimum_and_alert_kinds_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_scraper_env(monkeypatch)
    with pytest.raises(ValidationError):
        Settings(interval_seconds=9)
    assert Settings(interval_seconds=10).interval_seconds == 10

    monkeypatch.setenv("SCRAPER_ALERT_KINDS", "back_in_stock, out_of_stock, new_product")
    s = load_settings()
    assert s.alert_kinds == (
        ChangeKind.BACK_IN_STOCK,
        ChangeKind.OUT_OF_STOCK,
        ChangeKind.NEW_PRODUCT,
    )

    monkeypatch.setenv("SCRAPER_ALERT_KINDS", "")
    assert load_settings().alert_kinds == ()

    monkeypatch.setenv("SCRAPER_ALERT_KINDS", "price_down")
    with pytest.raises(ConfigError, match="alert_kinds"):
        load_settings()


def test_backoff_cap_must_be_ge_base(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_scraper_env(monkeypatch)
    with pytest.raises(ValidationError, match="backoff_cap_seconds"):
        Settings(backoff_base_seconds=5.0, backoff_cap_seconds=1.0)
    with pytest.raises(ValidationError, match="alert_backoff_cap_seconds"):
        Settings(alert_backoff_base_seconds=10.0, alert_backoff_cap_seconds=5.0)


def test_validation_error_never_leaks_token_or_credential_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_scraper_env(monkeypatch)
    synthetic_token = "synth-bot-token-448811"

    # Direct kwargs (short input_value that Pydantic would otherwise render in full)
    with pytest.raises(ValidationError) as direct_exc_info:
        Settings(
            chat_bot_token=SecretStr(synthetic_token),
            target_url="https://disallowed.invalid/",
        )
    assert synthetic_token not in str(direct_exc_info.value)

    monkeypatch.setenv("SCRAPER_CHAT_BOT_TOKEN", synthetic_token)
    monkeypatch.setenv("SCRAPER_CHAT_BASE_URL", "http://127.0.0.1:8612")
    monkeypatch.setenv("SCRAPER_CHAT_ID", "1001")
    monkeypatch.setenv("SCRAPER_TARGET_URL", "https://disallowed.invalid/")

    with pytest.raises(ConfigError) as exc_info:
        load_settings()
    err = exc_info.value
    assert err.__cause__ is None
    assert synthetic_token not in str(err)
    assert synthetic_token not in repr(err)
    assert synthetic_token not in repr(err.errors())
    assert synthetic_token not in err.json()
    assert err.errors()
    for item in err.errors():
        assert set(item.keys()) == {"loc", "type", "msg"}
        assert "input" not in item
        assert "ctx" not in item
    assert "allowed_target_hosts" in str(err)

    # Credential-bearing invalid URL must not appear in ConfigError str/errors/json
    url_secret = "synth-url-secret-773311"
    monkeypatch.setenv(
        "SCRAPER_TARGET_URL",
        f"ftp://operator:{url_secret}@127.0.0.1/bot{synthetic_token}",
    )
    with pytest.raises(ConfigError) as url_exc_info:
        load_settings()
    url_err = url_exc_info.value
    for rendered in (str(url_err), repr(url_err), repr(url_err.errors()), url_err.json()):
        assert url_secret not in rendered
        assert synthetic_token not in rendered

    # ShopConfig loading boundary also raises sanitized ConfigError
    monkeypatch.setenv("SHOP_PORT", "not-a-port")
    with pytest.raises(ConfigError) as shop_exc_info:
        load_shop_config()
    assert shop_exc_info.value.__cause__ is None
    assert "not-a-port" not in shop_exc_info.value.json()
    assert any(item["loc"] == ("port",) for item in shop_exc_info.value.errors())


def test_database_url_excluded_from_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_scraper_env(monkeypatch)
    db_password = "synth-db-password-551199"
    dsn = f"postgresql+psycopg://scraper:{db_password}@127.0.0.1:5432/shop_scraper"
    s = Settings(database_url=dsn)
    assert s.database_url == dsn
    assert db_password not in repr(s)
    assert db_password not in str(s)
    assert "database_url" not in repr(s)


@pytest.mark.parametrize(
    ("env_key", "field_name", "bad_url", "secret"),
    [
        (
            "SCRAPER_TARGET_URL",
            "target_url",
            "http://user:synth-target-pass@127.0.0.1:8611/",
            "synth-target-pass",
        ),
        (
            "SCRAPER_TARGET_URL",
            "target_url",
            "http://synth-target-user@127.0.0.1:8611/",
            "synth-target-user",
        ),
        (
            "SCRAPER_CHAT_BASE_URL",
            "chat_base_url",
            "http://user:synth-chat-pass@127.0.0.1:8612",
            "synth-chat-pass",
        ),
        (
            "SCRAPER_CHAT_BASE_URL",
            "chat_base_url",
            "http://:synth-only-pass@127.0.0.1:8612",
            "synth-only-pass",
        ),
    ],
)
def test_urls_with_userinfo_are_rejected_without_echoing_url(
    monkeypatch: pytest.MonkeyPatch,
    env_key: str,
    field_name: str,
    bad_url: str,
    secret: str,
) -> None:
    _clear_scraper_env(monkeypatch)
    monkeypatch.setenv(env_key, bad_url)

    with pytest.raises(ValidationError) as direct_exc:
        Settings()
    assert secret not in str(direct_exc.value)
    assert bad_url not in str(direct_exc.value)

    with pytest.raises(ConfigError) as load_exc:
        load_settings()
    err = load_exc.value
    assert any(item["loc"] == (field_name,) for item in err.errors())
    for rendered in (str(err), repr(err), repr(err.errors()), err.json()):
        assert secret not in rendered
        assert bad_url not in rendered


def test_url_and_chat_credential_fields_excluded_from_repr_and_str(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_scraper_env(monkeypatch)
    target_secret = "synth-target-query-secret-331"
    chat_secret = "synth-chat-path-secret-442"
    bot_token = "synth-bot-token-553"
    chat_id = "synth-chat-id-664"

    s = Settings(
        target_url=f"http://127.0.0.1:8611/?key={target_secret}",
        chat_base_url=f"http://127.0.0.1:8612/bot{chat_secret}",
        chat_bot_token=SecretStr(bot_token),
        chat_id=chat_id,
    )
    for rendered in (repr(s), str(s)):
        assert target_secret not in rendered
        assert chat_secret not in rendered
        assert bot_token not in rendered
        assert chat_id not in rendered
        assert "target_url" not in rendered
        assert "chat_base_url" not in rendered
        assert "chat_bot_token" not in rendered
        assert "chat_id" not in rendered

    # Even when constructed without validation, repr() and str() must not leak userinfo passwords
    constructed = Settings.model_construct(
        target_url="http://user:synth-pw-target@127.0.0.1:8611/",
        chat_base_url="http://user:synth-pw-chat@127.0.0.1:8612",
    )
    for rendered in (repr(constructed), str(constructed)):
        assert "synth-pw-target" not in rendered
        assert "synth-pw-chat" not in rendered


@pytest.mark.parametrize(
    ("env_key", "field_name"),
    [
        ("SCRAPER_TARGET_URL", "target_url"),
        ("SCRAPER_CHAT_BASE_URL", "chat_base_url"),
    ],
)
def test_malformed_nfkc_url_with_credentials_never_leaks_marker(
    monkeypatch: pytest.MonkeyPatch,
    env_key: str,
    field_name: str,
) -> None:
    _clear_scraper_env(monkeypatch)
    marker = "synthetic-marker"
    # Fullwidth solidus U+FF0F triggers urlparse() NFKC ValueError before credential checks.
    malformed_url = "http://user:synthetic-marker@127.0.0.1" + "\uff0f" + "path"
    monkeypatch.setenv(env_key, malformed_url)

    with pytest.raises(ValidationError) as direct_exc:
        Settings()
    assert marker not in str(direct_exc.value)
    assert "invalid URL" in str(direct_exc.value)

    with pytest.raises(ConfigError) as load_exc:
        load_settings()
    err = load_exc.value
    assert err.__cause__ is None
    assert any(item["loc"] == (field_name,) for item in err.errors())
    for rendered in (str(err), repr(err), repr(err.errors()), err.json()):
        assert marker not in rendered
        assert malformed_url not in rendered
    assert "invalid URL" in str(err)
