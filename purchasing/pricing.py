"""Order proposals: the cheapest way to buy what the Build variants need.

For each line to buy, every live candidate's usable offers are options. The
optimizer tries every set of suppliers, gives each line its cheapest option
within that set, adds each used supplier's shipping and tariff, and keeps the
cheapest total. With a handful of suppliers that is exact, not a heuristic.
"""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, field
from datetime import date, timedelta

from . import designs as designs_mod
from . import offers as offers_mod
from . import store

MAX_SUPPLIERS = 14  # 2^14 sets is still quick
MAX_DESIGNS = 5  # every mix of ready designs is priced
DESIGN_LEVELS = ("small", "board", "redesign")


def unit_price(breaks: list[list[float]], qty: int) -> float:
    price = breaks[0][1]
    for q, p in breaks:
        if qty >= q:
            price = p
    return price


def buy(offer: dict, need: float) -> tuple[int, float, float] | None:
    """(qty, unit price, cost) of the cheapest way to get `need` pieces from an
    offer, rounding up to a bigger price break when that costs less. None when
    the offer's stock can't cover it."""
    mult = max(1, int(offer.get("multiple") or 1))
    moq = max(1, int(offer.get("moq") or 1))

    def rounded(q: float) -> int:
        return int(math.ceil(max(q, moq) / mult) * mult)

    base = rounded(need)
    options = {base} | {rounded(b[0]) for b in offer["price_breaks"] if b[0] > base}
    stock = offer.get("stock")
    best = None
    for q in sorted(options):
        if stock is not None and q > stock:
            continue
        unit = unit_price(offer["price_breaks"], q)
        cost = round(q * unit, 4)
        if best is None or cost < best[2] - 1e-9:
            best = (q, unit, cost)
    return best


def shipping(supplier: dict, subtotal: float) -> float:
    free = supplier.get("free_ship_over")
    if free is not None and subtotal >= free:
        return 0.0
    return float(supplier.get("shipping_flat") or 0)


@dataclass
class Option:
    line_id: int
    supplier_id: int
    candidate: dict
    offer: dict
    qty: int
    unit: float
    cost: float
    ship_days: int
    high_risk: bool
    swap: bool  # not the part picked for the design
    level: str = ""  # interchange vs the pick ('' = not judged, or judged against an older pick)
    unjudged: bool = False  # a swap nobody has judged yet


@dataclass
class Proposal:
    total: float = 0.0
    parts: float = 0.0
    shipping: float = 0.0
    tariff: float = 0.0
    carts: list[dict] = field(default_factory=list)
    unpriced: list[dict] = field(default_factory=list)
    too_slow: list[dict] = field(default_factory=list)
    runner_up: dict | None = None
    need_by: date | None = None
    lines_priced: int = 0
    lines_total: int = 0
    designs: list[dict] = field(default_factory=list)  # alternative designs it uses
    design_saving: float = 0.0  # what they save against the picks


def _cost(assign: dict[int, Option], suppliers: dict[int, dict]):
    subtotals: dict[int, float] = {}
    for o in assign.values():
        subtotals[o.supplier_id] = subtotals.get(o.supplier_id, 0) + o.cost
    ship = {s: shipping(suppliers[s], v) for s, v in subtotals.items()}
    tariff = {s: v * float(suppliers[s].get("tariff_pct") or 0) / 100 for s, v in subtotals.items()}
    total = sum(subtotals.values()) + sum(ship.values()) + sum(tariff.values())
    return total, subtotals, ship, tariff


def level(c: dict, pick: int | None) -> str:
    """A candidate's interchange level, '' when not judged against the current pick."""
    if pick is not None and c["id"] == pick:
        return "drop-in"
    return c["interchange"] if c["interchange"] and c["interchange_vs"] == pick else ""


def usable(c: dict, pick: int | None) -> bool:
    """May the proposal use this candidate without asking? The pick, drop-ins,
    and accepted ones nobody has judged yet (flagged), so proposals don't
    shrink when judging starts. Suggestions, and swaps that change the design
    (small, board, redesign), are shown apart."""
    lv = level(c, pick)
    return lv == "drop-in" or (lv == "" and not c["suggested"])


def propose(conn, need_by: date | None = None, today: date | None = None,
            include_others: bool = False, build: dict[int, int] | None = None) -> Proposal:
    """The cheapest order, trying every mix of alternative designs that are
    ready. With include_others, every live candidate counts: suggestions and
    swaps that change the design too. build: see store.demand."""
    base = _propose(conn, need_by, today, include_others, build=build)
    best, missing = base, {i["line_id"] for i in base.unpriced + base.too_slow}
    ready = designs_mod.ready(conn)[:MAX_DESIGNS]
    for r in range(1, len(ready) + 1):
        for some in itertools.combinations(ready, r):
            lines = [c["line_id"] for d in some for c in d["changes"]]
            if len(lines) != len(set(lines)):
                continue  # two designs that change the same line
            p = _propose(conn, need_by, today, include_others, build=build, designs=some)
            # A design whose new parts have no price only looks cheap.
            if ({i["line_id"] for i in p.unpriced + p.too_slow} <= missing
                    and p.total < best.total - 0.005):
                best = p
    if best is not base:
        best.design_saving = base.total - best.total
    return best


def others(prop: Proposal) -> list[dict]:
    """The rows of an include_others proposal that a normal one wouldn't use."""
    return [r for c in prop.carts for r in c["rows"]
            if not r["item"]["design"] and not usable(r["option"].candidate, r["item"]["picked_candidate_id"])]


def savings(conn) -> list[dict]:
    """What each alternative that needs design work would save on the current
    order, best first. saving is None when it would price a line that has no
    price today."""
    base = propose(conn)
    unpriced = {i["line_id"] for i in base.unpriced + base.too_slow}
    offered = {r[0] for r in conn.execute(
        f"SELECT DISTINCT candidate_id FROM offers WHERE match IN ({', '.join('?' * len(offers_mod.USABLE))})",
        offers_mod.USABLE)}
    out = []
    for item in store.demand(conn, base.designs)["items"]:
        if item["to_buy"] <= 0 or item["pinned"] or item["design"]:
            continue
        for c in store.list_candidates(conn, item["line_id"]):
            lv = level(c, item["picked_candidate_id"])
            if c["rejected"] or c["id"] not in offered or lv not in DESIGN_LEVELS:
                continue
            p = _propose(conn, designs=base.designs, extra={c["id"]})
            if not any(r["option"].candidate["id"] == c["id"] for cart in p.carts for r in cart["rows"]):
                continue
            fills = item["line_id"] in unpriced
            out.append({"item": item, "candidate": c, "effort": lv,
                        "saving": None if fills else round(base.total - p.total, 2)})
    return sorted(out, key=lambda x: -(x["saving"] or 0))


def _propose(conn, need_by: date | None = None, today: date | None = None,
             include_others: bool = False, build: dict[int, int] | None = None,
             designs=(), extra: frozenset | set = frozenset()) -> Proposal:
    today = today or date.today()
    suppliers = {s["id"]: s for s in offers_mod.list_suppliers(conn) if s["enabled"]}
    items = [i for i in store.demand(conn, designs, build)["items"] if i["to_buy"] > 0]
    prop = Proposal(need_by=need_by, lines_total=len(items), designs=list(designs))

    cands: dict[int, list[dict]] = {}
    for c in conn.execute(
        "SELECT * FROM candidates WHERE NOT rejected ORDER BY line_id, suggested, rank, id"
    ):
        cands.setdefault(c["line_id"], []).append(dict(c))
    all_offers = offers_mod.offers_by_candidate(conn)

    options: dict[int, list[Option]] = {}
    for item in items:
        line_cands = cands.get(item["line_id"], [])
        pick = item["picked_candidate_id"]
        listed = [c for c in line_cands if not c["suggested"]]
        top_id = pick if pick is not None else (listed[0]["id"] if listed else None)
        if item["only_candidate_id"] is not None:
            line_cands = [c for c in line_cands if c["id"] == item["only_candidate_id"]]
        elif item["pinned"]:
            line_cands = [c for c in listed if c["id"] == top_id]
        elif not include_others:
            line_cands = [c for c in line_cands if usable(c, pick) or c["id"] in extra]
        opts, slow = [], False
        for c in line_cands:
            for off in all_offers.get(c["id"], []):
                if off["match"] not in offers_mod.USABLE or off["supplier_id"] not in suppliers:
                    continue
                sup = suppliers[off["supplier_id"]]
                days = off["ship_days"] if off["ship_days"] is not None else sup["ship_days"]
                if need_by and today + timedelta(days=days) > need_by:
                    slow = True
                    continue
                b = buy(off, item["to_buy"])
                if not b:
                    continue
                lv = level(c, pick)
                opts.append(Option(item["line_id"], sup["id"], c, off, b[0], b[1], b[2], days,
                                   offers_mod.high_risk(sup, item["category"]), c["id"] != top_id,
                                   lv, c["id"] != top_id and lv == "" and not item["design"]))
        if opts:
            options[item["line_id"]] = opts
        elif slow:
            prop.too_slow.append(item)
        else:
            prop.unpriced.append(item)

    if not options:
        return prop

    used = sorted({o.supplier_id for opts in options.values() for o in opts})
    if len(used) > MAX_SUPPLIERS:
        # Keep the suppliers that are cheapest most often.
        wins: dict[int, int] = {}
        for opts in options.values():
            s = min(opts, key=lambda o: o.cost).supplier_id
            wins[s] = wins.get(s, 0) + 1
        used = sorted(sorted(used, key=lambda s: -wins.get(s, 0))[:MAX_SUPPLIERS])

    results = {}
    for r in range(1, len(used) + 1):
        for subset in itertools.combinations(used, r):
            allowed = set(subset)
            assign = {}
            for lid, opts in options.items():
                within = [o for o in opts if o.supplier_id in allowed]
                if not within:
                    break
                assign[lid] = min(within, key=lambda o: (o.cost, o.candidate["rank"]))
            else:
                key = tuple(sorted((lid, id(o)) for lid, o in assign.items()))
                if key not in results:
                    results[key] = (_cost(assign, suppliers), assign)
    if not results:
        return prop
    ranked = sorted(results.values(), key=lambda r: r[0][0])
    (total, subtotals, ship, tariff), assign = ranked[0]

    by_line = {i["line_id"]: i for i in items}
    for sid in sorted(subtotals, key=lambda s: -subtotals[s]):
        sup = suppliers[sid]
        rows = [
            {"item": by_line[lid], "option": o,
             "alternatives": len(options[lid]) - 1}
            for lid, o in assign.items() if o.supplier_id == sid
        ]
        rows.sort(key=lambda r: (r["item"]["project"], r["item"]["function"]))
        hint = None
        free = sup.get("free_ship_over")
        if free is not None and subtotals[sid] < free and free - subtotals[sid] < ship[sid]:
            hint = (f"Adding ${free - subtotals[sid]:.2f} of spares would make shipping free "
                    f"and save ${ship[sid] - (free - subtotals[sid]):.2f}.")
        prop.carts.append({
            "supplier": sup, "rows": rows, "subtotal": subtotals[sid],
            "shipping": ship[sid], "tariff": tariff[sid], "hint": hint,
            "high_risk": sum(1 for r in rows if r["option"].high_risk),
        })
    prop.total, prop.parts = total, sum(subtotals.values())
    prop.shipping, prop.tariff = sum(ship.values()), sum(tariff.values())
    prop.lines_priced = len(assign)
    if len(ranked) > 1:
        (t2, sub2, _, _), _ = ranked[1]
        prop.runner_up = {
            "total": t2,
            "gap": t2 - total,
            "suppliers": [suppliers[s]["name"] for s in sorted(sub2, key=lambda s: -sub2[s])],
        }
    return prop
