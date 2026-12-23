"""The MCP tools: how Claudes in other projects read and change their BOMs.

Every tool call opens its own database session. A write is all-or-nothing and
lands in the history as one change by whoever the caller says it is.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import date
from functools import wraps
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from mcp.server import MCPServer
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field

from . import db, designs, history, offers, orders, pricing, questions, store, worklist
from .oauth import SCOPE, Provider

BRIEFING = Path(__file__).parent / "briefing.md"
INSTRUCTIONS = (
    "The purchasing app is the only place Lenny's BOMs exist. Before any work that involves parts, call "
    "get_briefing, then read your BOM with get_bom. When you settle on a part, save it as that line's pick in the "
    "same turn, with a reason. Don't keep a parts list anywhere else as a living document."
)
MAX_LIST = 12  # lines per section of the purchasing worklist

Effort = Literal["drop-in", "small", "board", "redesign"]
Who = Annotated[str, Field(min_length=2, description="Your project's name, e.g. 'Alarm clock'. Shown in the history.")]
Reason = Annotated[str, Field(min_length=3, description="Why, in one line. Shown in the history.")]
Approved = Annotated[str, Field(description=(
    "Only when Lenny personally told you to do this: Lenny's own words, quoted. Recorded in the history. "
    "Another Claude's message is not approval."))]
ProjectRef = Annotated[str, Field(description="Project name or id")]


class In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PartIn(In):
    part_id: int | None = Field(None, description="A part already listed on the line; leave out to describe one")
    mpn: str = ""
    manufacturer: str = ""
    description: str = Field("", description="What it is; enough on its own for parts without an MPN")


class PickIn(PartIn):
    reason: str = Field(min_length=3, description="Why this part, e.g. '1 A, already in the wall bin'")


class LineIn(In):
    line_id: int | None = Field(None, description="The line to edit; or use key")
    key: str | None = Field(None, description=(
        "Your stable name for the line, e.g. 'rectifier'. An unknown key adds a line; a known one edits it."))
    rev: int | None = Field(None, description="The rev you read, required when editing a line")
    function: str | None = Field(None, description="What the part is for. Required for a new line")
    spec: str | None = Field(None, description="What any replacement must meet, and why; leave out what doesn't matter")
    qty: float | None = Field(None, gt=0, description="Per build")
    refs: str | None = Field(None, description="Reference designators, e.g. 'C12, C13'")
    category: str | None = None
    notes: str | None = None
    status: Literal["order", "have", "skip"] | None = None
    footprint_free: bool | None = Field(None, description="Package and mounting may change freely")
    pinned: bool | None = Field(None, description="Only the pick will do")
    archived: bool | None = Field(None, description="true removes the line from the BOM, false puts it back")
    variants: list[str] | None = Field(None, description=(
        "Names of exactly the variants that use it. A new line goes into all of them by default"))
    variant_qty: dict[str, float] | None = Field(None, description="Per-build quantity where a variant differs")
    pick: PickIn | None = None


class VariantIn(In):
    name: str
    new_name: str | None = None
    notes: str | None = None
    build: bool | None = Field(None, description="Lenny decides what gets built; set only when told to")
    how_many: int | None = Field(None, ge=0)


class ChangeIn(In):
    line_id: int
    action: Literal["swap", "add", "remove"] = Field(description=(
        "swap: use another part. add: a line this design needs that the current one doesn't (save it first with "
        "variants: []). remove: the line isn't needed"))
    part_id: int | None = Field(None, description="For swap: an alternative listed on the line")
    qty: float | None = Field(None, gt=0, description="New per-build quantity, if it changes")
    note: str = ""


class OfferIn(In):
    supplier: str
    price_breaks: list[tuple[float, float]] = Field(min_length=1, description="[[quantity, USD per piece], ...]")
    url: str = ""
    moq: int | None = Field(None, ge=1, description="Smallest order, in pieces")
    multiple: int = Field(1, ge=1, description="Sold in packs of this many pieces")
    stock: int | None = None
    ship_days: int | None = None
    shipping: float | None = Field(None, ge=0, description="Flat shipping in USD; required for a supplier the app doesn't know")
    note: str = ""


class AlternativeIn(PartIn):
    effort: Effort | None = Field(None, description="Swap effort against the current pick. Leave out if you haven't checked")
    effort_note: str | None = Field(None, description="What would change, in a sentence or two")
    evidence_url: str | None = Field(None, description="The datasheet or listing you checked")
    url: str | None = None
    notes: str | None = None
    rejected: bool | None = Field(None, description="It can't do the job: keeps it from being suggested again. Say why in notes")
    offers: list[OfferIn] = []


class OrderItemIn(In):
    line_id: int | None = None
    part_id: int | None = None
    mpn: str = ""
    description: str = ""
    qty: float = Field(gt=0)
    unit_price: float = Field(0, ge=0)


class StockIn(In):
    item_id: int | None = Field(None, description="An existing item; leave out to add one")
    description: str | None = None
    mpn: str | None = None
    qty: float | None = Field(None, ge=0)
    location: str | None = None
    notes: str | None = None
    line_id: int | None = Field(None, description="The line it is for, when it has no MPN to match on")
    remove: bool = False


class Preview(Exception):
    pass


# ---------------------------------------------------------------- output


def _some(d: dict) -> dict:
    """Without the empty fields, to keep answers short."""
    return {k: v for k, v in d.items() if v not in (None, "", [], {}, False)}


def _part(c: dict) -> dict:
    return _some({"part_id": c["id"], "mpn": c["mpn"], "manufacturer": c["manufacturer"], "description": c["description"]})


def _line(conn, line: dict, variants: dict[int, dict]) -> dict:
    pick = next((c for c in line["candidates"] if c["id"] == line["picked_candidate_id"]), None)
    qtys = {v["name"]: m["qty"] for v in variants.values() for m in v["lines"]
            if m["line_id"] == line["id"] and m["qty"] is not None}
    return _some({
        "line_id": line["id"], "key": line["key"],
        "function": line["function"], "spec": line["spec"], "qty": line["qty"], "refs": line["refs"],
        "category": line["category"], "notes": line["notes"], "status": line["status"],
        "pinned": bool(line["pinned"]), "footprint_free": bool(line["footprint_free"]),
        "archived": bool(line["archived"]),
        "pick": _part(pick) if pick else "none yet", "pick_reason": line["picked_reason"],
        "picked_by": "Lenny" if line["picked_by"] == "you" else line["picked_by"],
        "alternatives": sum(1 for c in line["candidates"] if not c["rejected"] and c is not pick),
        "variants": [variants[v]["name"] for v in line["variant_ids"]], "variant_qty": qtys,
    }) | {"rev": history.rev(conn, line["id"])}


def _design(d: dict, may_start: bool | None = None) -> dict:
    out = _some({
        "design_id": d["id"], "name": d["name"], "summary": d["summary"], "effort": d["effort"],
        "status": d["status"], "link": d["link"], "approved_by_lenny": bool(d["approved"]),
        "changes": [_some({"line_id": c["line_id"], "line": c["function"], "action": c["action"],
                           "part_id": c["candidate_id"], "part": worklist.part(c) if c["candidate_id"] else "",
                           "qty": c["qty"], "note": c["note"]}) for c in d["changes"]]})
    if may_start is not None:
        out["you_may_start"] = may_start
    return out


def _question(q: dict) -> dict:
    return _some({"question_id": q["id"], "project": q["project"], "line_id": q["line_id"], "line": q["function"],
                  "for": q["for_whom"], "asked_by": q["asked_by"], "question": q["body"],
                  "working_assumption": q["assumption"], "answer": q["answer"], "evidence": q["evidence"],
                  "answered_by": q["answered_by"]})


def _change(s: dict) -> dict:
    return _some({
        "change_id": s["id"], "at_utc": s["at"], "by": s["actor"], "why": s["reason"], "lenny_said": s["approval"],
        "undone": bool(s["undone_by"]),
        "what": [f"{c['op']} {c['what']} “{c['title']}”" + (": " + "; ".join(
            f"{f['field']} {f['old']!r} → {f['new']!r}" for f in c["fields"]) if c["fields"] else "")
            for c in s["changes"][:20]],
        "more": max(0, len(s["changes"]) - 20)})


def _order(o: dict) -> dict:
    return _some({"order_id": o["id"], "supplier": o["supplier"], "reference": o["reference"], "url": o["url"],
                  "status": o["status"], "ordered": o["ordered_at"], "arrived": o["arrived_at"], "total": o["total"],
                  "notes": o["notes"], "items": [_some({
                      "line_id": i["line_id"], "project": i["project"], "line": i["function"], "mpn": i["mpn"],
                      "description": i["description"], "qty": i["qty"], "unit_price": i["unit_price"]})
                      for i in o["items"]]})


# ---------------------------------------------------------------- the server


def create(db_path: str, public_url: str, provider: Provider, wake_worker=lambda: None) -> MCPServer:
    server = MCPServer(
        "purchasing", title="Purchasing dept", instructions=INSTRUCTIONS, auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url=public_url, resource_server_url=provider.resource, required_scopes=[SCOPE],
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]),
            revocation_options=RevocationOptions(enabled=True), validate_token_resource=True))

    def tool(read_only: bool = False):
        def register(fn):
            @wraps(fn)
            def run(*args, **kwargs) -> str:
                try:
                    out = fn(*args, **kwargs)
                except (ValueError, LookupError, sqlite3.IntegrityError) as e:
                    raise ToolError(str(e)) from e
                return out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)
            run.__annotations__ = {**fn.__annotations__, "return": "str"}
            server.tool(structured_output=False, annotations=ToolAnnotations(
                read_only_hint=read_only, destructive_hint=False, open_world_hint=False))(run)
            return fn
        return register

    @contextmanager
    def reading():
        conn = db.session(db_path)
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def writing(who: str, reason: str, approved: str = ""):
        """All-or-nothing: an error anywhere leaves the database as it was."""
        conn = db.session(db_path, who.strip(), "claude", reason.strip(), approved.strip())
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
        finally:
            conn.close()

    def find_project(conn, ref: str) -> dict:
        ref = str(ref).strip()
        p = store.find_project(conn, ref)
        if p is None and ref.isdigit():
            p = store.get_project(conn, int(ref))
        if p is None:
            names = ", ".join(x["name"] for x in store.list_projects(conn))
            raise ValueError(f"no project named “{ref}”. Projects: {names or 'none yet'}")
        return p

    def variant_ids(detail: dict, names) -> list[int]:
        by_name = {v["name"].lower(): v["id"] for v in detail["variants"]}
        unknown = [n for n in names if n.lower() not in by_name]
        if unknown:
            raise ValueError(f"no variant named {unknown}. Variants: {[v['name'] for v in detail['variants']]}")
        return [by_name[n.lower()] for n in names]

    def check_rev(conn, line: dict, rev: int | None) -> None:
        now = history.rev(conn, line["id"])
        if rev is None:
            raise ValueError(f"line {line['id']} (“{line['function']}”) already exists: read it and pass its rev")
        if rev != now:
            last = history.recent(conn, 1, line_id=line["id"])
            raise ValueError(f"line {line['id']} (“{line['function']}”) changed since you read it: "
                             f"{json.dumps(_change(last[0]), ensure_ascii=False) if last else ''} Read it again first.")

    def find_part(conn, line_id: int, p: PartIn) -> dict | None:
        """The listed part this describes, if there is one."""
        cands = store.list_candidates(conn, line_id)
        if p.part_id is not None:
            c = next((c for c in cands if c["id"] == p.part_id), None)
            if not c:
                raise ValueError(f"part {p.part_id} isn't listed on line {line_id}")
            return c
        if p.mpn.strip():
            return next((c for c in cands if c["mpn"].lower() == p.mpn.strip().lower()), None)
        if not p.description.strip():
            raise ValueError("a part needs an MPN, a description or a part_id")
        return next((c for c in cands if not c["mpn"] and c["description"].lower() == p.description.strip().lower()), None)

    def pick(conn, line: dict, p: PickIn, who: str, approved: str) -> None:
        c = find_part(conn, line["id"], p)
        cid = c["id"] if c else store.create_candidate(conn, line["id"], {
            "mpn": p.mpn.strip(), "manufacturer": p.manufacturer, "description": p.description, "source": "bom"})
        if cid != line["picked_candidate_id"] and not approved:
            designs.check_pick(conn, line)
            if c and c["rejected"]:
                designs.check_rejection(conn, c)
        store.update_line(conn, line["id"], {"picked_candidate_id": cid, "picked_reason": p.reason, "picked_by": who})

    def done(conn, **extra) -> dict:
        cid = history.current_id(conn)
        return {"change_id": cid, **extra} if cid else {"note": "nothing changed", **extra}

    # ------------------------------------------------------------ reading

    @tool(read_only=True)
    def get_briefing() -> str:
        """The agent briefing: how the BOMs, picks, alternatives and orders work, and which part of it is your job.
        Read it before any work that involves parts."""
        return BRIEFING.read_text()

    @tool(read_only=True)
    def list_projects() -> Any:
        """Every project with its variants and which of them Lenny is building."""
        with reading() as conn:
            out = []
            for p in store.list_projects(conn):
                d = store.project_detail(conn, p["id"])
                out.append(_some({
                    "project_id": p["id"], "name": p["name"], "claude_project": p["claude_project"], "notes": p["notes"],
                    "source": p["source_url"], "lines": p["line_count"],
                    "variants": [_some({"name": v["name"], "notes": v["notes"], "building": v["build_qty"] if v["building"] else 0,
                                        "lines": len(v["lines"])}) for v in d["variants"]],
                }) | {"designs_may_start_without_asking": bool(p["design_ok"])})
            return out

    @tool(read_only=True)
    def get_bom(
        project: ProjectRef,
        variant: Annotated[str, Field(description="Only this variant's lines")] = "",
        since: Annotated[str, Field(description="Only lines changed on or after this UTC date or time, removed ones included")] = "",
        include_archived: bool = False,
    ) -> Any:
        """A project's BOM: each line's need, spec and current pick. Use get_line for one line's alternatives."""
        with reading() as conn:
            p = find_project(conn, project)
            d = store.project_detail(conn, p["id"], archived=include_archived or bool(since))
            lines = d["lines"]
            if variant:
                vid = variant_ids(d, [variant])[0]
                lines = [l for l in lines if vid in l["variant_ids"]]
            if since:
                changed = {int(r[0]) for r in conn.execute(
                    """SELECT DISTINCT c.row_id FROM changes c JOIN changesets s ON s.token = c.changeset
                        WHERE c.tbl = 'lines' AND s.at >= ?""", (since.replace("T", " ").rstrip("Z"),))}
                lines = [l for l in lines if l["id"] in changed]
            vs = {v["id"]: v for v in d["variants"]}
            return {
                "project_id": p["id"], "project": p["name"], "notes": p["notes"], "source": p["source_url"],
                "variants": [_some({"name": v["name"], "notes": v["notes"], "building": v["build_qty"] if v["building"] else 0})
                             for v in d["variants"]],
                "lines": [_line(conn, l, vs) for l in lines],
                "alternative_designs": [_design(x) for x in designs.list_designs(conn, p["id"])
                                        if x["status"] not in ("adopted", "dropped")],
                "open_questions": [_question(q) for q in questions.list_questions(conn, p["id"])],
                "recent_changes": [_change(s) for s in history.recent(conn, 5, project_id=p["id"])],
            }

    @tool(read_only=True)
    def get_line(line_id: int) -> Any:
        """One line in full: every alternative with its swap effort and prices, its designs, questions and history."""
        with reading() as conn:
            line = store.get_line(conn, line_id)
            d = store.project_detail(conn, line["project_id"], archived=True)
            full = next(l for l in d["lines"] if l["id"] == line_id)
            by_cand = offers.offers_by_candidate(conn, [c["id"] for c in full["candidates"]])
            pick_id = full["picked_candidate_id"]
            parts = []
            for c in full["candidates"]:
                stale = c["interchange"] and c["interchange_vs"] != pick_id
                parts.append(_part(c) | _some({
                    "effort": "is the pick" if c["id"] == pick_id else c["interchange"] or "not judged",
                    "effort_out_of_date": bool(stale) and c["id"] != pick_id, "effort_note": c["interchange_note"],
                    "evidence_url": c["interchange_url"], "notes": c["notes"], "url": c["url"], "found_by": c["source"],
                    "rejected": bool(c["rejected"]), "suggested_not_checked": bool(c["suggested"]),
                    "offers": [_some({
                        "offer_id": o["id"], "supplier": o["supplier"], "price_breaks": o["price_breaks"], "moq": o["moq"],
                        "stock": o["stock"], "ship_days": o["ship_days"], "url": o["url"], "match": o["match"],
                        "note": o["match_note"]}) for o in by_cand.get(c["id"], []) if o["match"] != "rejected"]}))
            return {
                "project": d["name"], **_line(conn, full, {v["id"]: v for v in d["variants"]}),
                "parts": parts,
                "alternative_designs": [_design(x) for x in designs.list_designs(conn, line["project_id"])
                                        if any(c["line_id"] == line_id for c in x["changes"])],
                "questions": [_question(q) for q in questions.list_questions(conn, line_id=line_id, open_only=False)],
                "history": [_change(s) for s in history.recent(conn, 10, line_id=line_id)],
            }

    @tool(read_only=True)
    def search_parts(query: Annotated[str, Field(min_length=2, description="Words from an MPN, maker, function or spec")]) -> Any:
        """Find a part across every project's lines and the inventory, for example to reuse one Lenny already has."""
        words = query.lower().split()

        def hit(*texts) -> bool:
            text = " ".join(t or "" for t in texts).lower()
            return all(w in text for w in words)

        with reading() as conn:
            lines = []
            for l in store.all_lines(conn):
                mine = [c for c in l["candidates"] if not c["rejected"]]
                about = (l["function"], l["spec"], l["refs"], l["project"])
                parts = [c for c in mine if hit(c["mpn"], c["manufacturer"], c["description"])]
                if parts or hit(*about, *(c["mpn"] for c in mine)):
                    lines.append(_some({
                        "line_id": l["id"], "project": l["project"], "function": l["function"], "spec": l["spec"],
                        "status": l["status"], "pick": worklist.part(next((c for c in mine if c["id"] == l["picked_candidate_id"]), None)),
                        "matching_parts": [_part(c) for c in parts[:8]]}))
            stock = [_some({"item_id": i["id"], "description": i["description"], "mpn": i["mpn"], "location": i["location"],
                            "notes": i["notes"]}) | {"qty": i["qty"]}
                     for i in store.list_inventory(conn) if hit(i["description"], i["mpn"], i["notes"], i["location"])]
            return {"lines": lines[:40], "more_lines": max(0, len(lines) - 40), "inventory": stock[:40]}

    @tool(read_only=True)
    def get_worklist(
        role: Annotated[Literal["design", "purchasing"], Field(description="design: your own project. purchasing: the purchasing project")],
        project: Annotated[str, Field(description="Required for design: your project")] = "",
    ) -> Any:
        """What is waiting for you. Check it when you start work that involves parts."""
        with reading() as conn:
            if role == "design":
                p = find_project(conn, project)
                w = worklist.for_design(conn, p["id"])
                return {
                    "questions_for_you": [_question(q) for q in w["questions"]],
                    "lines_without_a_pick": [{"line_id": l["id"], "function": l["function"], "spec": l["spec"]} for l in w["undecided"]],
                    "alternatives_worth_designing_in": [{
                        "line_id": s["item"]["line_id"], "function": s["item"]["function"], "pick": s["item"]["mpn"],
                        **_part(s["candidate"]), "effort": s["effort"], "what_changes": s["candidate"]["interchange_note"],
                        "saves_usd_on_the_current_order": s["saving"] if s["saving"] is not None else "the pick has no price yet",
                        "you_may_start": s["effort"] not in designs.ASK_FIRST or bool(p["design_ok"])} for s in w["worth_designing"]],
                    "alternative_designs": [_design(d, d["may_start"]) for d in w["designs"]],
                }
            w = worklist.for_purchasing(conn)

            def brief(l: dict) -> dict:
                picked = next((c for c in l["candidates"] if c["id"] == l["picked_candidate_id"]), None)
                return _some({"line_id": l["id"], "project": l["project"], "function": l["function"],
                              "pick": worklist.part(picked) or "none yet", "needed_for_a_build": l["id"] in w["needed"]})
            return {
                "questions_for_you": [_question(q) for q in w["questions"]],
                "picks_to_source": [brief(l) for l in w["to_source"][:MAX_LIST]],
                "picks_to_source_total": len(w["to_source"]),
                "alternatives_to_judge": [{**brief(j["line"]), "not_judged": len(j["candidates"]), "out_of_date": j["stale"]}
                                          for j in w["to_judge"][:MAX_LIST]],
                "alternatives_to_judge_total": len(w["to_judge"]),
                "orders_on_the_way": [_order(o) for o in w["orders"]],
            }

    @tool(read_only=True)
    def price_order(
        project: Annotated[str, Field(description="With variants: price these instead of what Lenny is building")] = "",
        variants: Annotated[dict[str, int], Field(description="What-if: variant name to how many, e.g. {'VFD': 1}")] = {},
        need_by: Annotated[str, Field(description="Date like 2027-01-15; leaves out offers that ship too slowly")] = "",
    ) -> Any:
        """The cheapest order for what Lenny is building, shipping included, or a what-if for any variant.
        It only calculates; nothing is bought."""
        with reading() as conn:
            build = None
            if variants:
                d = store.project_detail(conn, find_project(conn, project)["id"])
                build = dict(zip(variant_ids(d, variants), variants.values()))
            p = pricing.propose(conn, date.fromisoformat(need_by) if need_by else None, build=build)
            return {
                "total_usd": round(p.total, 2), "parts": round(p.parts, 2), "shipping": round(p.shipping, 2),
                "tariff": round(p.tariff, 2), "lines_priced": p.lines_priced, "lines_to_buy": p.lines_total,
                "alternative_designs_used": [d["name"] for d in p.designs], "designs_save": round(p.design_saving, 2),
                "orders": [{"supplier": c["supplier"]["name"], "subtotal": round(c["subtotal"], 2), "shipping": c["shipping"],
                            "lines": [_some({
                                "line_id": r["item"]["line_id"], "project": r["item"]["project"], "function": r["item"]["function"],
                                "part_id": r["option"].candidate["id"], "part": worklist.part(r["option"].candidate),
                                "buy": r["option"].qty, "unit_price": r["option"].unit, "cost": round(r["option"].cost, 2),
                                "url": r["option"].offer["url"], "swap": r["option"].swap and r["option"].level,
                                "not_judged": r["option"].unjudged, "high_risk": r["option"].high_risk,
                                "design": r["item"]["design"]}) for r in c["rows"]]} for c in p.carts],
                "no_price_yet": [{"line_id": i["line_id"], "project": i["project"], "function": i["function"]} for i in p.unpriced],
                "too_slow": [{"line_id": i["line_id"], "function": i["function"]} for i in p.too_slow],
            }

    # ------------------------------------------------------------ writing

    @tool()
    def save_project(
        project: Annotated[str, Field(description="An existing project's name or id, or the name of a new one")],
        who: Who, reason: Reason,
        create: Annotated[bool, Field(description="Must be true to make a new project")] = False,
        new_name: str | None = None, notes: str | None = None,
        source_url: Annotated[str | None, Field(description="The repo or design doc")] = None,
        claude_project: Annotated[str | None, Field(description="The Claude project that designs it")] = None,
        variants: Annotated[list[VariantIn], Field(description="Variants to add or edit; the others stay as they are")] = [],
    ) -> Any:
        """Create or edit a project and its variants (versions of the product, such as VFD and OLED)."""
        with writing(who, reason) as conn:
            pid = store.create_project(conn, project) if create else find_project(conn, project)["id"]
            fields = {"name": new_name, "notes": notes, "source_url": source_url, "claude_project": claude_project}
            store.update_project(conn, pid, {k: v for k, v in fields.items() if v is not None})
            have = {v["name"].lower(): v["id"] for v in store.project_detail(conn, pid)["variants"]}
            for v in variants:
                vid = have.get(v.name.lower()) or store.create_variant(conn, pid, v.name)
                vf = {"name": v.new_name, "notes": v.notes, "building": v.build, "build_qty": v.how_many}
                store.update_variant(conn, vid, {k: x for k, x in vf.items() if x is not None})
            return done(conn, project_id=pid)

    @tool()
    def save_lines(
        project: ProjectRef, lines: Annotated[list[LineIn], Field(min_length=1, max_length=200)],
        who: Who, reason: Reason,
        preview: Annotated[bool, Field(description="Show what would change and save nothing")] = False,
        approved_by_lenny: Approved = "",
    ) -> Any:
        """Add, edit or remove BOM lines in bulk, picks included. Lines and fields you leave out stay as they are.
        It saves all of them or none. Lines have no supplier: the order proposal decides where to buy."""
        result: dict = {}
        try:
            with writing(who, reason, approved_by_lenny) as conn:
                p = find_project(conn, project)
                detail = store.project_detail(conn, p["id"], archived=True)
                by_id = {l["id"]: l for l in detail["lines"]}
                by_key = {l["key"]: l for l in detail["lines"] if l["key"]}
                todo, seen = [], set()
                for i, l in enumerate(lines, 1):
                    old = by_id.get(l.line_id) if l.line_id is not None else by_key.get((l.key or "").strip())
                    if l.line_id is not None and not old:
                        raise ValueError(f"line {l.line_id} isn't in {p['name']}")
                    name = old["id"] if old else (l.key or "").strip() or f"new {i}"
                    if name in seen:
                        raise ValueError(f"line {name} is in the list twice")
                    seen.add(name)
                    if old:
                        check_rev(conn, old, l.rev)
                    elif not l.function:
                        raise ValueError(f"line {i} in your list is new, so it needs a function")
                    todo.append((l, old))
                saved = []
                for l, old in todo:
                    f = {k: v for k, v in l.model_dump(exclude={"line_id", "rev", "variants", "variant_qty", "pick"}).items()
                         if v is not None}
                    if old:
                        lid = old["id"]
                        if l.pinned is not None and l.pinned != bool(old["pinned"]) and not approved_by_lenny:
                            designs.check_pin(conn, old)
                        store.update_line(conn, lid, f)
                    else:
                        lid = store.create_line(conn, p["id"], f, [v["id"] for v in detail["variants"]] if l.variants is None else [])
                    if l.variants is not None:
                        want = set(variant_ids(detail, l.variants))
                        has = set(old["variant_ids"]) if old else set()
                        for vid in want - has:
                            store.set_variant_line(conn, vid, lid)
                        for vid in has - want:
                            store.remove_variant_line(conn, vid, lid)
                    for vname, q in (l.variant_qty or {}).items():
                        store.set_variant_line(conn, variant_ids(detail, [vname])[0], lid, q)
                    if l.pick:
                        pick(conn, store.get_line(conn, lid), l.pick, who, approved_by_lenny)
                    saved.append(_some({"line_id": lid, "key": store.get_line(conn, lid)["key"]}) | {"rev": history.rev(conn, lid)})
                result = done(conn, lines=saved)
                if preview:
                    now = conn.execute("SELECT token FROM temp.ctx").fetchone()[0]
                    result = {"preview": "nothing was saved", "would_change": _change({
                        "id": None, "at": "", "actor": who, "reason": reason, "approval": "", "undone_by": None,
                        "changes": history.detail(conn, now)})["what"] if result.get("change_id") else []}
                    raise Preview
        except Preview:
            pass
        else:
            wake_worker()
        return result

    @tool()
    def set_pick(
        line_id: int, rev: Annotated[int, Field(description="The rev you read")],
        part: Annotated[PartIn | None, Field(description="The part, listed on the line already or not. null: undecided")],
        who: Who, reason: Annotated[str, Field(min_length=3, description="Why this part, e.g. '1 A, already in the wall bin'")],
        approved_by_lenny: Approved = "",
    ) -> Any:
        """Change the part the design uses right now for one of your own project's lines. The old pick stays listed as an
        alternative, and swap efforts judged against it become out of date."""
        with writing(who, reason, approved_by_lenny) as conn:
            line = store.get_line(conn, line_id)
            check_rev(conn, line, rev)
            if part is None:
                if not approved_by_lenny:
                    designs.check_pick(conn, line)
                store.update_line(conn, line_id, {"picked_candidate_id": None, "picked_reason": reason, "picked_by": who})
            else:
                pick(conn, line, PickIn(**part.model_dump(), reason=reason), who, approved_by_lenny)
            out = done(conn, line_id=line_id, rev=history.rev(conn, line_id))
        wake_worker()
        return out

    @tool()
    def save_design(
        who: Who, reason: Reason,
        design_id: Annotated[int | None, Field(description="The design to update; leave out to record a new one")] = None,
        project: Annotated[str, Field(description="Required for a new design")] = "",
        name: str | None = None,
        summary: Annotated[str | None, Field(description="What changes and what it gains")] = None,
        effort: Literal["small", "board", "redesign"] | None = None,
        status: Annotated[Literal["wanted", "in progress", "ready", "adopted", "dropped"] | None, Field(description=(
            "ready: someone could order and build from it. adopted: it becomes the project's design, and its swaps become picks"))] = None,
        link: Annotated[str | None, Field(description="The work itself: a commit, doc or schematic. Required for ready")] = None,
        changes: Annotated[list[ChangeIn] | None, Field(description="Every line it changes; replaces the earlier list")] = None,
        approved_by_lenny: Approved = "",
    ) -> Any:
        """Record an alternative design: the work that makes a harder alternative usable. Once it is ready, orders may use it.
        Board changes and redesigns wait for Lenny's yes unless the project is switched to go ahead."""
        with writing(who, reason, approved_by_lenny) as conn:
            f = {"name": name, "summary": summary, "effort": effort, "link": link}
            f = {k: v for k, v in f.items() if v is not None}
            if design_id is None:
                design_id = designs.create_design(conn, find_project(conn, project)["id"], f)
                f = {}
            if changes is not None:
                designs.set_changes(conn, design_id, [
                    {"line_id": c.line_id, "action": c.action, "candidate_id": c.part_id, "qty": c.qty, "note": c.note} for c in changes])
            if status is not None:
                f["status"] = status
            designs.update_design(conn, design_id, f, by_lenny=bool(approved_by_lenny), who=who)
            d = designs.get_design(conn, design_id)
            return done(conn, design=_design(d, designs.may_start(conn, d)))

    @tool()
    def save_alternatives(
        line_id: int, alternatives: Annotated[list[AlternativeIn], Field(max_length=60)], who: Who, reason: Reason,
        finished_sourcing: Annotated[bool, Field(description=(
            "true once you have searched widely for this pick: takes the line off the sourcing list until the pick changes"))] = False,
        approved_by_lenny: Approved = "",
    ) -> Any:
        """Add or update other parts that could do a line's job, with their swap effort against the current pick, evidence and
        prices. It never changes the pick. A part already listed is updated, not added twice."""
        with writing(who, reason, approved_by_lenny) as conn:
            line = store.get_line(conn, line_id)
            saved = []
            for a in alternatives:
                c = find_part(conn, line_id, a)
                f = {"interchange_note": a.effort_note, "interchange_url": a.evidence_url, "url": a.url, "notes": a.notes,
                     "rejected": a.rejected}
                f = {k: v for k, v in f.items() if v is not None}
                if c is None:
                    c = store.get_candidate(conn, store.create_candidate(conn, line_id, {
                        "mpn": a.mpn.strip(), "manufacturer": a.manufacturer, "description": a.description, "source": "claude"}))
                else:
                    f |= {k: v for k, v in (("manufacturer", a.manufacturer), ("description", a.description)) if v}
                is_pick = c["id"] == line["picked_candidate_id"]
                if a.rejected is not None and a.rejected != bool(c["rejected"]):
                    if a.rejected and is_pick:
                        raise ValueError(f"part {c['id']} is the pick; leave a question for the design project instead")
                    if not approved_by_lenny:
                        designs.check_rejection(conn, c)
                if a.effort is not None and not is_pick:
                    if not line["picked_candidate_id"]:
                        raise ValueError("this line has no pick to judge against; add the parts without an effort")
                    f["interchange"] = a.effort
                    f["suggested"] = False  # someone has looked at it now
                store.update_candidate(conn, c["id"], f)
                for o in a.offers:
                    s = offers.supplier_by_name(conn, o.supplier)
                    if not s:
                        if o.shipping is None:
                            known = ", ".join(x["name"] for x in offers.list_suppliers(conn))
                            raise ValueError(f"the app doesn't know the supplier “{o.supplier}” yet: pass its shipping cost "
                                             f"to add it. Known: {known}")
                        root = urlsplit(o.url)
                        s = {"id": offers.create_supplier(conn, {
                            "name": o.supplier, "shipping_flat": o.shipping, "ship_days": o.ship_days or 14,
                            "url": f"{root.scheme}://{root.netloc}" if root.netloc else "", "notes": f"Added by {who}"})}
                    for old in offers.offers_by_candidate(conn, [c["id"]]).get(c["id"], []):
                        if old["supplier_id"] == s["id"] and old["source"] == "manual" and old["url"] == o.url:
                            offers.delete_offer(conn, old["id"])  # a newer price for the same listing
                    offers.create_offer(conn, c["id"], s["id"], {
                        "price_breaks": [list(b) for b in o.price_breaks], "url": o.url, "moq": o.moq, "multiple": o.multiple,
                        "stock": o.stock, "ship_days": o.ship_days, "match": "exact", "source": "manual",
                        "match_note": f"{o.note} Entered by {who}.".strip()})
                saved.append({"part_id": c["id"], "part": worklist.part(store.get_candidate(conn, c["id"]))})
            if finished_sourcing:
                store.update_line(conn, line_id, {"sourced_for": line["picked_candidate_id"],
                                                  "sourced_at": date.today().isoformat()})
            return done(conn, parts=saved)

    @tool()
    def record_order(
        who: Who, reason: Reason,
        order_id: Annotated[int | None, Field(description="An order to update; leave out to record a new one")] = None,
        supplier: str | None = None,
        reference: Annotated[str | None, Field(description="The supplier's order number")] = None,
        url: str | None = None, items: list[OrderItemIn] = [],
        shipping: float | None = None, tariff: float | None = None,
        ordered_on: Annotated[str | None, Field(description="Date like 2027-01-15; today if left out")] = None,
        status: Annotated[Literal["placed", "arrived", "cancelled"] | None, Field(description=(
            "arrived puts its parts into the inventory"))] = None,
        notes: str | None = None,
    ) -> Any:
        """Record an order Lenny has placed, or that one arrived. This buys nothing: only Lenny buys."""
        with writing(who, reason) as conn:
            f = {"supplier": supplier, "reference": reference, "url": url, "shipping": shipping, "tariff": tariff,
                 "notes": notes, "ordered_at": date.fromisoformat(ordered_on).isoformat() if ordered_on else None}
            f = {k: v for k, v in f.items() if v is not None}
            if order_id is None:
                order_id = orders.create_order(conn, f, [
                    {**i.model_dump(exclude={"part_id"}), "candidate_id": i.part_id} for i in items])
                f = {}
            elif items:
                raise ValueError("an order's items can't be edited; undo the change that recorded it and record it again")
            orders.update_order(conn, order_id, f | ({"status": status} if status else {}))
            return done(conn, order=_order(orders.get_order(conn, order_id)))

    @tool()
    def save_inventory(items: Annotated[list[StockIn], Field(min_length=1, max_length=200)], who: Who, reason: Reason) -> Any:
        """Record parts on hand, shared by every project. Parts with an MPN are matched to lines by it."""
        with writing(who, reason) as conn:
            ids = []
            for i in items:
                f = {k: v for k, v in i.model_dump(exclude={"item_id", "remove"}).items() if v is not None}
                if i.item_id is None:
                    ids.append(store.create_inventory(conn, {"description": i.mpn or "", **f}))
                elif i.remove:
                    store.delete_inventory(conn, i.item_id)
                else:
                    store.update_inventory(conn, i.item_id, f)
                    ids.append(i.item_id)
            return done(conn, item_ids=ids)

    @tool()
    def save_question(
        who: Who,
        question_id: Annotated[int | None, Field(description="To answer or pass on a question; leave out to ask one")] = None,
        project: Annotated[str, Field(description="Required to ask")] = "", line_id: int | None = None,
        question: str = "",
        for_whom: Annotated[Literal["design", "purchasing", "lenny"] | None, Field(description=(
            "Who should answer: the design project, purchasing, or Lenny. With question_id, passes it on"))] = None,
        working_assumption: Annotated[str, Field(description="What you are doing until it is answered")] = "",
        answer: str = "", evidence: Annotated[str, Field(description="A link behind the answer")] = "",
        approved_by_lenny: Approved = "",
    ) -> Any:
        """Ask a question about a line or project, or answer one. Say what you assume meanwhile, and carry on working."""
        with writing(who, "Answered a question" if answer else "Asked a question", approved_by_lenny) as conn:
            if question_id is None:
                if not for_whom:
                    raise ValueError("say who the question is for: design, purchasing or lenny")
                if line_id and not project:
                    project = str(store.get_line(conn, line_id)["project_id"])
                question_id = questions.ask(conn, find_project(conn, project)["id"], question, for_whom, line_id,
                                            working_assumption, who)
            elif answer:
                questions.answer(conn, question_id, answer, who, evidence, by_lenny=bool(approved_by_lenny))
            elif for_whom:
                questions.pass_on(conn, question_id, for_whom)
            else:
                raise ValueError("give an answer, or for_whom to pass the question on")
            return done(conn, question_id=question_id)

    @tool()
    def undo_change(
        change_id: Annotated[int, Field(description="From a save's answer, get_bom's recent_changes or get_line's history")],
        who: Who, reason: Reason, approved_by_lenny: Approved = "",
    ) -> Any:
        """Reverse one change completely. Refused if something it touched has changed since. Undoing an undo redoes it."""
        with writing(who, reason, approved_by_lenny) as conn:
            if history.get(conn, change_id)["kind"] == "web" and not approved_by_lenny:
                raise ValueError("Lenny made that change by hand on the site; leave a question instead")
            return {"undone": change_id, "change_id": history.undo(conn, change_id, who, "claude", reason, approved_by_lenny)}

    return server


def asgi(server: MCPServer, public_url: str):
    host = urlsplit(public_url).netloc
    return server.streamable_http_app(
        json_response=True, stateless_http=True,
        transport_security=TransportSecuritySettings(allowed_hosts=[host], allowed_origins=[public_url, "https://claude.ai"]))
