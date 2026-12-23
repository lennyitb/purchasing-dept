"""Helpers shared by the recipes."""

from __future__ import annotations

import re

_THT_WORDS = re.compile(r"\b(tht|through[- ]hole|dip|axial|radial)\b", re.I)


def norm(s: str) -> str:
    """Compare part numbers ignoring case, spaces, dashes and other marks."""
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


def query_for(candidate: dict) -> str:
    if candidate.get("mpn"):
        return candidate["mpn"]
    return " ".join(x for x in (candidate.get("manufacturer"), candidate.get("description")) if x)


def wants_tht(line: dict) -> bool:
    return bool(_THT_WORDS.search(line.get("spec") or "")) and not line.get("footprint_free")
