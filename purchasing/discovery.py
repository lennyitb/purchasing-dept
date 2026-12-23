"""Finding alternatives: search suppliers for what a line's spec asks for.

Each search runs one supplier's site search with the line's search terms (its
own `search` field, or words taken from its spec). Every product that comes back
is checked against the values the spec names (capacitance, resistance, voltage,
current, screw size, through-hole) and the ones that fit become *suggested*
alternatives, cheapest first, with the price that was found. A suggestion is
not used by the order proposal until you accept it; the proposal page shows
what accepting them would save. Rejected suggestions are never suggested again.
"""

from __future__ import annotations

import math
import re
from datetime import date
from typing import Callable

from . import offers, store
from .pricing import buy
from .recipes import RECIPES, norm, wants_tht

MAX_PER_SUPPLIER = 5  # pending suggestions kept per line and supplier
SEARCH_EVERY_HOURS = 24 * 7

# ---------------------------------------------------------------- search terms

_DROP = re.compile(
    r"\([^)]*\)|±\s*\d+(?:\.\d+)?\s*%|\b(?:or more|or bigger|or larger|or higher|or less|"
    r"at least|about|approx(?:imately|\.)?|class|any drive|or one .*$|e\.g\.)",
    re.I,
)


def spec_query(line: dict) -> str:
    """The words to search for: the line's own search terms, or its spec
    without tolerances, hedges and asides."""
    if (line.get("search") or "").strip():
        return line["search"].strip()
    text = line.get("spec") or line.get("function") or ""
    text = _DROP.sub(" ", text)
    text = re.sub(r"\bor\b", " ", text)
    words = [w for w in re.split(r"[\s,;]+", text) if w]
    return " ".join(words[:10])


# ---------------------------------------------------------------- spec values

_NUM = r"(\d+(?:\.\d+)?)"
_SCALE = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "m": 1e-3, "k": 1e3, "K": 1e3,
          "M": 1e6, "": 1.0}
# kind: (unit regex with an optional prefix group, which prefixes are allowed)
_UNITS = {
    "capacitance": r"([pnuµμ])\s*F\b",
    "resistance": r"([kKM]?)\s*(?:ohms?\b|Ω)",
    "voltage": r"([k]?)\s*V(?:DC|AC|C|RWM|BR)?\b",
    "current": r"([m]?)\s*A\b",
}
_MORE = re.compile(r"^\s*(?:or more|or higher|or above|min(?:imum)?\b|\+)", re.I)
_AT_LEAST = re.compile(r"(?:≥|>=|at least)\s*$", re.I)
_THREAD = re.compile(r"\bM(\d+(?:\.\d+)?)(?![\d.])")
_THREAD_LEN = re.compile(r"\bM(\d+(?:\.\d+)?)\s*[x×*X]\s*(\d+(?:\.\d+)?)")
_SMD = re.compile(
    r"surface mount|\bSMD\b|\bSMT\b|\b(?:0201|0402|0603|0805|1206|1210|2512)\b|"
    r"\b(?:SOT|SOD|DFN|QFN|WSON|SON|SOP|SOIC|SSOP|TSSOP|MSOP|SMA|SMB|SMC|SMAF|DO-214|LGA|BGA)",
    re.I)


def _values(text: str, kind: str) -> list[tuple[float, float]]:
    """Every (low, high) of one kind in the text. A single value v gives
    (v, v), "v or more" gives (v, inf), "a to b" gives (a, b)."""
    unit = _UNITS[kind]
    out = []
    taken = []
    for m in re.finditer(_NUM + r"\s*(?:to|–|~)\s*" + _NUM + r"\s*" + unit, text):
        s = _SCALE[m.group(3)]
        out.append((float(m.group(1)) * s, float(m.group(2)) * s))
        taken.append(m.span())
    for m in re.finditer(_NUM + r"\s*" + unit, text):
        if any(a <= m.start() < b for a, b in taken):
            continue
        v = float(m.group(1)) * _SCALE[m.group(2)]
        more = _MORE.match(text[m.end():]) or _AT_LEAST.search(text[:m.start()])
        out.append((v, math.inf) if more else (v, v))
    return out


def fits(line: dict, text: str) -> tuple[bool, list[str]]:
    """Does a product (its title or description) fit the line's spec? Returns
    (fits, notes). A value the product doesn't state isn't a reason to drop it,
    only a note; a value that disagrees is."""
    spec = line.get("spec") or ""
    notes = []
    for kind in _UNITS:
        want = _values(spec, kind)
        if not want:
            continue
        have = [v for lo, hi in _values(text, kind) for v in {lo, hi} if v != math.inf]
        if not have:
            notes.append(f"Doesn't state its {kind}.")
            continue
        for lo, hi in want:
            if kind == "current" and hi == lo:
                hi = math.inf  # a current is a rating: more is fine
            if not any(lo * 0.98 <= v <= hi * 1.02 for v in have):
                return False, []
    t = _THREAD_LEN.search(spec)
    sizes = {m.group(1) for m in _THREAD.finditer(text)}
    if t or _THREAD.search(spec):
        size = t.group(1) if t else _THREAD.search(spec).group(1)
        if sizes and size not in sizes:
            return False, []
        if not sizes:
            notes.append("Doesn't state its thread size.")
        if t and not re.search(rf"(?<![\d.]){re.escape(t.group(2))}(?![\d.])", text):
            return False, []
    if wants_tht(line) and _SMD.search(text):
        return False, []
    return True, notes


# ---------------------------------------------------------------- relevance

_STOP = {"with", "for", "and", "the", "any", "body", "mounting", "inputs", "input", "out",
         "long", "holes", "hole", "pitch", "level", "supply", "logic", "from", "into",
         "free", "length", "type", "style", "steel", "stainless", "tht", "smd"}


def _words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z]{3,}", text.lower()) if w not in _STOP]


def relevant(query: str, text: str) -> bool:
    """Supplier searches are fuzzy: a search for screws can return capacitors.
    Keep a product only if its text has at least two of the query's words (or
    the only one), compared on their first six letters."""
    want = {w[:6] for w in _words(query)}
    if not want:
        return True
    have = {w[:6] for w in _words(text)}
    return len(want & have) >= min(2, len(want))


# ---------------------------------------------------------------- suggestions


def _key(c: dict) -> str:
    return norm(c.get("mpn", "")) if c.get("mpn") else (c.get("url") or "")


def store_suggestions(conn, line: dict, supplier: dict, found: list[dict], need: float,
                      query: str = "") -> int:
    """Turn what a search found into suggested alternatives for the line.
    Listings that are already alternatives get their price refreshed; the rest
    that fit are suggested, cheapest first, up to MAX_PER_SUPPLIER. Earlier
    pending suggestions from this supplier that didn't come back are dropped.
    Returns how many new suggestions were added."""
    existing = {}
    for c in conn.execute("SELECT * FROM candidates WHERE line_id = ?", (line["id"],)):
        if _key(dict(c)):
            existing.setdefault(_key(dict(c)), dict(c))
    kept: set[int] = set()
    fresh = []
    seen = set()
    for f in found:
        key = _key(f)
        if not key or key in seen:
            continue
        seen.add(key)
        offer = {k: v for k, v in f.items() if k not in ("mpn", "manufacturer", "description")}
        cand = existing.get(key)
        if cand:
            if not cand["rejected"]:
                offers.replace_found_offers(conn, cand["id"], supplier["id"], [offer])
                if cand["suggested"]:
                    kept.add(cand["id"])
            continue
        text = _text(f)
        if query and not relevant(query, text):
            continue
        ok, notes = fits(line, text)
        if not ok:
            continue
        got = buy(offer, max(need, 1))
        if not got:
            continue
        fresh.append((got[2], f, offer, notes))
    fresh.sort(key=lambda x: x[0])
    room = max(0, MAX_PER_SUPPLIER - len(kept))
    recipe = supplier["recipe"]
    with conn:
        stale = [
            r["id"] for r in conn.execute(
                "SELECT id FROM candidates WHERE line_id = ? AND suggested AND NOT rejected AND source = ?",
                (line["id"], recipe),
            ) if r["id"] not in kept
        ]
        for cid in stale:
            conn.execute("DELETE FROM candidates WHERE id = ?", (cid,))
    added = 0
    for _, f, offer, notes in fresh[:room]:
        try:
            cid = store.create_candidate(conn, line["id"], {
                "mpn": f.get("mpn", ""), "manufacturer": f.get("manufacturer", ""),
                "description": f.get("description", ""), "url": f.get("url", ""),
                "notes": " ".join(notes), "source": recipe, "suggested": 1,
            })
        except ValueError:
            continue
        offers.create_offer(conn, cid, supplier["id"], {**offer, "source": "worker"})
        added += 1
    return added


# ---------------------------------------------------------------- jobs


def wanted_lines(conn) -> list[int]:
    return [i["line_id"] for i in store.demand(conn)["items"] if i["to_buy"] > 0]


def enqueue(conn, line_ids: list[int], max_age_hours: float = SEARCH_EVERY_HOURS) -> int:
    """Queue a search at every supplier with a recipe for each line not
    searched there within max_age_hours. Returns how many were queued."""
    suppliers = [s for s in offers.list_suppliers(conn) if s["recipe"] in RECIPES and s["enabled"]]
    n = 0
    with conn:
        for lid in line_ids:
            for s in suppliers:
                if conn.execute(
                    """SELECT 1 FROM search_jobs WHERE line_id = ? AND supplier_id = ?
                        AND (status IN ('queued', 'running')
                             OR (status = 'done' AND finished_at > datetime('now', ?)))""",
                    (lid, s["id"], f"-{max_age_hours} hours"),
                ).fetchone():
                    continue
                conn.execute("INSERT INTO search_jobs (line_id, supplier_id) VALUES (?, ?)", (lid, s["id"]))
                n += 1
    return n


def claim_job(conn, skip_suppliers=()) -> dict | None:
    """The oldest queued job, leaving out suppliers that are paused."""
    skip = list(skip_suppliers)
    with conn:
        row = conn.execute(
            "SELECT * FROM search_jobs WHERE status = 'queued'"
            f" AND supplier_id NOT IN ({', '.join('?' * len(skip))})"
            " ORDER BY id LIMIT 1", skip
        ).fetchone()
        if not row:
            return None
        conn.execute("UPDATE search_jobs SET status = 'running' WHERE id = ?", (row["id"],))
    return dict(row)


def finish_job(conn, job_id: int, found: int = 0, error: str = "", query: str = "") -> None:
    with conn:
        conn.execute(
            "UPDATE search_jobs SET status = ?, error = ?, found = ?, query = ?,"
            " finished_at = CURRENT_TIMESTAMP WHERE id = ?",
            ("error" if error else "done", error[:500], found, query, job_id),
        )


def requeue_stuck(conn) -> None:
    with conn:
        conn.execute("UPDATE search_jobs SET status = 'queued' WHERE status = 'running'")


def need_for(conn, line_id: int) -> float:
    for i in store.demand(conn)["items"]:
        if i["line_id"] == line_id:
            return i["to_buy"]
    return float(store.get_line(conn, line_id)["qty"] or 1)


def run_job(conn, job: dict, fetch: Callable[[str, str], object], today: date | None = None) -> tuple[int, str]:
    """Do one search. `fetch(recipe, query)` returns the raw page data.
    Returns (suggestions added, query used)."""
    line = store.get_line(conn, job["line_id"])
    supplier = offers.get_supplier(conn, job["supplier_id"])
    query = spec_query(line)
    if not query:
        return 0, ""
    recipe = RECIPES[supplier["recipe"]]
    found = recipe.discover(fetch(supplier["recipe"], query), line, today)
    # Site searches choke on long queries: if nothing relevant came back, try
    # the first three words (the part's kind, usually) unless the line has its
    # own search terms.
    short = " ".join(query.split()[:3])
    if (short != query and not (line.get("search") or "").strip()
            and not any(relevant(query, _text(f)) for f in found)):
        found = recipe.discover(fetch(supplier["recipe"], short), line, today)
    return store_suggestions(conn, line, supplier, found, need_for(conn, line["id"]), query), query


def _text(f: dict) -> str:
    return " ".join([f.get("title", ""), f.get("description", ""), f.get("package", "")])


def summary(conn) -> dict:
    counts = {s: 0 for s in ("queued", "running", "done", "error")}
    for r in conn.execute("SELECT status, COUNT(*) n FROM search_jobs GROUP BY status"):
        counts[r["status"]] = r["n"]
    errors = [dict(r) for r in conn.execute(
        """SELECT j.error, j.finished_at, s.name AS supplier, l.function
             FROM search_jobs j JOIN suppliers s ON s.id = j.supplier_id JOIN lines l ON l.id = j.line_id
            WHERE j.status = 'error' ORDER BY j.id DESC LIMIT 5""")]
    pending = conn.execute("SELECT COUNT(*) FROM candidates WHERE suggested AND NOT rejected").fetchone()[0]
    return {"counts": counts, "recent_errors": errors, "pending_suggestions": pending}
