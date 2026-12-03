"""Storage package: observation ingest, deduplication, and change detection."""

from __future__ import annotations

from shop_scraper.storage.ingest import IngestStats, store_records

__all__ = [
    "IngestStats",
    "store_records",
]
