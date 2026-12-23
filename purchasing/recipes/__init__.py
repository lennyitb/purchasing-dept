"""Supplier recipes: how to search one supplier's site and read its offers.

Each recipe module has
    fetch(page, query) -> raw   drive a Playwright page, return what it read
    parse(raw, candidate, line, today) -> list of offer dicts (see offers.create_offer)
parse is pure so it can be tested against saved pages.
"""

from __future__ import annotations

from . import aliexpress, lcsc
from .common import norm, query_for, wants_tht

RECIPES = {"lcsc": lcsc, "aliexpress": aliexpress}

__all__ = ["RECIPES", "norm", "query_for", "wants_tht"]
