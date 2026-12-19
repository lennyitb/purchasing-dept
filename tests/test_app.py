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
    for path in ["/", f"/projects/{pid}", "/inventory", "/demand"]:
        page = client.get(path)
        assert page.status_code == 200, path
    assert "Alarm-set encoder" in client.get(f"/projects/{pid}").text
    assert "V-15-1C25" in client.get("/demand").text


def test_forms(client):
    r = client.post("/projects", data={"name": "Clock"}, follow_redirects=False)
    assert r.status_code == 303
    pid = int(r.headers["location"].rsplit("/", 1)[1])
    client.post(f"/projects/{pid}/variants", data={"name": "A"})
    client.post(f"/projects/{pid}/lines", data={"function": "knob", "qty": "2"})
    client.post(f"/projects/{pid}/variants", data={"name": "B", "copy_from": "1"})
    detail = client.get(f"/api/projects/{pid}").json()
    assert [len(v["lines"]) for v in detail["variants"]] == [1, 1]
    client.post("/inventory", data={"description": "1N5819", "mpn": "1N5819", "qty": "20"})
    assert client.get("/api/inventory").json()[0]["qty"] == 20


def test_password(tmp_path):
    c = TestClient(create_app(Settings(db_path=str(tmp_path / "a.db"), password="pw")))
    assert c.get("/").status_code == 401
    assert c.get("/healthz").status_code == 200
    good = "Basic " + base64.b64encode(b"lenny:pw").decode()
    assert c.get("/", headers={"Authorization": good}).status_code == 200
    bad = "Basic " + base64.b64encode(b"lenny:no").decode()
    assert c.get("/", headers={"Authorization": bad}).status_code == 401


def test_first_run_setup(tmp_path):
    app = create_app(Settings(db_path=str(tmp_path / "s.db"), password=""))
    c = TestClient(app)
    token = app.state.setup_token
    assert token
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/setup"
    assert c.get("/api/projects", follow_redirects=False).status_code == 303
    assert c.get("/setup").status_code == 200
    bad = c.post("/setup", data={"token": "nope", "password": "longenough1", "confirm": "longenough1"})
    assert bad.status_code == 400
    short = c.post("/setup", data={"token": token, "password": "short", "confirm": "short"})
    assert short.status_code == 400
    ok = c.post("/setup", data={"token": token, "password": "longenough1", "confirm": "longenough1"},
                follow_redirects=False)
    assert ok.status_code == 303
    # Token is spent; the password now gates everything.
    again = c.post("/setup", data={"token": token, "password": "otherpass12", "confirm": "otherpass12"})
    assert "already set" in again.text
    assert c.get("/").status_code == 401
    good = "Basic " + base64.b64encode(b"x:longenough1").decode()
    assert c.get("/", headers={"Authorization": good}).status_code == 200
    # A restart doesn't hand out a new token.
    app2 = create_app(Settings(db_path=str(tmp_path / "s.db"), password=""))
    assert app2.state.setup_token is None
