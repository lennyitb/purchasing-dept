import base64
import hashlib
import json
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from purchasing.app import Settings, create_app

URL = "https://parts.example"
PASSWORD = "correct horse"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 50
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")


@pytest.fixture
def site(tmp_path):
    app = create_app(Settings(db_path=str(tmp_path / "t.db"), password=PASSWORD, public_url=URL))
    with TestClient(app, base_url=URL, follow_redirects=False) as c:
        yield c


def register(c, uri=CALLBACK):
    return c.post("/register", json={"redirect_uris": [uri], "client_name": "Claude", "token_endpoint_auth_method": "none"})


def start(c, client_id, uri=CALLBACK, **extra):
    return c.get("/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": uri, "state": "s1",
        "code_challenge": CHALLENGE, "code_challenge_method": "S256", "resource": URL + "/mcp", **extra})


def sign_in(c, uri=CALLBACK, registered=CALLBACK):
    cid = register(c, registered).json()["client_id"]
    page = start(c, cid, uri).headers["location"]
    if c.get(page).status_code == 303:
        c.post("/login", data={"password": PASSWORD})
    r = c.get(page)
    assert urlsplit(uri).hostname in r.text
    token = re.search(r'name="request" value="([^"]+)"', r.text)[1]
    to = c.post("/connect", data={"request": token, "allow": "yes"}).headers["location"]
    q = parse_qs(urlsplit(to).query)
    assert to.startswith(uri) and q["state"] == ["s1"]
    return cid, q["code"][0]


def trade(c, cid, code, uri=CALLBACK, **extra):
    return c.post("/token", data={"grant_type": "authorization_code", "client_id": cid, "code": code,
                                  "redirect_uri": uri, "code_verifier": VERIFIER, "resource": URL + "/mcp", **extra})


class Caller:
    def __init__(self, c, token):
        self.c, self.token = c, token

    def rpc(self, method, params=None):
        return self.c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                           headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json, text/event-stream"})

    def raw(self, tool, **args):
        return self.rpc("tools/call", {"name": tool, "arguments": args}).json()["result"]

    def __call__(self, tool, **args):
        r = self.raw(tool, **args)
        text = r["content"][0]["text"]
        assert not r.get("isError"), text
        return text if tool == "get_briefing" else json.loads(text)

    def fails(self, tool, **args):
        r = self.raw(tool, **args)
        assert r.get("isError"), r
        return r["content"][0]["text"]


@pytest.fixture
def mcp(site):
    cid, code = sign_in(site)
    return Caller(site, trade(site, cid, code).json()["access_token"])


ME = {"who": "Clock", "reason": "test change"}


@pytest.fixture
def clock(mcp):
    mcp("save_project", project="Clock", create=True, variants=[{"name": "VFD", "build": True, "how_many": 1}, {"name": "OLED"}], **ME)
    out = mcp("save_lines", project="Clock", lines=[
        {"key": "rect", "function": "Rectifier", "qty": 4, "refs": "D1-D4",
         "pick": {"mpn": "1N4004", "reason": "in the wall bin"}},
        {"key": "cap", "function": "Supply cap", "variants": ["VFD"]}], **ME)
    return {l["key"]: l for l in out["lines"]}


# ---------------------------------------------------------------- sign-in


def test_unsigned_calls_are_told_where_to_sign_in(site):
    r = site.post("/mcp", json={})
    assert r.status_code == 401
    meta = re.search(r'resource_metadata="([^"]+)"', r.headers["www-authenticate"])[1]
    doc = site.get(meta).json()
    assert doc["resource"] == URL + "/mcp"
    server = site.get("/.well-known/oauth-authorization-server").json()
    assert server["registration_endpoint"] == URL + "/register" and server["code_challenge_methods_supported"] == ["S256"]


def test_approval_needs_the_password_and_codes_work_once(site):
    cid = register(site).json()["client_id"]
    page = start(site, cid).headers["location"]
    assert site.get(page).headers["location"].startswith("/login?next=")
    cid, code = sign_in(site)
    assert trade(site, cid, code, code_verifier="w" * 50).json()["error"] == "invalid_grant"
    assert trade(site, cid, code).status_code == 200
    assert trade(site, cid, code).json()["error"] == "invalid_grant"


def test_cancel_and_wrong_server(site):
    site.post("/login", data={"password": PASSWORD})
    cid = register(site).json()["client_id"]
    r = start(site, cid, resource="https://elsewhere.example/mcp")
    assert "error=invalid_target" in r.headers["location"]
    token = parse_qs(urlsplit(start(site, cid).headers["location"]).query)["request"][0]
    assert "error=access_denied" in site.post("/connect", data={"request": token}).headers["location"]
    assert site.post("/connect", data={"request": token, "allow": "yes"}).headers["location"].startswith("/connect")


def test_only_claude_can_register_and_loopback_ports_vary(site):
    assert register(site, "https://evil.example/cb").status_code == 400
    assert register(site, "http://localhost.evil.example/callback").status_code == 400
    registered, used = "http://localhost:1234/callback", "http://localhost:5678/callback"
    cid, code = sign_in(site, used, registered)
    assert trade(site, cid, code, used).status_code == 200
    assert start(site, cid, "http://localhost:5678/other").status_code == 400


def test_refresh_rotates_and_password_change_ends_it(site, tmp_path):
    cid, code = sign_in(site)
    first = trade(site, cid, code).json()
    second = site.post("/token", data={"grant_type": "refresh_token", "client_id": cid, "refresh_token": first["refresh_token"]}).json()
    assert second["refresh_token"] != first["refresh_token"]
    assert Caller(site, second["access_token"]).rpc("tools/list").status_code == 200
    bad = site.post("/token", data={"grant_type": "refresh_token", "client_id": cid, "refresh_token": "nope"})
    assert (bad.status_code, bad.json()["error"]) == (400, "invalid_grant")
    other = create_app(Settings(db_path=str(tmp_path / "t.db"), password="something new", public_url=URL))
    with TestClient(other, base_url=URL) as c:
        assert Caller(c, second["access_token"]).rpc("tools/list").status_code == 401


def test_sign_everyone_out(site, mcp):
    assert "1 sign-in active" in site.get("/connect").text
    site.post("/connect/end")
    assert mcp.rpc("tools/list").status_code == 401


# ---------------------------------------------------------------- tools


def test_tool_list(mcp):
    tools = {t["name"]: t for t in mcp.rpc("tools/list").json()["result"]["tools"]}
    assert set(tools) == {
        "get_briefing", "list_projects", "get_bom", "get_line", "search_parts", "get_worklist", "price_order",
        "save_project", "save_lines", "set_pick", "save_design", "save_alternatives", "record_order",
        "save_inventory", "save_question", "undo_change"}
    assert tools["get_bom"]["annotations"]["readOnlyHint"] is True
    assert all(t["description"] for t in tools.values())
    assert mcp("get_briefing").startswith("# Agent briefing")


def test_bom_round_trip(mcp, clock):
    bom = mcp("get_bom", project="clock")
    rect, cap = bom["lines"]
    assert rect["pick"]["mpn"] == "1N4004" and rect["pick_reason"] == "in the wall bin" and rect["variants"] == ["VFD", "OLED"]
    assert cap["pick"] == "none yet" and cap["variants"] == ["VFD"]
    assert bom["recent_changes"][0]["by"] == "Clock"
    # Sending the BOM again changes nothing and adds nothing.
    again = mcp("save_lines", project="Clock", lines=[{"key": "rect", "rev": rect["rev"], "qty": 4}], **ME)
    assert "change_id" not in again
    assert len(mcp("get_bom", project="Clock")["lines"]) == 2
    assert mcp("get_bom", project="Clock", since="2999-01-01")["lines"] == []
    assert len(mcp("get_bom", project="Clock", since="2020-01-01")["lines"]) == 2


def test_saves_are_all_or_nothing_and_refuse_stale_ones(mcp, clock):
    rect = clock["rect"]
    mcp("save_lines", project="Clock", lines=[{"key": "rect", "rev": rect["rev"], "qty": 5}], **ME)
    msg = mcp.fails("save_lines", project="Clock", lines=[
        {"key": "new", "function": "New"}, {"key": "rect", "rev": rect["rev"], "qty": 6}], **ME)
    assert "changed since you read it" in msg
    assert "pass its rev" in mcp.fails("save_lines", project="Clock", lines=[{"key": "rect", "qty": 6}], **ME)
    assert len(mcp("get_bom", project="Clock")["lines"]) == 2


def test_preview_saves_nothing(mcp, clock):
    out = mcp("save_lines", project="Clock", preview=True, lines=[{"key": "x", "function": "Extra"}], **ME)
    assert any("Extra" in w for w in out["would_change"])
    assert len(mcp("get_bom", project="Clock")["lines"]) == 2


def test_archive_and_undo(mcp, clock):
    cap = clock["cap"]
    out = mcp("save_lines", project="Clock", lines=[{"key": "cap", "rev": cap["rev"], "archived": True}], **ME)
    assert len(mcp("get_bom", project="Clock")["lines"]) == 1
    mcp("undo_change", change_id=out["change_id"], **ME)
    assert len(mcp("get_bom", project="Clock")["lines"]) == 2


def test_lennys_pick_stands(mcp, site, clock):
    lid = clock["rect"]["line_id"]
    mcp("save_alternatives", line_id=lid, alternatives=[{"mpn": "1N4007", "effort": "drop-in"}], **ME)
    part = next(p for p in mcp("get_line", line_id=lid)["parts"] if p["mpn"] == "1N4007")
    site.patch(f"/api/lines/{lid}", json={"picked_candidate_id": part["part_id"], "picked_by": "you"})
    line = mcp("get_line", line_id=lid)
    assert line["picked_by"] == "Lenny"
    args = dict(line_id=lid, rev=line["rev"], part={"mpn": "1N4004"}, **ME)
    assert "by hand" in mcp.fails("set_pick", **args)
    assert "by hand" in mcp.fails("undo_change", change_id=line["history"][0]["change_id"], **ME)
    mcp("set_pick", **args, approved_by_lenny="yes go back to the 4004")
    assert mcp("get_line", line_id=lid)["history"][0]["lenny_said"] == "yes go back to the 4004"


def test_alternatives_offers_and_worklists(mcp, clock):
    lid = clock["rect"]["line_id"]
    assert mcp("get_worklist", role="purchasing")["picks_to_source_total"] == 2
    offer = {"supplier": "Bin Shop", "price_breaks": [[1, 0.5]], "url": "https://bin.example/x"}
    assert "shipping cost" in mcp.fails("save_alternatives", line_id=lid, alternatives=[{"mpn": "MB4S", "offers": [offer]}], **ME)
    offer["shipping"] = 1
    mcp("save_alternatives", line_id=lid, finished_sourcing=True, alternatives=[
        {"mpn": "1N4004", "offers": [offer]},
        {"mpn": "MB4S", "effort": "board", "effort_note": "New footprint", "offers": [{**offer, "price_breaks": [[1, 0.1]]}]}], **ME)
    assert mcp("get_worklist", role="purchasing")["picks_to_source_total"] == 1
    w = mcp("get_worklist", role="design", project="Clock")
    [alt] = w["alternatives_worth_designing_in"]
    assert alt["mpn"] == "MB4S" and alt["saves_usd_on_the_current_order"] == 1.6 and alt["you_may_start"] is False
    assert mcp("price_order")["total_usd"] == 3
    assert mcp("price_order", project="Clock", variants={"OLED": 2})["total_usd"] == 5


def test_design_waits_for_lenny_then_is_used(mcp, site, clock):
    lid = clock["rect"]["line_id"]
    mcp("save_alternatives", line_id=lid, alternatives=[{"mpn": "MB4S", "effort": "board"}], **ME)
    part = next(p for p in mcp("get_line", line_id=lid)["parts"] if p["mpn"] == "MB4S")["part_id"]
    d = mcp("save_design", project="Clock", name="Bridge", effort="board",
            changes=[{"line_id": lid, "action": "swap", "part_id": part, "qty": 1}], **ME)["design"]
    assert d["you_may_start"] is False
    assert "ask Lenny" in mcp.fails("save_design", design_id=d["design_id"], status="in progress", **ME)
    pid = mcp("get_bom", project="Clock")["project_id"]
    assert "Go ahead" in site.get(f"/projects/{pid}").text
    site.patch(f"/api/projects/{pid}", json={"design_ok": True})
    mcp("save_design", design_id=d["design_id"], status="ready", link="https://example.com/commit", **ME)
    mcp("save_design", design_id=d["design_id"], status="adopted", **ME)
    line = mcp("get_line", line_id=lid)
    assert line["pick"]["mpn"] == "MB4S" and line["qty"] == 1


def test_claude_cannot_flip_the_switch(site, mcp, clock):
    basic = {"Authorization": "Basic " + base64.b64encode(f"x:{PASSWORD}".encode()).decode()}
    site.cookies.clear()
    assert site.patch("/api/projects/1", json={"design_ok": True}, headers=basic).status_code == 403
    assert "extra" in mcp.fails("save_lines", project="Clock", lines=[{"key": "k", "function": "f", "supplier": "Digi-Key"}], **ME).lower()


def test_orders_inventory_questions_search(mcp, clock):
    lid = clock["rect"]["line_id"]
    o = mcp("record_order", supplier="Shop", items=[{"line_id": lid, "mpn": "1N4004", "qty": 4, "unit_price": 0.1}], shipping=2, **ME)["order"]
    assert o["total"] == 2.4
    mcp("record_order", order_id=o["order_id"], status="arrived", **ME)
    assert mcp("search_parts", query="1n4004")["inventory"][0]["qty"] == 4
    mcp("save_inventory", items=[{"mpn": "LM317", "qty": 2, "location": "B3"}], **ME)
    assert mcp("search_parts", query="lm317")["inventory"][0]["location"] == "B3"
    q = mcp("save_question", who="Clock", line_id=lid, question="Is 1 A enough?", for_whom="purchasing", working_assumption="yes")
    assert mcp("get_worklist", role="purchasing")["questions_for_you"][0]["question"] == "Is 1 A enough?"
    mcp("save_question", who="Purchasing", question_id=q["question_id"], answer="Yes, 0.4 A peak")
    assert mcp("get_line", line_id=lid)["questions"][0]["answer"] == "Yes, 0.4 A peak"


def test_pages(mcp, site, clock):
    lid = clock["rect"]["line_id"]
    mcp("save_alternatives", line_id=lid, alternatives=[
        {"mpn": "1N4004", "offers": [{"supplier": "S", "price_breaks": [[1, 1]], "shipping": 0}]},
        {"mpn": "MB4S", "effort": "board", "offers": [{"supplier": "S", "price_breaks": [[1, 0.1]]}]}], **ME)
    mcp("save_question", who="Clock", project="Clock", question="Red or <b>blue</b>?", for_whom="lenny")
    page = site.get("/proposal").text
    assert "Worth designing in" in page and "I ordered this from S" in page
    part = re.search(r'name="candidate_id" value="(\d+)"', page)[1]
    assert site.post("/designs/want", data={"candidate_id": part}).status_code == 303
    assert "a Claude may start" in site.get("/projects/1").text
    cart = re.search(r'name="cart" value="([^"]+)"', page)[1].replace("&#34;", '"')
    assert site.post("/orders", data={"cart": cart, "reference": "PO1"}).status_code == 303
    assert "PO1" in site.get("/orders").text
    assert "&lt;b&gt;blue" in site.get("/questions").text
    assert site.post("/questions/1", data={"answer": "Blue"}).status_code == 303
    h = site.get("/history").text
    assert "Clock" in h and "Undo" in h
    last = re.search(r'id="change-(\d+)"', h)[1]
    site.post(f"/history/{last}/undo")
    assert "undone" in site.get("/history").text
    for path in ("/", "/projects", "/demand", "/inventory", "/connect", f"/history?line={lid}", "/history?project=1"):
        assert site.get(path).status_code == 200, path
