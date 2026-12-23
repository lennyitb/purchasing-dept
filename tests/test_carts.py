import csv
import io
from urllib.parse import parse_qs, urlparse

from purchasing import carts, offers, pricing, store


def _setup(conn, n=1):
    pid = store.create_project(conn, "Clock")
    v = store.create_variant(conn, pid, "v", building=True)
    ids = {s["name"]: s["id"] for s in offers.list_suppliers(conn)}
    for k in range(n):
        lid = store.create_line(conn, pid, {"function": f"diode {k}", "qty": 2, "mpn": f"1N58{k:02d}"}, [v])
        cid = store.list_candidates(conn, lid)[0]["id"]
        offers.create_offer(conn, cid, ids["Digi-Key"], {"price_breaks": [[1, 0.5]], "sku": f"1N58{k:02d}-ND" if k % 2 == 0 else ""})
        offers.create_offer(conn, cid, ids["LCSC"], {"price_breaks": [[1, 0.9]], "sku": f"C{k}"})
    return ids


def test_digikey_fastadd_links_split_and_use_dk_numbers(conn):
    _setup(conn, 60)
    cart = pricing.propose(conn).carts[0]
    assert cart["supplier"]["name"] == "Digi-Key"
    links = carts.fastadd_links(cart)
    assert len(links) > 1 and all(len(u) <= carts.URL_LIMIT for u in links)
    parts = []
    for u in links:
        q = parse_qs(urlparse(u).query)
        assert q["part1"] and q["qty1"] == ["2"] and q["utm_source"] == ["purchasing-dept"]
        parts += [v[0] for k, v in sorted(q.items()) if k.startswith("part")]
    assert len(parts) == 60 and "1N5800-ND" in parts and "1N5801" in parts


def test_lcsc_and_generic_csv(conn):
    ids = _setup(conn, 2)
    offers.update_supplier(conn, ids["Digi-Key"], {"enabled": False})
    cart = pricing.propose(conn).carts[0]
    name, text = carts.csv_for(cart)
    rows = list(csv.reader(io.StringIO(text)))
    assert name == "lcsc-bom.csv" and rows[0][:2] == ["Quantity", "LCSC Part Number"]
    assert rows[1][:3] == ["2", "C0", "1N5800"] and rows[1][4] == "Clock: diode 0"
    name, text = carts.csv_for(cart, generic=True)
    assert name == "lcsc-cart.csv" and "Unit price (USD)" in text


def test_cart_pages(client):
    pid = client.post("/api/projects", json={"name": "Clock"}).json()["id"]
    vid = client.post(f"/api/projects/{pid}/variants", json={"name": "v"}).json()["id"]
    client.patch(f"/api/variants/{vid}", json={"building": True})
    lid = client.post(f"/api/projects/{pid}/lines", json={"function": "d", "mpn": "1N5819", "qty": 3}).json()["id"]
    cid = client.get(f"/api/lines/{lid}/candidates").json()[0]["id"]
    sup = {s["name"]: s["id"] for s in client.get("/api/suppliers").json()}
    r = client.post(f"/candidates/{cid}/offers", data={"supplier_id": sup["Digi-Key"], "price": "0.4",
                                                         "sku": "1N5819FSCT-ND"}, follow_redirects=False)
    assert r.status_code == 303
    page = client.get("/proposal").text
    assert "fastadd.aspx?part1=1N5819FSCT-ND&amp;qty1=3" in page
    r = client.get(f"/proposal/carts/{sup['Digi-Key']}.csv")
    assert r.status_code == 200 and "1N5819FSCT-ND" in r.text
    assert client.get(f"/proposal/carts/{sup['LCSC']}.csv").status_code == 404
    assert "Digi-Key" in client.get("/proposal/carts.csv").text
    j = client.get(f"/api/proposal/carts/{sup['Digi-Key']}").json()
    assert j["kind"] == "digikey" and j["fastadd_links"]
