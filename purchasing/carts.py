"""Cart exports: turn one supplier's part of an order proposal into something
that supplier's site can take in one go, so nobody retypes part numbers.

- LCSC: a CSV for its BOM upload (lcsc.com/bom), which asks you to map the
  columns; Quantity and LCSC Part Number are enough.
- Digi-Key: FastAdd links (digikey.com/classic/ordering/fastadd.aspx) that put
  the parts straight in the cart, split to stay under ~1700 characters each.
  FastAdd wants Digi-Key part numbers (ending in -ND); where an offer has none,
  the manufacturer part number is sent and Digi-Key may ask you to pick.
- Mouser: a CSV for its BOM tool (mouser.com/bom), also column-mapped.
- Everyone else: a CSV with every detail and the listing links.

Nothing here signs in or orders: the person opens the cart and checks out.
"""

from __future__ import annotations

import csv
import io
from urllib.parse import urlencode

FASTADD = "https://www.digikey.com/classic/ordering/fastadd.aspx"
URL_LIMIT = 1700


def kind(supplier: dict) -> str:
    name = (supplier.get("recipe") or supplier.get("name") or "").lower()
    for k in ("lcsc", "digikey", "digi-key", "mouser"):
        if k in name:
            return k.replace("-", "")
    return "generic"


def _reference(row: dict) -> str:
    """A short note for the supplier's customer-reference field."""
    item = row["item"]
    return f"{item['project']}: {item['function']}"[:48]


def items(cart: dict) -> list[dict]:
    out = []
    for r in cart["rows"]:
        o = r["option"]
        out.append({
            "qty": o.qty,
            "sku": o.offer.get("sku") or "",
            "mpn": o.candidate.get("mpn") or "",
            "manufacturer": o.candidate.get("manufacturer") or "",
            "description": o.candidate.get("description") or "",
            "unit": o.unit,
            "url": o.offer.get("url") or "",
            "note": o.offer.get("match_note") or "",
            "ref": _reference(r),
        })
    return out


def _csv(header: list[str], rows: list[list]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return buf.getvalue()


def csv_for(cart: dict, generic: bool = False) -> tuple[str, str]:
    """(file name, CSV text) for this cart, in the supplier's own upload layout
    unless generic."""
    sup = cart["supplier"]
    its = items(cart)
    k = "generic" if generic else kind(sup)
    slug = "".join(ch for ch in sup["name"].lower() if ch.isalnum()) or "cart"
    if k == "lcsc":
        return f"{slug}-bom.csv", _csv(
            ["Quantity", "LCSC Part Number", "Manufacture Part Number", "Manufacturer", "Comment"],
            [[i["qty"], i["sku"], i["mpn"], i["manufacturer"], i["ref"]] for i in its])
    if k == "mouser":
        return f"{slug}-bom.csv", _csv(
            ["Mouser No", "Mfr No", "Manufacturer", "Quantity", "Customer No"],
            [[i["sku"], i["mpn"], i["manufacturer"], i["qty"], i["ref"]] for i in its])
    return f"{slug}-cart.csv", _csv(
        ["Quantity", "Supplier part number", "Manufacturer part number", "Manufacturer",
         "Description", "Unit price (USD)", "Link", "For", "Note"],
        [[i["qty"], i["sku"], i["mpn"], i["manufacturer"], i["description"], round(i["unit"], 4),
          i["url"], i["ref"], i["note"]] for i in its])


def fastadd_links(cart: dict, source: str = "purchasing-dept") -> list[str]:
    """Digi-Key FastAdd links that add every item to the cart, each URL kept
    under URL_LIMIT characters. Open them one after another."""
    links, params = [], []

    def url(ps):
        return f"{FASTADD}?{urlencode(ps + [('utm_source', source)])}"

    n = 0
    for i in items(cart):
        part = i["sku"] if i["sku"].upper().endswith("-ND") else (i["mpn"] or i["sku"])
        if not part:
            continue
        n += 1
        trio = [(f"part{n}", part), (f"qty{n}", str(i["qty"])), (f"cref{n}", i["ref"])]
        if params and len(url(params + trio)) > URL_LIMIT:
            links.append(url(params))
            params, n = [], 1
            trio = [("part1", part), ("qty1", str(i["qty"])), ("cref1", i["ref"])]
        params += trio
    if params:
        links.append(url(params))
    return links


def all_carts_csv(carts: list[dict]) -> str:
    """Every cart in one generic CSV, with a Supplier column."""
    rows = []
    for c in carts:
        for i in items(c):
            rows.append([c["supplier"]["name"], i["qty"], i["sku"], i["mpn"], i["manufacturer"],
                         i["description"], round(i["unit"], 4), i["url"], i["ref"], i["note"]])
    return _csv(["Supplier", "Quantity", "Supplier part number", "Manufacturer part number",
                 "Manufacturer", "Description", "Unit price (USD)", "Link", "For", "Note"], rows)
