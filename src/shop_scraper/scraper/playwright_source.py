"""Polite headless Chromium PageSource using the synchronous Playwright API."""

from __future__ import annotations

import contextlib
import random
import time
from collections.abc import Callable, Sequence
from types import TracebackType
from typing import Final, Protocol
from urllib.parse import urljoin

from playwright.sync_api import (
    APIResponse,
    Browser,
    BrowserContext,
    Page,
    Playwright,
    Route,
    WebSocketRoute,
    sync_playwright,
)
from playwright.sync_api import (
    Error as PlaywrightError,
)
from playwright.sync_api import (
    TimeoutError as PlaywrightTimeoutError,
)

from shop_scraper.backoff import backoff_delay
from shop_scraper.config import Settings
from shop_scraper.netguard import require_allowed_host
from shop_scraper.scraper._url import Origin, extract_origin, origin_base_url, validate_http_url
from shop_scraper.scraper.source import PageFetchError, RenderedPage


class CataloguePage(Protocol):
    """Minimal page operations needed to drive one catalogue pass."""

    def goto(self, url: str, timeout_ms: int) -> int | None: ...

    def has_end_marker(self) -> bool: ...

    def card_count(self) -> int: ...

    def is_error_visible(self) -> bool: ...

    def is_load_more_visible(self) -> bool: ...

    def scroll_last_card_into_view(self, timeout_ms: int) -> None: ...

    def click_load_more(self, timeout_ms: int) -> None: ...

    def click_retry(self, timeout_ms: int) -> None: ...

    def content(self) -> str: ...

    def current_url(self) -> str: ...


_REDIRECT_STATUSES: Final[frozenset[int]] = frozenset({301, 302, 303, 307, 308})
_MAX_REDIRECT_HOPS: Final[int] = 5


def is_same_origin_request(request_url: str, allowed_origin: Origin) -> bool:
    """Return True only when request_url is a valid http(s) URL matching allowed_origin."""
    try:
        return extract_origin(request_url) == allowed_origin
    except ValueError:
        return False


def resolve_redirect_hop(
    current_url: str,
    location: str | None,
    allowed_origin: Origin,
) -> tuple[str | None, str | None]:
    """Resolve one redirect Location header and enforce allowed_origin without userinfo.

    Returns (next_url, None) when permitted, or (None, blocked_origin_label) when rejected.
    """
    if location is None:
        return None, "invalid-origin"
    cleaned = location.strip()
    if not cleaned:
        return None, "invalid-origin"
    try:
        cleaned.encode("utf-8")
    except UnicodeEncodeError:
        return None, "invalid-origin"
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        return None, "invalid-origin"

    try:
        resolved = urljoin(current_url, cleaned)
        validate_http_url(resolved)
        next_origin = extract_origin(resolved)
    except ValueError:
        return None, "invalid-origin"

    if next_origin != allowed_origin:
        return None, origin_base_url(resolved)
    return resolved, None


def _extract_location_header(response: APIResponse) -> str | None:
    for key, value in response.headers.items():
        if key.lower() == "location":
            return value
    return None


def _remaining_ms(deadline: float, cap_seconds: float, monotonic: Callable[[], float]) -> int:
    remaining = max(0.0, min(cap_seconds, deadline - monotonic()))
    return max(1, int(remaining * 1000))


def _sleep_clamped(
    seconds: float,
    deadline: float,
    sleep: Callable[[float], None],
    monotonic: Callable[[], float],
) -> None:
    remaining = deadline - monotonic()
    if remaining <= 0.0:
        return
    delay = min(seconds, remaining)
    if delay > 0.0:
        sleep(delay)


def drive_catalogue_pass(
    page: CataloguePage,
    url: str,
    settings: Settings,
    *,
    sleep: Callable[[float], None],
    monotonic: Callable[[], float],
    rng: random.Random,
) -> RenderedPage:
    """Execute one bounded scroll/load-more/retry pass over a CataloguePage."""
    validate_http_url(url)

    pass_deadline = monotonic() + settings.pass_timeout_seconds
    scroll_pause_s = settings.scroll_pause_ms / 1000.0
    poll_step_s = min(0.05, scroll_pause_s) if scroll_pause_s > 0.0 else 0.05

    nav_timeout_ms = _remaining_ms(pass_deadline, settings.nav_timeout_seconds, monotonic)
    status = page.goto(url, timeout_ms=nav_timeout_ms)
    if status is not None and status >= 400:
        raise PageFetchError(f"http_{status}", f"HTTP {status} response")

    # Wait for the first product card, an error state, or the end-of-list marker.
    initial_deadline = min(pass_deadline, monotonic() + settings.element_timeout_seconds)
    while (
        page.card_count() == 0
        and not page.is_error_visible()
        and not page.has_end_marker()
        and monotonic() < initial_deadline
    ):
        _sleep_clamped(poll_step_s, initial_deadline, sleep, monotonic)

    if page.card_count() == 0 and not page.is_error_visible() and not page.has_end_marker():
        raise PageFetchError("initial_timeout", "timed out waiting for catalogue content")

    last_count = page.card_count()
    stall_since = monotonic()
    in_page_retries = 0

    while not page.has_end_marker():
        now = monotonic()
        if now >= pass_deadline:
            break

        if page.is_error_visible():
            if in_page_retries >= settings.inpage_retries:
                break
            in_page_retries += 1
            delay = backoff_delay(
                in_page_retries,
                settings.backoff_base_seconds,
                settings.backoff_cap_seconds,
                rng,
            )
            _sleep_clamped(delay, pass_deadline, sleep, monotonic)
            if monotonic() >= pass_deadline:
                break
            retry_timeout_ms = _remaining_ms(
                pass_deadline,
                settings.element_timeout_seconds,
                monotonic,
            )
            page.click_retry(timeout_ms=retry_timeout_ms)
            if scroll_pause_s > 0.0:
                _sleep_clamped(scroll_pause_s, pass_deadline, sleep, monotonic)
            stall_since = monotonic()
            continue

        current_count = page.card_count()
        if current_count > last_count:
            last_count = current_count
            stall_since = monotonic()

        if current_count > 0:
            action_timeout_ms = _remaining_ms(
                pass_deadline,
                settings.element_timeout_seconds,
                monotonic,
            )
            page.scroll_last_card_into_view(timeout_ms=action_timeout_ms)
            _sleep_clamped(
                scroll_pause_s if scroll_pause_s > 0.0 else poll_step_s,
                pass_deadline,
                sleep,
                monotonic,
            )

            if page.has_end_marker():
                break
            if page.is_error_visible():
                continue

            after_scroll = page.card_count()
            if after_scroll > last_count:
                last_count = after_scroll
                stall_since = monotonic()
                continue

            if page.is_load_more_visible() and monotonic() < pass_deadline:
                click_timeout_ms = _remaining_ms(
                    pass_deadline,
                    settings.element_timeout_seconds,
                    monotonic,
                )
                page.click_load_more(timeout_ms=click_timeout_ms)
                _sleep_clamped(
                    scroll_pause_s if scroll_pause_s > 0.0 else poll_step_s,
                    pass_deadline,
                    sleep,
                    monotonic,
                )
                after_click = page.card_count()
                if after_click > last_count:
                    last_count = after_click
                    stall_since = monotonic()
                    continue
        else:
            _sleep_clamped(poll_step_s, pass_deadline, sleep, monotonic)
            after_wait = page.card_count()
            if after_wait > last_count:
                last_count = after_wait
                stall_since = monotonic()
                continue

        if monotonic() - stall_since >= settings.element_timeout_seconds:
            break

    if not page.has_end_marker() and page.card_count() == 0:
        if page.is_error_visible():
            raise PageFetchError(
                "inpage_retries_exhausted",
                "catalogue failed to load after in-page retries",
            )
        raise PageFetchError("no_content", "no catalogue items rendered")

    return RenderedPage(
        html=page.content(),
        final_url=page.current_url(),
        in_page_retries=in_page_retries,
    )


class _PlaywrightPageAdapter:
    """Thin adapter binding CataloguePage operations to a Playwright Page."""

    def __init__(self, page: Page) -> None:
        self._page = page

    def goto(self, url: str, timeout_ms: int) -> int | None:
        for attempt in range(2):
            try:
                response = self._page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            except PlaywrightTimeoutError:
                raise PageFetchError("nav_timeout", "navigation timed out") from None
            except PlaywrightError as exc:
                if attempt == 0 and "chrome-error://chromewebdata/" in str(exc):
                    with contextlib.suppress(PlaywrightError):
                        self._page.wait_for_timeout(100)
                    continue
                raise PageFetchError("nav_error", "navigation failed") from None
            return response.status if response is not None else None
        raise PageFetchError("nav_error", "navigation failed")

    def has_end_marker(self) -> bool:
        return self._page.locator("#end-of-list").count() > 0

    def card_count(self) -> int:
        return self._page.locator("article.product-card").count()

    def is_error_visible(self) -> bool:
        locator = self._page.locator("#list-error")
        return locator.count() > 0 and locator.is_visible()

    def is_load_more_visible(self) -> bool:
        locator = self._page.locator("#load-more")
        return locator.count() > 0 and locator.is_visible()

    def scroll_last_card_into_view(self, timeout_ms: int) -> None:
        try:
            cards = self._page.locator("article.product-card")
            if cards.count() > 0:
                cards.last.scroll_into_view_if_needed(timeout=timeout_ms)
        except PlaywrightError:
            return

    def click_load_more(self, timeout_ms: int) -> None:
        try:
            self._page.locator("#load-more").click(timeout=min(timeout_ms, 1000))
        except PlaywrightError:
            return

    def click_retry(self, timeout_ms: int) -> None:
        try:
            self._page.locator("#list-retry").click(timeout=timeout_ms)
        except PlaywrightError:
            return

    def content(self) -> str:
        return self._page.content()

    def current_url(self) -> str:
        return self._page.url


class PlaywrightSource:
    """Context manager owning one headless Chromium browser, context, and page."""

    def __init__(
        self,
        settings: Settings,
        sleep: Callable[[float], None] = time.sleep,
        *,
        rng: random.Random | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        init_scripts: Sequence[str] = (),
    ) -> None:
        self._settings = settings
        self._sleep = sleep
        self._rng = rng if rng is not None else random.Random()
        self._monotonic = monotonic
        self._init_scripts = tuple(init_scripts)

        self._allowed_origin: Origin = extract_origin(settings.target_url)
        self._entered: bool = False
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._last_nav_at: float | None = None

        self.observed_request_origins: list[str] = []
        self.blocked_request_origins: list[str] = []

    def __repr__(self) -> str:
        return f"PlaywrightSource(entered={self._entered}, started={self._page is not None})"

    @property
    def page(self) -> Page:
        """Expose the active Playwright page after a permitted fetch has started Chromium."""
        if not self._entered:
            raise RuntimeError("PlaywrightSource must be entered as a context manager")
        if self._page is None:
            raise RuntimeError("PlaywrightSource browser has not been started")
        return self._page

    def _handle_route(self, route: Route) -> None:
        current_url = route.request.url
        try:
            if not is_same_origin_request(current_url, self._allowed_origin):
                try:
                    blocked = origin_base_url(current_url)
                except ValueError:
                    blocked = "invalid-origin"
                self.blocked_request_origins.append(blocked)
                route.abort("blockedbyclient")
                return

            self.observed_request_origins.append(origin_base_url(current_url))
            fetch_timeout_ms = int(self._settings.nav_timeout_seconds * 1000)
            method = route.request.method

            for hop in range(_MAX_REDIRECT_HOPS + 1):
                if hop == 0:
                    response = route.fetch(max_redirects=0, timeout=fetch_timeout_ms)
                else:
                    response = route.fetch(
                        url=current_url,
                        method=method,
                        max_redirects=0,
                        timeout=fetch_timeout_ms,
                    )

                status = response.status
                if status not in _REDIRECT_STATUSES:
                    try:
                        route.fulfill(response=response)
                    finally:
                        response.dispose()
                    return

                location = _extract_location_header(response)
                response.dispose()

                if hop >= _MAX_REDIRECT_HOPS:
                    self.blocked_request_origins.append("redirect-limit")
                    route.abort("blockedbyclient")
                    return

                next_url, blocked_label = resolve_redirect_hop(
                    current_url,
                    location,
                    self._allowed_origin,
                )
                if next_url is None:
                    self.blocked_request_origins.append(blocked_label or "invalid-origin")
                    route.abort("blockedbyclient")
                    return

                self.observed_request_origins.append(origin_base_url(next_url))
                if status == 303 or (status in {301, 302} and method == "POST"):
                    method = "GET"
                current_url = next_url
        except PlaywrightError:
            try:
                route.abort("failed")
            except PlaywrightError:
                return

    def _handle_web_socket(self, websocket: WebSocketRoute) -> None:
        """Close WebSocket connections whose origin is not the configured target."""
        if is_same_origin_request(websocket.url, self._allowed_origin):
            try:
                websocket.connect_to_server()
            except PlaywrightError:
                with contextlib.suppress(PlaywrightError):
                    websocket.close()
            return
        with contextlib.suppress(PlaywrightError):
            websocket.close()

    def _ensure_browser(self) -> Page:
        if self._page is not None:
            return self._page

        playwright = sync_playwright().start()
        try:
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context(
                user_agent=self._settings.user_agent,
                service_workers="block",
            )
            context.route("**/*", self._handle_route)
            context.route_web_socket(lambda _url: True, self._handle_web_socket)
            for script in self._init_scripts:
                context.add_init_script(script)
            page = context.new_page()
            page.set_default_timeout(int(self._settings.element_timeout_seconds * 1000))
            page.set_default_navigation_timeout(int(self._settings.nav_timeout_seconds * 1000))
        except Exception:
            playwright.stop()
            raise

        self._playwright = playwright
        self._browser = browser
        self._context = context
        self._page = page
        return page

    def __enter__(self) -> PlaywrightSource:
        self._entered = True
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        _ = (exc_type, exc, tb)
        self._entered = False
        page, context, browser, playwright = (
            self._page,
            self._context,
            self._browser,
            self._playwright,
        )
        self._page = None
        self._context = None
        self._browser = None
        self._playwright = None

        try:
            if page is not None:
                page.close()
        finally:
            try:
                if context is not None:
                    context.close()
            finally:
                try:
                    if browser is not None:
                        browser.close()
                finally:
                    if playwright is not None:
                        playwright.stop()

    def fetch(self, url: str) -> RenderedPage:
        """Navigate to url within the managed browser page and return its rendered snapshot."""
        if not self._entered:
            raise RuntimeError("PlaywrightSource must be entered as a context manager")

        require_allowed_host(url, self._settings.allowed_target_hosts)
        if extract_origin(url) != self._allowed_origin:
            raise ValueError("URL origin does not match configured target origin")

        page = self._ensure_browser()

        if self._last_nav_at is not None and self._settings.min_interval_seconds > 0.0:
            elapsed = self._monotonic() - self._last_nav_at
            remaining = self._settings.min_interval_seconds - elapsed
            if remaining > 0.0:
                self._sleep(remaining)
        self._last_nav_at = self._monotonic()

        adapter = _PlaywrightPageAdapter(page)
        return drive_catalogue_pass(
            adapter,
            url,
            self._settings,
            sleep=self._sleep,
            monotonic=self._monotonic,
            rng=self._rng,
        )
