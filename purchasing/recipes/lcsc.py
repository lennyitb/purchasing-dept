"""LCSC: the search page calls a JSON endpoint; read that response."""

from __future__ import annotations

from urllib.parse import quote

from .common import norm, wants_tht

SEARCH = "https://www.lcsc.com/search?q={}"
MAX_OFFERS = 5


def fetch(page, query: str):
    with page.expect_response(lambda r: "search/v3/global" in r.url, timeout=45000) as info:
        page.goto(SEARCH.format(quote(query)), wait_until="domcontentloaded", timeout=45000)
    return info.value.json()


def _products(raw) -> list[dict]:
    result = (raw or {}).get("result") or {}
    items = list(result.get("exactMatchResult") or [])
    vo = result.get("productSearchResultVO") or {}
    items += list(vo.get("productList") or [])
    seen, out = set(), []
    for it in items:
        code = it.get("productCode")
        if code and code not in seen:
            seen.add(code)
            out.append(it)
    return out


def parse(raw, candidate: dict, line: dict, today=None) -> list[dict]:
    mpn = norm(candidate.get("mpn", ""))
    out = []
    for it in _products(raw):
        prices = [p for p in it.get("productPriceList") or [] if p.get("usdPrice") is not None]
        if not prices or it.get("isForeignOnsale") is False:
            continue
        model = it.get("productModel", "")
        desc = it.get("productDescEn", "")
        match, note = "review", "Found by searching the description: check it fits."
        if mpn:
            if norm(model) == mpn:
                match, note = "exact", ""
            elif norm(model).startswith(mpn) or mpn.startswith(norm(model)):
                match, note = "review", f"Close part number: {model}."
            else:
                continue
        if wants_tht(line) and "surface mount" in desc.lower():
            match, note = "review", f"Surface mount ({it.get('encapStandard', '')}); the spec asks for through-hole."
        out.append({
            "sku": it.get("productCode", ""),
            "title": " ".join(x for x in (it.get("brandNameEn"), model, desc) if x),
            "url": f"https://www.lcsc.com/product-detail/{it.get('productCode', '')}.html",
            "price_breaks": [[int(p["ladder"]), float(p["usdPrice"])] for p in prices],
            "moq": int(it.get("minBuyNumber") or prices[0]["ladder"]),
            "multiple": int(it.get("split") or 1),
            "stock": it.get("stockNumber"),
            "package": it.get("encapStandard") or "",
            "match": match,
            "match_note": note,
        })
    exact = [o for o in out if o["match"] == "exact"]
    rest = [o for o in out if o["match"] != "exact"]
    return (exact + rest)[:MAX_OFFERS] if mpn else rest[:3]
