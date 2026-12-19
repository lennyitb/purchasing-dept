"""Read and write BOM data. Every function takes an open connection."""

from __future__ import annotations

import sqlite3
from typing import Any, Iterable

LINE_FIELDS = (
    "category",
    "function",
    "spec",
    "qty",
    "mpn",
    "manufacturer",
    "supplier_hint",
    "notes",
    "status",
    "pinned",
    "footprint_free",
    "position",
)
PROJECT_FIELDS = ("name", "notes", "source_url")
VARIANT_FIELDS = ("name", "notes", "build_qty", "building", "position")
INVENTORY_FIELDS = ("description", "mpn", "qty", "location", "notes")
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
    for flag in ("pinned", "footprint_free", "building"):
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
    for line in lines:
        line["variant_ids"] = [
            v["id"] for v in variants if line["id"] in by_variant[v["id"]]
        ]
    project["lines"] = lines
    project["variants"] = variants
    return project


# ---------------------------------------------------------------- lines


def create_line(conn, project_id: int, data: dict, variant_ids: Iterable[int] | None = None) -> int:
    get_project(conn, project_id)
    fields = {k: v for k, v in data.items() if k in LINE_FIELDS}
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
    return line_id


def get_line(conn, line_id: int) -> dict:
    return _row(
        conn.execute("SELECT * FROM lines WHERE id = ?", (line_id,)).fetchone(),
        f"line {line_id}",
    )


def update_line(conn, line_id: int, data: dict) -> None:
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
    MPN is subtracted. Lines are not yet merged across projects by spec: that
    comes with specs and candidates (step 3).
    """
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
            entry = {
                "line_id": r["id"],
                "project_id": r["project_id"],
                "project": r["project_name"],
                "category": r["category"],
                "function": r["function"],
                "spec": r["spec"],
                "mpn": r["mpn"],
                "manufacturer": r["manufacturer"],
                "supplier_hint": r["supplier_hint"],
                "pinned": bool(r["pinned"]),
                "variants": [],
                "need": 0.0,
            }
            merged[r["id"]] = entry
        entry["need"] += r["need"]
        entry["variants"].append(r["variant_name"])

    items = list(merged.values())
    for item in items:
        key = item["mpn"].strip().upper()
        on_hand = 0.0
        if key and stock.get(key, 0) > 0:
            on_hand = min(stock[key], item["need"])
            stock[key] -= on_hand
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
