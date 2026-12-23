"""What is waiting for a design project, or for purchasing."""

from __future__ import annotations

from . import designs, orders, pricing, questions, store


def part(c: dict | None) -> str:
    return " ".join(x for x in ((c["mpn"] or c["description"]), c["manufacturer"] if c["mpn"] else "") if x) if c else ""


def for_design(conn, project_id: int) -> dict:
    detail = store.project_detail(conn, project_id)
    ds = designs.list_designs(conn, project_id)
    covered = {c["candidate_id"] for d in ds if d["status"] != "dropped" for c in d["changes"]}
    worth = [s for s in pricing.savings(conn) if s["item"]["project_id"] == project_id
             and s["candidate"]["id"] not in covered and (s["saving"] is None or s["saving"] > 0)]
    return {
        "questions": questions.list_questions(conn, project_id, for_whom="design"),
        "undecided": [l for l in detail["lines"] if not l["picked_candidate_id"] and l["status"] == "order"],
        "worth_designing": worth,
        "designs": [{**d, "may_start": designs.may_start(conn, d)} for d in ds
                    if d["status"] in ("wanted", "in progress", "ready")],
    }


def for_purchasing(conn) -> dict:
    to_source, to_judge = [], []
    need = {i["line_id"] for i in store.demand(conn)["items"] if i["to_buy"] > 0}
    for line in store.all_lines(conn):
        if line["status"] != "order":
            continue
        pick = line["picked_candidate_id"]
        others = [c for c in line["candidates"] if not c["rejected"] and c["id"] != pick]
        if not line["pinned"] and line["sourced_at"] is None or (pick and line["sourced_for"] != pick and not line["pinned"]):
            to_source.append(line)
        unjudged = [c for c in others if pricing.level(c, pick) == ""]
        if pick and unjudged and not line["pinned"]:
            to_judge.append({"line": line, "candidates": unjudged,
                             "stale": sum(1 for c in unjudged if c["interchange"])})
    # Lines something is waiting to be built with come first.
    to_source.sort(key=lambda l: l["id"] not in need)
    to_judge.sort(key=lambda j: j["line"]["id"] not in need)
    return {
        "questions": questions.list_questions(conn, for_whom="purchasing"),
        "to_source": to_source, "to_judge": to_judge, "needed": need,
        "orders": orders.list_orders(conn, "placed"),
    }
