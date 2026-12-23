"""SQLite connection and schema migrations.

The database file is the source of truth for every BOM. Migrations are a list
of SQL scripts applied in order and tracked with PRAGMA user_version.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from . import history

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
    # 4: suppliers, offers and the price-lookup queue
    """
    CREATE TABLE suppliers (
        id                  INTEGER PRIMARY KEY,
        name                TEXT NOT NULL UNIQUE,
        recipe              TEXT NOT NULL DEFAULT '',
        url                 TEXT NOT NULL DEFAULT '',
        ship_days           INTEGER NOT NULL DEFAULT 7,
        shipping_flat       REAL NOT NULL DEFAULT 0,
        free_ship_over      REAL,
        tariff_pct          REAL NOT NULL DEFAULT 0,
        high_risk           TEXT NOT NULL DEFAULT '',
        notes               TEXT NOT NULL DEFAULT '',
        enabled             INTEGER NOT NULL DEFAULT 1
    );
    INSERT INTO suppliers (name, recipe, url, ship_days, shipping_flat, free_ship_over, tariff_pct, high_risk, notes) VALUES
      ('LCSC', 'lcsc', 'https://www.lcsc.com', 8, 20, NULL, 0, '',
       'Shipping and tariff are rough guesses: set them from a real LCSC checkout.'),
      ('AliExpress', 'aliexpress', 'https://www.aliexpress.us', 14, 0, NULL, 0, 'Electronics',
       'Each listing comes from its own store; most ship free over $10 per store. ICs and modules carry counterfeit risk.'),
      ('Digi-Key', '', 'https://www.digikey.com', 4, 6.99, 50, 0, '',
       'Blocks the headless browser: prices entered by hand for now.'),
      ('Mouser', '', 'https://www.mouser.com', 4, 7.99, 50, 0, '',
       'Blocks the headless browser: prices entered by hand for now.'),
      ('McMaster-Carr', '', 'https://www.mcmaster.com', 2, 8, NULL, 0, '', 'Prices entered by hand.'),
      ('Amazon', '', 'https://www.amazon.com', 3, 0, NULL, 0, 'Electronics', 'Prices entered by hand.');

    -- One way to buy a candidate. price_breaks is JSON [[qty, unit_price], ...]
    -- in pieces and USD per piece. You buy at least moq pieces, in multiples of
    -- `multiple`.
    CREATE TABLE offers (
        id            INTEGER PRIMARY KEY,
        candidate_id  INTEGER NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
        supplier_id   INTEGER NOT NULL REFERENCES suppliers(id) ON DELETE CASCADE,
        sku           TEXT NOT NULL DEFAULT '',
        title         TEXT NOT NULL DEFAULT '',
        url           TEXT NOT NULL DEFAULT '',
        price_breaks  TEXT NOT NULL,
        moq           INTEGER NOT NULL DEFAULT 1,
        multiple      INTEGER NOT NULL DEFAULT 1,
        stock         INTEGER,
        ship_days     INTEGER,
        package       TEXT NOT NULL DEFAULT '',
        match         TEXT NOT NULL DEFAULT 'exact' CHECK (match IN ('exact', 'likely', 'review', 'accepted', 'rejected')),
        match_note    TEXT NOT NULL DEFAULT '',
        source        TEXT NOT NULL DEFAULT 'manual',
        fetched_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX offers_candidate ON offers(candidate_id);

    CREATE TABLE price_jobs (
        id            INTEGER PRIMARY KEY,
        candidate_id  INTEGER NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
        supplier_id   INTEGER NOT NULL REFERENCES suppliers(id) ON DELETE CASCADE,
        status        TEXT NOT NULL DEFAULT 'queued'
                      CHECK (status IN ('queued', 'running', 'done', 'error')),
        error         TEXT NOT NULL DEFAULT '',
        found         INTEGER NOT NULL DEFAULT 0,
        created_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        finished_at   TEXT
    );
    CREATE INDEX price_jobs_status ON price_jobs(status, id);
    """,
    # 5: alternatives found by searching suppliers for a line's spec
    """
    ALTER TABLE candidates ADD COLUMN suggested INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE lines ADD COLUMN search TEXT NOT NULL DEFAULT '';
    CREATE TABLE search_jobs (
        id            INTEGER PRIMARY KEY,
        line_id       INTEGER NOT NULL REFERENCES lines(id) ON DELETE CASCADE,
        supplier_id   INTEGER NOT NULL REFERENCES suppliers(id) ON DELETE CASCADE,
        query         TEXT NOT NULL DEFAULT '',
        status        TEXT NOT NULL DEFAULT 'queued'
                      CHECK (status IN ('queued', 'running', 'done', 'error')),
        error         TEXT NOT NULL DEFAULT '',
        found         INTEGER NOT NULL DEFAULT 0,
        created_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        finished_at   TEXT
    );
    CREATE INDEX search_jobs_status ON search_jobs(status, id);

    -- The part picked for the design right now (NULL = undecided), and how
    -- hard each alternative is to swap in for it.
    ALTER TABLE lines ADD COLUMN picked_candidate_id INTEGER REFERENCES candidates(id) ON DELETE SET NULL;
    ALTER TABLE lines ADD COLUMN picked_reason TEXT NOT NULL DEFAULT '';
    ALTER TABLE lines ADD COLUMN picked_by TEXT NOT NULL DEFAULT '';
    ALTER TABLE lines ADD COLUMN picked_at TEXT;
    ALTER TABLE candidates ADD COLUMN interchange TEXT NOT NULL DEFAULT ''
        CHECK (interchange IN ('', 'drop-in', 'small', 'board', 'redesign'));
    ALTER TABLE candidates ADD COLUMN interchange_note TEXT NOT NULL DEFAULT '';
    ALTER TABLE candidates ADD COLUMN interchange_url TEXT NOT NULL DEFAULT '';
    ALTER TABLE candidates ADD COLUMN interchange_vs INTEGER;
    UPDATE lines SET picked_candidate_id = (
        SELECT c.id FROM candidates c WHERE c.line_id = lines.id AND NOT c.rejected
         ORDER BY c.rank, c.id LIMIT 1)
     WHERE (SELECT c.source FROM candidates c WHERE c.line_id = lines.id AND NOT c.rejected
             ORDER BY c.rank, c.id LIMIT 1) = 'bom';
    UPDATE lines SET picked_by = 'BOM import', picked_at = CURRENT_TIMESTAMP
     WHERE picked_candidate_id IS NOT NULL;
    """,
    # 6: change history, alternative designs, questions, orders, Claude sign-in
    """
    ALTER TABLE projects ADD COLUMN claude_project TEXT NOT NULL DEFAULT '';
    -- 1: Claudes may start board changes and redesigns without asking first.
    ALTER TABLE projects ADD COLUMN design_ok INTEGER NOT NULL DEFAULT 0;

    -- key: a stable name, so re-sending a BOM updates lines instead of adding
    -- them again. refs: reference designators on the schematic ("C12, C13").
    ALTER TABLE lines ADD COLUMN key TEXT NOT NULL DEFAULT '';
    ALTER TABLE lines ADD COLUMN refs TEXT NOT NULL DEFAULT '';
    ALTER TABLE lines ADD COLUMN archived INTEGER NOT NULL DEFAULT 0;
    -- The pick that alternatives were last searched for by a Claude.
    ALTER TABLE lines ADD COLUMN sourced_for INTEGER;
    ALTER TABLE lines ADD COLUMN sourced_at TEXT;
    CREATE UNIQUE INDEX lines_key ON lines(project_id, key) WHERE key != '';

    -- Parts that arrived for a line, for parts without an MPN to match on.
    ALTER TABLE inventory ADD COLUMN line_id INTEGER REFERENCES lines(id) ON DELETE SET NULL;

    -- One changeset per action (a click, a tool call), holding every row it
    -- touched. Filled by the triggers in history.py.
    CREATE TABLE changesets (
        id          INTEGER PRIMARY KEY,
        token       TEXT NOT NULL UNIQUE,
        at          TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        actor       TEXT NOT NULL,
        kind        TEXT NOT NULL,
        reason      TEXT NOT NULL DEFAULT '',
        approval    TEXT NOT NULL DEFAULT '',
        undoes      INTEGER REFERENCES changesets(id),
        undone_by   INTEGER REFERENCES changesets(id)
    );
    CREATE TABLE changes (
        id          INTEGER PRIMARY KEY,
        changeset   TEXT NOT NULL REFERENCES changesets(token) DEFERRABLE INITIALLY DEFERRED,
        tbl         TEXT NOT NULL,
        row_id      TEXT NOT NULL,
        op          TEXT NOT NULL CHECK (op IN ('insert', 'update', 'delete')),
        before      TEXT,
        after       TEXT
    );
    CREATE INDEX changes_row ON changes(tbl, row_id, id);
    CREATE INDEX changes_set ON changes(changeset, id);

    -- Work that makes a harder alternative usable: a set of line changes.
    CREATE TABLE designs (
        id          INTEGER PRIMARY KEY,
        project_id  INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        name        TEXT NOT NULL,
        summary     TEXT NOT NULL DEFAULT '',
        effort      TEXT NOT NULL CHECK (effort IN ('small', 'board', 'redesign')),
        status      TEXT NOT NULL DEFAULT 'wanted'
                    CHECK (status IN ('wanted', 'in progress', 'ready', 'adopted', 'dropped')),
        approved    INTEGER NOT NULL DEFAULT 0,
        link        TEXT NOT NULL DEFAULT '',
        created_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE (project_id, name)
    );
    -- swap: the line uses candidate_id instead of its pick. add: the line is
    -- used only when this design is. remove: the line isn't needed.
    CREATE TABLE design_changes (
        id            INTEGER PRIMARY KEY,
        design_id     INTEGER NOT NULL REFERENCES designs(id) ON DELETE CASCADE,
        line_id       INTEGER NOT NULL REFERENCES lines(id) ON DELETE CASCADE,
        action        TEXT NOT NULL CHECK (action IN ('swap', 'add', 'remove')),
        candidate_id  INTEGER REFERENCES candidates(id) ON DELETE CASCADE,
        qty           REAL,
        note          TEXT NOT NULL DEFAULT '',
        UNIQUE (design_id, line_id)
    );

    CREATE TABLE questions (
        id           INTEGER PRIMARY KEY,
        project_id   INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        line_id      INTEGER REFERENCES lines(id) ON DELETE CASCADE,
        for_whom     TEXT NOT NULL CHECK (for_whom IN ('design', 'purchasing', 'lenny')),
        body         TEXT NOT NULL,
        assumption   TEXT NOT NULL DEFAULT '',
        asked_by     TEXT NOT NULL DEFAULT '',
        asked_at     TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        answer       TEXT NOT NULL DEFAULT '',
        evidence     TEXT NOT NULL DEFAULT '',
        answered_by  TEXT NOT NULL DEFAULT '',
        answered_at  TEXT
    );

    CREATE TABLE orders (
        id           INTEGER PRIMARY KEY,
        supplier     TEXT NOT NULL,
        reference    TEXT NOT NULL DEFAULT '',
        url          TEXT NOT NULL DEFAULT '',
        status       TEXT NOT NULL DEFAULT 'placed' CHECK (status IN ('placed', 'arrived', 'cancelled')),
        shipping     REAL NOT NULL DEFAULT 0,
        tariff       REAL NOT NULL DEFAULT 0,
        notes        TEXT NOT NULL DEFAULT '',
        ordered_at   TEXT NOT NULL DEFAULT CURRENT_DATE,
        arrived_at   TEXT
    );
    CREATE TABLE order_items (
        id            INTEGER PRIMARY KEY,
        order_id      INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
        line_id       INTEGER REFERENCES lines(id) ON DELETE SET NULL,
        candidate_id  INTEGER REFERENCES candidates(id) ON DELETE SET NULL,
        description   TEXT NOT NULL,
        mpn           TEXT NOT NULL DEFAULT '',
        qty           REAL NOT NULL,
        unit_price    REAL NOT NULL DEFAULT 0
    );
    CREATE INDEX order_items_line ON order_items(line_id);

    -- Claude's sign-in (OAuth). Tokens and codes are stored as hashes.
    CREATE TABLE oauth_clients (
        id          TEXT PRIMARY KEY,
        info        TEXT NOT NULL,
        created_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE oauth_grants (
        hash        TEXT PRIMARY KEY,
        kind        TEXT NOT NULL CHECK (kind IN ('request', 'code', 'access', 'refresh')),
        client_id   TEXT NOT NULL REFERENCES oauth_clients(id) ON DELETE CASCADE,
        data        TEXT NOT NULL,
        password    TEXT NOT NULL DEFAULT '',
        expires_at  INTEGER NOT NULL
    );
    """,
]


class Connection(sqlite3.Connection):
    """`with conn:` blocks nest: only the outermost commits or rolls back, so
    several store calls can be made all-or-nothing."""

    _depth = 0

    def __enter__(self):
        self._depth += 1
        return super().__enter__()

    def __exit__(self, *exc):
        self._depth -= 1
        return False if self._depth else super().__exit__(*exc)


def connect(path: str | os.PathLike | None = None) -> sqlite3.Connection:
    """Open the database, apply pending migrations and return the connection."""
    conn = _open(path)
    if str(path if path is not None else DEFAULT_DB_PATH) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    migrate(conn)
    history.attach(conn)
    return conn


def session(path: str | os.PathLike, actor: str = "", kind: str = "system",
            reason: str = "", approval: str = "") -> sqlite3.Connection:
    """A short-lived connection to an already migrated database. With an actor,
    what it changes is recorded in the history as one action by them."""
    conn = _open(path)
    if actor:
        history.attach(conn)
        history.act(conn, actor, kind, reason, approval)
    return conn


def _open(path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path if path is not None else DEFAULT_DB_PATH),
                           check_same_thread=False, timeout=15, factory=Connection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    path = conn.execute("PRAGMA database_list").fetchone()["file"]
    if path and 0 < version < len(MIGRATIONS):
        backup = Path(f"{path}.v{version}.bak")
        if not backup.exists():
            conn.execute("VACUUM INTO ?", (str(backup),))
    for i, script in enumerate(MIGRATIONS[version:], start=version + 1):
        with conn:
            conn.executescript(script)
            conn.execute(f"PRAGMA user_version = {i}")
