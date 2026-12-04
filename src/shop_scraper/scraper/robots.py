"""Polite robots.txt fetcher and evaluator using urllib.robotparser."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Final
from urllib.robotparser import RobotFileParser

import httpx

from shop_scraper.scraper._url import origin_base_url, validate_http_url

_MAX_ROBOTS_BYTES: Final[int] = 512_000
_MAX_CRAWL_DELAY_SECONDS: Final[int] = 3600
_ASCII_CRAWL_DELAY_RE: Final[re.Pattern[str]] = re.compile(r"\A[0-9]{1,4}\Z")
_ASCII_REQUEST_RATE_RE: Final[re.Pattern[str]] = re.compile(r"\A[0-9]{1,6}/[0-9]{1,6}\Z")


@dataclass(frozen=True, slots=True)
class RobotsDecision:
    """Outcome of evaluating <origin>/robots.txt for a target URL."""

    allowed: bool
    crawl_delay: float | None
    reason: str


def _read_bounded_body(response: httpx.Response, limit: int) -> bytes | None:
    """Stream the response body, returning None when it exceeds limit bytes."""
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_bytes():
        if not chunk:
            continue
        total += len(chunk)
        if total > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _parse_crawl_delay(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        if raw < 0 or raw > _MAX_CRAWL_DELAY_SECONDS:
            return None
        return float(raw)
    if isinstance(raw, float):
        if not math.isfinite(raw) or raw < 0.0 or raw > _MAX_CRAWL_DELAY_SECONDS:
            return None
        return raw
    if isinstance(raw, str):
        cleaned = raw.strip()
        if _ASCII_CRAWL_DELAY_RE.match(cleaned) is None:
            return None
        parsed = int(cleaned)
        if parsed > _MAX_CRAWL_DELAY_SECONDS:
            return None
        return float(parsed)
    return None


def _agent_matches(agent_token: str, user_agent: str) -> tuple[bool, bool]:
    """Return (is_wildcard, is_specific_match) following urllib.robotparser semantics."""
    token = agent_token.strip().lower()
    if not token:
        return False, False
    if token == "*":
        return True, False
    ua_head = user_agent.split("/")[0].lower()
    return False, token in ua_head


def _preprocess_robots_lines(
    lines: list[str],
    user_agent: str,
) -> tuple[list[str], bool]:
    """Validate numeric robots directives before RobotFileParser to prevent DoS/overflow.

    Returns (sanitized_lines, unsupported_crawl_delay_applies).
    Any Crawl-delay outside ASCII integer 0..3600 (or malformed) is omitted from the lines
    fed to RobotFileParser so Disallow/Allow rules are still parsed safely, while recording
    whether an unsupported Crawl-delay applied to this user-agent.
    """
    sanitized: list[str] = []
    state = 0  # 0=start, 1=user-agent header, 2=rules
    group_has_wildcard = False
    group_has_specific = False

    has_specific_group = False
    specific_bad_delay = False
    wildcard_bad_delay = False

    def _reset_group() -> None:
        nonlocal state, group_has_wildcard, group_has_specific
        state = 0
        group_has_wildcard = False
        group_has_specific = False

    for raw_line in lines:
        if not raw_line:
            _reset_group()
            sanitized.append(raw_line)
            continue

        stripped = raw_line.split("#", 1)[0].strip()
        if not stripped:
            continue

        parts = stripped.split(":", 1)
        if len(parts) != 2:
            sanitized.append(raw_line)
            continue

        directive = parts[0].strip().lower()
        value = parts[1].strip()

        if directive == "user-agent":
            if state == 2:
                _reset_group()
            is_wild, is_spec = _agent_matches(value, user_agent)
            if is_wild:
                group_has_wildcard = True
            if is_spec:
                group_has_specific = True
                has_specific_group = True
            state = 1
            sanitized.append(raw_line)
            continue

        if directive in {"allow", "disallow"}:
            if state != 0:
                state = 2
            sanitized.append(raw_line)
            continue

        if directive == "crawl-delay":
            if state != 0:
                state = 2
                if (
                    _ASCII_CRAWL_DELAY_RE.match(value) is not None
                    and int(value) <= _MAX_CRAWL_DELAY_SECONDS
                ):
                    sanitized.append(f"Crawl-delay: {value}")
                else:
                    if group_has_specific:
                        specific_bad_delay = True
                    if group_has_wildcard:
                        wildcard_bad_delay = True
            continue

        if directive == "request-rate":
            if state != 0:
                state = 2
                if _ASCII_REQUEST_RATE_RE.match(value) is not None:
                    sanitized.append(f"Request-rate: {value}")
            continue

        sanitized.append(raw_line)

    unsupported_applies = specific_bad_delay if has_specific_group else wildcard_bad_delay
    return sanitized, unsupported_applies


class RobotsGate:
    """Fetches and evaluates <origin>/robots.txt using an injected httpx.Client.

    Conservative policy:
    - 404 -> allowed (no robots.txt).
    - Network error, timeout, redirect, or non-200/404 status -> disallowed (robots_unavailable).
    - Body larger than 512000 bytes -> disallowed (robots_unavailable). The body is
      streamed with that byte cap and is not parsed when the cap is exceeded.
    - Disallow match -> disallowed (robots_disallowed).
    - Unsupported or oversized Crawl-delay (> 3600 s or non-integer) for the matching
      user-agent group -> disallowed (robots_disallowed) rather than ignoring the directive.
    """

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
            with self._client.stream(
                "GET",
                robots_url,
                headers={"User-Agent": self._user_agent},
                timeout=self._timeout,
                follow_redirects=False,
            ) as response:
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

                raw_body = _read_bounded_body(response, _MAX_ROBOTS_BYTES)
                if raw_body is None:
                    return RobotsDecision(
                        allowed=False,
                        crawl_delay=None,
                        reason="robots_unavailable",
                    )
                body = raw_body.decode("utf-8", errors="replace")
        except httpx.InvalidURL:
            raise ValueError("invalid URL") from None
        except httpx.HTTPError:
            return RobotsDecision(
                allowed=False,
                crawl_delay=None,
                reason="robots_unavailable",
            )

        sanitized_lines, unsupported_crawl_delay = _preprocess_robots_lines(
            body.splitlines(),
            self._user_agent,
        )
        parser = RobotFileParser()
        parser.parse(sanitized_lines)

        if not parser.can_fetch(self._user_agent, url):
            return RobotsDecision(
                allowed=False,
                crawl_delay=None,
                reason="robots_disallowed",
            )

        if unsupported_crawl_delay:
            return RobotsDecision(
                allowed=False,
                crawl_delay=None,
                reason="robots_disallowed",
            )

        delay = _parse_crawl_delay(parser.crawl_delay(self._user_agent))
        return RobotsDecision(
            allowed=True,
            crawl_delay=delay,
            reason="allowed",
        )
