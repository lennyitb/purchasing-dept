"""2026-12-19: undo BOM choices that were made only because of Digi-Key stock.

Availability belongs to the order proposal, not the BOM: the Pico goes back to
Order, and the parts that were demoted for being backordered (the 4 mm insert,
the FR-series 470 uF cap) go back to the top of their lists. Lines no longer
carry a supplier. Safe to run more than once.

    python -m purchasing.fixes.undo_stock_decisions [db path]
"""

import sys

from purchasing import db, store


def promote(conn, project_id: int, function: str, mpn: str, notes: str | None) -> None:
    line = conn.execute(
        "SELECT id FROM lines WHERE project_id = ? AND function = ?", (project_id, function)
    ).fetchone()
    if not line:
        return
    cands = store.list_candidates(conn, line["id"])
    hit = [c["id"] for c in cands if c["mpn"].upper() == mpn.upper()]
    if hit:
        store.reorder_candidates(conn, line["id"], hit)
    if notes is not None:
        store.update_line(conn, line["id"], {"notes": notes})


def main() -> None:
    conn = db.connect(sys.argv[1] if len(sys.argv) > 1 else None)
    with conn:
        conn.execute("UPDATE lines SET supplier_hint = ''")
    project = store.find_project(conn, "Alarm clock")
    if project:
        pid = project["id"]
        with conn:
            conn.execute(
                """UPDATE lines SET status = 'order',
                       notes = 'Pico 2 W. Open question: SC1634 (WH, with headers) for the breadboard?'
                    WHERE project_id = ? AND function = 'Microcontroller with WiFi'
                      AND notes LIKE '%backordered%'""",
                (pid,),
            )
        promote(conn, pid, "Heat-set inserts", "4255",
                "Sold as a 50 pack. 4255 (4 mm) matches the model.")
        promote(conn, pid, "AG1171 supply cap (C2)", "EEU-FR1C471", "")
    print("undo_stock_decisions: done")


if __name__ == "__main__":
    main()
