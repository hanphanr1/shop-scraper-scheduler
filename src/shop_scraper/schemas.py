"""Core domain enums and strict Pydantic v2 record models."""

from __future__ import annotations

import json
import re
from enum import StrEnum
from typing import Any, Final, NoReturn
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

PRODUCT_ID_PATTERN: Final[str] = r"^[A-Za-z0-9_-]{1,64}$"
_PRODUCT_ID_RE: Final[re.Pattern[str]] = re.compile(r"\A[A-Za-z0-9_-]{1,64}\Z")

MAX_PRICE_MINOR: Final[int] = 1_000_000_000
MAX_URL_LENGTH: Final[int] = 2000
MAX_RAW_LENGTH: Final[int] = 2000
ALLOWED_CURRENCIES: Final[frozenset[str]] = frozenset({"EUR", "USD", "GBP"})


class StockState(StrEnum):
    IN_STOCK = "in_stock"
    LOW_STOCK = "low_stock"
    OUT_OF_STOCK = "out_of_stock"


class ChangeKind(StrEnum):
    NEW_PRODUCT = "new_product"
    PRICE_UP = "price_up"
    PRICE_DOWN = "price_down"
    OUT_OF_STOCK = "out_of_stock"
    BACK_IN_STOCK = "back_in_stock"
    REMOVED_PRODUCT = "removed_product"


class RunStatus(StrEnum):
    RUNNING = "running"
    SUCCESS = "success"
    PARTIAL = "partial"
    FAILED = "failed"


class RunTrigger(StrEnum):
    CLI = "cli"
    SCHEDULER = "scheduler"
    DASHBOARD = "dashboard"
    DEMO = "demo"
    CI = "ci"


class AlertStatus(StrEnum):
    PENDING = "pending"
    SENT = "sent"
    DEAD = "dead"


class RejectReason(StrEnum):
    MISSING_ID = "missing_id"
    MISSING_TITLE = "missing_title"
    MISSING_BRAND = "missing_brand"
    MISSING_PRICE = "missing_price"
    INVALID_PRICE = "invalid_price"
    UNKNOWN_STOCK = "unknown_stock"
    INVALID_URL = "invalid_url"
    DUPLICATE_CONFLICT = "duplicate_conflict"


class TriggerOutcome(StrEnum):
    STARTED = "started"
    BUSY = "busy"


def _reraise_without_input(exc: ValidationError) -> NoReturn:
    """Re-raise a validation error whose views omit the submitted input."""
    line_errors: list[Any] = []
    for item in exc.errors(include_url=False, include_input=False):
        line: dict[str, Any] = {
            "type": item.get("type", "value_error"),
            "loc": item.get("loc", ()),
        }
        ctx = item.get("ctx")
        if isinstance(ctx, dict) and ctx:
            line["ctx"] = ctx
        line_errors.append(line)
    raise ValidationError.from_exception_data(
        exc.title,
        line_errors,
        input_type="python",
        hide_input=True,
    ) from None


class _StrictRecord(BaseModel):
    """Record model that never echoes raw input in validation errors."""

    def __init__(self, /, **data: Any) -> None:
        try:
            super().__init__(**data)
        except ValidationError as exc:
            _reraise_without_input(exc)


class RawItem(_StrictRecord):
    """Unvalidated item extracted directly from a catalogue DOM card."""

    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
    )

    product_id: str | None = None
    title: str | None = None
    brand: str | None = None
    price_text: str | None = None
    stock_text: str | None = None
    href: str | None = None

    def to_compact_json(self, max_len: int = MAX_RAW_LENGTH) -> str:
        """Encode as compact JSON bounded to max_len characters."""
        encoded = json.dumps(self.model_dump(), ensure_ascii=False, separators=(",", ":"))
        if len(encoded) <= max_len:
            return encoded
        return encoded[:max_len]


class ProductRecord(_StrictRecord):
    """Validated product observation ready for storage."""

    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
    )

    product_id: str
    title: str = Field(min_length=1, max_length=200)
    brand: str = Field(min_length=1, max_length=100)
    price_minor: int = Field(ge=1, le=MAX_PRICE_MINOR)
    currency: str
    stock: StockState
    url: str = Field(min_length=1, max_length=MAX_URL_LENGTH, repr=False)

    @field_validator("product_id")
    @classmethod
    def _validate_product_id(cls, value: str) -> str:
        if _PRODUCT_ID_RE.match(value) is None:
            raise ValueError("product_id must match ^[A-Za-z0-9_-]{1,64}$")
        return value

    @field_validator("title", "brand")
    @classmethod
    def _validate_non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("currency")
    @classmethod
    def _validate_currency(cls, value: str) -> str:
        if value not in ALLOWED_CURRENCIES:
            raise ValueError(f"currency must be one of {sorted(ALLOWED_CURRENCIES)}")
        return value

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("url must be an absolute http(s) URL")
        return value


class RejectRecord(_StrictRecord):
    """Structured record of an item rejected during validation."""

    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
    )

    product_id: str | None = Field(default=None, max_length=256)
    reason: RejectReason
    detail: str = Field(default="", max_length=500)
    raw: str = Field(default="{}", max_length=MAX_RAW_LENGTH)
