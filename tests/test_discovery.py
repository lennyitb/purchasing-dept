from purchasing import discovery, offers, pricing, store, worker
from purchasing.recipes import aliexpress, lcsc


def test_spec_query_drops_hedges():
    q = discovery.spec_query({"spec": "Aluminum electrolytic, 470 uF ±20%, 16 V or more, THT"})
    assert q == "Aluminum electrolytic 470 uF 16 V THT"
    assert discovery.spec_query({"spec": "M3 x 16 pan head, any drive, steel or stainless"}) == \
        "M3 x 16 pan head steel stainless"
    assert discovery.spec_query({"spec": "whatever", "search": "my words"}) == "my words"


def test_fits_checks_values():
    cap = {"spec": "Aluminum electrolytic, 470 uF ±20%, 16 V or more, THT"}
    assert discovery.fits(cap, "470uF 25V ±20% Radial")[0]
    assert not discovery.fits(cap, "470uF 10V Radial")[0]
    assert not discovery.fits(cap, "220uF 25V Aluminum Electrolytic Through Hole")[0]
    assert not discovery.fits(cap, "470uF 25V SMD,D8xL10mm")[0]
    ok, notes = discovery.fits(cap, "Electrolytic capacitor 470uF")
    assert ok and notes == ["Doesn't state its voltage."]
    res = {"spec": "Resistor, 220 to 330 ohm, 1/4 W, THT"}
    assert discovery.fits(res, "270Ω ±1% 250mW")[0]
    assert not discovery.fits(res, "10kΩ ±1% 250mW")[0]
    screw = {"spec": "M3 x 16 pan head, any drive, steel or stainless"}
    assert discovery.fits(screw, "M2 M2.5 M3 M4 pan head screws 4/6/8/10/12/16/20mm")[0]
    assert not discovery.fits(screw, "M3 pan head screws 4/6/8/10mm")[0]
    assert not discovery.fits(screw, "M4x16 pan head")[0]
    diode = {"spec": "Schottky diode, 1 A, 20 V or more, THT"}
    assert discovery.fits(diode, "40V 3A DO-201AD Schottky")[0]


def _line(conn):
    pid = store.create_project(conn, "Clock")
    v = store.create_variant(conn, pid, "v", building=True)
    lid = store.create_line(conn, pid, {"function": "C2", "qty": 2, "category": "Passives",
                                        "spec": "Aluminum electrolytic, 470 uF, 16 V or more, THT"}, [v])
    return lid, {s["name"]: s for s in offers.list_suppliers(conn)}


def _lcsc_raw(*parts):
    return {"result": {"productSearchResultVO": {"productList": [
        {"productCode": code, "productModel": model, "brandNameEn": "Brand", "productDescEn": desc,
         "productPriceList": [{"ladder": 10, "usdPrice": price}], "minBuyNumber": 10, "stockNumber": 1000}
        for code, model, desc, price in parts]}}}


def test_search_suggests_fitting_parts_and_proposal_counts_them_only_if_asked(conn):
    lid, sup = _line(conn)
    raw = _lcsc_raw(("C1", "A470", "470uF 25V Aluminum Electrolytic Through Hole", 0.05),
                    ("C2", "B470", "470uF 35V Aluminum Electrolytic Through Hole", 0.03),
                    ("C3", "C220", "220uF 25V Aluminum Electrolytic Through Hole", 0.01),       # wrong value
                    ("C4", "D470", "470uF 25V Aluminum Electrolytic SMD", 0.01))          # surface mount
    job = {"line_id": lid, "supplier_id": sup["LCSC"]["id"]}
    added, query = discovery.run_job(conn, job, lambda recipe, q: raw)
    assert added == 2 and "470 uF" in query
    cands = store.list_candidates(conn, lid)
    assert [c["mpn"] for c in cands] == ["B470", "A470"]  # cheapest first
    assert all(c["suggested"] and c["source"] == "lcsc" for c in cands)

    # Not used until accepted; the "with suggestions" proposal shows the gain.
    assert pricing.propose(conn).lines_priced == 0
    alt = pricing.propose(conn, include_others=True)
    assert alt.lines_priced == 1
    assert alt.carts[0]["rows"][0]["option"].candidate["mpn"] == "B470"

    # Reject one, accept the other; a new search doesn't bring the rejected one back.
    b470, a470 = cands
    store.update_candidate(conn, b470["id"], {"rejected": True})
    store.update_candidate(conn, a470["id"], {"suggested": False})
    assert pricing.propose(conn).lines_priced == 1
    added, _ = discovery.run_job(conn, job, lambda recipe, q: raw)
    assert added == 0
    assert len(store.list_candidates(conn, lid)) == 2


def test_stale_suggestions_are_replaced(conn):
    lid, sup = _line(conn)
    job = {"line_id": lid, "supplier_id": sup["LCSC"]["id"]}
    discovery.run_job(conn, job, lambda r, q: _lcsc_raw(("C1", "A470", "470uF 25V Aluminum Electrolytic", 0.05)))
    discovery.run_job(conn, job, lambda r, q: _lcsc_raw(("C2", "B470", "470uF 25V Aluminum Electrolytic", 0.04)))
    assert [c["mpn"] for c in store.list_candidates(conn, lid)] == ["B470"]


def test_aliexpress_discover_and_worker_skips_listings_without_mpn(conn):
    lid, sup = _line(conn)
    raw = [{"href": "https://www.aliexpress.us/item/123.html",
            "text": "50PCS 470uF 25V aluminum electrolytic capacitor 8x12mm\n$1.50\nDelivery: Jan 5"}]
    found = aliexpress.discover(raw, {})
    assert found[0]["match"] == "likely" and found[0]["moq"] == 50 and found[0]["mpn"] == ""
    job = {"line_id": lid, "supplier_id": sup["AliExpress"]["id"]}
    assert discovery.run_job(conn, job, lambda r, q: raw)[0] == 1
    c = store.list_candidates(conn, lid)[0]
    store.update_candidate(conn, c["id"], {"suggested": False})
    # Accepted, but it has no part number to look up: the weekly search refreshes it.
    assert c["id"] not in worker.wanted_candidates(conn)
    assert pricing.propose(conn).lines_priced == 1


def test_search_queue(conn):
    lid, sup = _line(conn)
    assert discovery.enqueue(conn, discovery.wanted_lines(conn)) == 2  # LCSC and AliExpress
    assert discovery.enqueue(conn, [lid]) == 0
    job = discovery.claim_job(conn)
    discovery.finish_job(conn, job["id"], found=1, query="q")
    assert discovery.summary(conn)["counts"]["done"] == 1


def test_parts_and_proposal_pages_show_suggestions(client):
    pid = client.post("/api/projects", json={"name": "Clock"}).json()["id"]
    vid = client.post(f"/api/projects/{pid}/variants", json={"name": "v"}).json()["id"]
    client.patch(f"/api/variants/{vid}", json={"building": True})
    lid = client.post(f"/api/projects/{pid}/lines",
                      json={"function": "C2", "spec": "470 uF, 16 V or more"}).json()["id"]
    client.patch(f"/api/lines/{lid}", json={"search": "470uF 16V"})
    conn = client.app.state.conn
    sup = {s["name"]: s for s in offers.list_suppliers(conn)}
    discovery.store_suggestions(conn, store.get_line(conn, lid), sup["LCSC"],
                                lcsc.discover(_lcsc_raw(("C1", "A470", "470uF 25V Aluminum Electrolytic", 0.05)), {}), 1)
    page = client.get("/").text
    assert "1 suggested" in page and "470uF 16V" in page
    page = client.get("/proposal").text
    assert "Other options" in page and "A470" in page
    data = client.get("/api/proposal").json()
    cid = data["other_options"]["suggestions"][0]["candidate_id"]
    assert client.patch(f"/api/candidates/{cid}", json={"suggested": False}).status_code < 300
    assert client.get("/api/proposal").json()["lines_priced"] == 1
    assert client.post(f"/api/lines/{lid}/search").json()["query"] == "470uF 16V"


def test_pick_and_interchange_rules(conn):
    pid = store.create_project(conn, "Clock")
    v = store.create_variant(conn, pid, "v", building=True)
    lid = store.create_line(conn, pid, {"function": "rect", "qty": 4, "mpn": "1N4004"}, [v])
    line = store.get_line(conn, lid)
    pick = line["picked_candidate_id"]
    assert pick and store.get_candidate(conn, pick)["mpn"] == "1N4004"
    unjudged = store.create_candidate(conn, lid, {"mpn": "1N4007"})
    board = store.create_candidate(conn, lid, {"mpn": "MB4S"})
    store.update_candidate(conn, board, {"interchange": "board", "interchange_note": "one bridge for four diodes"})
    assert store.get_candidate(conn, board)["interchange_vs"] == pick
    ids = {s["name"]: s["id"] for s in offers.list_suppliers(conn)}
    offers.create_offer(conn, pick, ids["Digi-Key"], {"price_breaks": [[1, 0.30]]})
    offers.create_offer(conn, unjudged, ids["Digi-Key"], {"price_breaks": [[1, 0.20]]})
    offers.create_offer(conn, board, ids["Digi-Key"], {"price_breaks": [[1, 0.10]]})
    # Unjudged accepted swaps count, flagged; board changes are shown apart.
    o = pricing.propose(conn).carts[0]["rows"][0]["option"]
    assert o.candidate["mpn"] == "1N4007" and o.swap and o.unjudged
    o = pricing.propose(conn, include_others=True).carts[0]["rows"][0]["option"]
    assert o.candidate["mpn"] == "MB4S" and o.level == "board"
    # Judged drop-in: no longer flagged. Pinned: only the pick.
    store.update_candidate(conn, unjudged, {"interchange": "drop-in"})
    assert not pricing.propose(conn).carts[0]["rows"][0]["option"].unjudged
    store.update_line(conn, lid, {"pinned": True})
    assert pricing.propose(conn).carts[0]["rows"][0]["option"].candidate["mpn"] == "1N4004"
    store.update_line(conn, lid, {"pinned": False})
    # A new pick makes earlier judgments out of date: the drop-in is unjudged again.
    store.update_line(conn, lid, {"picked_candidate_id": board, "picked_by": "test"})
    assert pricing.level(store.get_candidate(conn, unjudged), board) == ""
    import pytest
    with pytest.raises(store.NotFound):
        store.update_line(conn, lid, {"picked_candidate_id": 99999})
    store.delete_candidate(conn, board)
    assert store.get_line(conn, lid)["picked_candidate_id"] is None


def test_relevance_drops_fuzzy_hits():
    assert discovery.relevant("M3 x 16 pan head steel stainless", "M3x16 Pan Head Phillips Screw")
    assert not discovery.relevant("M3 x 16 pan head steel stainless", "100uF 16V Tantalum Capacitors")
    assert discovery.relevant("Octal buffer TTL-level inputs at 5 V DIP-20", "Buffer Driver 8 Bit Octal DIP-20")


def test_paused_suppliers_are_skipped(conn):
    lid, sup = _line(conn)
    discovery.enqueue(conn, [lid])
    job = discovery.claim_job(conn, [sup["AliExpress"]["id"]])
    assert job["supplier_id"] == sup["LCSC"]["id"]
    assert discovery.claim_job(conn, [sup["AliExpress"]["id"]]) is None


def test_tvs_clamp_voltage_and_smd_packages():
    tvs = {"spec": "TVS diode, 82 V standoff class, about 600 W, THT"}
    assert not discovery.fits(tvs, "13.2VC Clamp 34A@8/20us Ipp TVS DIODE DFN1006-2")[0]
    assert not discovery.fits(tvs, "82V TVS DIODE SOD-123W")[0]
    assert discovery.fits(tvs, "P6KE100A 82V standoff TVS DO-15 Through Hole")[0]


def test_short_query_fallback(conn):
    lid, sup = _line(conn)
    asked = []

    def fetch(recipe, q):
        asked.append(q)
        if len(asked) == 1:
            return _lcsc_raw(("X1", "JUNK", "Solid State Relay", 0.5))
        return _lcsc_raw(("C1", "A470", "470uF 25V Aluminum Electrolytic", 0.05))

    added, _ = discovery.run_job(conn, {"line_id": lid, "supplier_id": sup["LCSC"]["id"]}, fetch)
    assert asked == ["Aluminum electrolytic 470 uF 16 V THT", "Aluminum electrolytic 470"] and added == 1
