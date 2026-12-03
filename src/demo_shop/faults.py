"""Counter-deterministic fault injection plan for the self-hosted demo shop."""

from __future__ import annotations

import hashlib
import random
import threading
from collections.abc import Callable, Sequence

from demo_shop.market import ShopProduct
from shop_scraper.config import ShopConfig


def missing_price_product_id(
    seed: int,
    day: int,
    products: Sequence[ShopProduct],
) -> str | None:
    """Deterministically choose one listed product id for the missing-price fault."""
    if not products:
        return None
    sorted_ids = sorted(product.id for product in products)
    digest = hashlib.sha256(f"{seed}|{day}|missing_price".encode()).digest()
    rng = random.Random(int.from_bytes(digest[:8], "big"))
    return sorted_ids[rng.randrange(len(sorted_ids))]


class FaultPlan:
    """Mutable, thread-safe, counter-deterministic demo-shop fault plan."""

    def __init__(
        self,
        *,
        latency_ms: int = 0,
        error_burst: int = 0,
        error_every: int = 0,
        missing_price_loads: int = 0,
        reorder: bool = False,
    ) -> None:
        self._lock = threading.Lock()
        self._latency_ms = 0
        self._error_burst = 0
        self._error_every = 0
        self._missing_price_loads = 0
        self._reorder = False

        self._api_call_count = 0
        self._error_count = 0
        self._order_counter = 0

        self.latency_ms = latency_ms
        self.error_burst = error_burst
        self.error_every = error_every
        self.missing_price_loads = missing_price_loads
        self.reorder = reorder

    @classmethod
    def from_config(cls, config: ShopConfig) -> FaultPlan:
        """Build a FaultPlan initialized from a ShopConfig."""
        return cls(
            latency_ms=config.fault_latency_ms,
            error_burst=config.fault_error_burst,
            error_every=config.fault_error_every,
            missing_price_loads=config.fault_missing_price_loads,
            reorder=config.fault_reorder,
        )

    @property
    def latency_ms(self) -> int:
        with self._lock:
            return self._latency_ms

    @latency_ms.setter
    def latency_ms(self, value: int) -> None:
        if value < 0:
            raise ValueError("latency_ms must be >= 0")
        with self._lock:
            self._latency_ms = value

    @property
    def error_burst(self) -> int:
        with self._lock:
            return self._error_burst

    @error_burst.setter
    def error_burst(self, value: int) -> None:
        if value < 0:
            raise ValueError("error_burst must be >= 0")
        with self._lock:
            self._error_burst = value

    @property
    def error_every(self) -> int:
        with self._lock:
            return self._error_every

    @error_every.setter
    def error_every(self, value: int) -> None:
        if value < 0:
            raise ValueError("error_every must be >= 0")
        with self._lock:
            self._error_every = value
            self._api_call_count = 0

    @property
    def missing_price_loads(self) -> int:
        with self._lock:
            return self._missing_price_loads

    @missing_price_loads.setter
    def missing_price_loads(self, value: int) -> None:
        if value < -1:
            raise ValueError("missing_price_loads must be >= -1")
        with self._lock:
            self._missing_price_loads = value

    @property
    def reorder(self) -> bool:
        with self._lock:
            return self._reorder

    @reorder.setter
    def reorder(self, value: bool) -> None:
        with self._lock:
            self._reorder = bool(value)

    def reset(self) -> None:
        """Clear all configured faults and reset internal counters."""
        with self._lock:
            self._latency_ms = 0
            self._error_burst = 0
            self._error_every = 0
            self._missing_price_loads = 0
            self._reorder = False
            self._api_call_count = 0
            self._error_count = 0
            self._order_counter = 0

    def apply_latency(self, sleep: Callable[[float], None]) -> None:
        """Sleep for the configured latency using the injected sleep function."""
        delay_ms = self.latency_ms
        if delay_ms > 0:
            sleep(delay_ms / 1000.0)

    def check_error(self) -> int | None:
        """Advance API call counters and return an alternating 503/500 status if faulting."""
        with self._lock:
            self._api_call_count += 1
            should_fail = False
            if self._error_burst > 0:
                self._error_burst -= 1
                should_fail = True
            elif self._error_every > 0 and self._api_call_count % self._error_every == 0:
                should_fail = True

            if not should_fail:
                return None

            self._error_count += 1
            return 503 if self._error_count % 2 == 1 else 500

    def begin_traversal(self) -> tuple[int, bool]:
        """Allocate (order_seed, missing_price_active) for a new catalogue traversal."""
        with self._lock:
            if self._reorder:
                self._order_counter += 1
                order_seed = self._order_counter
            else:
                order_seed = 0

            if self._missing_price_loads == -1:
                missing_price = True
            elif self._missing_price_loads > 0:
                self._missing_price_loads -= 1
                missing_price = True
            else:
                missing_price = False

            return order_seed, missing_price
