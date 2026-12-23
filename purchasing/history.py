"""Who changed what, when and why, and undo.

Every connection gets temporary triggers that copy each changed row, before and
after, into `changes`. That way nothing can write a BOM without leaving a
record, whichever page, API call or tool did it. The rows one action touched
share a changeset, and undo reverses a whole changeset.
"""

from __future__ import annotations

import json
import sqlite3
import uuid

TRACKED = (
    "projects", "lines", "variants", "variant_lines", "candidates", "inventory",
    "designs", "design_changes", "questions", "orders", "order_items", "suppliers", "offers",
)
# The price worker rewrites the offers it finds daily: only hand-entered ones count.
ONLY = {"offers": "{r}.source = 'manual'"}
ROW_ID = {"variant_lines": "{r}.variant_id || ':' || {r}.line_id"}
# Rows that would vanish with a row when its creation is undone.
CHILDREN = {
    "projects": (("lines", "project_id"), ("variants", "project_id"), ("designs", "project_id"),
                 ("questions", "project_id")),
    "lines": (("candidates", "line_id"), ("variant_lines", "line_id"),
              ("design_changes", "line_id"), ("questions", "line_id")),
    "variants": (("variant_lines", "variant_id"),),
    "candidates": (("design_changes", "candidate_id"), ("offers", "candidate_id")),
    "designs": (("design_changes", "design_id"),),
    "orders": (("order_items", "order_id"),),
}


class Conflict(ValueError):
    pass


def attach(conn: sqlite3.Connection) -> None:
    """Start recording changes made through this connection."""
    conn.execute("CREATE TEMP TABLE ctx (token, actor, kind, reason, approval, undoes)")
    for t in TRACKED:
        cols = [r["name"] for r in conn.execute(f"PRAGMA main.table_info({t})")]

        def snap(r):
            return "json_object(" + ", ".join(f"'{c}', {r}.\"{c}\"" for c in cols) + ")"

        def rid(r):
            return ROW_ID.get(t, "{r}.id").format(r=r)

        differs = " OR ".join(f'NEW."{c}" IS NOT OLD."{c}"' for c in cols)
        for op, r, when, before, after in (
            ("insert", "NEW", "1", "NULL", snap("NEW")),
            ("update", "NEW", f"({differs})", snap("OLD"), snap("NEW")),
            ("delete", "OLD", "1", snap("OLD"), "NULL"),
        ):
            # The price worker's own suggestions come and go weekly: not history.
            conn.execute(f"""
                CREATE TEMP TRIGGER h_{t}_{op} AFTER {op.upper()} ON main.{t}
                WHEN {when} AND {ONLY.get(t, "1").format(r=r)} AND (SELECT kind FROM temp.ctx) != 'worker'
                BEGIN
                  INSERT INTO changesets (token, actor, kind, reason, approval, undoes)
                    SELECT token, actor, kind, reason, approval, undoes FROM temp.ctx
                     WHERE NOT EXISTS (SELECT 1 FROM changesets s WHERE s.token = ctx.token);
                  INSERT INTO changes (changeset, tbl, row_id, op, before, after)
                    SELECT token, '{t}', {rid(r)}, '{op}', {before}, {after} FROM temp.ctx;
                END""")
    act(conn, "system", "system")


def act(conn, actor: str, kind: str, reason: str = "", approval: str = "",
        undoes: int | None = None) -> None:
    """What this connection changes from now on is one action by `actor`.
    kind: web (Lenny, on the site), claude, api, worker or system."""
    with conn:
        conn.execute("DELETE FROM temp.ctx")
        conn.execute("INSERT INTO temp.ctx VALUES (?, ?, ?, ?, ?, ?)",
                     (uuid.uuid4().hex, actor, kind, reason, approval, undoes))


def current_id(conn) -> int | None:
    """The changeset of the current action, None if nothing changed."""
    r = conn.execute("SELECT s.id FROM changesets s JOIN temp.ctx c ON c.token = s.token").fetchone()
    return r[0] if r else None


def rev(conn, line_id: int) -> int:
    """Grows whenever the line itself changes, so a save can tell it is stale."""
    return conn.execute(
        "SELECT COALESCE(MAX(id), 0) FROM changes WHERE tbl = 'lines' AND row_id = ?", (str(line_id),)
    ).fetchone()[0]


def set_by_hand(conn, table: str, row_id: int, column: str, value) -> bool:
    """Did Lenny set this column's current value on the site? Values from
    before history existed count as Lenny's when they are set at all."""
    for r in conn.execute(
        """SELECT c.before, c.after, s.kind FROM changes c JOIN changesets s ON s.token = c.changeset
            WHERE c.tbl = ? AND c.row_id = ? AND c.op != 'delete' ORDER BY c.id DESC""",
        (table, str(row_id)),
    ):
        before = json.loads(r["before"]) if r["before"] else {}
        after = json.loads(r["after"])
        if r["before"] is None:
            return r["kind"] == "web" and bool(after.get(column))
        if before.get(column) != after.get(column):
            return r["kind"] == "web"
    return bool(value)


# ---------------------------------------------------------------- reading


LABEL = {
    "projects": "project", "lines": "line", "variants": "variant", "variant_lines": "variant",
    "candidates": "part", "inventory": "inventory", "designs": "alternative design",
    "design_changes": "design change", "questions": "question", "orders": "order",
    "order_items": "order item", "suppliers": "supplier", "offers": "price",
}
QUIET = {"id", "position", "rank", "picked_at", "picked_by", "sourced_at", "created_at", "asked_at",
         "answered_at"}


def _title(conn, tbl: str, row: dict) -> str:
    def look(sql, key):
        r = conn.execute(sql, (row.get(key),)).fetchone()
        return r[0] if r else f"#{row.get(key)} (deleted)"

    line = "SELECT function FROM lines WHERE id = ?"
    if tbl == "lines":
        return row["function"]
    if tbl in ("projects", "variants", "designs"):
        return row["name"]
    if tbl == "variant_lines":
        return f"{look('SELECT name FROM variants WHERE id = ?', 'variant_id')}: {look(line, 'line_id')}"
    if tbl == "candidates":
        return f"{row['mpn'] or row['description'] or row['manufacturer']} for {look(line, 'line_id')}"
    if tbl == "suppliers":
        return row["name"]
    if tbl == "offers":
        return look("SELECT COALESCE(NULLIF(mpn, ''), description) FROM candidates WHERE id = ?", "candidate_id")
    if tbl == "design_changes":
        return f"{row['action']} {look(line, 'line_id')}"
    if tbl == "questions":
        return row["body"][:80]
    if tbl == "orders":
        return row["supplier"]
    return row["description"]


def _value(conn, col: str, v):
    if v is not None and col in ("picked_candidate_id", "interchange_vs", "candidate_id"):
        r = conn.execute("SELECT mpn, description, manufacturer FROM candidates WHERE id = ?", (v,)).fetchone()
        return (r["mpn"] or r["description"] or r["manufacturer"]) if r else f"part {v} (deleted)"
    return v


def detail(conn, token: str) -> list[dict]:
    out = []
    for c in conn.execute("SELECT * FROM changes WHERE changeset = ? ORDER BY id", (token,)):
        before = json.loads(c["before"]) if c["before"] else {}
        after = json.loads(c["after"]) if c["after"] else {}
        fields = []
        if c["op"] == "update":
            fields = [
                {"field": k.replace("_candidate_id", "").replace("_", " "),
                 "old": _value(conn, k, before.get(k)), "new": _value(conn, k, v)}
                for k, v in after.items() if before.get(k) != v and k not in QUIET
            ]
            if not fields:
                continue
        out.append({
            "what": LABEL[c["tbl"]], "op": {"insert": "added", "update": "changed", "delete": "removed"}[c["op"]],
            "title": _title(conn, c["tbl"], after or before), "fields": fields,
        })
    return out


def recent(conn, limit: int = 50, before: int | None = None, project_id: int | None = None,
           line_id: int | None = None) -> list[dict]:
    """Newest first, optionally only what touched one project or line."""
    where, args = ["1"], []
    if before:
        where.append("s.id < ?")
        args.append(before)

    def either(col: str) -> str:
        return f"COALESCE(json_extract(c.after, '$.{col}'), json_extract(c.before, '$.{col}'))"

    if line_id:
        where.append(f"""EXISTS (SELECT 1 FROM changes c WHERE c.changeset = s.token AND (
            (c.tbl = 'lines' AND c.row_id = ?) OR (c.tbl != 'lines' AND {either('line_id')} = ?)))""")
        args += [str(line_id), line_id]
    if project_id:
        where.append(f"""EXISTS (SELECT 1 FROM changes c WHERE c.changeset = s.token AND (
            (c.tbl = 'projects' AND c.row_id = ?) OR {either('project_id')} = ?
            OR {either('line_id')} IN (SELECT id FROM lines WHERE project_id = ?)))""")
        args += [str(project_id), project_id, project_id]
    rows = conn.execute(
        f"SELECT s.* FROM changesets s WHERE {' AND '.join(where)} ORDER BY s.id DESC LIMIT ?",
        (*args, limit),
    ).fetchall()
    return [{**dict(r), "changes": detail(conn, r["token"])} for r in rows]


# ---------------------------------------------------------------- undo


def _where(tbl: str, row_id: str) -> tuple[str, tuple]:
    if tbl == "variant_lines":
        return "variant_id = ? AND line_id = ?", tuple(int(x) for x in row_id.split(":"))
    return "id = ?", (int(row_id),)


def _current(conn, tbl: str, row_id: str) -> dict | None:
    w, a = _where(tbl, row_id)
    r = conn.execute(f"SELECT * FROM {tbl} WHERE {w}", a).fetchone()
    return dict(r) if r else None


def get(conn, changeset_id: int) -> dict:
    r = conn.execute("SELECT * FROM changesets WHERE id = ?", (changeset_id,)).fetchone()
    if not r:
        raise LookupError(f"change {changeset_id}")
    return dict(r)


def undo(conn, changeset_id: int, actor: str, kind: str, reason: str = "", approval: str = "") -> int:
    """Reverse one action. Refused when something it touched has changed since,
    so undo never throws away later work. Returns the undo's own changeset."""
    target = get(conn, changeset_id)
    if target["undone_by"]:
        raise Conflict(f"change {changeset_id} is already undone")
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM changes WHERE changeset = ? ORDER BY id", (target["token"],))]
    touched = {(c["tbl"], c["row_id"]) for c in rows}

    expect: dict[tuple, dict | None] = {}  # columns this action set, as it left them
    for c in rows:
        key = (c["tbl"], c["row_id"])
        after = json.loads(c["after"]) if c["after"] else None
        if after is None:
            expect[key] = None
        elif c["op"] == "insert":
            expect[key] = after
        else:
            before = json.loads(c["before"])
            expect[key] = {**(expect.get(key) or {}), **{k: v for k, v in after.items() if before.get(k) != v}}
    created = {(c["tbl"], c["row_id"]) for c in rows if c["op"] == "insert"}
    for (tbl, row_id), want in expect.items():
        now = _current(conn, tbl, row_id)
        name = _title(conn, tbl, now or json.loads(next(
            c["before"] or c["after"] for c in rows if (c["tbl"], c["row_id"]) == (tbl, row_id))))
        if (want is None) != (now is None) or (want and any(now.get(k) != v for k, v in want.items())):
            raise Conflict(f"{LABEL[tbl]} “{name}” has changed since; undo that later change first")
        if want is not None and (tbl, row_id) in created:
            for child, col in CHILDREN.get(tbl, ()):
                for r in conn.execute(f"SELECT * FROM {child} WHERE {col} = ?", (int(row_id),)):
                    cid = f"{r['variant_id']}:{r['line_id']}" if child == "variant_lines" else str(r["id"])
                    if (child, cid) not in touched:
                        raise Conflict(f"{LABEL[tbl]} “{name}” has had things added to it since")

    act(conn, actor, kind, reason or f"Undid change {changeset_id}", approval, changeset_id)
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN")
        conn.execute("PRAGMA defer_foreign_keys = ON")
        for c in reversed(rows):
            w, a = _where(c["tbl"], c["row_id"])
            before = json.loads(c["before"]) if c["before"] else None
            if c["op"] == "insert":
                conn.execute(f"DELETE FROM {c['tbl']} WHERE {w}", a)
            elif c["op"] == "delete":
                cols = ", ".join(f'"{k}"' for k in before)
                conn.execute(f"INSERT INTO {c['tbl']} ({cols}) VALUES ({', '.join('?' * len(before))})",
                             tuple(before.values()))
            else:
                after = json.loads(c["after"])
                diff = {k: v for k, v in before.items() if after.get(k) != v}
                conn.execute(f"UPDATE {c['tbl']} SET {', '.join(f'{chr(34)}{k}{chr(34)} = ?' for k in diff)} WHERE {w}",
                             (*diff.values(), *a))
        me = current_id(conn)
        conn.execute("UPDATE changesets SET undone_by = ? WHERE id = ?", (me, changeset_id))
        if target["undoes"]:  # undoing an undo brings the original back
            conn.execute("UPDATE changesets SET undone_by = NULL WHERE id = ?", (target["undoes"],))
    return me
