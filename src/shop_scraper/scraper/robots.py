"""Polite robots.txt fetcher and evaluator using urllib.robotparser."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Final
from urllib.robotparser import RobotFileParser

import httpx

from shop_scraper.scraper._url import origin_base_url, validate_http_url

_MAX_ROBOTS_CHARS: Final[int] = 512_000
_MAX_CRAWL_DELAY_CHARS: Final[int] = 32
_MAX_CRAWL_DELAY_SECONDS: Final[float] = 3600.0


@dataclass(frozen=True, slots=True)
class RobotsDecision:
    """Outcome of evaluating <origin>/robots.txt for a target URL."""

    allowed: bool
    crawl_delay: float | None
    reason: str


def _parse_crawl_delay(raw: object) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        value = float(raw)
    elif isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned or len(cleaned) > _MAX_CRAWL_DELAY_CHARS:
            return None
        try:
            value = float(cleaned)
        except ValueError:
            return None
    else:
        return None

    if not math.isfinite(value) or value < 0.0:
        return None
    return min(value, _MAX_CRAWL_DELAY_SECONDS)


class RobotsGate:
    """Fetches and evaluates <origin>/robots.txt using an injected httpx.Client."""

    def __init__(
        self,
        client: httpx.Client,
        user_agent: str,
        timeout: float = 5.0,
    ) -> None:
        if timeout <= 0.0 or not math.isfinite(timeout):
            raise ValueError("timeout must be a positive finite number")
        if not user_agent.strip():
            raise ValueError("user_agent must not be blank")
        self._client = client
        self._user_agent = user_agent
        self._timeout = timeout

    def check(self, url: str) -> RobotsDecision:
        """Fetch <origin>/robots.txt and determine whether scraping url is permitted."""
        validate_http_url(url)
        robots_url = f"{origin_base_url(url)}/robots.txt"

        try:
            response = self._client.get(
                robots_url,
                headers={"User-Agent": self._user_agent},
                timeout=self._timeout,
                follow_redirects=False,
            )
        except httpx.InvalidURL:
            raise ValueError("invalid URL") from None
        except httpx.HTTPError:
            return RobotsDecision(
                allowed=False,
                crawl_delay=None,
                reason="robots_unavailable",
            )

        if response.status_code == 404:
            return RobotsDecision(
                allowed=True,
                crawl_delay=None,
                reason="allowed_no_robots",
            )

        if response.status_code != 200:
            return RobotsDecision(
                allowed=False,
                crawl_delay=None,
                reason="robots_unavailable",
            )

        body = response.text[:_MAX_ROBOTS_CHARS]
        parser = RobotFileParser()
        parser.parse(body.splitlines())

        delay = _parse_crawl_delay(parser.crawl_delay(self._user_agent))
        if not parser.can_fetch(self._user_agent, url):
            return RobotsDecision(
                allowed=False,
                crawl_delay=delay,
                reason="robots_disallowed",
            )

        return RobotsDecision(
            allowed=True,
            crawl_delay=delay,
            reason="allowed",
        )
