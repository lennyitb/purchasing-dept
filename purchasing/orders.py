"""Orders that were placed, and what arrived. Nothing here buys anything."""

from __future__ import annotations

from datetime import date

from . import store

FIELDS = ("supplier", "reference", "url", "status", "shipping", "tariff", "notes", "ordered_at")
STATUSES = ("placed", "arrived", "cancelled")


def _full(conn, row) -> dict:
    o = dict(row)
    o["items"] = [dict(r) for r in conn.execute(
        """SELECT i.*, l.function, p.name AS project FROM order_items i
             LEFT JOIN lines l ON l.id = i.line_id LEFT JOIN projects p ON p.id = l.project_id
            WHERE i.order_id = ? ORDER BY i.id""", (o["id"],))]
    o["parts"] = round(sum(i["qty"] * i["unit_price"] for i in o["items"]), 2)
    o["total"] = round(o["parts"] + o["shipping"] + o["tariff"], 2)
    return o


def list_orders(conn, status: str | None = None) -> list[dict]:
    return [_full(conn, r) for r in conn.execute(
        "SELECT * FROM orders WHERE ? IS NULL OR status = ? ORDER BY status != 'placed', id DESC", (status, status))]


def get_order(conn, order_id: int) -> dict:
    return _full(conn, store._row(
        conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone(), f"order {order_id}"))


def create_order(conn, data: dict, items: list[dict]) -> int:
    if not str(data.get("supplier") or "").strip():
        raise ValueError("an order needs a supplier")
    if not items:
        raise ValueError("an order needs at least one item")
    rows = []
    for i in items:
        line_id, cand_id = i.get("line_id"), i.get("candidate_id")
        cand = store.get_candidate(conn, cand_id) if cand_id else None
        if cand:
            if line_id and cand["line_id"] != line_id:
                raise ValueError(f"part {cand_id} isn't on line {line_id}")
            line_id = cand["line_id"]
        elif line_id:
            store.get_line(conn, line_id)
        mpn = i.get("mpn") or (cand["mpn"] if cand else "")
        desc = i.get("description") or (cand and (cand["description"] or cand["mpn"])) or mpn
        if not desc:
            raise ValueError("each item needs a part, an MPN or a description")
        if not i.get("qty") or i["qty"] <= 0:
            raise ValueError(f"{desc}: qty must be more than 0")
        rows.append((line_id, cand_id, desc, mpn, i["qty"], i.get("unit_price") or 0))
    f = {k: v for k, v in data.items() if k in FIELDS and k != "status" and v is not None}
    with conn:
        oid = conn.execute(
            f"INSERT INTO orders ({', '.join(f)}) VALUES ({', '.join('?' * len(f))})", tuple(f.values())).lastrowid
        conn.executemany(
            "INSERT INTO order_items (order_id, line_id, candidate_id, description, mpn, qty, unit_price)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)", [(oid, *r) for r in rows])
    return oid


def update_order(conn, order_id: int, data: dict) -> None:
    """Edit an order. Marking it arrived puts its parts into the inventory, once."""
    o = get_order(conn, order_id)
    f = {k: v for k, v in data.items() if k in FIELDS and v is not None}
    status = f.get("status", o["status"])
    if status not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}")
    if status != o["status"]:
        if o["status"] == "arrived":
            raise ValueError("this order already arrived and its parts are in the inventory; undo that change instead")
        if status == "arrived":
            f["arrived_at"] = date.today().isoformat()
            for i in o["items"]:
                store.create_inventory(conn, {
                    "description": i["description"], "mpn": i["mpn"], "qty": i["qty"], "line_id": i["line_id"],
                    "notes": f"{o['supplier']} order {o['reference'] or o['id']}"})
    if f:
        with conn:
            conn.execute(f"UPDATE orders SET {', '.join(f'{k} = ?' for k in f)} WHERE id = ?",
                         (*f.values(), order_id))
