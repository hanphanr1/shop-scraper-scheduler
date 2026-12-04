"""Module entry point for ``python -m shop_scraper``."""

from __future__ import annotations

import sys

from shop_scraper.cli import main

if __name__ == "__main__":
    sys.exit(main())
