"""ASCII-strict query and path parameter parsing for the dashboard."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Final
from urllib.parse import parse_qsl

from starlette.requests import HTTPConnection

from shop_scraper.schemas import (
    PRODUCT_ID_PATTERN,
    AlertStatus,
    ChangeKind,
    RunStatus,
    RunTrigger,
)

PAGE_MAX: Final[int] = 100_000
PER_PAGE_MAX: Final[int] = 100
Q_MAX_CHARS: Final[int] = 100
DEFAULT_PAGE: Final[int] = 1
DEFAULT_PER_PAGE: Final[int] = 25
MAX_INT_ID: Final[int] = 2**63 - 1

_ASCII_UINT_RE: Final[re.Pattern[str]] = re.compile(r"\A[0-9]+\Z")
_INT_ID_RE: Final[re.Pattern[str]] = re.compile(r"\A[1-9][0-9]{0,18}\Z")
_DATE_RE: Final[re.Pattern[str]] = re.compile(r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_PRODUCT_ID_RE: Final[re.Pattern[str]] = re.compile(rf"\A(?:{PRODUCT_ID_PATTERN[1:-1]})\Z")

RUN_STATUS_VALUES: Final[frozenset[str]] = frozenset(item.value for item in RunStatus)
RUN_TRIGGER_VALUES: Final[frozenset[str]] = frozenset(item.value for item in RunTrigger)
CHANGE_KIND_VALUES: Final[frozenset[str]] = frozenset(item.value for item in ChangeKind)
ALERT_STATUS_VALUES: Final[frozenset[str]] = frozenset(item.value for item in AlertStatus)
ACTIVE_VALUES: Final[frozenset[str]] = frozenset({"true", "false"})


class QueryEncodingError(Exception):
    """The raw query string is not strict UTF-8. The message never includes input."""

    def __init__(self) -> None:
        super().__init__("bad_request")


class InvalidQuery(Exception):
    """Query parameters were rejected. The message never includes input."""

    def __init__(self) -> None:
        super().__init__("invalid_query")

    def errors(self) -> list[dict[str, str]]:
        return [{"loc": "query", "type": "invalid_query", "msg": "invalid_query"}]

    def json(self) -> str:
        return '{"error":"invalid_query"}'


class NotFoundId(Exception):
    """A path id is not a safe identifier. The message never includes input."""

    def __init__(self) -> None:
        super().__init__("not_found")


@dataclass(frozen=True, slots=True)
class QuerySpec:
    """Which query keys a route accepts."""

    enums: dict[str, frozenset[str]]
    dates: frozenset[str] = frozenset()
    allow_q: bool = False
    allow_product_id: bool = False
    allow_page: bool = True

    def allowed_keys(self) -> frozenset[str]:
        keys: set[str] = set(self.enums) | set(self.dates)
        if self.allow_page:
            keys.update(("page", "per_page"))
        if self.allow_q:
            keys.add("q")
        if self.allow_product_id:
            keys.add("product_id")
        return frozenset(keys)


@dataclass(frozen=True, slots=True)
class ParsedQuery:
    """Validated list filters. Absent filters are None."""

    page: int = DEFAULT_PAGE
    per_page: int = DEFAULT_PER_PAGE
    q: str | None = None
    status: str | None = None
    trigger: str | None = None
    kind: str | None = None
    product_id: str | None = None
    active: str | None = None
    from_day: date | None = None
    to_day: date | None = None


RUNS_QUERY = QuerySpec(
    enums={"status": RUN_STATUS_VALUES, "trigger": RUN_TRIGGER_VALUES},
    dates=frozenset({"from", "to"}),
    allow_q=True,
)
PRODUCTS_QUERY = QuerySpec(
    enums={"active": ACTIVE_VALUES},
    allow_q=True,
)
CHANGES_QUERY = QuerySpec(
    enums={"kind": CHANGE_KIND_VALUES},
    dates=frozenset({"from", "to"}),
    allow_q=True,
    allow_product_id=True,
)
ALERTS_QUERY = QuerySpec(enums={"status": ALERT_STATUS_VALUES})
DETAIL_QUERY = QuerySpec(enums={}, allow_page=False)


def escape_like(value: str) -> str:
    """Escape LIKE wildcards so user text matches literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def decode_query(raw: bytes) -> list[tuple[str, str]]:
    """Decode a raw query string or raise QueryEncodingError without echoing it."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise QueryEncodingError from None
    if any(0xD800 <= ord(char) <= 0xDFFF for char in text):
        raise QueryEncodingError
    try:
        return parse_qsl(text, keep_blank_values=True, encoding="utf-8", errors="strict")
    except UnicodeDecodeError:
        raise QueryEncodingError from None
    except ValueError:
        raise InvalidQuery from None


def parse_int_id(raw: str) -> int:
    """Parse a decimal path id up to 2^63-1, or raise NotFoundId."""
    if _INT_ID_RE.match(raw) is None:
        raise NotFoundId
    value = int(raw)
    if value > MAX_INT_ID:
        raise NotFoundId
    return value


def parse_product_id(raw: str) -> str:
    """Parse a product id path segment, or raise NotFoundId."""
    if _PRODUCT_ID_RE.match(raw) is None:
        raise NotFoundId
    return raw


def parse_request(request: HTTPConnection, spec: QuerySpec) -> ParsedQuery:
    """Validate request.query from the raw query string."""
    raw = request.scope.get("query_string", b"")
    if not isinstance(raw, (bytes, bytearray)):
        raise QueryEncodingError
    pairs = decode_query(bytes(raw))
    seen: dict[str, str] = {}
    for key, value in pairs:
        if key in seen:
            raise InvalidQuery
        seen[key] = value
    if any(key not in spec.allowed_keys() for key in seen):
        raise InvalidQuery

    page = DEFAULT_PAGE
    per_page = DEFAULT_PER_PAGE
    if spec.allow_page:
        if "page" in seen:
            page = _parse_bounded_uint(
                seen["page"], max_len=len(str(PAGE_MAX)), low=1, high=PAGE_MAX
            )
        if "per_page" in seen:
            per_page = _parse_bounded_uint(
                seen["per_page"],
                max_len=len(str(PER_PAGE_MAX)),
                low=1,
                high=PER_PAGE_MAX,
            )

    return ParsedQuery(
        page=page,
        per_page=per_page,
        q=_parse_q(seen) if spec.allow_q else None,
        status=_parse_enum(seen, "status", spec),
        trigger=_parse_enum(seen, "trigger", spec),
        kind=_parse_enum(seen, "kind", spec),
        active=_parse_enum(seen, "active", spec),
        product_id=_parse_product_filter(seen) if spec.allow_product_id else None,
        from_day=_parse_date_key(seen, "from", spec),
        to_day=_parse_date_key(seen, "to", spec),
    )


def _parse_bounded_uint(raw: str, *, max_len: int, low: int, high: int) -> int:
    if len(raw) > max_len or _ASCII_UINT_RE.match(raw) is None:
        raise InvalidQuery
    value = int(raw)
    if value < low or value > high:
        raise InvalidQuery
    return value


def _parse_q(seen: dict[str, str]) -> str | None:
    if "q" not in seen:
        return None
    raw = seen["q"]
    if (
        len(raw) > Q_MAX_CHARS
        or "\x00" in raw
        or any(0xD800 <= ord(char) <= 0xDFFF for char in raw)
    ):
        raise InvalidQuery
    stripped = raw.strip()
    if not stripped:
        return None
    return stripped


def _parse_enum(seen: dict[str, str], key: str, spec: QuerySpec) -> str | None:
    if key not in spec.enums or key not in seen or seen[key] == "":
        return None
    value = seen[key]
    if value not in spec.enums[key]:
        raise InvalidQuery
    return value


def _parse_product_filter(seen: dict[str, str]) -> str | None:
    if "product_id" not in seen or seen["product_id"] == "":
        return None
    value = seen["product_id"]
    if _PRODUCT_ID_RE.match(value) is None:
        raise InvalidQuery
    return value


def _parse_date_key(seen: dict[str, str], key: str, spec: QuerySpec) -> date | None:
    if key not in spec.dates or key not in seen or seen[key] == "":
        return None
    raw = seen[key]
    if _DATE_RE.match(raw) is None:
        raise InvalidQuery
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise InvalidQuery from None
