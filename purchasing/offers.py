"""Suppliers, offers and the price-lookup queue."""

from __future__ import annotations

import json
from typing import Any

from .store import NotFound, _row, get_candidate

SUPPLIER_FIELDS = (
    "name", "recipe", "url", "ship_days", "shipping_flat", "free_ship_over",
    "tariff_pct", "high_risk", "notes", "enabled",
)
OFFER_FIELDS = (
    "sku", "title", "url", "moq", "multiple", "stock", "ship_days", "package",
    "match", "match_note", "source",
)
# exact: the listing is this part. likely: this part is one choice in the
# listing (pick it when ordering). review: may not be this part; a person
# accepts or rejects it. The optimizer uses exact, likely and accepted.
MATCHES = ("exact", "likely", "review", "accepted", "rejected")
USABLE = ("exact", "likely", "accepted")


# ---------------------------------------------------------------- suppliers


def list_suppliers(conn) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM suppliers ORDER BY name COLLATE NOCASE")]


def get_supplier(conn, supplier_id: int) -> dict:
    return _row(
        conn.execute("SELECT * FROM suppliers WHERE id = ?", (supplier_id,)).fetchone(),
        f"supplier {supplier_id}",
    )


def supplier_by_name(conn, name: str) -> dict | None:
    r = conn.execute("SELECT * FROM suppliers WHERE name = ? COLLATE NOCASE", (name,)).fetchone()
    return dict(r) if r else None


def create_supplier(conn, data: dict) -> int:
    fields = {k: v for k, v in data.items() if k in SUPPLIER_FIELDS}
    if not str(fields.get("name", "")).strip():
        raise ValueError("a supplier needs a name")
    cols = ", ".join(fields)
    with conn:
        cur = conn.execute(
            f"INSERT INTO suppliers ({cols}) VALUES ({', '.join('?' * len(fields))})",
            tuple(fields.values()),
        )
    return cur.lastrowid


def update_supplier(conn, supplier_id: int, data: dict) -> None:
    fields = {k: v for k, v in data.items() if k in SUPPLIER_FIELDS}
    if "enabled" in fields:
        fields["enabled"] = 1 if fields["enabled"] else 0
    if not fields:
        return
    with conn:
        cur = conn.execute(
            f"UPDATE suppliers SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
            (*fields.values(), supplier_id),
        )
    if cur.rowcount == 0:
        raise NotFound(f"supplier {supplier_id}")


def high_risk(supplier: dict, category: str) -> bool:
    kinds = {k.strip().lower() for k in supplier.get("high_risk", "").split(",") if k.strip()}
    return bool(category) and category.strip().lower() in kinds


# ---------------------------------------------------------------- offers


def _clean_breaks(breaks) -> list[list[float]]:
    out = []
    for b in breaks or []:
        qty, price = int(b[0]), float(b[1])
        if qty < 1 or price < 0:
            raise ValueError("price breaks need qty >= 1 and price >= 0")
        out.append([qty, price])
    if not out:
        raise ValueError("an offer needs at least one price")
    out.sort()
    return out


def _decode(row) -> dict:
    d = dict(row)
    d["price_breaks"] = json.loads(d["price_breaks"])
    return d


def create_offer(conn, candidate_id: int, supplier_id: int, data: dict) -> int:
    get_candidate(conn, candidate_id)
    get_supplier(conn, supplier_id)
    breaks = _clean_breaks(data.get("price_breaks"))
    fields = {k: v for k, v in data.items() if k in OFFER_FIELDS and v is not None}
    if fields.get("match", "exact") not in MATCHES:
        raise ValueError(f"match must be one of {MATCHES}")
    fields.setdefault("moq", int(breaks[0][0]))
    cols = ["candidate_id", "supplier_id", "price_breaks", *fields]
    with conn:
        cur = conn.execute(
            f"INSERT INTO offers ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            (candidate_id, supplier_id, json.dumps(breaks), *fields.values()),
        )
    return cur.lastrowid


def replace_found_offers(conn, candidate_id: int, supplier_id: int, found: list[dict]) -> int:
    """Store what a lookup found, replacing that supplier's earlier lookup
    results for this candidate. Offers a person accepted or rejected keep their
    verdict when the same listing (sku or url) comes back."""
    old = {
        (r["sku"] or r["url"]): r["match"]
        for r in conn.execute(
            "SELECT sku, url, match FROM offers WHERE candidate_id = ? AND supplier_id = ?"
            " AND source = 'worker'",
            (candidate_id, supplier_id),
        )
    }
    with conn:
        conn.execute(
            "DELETE FROM offers WHERE candidate_id = ? AND supplier_id = ? AND source = 'worker'",
            (candidate_id, supplier_id),
        )
    for f in found:
        verdict = old.get(f.get("sku") or f.get("url"))
        if verdict in ("accepted", "rejected"):
            f = {**f, "match": verdict}
        create_offer(conn, candidate_id, supplier_id, {**f, "source": "worker"})
    return len(found)


def get_offer(conn, offer_id: int) -> dict:
    return _decode(_row(
        conn.execute("SELECT * FROM offers WHERE id = ?", (offer_id,)).fetchone(),
        f"offer {offer_id}",
    ))


def update_offer(conn, offer_id: int, data: dict) -> None:
    fields = {k: v for k, v in data.items() if k in OFFER_FIELDS}
    if "price_breaks" in data:
        fields["price_breaks"] = json.dumps(_clean_breaks(data["price_breaks"]))
    if fields.get("match", "exact") not in MATCHES:
        raise ValueError(f"match must be one of {MATCHES}")
    if not fields:
        return
    with conn:
        cur = conn.execute(
            f"UPDATE offers SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
            (*fields.values(), offer_id),
        )
    if cur.rowcount == 0:
        raise NotFound(f"offer {offer_id}")


def delete_offer(conn, offer_id: int) -> None:
    with conn:
        cur = conn.execute("DELETE FROM offers WHERE id = ?", (offer_id,))
    if cur.rowcount == 0:
        raise NotFound(f"offer {offer_id}")


def offers_by_candidate(conn, candidate_ids: list[int] | None = None) -> dict[int, list[dict]]:
    sql = """SELECT o.*, s.name AS supplier FROM offers o JOIN suppliers s ON s.id = o.supplier_id"""
    args: tuple[Any, ...] = ()
    if candidate_ids is not None:
        if not candidate_ids:
            return {}
        sql += f" WHERE o.candidate_id IN ({', '.join('?' * len(candidate_ids))})"
        args = tuple(candidate_ids)
    out: dict[int, list[dict]] = {}
    for r in conn.execute(sql + " ORDER BY o.candidate_id, s.name, o.id", args):
        out.setdefault(r["candidate_id"], []).append(_decode(r))
    return out


# ---------------------------------------------------------------- jobs


def enqueue(conn, candidate_ids: list[int], max_age_hours: float = 24) -> int:
    """Queue a lookup at every supplier with a recipe for each candidate whose
    offers there are older than max_age_hours (or missing). Returns how many."""
    suppliers = [s for s in list_suppliers(conn) if s["recipe"] and s["enabled"]]
    n = 0
    with conn:
        for cid in candidate_ids:
            for s in suppliers:
                busy = conn.execute(
                    "SELECT 1 FROM price_jobs WHERE candidate_id = ? AND supplier_id = ?"
                    " AND status IN ('queued', 'running')",
                    (cid, s["id"]),
                ).fetchone()
                fresh = conn.execute(
                    "SELECT 1 FROM price_jobs WHERE candidate_id = ? AND supplier_id = ?"
                    " AND status = 'done' AND finished_at > datetime('now', ?)",
                    (cid, s["id"], f"-{max_age_hours} hours"),
                ).fetchone()
                if busy or fresh:
                    continue
                conn.execute(
                    "INSERT INTO price_jobs (candidate_id, supplier_id) VALUES (?, ?)", (cid, s["id"])
                )
                n += 1
    return n


def claim_job(conn, skip_suppliers=()) -> dict | None:
    """The oldest queued job, leaving out suppliers that are paused."""
    skip = list(skip_suppliers)
    with conn:
        row = conn.execute(
            "SELECT * FROM price_jobs WHERE status = 'queued'"
            f" AND supplier_id NOT IN ({', '.join('?' * len(skip))})"
            " ORDER BY id LIMIT 1", skip
        ).fetchone()
        if not row:
            return None
        conn.execute("UPDATE price_jobs SET status = 'running' WHERE id = ?", (row["id"],))
    return dict(row)


def finish_job(conn, job_id: int, found: int = 0, error: str = "") -> None:
    with conn:
        conn.execute(
            "UPDATE price_jobs SET status = ?, error = ?, found = ?, finished_at = CURRENT_TIMESTAMP"
            " WHERE id = ?",
            ("error" if error else "done", error[:500], found, job_id),
        )


def requeue_stuck(conn) -> None:
    """Jobs left running by a restart go back in the queue."""
    with conn:
        conn.execute("UPDATE price_jobs SET status = 'queued' WHERE status = 'running'")


def job_summary(conn) -> dict:
    counts = {s: 0 for s in ("queued", "running", "done", "error")}
    for r in conn.execute("SELECT status, COUNT(*) n FROM price_jobs GROUP BY status"):
        counts[r["status"]] = r["n"]
    last = conn.execute(
        "SELECT MAX(finished_at) FROM price_jobs WHERE status = 'done'"
    ).fetchone()[0]
    errors = [
        dict(r)
        for r in conn.execute(
            """SELECT j.error, j.finished_at, s.name AS supplier, c.mpn, c.description
                 FROM price_jobs j JOIN suppliers s ON s.id = j.supplier_id
                 JOIN candidates c ON c.id = j.candidate_id
                WHERE j.status = 'error' ORDER BY j.id DESC LIMIT 5"""
        )
    ]
    return {"counts": counts, "last_done": last, "recent_errors": errors}
