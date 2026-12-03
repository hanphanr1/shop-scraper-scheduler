"""Multi-attempt polite catalogue scrape orchestrator with merge-by-id and backoff."""

from __future__ import annotations

import random
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Final

from shop_scraper.backoff import backoff_delay
from shop_scraper.config import Settings
from shop_scraper.netguard import require_allowed_host
from shop_scraper.schemas import PRODUCT_ID_PATTERN, ProductRecord, RejectReason, RejectRecord
from shop_scraper.scraper._url import sanitize_error_message
from shop_scraper.scraper.parse import ParsedPage, parse_catalogue
from shop_scraper.scraper.robots import RobotsGate
from shop_scraper.scraper.source import PageFetchError, PageSource
from shop_scraper.scraper.validate import validate_items

_PRODUCT_ID_RE: Final[re.Pattern[str]] = re.compile(PRODUCT_ID_PATTERN)

_ROBOTS_ERROR_MESSAGES: Final[dict[str, str]] = {
    "robots_disallowed": "target path disallowed by robots.txt",
    "robots_unavailable": "robots.txt could not be retrieved",
}


@dataclass(frozen=True, slots=True)
class ScrapeResult:
    """Aggregated outcome of all scrape attempts for one pipeline run."""

    obs_day: date | None
    records: list[ProductRecord]
    rejects: list[RejectRecord]
    complete: bool
    attempts: int
    in_page_retries: int
    error_code: str | None = None
    error_message: str | None = None


def _is_pass_complete(parsed: ParsedPage) -> bool:
    if not parsed.end_of_list or parsed.market_date is None or parsed.declared_total is None:
        return False
    distinct_ids = {
        pid
        for item in parsed.items
        if item.product_id is not None and _PRODUCT_ID_RE.match(pid := item.product_id.strip())
    }
    return len(distinct_ids) == parsed.declared_total


def scrape_catalogue(
    source: PageSource,
    settings: Settings,
    *,
    robots: RobotsGate,
    sleep: Callable[[float], None],
    rng: random.Random,
) -> ScrapeResult:
    """Check robots.txt, run bounded scrape attempts with jittered backoff, and merge results."""
    require_allowed_host(settings.target_url, settings.allowed_target_hosts)

    decision = robots.check(settings.target_url)
    if not decision.allowed:
        robots_error_code = decision.reason or "robots_disallowed"
        robots_error_message = _ROBOTS_ERROR_MESSAGES.get(
            robots_error_code,
            "blocked by robots.txt policy",
        )
        return ScrapeResult(
            obs_day=None,
            records=[],
            rejects=[],
            complete=False,
            attempts=0,
            in_page_retries=0,
            error_code=robots_error_code,
            error_message=sanitize_error_message(robots_error_message),
        )

    effective_min_interval = max(settings.min_interval_seconds, decision.crawl_delay or 0.0)

    merged_records: dict[str, ProductRecord] = {}
    clean_valid_ids: set[str] = set()
    merged_rejects_by_id: dict[str, dict[RejectReason, RejectRecord]] = {}
    anonymous_rejects: dict[tuple[RejectReason, str, str], RejectRecord] = {}

    obs_day: date | None = None
    any_complete = False
    attempts = 0
    total_in_page_retries = 0
    last_error_code: str | None = None
    last_error_message: str | None = None

    for attempt in range(1, settings.max_attempts + 1):
        attempts += 1
        try:
            rendered = source.fetch(settings.target_url)
        except PageFetchError as exc:
            last_error_code = exc.code
            last_error_message = sanitize_error_message(exc.sanitized_message)
        except Exception as exc:
            last_error_code = "unexpected_error"
            last_error_message = sanitize_error_message(f"unexpected {type(exc).__name__}")
        else:
            total_in_page_retries += rendered.in_page_retries
            parsed = parse_catalogue(rendered.html, settings.target_url)
            pass_records, pass_rejects = validate_items(parsed.items, settings.target_url)
            pass_complete = _is_pass_complete(parsed)
            any_complete = any_complete or pass_complete

            if obs_day is None and parsed.market_date is not None:
                obs_day = parsed.market_date

            pass_reject_ids = {rej.product_id for rej in pass_rejects if rej.product_id is not None}

            for record in pass_records:
                if record.product_id not in merged_records:
                    merged_records[record.product_id] = record
                if record.product_id not in pass_reject_ids:
                    clean_valid_ids.add(record.product_id)
                    merged_rejects_by_id.pop(record.product_id, None)

            for reject in pass_rejects:
                if reject.product_id is not None:
                    if reject.product_id in clean_valid_ids:
                        continue
                    per_id = merged_rejects_by_id.setdefault(reject.product_id, {})
                    if reject.reason not in per_id:
                        per_id[reject.reason] = reject
                else:
                    anon_key = (reject.reason, reject.detail, reject.raw)
                    if anon_key not in anonymous_rejects:
                        anonymous_rejects[anon_key] = reject

            if pass_complete and not pass_rejects:
                anonymous_rejects.clear()
                break

        if attempt < settings.max_attempts:
            raw_delay = backoff_delay(
                attempt,
                settings.backoff_base_seconds,
                settings.backoff_cap_seconds,
                rng,
            )
            sleep(max(effective_min_interval, raw_delay))

    final_records = list(merged_records.values())
    final_rejects: list[RejectRecord] = []
    for per_id in merged_rejects_by_id.values():
        final_rejects.extend(per_id.values())
    final_rejects.extend(anonymous_rejects.values())

    error_code: str | None = None
    error_message: str | None = None
    if not final_records and not (any_complete and not final_rejects):
        error_code = last_error_code or "no_valid_records"
        error_message = sanitize_error_message(
            last_error_message or "no valid product records extracted"
        )

    return ScrapeResult(
        obs_day=obs_day,
        records=final_records,
        rejects=final_rejects,
        complete=any_complete,
        attempts=attempts,
        in_page_retries=total_in_page_retries,
        error_code=error_code,
        error_message=error_message,
    )
