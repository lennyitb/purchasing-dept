"""LCSC: the search page calls a JSON endpoint; read that response."""

from __future__ import annotations

import json

from .common import norm, wants_tht

HOME = "https://www.lcsc.com/"
API = "https://wmsc.lcsc.com/ftps/wm/search/v3/global"
MAX_OFFERS = 5

# Ask LCSC's own search endpoint with the browser's cookies, after a visit to
# the site. (Reading the response of a page load fails when LCSC redirects a
# single hit to its product page, and a fetch() from inside the page can hang
# with no timeout.)


def fetch(page, query: str):
    if "lcsc.com" not in (page.url or ""):
        page.goto(HOME, wait_until="domcontentloaded", timeout=45000)
    r = page.request.post(API, timeout=30000, headers={"Content-Type": "application/json"},
                          data=json.dumps({"keyword": query, "secondKeyword": "", "brandIdList": [],
                                           "catalogIdList": [], "isStock": False, "isAsianBrand": False,
                                           "isDeals": False, "isRohsCert": False}))
    if not r.ok:
        raise RuntimeError(f"LCSC search answered {r.status}")
    return r.json()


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


def _offer(it) -> dict | None:
    """One LCSC product as an offer dict (match left for the caller), or None
    when it has no price or isn't sold outside China."""
    prices = [p for p in it.get("productPriceList") or [] if p.get("usdPrice") is not None]
    if not prices or it.get("isForeignOnsale") is False:
        return None
    model = it.get("productModel") or ""
    # productDescEn is often empty; productIntroEn ("D Latch 2V~6V 8 14ns DIP-20
    # Latches RoHS") and the catalog names say what the part is.
    desc = " ".join(dict.fromkeys(x for x in (
        it.get("productDescEn"), it.get("productIntroEn"), it.get("parentCatalogName"),
        it.get("catalogName")) if x))
    return {
        "sku": it.get("productCode", ""),
        "title": " ".join(x for x in (it.get("brandNameEn"), model, desc) if x),
        "url": f"https://www.lcsc.com/product-detail/{it.get('productCode', '')}.html",
        "price_breaks": [[int(p["ladder"]), float(p["usdPrice"])] for p in prices],
        "moq": int(it.get("minBuyNumber") or prices[0]["ladder"]),
        "multiple": int(it.get("split") or 1),
        "stock": it.get("stockNumber"),
        "package": it.get("encapStandard") or "",
        # what the part is, for a suggested alternative
        "mpn": model,
        "manufacturer": it.get("brandNameEn") or "",
        "description": desc if (it.get("encapStandard") or "") in desc
                       else " ".join(x for x in (desc, it.get("encapStandard")) if x),
    }


def parse(raw, candidate: dict, line: dict, today=None) -> list[dict]:
    mpn = norm(candidate.get("mpn", ""))
    out = []
    for it in _products(raw):
        o = _offer(it)
        if not o:
            continue
        model, desc = o.pop("mpn"), o.pop("description")
        o.pop("manufacturer")
        match, note = "review", "Found by searching the description: check it fits."
        if mpn:
            if norm(model) == mpn:
                match, note = "exact", ""
            elif norm(model).startswith(mpn) or mpn.startswith(norm(model)):
                match, note = "review", f"Close part number: {model}."
            else:
                continue
        if wants_tht(line) and "surface mount" in desc.lower():
            match, note = "review", f"Surface mount ({o['package']}); the spec asks for through-hole."
        out.append({**o, "match": match, "match_note": note})
    exact = [o for o in out if o["match"] == "exact"]
    rest = [o for o in out if o["match"] != "exact"]
    return (exact + rest)[:MAX_OFFERS] if mpn else rest[:3]


def discover(raw, line: dict, today=None) -> list[dict]:
    """Every priced product a spec search turned up, each one a possible
    alternative (mpn, manufacturer, description) with its offer."""
    out = []
    for it in _products(raw):
        o = _offer(it)
        if o:
            out.append({**o, "match": "exact", "match_note": ""})
    return out
