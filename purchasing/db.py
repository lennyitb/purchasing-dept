"""SQLite connection and schema migrations.

The database file is the source of truth for every BOM. Migrations are a list
of SQL scripts applied in order and tracked with PRAGMA user_version.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

DEFAULT_DB_PATH = Path(
    os.environ.get("PD_DB_PATH") or os.environ.get("DATABASE_PATH") or "purchasing.db"
)

MIGRATIONS: list[str] = [
    # 1: projects, lines, variants, inventory
    """
    CREATE TABLE projects (
        id          INTEGER PRIMARY KEY,
        name        TEXT NOT NULL UNIQUE,
        notes       TEXT NOT NULL DEFAULT '',
        source_url  TEXT NOT NULL DEFAULT '',
        created_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );

    -- A line is one thing a project needs. Variants pick which lines they use,
    -- so lines common to several variants are stored once.
    CREATE TABLE lines (
        id              INTEGER PRIMARY KEY,
        project_id      INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        position        INTEGER NOT NULL DEFAULT 0,
        category        TEXT NOT NULL DEFAULT '',
        function        TEXT NOT NULL,
        spec            TEXT NOT NULL DEFAULT '',
        qty             REAL NOT NULL DEFAULT 1,
        mpn             TEXT NOT NULL DEFAULT '',
        manufacturer    TEXT NOT NULL DEFAULT '',
        supplier_hint   TEXT NOT NULL DEFAULT '',
        notes           TEXT NOT NULL DEFAULT '',
        status          TEXT NOT NULL DEFAULT 'order'
                        CHECK (status IN ('order', 'have', 'skip')),
        pinned          INTEGER NOT NULL DEFAULT 0,
        footprint_free  INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX lines_project ON lines(project_id, position);

    CREATE TABLE variants (
        id          INTEGER PRIMARY KEY,
        project_id  INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        name        TEXT NOT NULL,
        notes       TEXT NOT NULL DEFAULT '',
        build_qty   INTEGER NOT NULL DEFAULT 1,
        building    INTEGER NOT NULL DEFAULT 0,
        position    INTEGER NOT NULL DEFAULT 0,
        UNIQUE (project_id, name)
    );

    -- qty NULL means "use the line's own qty".
    CREATE TABLE variant_lines (
        variant_id  INTEGER NOT NULL REFERENCES variants(id) ON DELETE CASCADE,
        line_id     INTEGER NOT NULL REFERENCES lines(id) ON DELETE CASCADE,
        qty         REAL,
        PRIMARY KEY (variant_id, line_id)
    );

    -- Parts on hand, shared by every project (wall bins, leftovers).
    CREATE TABLE inventory (
        id          INTEGER PRIMARY KEY,
        description TEXT NOT NULL,
        mpn         TEXT NOT NULL DEFAULT '',
        qty         REAL NOT NULL DEFAULT 0,
        location    TEXT NOT NULL DEFAULT '',
        notes       TEXT NOT NULL DEFAULT ''
    );
    """,
    # 2: app settings (login password hash)
    """
    CREATE TABLE settings (
        key    TEXT PRIMARY KEY,
        value  TEXT NOT NULL
    );
    """,
    # 3: ranked alternatives per line. The MPN a line was imported with becomes
    # its first candidate; lines.mpn and lines.manufacturer are no longer used.
    """
    CREATE TABLE candidates (
        id            INTEGER PRIMARY KEY,
        line_id       INTEGER NOT NULL REFERENCES lines(id) ON DELETE CASCADE,
        rank          INTEGER NOT NULL,
        mpn           TEXT NOT NULL DEFAULT '',
        manufacturer  TEXT NOT NULL DEFAULT '',
        description   TEXT NOT NULL DEFAULT '',
        supplier_hint TEXT NOT NULL DEFAULT '',
        url           TEXT NOT NULL DEFAULT '',
        notes         TEXT NOT NULL DEFAULT '',
        source        TEXT NOT NULL DEFAULT 'manual',
        rejected      INTEGER NOT NULL DEFAULT 0,
        created_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX candidates_line ON candidates(line_id, rank);
    INSERT INTO candidates (line_id, rank, mpn, manufacturer, supplier_hint, source)
        SELECT id, 1, mpn, manufacturer, supplier_hint, 'bom' FROM lines WHERE mpn != '';
    """,
]


def connect(path: str | os.PathLike | None = None) -> sqlite3.Connection:
    """Open the database, apply pending migrations and return the connection."""
    db_path = str(path if path is not None else DEFAULT_DB_PATH)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if db_path != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    for i, script in enumerate(MIGRATIONS[version:], start=version + 1):
        with conn:
            conn.executescript(script)
            conn.execute(f"PRAGMA user_version = {i}")
