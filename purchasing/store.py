"""Read and write BOM data. Every function takes an open connection."""

from __future__ import annotations

import sqlite3
from typing import Any, Iterable

LINE_FIELDS = (
    "category",
    "function",
    "spec",
    "qty",
    "notes",
    "status",
    "pinned",
    "footprint_free",
    "position",
    "search",
    "picked_candidate_id",
    "picked_reason",
    "picked_by",
)
PROJECT_FIELDS = ("name", "notes", "source_url")
VARIANT_FIELDS = ("name", "notes", "build_qty", "building", "position")
INVENTORY_FIELDS = ("description", "mpn", "qty", "location", "notes")
CANDIDATE_FIELDS = (
    "mpn", "manufacturer", "description", "supplier_hint", "url", "notes", "source", "rejected",
    "suggested",
    "interchange",
    "interchange_note",
    "interchange_url",
    "interchange_vs",
)
# How hard an alternative is to swap in for the picked part. drop-in: no change;
# small: same board, a value, setting or firmware changes; board: footprint,
# pinout or part count changes; redesign: more than that; '': not judged.
INTERCHANGE = ("drop-in", "small", "board", "redesign", "")
STATUSES = ("order", "have", "skip")


class NotFound(LookupError):
    pass


def _row(row: sqlite3.Row | None, what: str) -> dict[str, Any]:
    if row is None:
        raise NotFound(what)
    return dict(row)


def _update(conn, table: str, allowed: Iterable[str], row_id: int, data: dict) -> None:
    fields = {k: v for k, v in data.items() if k in allowed}
    if not fields:
        return
    if "status" in fields and fields["status"] not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}")
    for flag in ("pinned", "footprint_free", "building", "rejected", "suggested"):
        if flag in fields:
            fields[flag] = 1 if fields[flag] else 0
    sets = ", ".join(f"{k} = ?" for k in fields)
    with conn:
        cur = conn.execute(
            f"UPDATE {table} SET {sets} WHERE id = ?", (*fields.values(), row_id)
        )
    if cur.rowcount == 0:
        raise NotFound(f"{table} {row_id}")


# ---------------------------------------------------------------- projects


def list_projects(conn) -> list[dict]:
    rows = conn.execute(
        """
        SELECT p.*,
               (SELECT COUNT(*) FROM lines l WHERE l.project_id = p.id) AS line_count,
               (SELECT COUNT(*) FROM variants v WHERE v.project_id = p.id) AS variant_count,
               (SELECT COUNT(*) FROM variants v
                 WHERE v.project_id = p.id AND v.building) AS building_count
          FROM projects p ORDER BY p.name COLLATE NOCASE
        """
    ).fetchall()
    return [dict(r) for r in rows]


def create_project(conn, name: str, notes: str = "", source_url: str = "") -> int:
    name = name.strip()
    if not name:
        raise ValueError("project name is required")
    with conn:
        cur = conn.execute(
            "INSERT INTO projects (name, notes, source_url) VALUES (?, ?, ?)",
            (name, notes, source_url),
        )
    return cur.lastrowid


def get_project(conn, project_id: int) -> dict:
    return _row(
        conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone(),
        f"project {project_id}",
    )


def find_project(conn, name: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM projects WHERE name = ? COLLATE NOCASE", (name,)
    ).fetchone()
    return dict(row) if row else None


def update_project(conn, project_id: int, data: dict) -> None:
    _update(conn, "projects", PROJECT_FIELDS, project_id, data)


def delete_project(conn, project_id: int) -> None:
    with conn:
        cur = conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
    if cur.rowcount == 0:
        raise NotFound(f"project {project_id}")


def project_detail(conn, project_id: int) -> dict:
    """A project with its lines and variants, each variant listing its lines."""
    project = get_project(conn, project_id)
    lines = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM lines WHERE project_id = ? ORDER BY position, id",
            (project_id,),
        )
    ]
    variants = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM variants WHERE project_id = ? ORDER BY position, id",
            (project_id,),
        )
    ]
    members = conn.execute(
        """
        SELECT vl.variant_id, vl.line_id, vl.qty
          FROM variant_lines vl JOIN variants v ON v.id = vl.variant_id
         WHERE v.project_id = ?
        """,
        (project_id,),
    ).fetchall()
    by_variant: dict[int, dict[int, float | None]] = {v["id"]: {} for v in variants}
    for m in members:
        by_variant[m["variant_id"]][m["line_id"]] = m["qty"]
    for v in variants:
        v["lines"] = [
            {"line_id": lid, "qty": q} for lid, q in sorted(by_variant[v["id"]].items())
        ]
    cands: dict[int, list[dict]] = {l["id"]: [] for l in lines}
    for c in conn.execute(
        """SELECT c.* FROM candidates c JOIN lines l ON l.id = c.line_id
            WHERE l.project_id = ? ORDER BY c.rejected, c.suggested, c.rank, c.id""",
        (project_id,),
    ):
        cands[c["line_id"]].append(dict(c))
    for line in lines:
        line["candidates"] = cands[line["id"]]
        top = _top(line, line["candidates"])
        line["mpn"] = top["mpn"] if top else ""
        line["manufacturer"] = top["manufacturer"] if top else ""
        line["variant_ids"] = [
            v["id"] for v in variants if line["id"] in by_variant[v["id"]]
        ]
    project["lines"] = lines
    project["variants"] = variants
    return project


def all_lines(conn) -> list[dict]:
    """Every line of every project, with its project, candidates and which of
    its project's variants use it."""
    out = []
    for proj in list_projects(conn):
        detail = project_detail(conn, proj["id"])
        for line in detail["lines"]:
            line["project"] = detail["name"]
            line["variants"] = [
                {"id": v["id"], "name": v["name"], "used": v["id"] in line["variant_ids"],
                 "building": bool(v["building"])}
                for v in detail["variants"]
            ]
            out.append(line)
    return out


# ---------------------------------------------------------------- lines


def create_line(conn, project_id: int, data: dict, variant_ids: Iterable[int] | None = None) -> int:
    """Add a line. `mpn`/`manufacturer` become its first candidate, and
    `candidates` (a list of candidate dicts) are added after it, in order."""
    get_project(conn, project_id)
    fields = {k: v for k, v in data.items() if k in LINE_FIELDS}
    cands = list(data.get("candidates") or [])
    if data.get("mpn") or data.get("manufacturer"):
        cands.insert(0, {"mpn": data.get("mpn", ""), "manufacturer": data.get("manufacturer", ""),
                         "source": "bom"})
    if not str(fields.get("function", "")).strip():
        raise ValueError("a line needs a function (what the part is for)")
    if fields.get("status", "order") not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}")
    for flag in ("pinned", "footprint_free"):
        if flag in fields:
            fields[flag] = 1 if fields[flag] else 0
    if "position" not in fields:
        fields["position"] = conn.execute(
            "SELECT COALESCE(MAX(position), 0) + 1 FROM lines WHERE project_id = ?",
            (project_id,),
        ).fetchone()[0]
    cols = ", ".join(["project_id", *fields])
    marks = ", ".join("?" * (len(fields) + 1))
    with conn:
        cur = conn.execute(
            f"INSERT INTO lines ({cols}) VALUES ({marks})", (project_id, *fields.values())
        )
        line_id = cur.lastrowid
        for vid in variant_ids or ():
            _check_same_project(conn, vid, line_id)
            conn.execute(
                "INSERT OR IGNORE INTO variant_lines (variant_id, line_id) VALUES (?, ?)",
                (vid, line_id),
            )
    picked = None
    for i, c in enumerate(cands):
        cid = create_candidate(conn, line_id, c)
        if c.get("picked") or (i == 0 and c.get("source") == "bom" and picked is None):
            picked = cid
    if picked:
        with conn:
            conn.execute(
                "UPDATE lines SET picked_candidate_id = ?, picked_by = ?, picked_at = CURRENT_TIMESTAMP"
                " WHERE id = ?", (picked, data.get("picked_by") or "BOM", line_id))
    return line_id


def get_line(conn, line_id: int) -> dict:
    return _row(
        conn.execute("SELECT * FROM lines WHERE id = ?", (line_id,)).fetchone(),
        f"line {line_id}",
    )


def update_line(conn, line_id: int, data: dict) -> None:
    data = dict(data)
    if "picked_candidate_id" in data:
        cid = data["picked_candidate_id"] or None
        if cid is not None and get_candidate(conn, cid)["line_id"] != line_id:
            raise ValueError(f"candidate {cid} isn't an alternative of line {line_id}")
        data["picked_candidate_id"] = cid
        with conn:
            conn.execute("UPDATE lines SET picked_at = CURRENT_TIMESTAMP WHERE id = ?", (line_id,))
            if cid is not None:  # a part that is picked is accepted, too
                conn.execute("UPDATE candidates SET suggested = 0, rejected = 0 WHERE id = ?", (cid,))
    _update(conn, "lines", LINE_FIELDS, line_id, data)


def delete_line(conn, line_id: int) -> None:
    with conn:
        cur = conn.execute("DELETE FROM lines WHERE id = ?", (line_id,))
    if cur.rowcount == 0:
        raise NotFound(f"line {line_id}")


# ---------------------------------------------------------------- variants


def create_variant(
    conn,
    project_id: int,
    name: str,
    notes: str = "",
    build_qty: int = 1,
    building: bool = False,
    line_ids: Iterable[int] | None = None,
) -> int:
    get_project(conn, project_id)
    name = name.strip()
    if not name:
        raise ValueError("variant name is required")
    position = conn.execute(
        "SELECT COALESCE(MAX(position), 0) + 1 FROM variants WHERE project_id = ?",
        (project_id,),
    ).fetchone()[0]
    with conn:
        cur = conn.execute(
            """INSERT INTO variants (project_id, name, notes, build_qty, building, position)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (project_id, name, notes, int(build_qty), 1 if building else 0, position),
        )
        vid = cur.lastrowid
        for lid in line_ids or ():
            _check_same_project(conn, vid, lid)
            conn.execute(
                "INSERT INTO variant_lines (variant_id, line_id) VALUES (?, ?)", (vid, lid)
            )
    return vid


def get_variant(conn, variant_id: int) -> dict:
    return _row(
        conn.execute("SELECT * FROM variants WHERE id = ?", (variant_id,)).fetchone(),
        f"variant {variant_id}",
    )


def update_variant(conn, variant_id: int, data: dict) -> None:
    if "build_qty" in data and int(data["build_qty"]) < 0:
        raise ValueError("build_qty can't be negative")
    _update(conn, "variants", VARIANT_FIELDS, variant_id, data)


def delete_variant(conn, variant_id: int) -> None:
    with conn:
        cur = conn.execute("DELETE FROM variants WHERE id = ?", (variant_id,))
    if cur.rowcount == 0:
        raise NotFound(f"variant {variant_id}")


def _check_same_project(conn, variant_id: int, line_id: int) -> None:
    row = conn.execute(
        """SELECT v.project_id = l.project_id FROM variants v, lines l
            WHERE v.id = ? AND l.id = ?""",
        (variant_id, line_id),
    ).fetchone()
    if row is None:
        raise NotFound(f"variant {variant_id} or line {line_id}")
    if not row[0]:
        raise ValueError("a variant can only use lines of its own project")


def set_variant_line(conn, variant_id: int, line_id: int, qty: float | None = None) -> None:
    """Put a line in a variant. qty overrides the line's own qty for this variant."""
    _check_same_project(conn, variant_id, line_id)
    with conn:
        conn.execute(
            """INSERT INTO variant_lines (variant_id, line_id, qty) VALUES (?, ?, ?)
               ON CONFLICT (variant_id, line_id) DO UPDATE SET qty = excluded.qty""",
            (variant_id, line_id, qty),
        )


def remove_variant_line(conn, variant_id: int, line_id: int) -> None:
    with conn:
        conn.execute(
            "DELETE FROM variant_lines WHERE variant_id = ? AND line_id = ?",
            (variant_id, line_id),
        )


# ---------------------------------------------------------------- candidates


def list_candidates(conn, line_id: int) -> list[dict]:
    get_line(conn, line_id)
    return [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM candidates WHERE line_id = ? ORDER BY rejected, suggested, rank, id", (line_id,)
        )
    ]


def get_candidate(conn, cand_id: int) -> dict:
    return _row(
        conn.execute("SELECT * FROM candidates WHERE id = ?", (cand_id,)).fetchone(),
        f"candidate {cand_id}",
    )


def create_candidate(conn, line_id: int, data: dict, rank: int | None = None) -> int:
    """Add an alternative to a line: at the end, or at `rank` (1 = best)."""
    get_line(conn, line_id)
    fields = {k: v for k, v in data.items() if k in CANDIDATE_FIELDS}
    if not any(str(fields.get(k, "")).strip() for k in ("mpn", "description", "manufacturer")):
        raise ValueError("a candidate needs an MPN, a maker or a description")
    for flag in ("rejected", "suggested"):
        if flag in fields:
            fields[flag] = 1 if fields[flag] else 0
    mpn = str(fields.get("mpn", "")).strip()
    if mpn and conn.execute(
        "SELECT 1 FROM candidates WHERE line_id = ? AND mpn = ? COLLATE NOCASE", (line_id, mpn)
    ).fetchone():
        raise ValueError(f"{mpn} is already a candidate for this line")
    with conn:
        if rank is None:
            rank = conn.execute(
                "SELECT COALESCE(MAX(rank), 0) + 1 FROM candidates WHERE line_id = ?", (line_id,)
            ).fetchone()[0]
        else:
            conn.execute(
                "UPDATE candidates SET rank = rank + 1 WHERE line_id = ? AND rank >= ?",
                (line_id, rank),
            )
        cols = ", ".join(["line_id", "rank", *fields])
        marks = ", ".join("?" * (len(fields) + 2))
        cur = conn.execute(
            f"INSERT INTO candidates ({cols}) VALUES ({marks})", (line_id, rank, *fields.values())
        )
    return cur.lastrowid


def update_candidate(conn, cand_id: int, data: dict) -> None:
    data = dict(data)
    if "interchange" in data:
        if data["interchange"] not in INTERCHANGE:
            raise ValueError(f"interchange must be one of {INTERCHANGE}")
        if "interchange_vs" not in data:
            line = get_line(conn, get_candidate(conn, cand_id)["line_id"])
            data["interchange_vs"] = line["picked_candidate_id"]
    _update(conn, "candidates", CANDIDATE_FIELDS, cand_id, data)


def _top(line: dict, cands: list[dict]) -> dict | None:
    """The picked part, or else the best-ranked accepted one."""
    pick = line.get("picked_candidate_id")
    live = [c for c in cands if not c["rejected"] and not c["suggested"]]
    return next((c for c in live if c["id"] == pick), None) or (live[0] if live else None)


def delete_candidate(conn, cand_id: int) -> None:
    with conn:
        cur = conn.execute("DELETE FROM candidates WHERE id = ?", (cand_id,))
    if cur.rowcount == 0:
        raise NotFound(f"candidate {cand_id}")


def reorder_candidates(conn, line_id: int, ids: list[int]) -> None:
    """Set the ranking: `ids` best first. Candidates left out keep their order after them."""
    current = [c["id"] for c in list_candidates(conn, line_id)]
    unknown = set(ids) - set(current)
    if unknown:
        raise ValueError(f"not candidates of line {line_id}: {sorted(unknown)}")
    order = list(dict.fromkeys(ids)) + [i for i in current if i not in ids]
    with conn:
        for rank, cid in enumerate(order, start=1):
            conn.execute("UPDATE candidates SET rank = ? WHERE id = ?", (rank, cid))


def move_candidate(conn, cand_id: int, delta: int) -> None:
    c = get_candidate(conn, cand_id)
    ids = [x["id"] for x in list_candidates(conn, c["line_id"])
           if not x["rejected"] and not x["suggested"]]
    if cand_id not in ids:
        return
    i = ids.index(cand_id)
    j = max(0, min(len(ids) - 1, i + delta))
    ids.insert(j, ids.pop(i))
    reorder_candidates(conn, c["line_id"], ids)


# ---------------------------------------------------------------- inventory


def list_inventory(conn) -> list[dict]:
    return [
        dict(r)
        for r in conn.execute("SELECT * FROM inventory ORDER BY description COLLATE NOCASE")
    ]


def create_inventory(conn, data: dict) -> int:
    fields = {k: v for k, v in data.items() if k in INVENTORY_FIELDS}
    if not str(fields.get("description", "")).strip():
        raise ValueError("inventory items need a description")
    cols = ", ".join(fields)
    marks = ", ".join("?" * len(fields))
    with conn:
        cur = conn.execute(
            f"INSERT INTO inventory ({cols}) VALUES ({marks})", tuple(fields.values())
        )
    return cur.lastrowid


def update_inventory(conn, item_id: int, data: dict) -> None:
    _update(conn, "inventory", INVENTORY_FIELDS, item_id, data)


def delete_inventory(conn, item_id: int) -> None:
    with conn:
        cur = conn.execute("DELETE FROM inventory WHERE id = ?", (item_id,))
    if cur.rowcount == 0:
        raise NotFound(f"inventory {item_id}")


# ---------------------------------------------------------------- demand


def demand(conn) -> dict:
    """What the variants marked Build need, merged across projects.

    Lines marked Have it or Skip are left out. Each remaining line's quantity is
    its per-build qty (or the variant's override) times the variant's build qty,
    summed over every building variant that uses it. Inventory with a matching
    MPN (of any candidate that isn't rejected) is subtracted. Lines are not yet merged across projects by spec: that
    comes with specs and candidates (step 3).
    """
    cand_rows = conn.execute(
        "SELECT * FROM candidates WHERE NOT rejected AND NOT suggested ORDER BY line_id, rank, id"
    ).fetchall()
    cands: dict[int, list[dict]] = {}
    for c in cand_rows:
        cands.setdefault(c["line_id"], []).append(dict(c))
    rows = conn.execute(
        """
        SELECT l.*, p.name AS project_name, v.name AS variant_name,
               COALESCE(vl.qty, l.qty) * v.build_qty AS need
          FROM variants v
          JOIN variant_lines vl ON vl.variant_id = v.id
          JOIN lines l ON l.id = vl.line_id
          JOIN projects p ON p.id = v.project_id
         WHERE v.building AND v.build_qty > 0 AND l.status = 'order'
         ORDER BY p.name COLLATE NOCASE, l.position, l.id, v.position
        """
    ).fetchall()
    stock: dict[str, float] = {}
    for item in conn.execute("SELECT mpn, qty FROM inventory WHERE mpn != ''"):
        key = item["mpn"].strip().upper()
        stock[key] = stock.get(key, 0) + item["qty"]

    merged: dict[int, dict] = {}
    for r in rows:
        entry = merged.get(r["id"])
        if entry is None:
            line_cands = cands.get(r["id"], [])
            top = _top(dict(r), line_cands) or {}
            entry = {
                "line_id": r["id"],
                "project_id": r["project_id"],
                "project": r["project_name"],
                "category": r["category"],
                "function": r["function"],
                "spec": r["spec"],
                "mpn": top.get("mpn", ""),
                "manufacturer": top.get("manufacturer", ""),
                "alternatives": len(line_cands) - 1 if line_cands else 0,
                "candidate_mpns": [c["mpn"] for c in line_cands if c["mpn"]],
                "pinned": bool(r["pinned"]),
                "picked_candidate_id": r["picked_candidate_id"],
                "variants": [],
                "need": 0.0,
            }
            merged[r["id"]] = entry
        entry["need"] += r["need"]
        entry["variants"].append(r["variant_name"])

    items = list(merged.values())
    for item in items:
        # Stock of any acceptable candidate counts.
        on_hand = 0.0
        for mpn in item.pop("candidate_mpns"):
            key = mpn.strip().upper()
            if on_hand < item["need"] and stock.get(key, 0) > 0:
                take = min(stock[key], item["need"] - on_hand)
                stock[key] -= take
                on_hand += take
        item["on_hand"] = on_hand
        item["to_buy"] = item["need"] - on_hand

    building = [
        dict(r)
        for r in conn.execute(
            """SELECT v.id, v.name, v.build_qty, p.id AS project_id, p.name AS project
                 FROM variants v JOIN projects p ON p.id = v.project_id
                WHERE v.building AND v.build_qty > 0
                ORDER BY p.name COLLATE NOCASE, v.position"""
        )
    ]
    return {"building": building, "items": items}
