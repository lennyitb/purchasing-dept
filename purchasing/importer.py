"""Import a project BOM from a JSON file.

Format (see data/import/alarm-clock.json):

    {
      "project":  {"name": "...", "notes": "...", "source_url": "..."},
      "lines":    [{"key": "vfd", "function": "...", "qty": 1, "mpn": "...",
                    "status": "order" | "have" | "skip", ...}],
      "variants": [{"name": "VFD", "building": true, "build_qty": 1,
                    "lines": "all" | ["key", ...], "exclude": ["key", ...],
                    "qty": {"key": 2}}],
      "inventory": [{"description": "...", "mpn": "...", "qty": 10}]
    }

`key` names the line for good: variants refer to it here, and a design Claude
can update the line by it later.
Claude Docs BOMs are turned into this format once; after that the app's own
database is the source of truth.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import db, store


class ImportError_(ValueError):
    pass


def import_bom(conn, data: dict, replace: bool = False) -> int:
    proj = data.get("project") or {}
    name = (proj.get("name") or "").strip()
    if not name:
        raise ImportError_("project.name is required")
    existing = store.find_project(conn, name)
    if existing:
        if not replace:
            raise ImportError_(f"project {name!r} already exists (use replace)")
        store.delete_project(conn, existing["id"])

    project_id = store.create_project(
        conn, name, proj.get("notes", ""), proj.get("source_url", "")
    )
    keys: dict[str, int] = {}
    order: list[int] = []
    for i, line in enumerate(data.get("lines", []), start=1):
        key = line.get("key") or f"line{i}"
        if key in keys:
            raise ImportError_(f"duplicate line key {key!r}")
        fields = {**line, "key": key}
        fields.setdefault("position", i)
        keys[key] = store.create_line(conn, project_id, fields)
        order.append(keys[key])

    for v in data.get("variants", []):
        wanted = v.get("lines", "all")
        if wanted == "all":
            ids = list(order)
        else:
            missing = [k for k in wanted if k not in keys]
            if missing:
                raise ImportError_(f"variant {v.get('name')!r}: unknown lines {missing}")
            ids = [keys[k] for k in wanted]
        exclude = v.get("exclude", [])
        missing = [k for k in exclude if k not in keys]
        if missing:
            raise ImportError_(f"variant {v.get('name')!r}: unknown lines {missing}")
        ids = [i for i in ids if i not in {keys[k] for k in exclude}]
        vid = store.create_variant(
            conn,
            project_id,
            v["name"],
            notes=v.get("notes", ""),
            build_qty=v.get("build_qty", 1),
            building=v.get("building", False),
            line_ids=ids,
        )
        for k, q in (v.get("qty") or {}).items():
            if k not in keys:
                raise ImportError_(f"variant {v['name']!r}: unknown line {k!r} in qty")
            store.set_variant_line(conn, vid, keys[k], q)

    for item in data.get("inventory", []):
        store.create_inventory(conn, item)
    return project_id


def add_alternatives(conn, data: dict) -> dict:
    """Append candidates to an existing project's lines, matched by function.

    Format: {"project": "Alarm clock", "lines": {"<line function>": [candidate, ...]}}.
    Candidates whose MPN the line already has are skipped, so re-running is safe.
    """
    project = store.find_project(conn, data.get("project", ""))
    if not project:
        raise ImportError_(f"no project named {data.get('project')!r}")
    lines = {l["function"]: l for l in store.project_detail(conn, project["id"])["lines"]}
    added, skipped, missing = 0, 0, []
    for function, cands in (data.get("lines") or {}).items():
        line = lines.get(function)
        if not line:
            missing.append(function)
            continue
        have = {(c["mpn"].upper(), c["description"].upper()) for c in line["candidates"]}
        for c in cands:
            key = (c.get("mpn", "").upper(), c.get("description", "").upper())
            if key in have:
                skipped += 1
                continue
            try:
                store.create_candidate(conn, line["id"], c)
                have.add(key)
                added += 1
            except ValueError:
                skipped += 1
    return {"added": added, "skipped": skipped, "missing_lines": missing}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("files", nargs="+", type=Path)
    ap.add_argument("--db", default=None, help="database path (default $PD_DB_PATH)")
    ap.add_argument("--replace", action="store_true", help="replace a project with the same name")
    ap.add_argument("--alternatives", action="store_true",
                    help="files add alternatives to an existing project's lines")
    args = ap.parse_args(argv)
    conn = db.connect(args.db)
    for f in args.files:
        if args.alternatives:
            try:
                print(f"{f}: {add_alternatives(conn, json.loads(f.read_text()))}")
            except ImportError_ as e:
                print(f"{f}: {e}", file=sys.stderr)
                return 1
            continue
        try:
            pid = import_bom(conn, json.loads(f.read_text()), replace=args.replace)
        except ImportError_ as e:
            print(f"{f}: {e}", file=sys.stderr)
            return 1
        print(f"{f}: imported as project {pid}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
