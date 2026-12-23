import json
from datetime import date
from pathlib import Path

import pytest

from purchasing import offers, pricing, store, worker
from purchasing.recipes import aliexpress, lcsc

FIX = Path(__file__).parent / "fixtures"


def test_buy_rounds_to_moq_multiple_and_cheaper_breaks():
    off = {"price_breaks": [[20, 0.04], [200, 0.03], [600, 0.0266]], "moq": 20, "multiple": 20}
    assert pricing.buy(off, 5) == (20, 0.04, 0.8)
    # 190 at 0.04 = 7.60 costs more than 200 at 0.03 = 6.00.
    assert pricing.buy(off, 190) == (200, 0.03, 6.0)
    off["stock"] = 100
    assert pricing.buy(off, 150) is None


def test_shipping_threshold():
    s = {"shipping_flat": 7.0, "free_ship_over": 50}
    assert pricing.shipping(s, 49.99) == 7.0
    assert pricing.shipping(s, 50) == 0.0
    assert pricing.shipping({"shipping_flat": 3, "free_ship_over": None}, 1000) == 3


def _setup(conn):
    pid = store.create_project(conn, "Clock")
    v = store.create_variant(conn, pid, "v", building=True)
    a = store.create_line(conn, pid, {"function": "diode", "qty": 2, "mpn": "1N5817", "category": "Passives"}, [v])
    b = store.create_line(conn, pid, {"function": "mcu", "qty": 1, "mpn": "RP2350", "category": "Electronics"}, [v])
    alt = store.create_candidate(conn, a, {"mpn": "1N5819"})
    ids = {s["name"]: s["id"] for s in offers.list_suppliers(conn)}
    cand = {c["mpn"]: c["id"] for c in conn.execute("SELECT id, mpn FROM candidates")}
    return pid, a, b, alt, ids, cand


def test_proposal_consolidates_only_when_cheaper(conn):
    _, a, b, alt, ids, cand = _setup(conn)
    offers.update_supplier(conn, ids["LCSC"], {"shipping_flat": 20, "free_ship_over": None})
    offers.update_supplier(conn, ids["Digi-Key"], {"shipping_flat": 7, "free_ship_over": 50})
    offers.update_supplier(conn, ids["AliExpress"], {"shipping_flat": 0})
    # Diode: cheap at LCSC, the alternative is cheaper still at AliExpress.
    offers.create_offer(conn, cand["1N5817"], ids["Digi-Key"], {"price_breaks": [[1, 0.50]]})
    offers.create_offer(conn, cand["1N5819"], ids["AliExpress"], {"price_breaks": [[100, 0.01]], "multiple": 100})
    # MCU: Digi-Key or AliExpress (high risk for Electronics by default).
    offers.create_offer(conn, cand["RP2350"], ids["Digi-Key"], {"price_breaks": [[1, 1.20]]})
    offers.create_offer(conn, cand["RP2350"], ids["AliExpress"], {"price_breaks": [[1, 0.80]]})
    p = pricing.propose(conn)
    assert p.lines_priced == 2 and not p.unpriced
    # AliExpress alone: 100 x 0.01 + 0.80 = 1.80, shipping 0.
    assert [c["supplier"]["name"] for c in p.carts] == ["AliExpress"]
    assert round(p.total, 2) == 1.80
    rows = {r["item"]["function"]: r["option"] for r in p.carts[0]["rows"]}
    assert rows["diode"].swap and rows["diode"].qty == 100
    assert rows["mcu"].high_risk and not rows["diode"].high_risk
    assert p.runner_up and p.runner_up["gap"] > 0
    # Never block a high-risk offer, but a need-by date can rule out slow ones.
    p = pricing.propose(conn, need_by=date(2027, 1, 1), today=date(2026, 12, 23))
    names = {c["supplier"]["name"] for c in p.carts}
    assert names == {"Digi-Key"}
    p = pricing.propose(conn, need_by=date(2026, 12, 24), today=date(2026, 12, 23))
    assert p.carts == [] and len(p.too_slow) == 2


def test_pinned_and_review_offers(conn):
    _, a, b, alt, ids, cand = _setup(conn)
    store.update_line(conn, a, {"pinned": True})
    offers.create_offer(conn, cand["1N5819"], ids["LCSC"], {"price_breaks": [[1, 0.01]]})
    rid = offers.create_offer(conn, cand["RP2350"], ids["LCSC"], {"price_breaks": [[1, 1]], "match": "review"})
    p = pricing.propose(conn)
    # Pinned line can't use its alternative; review offers wait for a person.
    assert {i["function"] for i in p.unpriced} == {"diode", "mcu"}
    offers.update_offer(conn, rid, {"match": "accepted"})
    assert pricing.propose(conn).lines_priced == 1


def test_lcsc_parse():
    raw = json.loads((FIX / "lcsc_1N5819.json").read_text())
    got = lcsc.parse(raw, {"mpn": "1N5819"}, {"spec": "Schottky diode, 1 A, THT"})
    assert [o["sku"] for o in got if o["match"] == "exact"] == ["C2474", "C402218"]
    smd = [o for o in got if o["sku"] == "C48997863"][0]
    assert smd["match"] == "review" and "through-hole" in smd["match_note"]
    assert got[0]["moq"] == 20 and got[0]["price_breaks"][0] == [20, 0.0379]
    assert lcsc.parse(raw, {"mpn": "SS14"}, {}) == []
    # Footprint-free lines don't care about package.
    free = lcsc.parse(raw, {"mpn": "1N5819"}, {"spec": "THT", "footprint_free": 1})
    assert all(o["match"] == "exact" for o in free)


def test_aliexpress_parse():
    cards = json.loads((FIX / "aliexpress_1N5819.json").read_text())
    got = aliexpress.parse(cards, {"mpn": "1N5819"}, {}, date(2026, 12, 23))
    # Only real item listings that mention the part; the car part is dropped.
    assert all("1N5819" in o["title"].upper().replace("IN5819", "1N5819") for o in got)
    first = got[0]
    assert first["moq"] == 100 and first["multiple"] == 100
    assert abs(first["price_breaks"][0][1] - 0.013) < 1e-9
    assert first["match"] == "likely"
    kit = [o for o in got if "Kit" in o["title"]][0]
    assert kit["match"] == "review" and kit["ship_days"] == 16
    enc = aliexpress.parse(cards, {"mpn": "PEC11R-4220F-S0024"}, {}, date(2026, 12, 23))
    assert len(enc) == 1 and enc[0]["match"] == "exact" and enc[0]["moq"] == 3


def test_worker_job_and_queue(conn):
    _, a, b, alt, ids, cand = _setup(conn)
    n = offers.enqueue(conn, worker.wanted_candidates(conn))
    assert n == 3 * 2  # 3 candidates x LCSC, AliExpress
    assert offers.enqueue(conn, worker.wanted_candidates(conn)) == 0  # already queued
    raw = json.loads((FIX / "lcsc_1N5819.json").read_text())
    cards = json.loads((FIX / "aliexpress_1N5819.json").read_text())
    calls = []

    def fetch(recipe, query):
        calls.append((recipe, query))
        return raw if recipe == "lcsc" else cards

    while (job := offers.claim_job(conn)):
        offers.finish_job(conn, job["id"], found=worker.run_job(conn, job, fetch, date(2026, 12, 23)))
    assert ("lcsc", "1N5819") in calls
    by = offers.offers_by_candidate(conn)
    assert {o["supplier"] for o in by[cand["1N5819"]]} == {"LCSC", "AliExpress"}
    # A person's verdict survives the next lookup of the same listing.
    first = by[cand["1N5819"]][0]
    offers.update_offer(conn, first["id"], {"match": "rejected"})
    job_id = conn.execute("INSERT INTO price_jobs (candidate_id, supplier_id) VALUES (?, ?)",
                          (cand["1N5819"], first["supplier_id"])).lastrowid
    worker.run_job(conn, offers.claim_job(conn), fetch, date(2026, 12, 23))
    again = [o for o in offers.offers_by_candidate(conn)[cand["1N5819"]] if o["sku"] == first["sku"]]
    assert again[0]["match"] == "rejected"
    assert offers.job_summary(conn)["counts"]["done"] == 6


def test_lcsc_parse_tolerates_missing_description():
    from purchasing.recipes import lcsc
    raw = {"result": {"productSearchResultVO": {"productList": [{
        "productCode": "C1", "productModel": "UVR1C471MPD", "productDescEn": None,
        "productPriceList": [{"ladder": 1, "usdPrice": 0.1}],
    }]}}}
    offers = lcsc.parse(raw, {"mpn": "UVR1C471MPD"}, {"spec": "470 uF THT"})
    assert offers and offers[0]["match"] == "exact"
