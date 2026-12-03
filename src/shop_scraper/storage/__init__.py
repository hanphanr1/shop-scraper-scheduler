"""Storage package: observation ingest, deduplication, and change detection."""

from __future__ import annotations

from shop_scraper.storage.detect import compute_pct_change_bp, detect_changes
from shop_scraper.storage.ingest import IngestStats, store_records

__all__ = [
    "IngestStats",
    "compute_pct_change_bp",
    "detect_changes",
    "store_records",
]
