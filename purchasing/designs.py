"""Alternative designs: finished work that makes a harder alternative usable.

A design is a set of line changes (swap a part, add a line, remove a line) plus
a link to the work. Once it is ready the order proposal can use it like a
drop-in, and adopting it makes it the project's design: its swaps become picks.
"""

from __future__ import annotations

from . import history, store

EFFORTS = ("small", "board", "redesign")
STATUSES = ("wanted", "in progress", "ready", "adopted", "dropped")
FIELDS = ("name", "summary", "effort", "status", "approved", "link")
ASK_FIRST = ("board", "redesign")


class NeedsApproval(ValueError):
    pass


def _full(conn, row) -> dict:
    d = dict(row)
    d["changes"] = [dict(r) for r in conn.execute(
        """SELECT dc.*, l.function, c.mpn, c.manufacturer, c.description
             FROM design_changes dc JOIN lines l ON l.id = dc.line_id
             LEFT JOIN candidates c ON c.id = dc.candidate_id
            WHERE dc.design_id = ? ORDER BY dc.id""", (d["id"],))]
    return d


def list_designs(conn, project_id: int | None = None) -> list[dict]:
    return [_full(conn, r) for r in conn.execute(
        """SELECT d.*, p.name AS project, p.design_ok FROM designs d JOIN projects p ON p.id = d.project_id
            WHERE ? IS NULL OR d.project_id = ? ORDER BY d.status IN ('adopted', 'dropped'), d.id""",
        (project_id, project_id))]


def get_design(conn, design_id: int) -> dict:
    return _full(conn, store._row(
        conn.execute("SELECT * FROM designs WHERE id = ?", (design_id,)).fetchone(), f"design {design_id}"))


def ready(conn) -> list[dict]:
    return [d for d in list_designs(conn) if d["status"] == "ready"]


def may_start(conn, design: dict) -> bool:
    """May a Claude work on this without Lenny's yes? Small changes always;
    the rest when Lenny approved it, or switched the project to go ahead."""
    return (design["effort"] not in ASK_FIRST or bool(design["approved"])
            or bool(store.get_project(conn, design["project_id"])["design_ok"]))


def create_design(conn, project_id: int, data: dict) -> int:
    store.get_project(conn, project_id)
    f = _checked(data)
    if not f.get("name") or "effort" not in f:
        raise ValueError("an alternative design needs a name and an effort (small, board or redesign)")
    f.pop("status", None)
    with conn:
        cur = conn.execute(
            f"INSERT INTO designs (project_id, {', '.join(f)}) VALUES (?{', ?' * len(f)})",
            (project_id, *f.values()))
    return cur.lastrowid


def _checked(data: dict) -> dict:
    f = {k: v for k, v in data.items() if k in FIELDS and v is not None}
    if "name" in f:
        f["name"] = f["name"].strip()
    if f.get("effort", "small") not in EFFORTS:
        raise ValueError(f"effort must be one of {EFFORTS}")
    if f.get("status", "ready") not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}")
    if "approved" in f:
        f["approved"] = 1 if f["approved"] else 0
    return f


def set_changes(conn, design_id: int, changes: list[dict]) -> None:
    """Replace a design's line changes."""
    d = get_design(conn, design_id)
    if d["status"] == "adopted":
        raise ValueError("this design is already adopted; change the lines themselves")
    seen = set()
    rows = []
    for c in changes:
        line = store.get_line(conn, c["line_id"])
        if line["project_id"] != d["project_id"]:
            raise ValueError(f"line {line['id']} belongs to another project")
        if line["id"] in seen:
            raise ValueError(f"line {line['id']} is changed twice; use one change per line")
        seen.add(line["id"])
        cid = c.get("candidate_id") if c["action"] == "swap" else None
        if c["action"] == "swap":
            if not cid:
                raise ValueError(f"swapping a part on line {line['id']} needs the part to use")
            if store.get_candidate(conn, cid)["line_id"] != line["id"]:
                raise ValueError(f"part {cid} isn't an alternative of line {line['id']}")
        rows.append((design_id, line["id"], c["action"], cid, c.get("qty"), c.get("note") or ""))
    with conn:
        conn.execute("DELETE FROM design_changes WHERE design_id = ?", (design_id,))
        conn.executemany(
            "INSERT INTO design_changes (design_id, line_id, action, candidate_id, qty, note)"
            " VALUES (?, ?, ?, ?, ?, ?)", rows)


def update_design(conn, design_id: int, data: dict, by_lenny: bool = False, who: str = "") -> None:
    """Edit a design or move it along. by_lenny: Lenny is doing it or said yes."""
    d = get_design(conn, design_id)
    f = _checked(data)
    if by_lenny and "approved" not in f and f.get("status") in ("in progress", "ready", "adopted"):
        f["approved"] = 1
    after = {**d, **f}
    status = f.get("status")
    if after["effort"] == "small" and d["effort"] in ASK_FIRST and not by_lenny and not may_start(conn, d):
        raise NeedsApproval(f"“{d['name']}” was recorded as a {d['effort']}; only Lenny can call it a small change.")
    if status in ("in progress", "ready", "adopted") and not may_start(conn, after):
        raise NeedsApproval(
            f"“{d['name']}” is a {'board change' if after['effort'] == 'board' else 'redesign'}, and this project "
            "is set to ask Lenny first. Leave it as wanted: Lenny can approve it on the project's page, or tell you to go ahead.")
    if status in ("ready", "adopted"):
        if not d["changes"]:
            raise ValueError("list the line changes before marking a design ready")
        if not after["link"].strip():
            raise ValueError("a ready design needs a link to the work (a commit, a doc, a schematic)")
    if status == "adopted" and d["status"] != "adopted":
        _adopt(conn, d, by_lenny, who)
    if f:
        with conn:
            conn.execute(f"UPDATE designs SET {', '.join(f'{k} = ?' for k in f)} WHERE id = ?",
                         (*f.values(), design_id))


def _adopt(conn, d: dict, by_lenny: bool, who: str) -> None:
    lines = {c["line_id"]: store.get_line(conn, c["line_id"]) for c in d["changes"]}
    if not by_lenny:
        for c in d["changes"]:
            if c["action"] == "swap":
                check_pick(conn, lines[c["line_id"]])
    touched = [c["line_id"] for c in d["changes"] if c["action"] != "add"]
    variants = [r[0] for r in conn.execute(
        f"SELECT DISTINCT variant_id FROM variant_lines WHERE line_id IN ({', '.join('?' * len(touched))})", touched)]
    for c in d["changes"]:
        lid = c["line_id"]
        if c["action"] == "swap":
            data = {"picked_candidate_id": c["candidate_id"], "picked_by": who,
                    "picked_reason": f"Alternative design: {d['name']}"}
            if lines[lid]["status"] == "have" and c["candidate_id"] != lines[lid]["picked_candidate_id"]:
                data["status"] = "order"
            store.update_line(conn, lid, data)
            if c["qty"] is not None:
                store.update_line(conn, lid, {"qty": c["qty"]})
                with conn:
                    conn.execute("UPDATE variant_lines SET qty = NULL WHERE line_id = ? AND qty IS NOT NULL", (lid,))
        elif c["action"] == "add":
            for vid in variants:
                store.set_variant_line(conn, vid, lid, c["qty"])
        else:
            store.update_line(conn, lid, {"archived": True})


def delete_design(conn, design_id: int) -> None:
    get_design(conn, design_id)
    with conn:
        conn.execute("DELETE FROM designs WHERE id = ?", (design_id,))


# ---------------------------------------------------------------- Lenny's choices


def check_pick(conn, line: dict) -> None:
    if line["picked_candidate_id"] and history.set_by_hand(
            conn, "lines", line["id"], "picked_candidate_id",
            line["picked_by"] == "you"):
        raise NeedsApproval(f"Lenny picked the part on “{line['function']}” by hand. Leave a question on the "
                            "line instead, or pass Lenny's own words in approved_by_lenny if you have a yes.")


def check_pin(conn, line: dict) -> None:
    if history.set_by_hand(conn, "lines", line["id"], "pinned", line["pinned"]):
        raise NeedsApproval(f"Lenny set the pin on “{line['function']}” by hand. Leave a question on the line instead.")


def check_rejection(conn, cand: dict) -> None:
    if history.set_by_hand(conn, "candidates", cand["id"], "rejected", cand["rejected"]):
        raise NeedsApproval(f"Lenny decided whether {cand['mpn'] or cand['description']} is rejected. "
                            "Leave a question on the line instead.")
