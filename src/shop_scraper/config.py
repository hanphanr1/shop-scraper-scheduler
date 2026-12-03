"""Environment-only application and demo-shop configuration."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any, Final, Literal

from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from shop_scraper.logging_setup import redact
from shop_scraper.netguard import require_allowed_host, require_no_url_userinfo
from shop_scraper.schemas import ChangeKind

ALERTABLE_NON_PRICE_KINDS: Final[frozenset[ChangeKind]] = frozenset(
    {
        ChangeKind.BACK_IN_STOCK,
        ChangeKind.OUT_OF_STOCK,
        ChangeKind.NEW_PRODUCT,
        ChangeKind.REMOVED_PRODUCT,
    }
)


def _parse_csv_hosts(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        items = [part.strip().lower() for part in value.split(",") if part.strip()]
        return tuple(items)
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [str(part).strip().lower() for part in value if str(part).strip()]
        return tuple(items)
    raise ValueError("host allowlist must be a comma-separated string or sequence")


def _parse_alert_kinds(value: Any) -> tuple[ChangeKind, ...]:
    if isinstance(value, str):
        raw_items = [part.strip() for part in value.split(",") if part.strip()]
    elif isinstance(value, (list, tuple, set, frozenset)):
        raw_items = [str(part).strip() for part in value if str(part).strip()]
    else:
        raise ValueError("alert_kinds must be a comma-separated string or sequence")

    parsed: list[ChangeKind] = []
    for item in raw_items:
        try:
            kind = ChangeKind(item)
        except ValueError as exc:
            raise ValueError("invalid alert_kinds entry") from exc
        if kind not in ALERTABLE_NON_PRICE_KINDS:
            raise ValueError(
                f"alert_kinds does not accept {kind.value!r}; "
                "use alert_price_drop_pct / alert_price_rise_pct for price changes"
            )
        if kind not in parsed:
            parsed.append(kind)
    return tuple(parsed)


def _blank_to_none(value: Any) -> Any:
    if isinstance(value, str) and not value.strip():
        return None
    if isinstance(value, SecretStr) and not value.get_secret_value().strip():
        return None
    return value


def _check_url_host_allowed(url: str, allowed_hosts: tuple[str, ...], field_label: str) -> None:
    try:
        require_allowed_host(url, allowed_hosts)
    except ValueError as exc:
        raise ValueError(f"{field_label}: {exc}") from exc


class ShopConfig(BaseSettings):
    """Configuration for the bundled self-hosted demo shop (env prefix: SHOP_)."""

    model_config = SettingsConfigDict(
        env_prefix="SHOP_",
        env_file=None,
        extra="ignore",
        frozen=True,
        hide_input_in_errors=True,
    )

    host: str = "127.0.0.1"
    port: int = Field(default=8611, ge=1, le=65535)
    seed: int = Field(default=20260101, ge=0)
    catalogue_size: int = Field(default=60, ge=1, le=1000)
    page_size: int = Field(default=12, ge=1, le=50)
    clock: Literal["fixed", "wall"] = "fixed"
    day: int = Field(default=0, ge=0)
    day_seconds: int = Field(default=60, ge=1)

    fault_latency_ms: int = Field(default=0, ge=0)
    fault_error_burst: int = Field(default=0, ge=0)
    fault_error_every: int = Field(default=0, ge=0)
    fault_missing_price_loads: int = Field(default=0, ge=-1)
    fault_reorder: bool = False


class Settings(BaseSettings):
    """Runtime settings for the scraper pipeline, alerts, scheduler, and dashboard."""

    model_config = SettingsConfigDict(
        env_prefix="SCRAPER_",
        env_file=None,
        extra="ignore",
        frozen=True,
        hide_input_in_errors=True,
    )

    # Storage and paths
    database_url: str = Field(default="sqlite:///data/shop_scraper.db", repr=False)
    data_dir: Path = Path("data")
    export_dir: Path = Path("exports")
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    # Scraper target & politeness
    target_url: str = Field(default="http://127.0.0.1:8611/", repr=False)
    allowed_target_hosts: Annotated[tuple[str, ...], NoDecode] = ("127.0.0.1", "localhost")
    user_agent: str = "shop-scraper-scheduler/0.1 (+https://example.com/bot)"
    min_interval_seconds: float = Field(default=1.0, ge=0.0)
    scroll_pause_ms: int = Field(default=250, ge=0)
    robots_timeout_seconds: float = Field(default=5.0, gt=0.0)
    nav_timeout_seconds: float = Field(default=15.0, gt=0.0)
    element_timeout_seconds: float = Field(default=5.0, gt=0.0)
    pass_timeout_seconds: float = Field(default=60.0, gt=0.0)
    inpage_retries: int = Field(default=3, ge=0)
    max_attempts: int = Field(default=4, ge=1)
    backoff_base_seconds: float = Field(default=0.5, gt=0.0)
    backoff_cap_seconds: float = Field(default=8.0, gt=0.0)

    # Alerts & mock chat
    chat_base_url: str | None = Field(default=None, repr=False)
    chat_bot_token: SecretStr | None = Field(default=None, repr=False)
    chat_id: str | None = Field(default=None, repr=False)
    allowed_chat_hosts: Annotated[tuple[str, ...], NoDecode] = ("127.0.0.1", "localhost")
    alert_price_drop_pct: float | None = Field(default=10.0, gt=0.0)
    alert_price_rise_pct: float | None = Field(default=None, gt=0.0)
    alert_kinds: Annotated[tuple[ChangeKind, ...], NoDecode] = (ChangeKind.BACK_IN_STOCK,)
    alert_timeout_seconds: float = Field(default=5.0, gt=0.0)
    alert_max_attempts: int = Field(default=5, ge=1)
    alert_backoff_base_seconds: float = Field(default=1.0, gt=0.0)
    alert_backoff_cap_seconds: float = Field(default=60.0, gt=0.0)
    alert_max_wait_seconds: float = Field(default=30.0, ge=0.0)

    # Scheduling, dashboard, mock chat server & bind guard
    interval_seconds: int = Field(default=1800, ge=10)
    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = Field(default=8610, ge=1, le=65535)
    dashboard_allowed_hosts: Annotated[tuple[str, ...], NoDecode] = ("127.0.0.1", "localhost")
    chat_host: str = "127.0.0.1"
    chat_port: int = Field(default=8612, ge=1, le=65535)
    allow_container_bind: bool = False

    @field_validator(
        "allowed_target_hosts",
        "allowed_chat_hosts",
        "dashboard_allowed_hosts",
        mode="before",
    )
    @classmethod
    def _validate_host_lists(cls, value: Any) -> tuple[str, ...]:
        return _parse_csv_hosts(value)

    @field_validator("alert_kinds", mode="before")
    @classmethod
    def _validate_alert_kinds(cls, value: Any) -> tuple[ChangeKind, ...]:
        return _parse_alert_kinds(value)

    @field_validator(
        "chat_base_url",
        "chat_bot_token",
        "chat_id",
        "alert_price_drop_pct",
        "alert_price_rise_pct",
        mode="before",
    )
    @classmethod
    def _normalize_blank_optional(cls, value: Any) -> Any:
        return _blank_to_none(value)

    @field_validator("target_url", "chat_base_url", mode="after")
    @classmethod
    def _reject_embedded_url_credentials(cls, value: str | None) -> str | None:
        if value is not None:
            require_no_url_userinfo(value)
        return value

    @model_validator(mode="after")
    def _validate_cross_fields(self) -> Settings:
        _check_url_host_allowed(
            self.target_url,
            self.allowed_target_hosts,
            "allowed_target_hosts",
        )
        if self.chat_base_url is not None:
            _check_url_host_allowed(
                self.chat_base_url,
                self.allowed_chat_hosts,
                "allowed_chat_hosts",
            )
        if self.backoff_cap_seconds < self.backoff_base_seconds:
            raise ValueError("backoff_cap_seconds must be >= backoff_base_seconds")
        if self.alert_backoff_cap_seconds < self.alert_backoff_base_seconds:
            raise ValueError("alert_backoff_cap_seconds must be >= alert_backoff_base_seconds")
        return self

    @property
    def alerts_enabled(self) -> bool:
        """True only when chat URL, non-empty token, and chat ID are all configured."""
        return (
            self.chat_base_url is not None
            and self.chat_bot_token is not None
            and bool(self.chat_bot_token.get_secret_value().strip())
            and self.chat_id is not None
        )


class ConfigError(ValueError):
    """Sanitized configuration error exposing field locations and reasons without raw inputs."""

    def __init__(self, errors: list[dict[str, Any]]) -> None:
        self._errors: tuple[dict[str, Any], ...] = tuple(
            {
                "loc": tuple(str(part) for part in item.get("loc", ())),
                "type": str(item.get("type", "value_error")),
                "msg": redact(str(item.get("msg", "invalid configuration"))),
            }
            for item in errors
        )
        parts: list[str] = []
        for entry in self._errors:
            loc_str = ".".join(entry["loc"]) if entry["loc"] else "settings"
            parts.append(f"{loc_str}: {entry['msg']}")
        summary = "; ".join(parts) if parts else "invalid configuration"
        super().__init__(f"Invalid configuration: {summary}")

    @classmethod
    def from_validation_error(cls, exc: ValidationError) -> ConfigError:
        raw_errors = exc.errors(include_url=False, include_context=False, include_input=False)
        sanitized = [
            {
                "loc": err.get("loc", ()),
                "type": err.get("type", "value_error"),
                "msg": err.get("msg", "invalid configuration"),
            }
            for err in raw_errors
        ]
        return cls(sanitized)

    def errors(self) -> list[dict[str, Any]]:
        """Return sanitized error items containing only loc, type, and msg."""
        return [
            {"loc": entry["loc"], "type": entry["type"], "msg": entry["msg"]}
            for entry in self._errors
        ]

    def json(self) -> str:
        """Return sanitized error list encoded as JSON without raw input or ctx values."""
        serializable = [
            {"loc": list(entry["loc"]), "type": entry["type"], "msg": entry["msg"]}
            for entry in self._errors
        ]
        return json.dumps(serializable, ensure_ascii=False)


def load_settings() -> Settings:
    """Load application settings strictly from environment variables."""
    try:
        return Settings()
    except ValidationError as exc:
        raise ConfigError.from_validation_error(exc) from None


def load_shop_config() -> ShopConfig:
    """Load demo-shop settings strictly from environment variables."""
    try:
        return ShopConfig()
    except ValidationError as exc:
        raise ConfigError.from_validation_error(exc) from None
