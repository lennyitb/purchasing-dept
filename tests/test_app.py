import base64

from fastapi.testclient import TestClient

from purchasing.app import Settings, create_app


def test_api_roundtrip(client):
    r = client.post("/api/projects", json={"name": "Tentacle"})
    assert r.status_code == 201
    pid = r.json()["id"]
    v = client.post(f"/api/projects/{pid}/variants", json={"name": "Small", "building": True}).json()
    line = client.post(f"/api/projects/{pid}/lines", json={"function": "MCU", "qty": 1}).json()
    # New lines default to every variant.
    detail = client.get(f"/api/projects/{pid}").json()
    assert detail["lines"][0]["variant_ids"] == [v["id"]]
    r = client.patch(f"/api/lines/{line['id']}", json={"status": "have"})
    assert r.json()["status"] == "have"
    assert client.patch(f"/api/lines/{line['id']}", json={"status": "nope"}).status_code == 422
    assert client.delete(f"/api/variants/{v['id']}/lines/{line['id']}").status_code == 204
    assert client.get(f"/api/projects/{pid}").json()["lines"][0]["variant_ids"] == []
    assert client.put(f"/api/variants/{v['id']}/lines/{line['id']}").status_code == 204
    assert client.get("/api/projects/999").status_code == 404
    assert client.post("/api/projects", json={"name": "Tentacle"}).status_code == 400


def test_pages_render_after_import(client, alarm_clock):
    r = client.post("/api/import", json=alarm_clock)
    assert r.status_code == 201
    pid = r.json()["id"]
    for path in ["/", "/projects", f"/projects/{pid}", "/inventory", "/demand"]:
        page = client.get(path)
        assert page.status_code == 200, path
    assert "Alarm-set encoder" in client.get("/").text
    assert "Alarm clock" in client.get("/projects").text
    assert "V-15-1C25" in client.get("/demand").text


def test_forms(client):
    r = client.post("/projects", data={"name": "Clock"}, follow_redirects=False)
    assert r.status_code == 303
    pid = int(r.headers["location"].rsplit("/", 1)[1])
    client.post(f"/projects/{pid}/variants", data={"name": "A"})
    r = client.post("/lines", data={"project_id": pid, "function": "knob", "qty": "2"}, follow_redirects=False)
    assert r.headers["location"].startswith("/?project=Clock")
    client.post(f"/projects/{pid}/variants", data={"name": "B", "copy_from": "1"})
    detail = client.get(f"/api/projects/{pid}").json()
    assert [len(v["lines"]) for v in detail["variants"]] == [1, 1]
    client.post("/inventory", data={"description": "1N5819", "mpn": "1N5819", "qty": "20"})
    assert client.get("/api/inventory").json()[0]["qty"] == 20


def test_password(tmp_path):
    c = TestClient(create_app(Settings(db_path=str(tmp_path / "a.db"), password="pw")))
    r = c.get("/projects/1?x=1", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login?next=")
    assert c.get("/api/projects").status_code == 401
    assert c.get("/healthz").status_code == 200
    assert c.get("/login").status_code == 200
    # Basic auth still works for scripts.
    good = "Basic " + base64.b64encode(b"lenny:pw").decode()
    assert c.get("/api/projects", headers={"Authorization": good}).status_code == 200
    bad = "Basic " + base64.b64encode(b"lenny:no").decode()
    assert c.get("/api/projects", headers={"Authorization": bad}).status_code == 401
    # Form sign-in sets a session cookie; open redirects are refused.
    assert c.post("/login", data={"username": "lenny", "password": "no"}).status_code == 401
    r = c.post("/login", data={"username": "lenny", "password": "pw", "next": "//evil.com"},
               follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert c.get("/").status_code == 200
    c.post("/logout")
    assert c.get("/", follow_redirects=False).status_code == 303


def test_first_run_setup(tmp_path, monkeypatch):
    app = create_app(Settings(db_path=str(tmp_path / "s.db"), password=""))
    c = TestClient(app)
    token = app.state.setup_token
    assert token
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/setup"
    assert c.get("/setup").status_code == 200
    form = {"token": "nope", "username": "lenny", "password": "longenough1", "confirm": "longenough1"}
    assert c.post("/setup", data=form).status_code == 400
    assert c.post("/setup", data={**form, "token": token, "password": "short", "confirm": "short"}).status_code == 400
    ok = c.post("/setup", data={**form, "token": token}, follow_redirects=False)
    assert ok.status_code == 303
    # Setup signs you in.
    assert c.get("/").status_code == 200
    again = c.post("/setup", data={**form, "token": token, "password": "otherpass12", "confirm": "otherpass12"})
    assert "already set" in again.text
    fresh = TestClient(app)
    assert fresh.get("/", follow_redirects=False).status_code == 303
    assert fresh.post("/login", data={"username": "x", "password": "longenough1"}).status_code == 200
    # A restart doesn't hand out a new token...
    app2 = create_app(Settings(db_path=str(tmp_path / "s.db"), password=""))
    assert app2.state.setup_token is None
    # ...unless the password is reset, which also ends old sessions.
    monkeypatch.setenv("PD_RESET_PASSWORD", "1")
    app3 = create_app(Settings(db_path=str(tmp_path / "s.db"), password=""))
    assert app3.state.setup_token
    c3 = TestClient(app3, cookies=c.cookies)
    assert c3.get("/", follow_redirects=False).headers["location"] == "/setup"


def test_candidate_api_and_page(client, alarm_clock):
    pid = client.post("/api/import", json=alarm_clock).json()["id"]
    line = client.get(f"/api/projects/{pid}").json()["lines"][1]
    r = client.post(f"/api/lines/{line['id']}/candidates", json={"mpn": "V-15-1A5", "manufacturer": "Omron"})
    assert r.status_code == 201
    cid = r.json()["id"]
    assert client.post(f"/api/lines/{line['id']}/candidates", json={"mpn": "V-15-1A5"}).status_code == 400
    assert client.post(f"/api/candidates/{cid}/move", json={"delta": -1}).status_code == 200
    assert client.get(f"/api/lines/{line['id']}/candidates").json()[0]["mpn"] == "V-15-1A5"
    assert client.patch(f"/api/candidates/{cid}", json={"rejected": True}).json()["rejected"] == 1
    page = client.get("/").text
    assert "V-15-1A5" in page and "Parts that fit" in page
    assert "Show Alarm clock" in client.get(f"/projects/{pid}").text
    r = client.post(f"/lines/{line['id']}/candidates", data={"description": "generic V3 switch"},
                    follow_redirects=False)
    assert r.status_code == 303
    assert client.delete(f"/api/candidates/{cid}").status_code == 204


def test_pricing_pages_and_api(client, alarm_clock):
    pid = client.post("/api/import", json=alarm_clock).json()["id"]
    sups = {s["name"]: s for s in client.get("/api/suppliers").json()}
    assert {"LCSC", "AliExpress", "Digi-Key"} <= set(sups)
    line = [l for l in client.get(f"/api/projects/{pid}").json()["lines"] if l["function"] == "Alarm-set encoder"][0]
    cand = line["candidates"][0]["id"]
    r = client.post(f"/api/candidates/{cand}/offers",
                    json={"supplier_id": sups["Digi-Key"]["id"], "price_breaks": [[1, 3.12]]})
    assert r.status_code == 201
    # Form entry: $12 for a 3-pack at AliExpress.
    r = client.post(f"/candidates/{cand}/offers", data={"supplier_id": sups["AliExpress"]["id"],
                    "price": "12", "pack": "3", "url": "https://www.aliexpress.us/item/1.html"},
                    follow_redirects=False)
    assert r.status_code == 303
    p = client.get("/api/proposal").json()
    assert p["lines_priced"] == 1 and p["carts"][0]["supplier"] == "Digi-Key"
    assert client.patch(f"/api/suppliers/{sups['Digi-Key']['id']}", json={"free_ship_over": None}).status_code == 200
    for path in ["/proposal", "/proposal?need_by=2027-02-01", "/suppliers", "/"]:
        assert client.get(path).status_code == 200, path
    assert client.get("/api/proposal?need_by=soon").status_code == 400
    assert "3.12" in client.get("/proposal").text
    r = client.post("/api/prices/refresh").json()
    assert r["queued"] > 0 and r["worker_running"] is False
    assert client.get("/api/prices/status").json()["counts"]["queued"] == r["queued"]
