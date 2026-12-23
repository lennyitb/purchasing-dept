"""Web app: HTML pages for editing BOMs, and a JSON API under /api for Claude."""

from __future__ import annotations

import os
import secrets
import sqlite3
from pathlib import Path
from urllib.parse import quote
from typing import Literal

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from datetime import date

from . import auth, db, discovery, importer, offers, pricing, store, worker

HERE = Path(__file__).parent


# ---------------------------------------------------------------- API bodies

class ProjectIn(BaseModel):
    name: str
    notes: str = ""
    source_url: str = ""

class ProjectPatch(BaseModel):
    name: str | None = None
    notes: str | None = None
    source_url: str | None = None

class CandidateIn(BaseModel):
    mpn: str = ""
    manufacturer: str = ""
    description: str = ""
    supplier_hint: str = ""
    url: str = ""
    notes: str = ""
    source: str = "manual"
    rejected: bool = False


class CandidateNew(CandidateIn):
    rank: int | None = None  # 1 = best; default: last


class CandidatePatch(BaseModel):
    mpn: str | None = None
    manufacturer: str | None = None
    description: str | None = None
    supplier_hint: str | None = None
    url: str | None = None
    notes: str | None = None
    source: str | None = None
    rejected: bool | None = None
    suggested: bool | None = None
    interchange: Literal["", "drop-in", "small", "board", "redesign"] | None = None
    interchange_note: str | None = None
    interchange_url: str | None = None
    interchange_vs: int | None = None


class OrderIn(BaseModel):
    ids: list[int]


class MoveIn(BaseModel):
    delta: int


class LineIn(BaseModel):
    function: str
    qty: float = 1
    category: str = ""
    spec: str = ""
    mpn: str = ""
    manufacturer: str = ""
    notes: str = ""
    status: Literal["order", "have", "skip"] = "order"
    pinned: bool = False
    footprint_free: bool = False
    variant_ids: list[int] | None = None  # default: every variant
    candidates: list[CandidateIn] = []  # alternatives after `mpn`, best first

class LinePatch(BaseModel):
    function: str | None = None
    qty: float | None = None
    category: str | None = None
    spec: str | None = None
    notes: str | None = None
    status: Literal["order", "have", "skip"] | None = None
    pinned: bool | None = None
    footprint_free: bool | None = None
    position: int | None = None
    search: str | None = None
    picked_candidate_id: int | None = None
    picked_reason: str | None = None
    picked_by: str | None = None

class VariantIn(BaseModel):
    name: str
    notes: str = ""
    build_qty: int = 1
    building: bool = False
    line_ids: list[int] = []

class VariantPatch(BaseModel):
    name: str | None = None
    notes: str | None = None
    build_qty: int | None = None
    building: bool | None = None
    position: int | None = None

class MemberIn(BaseModel):
    qty: float | None = None

class InventoryIn(BaseModel):
    description: str
    mpn: str = ""
    qty: float = 0
    location: str = ""
    notes: str = ""

class InventoryPatch(BaseModel):
    description: str | None = None
    mpn: str | None = None
    qty: float | None = None
    location: str | None = None
    notes: str | None = None


class OfferIn(BaseModel):
    supplier_id: int
    price_breaks: list[list[float]]  # [[qty, unit price], ...] in pieces and USD
    sku: str = ""
    title: str = ""
    url: str = ""
    moq: int | None = None
    multiple: int = 1
    stock: int | None = None
    ship_days: int | None = None
    package: str = ""
    match: Literal["exact", "likely", "review", "accepted", "rejected"] = "accepted"
    match_note: str = ""


class OfferPatch(BaseModel):
    price_breaks: list[list[float]] | None = None
    sku: str | None = None
    title: str | None = None
    url: str | None = None
    moq: int | None = None
    multiple: int | None = None
    stock: int | None = None
    ship_days: int | None = None
    match: Literal["exact", "likely", "review", "accepted", "rejected"] | None = None
    match_note: str | None = None


class SupplierIn(BaseModel):
    name: str
    url: str = ""
    ship_days: int = 7
    shipping_flat: float = 0
    free_ship_over: float | None = None
    tariff_pct: float = 0
    high_risk: str = ""
    notes: str = ""


class SupplierPatch(BaseModel):
    name: str | None = None
    url: str | None = None
    ship_days: int | None = None
    shipping_flat: float | None = None
    free_ship_over: float | None = None
    tariff_pct: float | None = None
    high_risk: str | None = None
    notes: str | None = None
    enabled: bool | None = None


class Settings:
    def __init__(
        self,
        db_path: str | None = None,
        password: str | None = None,
        auth: str | None = None,
    ):
        self.db_path = db_path or str(db.DEFAULT_DB_PATH)
        # A fixed password from the environment. Otherwise it is set once on /setup.
        self.password = password if password is not None else os.environ.get("PD_PASSWORD", "")
        # "required" (default) or "open" (no login; only behind another auth layer).
        self.auth = auth or os.environ.get("PD_AUTH", "required")
        # PD_RESET_PASSWORD=1 forgets the stored password at startup, so a new
        # setup token is printed. Remove it again after setting a new password.
        self.reset_password = os.environ.get("PD_RESET_PASSWORD", "") == "1"
        # PD_WORKER=1 runs the price worker (headless Chromium) inside the app.
        self.worker = os.environ.get("PD_WORKER", "") == "1"


OPEN_PATHS = ("/healthz", "/setup", "/login", "/static/")
SESSION_COOKIE = "pd_session"
SESSION_DAYS = 90


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    conn = db.connect(settings.db_path)
    app = FastAPI(title="Purchasing dept", version="0.1.0")
    app.state.conn = conn
    templates = Jinja2Templates(directory=HERE / "templates")
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    if settings.reset_password:
        auth.delete_setting(conn, "password_hash")
        print("PD_RESET_PASSWORD=1: stored password forgotten.", flush=True)

    def stored_hash() -> str | None:
        return auth.get_setting(conn, "password_hash")

    def password_set() -> bool:
        return bool(settings.password or stored_hash())

    def password_ok(pw: str | None) -> bool:
        if pw is None:
            return False
        if settings.password:
            return secrets.compare_digest(pw, settings.password)
        h = stored_hash()
        return bool(h) and auth.check_password(pw, h)

    def session_key() -> str:
        # Tied to the password: changing or resetting it signs everyone out.
        return (settings.password and auth.hash_fast(settings.password)) or stored_hash() or ""

    def secret() -> str:
        s = auth.get_setting(conn, "session_secret")
        if not s:
            s = secrets.token_hex(32)
            auth.set_setting(conn, "session_secret", s)
        return s

    def signed_in(request: Request) -> bool:
        return auth.check_session(request.cookies.get(SESSION_COOKIE, ""), secret(), session_key())

    def start_session(response: Response, request: Request) -> Response:
        response.set_cookie(
            SESSION_COOKIE,
            auth.make_session(secret(), session_key(), SESSION_DAYS),
            max_age=SESSION_DAYS * 86400,
            httponly=True,
            secure=request.url.scheme == "https",
            samesite="lax",
        )
        return response

    setup_token = None
    if settings.auth != "open" and not password_set():
        setup_token = secrets.token_urlsafe(18)
        print(f"No password set. Open /setup with setup token: {setup_token}", flush=True)
    app.state.setup_token = setup_token

    app.state.worker = None
    if settings.worker:
        app.state.worker = worker.Worker(settings.db_path)
        app.state.worker.start()

    def wake_worker():
        if app.state.worker:
            app.state.worker.wake.set()

    @app.middleware("http")
    async def require_login(request: Request, call_next):
        path = request.url.path
        if settings.auth == "open" or path.startswith(OPEN_PATHS):
            return await call_next(request)
        if not password_set():
            return RedirectResponse("/setup", status_code=303)
        if signed_in(request):
            return await call_next(request)
        # Scripts and Claude can send the password as HTTP basic auth.
        if password_ok(auth.basic_password(request.headers.get("authorization", ""))):
            return await call_next(request)
        if path.startswith("/api/"):
            return Response('{"detail": "sign in required"}', status_code=401,
                            media_type="application/json")
        nxt = path + (("?" + request.url.query) if request.url.query else "")
        return RedirectResponse(f"/login?next={quote(nxt)}", status_code=303)

    def safe_next(nxt: str) -> str:
        return nxt if nxt.startswith("/") and not nxt.startswith("//") else "/"

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request, next: str = "/"):
        if not password_set() and settings.auth != "open":
            return RedirectResponse("/setup", status_code=303)
        return templates.TemplateResponse(
            request, "login.html", {"next": safe_next(next), "error": None}
        )

    @app.post("/login")
    def login_submit(
        request: Request,
        username: str = Form(""),
        password: str = Form(...),
        next: str = Form("/"),
    ):
        if not password_ok(password):
            return templates.TemplateResponse(
                request, "login.html",
                {"next": safe_next(next), "error": "Wrong password.", "username": username},
                status_code=401,
            )
        return start_session(RedirectResponse(safe_next(next), status_code=303), request)

    @app.post("/logout")
    def logout():
        r = RedirectResponse("/login", status_code=303)
        r.delete_cookie(SESSION_COOKIE)
        return r

    @app.get("/setup", response_class=HTMLResponse)
    def setup_page(request: Request):
        done = password_set() or settings.auth == "open"
        return templates.TemplateResponse(request, "setup.html", {"done": done, "error": None})

    @app.post("/setup", response_class=HTMLResponse)
    def setup_submit(
        request: Request,
        token: str = Form(...),
        username: str = Form(""),
        password: str = Form(...),
        confirm: str = Form(...),
    ):
        def fail(msg: str):
            return templates.TemplateResponse(
                request, "setup.html",
                {"done": False, "error": msg, "username": username}, status_code=400,
            )

        if password_set() or not app.state.setup_token:
            return templates.TemplateResponse(request, "setup.html", {"done": True, "error": None})
        if not secrets.compare_digest(token.strip(), app.state.setup_token):
            return fail("That setup token is wrong.")
        if len(password) < 10:
            return fail("Use at least 10 characters.")
        if password != confirm:
            return fail("The two passwords differ.")
        auth.set_setting(conn, "password_hash", auth.hash_password(password))
        app.state.setup_token = None
        return start_session(RedirectResponse("/", status_code=303), request)

    def get_conn() -> sqlite3.Connection:
        return app.state.conn

    def guard(fn, *args):
        try:
            return fn(*args)
        except store.NotFound as e:
            raise HTTPException(404, str(e))
        except (ValueError, sqlite3.IntegrityError) as e:
            raise HTTPException(400, str(e))

    # ------------------------------------------------------------ pages

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/", response_class=HTMLResponse)
    def parts_page(request: Request, conn=Depends(get_conn)):
        lines = store.all_lines(conn)
        by_cand = offers.offers_by_candidate(conn)
        order = {lv: i for i, lv in enumerate(store.INTERCHANGE)}
        for line in lines:
            line["search_default"] = discovery.spec_query({**line, "search": ""})
            pick = line["picked_candidate_id"]
            for c in line["candidates"]:
                c["offers"] = by_cand.get(c["id"], [])
                c["level"] = pricing.level(c, pick)
                c["stale_level"] = bool(c["interchange"]) and c["id"] != pick and c["interchange_vs"] != pick
                costs = [b[2] for o in c["offers"] if o["match"] != "rejected"
                         if (b := pricing.buy(o, max(line["qty"] or 1, 1)))]
                c["best_cost"] = min(costs) if costs else None
            # The pick first, then by how easy the swap is, then by price.
            line["candidates"].sort(key=lambda c: (
                c["rejected"], c["id"] != pick, order[c["level"]],
                c["best_cost"] if c["best_cost"] is not None else float("inf"), c["rank"]))
        return templates.TemplateResponse(
            request,
            "parts.html",
            {
                "lines": lines,
                "projects": store.list_projects(conn),
                "categories": sorted({l["category"] for l in lines if l["category"]}),
                "statuses": store.STATUSES,
                "suppliers": offers.list_suppliers(conn),
            },
        )

    @app.get("/projects", response_class=HTMLResponse)
    def projects_page(request: Request, conn=Depends(get_conn)):
        return templates.TemplateResponse(
            request, "projects.html", {"projects": store.list_projects(conn)}
        )

    @app.post("/projects")
    def projects_create(
        name: str = Form(...), notes: str = Form(""), source_url: str = Form(""),
        conn=Depends(get_conn),
    ):
        pid = guard(store.create_project, conn, name, notes, source_url)
        return RedirectResponse(f"/projects/{pid}", status_code=303)

    @app.get("/projects/{project_id}", response_class=HTMLResponse)
    def project_page(request: Request, project_id: int, conn=Depends(get_conn)):
        project = guard(store.project_detail, conn, project_id)
        return templates.TemplateResponse(request, "project.html", {"p": project})

    @app.post("/lines")
    def lines_create_form(
        project_id: int = Form(...),
        function: str = Form(...),
        qty: float = Form(1),
        category: str = Form(""),
        spec: str = Form(""),
        mpn: str = Form(""),
        manufacturer: str = Form(""),
        conn=Depends(get_conn),
    ):
        project = guard(store.project_detail, conn, project_id)
        data = dict(function=function, qty=qty, category=category, spec=spec,
                    mpn=mpn, manufacturer=manufacturer)
        # A new line goes into every variant; untick the ones that don't use it.
        lid = guard(store.create_line, conn, project_id, data,
                    [v["id"] for v in project["variants"]])
        return RedirectResponse(f"/?project={quote(project['name'])}#line-{lid}", status_code=303)

    @app.post("/projects/{project_id}/variants")
    def variants_create_form(
        project_id: int,
        name: str = Form(...),
        copy_from: str = Form(""),
        conn=Depends(get_conn),
    ):
        line_ids: list[int] = []
        if copy_from:
            src = guard(store.project_detail, conn, project_id)
            for v in src["variants"]:
                if str(v["id"]) == copy_from:
                    line_ids = [m["line_id"] for m in v["lines"]]
        guard(store.create_variant, conn, project_id, name, "", 1, False, line_ids)
        return RedirectResponse(f"/projects/{project_id}", status_code=303)

    @app.get("/inventory", response_class=HTMLResponse)
    def inventory_page(request: Request, conn=Depends(get_conn)):
        return templates.TemplateResponse(
            request, "inventory.html", {"items": store.list_inventory(conn)}
        )

    @app.post("/inventory")
    def inventory_create_form(
        description: str = Form(...), mpn: str = Form(""), qty: float = Form(0),
        location: str = Form(""), conn=Depends(get_conn),
    ):
        guard(store.create_inventory, conn,
              dict(description=description, mpn=mpn, qty=qty, location=location))
        return RedirectResponse("/inventory", status_code=303)

    @app.get("/demand", response_class=HTMLResponse)
    def demand_page(request: Request, conn=Depends(get_conn)):
        return templates.TemplateResponse(request, "demand.html", {"d": store.demand(conn)})

    def parse_date(s: str | None) -> date | None:
        if not s:
            return None
        try:
            return date.fromisoformat(s)
        except ValueError:
            raise HTTPException(400, "need_by must be a date like 2027-01-15")

    @app.get("/proposal", response_class=HTMLResponse)
    def proposal_page(request: Request, need_by: str | None = None, conn=Depends(get_conn)):
        nb = parse_date(need_by)
        prop = pricing.propose(conn, nb)
        alt = pricing.propose(conn, nb, include_others=True)
        swaps = [r for c in alt.carts for r in c["rows"]
                 if not pricing.usable(r["option"].candidate, r["item"]["picked_candidate_id"])]
        return templates.TemplateResponse(request, "proposal.html", {
            "prop": prop,
            "alt": alt if swaps else None,
            "alt_suppliers": {x["id"]: x["name"] for x in offers.list_suppliers(conn)},
            "swaps": swaps,
            "searches": discovery.summary(conn),
            "need_by": need_by or "",
            "jobs": offers.job_summary(conn),
            "worker_on": app.state.worker is not None,
            "building": store.demand(conn)["building"],
        })

    @app.post("/searches/refresh")
    def searches_refresh_form(conn=Depends(get_conn)):
        discovery.enqueue(conn, discovery.wanted_lines(conn), max_age_hours=0)
        wake_worker()
        return RedirectResponse("/proposal", status_code=303)

    @app.post("/lines/{line_id}/search")
    def line_search_form(line_id: int, conn=Depends(get_conn)):
        guard(store.get_line, conn, line_id)
        discovery.enqueue(conn, [line_id], max_age_hours=0)
        wake_worker()
        return RedirectResponse(f"/?open={line_id}#line-{line_id}", status_code=303)

    @app.post("/api/lines/{line_id}/search")
    def api_line_search(line_id: int, conn=Depends(get_conn)):
        guard(store.get_line, conn, line_id)
        n = discovery.enqueue(conn, [line_id], max_age_hours=0)
        wake_worker()
        return {"queued": n, "query": discovery.spec_query(store.get_line(conn, line_id)),
                "worker_running": app.state.worker is not None}

    @app.post("/prices/refresh")
    def prices_refresh_form(conn=Depends(get_conn)):
        offers.enqueue(conn, worker.wanted_candidates(conn), max_age_hours=0)
        wake_worker()
        return RedirectResponse("/proposal", status_code=303)

    @app.get("/suppliers", response_class=HTMLResponse)
    def suppliers_page(request: Request, conn=Depends(get_conn)):
        return templates.TemplateResponse(
            request, "suppliers.html", {"suppliers": offers.list_suppliers(conn)}
        )

    @app.post("/suppliers")
    def suppliers_create_form(name: str = Form(...), url: str = Form(""), conn=Depends(get_conn)):
        guard(offers.create_supplier, conn, {"name": name, "url": url})
        return RedirectResponse("/suppliers", status_code=303)

    @app.post("/candidates/{cand_id}/offers")
    def offer_create_form(
        cand_id: int,
        supplier_id: int = Form(...),
        price: float = Form(...),
        pack: int = Form(1),
        url: str = Form(""),
        ship_days: str = Form(""),
        conn=Depends(get_conn),
    ):
        if pack < 1:
            raise HTTPException(400, "pack must be at least 1")
        cand = guard(store.get_candidate, conn, cand_id)
        guard(offers.create_offer, conn, cand_id, supplier_id, {
            "price_breaks": [[pack, price / pack]], "moq": pack, "multiple": pack,
            "url": url, "match": "accepted", "source": "manual",
            "ship_days": int(ship_days) if ship_days.strip() else None,
            "match_note": f"Entered by hand: ${price:.2f} for {pack}." if pack > 1 else "Entered by hand.",
        })
        return RedirectResponse(f"/?open={cand['line_id']}#line-{cand['line_id']}", status_code=303)

    # ------------------------------------------------------------ JSON API

    def set_fields(model: BaseModel) -> dict:
        return model.model_dump(exclude_unset=True)

    @app.get("/api/projects")
    def api_projects(conn=Depends(get_conn)):
        return store.list_projects(conn)

    @app.post("/api/projects", status_code=201)
    def api_project_create(body: ProjectIn, conn=Depends(get_conn)):
        pid = guard(store.create_project, conn, body.name, body.notes, body.source_url)
        return store.project_detail(conn, pid)

    @app.get("/api/projects/{project_id}")
    def api_project(project_id: int, conn=Depends(get_conn)):
        return guard(store.project_detail, conn, project_id)

    @app.patch("/api/projects/{project_id}")
    def api_project_patch(project_id: int, body: ProjectPatch, conn=Depends(get_conn)):
        guard(store.update_project, conn, project_id, set_fields(body))
        return store.project_detail(conn, project_id)

    @app.delete("/api/projects/{project_id}", status_code=204)
    def api_project_delete(project_id: int, conn=Depends(get_conn)):
        guard(store.delete_project, conn, project_id)

    @app.post("/api/projects/{project_id}/lines", status_code=201)
    def api_line_create(project_id: int, body: LineIn, conn=Depends(get_conn)):
        data = body.model_dump(exclude={"variant_ids"})
        vids = body.variant_ids
        if vids is None:
            vids = [v["id"] for v in guard(store.project_detail, conn, project_id)["variants"]]
        lid = guard(store.create_line, conn, project_id, data, vids)
        return store.get_line(conn, lid)

    @app.patch("/api/lines/{line_id}")
    def api_line_patch(line_id: int, body: LinePatch, conn=Depends(get_conn)):
        guard(store.update_line, conn, line_id, set_fields(body))
        return store.get_line(conn, line_id)

    @app.delete("/api/lines/{line_id}", status_code=204)
    def api_line_delete(line_id: int, conn=Depends(get_conn)):
        guard(store.delete_line, conn, line_id)

    @app.get("/api/lines/{line_id}/candidates")
    def api_candidates(line_id: int, conn=Depends(get_conn)):
        return guard(store.list_candidates, conn, line_id)

    @app.post("/api/lines/{line_id}/candidates", status_code=201)
    def api_candidate_create(line_id: int, body: CandidateNew, conn=Depends(get_conn)):
        cid = guard(store.create_candidate, conn, line_id, body.model_dump(exclude={"rank"}), body.rank)
        return store.get_candidate(conn, cid)

    @app.put("/api/lines/{line_id}/candidates/order")
    def api_candidates_order(line_id: int, body: OrderIn, conn=Depends(get_conn)):
        guard(store.reorder_candidates, conn, line_id, body.ids)
        return store.list_candidates(conn, line_id)

    @app.patch("/api/candidates/{cand_id}")
    def api_candidate_patch(cand_id: int, body: CandidatePatch, conn=Depends(get_conn)):
        guard(store.update_candidate, conn, cand_id, set_fields(body))
        return store.get_candidate(conn, cand_id)

    @app.post("/api/candidates/{cand_id}/move")
    def api_candidate_move(cand_id: int, body: MoveIn, conn=Depends(get_conn)):
        guard(store.move_candidate, conn, cand_id, body.delta)
        return store.get_candidate(conn, cand_id)

    @app.delete("/api/candidates/{cand_id}", status_code=204)
    def api_candidate_delete(cand_id: int, conn=Depends(get_conn)):
        guard(store.delete_candidate, conn, cand_id)

    @app.post("/lines/{line_id}/candidates")
    def candidate_create_form(
        line_id: int,
        mpn: str = Form(""),
        manufacturer: str = Form(""),
        description: str = Form(""),
        notes: str = Form(""),
        conn=Depends(get_conn),
    ):
        line = guard(store.get_line, conn, line_id)
        guard(store.create_candidate, conn, line_id,
              dict(mpn=mpn, manufacturer=manufacturer, description=description, notes=notes))
        return RedirectResponse(f"/?open={line_id}#line-{line_id}", status_code=303)

    @app.post("/api/projects/{project_id}/variants", status_code=201)
    def api_variant_create(project_id: int, body: VariantIn, conn=Depends(get_conn)):
        vid = guard(store.create_variant, conn, project_id, body.name, body.notes,
                    body.build_qty, body.building, body.line_ids)
        return store.get_variant(conn, vid)

    @app.patch("/api/variants/{variant_id}")
    def api_variant_patch(variant_id: int, body: VariantPatch, conn=Depends(get_conn)):
        guard(store.update_variant, conn, variant_id, set_fields(body))
        return store.get_variant(conn, variant_id)

    @app.delete("/api/variants/{variant_id}", status_code=204)
    def api_variant_delete(variant_id: int, conn=Depends(get_conn)):
        guard(store.delete_variant, conn, variant_id)

    @app.put("/api/variants/{variant_id}/lines/{line_id}", status_code=204)
    def api_member_put(variant_id: int, line_id: int, body: MemberIn | None = None,
                       conn=Depends(get_conn)):
        guard(store.set_variant_line, conn, variant_id, line_id, body.qty if body else None)

    @app.delete("/api/variants/{variant_id}/lines/{line_id}", status_code=204)
    def api_member_delete(variant_id: int, line_id: int, conn=Depends(get_conn)):
        guard(store.remove_variant_line, conn, variant_id, line_id)

    @app.get("/api/inventory")
    def api_inventory(conn=Depends(get_conn)):
        return store.list_inventory(conn)

    @app.post("/api/inventory", status_code=201)
    def api_inventory_create(body: InventoryIn, conn=Depends(get_conn)):
        iid = guard(store.create_inventory, conn, body.model_dump())
        return {"id": iid, **body.model_dump()}

    @app.patch("/api/inventory/{item_id}", status_code=204)
    def api_inventory_patch(item_id: int, body: InventoryPatch, conn=Depends(get_conn)):
        guard(store.update_inventory, conn, item_id, set_fields(body))

    @app.delete("/api/inventory/{item_id}", status_code=204)
    def api_inventory_delete(item_id: int, conn=Depends(get_conn)):
        guard(store.delete_inventory, conn, item_id)

    @app.get("/api/demand")
    def api_demand(conn=Depends(get_conn)):
        return store.demand(conn)

    @app.post("/api/import", status_code=201)
    def api_import(body: dict, replace: bool = False, conn=Depends(get_conn)):
        try:
            pid = importer.import_bom(conn, body, replace=replace)
        except (importer.ImportError_, ValueError, KeyError) as e:
            raise HTTPException(400, str(e))
        return store.project_detail(conn, pid)

    # ------------------------------------------------------------ pricing API

    @app.get("/api/suppliers")
    def api_suppliers(conn=Depends(get_conn)):
        return offers.list_suppliers(conn)

    @app.post("/api/suppliers", status_code=201)
    def api_supplier_create(body: SupplierIn, conn=Depends(get_conn)):
        sid = guard(offers.create_supplier, conn, body.model_dump())
        return offers.get_supplier(conn, sid)

    @app.patch("/api/suppliers/{supplier_id}")
    def api_supplier_patch(supplier_id: int, body: SupplierPatch, conn=Depends(get_conn)):
        guard(offers.update_supplier, conn, supplier_id, set_fields(body))
        return offers.get_supplier(conn, supplier_id)

    @app.get("/api/candidates/{cand_id}/offers")
    def api_offers(cand_id: int, conn=Depends(get_conn)):
        guard(store.get_candidate, conn, cand_id)
        return offers.offers_by_candidate(conn, [cand_id]).get(cand_id, [])

    @app.post("/api/candidates/{cand_id}/offers", status_code=201)
    def api_offer_create(cand_id: int, body: OfferIn, conn=Depends(get_conn)):
        data = body.model_dump(exclude={"supplier_id"})
        data["source"] = "manual"
        oid = guard(offers.create_offer, conn, cand_id, body.supplier_id, data)
        return offers.get_offer(conn, oid)

    @app.patch("/api/offers/{offer_id}")
    def api_offer_patch(offer_id: int, body: OfferPatch, conn=Depends(get_conn)):
        guard(offers.update_offer, conn, offer_id, set_fields(body))
        return offers.get_offer(conn, offer_id)

    @app.delete("/api/offers/{offer_id}", status_code=204)
    def api_offer_delete(offer_id: int, conn=Depends(get_conn)):
        guard(offers.delete_offer, conn, offer_id)

    @app.post("/api/prices/refresh")
    def api_prices_refresh(force: bool = True, conn=Depends(get_conn)):
        n = offers.enqueue(conn, worker.wanted_candidates(conn), max_age_hours=0 if force else 24)
        wake_worker()
        return {"queued": n, "worker_running": app.state.worker is not None}

    @app.get("/api/prices/status")
    def api_prices_status(conn=Depends(get_conn)):
        return {**offers.job_summary(conn), "searches": discovery.summary(conn),
                "worker_running": app.state.worker is not None}

    @app.get("/api/proposal")
    def api_proposal(need_by: str | None = None, conn=Depends(get_conn)):
        p = pricing.propose(conn, parse_date(need_by))
        alt = pricing.propose(conn, parse_date(need_by), include_others=True)
        swaps = [r for c in alt.carts for r in c["rows"]
                 if not pricing.usable(r["option"].candidate, r["item"]["picked_candidate_id"])]
        return {
            "total": round(p.total, 2), "parts": round(p.parts, 2),
            "shipping": round(p.shipping, 2), "tariff": round(p.tariff, 2),
            "lines_priced": p.lines_priced, "lines_total": p.lines_total,
            "runner_up": p.runner_up,
            "carts": [{
                "supplier": c["supplier"]["name"], "subtotal": round(c["subtotal"], 2),
                "shipping": c["shipping"], "tariff": round(c["tariff"], 2), "hint": c["hint"],
                "lines": [{
                    "project": r["item"]["project"], "function": r["item"]["function"],
                    "need": r["item"]["to_buy"], "buy": r["option"].qty,
                    "mpn": r["option"].candidate["mpn"],
                    "description": r["option"].candidate["description"],
                    "is_swap": r["option"].swap,
                    "unit": r["option"].unit, "cost": round(r["option"].cost, 2),
                    "url": r["option"].offer["url"], "high_risk": r["option"].high_risk,
                    "match": r["option"].offer["match"], "note": r["option"].offer["match_note"],
                    "interchange": r["option"].level, "not_judged": r["option"].unjudged,
                } for r in c["rows"]],
            } for c in p.carts],
            "unpriced": [{"project": i["project"], "function": i["function"]} for i in p.unpriced],
            "too_slow": [{"project": i["project"], "function": i["function"]} for i in p.too_slow],
            "other_options": {
                "total": round(alt.total, 2), "lines_priced": alt.lines_priced,
                "suggestions": [{
                    "candidate_id": r["option"].candidate["id"],
                    "project": r["item"]["project"], "function": r["item"]["function"],
                    "supplier": offers.get_supplier(conn, r["option"].supplier_id)["name"],
                    "mpn": r["option"].candidate["mpn"],
                    "description": r["option"].candidate["description"],
                    "cost": round(r["option"].cost, 2), "url": r["option"].offer["url"],
                    "suggested": bool(r["option"].candidate["suggested"]),
                    "interchange": r["option"].level,
                } for r in swaps],
            } if swaps else None,
        }

    return app

