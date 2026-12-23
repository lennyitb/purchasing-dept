"""AliExpress: read the search result cards (title, price, delivery)."""

from __future__ import annotations

import re
from datetime import date

from .common import norm

SEARCH = "https://www.aliexpress.us/w/wholesale-{}.html"
MAX_OFFERS = 5

_PRICE = re.compile(r"^\$([\d,]+(?:\.\d+)?)$")
_EACH = re.compile(r"^\$([\d,]+(?:\.\d+)?) each, ≥ (\d+) pieces?$")
_PACK = re.compile(r"(?<![\d/])(\d{1,5})\s*(?:pcs|pc|pieces|piece|psc)\b", re.I)
_MULTI_PACK = re.compile(r"\d+\s*/\s*\d+\s*(?:pcs|pc|pieces)", re.I)
_KIT = re.compile(r"\b(kit|assort\w*|\d+\s*values?|value)\b", re.I)
_SPLIT = re.compile(r"[\s,/()\[\]+]+")
# Tokens that look like part numbers but are sizes, ratings or counts.
_NOT_PART = re.compile(r"^\d+(?:\.\d+)?(?:PCS|PC|PIECES|A|V|W|MM|CM|MA|KV|VAC|VDC|K|M|G|MB|GB|UF|NF|PF|OHM|LOT)?$|^M\d+(?:X\d+)*$")


def _part_tokens(title: str) -> set[str]:
    out = set()
    for t in _SPLIT.split(title.upper().replace("\u2011", "-")):
        n = norm(t)
        if len(n) >= 4 and re.search(r"[A-Z]", n) and re.search(r"\d", n) and not _NOT_PART.match(n):
            out.add(n)
    return out
_DELIVERY = re.compile(r"Delivery:\s*(?:\w+\.?\s+\d+\s*-\s*)?(\w+)\.?\s+(\d+)")
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def fetch(page, query: str):
    slug = re.sub(r"\s+", "-", query.strip())
    page.goto(SEARCH.format(slug), wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(4000)
    return page.eval_on_selector_all(
        'a[href*="/item/"]',
        'els => els.slice(0, 20).map(a => ({href: a.href.split("?")[0], text: a.innerText}))',
    )


def _days_until(month: str, day: int, today: date) -> int | None:
    m = _MONTHS.get(month[:3].lower())
    if not m:
        return None
    when = date(today.year, m, day)
    if when < today:
        when = date(today.year + 1, m, day)
    return (when - today).days


def parse(raw, candidate: dict, line: dict, today: date | None = None) -> list[dict]:
    today = today or date.today()
    mpn = norm(candidate.get("mpn", ""))
    out = []
    for card in raw or []:
        href = card.get("href", "")
        m = re.search(r"/item/(\d+)\.html", href)
        if not m:
            continue
        rows = [r.strip() for r in card.get("text", "").split("\n") if r.strip()]
        if not rows:
            continue
        title = rows[0]
        prices = [float(p.group(1).replace(",", "")) for r in rows if (p := _PRICE.match(r))]
        if not prices:
            continue
        price = prices[0]
        notes = []
        if mpn:
            tokens = _part_tokens(title)
            if mpn in tokens:
                match = "exact"
            elif any(t.startswith(mpn) for t in tokens):
                match = "review"
                notes.append("A longer part number (a variant of this part): check it.")
            else:
                continue
            others = {t for t in tokens if not t.startswith(mpn) and not mpn.startswith(t)}
            if match == "exact" and len(others) >= 2:
                match = "likely"
                notes.append(f"The listing covers several parts: choose {candidate['mpn']} when ordering.")
        else:
            match = "review"
            notes.append("Found by searching the description: check it fits.")
        packs = [int(x) for x in _PACK.findall(title)]
        pack = packs[0] if len(packs) == 1 else 1
        if _MULTI_PACK.search(title) or len(packs) > 1:
            match = "review" if match != "likely" else "likely"
            notes.append("Listing offers several pack sizes: check which one this price is.")
        if _KIT.search(title):
            match = "review"
            notes.append("A kit of mixed parts: only some pieces are this part.")
        breaks = [[pack, price / pack]]
        for r in rows:
            e = _EACH.match(r)
            if e:
                breaks.append([int(e.group(2)) * pack, float(e.group(1).replace(",", "")) / pack])
        days = None
        for r in rows:
            d = _DELIVERY.search(r)
            if d:
                days = _days_until(d.group(1), int(d.group(2)), today)
                break
        out.append({
            "sku": m.group(1),
            "title": title,
            "url": href,
            "price_breaks": breaks,
            "moq": pack,
            "multiple": pack,
            "stock": None,
            "ship_days": days,
            "package": "",
            "match": match,
            "match_note": " ".join(notes + ([f"Sold in packs of {pack}."] if pack > 1 else [])),
        })
    order = {"exact": 0, "likely": 1, "review": 2}
    out.sort(key=lambda o: order[o["match"]])
    exact = [o for o in out if o["match"] != "review"]
    rest = [o for o in out if o["match"] == "review"]
    return (exact + rest)[:MAX_OFFERS] if mpn else rest[:3]
