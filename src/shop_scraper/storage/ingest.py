"""Product upsert, idempotent observation ingest, and sanitized reject persistence."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Final, TypeVar
from urllib.parse import parse_qsl, urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from shop_scraper.clock import Clock
from shop_scraper.db.engine import insert_ignore
from shop_scraper.db.models import Observation, Product, Reject, Run
from shop_scraper.logging_setup import redact
from shop_scraper.netguard import require_no_url_userinfo
from shop_scraper.schemas import ProductRecord, RejectReason, RejectRecord

_BATCH_SIZE: Final[int] = 200
_MAX_REJECT_PRODUCT_ID_LEN: Final[int] = 256
_MAX_REJECT_DETAIL_LEN: Final[int] = 500
_MAX_REJECT_RAW_LEN: Final[int] = 2000
_INVALID_PRODUCT_URL_DETAIL: Final[str] = "rejected credential-bearing or invalid product URL"

_SENSITIVE_QUERY_KEY_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:token|secret|pass(?:word|wd)?|pwd|key|auth|sig(?:nature)?|cred(?:ential)?s?|"
    r"session|cookie|jwt|bearer|otp|pin)",
    re.IGNORECASE,
)
_URL_USERINFO_RE: Final[re.Pattern[str]] = re.compile(
    r"([A-Za-z][A-Za-z0-9+.-]*://)([^\s/\"'<>\\{}?#]+)@",
)
_URL_WITH_QUERY_OR_FRAG_RE: Final[re.Pattern[str]] = re.compile(
    r"([A-Za-z][A-Za-z0-9+.-]*://[^\s\"'<>\\{}?#]+)([?#][^\s\"'<>\\{}]*)",
)
_BEARER_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(Bearer)\s+([^\s,;\"'<>\\{}]+)",
    re.IGNORECASE,
)
_SENSITIVE_KV_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(token|secret|password|passwd|pwd|api[_-]?key|access[_-]?token|authorization)"
    r"\s*([:=])\s*([^\s,;\"'<>\\{}]+)",
    re.IGNORECASE,
)

_T = TypeVar("_T")


def _chunks(items: Sequence[_T], size: int = _BATCH_SIZE) -> Iterator[Sequence[_T]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


@dataclass(frozen=True, slots=True)
class IngestStats:
    """Summary of records and rejects persisted for one run."""

    inserted_ids: tuple[int, ...]
    seen_product_ids: frozenset[str]
    rejects_count: int


def _has_control_or_surrogate(value: str) -> bool:
    for ch in value:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or 0xD800 <= code <= 0xDFFF or ch.isspace():
            return True
    return False


def _is_safe_product_url(url: str) -> bool:
    """Validate product URL at the storage boundary without echoing credentials."""
    if not url or _has_control_or_surrogate(url):
        return False
    try:
        require_no_url_userinfo(url)
        parsed = urlsplit(url)
        host = parsed.hostname
        _ = parsed.port
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not host:
        return False
    if redact(url) != url:
        return False
    if parsed.query:
        for key, _ in parse_qsl(parsed.query, keep_blank_values=True):
            if _SENSITIVE_QUERY_KEY_RE.search(key):
                return False
    if parsed.fragment and "=" in parsed.fragment:
        for key, _ in parse_qsl(parsed.fragment, keep_blank_values=True):
            if _SENSITIVE_QUERY_KEY_RE.search(key):
                return False
    return True


def _redact_url_tail(match: re.Match[str]) -> str:
    base = match.group(1)
    tail = match.group(2)
    if tail.startswith("#"):
        return f"{base}#[REDACTED]" if len(tail) > 1 else f"{base}#"

    query_raw = tail[1:]
    frag_suffix = ""
    if "#" in query_raw:
        query_raw, frag_raw = query_raw.split("#", 1)
        frag_suffix = "#[REDACTED]" if frag_raw else "#"

    if not query_raw:
        return f"{base}?{frag_suffix}"

    redacted_parts: list[str] = []
    for part in query_raw.split("&"):
        if "=" in part:
            key, _ = part.split("=", 1)
            redacted_parts.append(f"{key}=[REDACTED]")
        elif part:
            redacted_parts.append("[REDACTED]")
        else:
            redacted_parts.append("")
    return f"{base}?{'&'.join(redacted_parts)}{frag_suffix}"


def _sanitize_text(value: str, *, max_len: int) -> str:
    """Strip URL userinfo, query/fragment values, bot paths, and auth secrets; cap length."""
    cleaned = value.encode("utf-8", errors="replace").decode("utf-8")
    cleaned = redact(cleaned)
    cleaned = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", cleaned)
    cleaned = _URL_WITH_QUERY_OR_FRAG_RE.sub(_redact_url_tail, cleaned)
    cleaned = _BEARER_RE.sub(r"\1 [REDACTED]", cleaned)
    cleaned = _SENSITIVE_KV_RE.sub(r"\1\2[REDACTED]", cleaned)
    if len(cleaned) > max_len:
        return cleaned[:max_len]
    return cleaned


def _sanitize_json_value(value: Any) -> Any:
    if isinstance(value, str):
        return _sanitize_text(value, max_len=_MAX_REJECT_RAW_LEN)
    if isinstance(value, list):
        return [_sanitize_json_value(item) for item in value]
    if isinstance(value, dict):
        return {
            _sanitize_text(str(k), max_len=_MAX_REJECT_RAW_LEN): _sanitize_json_value(v)
            for k, v in value.items()
        }
    return value


def _sanitize_reject_raw(raw: str) -> str:
    """Sanitize reject raw JSON (or freeform text) and cap to the DB column limit."""
    cleaned_input = raw.encode("utf-8", errors="replace").decode("utf-8")
    try:
        parsed = json.loads(cleaned_input)
    except ValueError:
        return _sanitize_text(cleaned_input, max_len=_MAX_REJECT_RAW_LEN)
    sanitized_obj = _sanitize_json_value(parsed)
    encoded = json.dumps(sanitized_obj, ensure_ascii=False, separators=(",", ":"))
    return _sanitize_text(encoded, max_len=_MAX_REJECT_RAW_LEN)


def _dedupe_records(records: Sequence[ProductRecord]) -> list[ProductRecord]:
    """Keep the first record per product_id in arrival order."""
    seen: set[str] = set()
    unique: list[ProductRecord] = []
    for record in records:
        if record.product_id in seen:
            continue
        seen.add(record.product_id)
        unique.append(record)
    return unique


def store_records(
    session: Session,
    run: Run,
    obs_day: date,
    records: Sequence[ProductRecord],
    rejects: Sequence[RejectRecord],
    clock: Clock,
) -> IngestStats:
    """Persist products, deduplicated observations, and sanitized rejects for a run.

    Product records with credential-bearing or unparsable URLs are rejected before
    insertion without echoing the URL. Existing products are left untouched when their
    (product_id, obs_day) observation already exists. Existing products' ``active``
    flag is preserved here so ``detect_changes`` can detect re-listings.
    """
    session.flush()
    if run.id is None:
        raise ValueError("run must be persisted with an id before storing records")

    run.obs_day = obs_day
    observed_at = clock.now()

    unique_records = _dedupe_records(records)
    valid_records: list[ProductRecord] = []
    storage_rejects: list[RejectRecord] = []

    for rec in unique_records:
        if _is_safe_product_url(rec.url):
            valid_records.append(rec)
        else:
            storage_rejects.append(
                RejectRecord(
                    product_id=rec.product_id,
                    reason=RejectReason.INVALID_URL,
                    detail=_INVALID_PRODUCT_URL_DETAIL,
                    raw=json.dumps(
                        {
                            "product_id": rec.product_id,
                            "reason": RejectReason.INVALID_URL.value,
                        },
                        separators=(",", ":"),
                    ),
                )
            )

    records_by_id = {rec.product_id: rec for rec in valid_records}
    seen_product_ids = frozenset(records_by_id.keys())

    inserted_ids: list[int] = []
    inserted_product_ids: list[str] = []

    if valid_records:
        # 1. Ensure parent Product rows exist without modifying any existing product.
        product_rows = [
            {
                "product_id": rec.product_id,
                "title": rec.title,
                "brand": rec.brand,
                "url": rec.url,
                "currency": rec.currency,
                "first_seen_day": obs_day,
                "last_seen_day": obs_day,
                "active": True,
                "latest_price_minor": rec.price_minor,
                "latest_stock": rec.stock.value,
            }
            for rec in valid_records
        ]
        for batch in _chunks(product_rows):
            session.execute(insert_ignore(Product).values(list(batch)))

        # 2. Insert observations idempotently; first stored observation per (product_id, obs_day)
        #    wins on both SQLite and PostgreSQL.
        obs_rows = [
            {
                "run_id": run.id,
                "product_id": rec.product_id,
                "obs_day": obs_day,
                "observed_at": observed_at,
                "title": rec.title,
                "brand": rec.brand,
                "url": rec.url,
                "price_minor": rec.price_minor,
                "currency": rec.currency,
                "stock": rec.stock.value,
            }
            for rec in valid_records
        ]
        for batch in _chunks(obs_rows):
            result = session.execute(
                insert_ignore(Observation)
                .values(list(batch))
                .returning(Observation.id, Observation.product_id)
            )
            for obs_id, prod_id in result.all():
                inserted_ids.append(int(obs_id))
                inserted_product_ids.append(str(prod_id))

        # 3. Update existing products ONLY for newly inserted observations.
        for pid_batch in _chunks(inserted_product_ids):
            products = session.scalars(
                select(Product).where(Product.product_id.in_(pid_batch))
            ).all()
            for product in products:
                rec = records_by_id[product.product_id]
                if obs_day < product.first_seen_day:
                    product.first_seen_day = obs_day
                if obs_day >= product.last_seen_day:
                    product.last_seen_day = obs_day
                    product.title = rec.title
                    product.brand = rec.brand
                    product.url = rec.url
                    product.currency = rec.currency
                    product.latest_price_minor = rec.price_minor
                    product.latest_stock = rec.stock.value

    # 4. Persist sanitized rejects as part of the run log.
    all_rejects = [*storage_rejects, *rejects]
    for rej in all_rejects:
        safe_product_id = (
            _sanitize_text(rej.product_id, max_len=_MAX_REJECT_PRODUCT_ID_LEN)
            if rej.product_id is not None
            else None
        )
        session.add(
            Reject(
                run_id=run.id,
                product_id=safe_product_id,
                reason=rej.reason.value,
                detail=_sanitize_text(rej.detail, max_len=_MAX_REJECT_DETAIL_LEN),
                raw=_sanitize_reject_raw(rej.raw),
                created_at=observed_at,
            )
        )

    session.flush()
    return IngestStats(
        inserted_ids=tuple(inserted_ids),
        seen_product_ids=seen_product_ids,
        rejects_count=len(all_rejects),
    )
